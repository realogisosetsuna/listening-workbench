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
from scripts.score_dialect import SCORER
from core.projects import MAX_AUDIO_BYTES, pcm, proof, read_beneath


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


def sha(data):
    return hashlib.sha256(data).hexdigest()


def import_questions(pkg, region, target=None):
    # Only the trusted offline adapter can access the whole package. Do not import
    # or execute the grading script, decode the key, or copy either into the release.
    blind = read_beneath(pkg, f"manifests/volunteer_blind/{region}_blind_questions.json", 8 << 20)
    doc = json.loads(blind)
    check(doc["schema_version"] == "1.0" and doc["dialect"] == region, "题单版本或方言不匹配")
    first, second = doc["module1_questions"], doc["module2_questions"]
    check(len(first) == 70 and len(second) == 30, "题量不符")
    durations, hashes = {}, {}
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
                check(len(raw) == 44 + params.nframes * 2, "请移除 WAV 附加数据")
                durations[name] = params.nframes / params.framerate
                hashes[name] = sha(raw)
                if target is not None:
                    write(target / name, raw)
            check(abs(durations[name] - duration) <= 0.01, "音频时长与题单不符")
            tracks.append(dict(id=key, role=role, path=name))
        rows.append(dict(id=qid, question_template=template, target_text=q["target_text"], tracks=tracks))
    manifest = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows).encode()
    evidence = dict(
        blind_sha256=sha(blind),
        answers_sha256=sha(
            read_beneath(pkg, f"manifests/admin_answer_key/{region}_answer_key.json", 8 << 20)
        ),
        scorer_sha256=sha(read_beneath(pkg, "scripts/score_responses_reference.py", 1 << 20)),
        content_digest=sha(manifest),
    )
    check(evidence["scorer_sha256"] == SCORER, "批次计分程序未经核准")
    # The manifest fixes question IDs, target text, templates and track positions.
    # Bind ordered WAV bytes too, so replacing files under unchanged names is detected.
    ordered = [[hashes[t["path"]] for t in item["tracks"]] for item in rows]
    digest = sha(json.dumps([evidence, ordered], sort_keys=True, separators=(",", ":")).encode())
    if target is not None:
        write(target / "manifest.jsonl", manifest)
        seal = proof(digest, manifest, (h for group in ordered for h in group))
        write(target / "release.json", json.dumps(dict(digest=digest, proof=seal)).encode())
    return dict(evidence, release_digest=digest), rows, durations, hashes


def prepare(pkg, out):
    with destination(out) as ready:
        counts = {}
        for region in CODES:
            target = ready / region
            target.mkdir(mode=0o700)
            _, _, durations, _ = import_questions(pkg.resolve(strict=True), region, target)
            counts[region] = len(durations)
    return counts


def submission(region, version, reviewer, rows, items, durations, hashes):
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
        paths = [t["path"] for t in items[n - 1]["tracks"]]
        check([t["sha256"] for t in tracks] == [hashes[path] for path in paths], "音频内容或 A/B 顺序不匹配")
        state = row["state"]
        timings = {k: state[k] for k in ("elapsed_ms", "listen_ms")}
        result = dialect.save(
            dialect.steps_for(template),
            [dict(t, duration=durations[path]) for t, path in zip(tracks, paths, strict=True)],
            dict(index=0, heard=[], locked={}, draft={}),
            dict(
                values=state["locked"],
                heard=state["heard"],
                confirm=True,
                **timings,
                **({"candidate_ids": [t["id"] for t in tracks[1:]]} if n > 70 else {}),
            ),
        )
        if n > 70:
            check(state.get("by_track") == result["by_track"], "匿名音轨与作答方向不符")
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


def export(files, out, pkg):
    """One snapshot per dialect, one JSON per complete eligible participant."""
    audit = dict(dialects={}, responses={})
    count = skipped = 0
    with destination(out) as ready:
        for file in files:
            raw = file.read_bytes()
            doc = json.loads(raw)
            project, version = doc["project"], doc["version"]
            check(project in dialect.PROJECTS and identifier(version), "不是方言听测项目或版本无效")
            region = project.removeprefix("dialect-")
            check(region not in audit["dialects"], "每种方言只能提供一份版本快照")
            evidence, items, durations, hashes = import_questions(pkg.resolve(strict=True), region)
            for key in ("release_digest", "content_digest"):
                check(evidence[key] == doc.get(key), "评分包、题单或音频与发布批次不符")
            scorer = evidence.pop("scorer_sha256")
            check(audit.setdefault("scorer_sha256", scorer) == scorer, "评分脚本已发生变化")
            audit["dialects"][region] = dict(evidence, version=version, export_sha256=sha(raw))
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
                sub = submission(region, version, reviewer, rows, items, durations, hashes)
                name = sub["submission_id"] + ".json"
                data = json.dumps(sub, ensure_ascii=False).encode()
                write(ready / name, data)
                audit["responses"][name] = sha(data)
                count += 1
        write(ready / "audit.txt", json.dumps(audit, indent=2, sort_keys=True).encode())
    return {"complete": count, "incomplete_or_ineligible": skipped}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    load = commands.add_parser("prepare", help="Copy only referenced WAVs and volunteer questions")
    convert = commands.add_parser("export", help="Prepare complete volunteer submissions for scoring")
    convert.add_argument("files", nargs="+", type=Path)
    for command in (load, convert):
        command.add_argument("--pkg-root", required=True, type=Path)
        command.add_argument(
            "--out", type=Path, required=True, help="New private directory outside the repository"
        )
    args = parser.parse_args()
    try:
        result = (
            prepare(args.pkg_root, args.out)
            if args.command == "prepare"
            else export(args.files, args.out, args.pkg_root)
        )
    except (KeyError, ValueError, TypeError, OSError, IndexError, AttributeError, OverflowError) as error:
        # Do not print identities, target text or paths from private input.
        message = str(error) if isinstance(error, InputError) else "请核对输入文件、数据格式和输出目录权限"
        parser.error(message)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
