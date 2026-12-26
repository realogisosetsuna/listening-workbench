#!/usr/bin/env python3
"""Run a disposable loopback demo. No reads or writes to deployment state."""

import argparse
import hashlib
import json
import math
from pathlib import Path
import secrets
import struct
from tempfile import TemporaryDirectory
import wave

from core.contract import validate_task
from core.dialect import SINGLE, TURING, PAIRED
from core.emotion import review as emotion_review

HERE = Path(__file__).resolve().parent
ROLES = ("developer", "annotator", "listener")


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def lines(path, values):
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in values), encoding="utf-8")


def sample(path, frequency):
    """Soft test signal with short fades. Never copy real recordings to the demo."""
    rate = 24000
    length = rate * 3 // 4
    frames = bytearray()
    for i in range(length):
        gain = min(1.0, i / 500, (length - i) / 500)
        x = gain * 2100 * math.sin(math.tau * i * frequency / rate)
        frames.extend(struct.pack("<h", int(x)))
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, rate, length, "NONE", "not compressed"))
        wav.writeframes(frames)
    return {
        "path": str(path),
        "duration": length / rate,
        "file_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "pcm_sha256": hashlib.sha256(frames).hexdigest(),
    }


def legacy(root, variants):
    catalog, datasets, seeds = [], [], []
    for task, part in emotion_review.PARTS.items():
        ids = []
        for i in range(2):
            uid = f"part{part}-demo-{i}"
            ids.append(uid)
            tracks = {"final": variants[i]}
            if part == 1:
                tracks.update(A=variants[2], B=variants[3])
            descs = [{"id": c, "text": f"演示描述 {c.upper()}"} for c in "abcd"] if part == 2 else []
            catalog.append(
                dict(
                    id=uid,
                    audio_sha256=variants[i]["pcm_sha256"],
                    duration=0.75,
                    audio_variants=tracks,
                    emotion=dict(part=part, lang="zh", descs=descs),
                )
            )
        seeds.append(
            dict(
                id=task,
                region="emotion",
                title=f"情感听审 · 第 {part} 部分（合成测试音）",
                status="published",
                show_asr=False,
                listener_visible=True,
                item_ids=ids,
            )
        )
    dialect = [
        dict(
            id="demo",
            audio_sha256=variants[0]["pcm_sha256"],
            duration=0.75,
            audio_variants={"final": variants[0]},
            scene="演示",
            texts={"final": "合成测试音"},
        )
    ]
    seeds.append(
        dict(
            id="dialect-demo",
            region="tianjin",
            title="方言听辨 · 合成测试音",
            status="published",
            show_asr=False,
            listener_visible=True,
            item_ids=["demo"],
        )
    )
    for region, items in [("emotion", catalog), ("tianjin", dialect)]:
        meta = root / (region + ".json")
        listing = root / (region + ".jsonl")
        write(meta, dict(release_id="demo-v1"))
        lines(listing, items)
        datasets.append(dict(region=region, catalog_path=str(listing), meta_path=str(meta)))
    write(root / "datasets.json", {"datasets": datasets})
    write(root / "seed_tasks.json", {"tasks": seeds})


def setup_demo(root, *, only=None, data=None):
    """Generate an isolated runtime in a new, empty directory."""
    root = Path(root).resolve()
    if any(root.iterdir()):
        raise ValueError("Demo directory must be empty")
    if data and not only:
        raise ValueError("--data requires --project")
    codes = {role: secrets.token_urlsafe(15) for role in ROLES}
    write(
        root / "credentials.json",
        dict(
            version=1,
            session_secret=secrets.token_hex(32),
            codes=[dict(id=r, role=r, regions=["tianjin", "emotion"], passcode=codes[r]) for r in ROLES],
        ),
    )
    folder = root / "signals"
    folder.mkdir()
    tones = [sample(folder / f"signal-{i}.wav", hz) for i, hz in enumerate((260, 350, 430, 520, 570))]
    legacy(root, tones)
    projects = {}
    # Discover every example, including segment, without a hard-coded registry.
    for spec in sorted((HERE / "evaluations").glob("*/task.json")):
        slug = spec.parent.name
        if slug.startswith("_") or (only and slug != only):
            continue
        task = json.loads(spec.read_text(encoding="utf-8"))
        validate_task(task)
        if data:
            source = Path(data).resolve(strict=True)
        else:
            source = root / slug
            source.mkdir()
            roles = {r for s in task.get("steps", []) for r in s["listen"]}
            kinds = {f["kind"] for s in task.get("steps", []) for f in s["fields"]}
            if kinds & {"pick", "rank", "each_scale"}:
                roles.add("candidate")
            layout = [r for r in ("target", "reference") if r in roles]
            if "candidate" in roles:
                layout.extend(["candidate"] * (4 if "rank" in kinds else 2))
            layout = layout or ["target"]
            for clip in folder.glob("*.wav"):
                (source / clip.name).write_bytes(clip.read_bytes())
            rows = [
                dict(
                    id=f"q{i + 1}",
                    tracks=[
                        dict(id=f"source{j}", role=role, path=f"signal-{(i + j) % len(tones)}.wav")
                        for j, role in enumerate(layout)
                    ],
                )
                for i in range(3)
            ]
            if task.get("renderer") == "dialect":
                rows = []
                for i, template in enumerate((SINGLE, TURING, PAIRED)):
                    roles = [("ref", "reference")]
                    roles += (
                        [("eval", "target")]
                        if template == SINGLE
                        else [("A", "candidate"), ("B", "candidate")]
                    )
                    rows.append(
                        dict(
                            id=f"demo-{i}",
                            question_template=template,
                            target_text="这是一句示例文本。演示音是合成提示音，仅供测试界面。",
                            tracks=[
                                dict(id=key, role=role, path=f"signal-{i + j}.wav")
                                for j, (key, role) in enumerate(roles)
                            ],
                        )
                    )
            lines(source / "manifest.jsonl", rows)
        projects[slug] = dict(root=str(source), version="demo-v1", codes=list(ROLES), listener_visible=True)
    if only and only not in projects:
        raise ValueError("Unknown project")
    write(root / "projects.json", projects)
    return codes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dev", action="store_true", required=True)
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument("--project")
    parser.add_argument("--data", type=Path)
    args = parser.parse_args()
    from server import create_app
    from waitress import serve

    with TemporaryDirectory(prefix="listening-demo-") as root:
        codes = setup_demo(root, only=args.project, data=args.data)
        app = create_app(root, allowed_audio_roots=[root], yield_report_dir=Path(root) / "empty")
        print(f"本地演示 http://127.0.0.1:{args.port}/   退出后测试答卷自动丢弃。", flush=True)
        for name, value in codes.items():
            print(f"{name:<11} {value}", flush=True)
        serve(app, host="127.0.0.1", port=args.port, threads=6)


if __name__ == "__main__":
    main()
