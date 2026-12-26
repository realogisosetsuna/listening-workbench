"""Prepare a private blind-only release, or convert workbench exports for offline scoring."""

import argparse
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import dialect
from core.contract import identifier, text
from core.dialect import CODES, expected
from core.projects import MAX_AUDIO_BYTES, pcm, read_beneath


class InputError(ValueError):
    """Safe to display without echoing private input."""


def check(condition, reason):
    if not condition:
        raise InputError(reason)


@contextmanager
def destination(out):
    """Build outside Git and expose only a complete release, with restrictive permissions."""
    check(not out.exists() and not out.is_symlink(), "请指定新的输出目录")
    check(not out.resolve().is_relative_to(ROOT), "请将私有数据存放在仓库外")
    with TemporaryDirectory(dir=out.parent) as temp:
        data = Path(temp) / "ready"
        data.mkdir(mode=0o700)
        yield data
        check(not out.exists() and not out.is_symlink(), "输出目录已存在")
        data.rename(out)


def write(path, data):
    with path.open("xb") as f:
        path.chmod(0o600)
        f.write(data)


def import_questions(pkg, region, target):
    doc = json.loads(read_beneath(pkg, f"manifests/volunteer_blind/{region}_blind_questions.json", 8 << 20))
    check(doc["schema_version"] == "1.0" and doc["dialect"] == region, "题单版本或方言不匹配")
    first, second = doc["module1_questions"], doc["module2_questions"]
    check(len(first) == 70 and len(second) == 30, "题量不符")
    durations = {}
    rows = []
    for n, q in enumerate(first + second, 1):
        qid, template, layout = expected(region, n)
        check(
            q["dialect"] == region
            and type(q["question_index"]) is int
            and q["question_index"] == n
            and q["question_id"] == qid
            and q["question_template"] == template
            and text(q["target_text"], 4000),
            f"{region} 第 {n} 题的题号、题型或文本错误",
        )
        prefix = f"audio/{region}/"
        ref = q["ref_audio"]
        check(re.fullmatch(prefix + rf"refs/ref_{CODES[region]}_[0-9]{{3}}\.wav", ref), "参考音路径错误")
        clips = [(ref, q["ref_duration_s"])]
        if n <= 70:
            check(q["eval_audio"] == prefix + f"module1_single/{qid}.wav", "待评音频不匹配")
            clips.append((q["eval_audio"], q["eval_duration_s"]))
        else:
            check(type(q["pair_index"]) is int and q["pair_index"] == n - 70, "对比题序号不匹配")
            for side in ("A", "B"):
                source = q["audio_" + side]
                check(source == prefix + f"module2_paired/{qid}_{side}.wav", "A/B 音频位置不匹配")
                clips.append((source, q[f"audio_{side}_duration_s"]))
        tracks = []
        for (path, duration), (key, role) in zip(clips, layout, strict=True):
            name = Path(path).name
            if name not in durations:
                raw = read_beneath(pkg, path, MAX_AUDIO_BYTES)
                params, _ = pcm(raw)
                check(params.framerate == 24000 and params.nchannels == 1, "音频需为 24 kHz 单声道")
                durations[name] = params.nframes / params.framerate
                write(target / name, raw)
            check(abs(durations[name] - duration) <= 0.01, "音频时长与题单不符")
            tracks.append(dict(id=key, role=role, path=name))
        rows.append(dict(id=qid, question_template=template, target_text=q["target_text"], tracks=tracks))
    write(target / "manifest.jsonl", "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows).encode())
    return len(durations)


def prepare(pkg, out):
    with destination(out) as ready:
        counts = {}
        for region in CODES:
            target = ready / region
            target.mkdir(mode=0o700)
            counts[region] = import_questions(pkg.resolve(strict=True), region, target)
    return counts


def submission(region, version, reviewer, rows):
    """Revalidate locked answers against the same contract used for submission."""
    check(text(reviewer, 64), "参与者代号无效")
    responses = []
    total = 0
    for n, row in enumerate(sorted(rows, key=lambda r: r["number"]), 1):
        qid, template, layout = expected(region, n)
        check(
            type(row["number"]) is int and row["number"] == n and row["item"] == qid,
            "题号重复、缺失或顺序错误",
        )
        tracks = row["track_map"]
        check([(t["source"], t["role"]) for t in tracks] == layout, "播放顺序与盲测题单不符")
        check(len({t["id"] for t in tracks}) == len(tracks), "音轨身份重复")
        state = row["state"]
        timings = {k: state[k] for k in ("elapsed_ms", "listen_ms")}
        result = dialect.save(
            dialect.steps_for(template),
            [dict(t, duration=0) for t in tracks],
            dict(index=0, heard=[], locked={}, draft={}),
            dict(values=state["locked"], heard=state["heard"], confirm=True, **timings),
        )
        total += result["elapsed_ms"]
        values = result["locked"]
        if template == dialect.SINGLE:
            values.setdefault("defect_tags", [])
        responses.append(dict(question_id=qid, listen_ms=result["listen_ms"], **values))
    token = hashlib.sha256(json.dumps([region, version, reviewer]).encode()).hexdigest()[:24]
    latest = max(datetime.fromisoformat(r["updated_at"]) for r in rows)
    return dict(
        submission_id=f"sub_{region}_{token}",
        rater_id=reviewer,
        dialect=region,
        native_proficiency=rows[0]["native_proficiency"],
        headphones_confirmed=True,
        total_elapsed_sec=total / 1000,
        submitted_at=latest.isoformat(),
        module1_responses=responses[:70],
        module2_responses=responses[70:],
    )


def export(files, out):
    """One snapshot per dialect, one JSON per complete eligible participant."""
    seen = set()
    count = skipped = 0
    with destination(out) as ready:
        for file in files:
            doc = json.loads(file.read_text(encoding="utf-8"))
            project, version = doc["project"], doc["version"]
            check(project in dialect.PROJECTS and identifier(version), "不是方言听测项目或版本无效")
            check(project not in seen, "每种方言只能提供一份版本快照")
            seen.add(project)
            groups = defaultdict(list)
            for row in doc["answers"]:
                if row["role"] == "annotator":
                    groups[row["reviewer"]].append(row)
            for reviewer, rows in groups.items():
                if not (
                    len(rows) == 100
                    and rows[0]["native_proficiency"] in dialect.PROFICIENCIES
                    and all(
                        r["done"] is True
                        and r["headphones_confirmed"] is True
                        and r["native_proficiency"] == rows[0]["native_proficiency"]
                        for r in rows
                    )
                ):
                    skipped += 1
                    continue
                sub = submission(project.removeprefix("dialect-"), version, reviewer, rows)
                write(ready / (sub["submission_id"] + ".json"), json.dumps(sub, ensure_ascii=False).encode())
                count += 1
    return {"complete": count, "incomplete_or_ineligible": skipped}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    load = commands.add_parser("prepare", help="Copy only referenced WAVs and volunteer questions")
    load.add_argument("--pkg-root", required=True, type=Path)
    convert = commands.add_parser("export", help="Prepare complete volunteer submissions for scoring")
    convert.add_argument("files", nargs="+", type=Path)
    for command in (load, convert):
        command.add_argument(
            "--out", type=Path, required=True, help="New private directory outside the repository"
        )
    args = parser.parse_args()
    try:
        result = (
            prepare(args.pkg_root, args.out) if args.command == "prepare" else export(args.files, args.out)
        )
    except (KeyError, ValueError, TypeError, OSError, IndexError, AttributeError, OverflowError) as error:
        # Do not print identities, target text or paths from private input.
        message = str(error) if isinstance(error, InputError) else "请核对输入文件、数据格式和输出目录权限"
        parser.error(message)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
