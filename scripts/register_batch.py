#!/usr/bin/env python3
"""Register a frozen local batch for future tasks, without changing existing tasks.

Example:
  .venv/bin/python scripts/register_batch.py --region shanghai --catalog /path/catalog.jsonl --meta /path/catalog_meta.json
  Restart the workbench service after successful registration.
Then create and publish a new task in the developer web interface.
"""

from __future__ import annotations
import argparse
from datetime import datetime
import fcntl
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import sys
import tempfile

CODE = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(CODE))

from core.settings import roots_for

REGIONS = {"tianjin": "天津话", "shanghai": "上海话", "southwest": "川渝方言"}
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,100}\Z")
HEX = re.compile(r"[0-9a-f]{64}\Z")
LANGUAGE_MIX = ["", "主要为目标方言", "目标方言与普通话混合", "主要为非目标语言", "不确定"]


def read_json(path):
    def reject(value):
        raise ValueError(f"Non-finite JSON value: {value}")

    return json.loads(Path(path).read_text(), parse_constant=reject)


def sha256(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def profile_for(region, meta, current):
    profile = dict(meta.get("profile") or current.get("profile") or {})
    target = REGIONS[region]
    if (
        profile.get("id") != region
        or profile.get("target_label") != target
        or profile.get("negative_label") != "非" + target
        or profile.get("decision_options") != ["", target, "非" + target, "不确定"]
    ):
        raise ValueError("Profile does not match the selected region or target label scope")
    accents = profile.get("accent_options")
    if (
        not isinstance(accents, list)
        or not accents
        or accents[0] != ""
        or len(set(accents)) != len(accents)
        or any(not isinstance(v, str) for v in accents)
    ):
        raise ValueError("Profile requires distinct accent options starting with an empty option")
    if profile.get("language_mix_options") != LANGUAGE_MIX:
        raise ValueError("Profile language_mix_options do not match the current review contract")
    if region == "southwest" and profile.get("scope_version") != "chuanyu_handi_v1":
        raise ValueError("Southwest batches must explicitly use the current Chuanyu target scope")
    if meta.get("region") not in (None, region):
        raise ValueError("Metadata region conflicts with --region")
    return profile


def register(region, catalog, meta_path, runtime):
    runtime = Path(runtime).resolve()
    catalog = Path(catalog).resolve(strict=True)
    meta_path = Path(meta_path).resolve(strict=True)
    if not runtime.is_dir():
        raise ValueError("Runtime directory must already exist")
    config_path = runtime / "datasets.json"
    if not config_path.is_file():
        raise ValueError("Runtime datasets.json is missing")
    if not catalog.is_file() or not meta_path.is_file():
        raise ValueError("Catalog and metadata must be regular files")
    # The server uses this same lock during initialization, so it never loads a half-updated pointer.
    with (runtime / ".init.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        config = read_json(config_path)
        datasets = config.get("datasets")
        if not isinstance(datasets, list):
            raise ValueError("Invalid datasets configuration")
        matches = [x for x in datasets if x.get("region") == region]
        if len(matches) != 1:
            raise ValueError("Region must already have exactly one dataset configuration")
        current = matches[0]
        meta = read_json(meta_path)
        profile = profile_for(region, meta, current)
        release = meta.get("release_id")
        if not isinstance(release, str) or not IDENTIFIER.fullmatch(release):
            raise ValueError("release_id must contain 1–100 ASCII letters, digits, underscores or hyphens")
        parent = runtime / "batches" / region
        parent.mkdir(parents=True, exist_ok=True)
        destination = parent / release
        staged = Path(tempfile.mkdtemp(prefix=".register-", dir=parent))
        try:
            source_meta_sha = sha256(meta_path)
            before = catalog.stat()
            source_hash = hashlib.sha256()
            ids = set()
            audio_paths = set()
            count = 0
            allowed_roots = roots_for(runtime)

            def reject(value):
                raise ValueError(f"Non-finite JSON value: {value}")

            with catalog.open("rb") as source, (staged / "catalog.jsonl").open("w") as output:
                for line_no, raw in enumerate(source, 1):
                    source_hash.update(raw)
                    if not raw.strip():
                        continue
                    item = json.loads(raw, parse_constant=reject)
                    identity = item.get("id")
                    if not isinstance(identity, str) or not IDENTIFIER.fullmatch(identity) or identity in ids:
                        raise ValueError(f"Invalid or duplicate item ID at line {line_no}")
                    if not isinstance(item.get("audio_sha256"), str) or not HEX.fullmatch(
                        item["audio_sha256"]
                    ):
                        raise ValueError(f"Missing decoded PCM SHA256 at line {line_no}")
                    duration = item.get("duration")
                    if (
                        type(duration) not in (int, float)
                        or not math.isfinite(duration)
                        or not 0 < duration <= 60
                    ):
                        raise ValueError(f"Invalid bounded clip duration at line {line_no}")
                    variants = item.get("audio_variants")
                    if not isinstance(variants, dict) or "final" not in variants:
                        raise ValueError(f"Missing final audio variant at line {line_no}")
                    for name, desc in variants.items():
                        if not IDENTIFIER.fullmatch(name) or not isinstance(desc, dict):
                            raise ValueError(f"Invalid audio variant at line {line_no}")
                        p = Path(desc.get("path", ""))
                        if not p.is_absolute():
                            raise ValueError(f"Audio path must be absolute at line {line_no}")
                        if p not in audio_paths:
                            if not p.is_file():
                                raise ValueError(f"Audio file is unavailable at line {line_no}: {p}")
                            if not any(p.resolve().is_relative_to(root) for root in allowed_roots):
                                raise ValueError(
                                    f"Audio path is outside this service's allowed roots at line {line_no}"
                                )
                            audio_paths.add(p)
                        if not isinstance(desc.get("file_sha256"), str) or not HEX.fullmatch(
                            desc["file_sha256"]
                        ):
                            raise ValueError(f"Audio variant requires a container SHA256 at line {line_no}")
                        if desc.get("pcm_sha256") is not None and (
                            not isinstance(desc["pcm_sha256"], str) or not HEX.fullmatch(desc["pcm_sha256"])
                        ):
                            raise ValueError(f"Invalid audio variant PCM SHA256 at line {line_no}")
                        start, end = desc.get("start"), desc.get("end")
                        if (start is None) != (end is None):
                            raise ValueError(f"Incomplete crop bounds at line {line_no}")
                        if start is not None and (
                            any(type(v) not in (int, float) or not math.isfinite(v) for v in (start, end))
                            or not 0 <= start < end
                            or end - start > 60
                        ):
                            raise ValueError(f"Invalid crop bounds at line {line_no}")
                        variant_duration = desc.get("duration", duration)
                        if (
                            type(variant_duration) not in (int, float)
                            or not math.isfinite(variant_duration)
                            or not 0 < variant_duration <= 60
                        ):
                            raise ValueError(f"Invalid variant duration at line {line_no}")
                    if not item.get("scene"):
                        item["scene"] = "场景待核验"
                        item.setdefault("scene_verified", False)
                        item.setdefault(
                            "scene_evidence", {"basis": "not_provided", "verified_by_listening": False}
                        )
                    if not isinstance(item["scene"], str) or len(item["scene"]) > 100:
                        raise ValueError(f"Invalid scene label at line {line_no}")
                    output.write(json.dumps(item, ensure_ascii=False, allow_nan=False) + "\n")
                    ids.add(identity)
                    count += 1
            after = catalog.stat()
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_dev,
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
            ):
                raise ValueError("Source catalog changed while being registered")
            if not count:
                raise ValueError("Empty catalogs cannot be registered")
            if meta.get("total") is not None and meta["total"] != count:
                raise ValueError("Metadata total does not match catalog row count")
            input_hash = source_hash.hexdigest()
            if meta.get("catalog_sha256") and meta["catalog_sha256"] != input_hash:
                raise ValueError("Metadata catalog_sha256 does not match source catalog")
            if sha256(meta_path) != source_meta_sha:
                raise ValueError("Source metadata changed while being registered")
            # A repeated registration is safe only for the exact same original inputs.
            if destination.exists():
                prior = read_json(destination / "registration.json")
                if (
                    prior.get("input_catalog_sha256") != input_hash
                    or prior.get("input_meta_sha256") != source_meta_sha
                ):
                    raise ValueError(
                        "This release_id is already archived with different input; use a new immutable release ID"
                    )
                if read_json(destination / "catalog_meta.json")["profile"] != profile:
                    raise ValueError(
                        "Archived profile differs; use a new release ID when changing the review scope"
                    )
            else:
                current_meta = read_json(current["meta_path"])
                if current_meta.get("release_id") == release:
                    raise ValueError(
                        "The current release_id is already registered outside the batch archive; use a new release ID for a new batch"
                    )
                normalized = dict(meta)
                normalized.update(
                    region=region,
                    profile=profile,
                    total=count,
                    catalog_sha256=sha256(staged / "catalog.jsonl"),
                    source_catalog_path=str(catalog),
                    source_catalog_sha256=input_hash,
                    source_meta_path=str(meta_path),
                    source_meta_sha256=source_meta_sha,
                )
                write_json(staged / "catalog_meta.json", normalized)
                write_json(
                    staged / "registration.json",
                    {
                        "registered_at": datetime.now().astimezone().isoformat(),
                        "region": region,
                        "release_id": release,
                        "total": count,
                        "input_catalog_path": str(catalog),
                        "input_meta_path": str(meta_path),
                        "input_catalog_sha256": input_hash,
                        "input_meta_sha256": source_meta_sha,
                        "catalog_sha256": normalized["catalog_sha256"],
                        "source_audio_copied": False,
                        "source_audio_note": "Paths and declared hashes validated; playback performs frozen container-hash verification.",
                    },
                )
                staged.rename(destination)
            replacement = {
                **current,
                "region": region,
                "profile": profile,
                "catalog_path": str(destination / "catalog.jsonl"),
                "meta_path": str(destination / "catalog_meta.json"),
            }
            if replacement == current:
                return {
                    "registered": True,
                    "already_current": True,
                    "region": region,
                    "release_id": release,
                    "total": count,
                    "archive": str(destination),
                    "server_restart_required": False,
                }
            backup_dir = runtime / "config_backups"
            backup_dir.mkdir(exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            backup = backup_dir / f"datasets-{stamp}-{sha256(config_path)[:12]}.json"
            shutil.copy2(config_path, backup)
            updated = {**config, "datasets": [replacement if x["region"] == region else x for x in datasets]}
            temporary = runtime / "datasets.json.register.tmp"
            write_json(temporary, updated)
            temporary.replace(config_path)
            return {
                "registered": True,
                "already_current": False,
                "region": region,
                "release_id": release,
                "total": count,
                "archive": str(destination),
                "config_backup": str(backup),
                "legacy_db_preserved": replacement.get("legacy_db_path") == current.get("legacy_db_path"),
                "existing_tasks_modified": False,
                "server_restart_required": True,
                "next_step": "Restart the workbench service, then publish a new task in the developer UI.",
            }
        finally:
            if staged.exists():
                shutil.rmtree(staged)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--region", required=True, choices=REGIONS)
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument("--meta", required=True, type=Path)
    parser.add_argument(
        "--runtime",
        type=Path,
        default=CODE / "runtime",
        help="Existing shared runtime; defaults to this workbench runtime",
    )
    args = parser.parse_args()
    try:
        result = register(args.region, args.catalog, args.meta, args.runtime)
    except (ValueError, OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        parser.exit(2, f"Registration failed: {exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
