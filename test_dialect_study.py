"""Exercise blind import and score conversion entirely with generated data."""

import json
from pathlib import Path
import tempfile
import unittest

import run
from scripts import dialect_study as study
import server


def sample_pack(root):
    sample = root / "sample.wav"
    run.sample(sample, 440)
    for name, short in study.CODES.items():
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
                    path.write_bytes(sample.read_bytes())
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
        data = dict(
            version=version,
            revision=0,
            heard=[t["id"] for t in item["tracks"]],
            confirm=True,
            values=answer(n),
            listen_ms=2500,
            elapsed_ms=9900,
        )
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
        self.assertEqual(study.export([file], out), {"complete": 1, "incomplete_or_ineligible": 1})
        sub = json.loads(next(out.glob("*.json")).read_text())
        self.assertEqual(sub["total_elapsed_sec"], 990)
        self.assertEqual(sub["module1_responses"][69]["defect_tags"], [])
        self.assertEqual(sub["module2_responses"][17]["cmos_preference"], -1)
        self.assertEqual(sub["module2_responses"][18]["cmos_preference"], 2)
        self.assertNotIn("track_map", str(sub))
        with self.assertRaises(ValueError):
            study.export([file], out)
        with self.assertRaises(ValueError):
            study.export([file, file], self.root / "another")
        answers[70]["track_map"].reverse()
        run.write(file, doc)
        with self.assertRaises(ValueError):
            study.export([file], self.root / "wrong-order")
