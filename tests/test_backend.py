"""Isolated behavioral tests: no production runtime or annotation is modified."""

import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import patch
import wave
from server import create_app, source_bvid, unpack
from core.reviews.transcripts import import_supplements


class WorkbenchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.clock = [1000.0]
        self.secret = "unit-test-secret-" + ("a" * 32)
        codes = [
            {
                "id": r,
                "role": r,
                "passcode": r + "-" + "x" * 20,
                "regions": ["tianjin", "shanghai", "southwest"],
            }
            for r in ("developer", "annotator", "listener")
        ]
        codes.append(
            {"id": "legacy", "role": "annotator", "passcode": "legacy-" + ("q" * 20), "regions": ["tianjin"]}
        )
        self.credentials = {"session_secret": self.secret, "version": 1, "codes": codes}
        (self.root / "credentials.json").write_text(json.dumps(self.credentials))
        audio = self.root / "audio.wav"
        with wave.open(str(audio), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(24000)
            w.writeframes(b"\x00\x01" * 24000)
        audio_file_hash = hashlib.sha256(audio.read_bytes()).hexdigest()
        datasets = []
        golds = []
        seeds = []
        for region, target in [("tianjin", "天津话"), ("shanghai", "上海话"), ("southwest", "川渝方言")]:
            profile = {
                "id": region,
                "target_label": target,
                "negative_label": "非" + target,
                "decision_options": ["", target, "非" + target, "不确定"],
                "accent_options": ["", "普通话"],
                "language_mix_options": [
                    "",
                    "主要为目标方言",
                    "目标方言与普通话混合",
                    "主要为非目标语言",
                    "不确定",
                ],
                "title": target,
                "scope_note": target,
            }
            if region == "southwest":
                profile["scope_version"] = "chuanyu_handi_v1"
            meta = self.root / (region + "-meta.json")
            meta.write_text(
                json.dumps(
                    {
                        "release_id": region + "-release",
                        "profile": profile,
                        "queues": [{"id": "all", "title": "全部"}],
                    }
                )
            )
            catalog = self.root / (region + "-catalog.jsonl")
            items = []
            for i in range(8):
                item = {
                    "id": f"{region}-sample{i}",
                    "duration": 1.0,
                    "scene": "聊天" if i % 2 else "朗读",
                    "source_title": "SOURCE_SECRET",
                    "source_url": "https://private.example/",
                    "texts": {"final": "转写", "firered": "文字", "qwen": "文字二"},
                    "queues": ["all"],
                    "candidate": True,
                    "audio_sha256": hashlib.sha256(f"{region}{i}".encode()).hexdigest(),
                    "audio_variants": {
                        "final": {
                            "path": str(audio),
                            "file_sha256": audio_file_hash,
                            "duration": 1.0,
                            "label": "来自秘密来源",
                        },
                        "original": {"path": str(audio), "file_sha256": audio_file_hash, "duration": 1.0},
                    },
                    "models": {"secret": 0.98},
                }
                if i == 0:
                    item["source_id"] = "bilibili:BV1234567890:p1"
                elif i == 1:
                    item["source_group"] = "bilibili:BV1234567890"
                elif i == 2:
                    item["source_id"] = "bilibili:BV1234567890x:p1"  # Near-match must not be retired.
                items.append(item)
            catalog.write_text("\n".join(json.dumps(i) for i in items))
            datasets.append(
                {"region": region, "profile": profile, "catalog_path": str(catalog), "meta_path": str(meta)}
            )
            for i in range(10):
                golds.append(
                    {
                        "id": region + "-GT" + str(i),
                        "region": region,
                        "decision": target if i % 2 else "非" + target,
                        "status": "approved",
                        "provenance": "trusted human dataset",
                        "duration": 1.0,
                        "scene": "GT_SCENE_SECRET",
                        "texts": {"final": "转写", "firered": "文字", "qwen": "文字二"},
                        "audio_sha256": hashlib.sha256(f"{region}gold{i}".encode()).hexdigest(),
                        "audio_variants": {
                            "final": {"path": str(audio), "file_sha256": audio_file_hash, "duration": 1.0}
                        },
                    }
                )
            seeds.extend(
                [
                    {
                        "id": region + "-qc",
                        "region": region,
                        "title": "Quality task",
                        "description": "task",
                        "mode": "annotation",
                        "item_ids": [i["id"] for i in items],
                        "gold_count": 10,
                        "show_asr": True,
                        "status": "published",
                    },
                    {
                        "id": region + "-show",
                        "region": region,
                        "title": "Scene task",
                        "description": "task",
                        "mode": "showcase",
                        "item_ids": [i["id"] for i in items[:2]],
                        "gold_count": 0,
                        "listener_visible": True,
                        "status": "published",
                    },
                ]
            )
        (self.root / "datasets.json").write_text(json.dumps({"datasets": datasets}))
        (self.root / "gold_pool.json").write_text(json.dumps({"items": golds}))
        (self.root / "seed_tasks.json").write_text(json.dumps({"tasks": seeds}))
        self.app = create_app(self.root, allowed_audio_roots=[self.root], clock=lambda: self.clock[0])
        self.app.testing = True

    def tearDown(self):
        self.tmp.cleanup()

    def login(self, role="annotator", reviewer="test"):
        c = self.app.test_client()
        code = next(x["passcode"] for x in self.credentials["codes"] if x["id"] == role)
        r = c.post("/api/login", json={"passcode": code, "reviewer": reviewer})
        self.assertEqual(r.status_code, 200)
        return c, {"X-Workbench-Session": r.json["client_session_token"]}

    def first(self, c, task="tianjin-qc"):
        return c.get("/api/tasks/" + task + "/items").json["items"][0]["id"]

    def endpoint(self, item, kind="review", task="tianjin-qc"):
        return f"/api/tasks/{task}/items/{item}/{kind}"

    def stored_timer(self, item, actor="annotator:test"):
        with sqlite3.connect(self.root / "workbench.sqlite3") as db:
            db.row_factory = sqlite3.Row
            return dict(
                db.execute("SELECT * FROM timers WHERE item_id=? AND actor=?", (item, actor)).fetchone()
            )

    def put(self, c, h, item, decision="天津话", revision=0, complete=True, task="tianjin-qc"):
        return c.put(
            self.endpoint(item, task=task),
            headers=h,
            json={"revision": revision, "payload": {"decision": decision}, "complete": complete},
        )

    def test_pagination_filters_keep_active_ordinals_and_actor_progress(self):
        dev, dh = self.login("developer")
        ann, ah = self.login()
        other, oh = self.login(reviewer="other")
        base = "/api/tasks/tianjin-qc"
        frozen = dev.get(base + "/items").json["items"]
        retired_ids = {frozen[i]["id"] for i in (0, 4, 17)}
        self.exclusions(
            [
                {
                    "id": "pagination-retired",
                    "region": "tianjin",
                    "reason": "test retirements",
                    "item_ids": [frozen[i]["original_id"] for i in (0, 4, 17)],
                }
            ]
        )
        active = [
            dict(row, ordinal=i) for i, row in enumerate((r for r in frozen if r["id"] not in retired_ids), 1)
        ]
        completed = {active[i]["id"] for i in (0, 3, 7)}
        for row in active:
            if row["id"] in completed:
                self.assertEqual(self.put(ann, ah, row["id"]).status_code, 200)
        self.put(ann, ah, active[1]["id"], complete=False)
        self.put(other, oh, active[2]["id"])
        for reviewed in ("all", "yes", "no"):
            expected = [
                r for r in active if reviewed == "all" or ((r["id"] in completed) == (reviewed == "yes"))
            ]
            found = []
            for page in range(1, (len(expected) + 2) // 3 + 2):
                data = ann.get(
                    base + f"/items?limit=3&page={page}&reviewed={reviewed}&scene=ignored-for-annotators"
                ).json
                self.assertEqual(
                    (data["total"], data["frozen_count"], data["retired_count"]), (len(expected), 18, 3)
                )
                found.extend(data["items"])
            self.assertEqual([r["id"] for r in found], [r["id"] for r in expected])
            self.assertEqual([r["ordinal"] for r in found], [r["ordinal"] for r in expected])
            self.assertTrue(all(r["scene"] == "听辨片段" for r in found))
            self.assertEqual([r["reviewed"] for r in found], [r["id"] in completed for r in expected])
        for row in active:
            detail = ann.get(base + "/items/" + row["id"]).json
            self.assertEqual(detail["ordinal"], row["ordinal"])
        scene = "朗读"
        expected = [r for r in active if r["scene"] == scene]
        data = dev.get(base + "/items", query_string={"scene": scene, "limit": 2, "page": 2}).json
        self.assertEqual(data["total"], len(expected))
        self.assertEqual(data["items"], expected[2:4])
        summary = ann.get(base).json["task"]
        self.assertEqual((summary["count"], summary["reviewed"]), (15, 3))
        summary = dev.get(base).json["task"]
        self.assertEqual(summary["gold_count"], sum(r["is_gold"] for r in active))
        self.assertEqual(sum(summary["scene_counts"].values()), 15)
        listener, _ = self.login("listener")
        shown = listener.get("/api/tasks/shanghai-show/items?scene=聊天&limit=1").json
        self.assertEqual(shown["total"], 1)
        self.assertEqual(shown["items"][0]["scene"], "聊天")
        self.assertEqual(listener.get("/api/tasks/shanghai-show/items?scene=nonexistent").json["total"], 0)
        # Removing the policy must immediately restore frozen positions/counts.
        self.exclusions([])
        restored = dev.get(base + "/items").json
        self.assertEqual(restored["items"], frozen)
        self.assertEqual(restored["retired_count"], 0)

    def test_page_only_decodes_requested_asset_evidence(self):
        dev, _ = self.login("developer")
        base = "/api/tasks/tianjin-qc/items"
        dev.get(base)  # Warm policy snapshot before observing page work.
        evidence = []

        def counted(raw):
            value = unpack(raw)
            if isinstance(value, dict) and "audio_variants" in value:
                evidence.append(value["id"])
            return value

        with patch("server.unpack", side_effect=counted):
            response = dev.get(base + "?limit=3&page=2")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(evidence, [r["original_id"] for r in response.json["items"]])
        with patch("server.unpack", side_effect=counted):
            empty = dev.get(base + "?limit=3&page=100000000000000000000").json
        self.assertEqual(empty["items"], [])
        self.assertEqual(len(evidence), 3)

    def test_page_count_and_rows_share_snapshot_during_concurrent_save(self):
        ann, _ = self.login()
        base = "/api/tasks/tianjin-qc/items"
        item = ann.get(base).json["items"][0]["id"]
        real_connect = sqlite3.connect
        injected = []

        def trace(sql):
            if not injected and sql.startswith("WITH active AS"):
                with real_connect(self.root / "workbench.sqlite3") as writer:
                    writer.execute(
                        "INSERT INTO reviews VALUES(?,?,?,?,?,?,?,?)",
                        (
                            item,
                            "annotator:test",
                            "test",
                            "annotator",
                            1,
                            json.dumps({"decision": "天津话"}),
                            1,
                            "now",
                        ),
                    )
                injected.append(True)

        def instrumented(*args, **kwargs):
            connection = real_connect(*args, **kwargs)
            connection.set_trace_callback(trace)
            return connection

        with patch("server.sqlite3.connect", side_effect=instrumented):
            during = ann.get(base + "?reviewed=no").json
        self.assertEqual(injected, [True])
        self.assertEqual(during["total"], 18)
        self.assertEqual(len(during["items"]), 18)
        self.assertIn(item, [r["id"] for r in during["items"]])
        after = ann.get(base + "?reviewed=no").json
        self.assertEqual(after["total"], 17)
        self.assertNotIn(item, [r["id"] for r in after["items"]])

    def test_background_start_revision_guard_and_revisit(self):
        ann, headers = self.login()
        items = ann.get("/api/tasks/tianjin-qc/items").json["items"]
        first, second = items[0]["id"], items[1]["id"]
        self.assertEqual(self.put(ann, headers, first).status_code, 200)
        start = {"event_id": "second-start", "action": "start", "listening": True, "review_revision": 0}
        self.assertTrue(ann.post(self.endpoint(second, "timer"), headers=headers, json=start).json["running"])
        delayed = {"event_id": "delayed-first", "action": "start", "listening": True, "review_revision": 0}
        self.assertFalse(
            ann.post(self.endpoint(first, "timer"), headers=headers, json=delayed).json["running"]
        )
        self.assertTrue(self.stored_timer(second)["running"])
        self.assertFalse(
            ann.post(self.endpoint(first, "timer"), headers=headers, json=delayed).json["running"]
        )
        self.assertEqual(
            ann.post(
                self.endpoint(first, "timer"), headers=headers, json={**delayed, "review_revision": 1}
            ).status_code,
            409,
        )
        revisiting = {**delayed, "event_id": "revisit-first", "review_revision": 1}
        self.assertTrue(
            ann.post(self.endpoint(first, "timer"), headers=headers, json=revisiting).json["running"]
        )
        self.assertFalse(self.stored_timer(second)["running"])
        for value in (True, -1, "1", None):
            response = ann.post(
                self.endpoint(first, "timer"),
                headers=headers,
                json={**revisiting, "event_id": "invalid", "review_revision": value},
            )
            self.assertEqual(response.status_code, 400)

    def test_listener_whitelist_and_no_writes(self):
        c, h = self.login("listener")
        tasks = c.get("/api/tasks").json["tasks"]
        self.assertEqual(len(tasks), 3)
        for t in tasks:
            self.assertTrue(t["listener_visible"])
        self.assertEqual(c.get("/api/tasks/tianjin-qc").status_code, 403)
        self.assertEqual(c.get("/api/catalog").status_code, 403)
        i = self.first(c, "tianjin-show")
        d = c.get(f"/api/tasks/tianjin-show/items/{i}").json
        self.assertFalse(d["texts"])
        self.assertNotIn("evidence", d)
        self.assertEqual(self.put(c, h, i, task="tianjin-show").status_code, 403)
        self.assertEqual(
            c.post(
                self.endpoint(i, "timer", "tianjin-show"),
                headers=h,
                json={"event_id": "x", "action": "start"},
            ).status_code,
            403,
        )
        self.assertEqual(c.get("/api/tasks/tianjin-show/export").status_code, 403)

    def test_no_gold_or_source_leak(self):
        c, h = self.login()
        tasks = c.get("/api/tasks").json["tasks"]
        t = next(t for t in tasks if t["id"] == "tianjin-qc")
        self.assertEqual(t["count"], 18)
        self.assertTrue(t["show_asr"])
        self.assertFalse(t["scene_counts"])
        self.assertNotIn("gold_count", t)
        listing = c.get("/api/tasks/tianjin-qc/items").json
        for r in listing["items"]:
            d = c.get("/api/tasks/tianjin-qc/items/" + r["id"]).json
            self.assertEqual(set(d["texts"]), {"firered", "qwen", "final"})
            self.assertTrue(all(d["texts"].values()))
            self.assertNotIn("is_gold", d)
            self.assertNotIn("evidence", d)
            self.assertNotIn("gold_truth", d)
            self.assertEqual(d["scene"], "听辨片段")
            self.assertEqual(len(d["audio_variants"]), 1)
            raw = json.dumps(d)
            self.assertNotIn("SOURCE_SECRET", raw)
            self.assertNotIn("GT_SCENE_SECRET", raw)
            self.assertNotIn("/mnt/", raw)
            self.assertEqual(c.get(self.endpoint(r["id"], "audio/original")).status_code, 403)
        self.assertEqual(c.get("/api/gold").status_code, 403)

    def test_session_binding_and_role_switch(self):
        c, h = self.login()
        i = self.first(c)
        self.assertEqual(c.put(self.endpoint(i), json={"revision": 0, "payload": {}}).status_code, 409)
        devcode = self.credentials["codes"][0]["passcode"]
        r = c.post("/api/login", json={"passcode": devcode, "reviewer": "admin"})
        self.assertEqual(self.put(c, h, i).status_code, 409)
        self.assertEqual(
            self.put(c, {"X-Workbench-Session": r.json["client_session_token"]}, i).status_code, 200
        )

    def test_asr_enabled_for_quality_tasks_and_corrections_survive_reload(self):
        dev, dh = self.login("developer")
        ann, ah = self.login()
        created = dev.post(
            "/api/tasks",
            headers=dh,
            json={
                "region": "tianjin",
                "title": "ASR quality task",
                "selection": {"queue": "all", "limit": 2},
                "gold_count": 10,
            },
        )
        self.assertEqual(created.status_code, 201)
        task = created.json["task"]["id"]
        self.assertTrue(created.json["task"]["show_asr"])
        self.assertEqual(dev.post(f"/api/tasks/{task}/publish", headers=dh, json={}).status_code, 200)
        self.assertEqual(
            dev.patch(f"/api/tasks/{task}", headers=dh, json={"listener_visible": True}).status_code, 400
        )
        rows = dev.get(f"/api/tasks/{task}/items").json["items"]
        for is_gold in (False, True):
            row = next(r for r in rows if r["is_gold"] == is_gold)
            base = f"/api/tasks/{task}/items/{row['id']}"
            detail = ann.get(base).json
            self.assertEqual(set(detail["texts"]), {"firered", "qwen", "final"})
            payload = {
                "decision": "不确定",
                "asr_preference": "均有错误",
                "transcript_correct": False,
                "punctuation": "需修改",
                "corrected_text": "完整修订文本。",
                "dialect_words": "方言词示例",
            }
            saved = ann.put(
                base + "/review", headers=ah, json={"revision": 0, "payload": payload, "complete": True}
            )
            self.assertEqual(saved.status_code, 200)
            self.assertTrue(saved.json["completed"])
            loaded = ann.get(base).json["review"]
            self.assertEqual(loaded["revision"], 1)
            for key, value in payload.items():
                self.assertEqual(loaded["payload"][key], value)
            self.assertNotIn("gold_truth", detail)
            self.assertNotIn("is_gold", detail)
        dev.patch(f"/api/tasks/{task}", headers=dh, json={"show_asr": False})
        self.assertFalse(ann.get(base).json["show_asr"])
        self.assertEqual(ann.get(base).json["texts"], {})
        self.assertEqual(
            dev.patch(f"/api/tasks/{task}", headers=dh, json={"show_asr": True}).status_code, 200
        )

    def test_quality_asr_coverage_and_audio_bound_supplement(self):
        dev, dh = self.login("developer")
        ann, _ = self.login()
        dev.patch("/api/tasks/tianjin-qc", headers=dh, json={"show_asr": False})
        with sqlite3.connect(self.root / "workbench.sqlite3") as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM assets WHERE kind='gold' AND region='tianjin' LIMIT 1").fetchone()
            item = json.loads(row["data"])
            item.pop("texts")
            db.execute("UPDATE assets SET data=? WHERE id=?", (json.dumps(item), row["id"]))
        response = dev.patch("/api/tasks/tianjin-qc", headers=dh, json={"show_asr": True})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json["error"], "asr_not_ready")
        draft = dev.post(
            "/api/tasks",
            headers=dh,
            json={
                "region": "tianjin",
                "title": "needs transcripts",
                "selection": {"queue": "all", "limit": 2},
                "gold_count": 10,
            },
        ).json["task"]["id"]
        failed = dev.post(f"/api/tasks/{draft}/publish", headers=dh, json={})
        self.assertEqual(failed.json["error"], "asr_not_ready")
        with sqlite3.connect(self.root / "workbench.sqlite3") as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM task_items WHERE task_id=?", (draft,)).fetchone()[0], 0
            )
            db.execute(
                "INSERT INTO asset_transcripts VALUES(?,?,?,?,?)",
                (
                    row["id"],
                    row["pcm_sha"],
                    json.dumps({"firered": "听音一", "qwen": "听音二", "final": "听音一。"}),
                    json.dumps({"private": "REFERENCE_SECRET"}),
                    "now",
                ),
            )
            before = db.execute("SELECT data FROM assets WHERE id=?", (row["id"],)).fetchone()[0]
        self.assertEqual(
            dev.patch("/api/tasks/tianjin-qc", headers=dh, json={"show_asr": True}).status_code, 200
        )
        with sqlite3.connect(self.root / "workbench.sqlite3") as db:
            assignment = db.execute(
                "SELECT id FROM task_items WHERE asset_id=? AND task_id=?", (row["id"], "tianjin-qc")
            ).fetchone()[0]
            self.assertEqual(
                db.execute("SELECT data FROM assets WHERE id=?", (row["id"],)).fetchone()[0], before
            )
        detail = ann.get(f"/api/tasks/tianjin-qc/items/{assignment}").json
        self.assertEqual(detail["texts"]["qwen"], "听音二")
        self.assertNotIn("REFERENCE_SECRET", json.dumps(detail))
        with sqlite3.connect(self.root / "workbench.sqlite3") as db:
            db.execute("UPDATE asset_transcripts SET pcm_sha=? WHERE asset_id=?", ("wrong", row["id"]))
        self.assertEqual(ann.get(f"/api/tasks/tianjin-qc/items/{assignment}").status_code, 503)

    def test_supplement_import_validates_audio_and_is_immutable(self):
        with sqlite3.connect(self.root / "workbench.sqlite3") as db:
            db.row_factory = sqlite3.Row
            asset = db.execute("SELECT * FROM assets WHERE kind='gold' LIMIT 1").fetchone()
            raw = json.loads(asset["data"])
            item = {
                "asset_id": asset["id"],
                "pcm_sha": asset["pcm_sha"],
                "texts": raw["texts"],
                "provenance": {
                    "method": "dual_asr_audio_only",
                    "reference_text_used": False,
                    "file_sha256": raw["audio_variants"]["final"]["file_sha256"],
                },
            }
            path = self.root / "supplement.json"
            path.write_text(json.dumps({"version": 1, "items": [item]}))
            self.assertEqual(import_supplements(db, path), 1)
            self.assertEqual(import_supplements(db, path), 0)
            self.assertEqual(
                db.execute("SELECT data FROM assets WHERE id=?", (asset["id"],)).fetchone()[0], asset["data"]
            )
            item["provenance"]["reference_text_used"] = True
            path.write_text(json.dumps({"version": 1, "items": [item]}))
            with self.assertRaises(ValueError):
                import_supplements(db, path)
            item["provenance"]["reference_text_used"] = False
            item["provenance"]["file_sha256"] = "wrong"
            path.write_text(json.dumps({"version": 1, "items": [item]}))
            with self.assertRaises(ValueError):
                import_supplements(db, path)

    def test_restricted_region_code(self):
        c, h = self.login("legacy")
        self.assertEqual(len(c.get("/api/tasks").json["tasks"]), 2)
        self.assertEqual(c.get("/api/tasks/shanghai-show").status_code, 403)

    def test_cas_and_completion(self):
        c, h = self.login()
        i = self.first(c)
        r = self.put(c, h, i, complete=False)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json["completed"])
        self.assertEqual(self.put(c, h, i).status_code, 409)
        r = self.put(c, h, i, revision=1)
        self.assertTrue(r.json["completed"])
        stats = c.get("/api/tasks/tianjin-qc/stats").json
        self.assertEqual(stats["submissions"], 1)
        self.assertEqual(stats["reviewed"], 1)
        self.assertNotIn("gold_count", stats)

    def test_concurrent_revision_writes(self):
        c, h = self.login()
        i = self.first(c)
        clients = [self.login(reviewer="test") for _ in range(2)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            codes = list(pool.map(lambda pair: self.put(*pair, i).status_code, clients))
        self.assertEqual(sorted(codes), [200, 409])

    def test_timer_idempotency_pause_and_stale_gap(self):
        c, h = self.login()
        i = self.first(c)
        url = self.endpoint(i, "timer")
        r = c.post(url, headers=h, json={"event_id": "a", "action": "start", "listening": True})
        self.assertEqual(r.json, {"running": True})
        self.assertEqual(self.stored_timer(i)["active_ms"], 0)
        self.clock[0] += 10
        r = c.post(url, headers=h, json={"event_id": "b", "action": "heartbeat", "listening": True})
        self.assertEqual(r.json, {"running": True})
        self.assertEqual(self.stored_timer(i)["active_ms"], 10000)
        self.assertEqual(self.stored_timer(i)["listen_ms"], 10000)
        self.clock[0] += 3
        r = c.post(url, headers=h, json={"event_id": "b", "action": "heartbeat", "listening": True})
        self.assertEqual(r.json, {"running": True})
        self.assertEqual(self.stored_timer(i)["active_ms"], 10000)
        self.assertEqual(c.post(url, headers=h, json={"event_id": "b", "action": "pause"}).status_code, 409)
        r = c.post(url, headers=h, json={"event_id": "c", "action": "pause"})
        self.assertEqual(self.stored_timer(i)["active_ms"], 13000)
        self.assertEqual(r.json, {"running": False})
        self.clock[0] += 100
        r = c.post(url, headers=h, json={"event_id": "d", "action": "heartbeat", "listening": True})
        self.assertEqual(self.stored_timer(i)["active_ms"], 13000)
        c.post(url, headers=h, json={"event_id": "e", "action": "start"})
        self.clock[0] += 60
        r = c.post(url, headers=h, json={"event_id": "f", "action": "heartbeat"})
        self.assertEqual(self.stored_timer(i)["active_ms"], 13000)
        self.assertEqual(r.json, {"running": False})

    def test_one_running_item_per_actor(self):
        c, h = self.login()
        items = c.get("/api/tasks/tianjin-qc/items").json["items"]
        i, j = items[0]["id"], items[1]["id"]
        c.post(self.endpoint(i, "timer"), headers=h, json={"event_id": "a", "action": "start"})
        self.clock[0] += 5
        c.post(self.endpoint(j, "timer"), headers=h, json={"event_id": "b", "action": "start"})
        self.clock[0] += 5
        r = c.post(self.endpoint(i, "timer"), headers=h, json={"event_id": "c", "action": "heartbeat"})
        self.assertEqual(r.json, {"running": False})
        self.assertEqual(self.stored_timer(i)["active_ms"], 5000)

    def test_timing_visible_only_to_developer_and_retained_for_analysis(self):
        ann, ah = self.login()
        dev, dh = self.login("developer")
        listener, _ = self.login("listener")
        i = self.first(ann)
        base = f"/api/tasks/tianjin-qc/items/{i}"
        for task in ann.get("/api/tasks").json["tasks"]:
            self.assertNotIn("timer_notice", task)
        self.assertNotIn("timer_notice", ann.get("/api/tasks/tianjin-qc").json["task"])
        self.assertIn("timer_notice", dev.get("/api/tasks/tianjin-qc").json["task"])
        self.assertEqual(ann.get(base).json["timer"], {"running": False})
        self.assertIn("active_ms", dev.get(base).json["timer"])
        show = self.first(listener, "tianjin-show")
        self.assertNotIn("timer", listener.get(f"/api/tasks/tianjin-show/items/{show}").json)
        self.assertNotIn("timer_notice", listener.get("/api/tasks/tianjin-show").json["task"])

        event = {"event_id": "record-hidden-time", "action": "start", "listening": True}
        self.assertEqual(ann.post(base + "/timer", headers=ah, json=event).json, {"running": True})
        self.clock[0] += 5
        saved = self.put(ann, ah, i)
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json["timer"], {"running": False})
        self.assertEqual(self.stored_timer(i)["active_ms"], 5000)
        self.assertEqual(self.stored_timer(i)["listen_ms"], 5000)
        detail = ann.get(base).json
        self.assertEqual(detail["timer"], {"running": False})
        history = ann.get(base + "/history").json["history"]
        self.assertEqual(len(history), 1)
        self.assertIn("created_at", history[0])
        self.assertNotIn("active_ms", history[0])
        self.assertNotIn("listen_ms", history[0])
        stats = ann.get("/api/tasks/tianjin-qc/stats").json
        for key in ("active_ms", "listen_ms", "timing_measured_count", "unmeasured_legacy_count"):
            self.assertNotIn(key, stats)
        self.assertNotIn("用时", stats["scope_note"])
        self.assertEqual(stats["reviewed"], 1)

        # A response cached before the visibility change contains full counters.
        # Replays must be projected, not returned directly from the cache.
        with sqlite3.connect(self.root / "workbench.sqlite3") as db:
            old = json.loads(
                db.execute(
                    "SELECT result FROM timer_events WHERE actor=? AND event_id=?",
                    ("annotator:test", event["event_id"]),
                ).fetchone()[0]
            )
            self.assertIn("active_ms", old)
            self.assertIn("server_now", old)
        self.assertEqual(ann.post(base + "/timer", headers=ah, json=event).json, {"running": True})
        adminstats = dev.get("/api/tasks/tianjin-qc/stats").json
        person = next(r for r in adminstats["reviewers"] if r["role"] == "annotator")
        self.assertEqual(person["active_ms"], 5000)
        self.assertEqual(person["listen_ms"], 5000)
        self.assertEqual(person["timing_measured_count"], 1)
        exported = dev.get("/api/tasks/tianjin-qc/export").json["reviews"][0]
        self.assertTrue(exported["timing_measured"])
        self.assertEqual(exported["timing_history"][0]["active_ms"], 5000)
        started = dev.post(
            base + "/timer",
            headers=dh,
            json={"event_id": "developer-time", "action": "start", "listening": True},
        ).json
        self.assertIn("active_ms", started)
        self.assertIn("measured", started)
        self.clock[0] += 3
        devsaved = self.put(dev, dh, i).json
        self.assertEqual(devsaved["timer"]["active_ms"], 3000)
        self.assertEqual(dev.get(base + "/history").json["history"][0]["listen_ms"], 3000)

    def test_generated_task_descriptions_hide_timing_without_rewriting_custom_copy(self):
        texts = [
            "独立判断方言与片内混语。任务可能包含随机质检题，并记录有效用时及播放时长；结果用于复核反馈，不据单一分数自动认定标注者是否认真。",
            "完整保留此前批次及历史个人标注，可继续听辨与转写检查。历史记录没有计时数据，不补造用时；不作为质检真值。",
        ]
        ann, _ = self.login()
        dev, _ = self.login("developer")
        listener, _ = self.login("listener")
        for original in texts:
            with sqlite3.connect(self.root / "workbench.sqlite3") as db:
                db.execute("UPDATE tasks SET description=? WHERE id=?", (original, "tianjin-show"))
            for client in (ann, listener):
                description = client.get("/api/tasks/tianjin-show").json["task"]["description"]
                self.assertNotIn("计时", description)
                self.assertNotIn("用时", description)
                self.assertNotIn("播放时长", description)
                listed = next(t for t in client.get("/api/tasks").json["tasks"] if t["id"] == "tianjin-show")
                self.assertEqual(listed["description"], description)
            self.assertEqual(dev.get("/api/tasks/tianjin-show").json["task"]["description"], original)
        custom = "请优先核对片内普通话切换，并填写具体口音。"
        with sqlite3.connect(self.root / "workbench.sqlite3") as db:
            db.execute("UPDATE tasks SET description=? WHERE id=?", (custom, "tianjin-show"))
        self.assertEqual(ann.get("/api/tasks/tianjin-show").json["task"]["description"], custom)

    def test_gold_scoring_and_revoke(self):
        d, dh = self.login("developer")
        c, h = self.login()
        items = d.get("/api/tasks/tianjin-qc/items").json["items"]
        gold = next(x for x in items if x["is_gold"])
        i = gold["id"]
        detail = d.get("/api/tasks/tianjin-qc/items/" + i).json
        truth = detail["gold_truth"]
        self.assertEqual(self.put(c, h, i, truth["decision"]).status_code, 200)
        stats = d.get("/api/tasks/tianjin-qc/stats").json["reviewers"][0]
        self.assertEqual(stats["gold_accuracy"], 1)
        self.assertEqual(stats["gold_first_accuracy"], 1)
        self.assertEqual(
            d.post(
                "/api/gold/" + truth["gold_id"] + "/revoke", headers=dh, json={"reason": "disputed"}
            ).status_code,
            200,
        )
        stats = d.get("/api/tasks/tianjin-qc/stats").json["reviewers"][0]
        self.assertIsNone(stats["gold_accuracy"])
        self.assertEqual(stats["gold_invalidated"], 1)
        export = d.get("/api/tasks/tianjin-qc/export").json["reviews"][0]
        self.assertFalse(export["valid_for_scoring"])
        self.assertEqual(export["current_gold_status"], "revoked")

    def test_gold_source_and_audit_preserved_across_edits(self):
        d, h = self.login("developer")
        items = d.get("/api/gold?region=tianjin").json["items"]
        gold = items[0]
        identity = gold["id"]
        original = gold["source_provenance"]
        self.assertEqual(original, "trusted human dataset")
        self.assertEqual(gold["review_history"], [])
        for evidence in ("expert review one", "expert review two"):
            r = d.post(
                "/api/gold/" + identity + "/approve",
                headers=h,
                json={"decision": gold["decision"], "provenance": evidence},
            )
            self.assertEqual(r.status_code, 200)
        r = d.post("/api/gold/" + identity + "/revoke", headers=h, json={"reason": "needs another expert"})
        self.assertEqual(r.status_code, 200)
        updated = next(i for i in d.get("/api/gold?region=tianjin").json["items"] if i["id"] == identity)
        self.assertEqual(updated["source_provenance"], original)
        self.assertEqual(updated["provenance"]["source_provenance"], original)
        self.assertEqual([e["action"] for e in updated["review_history"]], ["approve", "approve", "revoke"])
        self.assertEqual(
            [e["evidence"] for e in updated["review_history"][:2]], ["expert review one", "expert review two"]
        )
        self.assertEqual(updated["review_history"][2]["old_status"], "approved")
        self.assertEqual(updated["review_history"][2]["new_status"], "revoked")
        self.assertTrue(all(e["actor"] == "developer:test" for e in updated["review_history"]))
        annotator, _ = self.login()
        self.assertEqual(annotator.get("/api/gold?region=tianjin").status_code, 403)

    def test_publish_frozen_and_insufficient_gold(self):
        d, h = self.login("developer")
        r = d.post(
            "/api/tasks",
            headers=h,
            json={
                "region": "tianjin",
                "title": "new",
                "selection": {"queue": "all", "limit": 2},
                "gold_count": 11,
            },
        )
        self.assertEqual(r.status_code, 201)
        i = r.json["task"]["id"]
        self.assertEqual(d.post("/api/tasks/" + i + "/publish", headers=h).json["error"], "insufficient_gold")
        self.assertEqual(d.patch("/api/tasks/tianjin-qc", headers=h, json={"item_ids": []}).status_code, 400)
        self.assertEqual(
            d.patch("/api/tasks/tianjin-qc", headers=h, json={"listener_visible": True}).status_code, 400
        )
        self.assertEqual(
            d.patch("/api/tasks/tianjin-show", headers=h, json={"listener_visible": False}).status_code, 200
        )
        listener, _ = self.login("listener")
        self.assertEqual(listener.get("/api/tasks/tianjin-show").status_code, 403)

    def test_audio_ranges_and_access(self):
        c, h = self.login()
        i = self.first(c)
        r = c.get(self.endpoint(i, "audio/final"), headers={"Range": "bytes=0-127"})
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.data[:4], b"RIFF")
        self.assertNotIn("SOURCE", r.headers.get("Content-Disposition", ""))
        r.close()
        anonymous = self.app.test_client()
        self.assertEqual(anonymous.get(self.endpoint(i, "audio/final")).status_code, 401)

    def test_frozen_audio_replacement_rejected(self):
        c, h = self.login()
        i = self.first(c)
        url = self.endpoint(i, "audio/final")
        initial = c.get(url)
        self.assertEqual(initial.status_code, 200)
        initial.close()
        audio = self.root / "audio.wav"
        with wave.open(str(audio), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(24000)
            w.writeframes(b"\x01\x00" * 24000)
        self.assertEqual(c.get(url).status_code, 503)

    def test_repeat_initialization_does_not_shuffle_tasks(self):
        c, h = self.login()
        before = c.get("/api/tasks/tianjin-qc/items").json["items"]
        app2 = create_app(self.root, allowed_audio_roots=[self.root])
        client = app2.test_client()
        r = client.post(
            "/api/login", json={"passcode": self.credentials["codes"][1]["passcode"], "reviewer": "test"}
        )
        self.assertEqual(client.get("/api/tasks/tianjin-qc/items").json["items"], before)

    def test_current_catalog_rollover_keeps_old_task(self):
        c, h = self.login()
        i = self.first(c)
        before = c.get("/api/tasks/tianjin-qc/items/" + i).json
        ds = json.loads((self.root / "datasets.json").read_text())
        meta = Path(ds["datasets"][0]["meta_path"])
        m = json.loads(meta.read_text())
        m["release_id"] = "new-release"
        meta.write_text(json.dumps(m))
        app2 = create_app(self.root, allowed_audio_roots=[self.root])
        cc = app2.test_client()
        cc.post("/api/login", json={"passcode": self.credentials["codes"][1]["passcode"], "reviewer": "test"})
        after = cc.get("/api/tasks/tianjin-qc/items/" + i).json
        self.assertEqual(before["profile"], after["profile"])
        self.assertEqual(before["audio_variants"], after["audio_variants"])
        admin = app2.test_client()
        admin.post(
            "/api/login", json={"passcode": self.credentials["codes"][0]["passcode"], "reviewer": "admin"}
        )
        self.assertEqual(admin.get("/api/catalog?region=tianjin").json["total"], 8)

    def test_origin_and_unknown_payload(self):
        c, h = self.login()
        i = self.first(c)
        self.assertEqual(
            c.put(self.endpoint(i), headers={**h, "Origin": "https://evil.example"}, json={}).status_code, 403
        )
        self.assertEqual(
            c.put(self.endpoint(i), headers=h, json={"revision": 0, "payload": {"gold": True}}).status_code,
            400,
        )

    def exclusions(self, rules):
        tmp = self.root / "exclusions.tmp"
        tmp.write_text(json.dumps({"version": 1, "rules": rules}))
        tmp.replace(self.root / "exclusions.json")

    def test_retirement_hot_reload_exact_scope_and_preserved_history(self):
        d, dh = self.login("developer")
        a, ah = self.login()
        l, lh = self.login("listener")
        items = d.get("/api/tasks/tianjin-qc/items").json["items"]
        target = next(i for i in items if i["original_id"] == "tianjin-sample0")["id"]
        near = next(i for i in items if i["original_id"] == "tianjin-sample2")["id"]
        self.assertEqual(self.put(a, ah, target).status_code, 200)
        audio = a.get(self.endpoint(target, "audio/final"))
        self.assertEqual(audio.status_code, 200)
        audio.close()
        # A second worker shares the same policy and frozen data, without a restart.
        app2 = create_app(self.root, allowed_audio_roots=[self.root])
        other = app2.test_client()
        other.post(
            "/api/login", json={"passcode": self.credentials["codes"][1]["passcode"], "reviewer": "test"}
        )
        self.exclusions(
            [{"id": "excluded-story", "region": "tianjin", "bvids": ["BV1234567890"], "reason": "示例排除项"}]
        )
        for client in (d, a, other):
            task = client.get("/api/tasks/tianjin-qc").json["task"]
            self.assertEqual(task["count"], 16)
            self.assertEqual(task["frozen_count"], 18)
            self.assertEqual(task["retired_count"], 2)
            self.assertEqual(client.get(self.endpoint(target, "audio/final")).status_code, 410)
            self.assertEqual(client.get("/api/tasks/tianjin-qc/items/" + target).status_code, 410)
            self.assertEqual(client.get("/api/tasks/tianjin-qc/items/" + near).status_code, 200)
            self.assertEqual(client.get("/api/tasks/shanghai-qc").json["task"]["count"], 18)
        self.assertEqual(self.put(a, ah, target, revision=1).status_code, 410)
        self.assertEqual(
            a.post(
                self.endpoint(target, "timer"), headers=ah, json={"event_id": "retired", "action": "start"}
            ).status_code,
            410,
        )
        stats = a.get("/api/tasks/tianjin-qc/stats").json
        self.assertEqual(stats["reviewed"], 0)
        self.assertEqual(stats["retired_saved"], 1)
        retired = d.get("/api/tasks/tianjin-qc/retired").json
        self.assertEqual(retired["total"], 2)
        self.assertEqual(sum(i["review_count"] for i in retired["items"]), 1)
        self.assertEqual(a.get("/api/tasks/tianjin-qc/retired").status_code, 403)
        export = d.get("/api/tasks/tianjin-qc/export").json["reviews"][0]
        self.assertTrue(export["retired"])
        self.assertFalse(export["eligible_for_current_output"])
        with sqlite3.connect(self.root / "workbench.sqlite3") as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM review_history").fetchone()[0], 1)
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM task_items WHERE task_id='tianjin-qc'").fetchone()[0], 18
            )
        # A showcase with no active material is no longer advertised to listeners.
        self.assertFalse(any(t["id"] == "tianjin-show" for t in l.get("/api/tasks").json["tasks"]))
        self.exclusions([])
        self.assertEqual(a.get("/api/tasks/tianjin-qc").json["task"]["reviewed"], 1)

    def test_retirement_prevents_future_selection_and_pending_publish(self):
        d, h = self.login("developer")
        draft = d.post(
            "/api/tasks",
            headers=h,
            json={
                "region": "tianjin",
                "title": "before retirement",
                "selection": {"item_ids": ["tianjin-sample0"]},
            },
        ).json["task"]["id"]
        self.exclusions(
            [
                {
                    "id": "source",
                    "region": "tianjin",
                    "source_ids": ["bilibili:BV1234567890:p1"],
                    "reason": "confirmed negative source",
                }
            ]
        )
        self.assertEqual(
            d.post("/api/tasks/" + draft + "/publish", headers=h).json["error"], "retired_assets"
        )
        self.assertEqual(
            d.post(
                "/api/tasks",
                headers=h,
                json={"region": "tianjin", "title": "after", "selection": {"item_ids": ["tianjin-sample0"]}},
            ).json["error"],
            "retired_assets",
        )
        catalog = d.get("/api/catalog?region=tianjin").json
        self.assertEqual(catalog["total"], 7)
        self.assertEqual(catalog["retired_count"], 1)
        task = d.post(
            "/api/tasks",
            headers=h,
            json={"region": "tianjin", "title": "remaining", "selection": {"queue": "all", "limit": 20}},
        ).json["task"]["id"]
        r = d.post("/api/tasks/" + task + "/publish", headers=h)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json["task"]["count"], 7)

    def test_retirement_of_gold_excludes_scoring_and_new_gold_selection(self):
        d, dh = self.login("developer")
        a, ah = self.login()
        gold = next(i for i in d.get("/api/tasks/tianjin-qc/items").json["items"] if i["is_gold"])
        truth = d.get("/api/tasks/tianjin-qc/items/" + gold["id"]).json["gold_truth"]
        self.assertEqual(self.put(a, ah, gold["id"], truth["decision"]).status_code, 200)
        self.exclusions(
            [
                {
                    "id": "bad-gold-asset",
                    "region": "tianjin",
                    "item_ids": [gold["original_id"]],
                    "reason": "asset withdrawal",
                }
            ]
        )
        self.assertEqual(d.get("/api/gold/" + truth["gold_id"] + "/audio").status_code, 410)
        self.assertEqual(
            d.post(
                "/api/gold/" + truth["gold_id"] + "/approve",
                headers=dh,
                json={"decision": truth["decision"], "provenance": "test"},
            ).status_code,
            410,
        )
        stats = d.get("/api/tasks/tianjin-qc/stats").json["reviewers"][0]
        self.assertEqual(stats["gold_retired"], 1)
        self.assertIsNone(stats["gold_accuracy"])
        export = d.get("/api/tasks/tianjin-qc/export").json["reviews"][0]
        self.assertFalse(export["valid_for_scoring"])
        self.assertEqual(export["invalidation_reason"], "asset_retired")
        task = d.post(
            "/api/tasks",
            headers=dh,
            json={
                "region": "tianjin",
                "title": "too few controls",
                "selection": {"queue": "all", "limit": 2},
                "gold_count": 10,
            },
        ).json["task"]["id"]
        self.assertEqual(
            d.post("/api/tasks/" + task + "/publish", headers=dh).json["error"], "insufficient_gold"
        )

    def test_retirement_policy_fails_closed_and_bvid_parse_is_exact(self):
        self.assertEqual(source_bvid({"source_id": "bilibili:BV1234567890:p43"}), "BV1234567890")
        for source in (
            "bilibili:BV1234567890x:p43",
            "title mentions BV1234567890",
            "bilibili:BV1234567890:p0",
        ):
            self.assertIsNone(source_bvid({"source_id": source}))
        a, h = self.login()
        (self.root / "exclusions.json").write_text("{broken")
        self.assertEqual(a.get("/api/tasks").status_code, 503)


if __name__ == "__main__":
    unittest.main()
