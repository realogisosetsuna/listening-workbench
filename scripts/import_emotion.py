#!/usr/bin/env python3
"""Prepare the November 2026 listening package, then register it with an explicit runtime.

prepare --archive <NAS ZIP> --root <node-local audio root>
install --release <prepared directory> --runtime <workbench runtime>
The serving process imports the registered catalog and publishes both tasks at startup.
"""

import argparse
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import wave
from collections import Counter
from pathlib import Path
from zipfile import ZipFile

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.register_batch import read_json, sha256, write_json

PREFIX = "emotion_listening/"
TASKS = (
    (
        "emotion-listening-comparison-202611",
        "第一部分 · 情感比较",
        "每题完整听完参考、候选 A 和候选 B，判断哪个候选的情感更接近参考。两个候选一样接近或分不出时，选择“难以区分”。",
    ),
    (
        "emotion-listening-rating-202611",
        "第二部分 · 情感判断与描述打分",
        "完成第一部分后，逐段完整听音，先确认情感类别、强度及音频问题，再分别给四条描述打 1–5 分。",
    ),
)


def js_json(html, name):
    match = re.search(r"^const " + name + r" = ", html, re.M)
    if not match:
        raise ValueError(f"Missing {name} manifest")
    return json.JSONDecoder().raw_decode(html, match.end())[0]


def read_audio(archive, member, staged, release):
    # Restrict extraction to the generated audio member names in this package.
    if not re.fullmatch(r"audio/[A-Za-z0-9_]+\.wav", member):
        raise ValueError(f"Invalid audio filename: {member!r}")
    raw = archive.read(PREFIX + member)
    with wave.open(io.BytesIO(raw), "rb") as wav:
        frames = wav.getnframes()
        duration = frames / wav.getframerate()
        if (
            wav.getcomptype() != "NONE"
            or wav.getnchannels() != 1
            or wav.getsampwidth() != 2
            or not 0 < duration <= 60
        ):
            raise ValueError(f"Unsupported WAV: {member}")
        pcm = wav.readframes(frames)
        if len(pcm) != frames * 2:
            raise ValueError(f"Incomplete WAV: {member}")
    (staged / member).write_bytes(raw)
    return {
        "path": str(release / member),
        "duration": duration,
        "file_sha256": hashlib.sha256(raw).hexdigest(),
        "pcm_sha256": hashlib.sha256(pcm).hexdigest(),
    }


