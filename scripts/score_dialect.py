"""Offline only. Execute exactly the reviewed bytes on a private copy of validated inputs."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

SCORER = "7a6acbb3ae371afc2323aab3df1bc507848564d46336dcb8c51aeecadfe9fb86"


def require(condition):
    if not condition:
        raise ValueError("计分脚本、材料批次、答卷或输出路径未通过核对")


def verified(path, digest):
    require(path.is_file() and not path.is_symlink())
    data = path.read_bytes()
    require(hashlib.sha256(data).hexdigest() == digest)
    return data


def score(pkg, source, report):
    require(not report.resolve().is_relative_to(Path(__file__).resolve().parents[1]))
    require(not report.resolve().is_relative_to(source.resolve()))
    program = verified(pkg / "scripts/score_responses_reference.py", SCORER)
    audit = json.loads((source / "audit.txt").read_bytes())
    require(audit["scorer_sha256"] == SCORER)
    files = audit["responses"]
    require(files and set(files) == {p.name for p in source.glob("*.json")})
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        keys = Path("manifests/admin_answer_key")
        (root / keys).mkdir(parents=True)
        (root / "responses").mkdir()
        for region, spec in audit["dialects"].items():
            require(region in ("shanghai", "tianjin", "chuanyu"))
            name = keys / (region + "_answer_key.json")
            (root / name).write_bytes(verified(pkg / name, spec["answers_sha256"]))
        for name, digest in files.items():
            require(re.fullmatch(r"sub_[a-z]+_[0-9a-f]{24}\.json", name))
            data = verified(source / name, digest)
            doc = json.loads(data)
            require(doc["dialect"] in audit["dialects"] and doc["submission_id"] + ".json" == name)
            (root / "responses" / name).write_bytes(data)
        # No shared imports, user site, deployment environment or shell. Never reopen the supplied script.
        subprocess.run(
            [
                "/usr/bin/bwrap",
                "--unshare-all",
                "--die-with-parent",
                "--new-session",
                "--cap-drop",
                "ALL",
                "--ro-bind",
                "/usr",
                "/usr",
                "--ro-bind",
                "/lib",
                "/lib",
                "--ro-bind",
                "/lib64",
                "/lib64",
                "--bind",
                str(root),
                "/study",
                "--chdir",
                "/study",
                "/usr/bin/python3",
                "-I",
                "-S",
                "-B",
                "-",
                "--pkg-root",
                ".",
                "--responses-dir",
                "responses",
                "--out-json",
                "report.json",
            ],
            input=program,
            env={},
            cwd=root,
            capture_output=True,
            check=True,
            timeout=120,
        )
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(root / "report.json", flags), "rb") as src:
            require(stat.S_ISREG(os.fstat(src.fileno()).st_mode))
            result = src.read((64 << 20) + 1)
            require(len(result) <= 64 << 20)
        require(json.loads(result)["total_submissions_found"] == len(files))
        with os.fdopen(os.open(report, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as dest:
            dest.write(result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pkg-root", required=True, type=Path)
    parser.add_argument("--responses-dir", required=True, type=Path)
    parser.add_argument("--out-json", required=True, type=Path)
    args = parser.parse_args()
    try:
        score(args.pkg_root, args.responses_dir, args.out_json)
    except (ValueError, TypeError, AttributeError, KeyError, OSError, subprocess.SubprocessError):
        parser.error("计分失败，请检查脚本版本、私有目录和完整答卷。如有旧报告，请换用新路径。")
    print("已核对脚本和答卷并生成报告")
