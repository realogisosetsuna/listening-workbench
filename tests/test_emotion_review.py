"""Exercise both linked emotion tasks against a private SQLite database."""

import hashlib
import json
import tempfile
import unittest
import wave
from pathlib import Path

from core.emotion import review as emotion
from server import create_app


class EmotionFixture:
    quality_controls = False

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

        def write(name, value):
            (self.root / name).write_text(json.dumps(value))

        self.audio = self.root / "one.wav"
        with wave.open(str(self.audio), "wb") as stream:
            stream.setparams((1, 2, 16000, 1600, "NONE", "not compressed"))
            stream.writeframes(bytes(3200))
        variant = {
            "path": str(self.audio),
            "file_sha256": hashlib.sha256(self.audio.read_bytes()).hexdigest(),
            "duration": 0.1,
        }
        descs = [{"id": i, "text": f"secret description {i}"} for i in "abcd"]
        release = "test-202611"
        items, seeds = [], []
        for task, part in emotion.PARTS.items():
            ids = []
            for index in range(3):
                identity = f"p{part}-{index}"
                ids.append(identity)
                items.append(
                    {
                        "id": identity,
                        "audio_sha256": hashlib.sha256(bytes(3200)).hexdigest(),
                        "audio_variants": dict.fromkeys(
                            ("final", "A", "B") if part == 1 else ("final",), variant
                        ),
                        "duration": 0.1,
                        "emotion": {"part": part, "lang": "en", "descs": [] if part == 1 else descs},
                    }
                )
            if self.quality_controls:
                items[-2]["emotion"]["qc"] = {"kind": "acted"}
                items[-1]["emotion"]["qc"] = {"kind": "repeat", "of": ids[0]}
            seeds.append(
                {
                    "id": task,
                    "region": "emotion",
                    "title": task,
                    "status": "published",
                    "show_asr": False,
                    "listener_visible": True,
                    "item_ids": ids,
                }
            )
        write("meta.json", {"release_id": release})
        write(
            "datasets.json",
            {
                "datasets": [
                    {
                        "region": "emotion",
                        "catalog_path": str(self.root / "catalog.jsonl"),
                        "meta_path": str(self.root / "meta.json"),
                    }
                ]
            },
        )
        (self.root / "catalog.jsonl").write_text("\n".join(json.dumps(i) for i in items))
        write("seed_tasks.json", {"tasks": seeds})
        codes = [
            {"id": role, "role": role, "passcode": role + "-temporary", "regions": ["emotion"]}
            for role in ("annotator", "developer", "listener")
        ]
        codes.append({"id": "dialect", "role": "annotator", "passcode": "dialect-only-code"})
        write("credentials.json", {"session_secret": "offline-tests-only-" * 3, "version": 1, "codes": codes})
        self.app = create_app(self.root, allowed_audio_roots=[self.root])
        self.app.testing = True
        self.part1 = "/api/tasks/" + emotion.COMPARISON
        self.part2 = "/api/tasks/" + emotion.RATING

    def client(self, role="annotator", reviewer="R1"):
        c = self.app.test_client()
        response = c.post("/api/login", json={"reviewer": reviewer, "passcode": role + "-temporary"})
        self.assertEqual(response.status_code, 200)
        c.environ_base["HTTP_X_WORKBENCH_SESSION"] = response.json["client_session_token"]
        return c


