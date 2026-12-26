"""Serve the frozen emotion pack at original sample rate, with verified lossless delivery copies.

Build once with:
    python -m core.emotion.audio --release /path/to/release
"""

import argparse
import os
import fcntl
import hashlib
import json
import re
import subprocess
import tempfile
import wave
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from flask import abort, request, send_file

CACHE_ROOT = Path(
    os.environ.get(
        "WORKBENCH_FLAC_CACHE", Path(os.environ.get("WORKBENCH_RUNTIME", "runtime")) / "playback-flac-v1"
    )
)
HEX = re.compile(r"[a-f0-9]{64}")
RELEASE_ID = re.compile(r"[a-f0-9]{24}")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def checked_wav(variant, roots):
    path = Path(variant["path"]).resolve(strict=True)
    if not any(path.is_relative_to(root) for root in roots):
        raise FileNotFoundError
    if "start" in variant or "end" in variant:
        raise ValueError("The emotion pack requires complete single-clip WAV files")
    wav_bytes = path.read_bytes()
    if sha256(wav_bytes) != variant["file_sha256"]:
        raise ValueError("Frozen WAV digest mismatch")
    return wav_bytes


def encode_clip(args):
    variant, directory, roots = args
    wav_bytes = checked_wav(variant, roots)
    with wave.open(BytesIO(wav_bytes), "rb") as wav:
        rate = wav.getframerate()
        if (wav.getnchannels(), wav.getsampwidth(), wav.getcomptype()) != (1, 2, "NONE"):
            raise ValueError("Expected mono signed PCM16")
        pcm = wav.readframes(wav.getnframes())
    if sha256(pcm) != variant["pcm_sha256"]:
        raise ValueError("Frozen PCM digest mismatch")
    # Encode from verified bytes without altering the PCM or its sample rate.
    # Streaming to stdout leaves FLAC sample count unset in some encoders.
    # A seekable output gives browsers accurate duration before playback.
    out = directory / (variant["file_sha256"] + ".flac")
    subprocess.run(
        ["sox", "-D", "-t", "wav", "-", "-C", "5", str(out)],
        input=wav_bytes,
        capture_output=True,
        check=True,
        timeout=20,
    )
    encoded = out.read_bytes()
    if encoded[:4] != b"fLaC":
        raise ValueError("Invalid FLAC header")
    stream = int.from_bytes(encoded[18:26], "big")
    if (stream >> 44, (stream >> 41) & 7, (stream >> 36) & 31, stream & ((1 << 36) - 1)) != (
        rate,
        0,
        15,
        len(pcm) // 2,
    ):
        raise ValueError("FLAC format or duration changed")
    decoded = subprocess.run(
        ["sox", "-D", str(out), "-t", "raw", "-L", "-b", "16", "-e", "signed-integer", "-"],
        capture_output=True,
        check=True,
        timeout=20,
    ).stdout
    if decoded != pcm:
        raise ValueError("FLAC decode differs from frozen source samples")
    return variant["file_sha256"], sha256(encoded), len(wav_bytes), len(encoded)


def build(release, cache_root=CACHE_ROOT):
    release = release.resolve(strict=True)
    if not RELEASE_ID.fullmatch(release.name):
        raise ValueError("Expected frozen emotion listening release")
    metadata = json.loads((release / "catalog_meta.json").read_text())
    catalog = (release / "catalog.jsonl").read_bytes()
    if metadata["release_id"] != release.name or metadata["catalog_sha256"] != sha256(catalog):
        raise ValueError("Frozen catalog digest mismatch")
    entries = {
        v["file_sha256"]: v
        for line in catalog.splitlines()
        for v in json.loads(line)["audio_variants"].values()
    }
    if not entries or len(entries) != metadata["wav_count"]:
        raise ValueError("Source WAV count does not match the frozen catalog")
    cache_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest = cache_root / release.name
    with (cache_root / ".prepare.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if dest.exists():
            manifest = json.loads((dest / "manifest.json").read_text())
            if entries.keys() != manifest.keys() or any(
                sha256((dest / (k + ".flac")).read_bytes()) != h for k, h in manifest.items()
            ):
                raise ValueError("Incomplete or altered FLAC release")
            return dest
        with tempfile.TemporaryDirectory(dir=cache_root, prefix=".build-") as tempdir:
            staged = Path(tempdir) / "release"
            staged.mkdir(mode=0o700)
            with ThreadPoolExecutor(max_workers=4) as pool:
                records = list(
                    pool.map(encode_clip, ((v, staged, [release / "audio"]) for v in entries.values()))
                )
            manifest = {source: result for source, result, _, _ in records}
            (staged / "manifest.json").write_text(json.dumps(manifest, sort_keys=True) + "\n")
            staged.rename(dest)
            print(
                f"{len(records)} lossless PCM matches; WAV {sum(x[2] for x in records)} B; FLAC {sum(x[3] for x in records)} B"
            )
    return dest


@lru_cache(maxsize=8)
def flac_manifest(directory):
    return json.loads((directory / "manifest.json").read_text())


def serve(item, variant_name, roots, cache_root=CACHE_ROOT):
    """Call only after task/item authentication, authorization and phase checks."""
    variant = item["audio_variants"].get(variant_name)
    if not variant:
        abort(404)
    fmt = request.args.get("format", "flac")
    if fmt not in ("flac", "wav"):
        abort(400)
    source = Path(variant["path"])
    source_hash = variant["file_sha256"]
    release = source.parent.parent.name
    if not HEX.fullmatch(source_hash) or not any(source.resolve().is_relative_to(root) for root in roots):
        abort(404)
    try:
        if fmt == "flac" and RELEASE_ID.fullmatch(release):
            if not RELEASE_ID.fullmatch(release):
                raise FileNotFoundError
            directory = cache_root / release
            expected = flac_manifest(directory)[source_hash]
            data = (directory / (source_hash + ".flac")).read_bytes()
            if sha256(data) != expected:
                raise ValueError("FLAC file checksum mismatch")
        else:
            fmt = "wav"
            data = checked_wav(variant, roots)
    except (KeyError, OSError, ValueError):
        # Preserve the source format and playable content if the FLAC cache is missing.
        if fmt == "wav":
            abort(503)
        fmt = "wav"
        try:
            data = checked_wav(variant, roots)
        except (OSError, ValueError):
            abort(503)
    # The clip is short. Verifying bytes before returning supports Range while
    # keeping frozen bytes and the actual response identical even on replacement.
    return send_file(
        BytesIO(data),
        mimetype="audio/" + fmt,
        conditional=True,
        etag=False,
        download_name="listening-audio." + fmt,
        max_age=0,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", type=Path, required=True)
    print(build(parser.parse_args().release))
