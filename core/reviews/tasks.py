"""Deterministic selection for developer review of completed annotation versions."""

import hashlib
import json
import re

ASR_NOTE = re.compile(r"ASR|识别|转写|漏字|错字|标点|同音|错词|漏词", re.IGNORECASE)


def asr_feedback(payload, policy):
    """Keep corrections and free-text notes; never infer whether a note is valid."""
    text = any(str(payload.get(k) or "").strip() for k in ("corrected_text", "dialect_words"))
    text = text or bool(ASR_NOTE.search(str(payload.get("notes") or "")))
    if policy == "all_filled":
        return (
            text
            or payload.get("transcript_correct") is not None
            or bool(payload.get("asr_preference") or payload.get("punctuation"))
        )
    if policy != "issues":
        raise ValueError("Unknown ASR feedback policy")
    return (
        text
        or payload.get("transcript_correct") is False
        or payload.get("punctuation") in ("需修改", "不确定")
        or payload.get("asr_preference") == "均有错误"
    )


def select_reviews(records, target, positive_count, policy, seed, kind="dialect", control_count=10):
    """Return one entry per source assignment, retaining all overlapping reasons."""

    def rank(record):
        return hashlib.sha256(
            json.dumps([seed, record["item_id"]], ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest()

    positives = sorted(
        (r for r in records if not r["is_gold"] and r["payload"].get("decision") == target), key=rank
    )
    sampled = {r["item_id"] for r in positives[:positive_count]} if kind == "dialect" else set()
    issues = {r["item_id"] for r in records if asr_feedback(r["payload"], policy)} if kind == "asr" else set()
    controls = (
        sorted(
            (
                r
                for r in records
                if r["item_id"] not in issues
                and (
                    r["payload"].get("transcript_correct") is True
                    or r["payload"].get("asr_preference") == "均可"
                )
            ),
            key=rank,
        )
        if kind == "asr"
        else []
    )
    chosen_controls = {r["item_id"] for r in controls[:control_count]}
    selected = []
    for record in records:
        reasons = []
        if kind == "dialect" and record["payload"].get("decision") in ("非" + target, "不确定"):
            reasons.append("negative_or_uncertain")
        if kind == "dialect" and record["is_gold"]:
            reasons.append("gold")
        if record["item_id"] in issues:
            reasons.append("asr_feedback")
        if record["item_id"] in sampled:
            reasons.append("positive_sample")
        if record["item_id"] in chosen_controls:
            reasons.append("asr_control")
        if reasons:
            selected.append({**record, "selection_reasons": reasons})
    selected.sort(key=lambda r: r["ordinal"])
    return selected, {
        "positive_pool": len(positives),
        "positive_sample_count": len(sampled),
        "asr_issue_count": len(issues),
        "asr_control_count": len(chosen_controls),
        "asr_control_pool": len(controls),
        "asr_control_requested": control_count if kind == "asr" else 0,
        "asr_control_shortfall": max(0, control_count - len(chosen_controls)) if kind == "asr" else 0,
    }