class EmotionWorkflowTest(EmotionFixture, unittest.TestCase):
    def test_developer_can_review_both_parts_in_either_order(self):
        baseline_time = "2026-11-20T15:00:00+00:00"
        for has_old_phase in (False, True):
            reviewer = "returning" if has_old_phase else "new"
            with self.subTest(reviewer=reviewer):
                dev = self.client("developer", reviewer=reviewer)
                actor = "developer:" + reviewer
                first_items = dev.get(self.part1 + "/items").json["items"]
                comparison = {
                    **emotion.initial(1),
                    "heard": {"ref": True, "A": True, "B": True},
                    "choice": "A",
                }
                if has_old_phase:
                    for row in first_items:
                        saved = dev.put(
                            self.part1 + "/items/" + row["id"] + "/review",
                            json={"revision": 0, "payload": comparison, "complete": True},
                        )
                        self.assertEqual(saved.status_code, 200)
                    with self.app.extensions["connect"]() as db:
                        db.execute("INSERT INTO emotion_phase VALUES(?,?)", (actor, baseline_time))

                tasks = dev.get("/api/tasks").json["tasks"]
                self.assertEqual({t["id"] for t in tasks}, set(emotion.PARTS))
                for task in tasks:
                    self.assertTrue(task["part2_available"])
                    self.assertTrue(task["part2_started"])
                    self.assertFalse(task["part1_locked"])
                    self.assertFalse(task["read_only"])
                rating = dev.get(self.part2 + "/items")
                self.assertEqual(rating.status_code, 200)
                item = self.part2 + "/items/" + rating.json["items"][0]["id"]
                detail = dev.get(item).json
                self.assertEqual(detail["emotion"]["descs"], [])
                with dev.get(detail["audio_variants"][0]["url"], headers={"Range": "bytes=0-31"}) as audio:
                    self.assertEqual(audio.status_code, 206)
                started = dev.post(
                    item + "/timer", json={"event_id": "rate-first", "action": "start", "listening": True}
                )
                self.assertEqual(started.status_code, 200)
                self.assertTrue(started.json["running"])
                payload = dict(detail["review"]["payload"], heard=True, category="Happy", intensity="high")
                draft = dev.put(item + "/review", json={"revision": 0, "payload": payload})
                self.assertEqual(draft.status_code, 200)
                self.assertFalse(draft.json["completed"])
                self.assertEqual(draft.json["emotion"]["descs"], [])
                payload["confirmed"] = True
                confirmed = dev.put(item + "/review", json={"revision": 1, "payload": payload})
                self.assertEqual(confirmed.status_code, 200)
                self.assertEqual(len(confirmed.json["emotion"]["descs"]), 4)
                payload["desc"] = dict.fromkeys("abcd", 4)
                submitted = dev.put(
                    item + "/review", json={"revision": 2, "payload": payload, "complete": True}
                )
                self.assertEqual(submitted.status_code, 200)
                self.assertTrue(submitted.json["completed"])
                self.assertEqual(dev.get(item).json["review"]["payload"], payload)

                # Older clients may still post /begin. Both kinds of developer retain their original phase records.
                self.assertEqual(dev.post(self.part2 + "/begin").status_code, 200)
                with self.app.extensions["connect"]() as db:
                    stamps = [
                        r[0]
                        for r in db.execute("SELECT started_at FROM emotion_phase WHERE actor=?", (actor,))
                    ]
                self.assertEqual(stamps, [baseline_time] if has_old_phase else [])
                first = self.part1 + "/items/" + first_items[0]["id"]
                revision = dev.get(first).json["review"]["revision"]
                comparison["choice"] = "B"
                returned = dev.put(
                    first + "/review", json={"revision": revision, "payload": comparison, "complete": True}
                )
                self.assertEqual(returned.status_code, 200)
                self.assertEqual(dev.get(first).json["review"]["payload"]["choice"], "B")

    def test_listener_can_play_both_parts_without_starting_a_review(self):
        listener = self.client("listener")
        self.assertEqual({t["id"] for t in listener.get("/api/tasks").json["tasks"]}, set(emotion.PARTS))
        for base in (self.part1, self.part2):
            summary = listener.get(base).json["task"]
            self.assertTrue(summary["read_only"])
            self.assertFalse(summary["part2_started"])
            self.assertTrue(summary["part2_available"])
            first = listener.get(base + "/items").json["items"][0]
            url = base + "/items/" + first["id"]
            detail = listener.get(url).json
            self.assertFalse({"review", "timer", "evidence", "other_reviews"} & detail.keys())
            self.assertEqual(detail["emotion"]["descs"], [])
            variants = detail["audio_variants"]
            self.assertEqual(len(variants), 3 if base == self.part1 else 1)
            for variant in variants:
                with listener.get(variant["url"], headers={"Range": "bytes=0-31"}) as response:
                    self.assertEqual(response.status_code, 206)
            for suffix in ("/my-export", "/export", "/stats"):
                self.assertEqual(listener.get(base + suffix).status_code, 403)
            self.assertEqual(listener.get(url + "/history").status_code, 403)
            self.assertEqual(listener.put(url + "/review", json={}).status_code, 403)
            self.assertEqual(listener.post(url + "/timer", json={}).status_code, 403)
            self.assertEqual(listener.post(base + "/begin").status_code, 403)
        dev = self.client("developer")
        self.assertEqual(dev.patch(self.part2, json={"listener_visible": False}).status_code, 200)
        self.assertEqual(listener.get(self.part2 + "/items").status_code, 403)
        self.assertEqual(dev.patch(self.part2, json={"listener_visible": True}).status_code, 200)
        self.assertEqual(listener.get(self.part2 + "/items").status_code, 200)

    def test_frozen_phases_blind_reviews_and_exports(self):
        c = self.client()
        self.assertEqual(c.get(self.part2 + "/items").status_code, 403)
        self.assertEqual(c.post(self.part2 + "/begin").status_code, 409)
        item_id = self.client("listener").get(self.part2 + "/items").json["items"][0]["id"]
        locked = self.part2 + "/items/" + item_id
        self.assertEqual(c.get(locked).status_code, 403)
        self.assertEqual(
            c.put(locked + "/review", json={"revision": 0, "payload": emotion.initial(2)}).status_code, 403
        )
        self.assertEqual(
            c.post(locked + "/timer", json={"event_id": "phase-test", "action": "start"}).status_code, 403
        )
        scoped = self.app.test_client()
        scoped.post("/api/login", json={"reviewer": "test", "passcode": "dialect-only-code"})
        self.assertEqual(scoped.get(self.part1).status_code, 403)

        def put(url, revision, payload, done=False):
            return c.put(url + "/review", json={"revision": revision, "payload": payload, "complete": done})

        order = c.get(self.part1 + "/items").json["items"]
        self.assertEqual(order, self.client().get(self.part1 + "/items").json["items"])
        for entry in order:
            url = self.part1 + "/items/" + entry["id"]
            item = c.get(url).json
            self.assertEqual(item["ordinal"], entry["ordinal"])
            self.assertEqual([v["id"] for v in item["audio_variants"]], ["final", "A", "B"])
            self.assertNotIn("evidence", item)
            self.assertNotIn("timing", item)
            payload = emotion.initial(1)
            payload["choice"] = "tie"
            self.assertEqual(put(url, 0, payload, True).status_code, 400)
            payload["heard"] = dict.fromkeys(payload["heard"], True)
            self.assertEqual(put(url, 0, payload, True).status_code, 200)
            self.assertEqual(put(url, 0, payload, True).status_code, 409)
        self.assertTrue(c.get(self.part2).json["task"]["part2_available"])
        self.assertEqual(c.post(self.part2 + "/begin").status_code, 200)
        self.assertEqual(c.post(self.part2 + "/begin").status_code, 200)
        locked_review = put(url, 1, payload)
        self.assertEqual(locked_review.status_code, 409)
        self.assertEqual(locked_review.json["error"], "emotion_part1_locked")
        self.assertFalse(self.client(reviewer="R2").get(self.part2).json["task"]["part2_available"])

        item_id = c.get(self.part2 + "/items").json["items"][0]["id"]
        url = self.part2 + "/items/" + item_id
        self.assertEqual(c.get(self.part1 + "/items/" + item_id).status_code, 404)
        item = c.get(url)
        self.assertNotIn(b"secret description", item.data)
        payload = item.json["review"]["payload"]
        payload.update(heard=True, confirmed=True, category="Unsure", intensity="mid", issue=True)
        self.assertEqual(put(url, 0, {**payload, "desc": {"a": 5}}).status_code, 400)
        reply = put(url, 0, payload)
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(len(reply.json["emotion"]["descs"]), 4)
        self.assertEqual(put(url, 1, {**payload, "category": "Happy"}).status_code, 409)
        self.assertEqual(put(url, 1, payload, True).status_code, 400)
        payload.update(desc=dict.fromkeys("abcd", 4), comment="test")
        self.assertEqual(put(url, 1, payload, True).status_code, 200)
        self.assertEqual(c.get(url).json["review"]["payload"], payload)
        self.assertEqual(c.get(self.part2 + "/my-export").json["reviews"][0]["payload"], payload)
        self.assertEqual(c.get(self.part2 + "/export").status_code, 403)
        dev = self.client("developer")
        stats = dev.get(self.part2 + "/stats").json
        self.assertEqual(stats["reviewers"][0]["answer_counts"], {"Unsure": 1})
        self.assertFalse(stats["gold_scoring_enabled"])
        record = dev.get(self.part2 + "/export").json["reviews"][0]
        self.assertEqual(record["release_id"], "test-202611")
        self.assertEqual(record["payload"], payload)
        self.assertEqual(len(record["emotion"]["descs"]), 4)
        audit_url = record["audio_urls"]["final"]
        self.assertEqual(c.get(audit_url).status_code, 403)
        with dev.get(audit_url, headers={"Range": "bytes=0-31"}) as served:
            self.assertEqual(served.status_code, 206)


