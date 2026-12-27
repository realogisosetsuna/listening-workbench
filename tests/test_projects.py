"""End-to-end checks for the project API using disposable, synthetic WAVs."""

import json
import tempfile
import unittest
import wave
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import server
from core.contract import advance, validate_task
from core.projects import load_project

SPEC = {
    "title": "盲听与评分",
    "steps": [
        {
            "listen": ["reference", "candidate"],
            "fields": [
                {"id": "choice", "kind": "pick", "label": "选择候选", "tie": True},
                {"id": "note", "kind": "text", "label": "说明", "optional": True, "limit": 30},
            ],
        },
        {
            "listen": [],
            "fields": [{"id": "match", "kind": "scale", "label": "延迟出现的描述", "min": 1, "max": 5}],
        },
    ],
}
BASE = "/api/projects/compare"
ITEM = BASE + "/items/1"


def write_json(path, obj):
    path.write_text(json.dumps(obj), encoding="utf-8")


class ProjectsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / "private"
        self.data.mkdir()
        self.task = self.root / "evaluations" / "compare" / "task.json"
        self.task.parent.mkdir(parents=True)
        write_json(self.task, SPEC)
        self.roles = ["annotator", "developer", "listener", "outside"]
        codes = [
            {
                "id": who,
                "role": who if who != "outside" else "developer",
                "regions": [],
                "passcode": who + "-test-only-secret",
            }
            for who in self.roles
        ]
        write_json(self.root / "credentials.json", {"session_secret": "x" * 40, "version": 1, "codes": codes})
        write_json(self.root / "datasets.json", {"datasets": []})
        self.binding = {
            "root": str(self.data),
            "version": "v1",
            "codes": self.roles[:3],
            "listener_visible": True,
        }
        self.bind()
        with wave.open(str(self.data / "blind.wav"), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(8000)
            out.writeframes(b"\x00\x01" * 1600)
        self.tracks = [
            {"id": "private-" + n, "role": role, "path": "blind.wav"}
            for n, role in (("x", "reference"), ("model-b", "candidate"), ("model-a", "candidate"))
        ]
        self.manifest()
        self.app = self.start()

    def bind(self):
        write_json(self.root / "projects.json", {"compare": self.binding})

    def manifest(self):
        items = [json.dumps({"id": "private-" + str(n), "tracks": self.tracks}) for n in (1, 2)]
        (self.data / "manifest.jsonl").write_text("\n".join(items), encoding="utf-8")

    def start(self):
        with patch.object(server, "CODE", self.root):
            app = server.create_app(self.root, allowed_audio_roots=[self.root])
        app.testing = True
        return app

    def login(self, kind="annotator", name="user"):
        c = self.app.test_client()
        res = c.post("/api/login", json={"reviewer": name, "passcode": kind + "-test-only-secret"})
        self.assertEqual(res.status_code, 200)
        c.environ_base["HTTP_X_WORKBENCH_SESSION"] = res.json["client_session_token"]
        return c

    def test_bound_credential_cannot_change_roles(self):
        self.binding["roles"] = {name: name for name in self.roles[:3]}
        self.bind()
        self.app = self.start()
        self.assertEqual(self.login("developer").get(BASE + "/export").status_code, 200)
        path = self.root / "credentials.json"
        config = json.loads(path.read_text())
        config["codes"][0]["role"], config["codes"][1]["role"] = "developer", "annotator"
        config["version"] += 1
        write_json(path, config)
        changed = self.login("annotator")
        self.assertEqual(changed.get("/api/projects").json["projects"], [])
        self.assertEqual(changed.get(BASE + "/export").status_code, 404)

    def test_visibility_audio_scoping_and_private_ids(self):
        self.assertEqual(self.app.test_client().get(ITEM).status_code, 401)
        outside = self.login("outside")
        self.assertEqual(outside.get("/api/projects").json["projects"], [])
        self.assertEqual(outside.get(ITEM).status_code, 404)
        ann = self.login()
        view = ann.get(ITEM).json
        self.assertNotIn("private-", json.dumps(view))
        self.assertNotIn("blind.wav", json.dumps(view))
        self.assertNotIn("延迟出现的描述", str(view))
        track = view["tracks"][1]
        self.assertEqual(ann.get(track["url"]).mimetype, "audio/wav")
        self.assertEqual(ann.get(track["url"], headers={"Range": "bytes=0-7"}).status_code, 206)
        other = self.login(name="other")
        self.assertEqual(other.get(track["url"]).status_code, 404)
        self.assertEqual(outside.get(track["url"]).status_code, 404)
        self.app = self.start()
        self.assertEqual(self.login().get(ITEM).json, view)
        (self.data / "blind.wav").write_bytes(b"changed")
        self.assertEqual(ann.get(track["url"]).status_code, 503)

    def test_versioned_draft_and_locked_steps(self):
        ann = self.login()
        tracks = ann.get(ITEM).json["tracks"]
        ids = [t["id"] for t in tracks]
        self.assertEqual(tracks[0]["role"], "reference")
        payload = {"version": "v1", "revision": 0, "heard": ids[:1], "values": {}, "confirm": False}
        draft = ann.put(ITEM, json=payload).json
        self.assertEqual(draft["revision"], 1)
        old = ann.put(ITEM, json=payload)
        self.assertEqual(old.status_code, 409)
        self.assertEqual(old.json["current"], draft)
        payload.update(revision=1, values={"choice": ids[1]}, confirm=True)
        self.assertEqual(ann.put(ITEM, json=payload).status_code, 400)
        payload.update(heard=ids)
        self.assertEqual(ann.put(ITEM, json=dict(payload, version="v0")).status_code, 409)
        for bad in ({"choice": ids[0]}, {"choice": "A"}, {"choice": "tie", "match": 5}, {}):
            self.assertEqual(ann.put(ITEM, json=dict(payload, values=bad)).status_code, 400)
        locked = ann.put(ITEM, json=payload).json
        self.assertEqual(locked["locked"]["choice"], ids[1])
        self.assertEqual(locked["step_index"], 1)
        self.assertIn("延迟出现的描述", str(locked))
        payload["revision"] += 1
        self.assertEqual(ann.put(ITEM, json=payload).status_code, 400)
        payload.update(values={"match": 4})
        complete = ann.put(ITEM, json=payload).json
        self.assertTrue(complete["done"])
        self.assertEqual(complete["locked"]["match"], 4)
        self.assertEqual(ann.get("/api/projects").json["projects"][0]["resume"], 2)
        self.assertEqual(ann.get(BASE + "/export").status_code, 403)
        self.assertEqual(ann.get(BASE + "/stats").status_code, 403)
        admin = self.login("developer")
        self.assertEqual(admin.get(BASE + "/stats").json["reviewers"][0]["completed"], 1)
        record = admin.get(BASE + "/export").json["answers"][0]
        self.assertEqual(record["track_map"][1]["id"], record["state"]["locked"]["choice"])
        self.assertIn(record["track_map"][1]["source"], ("private-model-b", "private-model-a"))
        self.assertNotIn("blind.wav", str(record))

    def test_listener_and_role_gating(self):
        listener = self.login("listener")
        self.assertEqual(listener.get(ITEM).status_code, 200)
        self.assertEqual(listener.put(ITEM, json={}).status_code, 403)
        self.binding["listener_visible"] = False
        self.bind()
        self.app = self.start()
        self.assertEqual(self.login("listener").get(ITEM).status_code, 404)
        self.assertEqual(self.login("annotator").get(ITEM).status_code, 200)

    def test_custom_renderer_requires_access_and_new_version_when_changed(self):
        write_json(self.task, dict(SPEC, renderer="custom"))
        static = self.root / "static"
        static.mkdir()
        (static / "frame-bridge.js").write_text("// bridge")
        for name in ("page.html", "style.css", "page.js"):
            (self.task.parent / name).write_text("demo")
        self.binding["version"] = "custom-v1"
        self.bind()
        self.app = self.start()
        self.assertEqual(self.login("outside").get(BASE + "/frame").status_code, 404)
        res = self.login().get(BASE + "/frame")
        self.assertEqual(res.status_code, 200)
        self.assertIn("sandbox allow-scripts", res.headers["Content-Security-Policy"])
        (self.task.parent / "page.js").write_text("changed")
        with self.assertRaisesRegex(ValueError, "新版本"):
            self.start()

    def test_new_content_needs_new_version(self):
        write_json(self.task, dict(SPEC, title="new"))
        with self.assertRaisesRegex(ValueError, "新版本"):
            self.start()
        self.binding["version"] = "v2"
        self.bind()
        self.app = self.start()
        self.assertEqual(self.login().get(ITEM).json["version"], "v2")

    def test_unbound_and_unsafe_bindings(self):
        (self.root / "projects.json").unlink()
        self.app = self.start()
        self.assertEqual(self.login().get("/api/projects").json["projects"], [])
        (self.data / "link.wav").symlink_to(self.data / "blind.wav")
        for unsafe in ("link.wav", "../private/blind.wav", "/outside.wav", "missing.wav"):
            self.tracks[0]["path"] = unsafe
            self.manifest()
            with self.subTest(path=unsafe), self.assertRaises(ValueError):
                load_project(self.root, "compare", self.binding)


class ContractTests(unittest.TestCase):
    def test_multiple_ranking_interval_and_scores(self):
        steps = [
            {
                "listen": ["candidate"],
                "fields": [
                    {"id": "order", "kind": "rank", "label": "排序"},
                    {"id": "each", "kind": "each_scale", "min": 0, "max": 10, "label": "逐条评分"},
                    {
                        "id": "which",
                        "kind": "multiple_choice",
                        "options": ["好", "一般", "差"],
                        "min": 1,
                        "max": 2,
                        "label": "请选择",
                    },
                    {"id": "when", "kind": "interval", "label": "时间段"},
                    {"id": "choice", "kind": "choice", "label": "可懂", "options": ["是", "否"]},
                ],
            }
        ]
        validate_task({"title": "test", "steps": steps})
        state = {"index": 0, "locked": {}, "heard": []}
        tracks = [{"id": i, "role": "candidate", "duration": 0.5} for i in "abc"]
        values = {
            "order": list("bca"),
            "each": {"a": 1, "b": 2, "c": 0},
            "which": ["好"],
            "when": {"track": "b", "start": 0.1, "end": 0.5},
            "choice": "是",
        }
        data = {"values": values, "heard": list("abc"), "confirm": True}
        self.assertEqual(advance(steps, tracks, state, data)["locked"], values)
        draft = dict(data, confirm=False, values={"order": ["a"], "each": {"a": 0}})
        self.assertEqual(advance(steps, tracks, state, draft)["draft"], draft["values"])
        for bad in (
            {"order": list("aca")},
            {"each": {"a": 1, "b": 2}},
            {"which": ["好", "好"]},
            {"which": []},
            {"which": ["未知"]},
            {"choice": False},
            {"when": {"track": "a", "start": 0.2, "end": 0.51}},
            {"when": []},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                advance(steps, tracks, state, dict(data, values={**values, **bad}))

    def test_bad_schema(self):
        for changes in ({"kind": "script"}, {"id": "constructor"}, {"unknown": True}):
            spec = deepcopy(SPEC)
            spec["steps"][0]["fields"][0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_task(spec)
