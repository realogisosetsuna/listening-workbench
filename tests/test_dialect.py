"""Check the three dialect panels, enrollment and saved responses on generated signals."""

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import run
import server
from core import dialect
from core.projects import load_project, proof

SLUG = "dialect-shanghai"
BASE = "/api/projects/" + SLUG
PROFILE = BASE + "/enrollment"
SINGLE = dict(
    dialect_authenticity=5,
    naturalness=4,
    speaker_similarity=4,
    word_accuracy="B_dialect_equiv",
    real_vs_ai_guess="unsure",
)


class DialectTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.codes = run.setup_demo(self.root, only=SLUG)
        self.app = server.create_app(self.root, allowed_audio_roots=[self.root])
        self.binding = json.loads((self.root / "projects.json").read_text())[SLUG]
        self.version = self.binding["version"]
        self.form = dict(
            version=self.version, headphones_confirmed=True, native_proficiency="native_daily_speaker"
        )

    def login(self, role="annotator", *, enroll=False):
        c = self.app.test_client()
        auth = c.post("/api/login", json=dict(reviewer="demo", passcode=self.codes[role]))
        c.environ_base["HTTP_X_WORKBENCH_SESSION"] = auth.json["client_session_token"]
        if enroll:
            self.assertEqual(c.put(PROFILE, json=self.form).json, self.form)
        return c

    def snapshot(self, c, n, values):
        url = f"{BASE}/items/{n}"
        item = c.get(url).json
        heard = [track["id"] for track in item["tracks"]]
        return url, dict(
            version=self.version,
            revision=item["revision"],
            heard=heard,
            values=values,
            confirm=True,
            listen_ms=2600,
            elapsed_ms=9000,
            **(dict(candidate_ids=heard[1:]) if len(heard) == 3 else {}),
        )

    def test_prerequisites_and_idempotent_enrollment(self):
        c = self.login()
        self.assertEqual(c.head(PROFILE).status_code, 200)
        self.assert_blocked(c, 1, "enrollment_required")
        self.assertEqual(c.put(PROFILE, json=dict(self.form, version="old")).status_code, 409)
        for change in (
            dict(headphones_confirmed=1),
            dict(headphones_confirmed=False),
            dict(native_proficiency="non_native_excluded"),
        ):
            self.assertEqual(c.put(PROFILE, json={**self.form, **change}).status_code, 400)
        self.assertIsNone(c.get(PROFILE).json["native_proficiency"])
        self.assertEqual(c.put(PROFILE, json=self.form).json, self.form)
        other_tab = self.login(enroll=True)
        updated = dict(self.form, native_proficiency="native_listener_occasional_speaker")
        self.assertEqual(other_tab.put(PROFILE, json=updated).status_code, 409)
        self.assertEqual(c.get(PROFILE).json, self.form)
        self.assert_blocked(c, 2, "prior_items_required")
        url, answer = self.snapshot(c, 1, SINGLE)
        draft = c.put(url, json=dict(answer, confirm=False)).json
        self.assert_blocked(c, 2, "prior_items_required")
        self.assertTrue(c.put(url, json=dict(answer, revision=draft["revision"])).json["done"])
        self.assertTrue(c.get(url).json["done"])
        self.assertEqual(c.get(BASE + "/items/2").status_code, 200)
        self.assert_blocked(c, 3, "prior_items_required")
        self.assertEqual(c.get(BASE + "/export").status_code, 403)

    def assert_blocked(self, c, n, expected):
        item = f"{BASE}/items/{n}"
        for url in (item, item + "/audio/any"):
            self.assertEqual(c.head(url).status_code, 403)
            self.assertEqual(c.get(url).json["error"], expected)
        self.assertEqual(c.put(item, json={}).json["error"], expected)

    def test_roles(self):
        listener = self.login("listener")
        url, answer = self.snapshot(listener, 1, SINGLE)
        self.assertEqual(listener.get(BASE + "/items/3").status_code, 200)
        self.assertEqual(listener.put(PROFILE, json=self.form).status_code, 403)
        self.assertEqual(listener.put(url, json=answer).status_code, 403)
        dev = self.login("developer")
        self.assertEqual(dev.get(BASE + "/items/3").status_code, 200)
        url, answer = self.snapshot(dev, 1, SINGLE)
        self.assertTrue(dev.put(url, json=answer).json["done"])
        self.assertFalse(dev.get(BASE + "/export").json["answers"][0]["headphones_confirmed"])

    def test_gate_defects_time_and_resume(self):
        c = self.login(enroll=True)
        values = dict(SINGLE, defect_tags=["robotic_prosody"])
        url, data = self.snapshot(c, 1, values)
        self.assertEqual(c.put(url, json=data).status_code, 400)
        values["naturalness"] = 3
        self.assertEqual(c.put(url, json=dict(data, heard=data["heard"][::-1])).status_code, 400)
        for listen_ms in (0, 750, 1199):
            self.assertEqual(c.put(url, json=dict(data, listen_ms=listen_ms)).status_code, 400)
        self.assertEqual(c.put(url, json=dict(data, heard=data["heard"][:1])).status_code, 400)
        saved = c.put(url, json=dict(data, confirm=False)).json
        self.assertEqual(saved["draft"], values)
        self.assertEqual(self.login().get(url).json, saved)
        self.assertEqual(c.put(url, json=data).json["current"], saved)
        data["revision"] = saved["revision"]
        for invalid in (
            dict(listen_ms=0),
            dict(listen_ms=9100),
            dict(elapsed_ms=dialect.MAX_ITEM_MS + 1),
            dict(elapsed_ms=5000),
            dict(elapsed_ms=True),
            dict(listen_ms=4000.5),
        ):
            self.assertEqual(c.put(url, json={**data, **invalid}).status_code, 400)
        data.update(elapsed_ms=15000, listen_ms=6100)
        values.update(naturalness=5, word_accuracy="C_minor_error")
        result = c.put(url, json=data).json
        self.assertEqual(result["locked"], values)
        self.assertEqual((result["listen_ms"], result["elapsed_ms"]), (6100, 15000))
        self.assertEqual(c.get("/api/projects").json["projects"][0]["resume"], 2)

    def test_stable_pair_order_and_scoring_export(self):
        c = self.login(enroll=True)
        first_url, first = self.snapshot(c, 1, SINGLE)
        self.assertTrue(c.put(first_url, json=first).json["done"])
        for n, template, values in (
            (
                2,
                dialect.TURING,
                dict(turing_guess="B_is_human", cmos_preference=-2, timbre_preference="A_closer"),
            ),
            (
                3,
                dialect.PAIRED,
                dict(error_comparison="B_has_error", cmos_preference=2, timbre_preference="tie"),
            ),
        ):
            url, answer = self.snapshot(c, n, values)
            item = c.get(url).json
            self.assertEqual(item["question_template"], template)
            self.assertTrue(item["target_text"])
            self.assertNotIn("track_map", item)
            for track in item["tracks"]:
                self.assertEqual(track.keys(), {"id", "role", "duration", "url"})
            self.assertEqual([t["role"] for t in item["tracks"]], ["reference", "candidate", "candidate"])
            self.assertEqual(self.login().get(url).json["tracks"], item["tracks"])
            self.assertEqual(c.put(url, json=dict(answer, heard=answer["heard"][1:])).status_code, 400)
            a, b = answer["candidate_ids"]
            for ids in ([b, a], [a, a], None):
                self.assertEqual(
                    c.put(url, json=dict(answer, candidate_ids=ids, confirm=False)).status_code, 400
                )
            if n == 3:
                bad = dict(values, turing_guess="A_is_human")
                self.assertEqual(c.put(url, json=dict(answer, values=bad)).status_code, 400)
            self.assertTrue(c.put(url, json=answer).json["done"])
            row = self.login("developer").get(BASE + "/export").json["answers"][-1]
            self.assertEqual([t["source"] for t in row["track_map"]], ["ref", "A", "B"])
            for track in row["track_map"]:
                self.assertRegex(track["sha256"], r"^[a-f0-9]{64}$")
            self.assertEqual([t["id"] for t in row["track_map"]], answer["heard"])
            self.assertEqual(row["native_proficiency"], self.form["native_proficiency"])
            self.assertTrue(row["headphones_confirmed"])
            self.assertEqual(row["state"]["locked"], values)
            scores = row["state"]["by_track"]
            if n == 2:
                self.assertEqual(scores[a], dict(cmos_preference=2, turing_guess=-1, timbre_preference=1))
                self.assertEqual(scores[b], dict(cmos_preference=-2, turing_guess=1, timbre_preference=-1))
            else:
                self.assertEqual(
                    scores[a], dict(cmos_preference=-2, error_comparison=False, timbre_preference=0)
                )
                self.assertEqual(
                    scores[b], dict(cmos_preference=2, error_comparison=True, timbre_preference=0)
                )

    def test_swapped_candidates_and_ties(self):
        values = dict(turing_guess="indistinguishable", cmos_preference=0)
        a, b = "left-id", "right-id"
        self.assertEqual(dialect.by_track([a, b], values)[b], dict(turing_guess=0, cmos_preference=0))
        before = dialect.by_track([a, b], dict(cmos_preference=1, error_comparison="A_has_error"))
        after = dialect.by_track([b, a], dict(cmos_preference=-1, error_comparison="B_has_error"))
        self.assertEqual(before, after)

    def test_manifest_cannot_reorder_or_override_the_paired_template(self):
        manifest = Path(self.binding["root"]) / "manifest.jsonl"
        single, pair, last = map(json.loads, manifest.read_text().splitlines())
        ref, a, b = pair["tracks"]
        for change in (
            dict(tracks=[ref, b, a]),
            dict(steps=[]),
            dict(private_data=True),
            dict(question_template="other"),
        ):
            run.lines(manifest, [single, {**pair, **change}, last])
            with self.assertRaises(ValueError):
                load_project(server.CODE, SLUG, self.binding)

    def test_demo_only_without_release_and_matching_version(self):
        with patch.dict(os.environ, WORKBENCH_RELEASE="deployed"):
            with self.assertRaisesRegex(ValueError, "100 题"):
                load_project(server.CODE, SLUG, self.binding)
        with self.assertRaisesRegex(ValueError, "100 题"):
            load_project(server.CODE, SLUG, dict(self.binding, version="production"))
        manifest = Path(self.binding["root"]) / "manifest.jsonl"
        rows = list(map(json.loads, manifest.read_text().splitlines()))
        rows[0]["id"] = "other"
        run.lines(manifest, rows)
        with self.assertRaisesRegex(ValueError, "演示题"):
            load_project(server.CODE, SLUG, self.binding)

    def test_release_bound_to_version_and_hidden_from_volunteers(self):
        root = Path(self.binding["root"])
        manifest = root / "manifest.jsonl"
        examples = {
            row["question_template"]: row for row in map(json.loads, manifest.read_text().splitlines())
        }
        rows = []
        for n in range(1, 101):
            qid, template, _ = dialect.expected("shanghai", n)
            rows.append(dict(examples[template], id=qid))
        run.lines(manifest, rows)
        self.binding["version"] = "test-v2"
        run.write(self.root / "projects.json", {SLUG: self.binding})
        release = root / "release.json"
        run.write(release, dict(digest="invalid"))
        with self.assertRaisesRegex(ValueError, "摘要"):
            load_project(server.CODE, SLUG, self.binding)
        hashes = [
            hashlib.sha256((root / t["path"]).read_bytes()).hexdigest() for i in rows for t in i["tracks"]
        ]

        def bind(d):
            run.write(release, dict(digest=d, proof=proof(d, manifest.read_bytes(), hashes)))

        bind("a" * 64)
        self.app = server.create_app(self.root, allowed_audio_roots=[self.root])
        exported = self.login("developer").get(BASE + "/export").json
        self.assertEqual(exported["release_digest"], "a" * 64)
        self.assertEqual(exported["content_digest"], hashlib.sha256(manifest.read_bytes()).hexdigest())
        listener = self.login("listener")
        for url in ("/api/projects", BASE + "/items/1"):
            view = listener.get(url)
            self.assertEqual(view.status_code, 200)
            self.assertNotIn(b"digest", view.data)
            self.assertNotIn(b"sha256", view.data)
        bind("b" * 64)
        with self.assertRaisesRegex(ValueError, "新版本"):
            server.create_app(self.root, allowed_audio_roots=[self.root])

        manifest.write_bytes(manifest.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "摘要"):
            load_project(server.CODE, SLUG, self.binding)

    def test_fixed_order_and_dialect_identity(self):
        rows = []
        for n in range(1, 101):
            qid, template, _ = dialect.expected("shanghai", n)
            rows.append(dict(id=qid, question_template=template))
        dialect.validate_sequence(SLUG, rows)
        for slug, items in (
            ("dialect-tianjin", rows),
            (SLUG, rows[:-1]),
            (SLUG, rows[:70] + [dict(rows[70], question_template=dialect.PAIRED)] + rows[71:]),
            (SLUG, [rows[0], rows[88], rows[70]]),
        ):
            with self.assertRaises(ValueError):
                dialect.validate_sequence(slug, items)

    def test_renderer_and_shuffle_must_match_study(self):
        data = json.loads((server.CODE / "evaluations" / SLUG / "task.json").read_text())
        for slug, task in (
            ("other", data),
            (SLUG, dict(data, renderer="standard", steps=dialect.steps_for(dialect.SINGLE))),
            (SLUG, dict(data, shuffle=True)),
        ):
            folder = self.root / "evaluations" / slug
            folder.mkdir(parents=True, exist_ok=True)
            run.write(folder / "task.json", task)
            with self.assertRaisesRegex(ValueError, "项目名|音轨顺序"):
                load_project(self.root, slug, self.binding)
