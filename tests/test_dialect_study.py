"""Exercise blind import and score conversion entirely with generated data."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import run
from scripts import dialect_study as study
import server


def sample_pack(root):
    sample = root / "sample.wav"
    run.sample(sample, 440)
    other = root / "other.wav"
    run.sample(other, 330)
    (root / "scripts").mkdir()
    (root / "scripts/score_responses_reference.py").write_text("# test input, not executed")
    (root / "manifests/admin_answer_key").mkdir(parents=True)
    for name, short in study.CODES.items():
        run.write(root / f"manifests/admin_answer_key/{name}_answer_key.json", {"fixture": 1})
        audio = f"audio/{name}"
        rows = []
        for n in range(1, 101):
            qid = f"m1_{short}_q{n:03}"
            ref = f"{audio}/refs/ref_{short}_{(n - 1) % 35 + 1:03}.wav"
            q = dict(
                dialect=name,
                target_text="合成测试音",
                question_index=n,
                question_id=qid,
                module="module1_single_blind",
                question_template="m1_full_5dim",
                eval_audio=f"{audio}/module1_single/{qid}.wav",
                eval_duration_s=0.75,
                ref_audio=ref,
                ref_duration_s=0.75,
                unrelated="ignored",
                triplet_group_id="ignored",
                pair_group_id="ignored",
                hidden_source="ignored",
            )
            rows.append(q)
            for key in ("eval_audio", "ref_audio"):
                path = root / q[key]
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_bytes((other if key == "ref_audio" else sample).read_bytes())
        dest = root / "manifests" / "volunteer_blind" / f"{name}_blind_questions.json"
        dest.parent.mkdir(exist_ok=True, parents=True)
        run.write(
            dest,
            dict(
                schema_version="2.0",
                dialect=name,
                evaluation_format="unified_single_clip_5dim",
                total_questions=100,
                questions=rows,
            ),
        )


def submit_sample(app, codes, region, answer, version="demo-v1"):
    base = f"/api/projects/dialect-{region}"

    def login(role):
        c = app.test_client()
        auth = c.post("/api/login", json=dict(reviewer="test/one", passcode=codes[role]))
        c.environ_base["HTTP_X_WORKBENCH_SESSION"] = auth.json["client_session_token"]
        return c

    c = login("annotator")
    c.put(
        base + "/enrollment",
        json=dict(version=version, native_proficiency="native_daily_speaker", headphones_confirmed=True),
    )
    for n in range(1, 101):
        url = f"{base}/items/{n}"
        item = c.get(url).json
        listen = sum(round(t["duration"] * 1000) for t in item["tracks"])
        data = dict(
            version=version,
            revision=0,
            heard=[t["id"] for t in item["tracks"]],
            confirm=True,
            values=answer(n),
            listen_ms=listen,
            elapsed_ms=max(listen + 2000, 9900),
        )
        if not c.put(url, json=data).json.get("done"):
            raise AssertionError(f"Question {n} failed")
    return login("developer").get(base + "/export").json


def sample_answer(n):
    values = dict(
        dialect_authenticity=3,
        naturalness=5,
        speaker_similarity=4,
        word_accuracy="B_dialect_equiv",
        real_vs_ai_guess="unsure",
    )
    if n > 70:
        values["defect_tags"] = ["mandarin_leak"]
    return values


class StudyTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ready = self.root / "ready"
        sample_pack(self.root)
        self.enterContext(patch.object(study, "SCORER", study.sha(b"# test input, not executed")))

    def test_wrong_program_blocked_before_release(self):
        (self.root / "scripts/score_responses_reference.py").write_text("changed")
        with self.assertRaisesRegex(ValueError, "未经核准"):
            study.prepare(self.root, self.ready)
        self.assertFalse(self.ready.exists())

    def test_blind_import_rejects_swapped_audio_and_partial_output(self):
        manifest = self.root / "manifests/volunteer_blind/chuanyu_blind_questions.json"
        doc = json.loads(manifest.read_text())
        q = doc["questions"][70]
        q["ref_audio"], q["eval_audio"] = q["eval_audio"], q["ref_audio"]
        run.write(manifest, doc)
        with self.assertRaises(ValueError):
            study.prepare(self.root, self.ready)
        self.assertFalse(self.ready.exists())

    def test_reject_legacy_or_mixed_pack(self):
        manifest = self.root / "manifests/volunteer_blind/shanghai_blind_questions.json"
        doc = json.loads(manifest.read_text())
        for change in (
            {"schema_version": "1.0"},
            {"module2_questions": []},
            {"total_questions": 70},
            {"questions": doc["questions"][:70]},
        ):
            with self.subTest(fields=tuple(change)), self.assertRaises(ValueError):
                run.write(manifest, doc | change)
                study.prepare(self.root, self.ready)
        for change in (
            {"question_index": 71},
            {"question_id": "m2_sh_p030"},
            {"question_template": "m2_mode_head_to_head"},
            {"pair_index": 30},
            {"audio_A": "unexpected.wav"},
        ):
            with self.subTest(fields=tuple(change)), self.assertRaises(ValueError):
                rows = doc["questions"]
                run.write(manifest, doc | {"questions": rows[:-1] + [rows[-1] | change]})
                study.prepare(self.root, self.ready)
        self.assertFalse(self.ready.exists())

    def test_export_from_real_api_with_synthetic_package(self):
        counts = study.prepare(self.root, self.ready)
        self.assertEqual(counts, {k: 135 for k in study.CODES})
        source = self.ready / "shanghai"
        for name, short in study.CODES.items():
            rows = [
                json.loads(line) for line in (self.ready / name / "manifest.jsonl").read_text().splitlines()
            ]
            self.assertEqual(len(rows), 100)
            for n, row in enumerate(rows, 1):
                self.assertEqual(set(row), {"id", "question_template", "target_text", "tracks"})
                self.assertEqual(row["id"], f"m1_{short}_q{n:03}")
                self.assertEqual(row["question_template"], "m1_full_5dim")
                self.assertEqual([t["id"] for t in row["tracks"]], ["ref", "eval"])
        self.assertEqual(set(json.loads((source / "release.json").read_text())), {"digest", "proof"})
        self.assertEqual(len(list(source.iterdir())), 135 + 2)
        self.assertTrue(
            all(not f.is_symlink() and not f.stat().st_mode & 0o077 for f in self.ready.rglob("*"))
        )
        runtime = self.root / "demo"
        runtime.mkdir()
        codes = run.setup_demo(runtime, only="dialect-shanghai", data=source)
        app = server.create_app(runtime, allowed_audio_roots=[runtime])
        doc = submit_sample(app, codes, "shanghai", sample_answer)
        answers = doc["answers"]
        answers.extend([dict(answers[0], role="developer"), dict(answers[0], reviewer="other", done=False)])
        file = self.root / "export.json"
        out = self.root / "scoring"
        run.write(file, doc)
        self.assertEqual(study.export([file], out, self.root), {"complete": 1, "incomplete_or_ineligible": 1})
        sub_file = next(out.glob("*.json"))
        audit = json.loads((out / "audit.txt").read_text())
        self.assertEqual(audit["responses"], {sub_file.name: study.sha(sub_file.read_bytes())})
        self.assertEqual(audit["dialects"]["shanghai"]["export_sha256"], study.sha(file.read_bytes()))
        sub = json.loads(sub_file.read_text())
        self.assertEqual(sub["total_elapsed_sec"], 990)
        self.assertNotIn("module1_responses", sub)
        self.assertNotIn("module2_responses", sub)
        self.assertEqual(len(sub["responses"]), 100)
        for n, row in enumerate(sub["responses"], 1):
            self.assertEqual(
                row, dict(question_id=f"m1_sh_q{n:03}", listen_ms=1500, defect_tags=[]) | sample_answer(n)
            )
        self.assertNotIn("track_map", str(sub))
        with self.assertRaises(ValueError):
            study.export([file], out, self.root)
        with self.assertRaises(ValueError):
            study.export([file, file], self.root / "another", self.root)
        # Same names, same durations, distinct samples. Changing either the source
        # files or the order actually presented online must prevent scoring.
        stem = self.root / "audio/shanghai"
        a, b = stem / "refs/ref_sh_001.wav", stem / "module1_single/m1_sh_q071.wav"
        raw_a, raw_b = a.read_bytes(), b.read_bytes()
        self.assertNotEqual(raw_a, raw_b)
        self.assertEqual(len(raw_a), len(raw_b))
        a.write_bytes(raw_b)
        b.write_bytes(raw_a)
        with self.assertRaisesRegex(ValueError, "批次"):
            study.export([file], self.root / "other-pack", self.root)
        a.write_bytes(raw_a)
        b.write_bytes(raw_b)
        for changed in (
            "manifests/admin_answer_key/shanghai_answer_key.json",
            "scripts/score_responses_reference.py",
            "manifests/volunteer_blind/shanghai_blind_questions.json",
        ):
            path = self.root / changed
            original = path.read_bytes()
            path.write_bytes(original + b" ")
            with self.assertRaisesRegex(ValueError, "批次"):
                study.export([file], self.root / "changed", self.root)
            self.assertFalse((self.root / "changed").exists())
            path.write_bytes(original)
        run.write(file, dict(doc, content_digest="0" * 64))
        with self.assertRaisesRegex(ValueError, "批次"):
            study.export([file], self.root / "stale-manifest", self.root)
        ref, target = answers[70]["track_map"]
        ref["sha256"], target["sha256"] = target["sha256"], ref["sha256"]
        run.write(file, doc)
        with self.assertRaisesRegex(ValueError, "音频内容"):
            study.export([file], self.root / "swapped", self.root)
        ref["sha256"], target["sha256"] = target["sha256"], ref["sha256"]
        answers[70]["track_map"].reverse()
        run.write(file, doc)
        with self.assertRaises(ValueError):
            study.export([file], self.root / "wrong-order", self.root)
