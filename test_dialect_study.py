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
        ref = f"{audio}/refs/ref_{short}_001.wav"
        rows = []
        for n in range(1, 101):
            qid, template, _ = study.expected(name, n)
            q = dict(
                dialect=name,
                target_text="合成测试音",
                question_index=n,
                question_id=qid,
                question_template=template,
                ref_audio=ref,
                ref_duration_s=0.75,
                unrelated="ignored",
            )
            if n <= 70:
                q.update(eval_audio=f"{audio}/module1_single/{qid}.wav", eval_duration_s=0.75)
            else:
                q.update(pair_index=n - 70)
                for side in "AB":
                    q[f"audio_{side}"] = f"{audio}/module2_paired/{qid}_{side}.wav"
                    q[f"audio_{side}_duration_s"] = 0.75
            rows.append(q)
            for key in ("eval_audio", "ref_audio", "audio_A", "audio_B"):
                if key in q:
                    path = root / q[key]
                    path.parent.mkdir(exist_ok=True, parents=True)
                    path.write_bytes((other if key == "audio_B" else sample).read_bytes())
        dest = root / "manifests" / "volunteer_blind" / f"{name}_blind_questions.json"
        dest.parent.mkdir(exist_ok=True, parents=True)
        run.write(
            dest,
            dict(
                schema_version="1.0", dialect=name, module1_questions=rows[:70], module2_questions=rows[70:]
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
        if n > 70:
            data["candidate_ids"] = [t["id"] for t in item["tracks"][1:]]
        if not c.put(url, json=data).json.get("done"):
            raise AssertionError(f"Question {n} failed")
    return login("developer").get(base + "/export").json


def sample_answer(n):
    if n <= 70:
        return dict(
            dialect_authenticity=3,
            naturalness=5,
            speaker_similarity=4,
            word_accuracy="B_dialect_equiv",
            real_vs_ai_guess="unsure",
        )
    if n <= 88:
        return dict(cmos_preference=-1, timbre_preference="tie", turing_guess="indistinguishable")
    return dict(cmos_preference=2, timbre_preference="B_closer", error_comparison="A_has_error")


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

    def test_blind_import_rejects_swapped_pair_and_partial_output(self):
        manifest = self.root / "manifests/volunteer_blind/chuanyu_blind_questions.json"
        doc = json.loads(manifest.read_text())
        q = doc["module2_questions"][0]
        q["audio_A"], q["audio_B"] = q["audio_B"], q["audio_A"]
        run.write(manifest, doc)
        with self.assertRaises(ValueError):
            study.prepare(self.root, self.ready)
        self.assertFalse(self.ready.exists())

    def test_export_from_real_api_with_synthetic_package(self):
        counts = study.prepare(self.root, self.ready)
        self.assertEqual(counts, {k: 131 for k in study.CODES})
        source = self.ready / "shanghai"
        self.assertNotIn("unrelated", (source / "manifest.jsonl").read_text())
        self.assertEqual(set(json.loads((source / "release.json").read_text())), {"digest", "proof"})
        self.assertEqual(len(list(source.iterdir())), 131 + 2)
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
        self.assertEqual(sub["module1_responses"][69]["defect_tags"], [])
        self.assertEqual(sub["module2_responses"][17]["cmos_preference"], -1)
        self.assertEqual(sub["module2_responses"][18]["cmos_preference"], 2)
        self.assertNotIn("track_map", str(sub))
        with self.assertRaises(ValueError):
            study.export([file], out, self.root)
        with self.assertRaises(ValueError):
            study.export([file, file], self.root / "another", self.root)
        # Same names, same durations, distinct samples. Changing either the source
        # files or the order actually presented online must prevent scoring.
        stem = self.root / "audio/shanghai/module2_paired"
        a, b = [stem / f"m2_sh_p001_{side}.wav" for side in ("A", "B")]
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
        _, left, right = answers[70]["track_map"]
        left["sha256"], right["sha256"] = right["sha256"], left["sha256"]
        run.write(file, doc)
        with self.assertRaisesRegex(ValueError, "A/B"):
            study.export([file], self.root / "swapped", self.root)
        answers[70]["track_map"].reverse()
        run.write(file, doc)
        with self.assertRaises(ValueError):
            study.export([file], self.root / "wrong-order", self.root)
