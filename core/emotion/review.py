"""Frozen form and presentation rules for the November 2026 emotion listening pack."""

import hashlib
import json
import math

COMPARISON = "emotion-listening-comparison-202611"
RATING = "emotion-listening-rating-202611"
PARTS = {COMPARISON: 1, RATING: 2}
CATEGORIES = ("Neutral", "Happy", "Sad", "Angry", "Surprise", "Fear", "Disgust", "Unsure")
INTENSITIES = ("low", "mid", "high")
LABELS = {"final": "参考", "A": "候选 A", "B": "候选 B"}
PROFILE = {
    "id": "emotion",
    "title": "情感语音听审",
    "target_label": "情感语音",
    "scope_version": "emotion_listening_202611_v1",
    "scope_note": "独立完成情感比较，再进行情感分类、强度判断与描述评分。",
}


def validate_asset(item):
    form = item.get("emotion", {})
    part = form.get("part")
    variants = item["audio_variants"]
    if part not in (1, 2) or form.get("lang") not in ("zh", "en"):
        raise ValueError("Invalid emotion part or language")
    if set(variants) != (set(LABELS) if part == 1 else {"final"}):
        raise ValueError("Incomplete emotion audio set")
    for variant in variants.values():
        duration = variant.get("duration")
        if type(duration) not in (int, float) or not math.isfinite(duration) or not 0 < duration <= 60:
            raise ValueError("Invalid emotion audio duration")
    if part == 2:
        descs = form.get("descs", [])
        if (
            len(descs) != 4
            or {d["id"] for d in descs} != set("abcd")
            or not all(isinstance(d.get("text"), str) and d["text"].strip() for d in descs)
        ):
            raise ValueError("Invalid emotion descriptions")


def initial(part):
    if part == 1:
        return {"heard": dict.fromkeys(("ref", "A", "B"), False), "choice": ""}
    return {
        "heard": False,
        "category": "",
        "intensity": "",
        "issue": False,
        "confirmed": False,
        "desc": {},
        "comment": "",
    }


def answer(value, previous, part, require):
    defaults = initial(part)

    def valid(ok, message):
        require(ok, "invalid_emotion_review", message)

    valid(isinstance(value, dict) and value.keys() <= defaults.keys(), "情感听审字段无效")
    payload = {**defaults, **value}
    heard = payload["heard"]
    if part == 1:
        valid(
            isinstance(heard, dict)
            and heard.keys() == defaults["heard"].keys()
            and all(type(flag) is bool for flag in heard.values()),
            "请记录三个音频的播放状态",
        )
        valid(all(heard[k] or not played for k, played in previous["heard"].items()), "已听状态不可撤销")
        choice = payload["choice"]
        valid(choice in ("", "A", "B", "tie"), "比较答案无效")
        valid(not choice or all(heard.values()), "请先完整听完参考和两个候选")
        return payload, bool(choice)

    valid(all(type(payload[k]) is bool for k in ("heard", "issue", "confirmed")), "确认或播放状态无效")
    valid(heard or not previous["heard"], "已听状态不可撤销")
    valid(
        payload["category"] in ("", *CATEGORIES) and payload["intensity"] in ("", *INTENSITIES),
        "情感类别或强度无效",
    )
    valid(heard or not (payload["category"] or payload["intensity"] or payload["issue"]), "请先完整听完音频")
    valid(
        not payload["confirmed"] or heard and payload["category"] and payload["intensity"],
        "确认前请听完音频并填写类别和强度",
    )
    if previous["confirmed"]:
        require(
            all(payload[k] == previous[k] for k in ("confirmed", "category", "intensity", "issue")),
            "emotion_judgment_locked",
            "已确认的类别、强度及音频问题已锁定，请在备注中补充",
            409,
        )
    scores = payload["desc"]
    valid(
        isinstance(scores, dict)
        and scores.keys() <= set("abcd")
        and all(type(v) is int and 1 <= v <= 5 for v in scores.values()),
        "描述评分应为 1–5",
    )
    valid(isinstance(payload["comment"], str) and len(payload["comment"]) <= 10000, "备注无效或过长")
    valid(previous["confirmed"] or not (scores or payload["comment"]), "先确认听感，再查看描述并评分")
    return payload, payload["confirmed"] and len(scores) == 4


def display_form(item, reviewer, confirmed):
    form = item["emotion"]
    descs = []
    if form["part"] == 2 and confirmed:
        descs = sorted(
            ({"id": d["id"], "text": d["text"]} for d in form["descs"]),
            key=lambda d: hashlib.sha256(
                json.dumps([reviewer, item["id"], d["id"]], ensure_ascii=False).encode()
            ).digest(),
        )
    return {"part": form["part"], "lang": form["lang"], "descs": descs}


def _rng(text):
    # The pack uses FNV-1a over Unicode code points, followed by mulberry32.
    seed = 0x811C9DC5
    for char in text:
        seed = ((seed ^ ord(char)) * 0x01000193) & 0xFFFFFFFF
    while True:
        seed = (seed + 0x6D2B79F5) & 0xFFFFFFFF
        t = ((seed ^ (seed >> 15)) * (seed | 1)) & 0xFFFFFFFF
        t ^= (t + (((t ^ (t >> 7)) * (t | 61)) & 0xFFFFFFFF)) & 0xFFFFFFFF
        yield t ^ (t >> 14)


def _shuffle(items, seed):
    rand = _rng(seed)
    for i in range(len(items) - 1, 0, -1):
        j = (next(rand) * (i + 1)) >> 32
        items[i], items[j] = items[j], items[i]
    return items