def build_catalog(archive, staged, release):
    html = archive.read(PREFIX + "listening_test.html").decode("utf-8-sig")
    triplets, pack = js_json(html, "TRIPLETS"), js_json(html, "PACK")
    clips = pack["clips"]
    if (len(triplets), len(clips)) != (400, 200):
        raise ValueError("The November 2026 package must have 400 triplets and 200 description items")
    extras = js_json(html, "EXTRA") if re.search(r"^const EXTRA = ", html, re.M) else {}
    if extras and set(extras) != {"part1", "part2"}:
        raise ValueError("Incomplete supplementary question lists")
    names = archive.namelist()
    if len(names) != len(set(names)):
        raise ValueError("Duplicate ZIP member")
    audio_names = {n for n in names if n.endswith(".wav")}
    rows, all_ids, audio_refs = [], set(), {}
    counts = {}
    for part, base in enumerate((triplets, clips), 1):
        originals = {item["id"]: item for item in base}
        added = extras.get(f"part{part}", [])
        counts[f"part{part}"] = dict(Counter("repeat" if "of" in item else "acted" for item in added))
        for position, item in enumerate([*base, *added]):
            item_id, lang = item["id"], item["lang"]
            pattern = r"t[0-9]{4}" if part == 1 else r"c[0-9]{3}"
            if not re.fullmatch(pattern, item_id) or item_id in all_ids or lang not in ("en", "zh"):
                raise ValueError(f"Invalid item: {item_id}/{lang}")
            all_ids.add(item_id)
            fields = {"final": "ref", "A": "A", "B": "B"} if part == 1 else {"final": "audio"}
            emotion = {"part": part, "lang": lang}
            if position >= len(base):
                kind = "repeat" if "of" in item else "acted"
                emotion["qc"] = {"kind": kind}
                if kind == "repeat":
                    source = originals.get(item["of"])
                    if (
                        not source
                        or source["lang"] != lang
                        or any(source[key] != item[key] for key in fields.values())
                        or {d["id"]: d["text"] for d in source.get("descs", [])}
                        != {d["id"]: d["text"] for d in item.get("descs", [])}
                    ):
                        raise ValueError(f"Repeat differs from its source: {item_id}")
                    emotion["qc"]["of"] = item["of"]
            if part == 2:
                descs = item["descs"]
                if (
                    len(descs) != 4
                    or {d["id"] for d in descs} != set("abcd")
                    or any(not isinstance(d["text"], str) or not d["text"].strip() for d in descs)
                ):
                    raise ValueError(f"Invalid descriptions: {item_id}")
                emotion["descs"] = [{"id": d["id"], "text": d["text"]} for d in descs]
            variants = {}
            for key, source_key in fields.items():
                member = item[source_key]
                if member not in audio_refs:
                    audio_refs[member] = read_audio(archive, member, staged, release)
                elif not (emotion.get("qc", {}).get("kind") == "repeat"):
                    raise ValueError(f"Undeclared repeated audio reference: {member}")
                variants[key] = audio_refs[member]
            final = variants["final"]
            rows.append(
                {
                    "id": item_id,
                    "duration": final["duration"],
                    "audio_sha256": final["pcm_sha256"],
                    "audio_variants": variants,
                    "emotion": emotion,
                    "scene": "情感比较" if part == 1 else "情感判断与描述打分",
                }
            )
    if audio_names != {PREFIX + ref for ref in audio_refs}:
        raise ValueError("Manifest and WAV member sets differ")
    with (staged / "catalog.jsonl").open("w", encoding="utf-8") as catalog:
        for row in rows:
            catalog.write(json.dumps(row, ensure_ascii=False) + "\n")
    if extras and counts != {"part1": {"acted": 30, "repeat": 10}, "part2": {"acted": 16, "repeat": 10}}:
        raise ValueError("Incomplete quality-control supplement")
    all_parts = (triplets + extras.get("part1", []), clips + extras.get("part2", []))
    meta = {
        "pack": pack["pack"],
        "pack_hash": pack["hash"],
        "total": len(rows),
        "wav_count": len(audio_refs),
        "description_count": len(all_parts[1]) * 4,
        "language_counts": {
            "comparison": dict(Counter(x["lang"] for x in all_parts[0])),
            "rating": dict(Counter(x["lang"] for x in all_parts[1])),
        },
    }
    if extras:
        meta["qc_counts"] = counts
    return meta