class EmotionQCTest(EmotionFixture, unittest.TestCase):
    quality_controls = True

    def test_blinding_scoring_and_revisions(self):
        dev = self.client("developer")
        annotator = self.client()
        listener = self.client("listener")
        for part, base in enumerate((self.part1, self.part2), 1):
            if part == 2:
                self.assertEqual(annotator.post(base + "/begin").status_code, 200)
            endpoint = base + "/emotion-keys"
            self.assertEqual(listener.get(endpoint).status_code, 403)
            self.assertEqual(annotator.get(endpoint).status_code, 403)
            keys = dev.get(endpoint).json["items"]
            self.assertEqual(len(keys), 1)
            key = keys[0]
            target = endpoint + "/" + key["item_id"]
            self.assertIsNone(key["expected"])
            value = "B" if part == 1 else "Happy"
            settings = {"expected": value, "evidence": "经数据负责人复核", "revision": 0}
            if part == 2:
                settings.update(intensity_min="mid", intensity_max="high")
            self.assertEqual(annotator.put(target, json=settings).status_code, 403)
            self.assertEqual(dev.put(target, json={**settings, "evidence": " "}).status_code, 400)
            self.assertEqual(dev.put(target, json=settings).status_code, 200)
            self.assertEqual(dev.put(target, json=settings).status_code, 409)
            records = (
                dev.get(base + "/items").json["items"]
                if part == 1
                else listener.get(base + "/items").json["items"]
            )
            # Directly read the private fixture to associate the base and repeat; public API hides this mapping.
            with self.app.extensions["connect"]() as db:
                ids = dict(
                    db.execute(
                        "SELECT ti.id,a.original_id FROM task_items ti JOIN assets a ON a.id=ti.asset_id WHERE ti.task_id=?",
                        (base.split("/")[-1],),
                    )
                )
            for row in records:
                item_id = row["id"]
                is_repeated = ids[item_id].endswith("-2")
                url = base + "/items/" + item_id
                item = annotator.get(url)
                self.assertNotIn("qc", item.json["emotion"])
                self.assertNotIn(key["original_id"].encode(), item.data)
                payload = emotion.initial(part)
                if part == 1:
                    payload.update(heard={"ref": True, "A": True, "B": True}, choice="B")
                    revision = 0
                else:
                    payload.update(
                        heard=True,
                        category="Happy",
                        intensity="low" if is_repeated else "mid",
                        confirmed=True,
                    )
                    self.assertEqual(
                        annotator.put(url + "/review", json={"revision": 0, "payload": payload}).status_code,
                        200,
                    )
                    if item_id == key["item_id"]:
                        draft_scores = dev.get(base + "/stats").json["reviewers"][0]["emotion_qc"]
                        self.assertEqual((draft_scores["scored"], draft_scores["intensity_scored"]), (0, 0))
                        draft = next(
                            r for r in dev.get(base + "/export").json["reviews"] if r["item_id"] == item_id
                        )
                        self.assertFalse(draft["valid_for_intensity_scoring"])
                        self.assertIsNone(draft["matches_intensity_key"])
                    payload["desc"] = {c: 2 if c == "a" and is_repeated else 4 for c in "abcd"}
                    revision = 1
                self.assertEqual(
                    annotator.put(
                        url + "/review", json={"revision": revision, "payload": payload, "complete": True}
                    ).status_code,
                    200,
                )
            stats = dev.get(base + "/stats").json
            expected_totals = {"acted_count": 1, "keyed_count": 1, "repeat_count": 1}
            if part == 2:
                expected_totals["intensity_keyed_count"] = 1
                expected_totals["description_keyed_count"] = 0
            self.assertEqual(stats["emotion_qc"], expected_totals)
            reviewer = stats["reviewers"][0]
            self.assertEqual(reviewer["completed_count"], 3)
            self.assertEqual(reviewer["ordinary_completed"], 1)
            scores = reviewer["emotion_qc"]
            self.assertEqual(
                [scores[k] for k in ("acted_completed", "scored", "correct", "repeat_pairs", "repeat_agree")],
                [1] * 5,
            )
            if part == 2:
                self.assertEqual(
                    [scores[k] for k in ("intensity_agree", "description_pairs", "description_agree")],
                    [0, 4, 3],
                )
                self.assertEqual((scores["intensity_scored"], scores["intensity_correct"]), (1, 1))
            self.assertNotIn("emotion_qc", annotator.get(base + "/stats").json)
            self.assertNotIn(key["original_id"].encode(), annotator.get(base + "/my-export").data)
            self.assertEqual(set(annotator.get(base + "/my-export").json["order"]), set(ids))
            exported = dev.get(base + "/export").json
            self.assertEqual(sum(r["eligible_for_current_output"] for r in exported["reviews"]), 1)
            scored = [r for r in exported["reviews"] if r["valid_for_scoring"]]
            self.assertEqual(len(scored), 1)
            self.assertTrue(scored[0]["matches_key"])
            if part == 2:
                self.check_intensity_revisions(dev, annotator, listener, key["item_id"])
                continue
            self.assertEqual(
                dev.put(target, json={**settings, "expected": None, "revision": 1}).status_code, 200
            )
            self.assertFalse(dev.get(base + "/stats").json["reviewers"][0]["emotion_qc"]["scored"])
            self.assertEqual(len(dev.get(base + "/export").json["emotion_key_history"]), 2)

    def check_intensity_revisions(self, dev, annotator, listener, item_id):
        base = self.part2
        endpoint = base + "/emotion-keys"
        target = endpoint + "/" + item_id
        evidence = "private range rationale"

        # The acted answer is Happy/mid; the repeat independently disagrees on intensity.
        # Each revision below re-scores the same completed review.
        cases = [
            ("Sad", {"intensity_min": "low", "intensity_max": "mid"}, ("low", "mid"), False, True),
            ("Happy", {}, ("low", "mid"), True, True),  # old client editing only the category
            (None, {"intensity_min": "mid", "intensity_max": "mid"}, ("mid", "mid"), None, True),
            (None, {"intensity_min": "high", "intensity_max": "high"}, ("high", "high"), None, False),
            ("Happy", {"intensity_min": None, "intensity_max": None}, (None, None), True, None),
            (None, {"intensity_min": "low", "intensity_max": "high"}, ("low", "high"), None, True),
            (None, {"intensity_min": None, "intensity_max": None}, (None, None), None, None),
        ]
        history_ranges = [("mid", "high")]
        for revision, (category, patch, bounds, category_hit, intensity_hit) in enumerate(cases, 1):
            with self.subTest(revision=revision):
                change = {"expected": category, "evidence": evidence, "revision": revision, **patch}
                self.assertEqual(dev.put(target, json=change).status_code, 200)
                self.assertEqual(dev.put(target, json=change).status_code, 409)
                current = dev.get(endpoint).json["items"][0]
                self.assertEqual((current["intensity_min"], current["intensity_max"]), bounds)
                self.assertEqual(current["expected"], category)
                self.assertEqual(current["revision"], revision + 1)
                stats = dev.get(base + "/stats").json
                counts = stats["emotion_qc"]
                scores = stats["reviewers"][0]["emotion_qc"]
                category_count = int(category_hit is not None)
                intensity_count = int(intensity_hit is not None)
                self.assertEqual(stats["gold_scoring_enabled"], bool(category_count or intensity_count))
                self.assertEqual(
                    (counts["keyed_count"], counts["intensity_keyed_count"]),
                    (category_count, intensity_count),
                )
                self.assertEqual(
                    (scores["scored"], scores["correct"]), (category_count, int(category_hit is True))
                )
                self.assertEqual(
                    (scores["intensity_scored"], scores["intensity_correct"]),
                    (intensity_count, int(intensity_hit is True)),
                )
                self.assertEqual((scores["repeat_pairs"], scores["intensity_agree"]), (1, 0))
                exported = dev.get(base + "/export").json
                acted = next(r for r in exported["reviews"] if r["item_id"] == item_id)
                self.assertEqual(acted["matches_key"], category_hit)
                self.assertEqual(acted["matches_intensity_key"], intensity_hit)
                self.assertEqual(acted["valid_for_intensity_scoring"], bool(intensity_count))
                if intensity_count:
                    self.assertEqual(
                        (acted["truth"]["intensity_min"], acted["truth"]["intensity_max"]), bounds
                    )
                history_ranges.append(bounds)
                self.assertEqual(
                    [(h["intensity_min"], h["intensity_max"]) for h in exported["emotion_key_history"]],
                    history_ranges,
                )
                self.assertEqual(exported["emotion_key_history"][-1]["evidence"], evidence)

                for client, suffix in (
                    (annotator, "/my-export"),
                    (annotator, "/stats"),
                    (annotator, "/items/" + item_id),
                    (listener, "/items/" + item_id),
                ):
                    blind = client.get(base + suffix)
                    self.assertEqual(blind.status_code, 200)
                    for private in (
                        b"intensity_min",
                        b"intensity_max",
                        b"matches_intensity_key",
                        evidence.encode(),
                    ):
                        self.assertNotIn(private, blind.data)

    def test_reject_invalid_intensity_keys(self):
        dev = self.client("developer")
        for base, expected in ((self.part1, "B"), (self.part2, "Happy")):
            endpoint = base + "/emotion-keys"
            key = dev.get(endpoint).json["items"][0]
            target = endpoint + "/" + key["item_id"]
            settings = {"expected": expected, "evidence": "fixture evidence", "revision": 0}
            invalid = (
                [{"intensity_min": "low", "intensity_max": "high"}]
                if base == self.part1
                else [
                    {"intensity_min": "low"},
                    {"intensity_max": "high"},
                    {"intensity_min": None, "intensity_max": "high"},
                    {"intensity_min": "low", "intensity_max": None},
                    {"intensity_min": "high", "intensity_max": "low"},
                    {"intensity_min": 3, "intensity_max": "high"},
                    {"intensity_min": "low", "intensity_max": "very high"},
                ]
            )
            for fields in invalid:
                with self.subTest(base=base, fields=fields):
                    self.assertEqual(dev.put(target, json={**settings, **fields}).status_code, 400)
            self.assertEqual(dev.get(endpoint).json["items"][0]["revision"], 0)
            self.assertEqual(dev.get(base + "/export").json["emotion_key_history"], [])

    def test_official_description_key_scoring_history_and_blinding(self):
        dev = self.client("developer")
        reviewer = self.client()
        listener = self.client("listener")
        endpoint = self.part2 + "/emotion-keys"
        key = dev.get(endpoint).json["items"][0]
        item_id = key["item_id"]
        target = endpoint + "/" + item_id
        detail = self.part2 + "/items/" + item_id
        expected = {"d": False, "a": True, "c": True, "b": False}
        evidence = "private organizer source"
        self.assertIsNone(key["description_key"])
        self.assertEqual(
            {d["id"]: d["text"] for d in key["descriptions"]}, {i: "secret description " + i for i in "abcd"}
        )
        for client in (reviewer, listener):
            self.assertEqual(client.get(endpoint).status_code, 403)
            self.assertEqual(
                client.put(
                    target, json={"revision": 0, "evidence": evidence, "description_key": expected}
                ).status_code,
                403,
            )
        # An old category-only revision can be extended by a description-only editor.
        saved = dev.put(target, json={"revision": 0, "evidence": "old evidence", "expected": "Happy"})
        self.assertEqual(saved.status_code, 200)
        change = {"revision": 1, "evidence": evidence, "description_key": expected}
        self.assertEqual(dev.put(target, json=change).status_code, 200)
        self.assertEqual(dev.put(target, json=change).status_code, 409)
        # Old editors omit description_key even when changing the category.
        old = dev.put(target, json={"revision": 2, "evidence": evidence, "expected": None})
        self.assertEqual(old.status_code, 200)
        self.assertEqual(dev.get(endpoint).json["items"][0]["description_key"], expected)
        only_descriptions = dev.get(self.part2 + "/stats").json
        self.assertTrue(only_descriptions["gold_scoring_enabled"])
        self.assertEqual(
            only_descriptions["emotion_qc"],
            {
                "acted_count": 1,
                "repeat_count": 1,
                "keyed_count": 0,
                "intensity_keyed_count": 0,
                "description_keyed_count": 1,
            },
        )
        for row in reviewer.get(self.part1 + "/items").json["items"]:
            review = self.part1 + "/items/" + row["id"] + "/review"
            comparison = {"heard": {"ref": True, "A": True, "B": True}, "choice": "tie"}
            self.assertEqual(
                reviewer.put(
                    review, json={"revision": 0, "complete": True, "payload": comparison}
                ).status_code,
                200,
            )
        self.assertEqual(reviewer.post(self.part2 + "/begin").status_code, 200)
        payload = dict(emotion.initial(2), heard=True, category="Happy", intensity="mid", confirmed=True)
        confirmed = reviewer.put(detail + "/review", json={"revision": 0, "payload": payload})
        self.assertEqual(confirmed.status_code, 200)
        descs = confirmed.json["emotion"]["descs"]
        self.assertEqual({d["id"] for d in descs}, set(expected))
        self.assertTrue(all(set(d) == {"id", "text"} for d in descs))

        def check_scores(counts, results):
            scores = dev.get(self.part2 + "/stats").json["reviewers"][0]["emotion_qc"]
            self.assertEqual(
                [scores["description_" + s] for s in ("scored", "aligned", "partial", "opposed")], counts
            )
            self.assertEqual((scores["scored"], scores["intensity_scored"]), (0, 0))
            row = dev.get(self.part2 + "/export").json["reviews"][0]
            self.assertEqual(row["valid_for_description_scoring"], results is not None)
            self.assertEqual(row["description_results"], results)
            self.assertFalse(row["valid_for_scoring"])
            self.assertFalse(row["valid_for_intensity_scoring"])

        # Persist all four scores in presentation order; partial progress never enters the denominator.
        ratings = {"a": 4, "b": 2, "c": 3, "d": 5}
        payload["desc"] = {d["id"]: ratings[d["id"]] for d in descs}
        self.assertEqual(
            reviewer.put(detail + "/review", json={"revision": 1, "payload": payload}).status_code, 200
        )
        check_scores([0, 0, 0, 0], None)
        self.assertEqual(
            reviewer.put(
                detail + "/review", json={"revision": 2, "complete": True, "payload": payload}
            ).status_code,
            200,
        )
        check_scores([4, 2, 1, 1], {"a": "aligned", "b": "aligned", "c": "partial", "d": "opposed"})
        # Exercise the opposite polarity of the same scoring boundaries and the other neutral direction.
        payload["desc"] = {"d": 3, "c": 5, "b": 1, "a": 2}
        self.assertEqual(
            reviewer.put(
                detail + "/review", json={"revision": 3, "complete": True, "payload": payload}
            ).status_code,
            200,
        )
        check_scores([4, 2, 1, 1], {"a": "opposed", "b": "aligned", "c": "aligned", "d": "partial"})
        for client, path in (
            (reviewer, self.part2 + "/stats"),
            (reviewer, self.part2 + "/items"),
            (reviewer, self.part2 + "/my-export"),
            (reviewer, detail),
            (reviewer, detail + "/history"),
            (listener, detail),
            (listener, self.part2 + "/items"),
        ):
            response = client.get(path)
            self.assertEqual(response.status_code, 200)
            for marker in (
                b"description_key",
                b"description_results",
                b"description_aligned",
                evidence.encode(),
            ):
                self.assertNotIn(marker, response.data)

        withdrawn = dev.put(target, json={"revision": 3, "evidence": "withdrawn", "description_key": None})
        self.assertEqual(withdrawn.status_code, 200)
        check_scores([0, 0, 0, 0], None)
        self.assertFalse(dev.get(self.part2 + "/stats").json["gold_scoring_enabled"])
        history = dev.get(self.part2 + "/export").json["emotion_key_history"]
        self.assertEqual([h["description_key"] for h in history], [None, expected, expected, None])
        self.assertEqual([h["expected"] for h in history], ["Happy", "Happy", None, None])

    def test_reject_invalid_description_keys(self):
        dev = self.client("developer")
        key = dict.fromkeys("abcd", True)
        for base, invalid in (
            (self.part1, [key]),
            (
                self.part2,
                [
                    [],
                    {},
                    dict.fromkeys("abc", False),
                    {**key, "z": False},
                    {**key, "d": 0},
                    {**key, "b": "false"},
                ],
            ),
        ):
            endpoint = base + "/emotion-keys"
            target = endpoint + "/" + dev.get(endpoint).json["items"][0]["item_id"]
            for value in invalid:
                with self.subTest(base=base, value=value):
                    resp = dev.put(
                        target, json={"revision": 0, "evidence": "invalid source", "description_key": value}
                    )
                    self.assertEqual(resp.status_code, 400)
            self.assertEqual(dev.get(endpoint).json["items"][0]["revision"], 0)

    def test_repeat_consistency_requires_both_submissions_from_one_reviewer(self):
        first = self.client("developer", "first")
        second = self.client("developer", "second")
        for task, base in ((emotion.COMPARISON, self.part1), (emotion.RATING, self.part2)):
            with self.app.extensions["connect"]() as db:
                repeat = next(c for c in emotion.qc_catalog(db, task).values() if c["kind"] == "repeat")

            def submit(client, identity, primary, intensity):
                url = base + "/items/" + identity + "/review"
                if task == emotion.COMPARISON:
                    payload = {"choice": primary, "heard": dict.fromkeys(("ref", "A", "B"), True)}
                    revision = 0
                else:
                    payload = dict(
                        emotion.initial(2), heard=True, confirmed=True, category=primary, intensity=intensity
                    )
                    self.assertEqual(
                        client.put(url, json={"revision": 0, "payload": payload}).status_code, 200
                    )
                    payload["desc"] = dict.fromkeys("abcd", 2 if intensity == "low" else 5)
                    revision = 1
                response = client.put(url, json={"revision": revision, "payload": payload, "complete": True})
                self.assertEqual(response.status_code, 200)

            def results():
                return {r["reviewer"]: r["emotion_qc"] for r in first.get(base + "/stats").json["reviewers"]}

            primary = "A" if task == emotion.COMPARISON else "Happy"
            other = "B" if task == emotion.COMPARISON else "Sad"
            submit(first, repeat["item_id"], primary, "low")
            submit(second, repeat["original_item"], primary, "high")
            self.assertEqual([r["repeat_pairs"] for r in results().values()], [0, 0])
            submit(first, repeat["original_item"], primary, "high")
            submit(second, repeat["item_id"], other, "high")
            scores = results()
            self.assertEqual((scores["first"]["repeat_agree"], scores["first"]["repeat_pairs"]), (1, 1))
            self.assertEqual((scores["second"]["repeat_agree"], scores["second"]["repeat_pairs"]), (0, 1))
            if task == emotion.RATING:
                self.assertEqual(
                    (scores["first"]["intensity_agree"], scores["first"]["description_agree"]), (0, 0)
                )
                self.assertEqual(
                    (scores["second"]["intensity_agree"], scores["second"]["description_agree"]), (1, 4)
                )

    def test_upgrade_existing_category_key(self):
        endpoint = self.part2 + "/emotion-keys"
        dev = self.client("developer")
        item_id = dev.get(endpoint).json["items"][0]["item_id"]
        with self.app.extensions["connect"]() as db:
            db.execute("DROP TABLE IF EXISTS emotion_key_intensity")
            db.execute("DROP TABLE IF EXISTS emotion_key_descriptions")
            db.execute(
                "INSERT INTO emotion_key_history(item_id,revision,expected,evidence,actor,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (item_id, 1, "Happy", "legacy evidence", "previous developer", "2026-11-20"),
            )
        self.app = create_app(self.root, allowed_audio_roots=[self.root])
        self.app.testing = True
        dev = self.client("developer")
        key = dev.get(endpoint).json["items"][0]
        self.assertEqual((key["expected"], key["evidence"], key["revision"]), ("Happy", "legacy evidence", 1))
        self.assertEqual((key["intensity_min"], key["intensity_max"]), (None, None))
        self.assertIsNone(key["description_key"])
        stats = dev.get(self.part2 + "/stats").json["emotion_qc"]
        self.assertEqual((stats["keyed_count"], stats["intensity_keyed_count"]), (1, 0))
        change = {"intensity_min": "low", "intensity_max": "mid", "revision": 1, "evidence": "new evidence"}
        self.assertEqual(dev.put(endpoint + "/" + item_id, json=change).status_code, 200)
        history = dev.get(self.part2 + "/export").json["emotion_key_history"]
        self.assertEqual([h["expected"] for h in history], ["Happy", "Happy"])
        self.assertEqual([h["description_key"] for h in history], [None, None])
        self.assertEqual(
            [(h["revision"], h["intensity_min"], h["intensity_max"]) for h in history],
            [(1, None, None), (2, "low", "mid")],
        )


if __name__ == "__main__":
    unittest.main()
