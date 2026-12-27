"""Offline only. Execute exactly the reviewed bytes on a private copy of validated inputs."""

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

SCORER = "d7ef61c87a7ac6753d31d9387a90807fd914e8db8fe38903cfce68bbad40131f"


def require(condition):
    if not condition:
        raise ValueError("计分脚本、材料批次、答卷或输出路径未通过核对")


def verified(path, digest):
    require(path.is_file() and not path.is_symlink())
    data = path.read_bytes()
    require(hashlib.sha256(data).hexdigest() == digest)
    return data


def validate_key(doc, region):
    """Reject incomplete or mislabelled keys before the scorer builds its ID map."""
    prefix = {"shanghai": "sh", "tianjin": "tj", "chuanyu": "cy"}[region]
    require(doc["schema_version"] == "2.0" and doc["evaluation_format"] == "unified_single_clip_5dim")
    require(doc["dialect"] == region and doc["total_questions"] == 100)
    rows = doc["answer_key"]
    require(isinstance(rows, list) and len(rows) == 100)
    ids = set()
    counts = Counter()
    for row in rows:
        n = row["question_index"]
        require(row["dialect"] == region and type(n) is int and 1 <= n <= 100)
        require(row["question_id"] == f"m1_{prefix}_q{n:03}" and row["question_id"] not in ids)
        ids.add(row["question_id"])
        source = row["hidden_source"]
        require(row["is_qc"] is (source not in ("GT", "ICL", "XVEC")))
        counts[source, row["qc_type"]] += 1
    require(
        counts
        == {
            ("GT", None): 18,
            ("ICL", None): 38,
            ("XVEC", None): 38,
            ("QC_MANDARIN_GT", "mandarin_low_authenticity_trap"): 3,
            ("QC_WRONG_WORDS", "wrong_words_trap"): 1,
            ("QC_WRONG_WORDS", "late_session_wrong_words_trap"): 1,
            ("QC_WRONG_SPEAKER_AND_WORDS", "wrong_speaker_and_words_trap"): 1,
        }
    )
    return ids


def validate_report(report, regions, submissions):
    """Fail closed if scoring omitted a submission, source, pair or triplet."""
    require(report["schema_version"] == "2.0" and report["evaluation_format"] == "unified_single_clip_5dim")
    logs = report["qc_audit_log"]
    require(len(logs) == report["total_submissions_found"] == len(submissions))
    require({log["submission_id"]: log["dialect"] for log in logs} == submissions)
    passed = Counter(log["dialect"] for log in logs if log["passed_qc"])
    require(report["valid_submissions_after_qc"] == passed.total())
    require(report["rejected_submissions_after_qc"] == len(logs) - passed.total())
    require(report["dialects"].keys() == regions)
    for region, tables in report["dialects"].items():
        n = passed[region]
        require(tables["valid_raters_count"] == n)
        for source, count in (("GT", 18), ("ICL", 38), ("XVEC", 38)):
            for table in ("table1_overall_5dim", "table4_defect_tag_attribution"):
                require(tables[table][source]["n_ratings"] == n * count)
        pairs = tables["table2_paired_icl_vs_xvec_38pairs"]
        require(pairs["overall"]["n_matched_pairs"] == n * 38)
        for first, second in (("mandarin_text", "dialect_text"), ("native_ref", "mandarin_ref")):
            require(pairs[first]["n_matched_pairs"] + pairs[second]["n_matched_pairs"] == n * 38)
        triples = tables["table3_same_speaker_same_sentence_triplets_8groups"]
        require(triples["n_matched_triplets"] == n * 8)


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
        ids = {}
        for region, spec in audit["dialects"].items():
            require(region in ("shanghai", "tianjin", "chuanyu"))
            name = keys / (region + "_answer_key.json")
            key = verified(pkg / name, spec["answers_sha256"])
            ids[region] = validate_key(json.loads(key), region)
            (root / name).write_bytes(key)
        submissions = {}
        for name, digest in files.items():
            require(re.fullmatch(r"sub_[a-z]+_[0-9a-f]{24}\.json", name))
            data = verified(source / name, digest)
            doc = json.loads(data)
            require(doc["dialect"] in audit["dialects"] and doc["submission_id"] + ".json" == name)
            require(isinstance(doc["responses"], list) and len(doc["responses"]) == 100)
            require({r["question_id"] for r in doc["responses"]} == ids[doc["dialect"]])
            submissions[doc["submission_id"]] = doc["dialect"]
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
        validate_report(json.loads(result), audit["dialects"].keys(), submissions)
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