def task_order(db, task_id, reviewer, actor=None):
    """Keep the original pack's base order, then reproduce its seeded extra insertions."""
    items = db.execute(
        """SELECT ti.id,a.original_id,json_extract(a.data,'$.emotion.qc.kind'),
        json_extract(a.data,'$.emotion.qc.of') FROM task_items ti JOIN assets a ON a.id=ti.asset_id
        WHERE ti.task_id=? ORDER BY ti.ordinal""",
        (task_id,),
    ).fetchall()
    ids = {original: key for key, original, _, _ in items}
    order = _shuffle(
        [key for key, _, kind, _ in items if not kind], ("part1:" if task_id == COMPARISON else "") + reviewer
    )
    extras = [(key, origin) for key, _, kind, origin in items if kind]
    if not extras:
        return order
    prefix = db.execute(
        "SELECT start FROM emotion_order_prefix WHERE task_id=? AND actor=?", (task_id, actor)
    ).fetchone()
    start = prefix[0] if prefix else 0
    extra_seed = f"extra{PARTS[task_id]}:{reviewer}"
    rand = _rng(extra_seed)
    for key, origin in _shuffle(extras, extra_seed):
        lo, hi = start, len(order)
        if origin:
            original_at = order.index(ids[origin])
            if original_at + 21 <= len(order):
                lo = max(start, original_at + 21)
            elif original_at - 20 >= start:
                hi = original_at - 20
            else:
                lo = len(order)
        order.insert(lo + ((next(rand) * (hi - lo + 1)) >> 32), key)
    return order


def key_record(row):
    record = dict(row)
    if record["description_key"] is not None:
        record["description_key"] = json.loads(record["description_key"])
    return record


def qc_catalog(db, task_id):
    """Controls by opaque assignment ID, joined to their latest official key revision."""
    rows = db.execute(
        """WITH members AS (
        SELECT ti.id AS item_id,a.original_id,ti.ordinal,
        json_extract(a.data,'$.emotion.qc.kind') AS kind,json_extract(a.data,'$.emotion.qc.of') AS repeat_of
        FROM task_items ti JOIN assets a ON a.id=ti.asset_id WHERE ti.task_id=?)
        SELECT m.item_id,m.original_id,m.kind,m.repeat_of,origin.item_id AS original_item,
        COALESCE(k.revision,0) AS revision,k.expected,i.intensity_min,i.intensity_max,
        d.description_key,k.evidence,k.actor AS updated_by,k.updated_at
        FROM members m LEFT JOIN members origin ON origin.original_id=m.repeat_of
        LEFT JOIN emotion_key_history k ON k.item_id=m.item_id AND k.revision=(
            SELECT MAX(revision) FROM emotion_key_history WHERE item_id=m.item_id)
        LEFT JOIN emotion_key_intensity i ON i.item_id=k.item_id AND i.revision=k.revision
        LEFT JOIN emotion_key_descriptions d ON d.item_id=k.item_id AND d.revision=k.revision
        WHERE m.kind IS NOT NULL ORDER BY m.ordinal""",
        (task_id,),
    )
    return {r["item_id"]: key_record(r) for r in rows}


def qc_totals(controls, part):
    totals = {
        "acted_count": sum(c["kind"] == "acted" for c in controls.values()),
        "keyed_count": sum(c["expected"] is not None for c in controls.values()),
        "repeat_count": sum(c["kind"] == "repeat" for c in controls.values()),
    }
    if part == 2:
        totals["intensity_keyed_count"] = sum(c["intensity_min"] is not None for c in controls.values())
        totals["description_keyed_count"] = sum(c["description_key"] is not None for c in controls.values())
    return totals


def intensity_matches(answer, control):
    lower = INTENSITIES.index(control["intensity_min"])
    upper = INTENSITIES.index(control["intensity_max"])
    return answer in INTENSITIES[lower : upper + 1]


def description_results(scores, key):
    # The guide labels 3 partially matching, 4–5 matching, and 1–2 mismatching.
    results = {}
    for desc, matches in key.items():
        score = scores[desc]
        if score == 3:
            results[desc] = "partial"
        else:
            results[desc] = "aligned" if (score > 3) == matches else "opposed"
    return results


def qc_summary(controls, rows, part):
    payloads = {r["item_id"]: json.loads(r["payload"]) for r in rows if r["completed"]}
    field = "choice" if part == 1 else "category"
    totals = dict.fromkeys(
        (
            "acted_completed",
            "scored",
            "correct",
            "repeat_pairs",
            "repeat_agree",
            "intensity_agree",
            "description_pairs",
            "description_agree",
        ),
        0,
    )
    if part == 2:
        totals.update(
            intensity_scored=0,
            intensity_correct=0,
            description_scored=0,
            description_aligned=0,
            description_partial=0,
            description_opposed=0,
        )
    for item, control in controls.items():
        payload = payloads.get(item)
        if not payload:
            continue
        if control["kind"] == "acted":
            totals["acted_completed"] += 1
            if control["expected"] is not None:
                totals["scored"] += 1
                totals["correct"] += payload[field] == control["expected"]
            if part == 2 and control["intensity_min"] is not None:
                totals["intensity_scored"] += 1
                totals["intensity_correct"] += intensity_matches(payload["intensity"], control)
            if part == 2 and control["description_key"] is not None:
                results = description_results(payload["desc"], control["description_key"])
                totals["description_scored"] += len(results)
                for result in results.values():
                    totals["description_" + result] += 1
        elif control["original_item"] in payloads:
            original = payloads[control["original_item"]]
            totals["repeat_pairs"] += 1
            totals["repeat_agree"] += payload[field] == original[field]
            if part == 2:
                totals["intensity_agree"] += payload["intensity"] == original["intensity"]
                for desc, score in payload["desc"].items():
                    totals["description_pairs"] += 1
                    totals["description_agree"] += score == original["desc"][desc]
    return totals
