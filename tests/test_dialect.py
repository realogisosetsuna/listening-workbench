"""Check the unified dialect form, enrollment and saved responses on generated signals."""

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
        self.assertEqual(listener.get(BASE + "/export").status_code, 403)
        self.assertEqual(listener.get(BASE + "/stats").status_code, 403)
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

    def test_uniform_blind_questions_and_export(self):
        c = self.login(enroll=True)
        projects = c.get("/api/projects").json["projects"]
        self.assertIn("五项评价", projects[0]["description"])
        for n in (1, 2, 3):
            url, answer = self.snapshot(c, n, SINGLE)
            item = c.get(url).json
            self.assertEqual(item["question_template"], "m1_full_5dim")
            self.assertTrue(item["target_text"])
            self.assertNotIn("track_map", item)
            for track in item["tracks"]:
                self.assertEqual(track.keys(), {"id", "role", "duration", "url"})
            self.assertEqual([t["role"] for t in item["tracks"]], ["reference", "target"])
            self.assertEqual(self.login().get(url).json["tracks"], item["tracks"])
            for partial in (answer["heard"][1:], answer["heard"][:1]):
                self.assertEqual(c.put(url, json=dict(answer, heard=partial)).status_code, 400)
            self.assertTrue(c.put(url, json=answer).json["done"])
            row = self.login("developer").get(BASE + "/export").json["answers"][-1]
            self.assertEqual([t["source"] for t in row["track_map"]], ["ref", "eval"])
            for track in row["track_map"]:
                self.assertRegex(track["sha256"], r"^[a-f0-9]{64}$")
            self.assertEqual([t["id"] for t in row["track_map"]], answer["heard"])
            self.assertEqual(row["native_proficiency"], self.form["native_proficiency"])
            self.assertTrue(row["headphones_confirmed"])
            self.assertEqual(row["state"]["locked"], SINGLE)
            self.assertNotIn("by_track", row["state"])

    def test_reject_incomplete_or_paired_answers(self):
        c = self.login(enroll=True)
        url, answer = self.snapshot(c, 1, SINGLE)
        for name in SINGLE:
            partial = {k: v for k, v in SINGLE.items() if k != name}
            self.assertEqual(c.put(url, json=dict(answer, values=partial)).status_code, 400)
        for change in (
            dict(values=dict(SINGLE, cmos_preference=1)),
            dict(values=dict(SINGLE, turing_guess="A_is_human")),
            dict(candidate_ids=answer["heard"]),
        ):
            self.assertEqual(c.put(url, json={**answer, **change}).status_code, 400)
        self.assertEqual(c.get(url).json["revision"], 0)

    def test_manifest_cannot_reorder_or_override_the_single_template(self):
        manifest = Path(self.binding["root"]) / "manifest.jsonl"
        first, second, last = map(json.loads, manifest.read_text().splitlines())
        ref, target = second["tracks"]
        a = dict(target, id="A", role="candidate")
        b = dict(target, id="B", role="candidate")
        for change in (
            dict(tracks=[target, ref]),
            dict(tracks=[ref, a, b]),
            dict(tracks=[ref, dict(target, role="candidate")]),
            dict(steps=[]),
            dict(private_data=True),
            dict(question_template="m2_mode_head_to_head"),
            dict(question_template="m2_turing_and_preference", tracks=[ref, a, b]),
        ):
            run.lines(manifest, [first, {**second, **change}, last])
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

    def full_release(self):
        root = Path(self.binding["root"])
        manifest = root / "manifest.jsonl"
        example = json.loads(manifest.read_text().splitlines()[0])
        rows = [dict(example, id=f"m1_sh_q{n:03}") for n in range(1, 101)]
        run.lines(manifest, rows)
        self.version = self.binding["version"] = "test-v2"
        run.write(self.root / "projects.json", {SLUG: self.binding})
        hashes = [
            hashlib.sha256((root / t["path"]).read_bytes()).hexdigest() for i in rows for t in i["tracks"]
        ]
        digest = "a" * 64
        run.write(
            root / "release.json", dict(digest=digest, proof=proof(digest, manifest.read_bytes(), hashes))
        )
        return manifest, hashes

    def test_upgrade_separates_versions_and_all_100_use_one_form(self):
        c = self.login(enroll=True)
        first_url, first = self.snapshot(c, 1, SINGLE)
        self.assertTrue(c.put(first_url, json=first).json["done"])
        self.full_release()
        self.app = server.create_app(self.root, allowed_audio_roots=[self.root])
        c = self.login()
        self.assert_blocked(c, 1, "enrollment_required")
        self.assertEqual(c.put(PROFILE, json=self.form).status_code, 409)
        self.assertEqual(c.put(PROFILE, json=dict(self.form, version=self.version)).status_code, 200)
        self.assertEqual(c.put(first_url, json=first).status_code, 409)
        self.assertEqual(c.get("/api/projects").json["projects"][0]["reviewed"], 0)
        self.assert_blocked(c, 71, "prior_items_required")
        dev = self.login("developer")
        self.assertEqual(dev.get(BASE + "/export").json["answers"], [])
        for n in (1, 70, 71, 88, 89, 100):
            url, answer = self.snapshot(dev, n, SINGLE)
            item = dev.get(url).json
            self.assertEqual(item["count"], 100)
            self.assertEqual(item["question_template"], "m1_full_5dim")
            self.assertEqual(item["step"]["listen"], ["reference", "target"])
            self.assertEqual([t["role"] for t in item["tracks"]], ["reference", "target"])
            self.assertTrue(dev.put(url, json=answer).json["done"])
        rows = dev.get(BASE + "/export").json["answers"]
        self.assertEqual([r["item"] for r in rows], [f"m1_sh_q{n:03}" for n in (1, 70, 71, 88, 89, 100)])
        self.assertTrue(all(r["state"]["locked"] == SINGLE for r in rows))
        self.assertTrue(all(r["role"] == "developer" for r in rows))

    def test_release_bound_to_version_and_hidden_from_volunteers(self):
        manifest, hashes = self.full_release()
        release = manifest.parent / "release.json"
        self.app = server.create_app(self.root, allowed_audio_roots=[self.root])
        exported = self.login("developer").get(BASE + "/export").json
        self.assertEqual(exported["release_digest"], "a" * 64)
        self.assertEqual(exported["content_digest"], hashlib.sha256(manifest.read_bytes()).hexdigest())
        listener = self.login("listener")
        for url in ("/api/projects", BASE + "/items/1", BASE + "/items/71", BASE + "/items/100"):
            view = listener.get(url)
            self.assertEqual(view.status_code, 200)
            self.assertNotIn(b"digest", view.data)
            self.assertNotIn(b"sha256", view.data)
        run.write(release, dict(digest="invalid"))
        with self.assertRaisesRegex(ValueError, "摘要"):
            load_project(server.CODE, SLUG, self.binding)
        digest = "b" * 64
        run.write(release, dict(digest=digest, proof=proof(digest, manifest.read_bytes(), hashes)))
        with self.assertRaisesRegex(ValueError, "新版本"):
            server.create_app(self.root, allowed_audio_roots=[self.root])

        manifest.write_bytes(manifest.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "摘要"):
            load_project(server.CODE, SLUG, self.binding)

    def test_fixed_order_and_dialect_identity(self):
        for slug, code in (("dialect-tianjin", "tj"), ("dialect-chuanyu", "cy"), (SLUG, "sh")):
            rows = [dict(id=f"m1_{code}_q{n:03}", question_template="m1_full_5dim") for n in range(1, 101)]
            dialect.validate_sequence(slug, rows)
        for slug, items in (
            ("dialect-tianjin", rows),
            (SLUG, rows[:-1]),
            (SLUG, rows[:70] + [dict(rows[70], question_template="m2_turing_and_preference")] + rows[71:]),
            (SLUG, rows[:88] + [dict(rows[88], id="m2_sh_p019")] + rows[89:]),
            (SLUG, rows[:98] + list(reversed(rows[98:]))),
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
