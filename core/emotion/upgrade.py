"""Append the November blind controls to published tasks without changing existing assignment IDs."""

import json
import secrets
from datetime import datetime, timezone

from .review import COMPARISON, RATING, task_order

PREVIOUS = "c8f6ad975984987e459f3a9d"
RELEASE = "4890bd4cef353de5d5d157b1"
SIZES = {COMPARISON: (400, 440), RATING: (200, 226)}


def presented(data):
    """Compare the complete frozen question, allowing only its storage directory to change."""
    item = json.loads(data)
    for variant in item["audio_variants"].values():
        variant.pop("path")
    return item


def preserve_positions(db, task_id):
    # The offline package inserts additional trials only after the last previously
    # touched base trial. A play or a draft counts even without a completed review.
    rows = db.execute(
        """SELECT actor, item_id FROM (
        SELECT actor, item_id FROM reviews UNION SELECT actor, item_id FROM timers
        UNION SELECT actor, item_id FROM review_history UNION SELECT actor, item_id FROM timer_events
    ) AS touched JOIN task_items i ON i.id=touched.item_id WHERE i.task_id=?""",
        (task_id,),
    )
    touched = {}
    for actor, item_id in rows:
        touched.setdefault(actor, set()).add(item_id)
    for actor, assignments in touched.items():
        reviewer = actor.split(":", 1)[1]
        order = task_order(db, task_id, reviewer)
        start = max(i for i, assignment in enumerate(order, 1) if assignment in assignments)
        db.execute(
            "INSERT INTO emotion_order_prefix(task_id,actor,start) VALUES(?,?,?)", (task_id, actor, start)
        )
    return len(touched)


def upgrade_existing(db, seeds):
    """Called inside the startup lock and a single transaction before seed creation."""
    dataset = db.execute("SELECT release_id FROM datasets WHERE region='emotion'").fetchone()
    if not dataset or dataset[0] != RELEASE:
        return
    indexed = {s["id"]: s for s in seeds}
    for task_id, (original_count, total) in SIZES.items():
        task = db.execute("SELECT definition FROM tasks WHERE id=?", (task_id,)).fetchone()
        if task is None:
            continue  # A new database will publish this entire package as its first release.
        definition = json.loads(task[0])
        if definition["release_id"] == RELEASE:
            continue
        if definition["release_id"] != PREVIOUS:
            raise ValueError("Cannot automatically upgrade a different frozen emotion release")
        old = db.execute(
            """SELECT i.id,i.ordinal,i.is_gold,a.release_id,a.original_id,a.data
            FROM task_items i JOIN assets a ON a.id=i.asset_id WHERE i.task_id=? ORDER BY i.ordinal""",
            (task_id,),
        ).fetchall()
        ids = indexed[task_id]["item_ids"]
        if (
            len(old) != original_count
            or len(ids) != total
            or len(set(ids)) != total
            or [row["original_id"] for row in old] != ids[:original_count]
        ):
            raise ValueError("Published emotion task differs from the expected base membership")
        mapping = {
            r["original_id"]: r
            for r in db.execute(
                "SELECT id, original_id, data FROM assets WHERE region='emotion' AND release_id=? AND kind='ordinary'",
                (RELEASE,),
            )
        }
        for row in old:
            if (
                row["is_gold"]
                or row["release_id"] != PREVIOUS
                or presented(row["data"]) != presented(mapping[row["original_id"]]["data"])
            ):
                raise ValueError(
                    "Refusing to reassign an answer to a changed question: " + row["original_id"]
                )
        actors = preserve_positions(db, task_id)
        db.executemany(
            "UPDATE task_items SET asset_id=? WHERE id=?",
            ((mapping[r["original_id"]]["id"], r["id"]) for r in old),
        )
        for pos, item_id in enumerate(ids[original_count:], original_count + 1):
            db.execute(
                "INSERT INTO task_items(id, task_id, ordinal, asset_id, is_gold, truth) VALUES(?,?,?,?,0,NULL)",
                (secrets.token_hex(16), task_id, pos, mapping[item_id]["id"]),
            )
        definition["release_id"] = RELEASE
        definition["asset_ids"] = [mapping[item_id]["id"] for item_id in ids]
        definition["selection"]["item_ids"] = ids
        db.execute(
            "UPDATE tasks SET definition=? WHERE id=?", (json.dumps(definition, ensure_ascii=False), task_id)
        )
        change = {
            "from_release": PREVIOUS,
            "to_release": RELEASE,
            "preserved_assignments": original_count,
            "added_assignments": total - original_count,
            "protected_reviewer_prefixes": actors,
        }
        if task_id == COMPARISON:
            # Mirror the offline upgrade: return to unanswered comparison trials,
            # preserving every previously confirmed rating and its revision.
            change["previous_phase_starts"] = [dict(r) for r in db.execute("SELECT * FROM emotion_phase")]
            db.execute("DELETE FROM emotion_phase")
        db.execute(
            "INSERT INTO task_audit(task_id,event,actor,data,created_at) VALUES(?,?,?,?,?)",
            (
                task_id,
                "extend_emotion_release",
                "package-upgrade",
                json.dumps(change, ensure_ascii=False),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
