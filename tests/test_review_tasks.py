"""Audit tasks use frozen source versions and enforce developer-only access."""

import json
import sqlite3
import unittest

from server import create_app
from tests import test_backend


class ReviewTasksTest(unittest.TestCase):
    def setUp(self):
        self.fixture = test_backend.WorkbenchTest()
        self.fixture.setUp()
        self.app = self.fixture.app
        self.root = self.fixture.root
        self.dev, self.dh = self.fixture.login("developer", "admin")
        self.ann, self.ah = self.fixture.login("annotator", "source")
        self.source = "tianjin-qc"
        rows = self.dev.get("/api/tasks/" + self.source + "/items").json["items"]
        self.ordinary = [r for r in rows if not r["is_gold"]]
        self.gold = [r for r in rows if r["is_gold"]]
        self.payloads = {}
        for row in rows:
            if row["is_gold"]:
                payload = {"decision": self.dev.get(self.base(row["id"])).json["gold_truth"]["decision"]}
                if row == self.gold[0]:
                    payload["transcript_correct"] = False
                if row == self.gold[1]:
                    payload["transcript_correct"] = True
            else:
                index = self.ordinary.index(row)
                payload = {"decision": "天津话"}
                extras = [
                    {"decision": "非天津话"},
                    {"decision": "不确定"},
                    {"corrected_text": "人工修订的正文。"},
                    {"transcript_correct": True},
                    {"asr_preference": "均可"},
                    {"notes": "疑似郊区口音"},
                    {"punctuation": "需修改"},
                    {"notes": "这里有漏词"},
                ]
                payload.update(extras[index])
            result = self.ann.put(
                self.base(row["id"]) + "/review",
                headers=self.ah,
                json={"revision": 0, "payload": payload, "complete": True},
            )
            self.assertEqual(result.status_code, 200)
            self.payloads[row["id"]] = result.json["payload"]

    def tearDown(self):
        self.fixture.tearDown()

    def base(self, item, task=None):
        return f"/api/tasks/{task or self.source}/items/{item}"

    def options(self, kind="dialect", **kwargs):
        return {
            "source_actor": "annotator:source",
            "task_id": "tianjin-audit-" + kind,
            "audit_kind": kind,
            "positive_count": 2,
            "control_count": 2,
            **kwargs,
        }

    def preview(self, body=None):
        return self.dev.post(
            f"/api/tasks/{self.source}/audit-preview", headers=self.dh, json=body or self.options()
        )

    def create(self, body=None):
        return self.dev.post(
            f"/api/tasks/{self.source}/audit-tasks", headers=self.dh, json=body or self.options()
        )

    def source_rows(self):
        with sqlite3.connect(self.root / "workbench.sqlite3") as db:
            return db.execute(
                "SELECT r.* FROM reviews r JOIN task_items ti ON ti.id=r.item_id WHERE ti.task_id=? ORDER BY r.item_id,r.actor",
                (self.source,),
            ).fetchall()

    def test_dialect_selection_reuses_exact_gold_and_keeps_source_immutable(self):
        before = self.source_rows()
        preview = self.preview()
        self.assertEqual(preview.status_code, 200)
        plan = preview.json
        self.assertEqual(plan["summary"]["total"], 14)
        self.assertEqual(plan["summary"]["gold"], 10)
        self.assertEqual(plan["summary"]["ordinary_negative_or_uncertain"], 2)
        self.assertEqual(plan["summary"]["positive_sample_count"], 2)
        self.assertEqual(plan["summary"]["reason_counts"]["asr_feedback"], 0)
        self.assertEqual({r["item_id"] for r in plan["items"] if r["is_gold"]}, {r["id"] for r in self.gold})
        body = self.options(expected_plan_sha256=plan["plan_sha256"])
        made = self.create(body)
        self.assertEqual(made.status_code, 201)
        self.assertTrue(made.json["task"]["developer_only"])
        self.assertFalse(made.json["task"]["listener_visible"])
        task = made.json["task"]["id"]
        newrows = self.dev.get(f"/api/tasks/{task}/items").json["items"]
        for row in newrows:
            detail = self.dev.get(self.base(row["id"], task)).json
            source = detail["source_review"]
            self.assertEqual(source["payload"], self.payloads[source["item_id"]])
            self.assertEqual(detail["gold_truth"], source["gold_truth"])
            self.assertEqual(detail["review"]["revision"], 0)
            self.assertFalse(detail["review"]["completed"])
            with sqlite3.connect(self.root / "workbench.sqlite3") as db:
                old = db.execute(
                    "SELECT asset_id,is_gold,truth FROM task_items WHERE id=?", (source["item_id"],)
                ).fetchone()
                new = db.execute(
                    "SELECT asset_id,is_gold,truth FROM task_items WHERE id=?", (row["id"],)
                ).fetchone()
                self.assertEqual(
                    json.loads(old[2]) if old[2] else None, json.loads(new[2]) if new[2] else None
                )
                self.assertEqual(old[:2], new[:2])
        self.assertEqual(before, self.source_rows())
        self.assertEqual(self.create(body).status_code, 200)
        self.assertEqual(len(newrows), self.create(body).json["task"]["count"])
        self.assertEqual(self.create(self.options(positive_count=3)).status_code, 409)

    def test_private_task_acl_survives_restart_and_all_item_routes(self):
        task = self.create().json["task"]["id"]
        item = self.dev.get(f"/api/tasks/{task}/items").json["items"][0]["id"]
        listener, lh = self.fixture.login("listener")
        for client, headers in [(self.ann, self.ah), (listener, lh)]:
            self.assertNotIn(task, [t["id"] for t in client.get("/api/tasks").json["tasks"]])
            for path in [
                f"/api/tasks/{task}",
                f"/api/tasks/{task}/items",
                f"/api/tasks/{task}/stats",
                f"/api/tasks/{task}/export",
                f"/api/tasks/{task}/retired",
                self.base(item, task),
                self.base(item, task) + "/history",
                self.base(item, task) + "/audio/final",
            ]:
                self.assertEqual(client.get(path).status_code, 403, path)
            self.assertEqual(
                client.put(
                    self.base(item, task) + "/review",
                    headers=headers,
                    json={"revision": 0, "payload": {"decision": "天津话"}, "complete": True},
                ).status_code,
                403,
            )
            self.assertEqual(
                client.post(
                    self.base(item, task) + "/timer",
                    headers=headers,
                    json={"event_id": "not-allowed", "action": "start"},
                ).status_code,
                403,
            )
            self.assertEqual(
                client.post(
                    f"/api/tasks/{self.source}/audit-preview", headers=headers, json=self.options()
                ).status_code,
                403,
            )
        self.assertEqual(
            self.dev.patch(
                f"/api/tasks/{task}", headers=self.dh, json={"listener_visible": True}
            ).status_code,
            400,
        )
        audio = self.dev.get(self.base(item, task) + "/audio/final", headers={"Range": "bytes=0-127"})
        self.assertEqual(audio.status_code, 206)
        audio.close()
        second = create_app(self.root, allowed_audio_roots=[self.root])
        client = second.test_client()
        client.post(
            "/api/login",
            json={"reviewer": "other", "passcode": self.fixture.credentials["codes"][1]["passcode"]},
        )
        self.assertEqual(client.get(self.base(item, task)).status_code, 403)

    def test_source_version_frozen_and_review_independent(self):
        task = self.create().json["task"]["id"]
        item = self.dev.get(f"/api/tasks/{task}/items").json["items"][0]["id"]
        frozen = self.dev.get(self.base(item, task)).json["source_review"]
        self.ann.put(
            self.base(frozen["item_id"]) + "/review",
            headers=self.ah,
            json={
                "revision": frozen["revision"],
                "payload": {"decision": "不确定", "notes": "原标注后续修订"},
                "complete": True,
            },
        )
        before = self.source_rows()
        result = self.dev.put(
            self.base(item, task) + "/review",
            headers=self.dh,
            json={
                "revision": 0,
                "payload": {"decision": "天津话", "notes": "独立复核结论"},
                "complete": True,
            },
        )
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.json["completed"])
        detail = self.dev.get(self.base(item, task)).json
        self.assertEqual(detail["source_review"], frozen)
        self.assertEqual(detail["review"]["payload"]["notes"], "独立复核结论")
        self.assertEqual(before, self.source_rows())
        exported = self.dev.get(f"/api/tasks/{task}/export").json["reviews"][0]
        self.assertEqual(exported["source_review"], frozen)

    def test_asr_selection_controls_and_completion_without_dialect(self):
        options = self.options("asr", control_count=10)
        plan = self.preview(options).json
        issues = {self.ordinary[i]["id"] for i in (2, 6, 7)} | {self.gold[0]["id"]}
        self.assertEqual(
            {r["item_id"] for r in plan["items"] if "asr_feedback" in r["selection_reasons"]}, issues
        )
        self.assertEqual(plan["summary"]["asr_control_pool"], 3)
        self.assertEqual(plan["summary"]["asr_control_count"], 3)
        self.assertEqual(plan["summary"]["asr_control_shortfall"], 7)
        self.assertEqual(plan["summary"]["total"], 7)
        self.assertEqual(plan["summary"]["reason_counts"]["gold"], 0)
        task = self.create(options).json["task"]["id"]
        rows = self.dev.get(f"/api/tasks/{task}/items").json["items"]
        item = next(r["id"] for r in rows if r["is_gold"])
        base = self.base(item, task)
        self.assertEqual(
            self.dev.put(
                base + "/review", headers=self.dh, json={"revision": 0, "payload": {}, "complete": True}
            ).json["error"],
            "asr_feedback_required",
        )
        saved = self.dev.put(
            base + "/review",
            headers=self.dh,
            json={"revision": 0, "payload": {"transcript_correct": True}, "complete": True},
        )
        self.assertEqual(saved.status_code, 200)
        self.assertTrue(saved.json["completed"])
        self.assertEqual(saved.json["payload"]["decision"], "")
        stats = self.dev.get(f"/api/tasks/{task}/stats").json
        self.assertFalse(stats["gold_scoring_enabled"])
        self.assertEqual(stats["reviewers"][0]["asr_completed"], 1)
        self.assertIsNone(stats["reviewers"][0]["gold_accuracy"])
        self.assertEqual(stats["reviewers"][0]["gold_errors"], [])
        exported = self.dev.get(f"/api/tasks/{task}/export").json["reviews"][0]
        self.assertFalse(exported["valid_for_scoring"])
        self.assertEqual(exported["invalidation_reason"], "asr_audit_not_scored")
        # A dialect-only answer cannot complete an ASR review; the source GT stays intact.
        other = next(r["id"] for r in rows if r["id"] != item)
        self.assertEqual(
            self.dev.put(
                self.base(other, task) + "/review",
                headers=self.dh,
                json={"revision": 0, "payload": {"decision": "天津话"}, "complete": True},
            ).status_code,
            400,
        )

    def test_preview_guard_retirements_and_actor_isolation(self):
        plan = self.preview().json
        selected = plan["items"][0]
        self.ann.put(
            self.base(selected["item_id"]) + "/review",
            headers=self.ah,
            json={"revision": 1, "payload": {"decision": "不确定", "notes": "版本变化"}, "complete": True},
        )
        self.assertEqual(self.create(self.options(expected_plan_sha256=plan["plan_sha256"])).status_code, 409)
        self.fixture.exclusions(
            [
                {
                    "id": "hide-audit-source",
                    "region": "tianjin",
                    "reason": "test",
                    "asset_ids": [selected["asset_id"]],
                }
            ]
        )
        new = self.preview().json
        self.assertEqual(new["summary"]["retired_excluded"], 1)
        self.assertNotIn(selected["item_id"], [r["item_id"] for r in new["items"]])
        self.assertEqual(self.preview(self.options(source_actor="annotator:unknown")).status_code, 400)
        for changed in (
            {"source_actor": "developer:admin"},
            {"audit_kind": "unknown"},
            {"positive_count": True},
            {"control_count": -1},
            {"task_id": self.source},
        ):
            self.assertEqual(self.preview(self.options(**changed)).status_code, 400)


if __name__ == "__main__":
    unittest.main()