def prepare(args):
    archive_path = args.archive.resolve(strict=True)
    root = args.root.resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # A single NAS read also gives the digest and parser the identical snapshot.
    content = archive_path.read_bytes()
    archive_sha = hashlib.sha256(content).hexdigest()
    release = root / archive_sha[:24]
    with ZipFile(io.BytesIO(content)) as archive:
        space = os.statvfs(root)
        if (
            sum(i.file_size for i in archive.infolist()) + 8_000_000 > space.f_bavail * space.f_frsize
            or len(archive.infolist()) + 10 > space.f_favail
        ):
            raise ValueError("Insufficient space or inodes on audio destination")
        with tempfile.TemporaryDirectory(prefix=".prepare-", dir=root) as temp:
            staged = Path(temp) / "release"
            (staged / "audio").mkdir(parents=True)
            meta = build_catalog(archive, staged, release)
            meta.update(
                region="emotion",
                release_id=release.name,
                source_archive=str(archive_path),
                source_archive_sha256=archive_sha,
                catalog_sha256=sha256(staged / "catalog.jsonl"),
            )
            write_json(staged / "catalog_meta.json", meta)
            with (root / ".prepare.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if release.exists():
                    verify_release(release)
                    if read_json(release / "catalog_meta.json") != meta:
                        raise ValueError("Release differs at existing immutable destination")
                else:
                    staged.rename(release)
    print(release)


def verify_release(release):
    meta = read_json(release / "catalog_meta.json")
    catalog = release / "catalog.jsonl"
    if (
        meta["release_id"] != release.name
        or meta["source_archive_sha256"][:24] != release.name
        or sha256(catalog) != meta["catalog_sha256"]
    ):
        raise ValueError("Invalid release ID or catalog digest")
    parts = {1: [], 2: []}
    for line in catalog.read_text().splitlines():
        row = json.loads(line)
        parts[row["emotion"]["part"]].append(row["id"])
        for variant in row["audio_variants"].values():
            path = Path(variant["path"]).resolve(strict=True)
            if path.parent != release / "audio" or sha256(path) != variant["file_sha256"]:
                raise ValueError(f"Invalid frozen audio: {path}")
    expected = [440, 226] if "qc_counts" in meta else [400, 200]
    if [len(parts[i]) for i in (1, 2)] != expected:
        raise ValueError("Incomplete release")
    return parts


def compatible_base(old_catalog, new_catalog):
    """Existing IDs must still identify exactly the same audio and questions."""

    def semantic(row):
        return {
            **row,
            "audio_variants": {
                key: {k: v for k, v in variant.items() if k != "path"}
                for key, variant in row["audio_variants"].items()
            },
        }

    ordinary = [
        semantic(row)
        for row in map(json.loads, new_catalog.read_text().splitlines())
        if "qc" not in row["emotion"]
    ]
    return ordinary == [semantic(row) for row in map(json.loads, old_catalog.read_text().splitlines())]


def install(args):
    runtime, release = args.runtime.resolve(strict=True), args.release.resolve(strict=True)
    parts = verify_release(release)
    with (runtime / ".init.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        configs = {name: read_json(runtime / name) for name in ("datasets.json", "seed_tasks.json")}
        changed = set()
        dataset = {
            "region": "emotion",
            "catalog_path": str(release / "catalog.jsonl"),
            "meta_path": str(release / "catalog_meta.json"),
        }
        datasets = configs["datasets.json"]["datasets"]
        existing = [row for row in datasets if row["region"] == "emotion"]
        if existing and existing != [dataset]:
            if len(existing) != 1 or not compatible_base(
                Path(existing[0]["catalog_path"]), release / "catalog.jsonl"
            ):
                raise ValueError(
                    "Existing emotion dataset is incompatible with these supplementary questions"
                )
            datasets[datasets.index(existing[0])] = {**existing[0], **dataset}
            changed.add("datasets.json")
        elif not existing:
            datasets.append(dataset)
            changed.add("datasets.json")
        for part, (task_id, title, description) in enumerate(TASKS, 1):
            seed = {
                "region": "emotion",
                "id": task_id,
                "title": title,
                "description": description,
                "mode": "annotation",
                "listener_visible": True,
                "status": "published",
                "show_asr": False,
                "item_ids": parts[part],
                "gold_count": 0,
            }
            seeds = configs["seed_tasks.json"]["tasks"]
            existing = [s for s in seeds if s["id"] == task_id]
            if existing and existing != [seed]:
                base_size = (400, 200)[part - 1]
                previous = existing[0]
                if (
                    len(existing) != 1
                    or previous.get("item_ids") not in (seed["item_ids"], seed["item_ids"][:base_size])
                    or {**previous, "listener_visible": True, "item_ids": seed["item_ids"]} != seed
                ):
                    raise ValueError(f"Existing emotion seed is incompatible: {task_id}")
                seeds[seeds.index(previous)] = seed
                changed.add("seed_tasks.json")
            elif not existing:
                seeds.append(seed)
                changed.add("seed_tasks.json")
        if changed:
            backup_root = runtime / "backups"
            backup_root.mkdir(mode=0o700, exist_ok=True)
            backup = Path(tempfile.mkdtemp(prefix="emotion-config-", dir=backup_root))
            with tempfile.TemporaryDirectory(prefix=".emotion-config-", dir=runtime) as temp:
                for name in changed:
                    shutil.copy2(runtime / name, backup / name)
                    new = Path(temp) / name
                    write_json(new, configs[name])
                    shutil.copymode(runtime / name, new)
                # The dataset alone is safe to load; retry fills the seeds after interruption.
                for name in ("datasets.json", "seed_tasks.json"):
                    if name in changed:
                        (Path(temp) / name).replace(runtime / name)
            print("Config backup:", backup)
    print("Registered:", release.name, ", ".join(task[0] for task in TASKS))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("prepare")
    prep.add_argument("--archive", type=Path, required=True)
    prep.add_argument("--root", type=Path, required=True)
    use = commands.add_parser("install")
    use.add_argument("--runtime", type=Path, required=True)
    use.add_argument("--release", type=Path, required=True)
    args = parser.parse_args()
    (prepare if args.command == "prepare" else install)(args)


if __name__ == "__main__":
    main()
