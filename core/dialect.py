"""The paired positions are already randomized by the private question pack.

The serving process has no need for an answer key. Keep template definitions and
track roles fixed here so a manifest cannot change the meaning of an answer.
"""

from .contract import advance, check, text

CODES = {"shanghai": "sh", "tianjin": "tj", "chuanyu": "cy"}
PROJECTS = {"dialect-" + region for region in CODES}
SINGLE_LAYOUT = [("ref", "reference"), ("eval", "target")]
PAIRED_LAYOUT = [("ref", "reference"), ("A", "candidate"), ("B", "candidate")]
PROFICIENCIES = ("native_daily_speaker", "native_listener_occasional_speaker")
SINGLE = "m1_full_5dim"
TURING = "m2_turing_and_preference"
PAIRED = "m2_mode_head_to_head"
MAX_ITEM_MS = 24 * 60 * 60 * 1000
SCORES = ("dialect_authenticity", "naturalness", "speaker_similarity")
ERRORS = ("C_minor_error", "D_major_error")


def expected(region, n):
    short = CODES[region]
    check(type(n) is int and 1 <= n <= 100, "方言题号超出范围")
    if n <= 70:
        return f"m1_{short}_q{n:03}", SINGLE, SINGLE_LAYOUT
    return f"m2_{short}_p{n - 70:03}", TURING if n <= 88 else PAIRED, PAIRED_LAYOUT


def validate_sequence(slug, items, *, demo=False):
    if demo:
        expected_demo = [(f"demo-{i}", t) for i, t in enumerate((SINGLE, TURING, PAIRED))]
        check([(i["id"], i["question_template"]) for i in items] == expected_demo, "请按顺序提供三种演示题")
        return
    check(len(items) == 100, "正式方言评测需要完整的 100 题")
    for n, item in enumerate(items, 1):
        qid, template, _ = expected(slug.removeprefix("dialect-"), n)
        check((item["id"], item["question_template"]) == (qid, template), f"{slug} 第 {n} 题编号或题型不匹配")


def choice(key, label, *options):
    return dict(id=key, label=label, kind="choice", options=list(options))


def steps_for(template):
    check(template in (SINGLE, TURING, PAIRED), "未知方言听测题型")
    if template == SINGLE:
        fields = [
            dict(id=key, label=label, kind="scale", min=1, max=5)
            for key, label in zip(SCORES, ("方言地道度", "语音自然度与音质", "音色相似度"))
        ]
        fields.extend(
            [
                choice("word_accuracy", "字词准确度", "A_exact", "B_dialect_equiv", *ERRORS),
                choice("real_vs_ai_guess", "真假直觉判断", "human", "ai", "unsure"),
                dict(
                    id="defect_tags",
                    label="问题标签",
                    kind="multiple_choice",
                    optional=True,
                    options=[
                        "mandarin_leak",
                        "wrong_tone_sandhi",
                        "robotic_prosody",
                        "timbre_drift",
                        "audio_artifact",
                        "word_misread_or_skip",
                    ],
                ),
            ]
        )
        return [dict(listen=["reference", "target"], fields=fields)]
    fields = [
        dict(id="cmos_preference", label="自然地道综合偏好", kind="scale", min=-2, max=2),
        choice("timbre_preference", "音色相似度对比", "A_closer", "tie", "B_closer"),
    ]
    if template == TURING:
        fields.insert(0, choice("turing_guess", "真假盲猜", "A_is_human", "B_is_human", "indistinguishable"))
    else:
        fields.append(
            choice(
                "error_comparison",
                "字词准确度对比",
                "neither_error",
                "A_has_error",
                "B_has_error",
                "both_have_error",
            )
        )
    return [dict(listen=["reference", "candidate"], fields=fields)]


def prepare(item):
    check(text(item.get("target_text"), 4000), "缺少目标文本或文本过长")
    template = item.get("question_template")
    item["steps"] = steps_for(template)
    layout = SINGLE_LAYOUT if template == SINGLE else PAIRED_LAYOUT
    check([(t["id"], t["role"]) for t in item["tracks"]] == layout, "方言音轨角色或顺序错误")


def by_track(candidates, values):
    """Express each comparison from the perspective of the actual anonymous track."""
    result = {}
    for key, side in zip(candidates, "AB", strict=True):
        score = result[key] = {}
        for field, value in values.items():
            if field == "cmos_preference":
                score[field] = -value if side == "A" else value
            elif field == "error_comparison":
                score[field] = value in ("both_have_error", side + "_has_error")
            elif field in ("timbre_preference", "turing_guess"):
                score[field] = 0 if value in ("tie", "indistinguishable") else (1 if value[0] == side else -1)
    return result


def save(steps, tracks, state, data):
    # Counts are reported by the browser, cumulative per item across reloads.
    payload = data.copy()
    timing = {}
    for key in ("listen_ms", "elapsed_ms"):
        previous = state.get(key, 0)
        value = payload.pop(key, previous)
        check(type(value) is int and previous <= value <= MAX_ITEM_MS, "题目计时无效")
        timing[key] = value
    check(timing["listen_ms"] <= timing["elapsed_ms"], "播放时长超出本题总时长")
    candidates = [t["id"] for t in tracks if t["role"] == "candidate"]
    if candidates:
        check(payload.pop("candidate_ids", None) == candidates, "候选音轨或顺序不匹配")
    updated = advance(steps, tracks, state, payload)
    check(not updated["heard"] or updated["heard"][0] == tracks[0]["id"], "请先听参考原声")
    # A completed track must account for at least its duration minus per-track
    # timer jitter. This checks consistency, not whether a person was listening.
    minimum = sum(max(1, round(t["duration"] * 1000) - 150) for t in tracks if t["id"] in updated["heard"])
    check(timing["listen_ms"] >= minimum, "已听记录与播放时长不符，请重新播放")
    values = payload["values"]
    if candidates:
        updated["by_track"] = by_track(candidates, values)
    if values.get("defect_tags"):
        check(
            any(values.get(key, 5) <= 3 for key in SCORES) or values.get("word_accuracy") in ERRORS,
            "未选择低分或错漏字时请清除问题标签",
        )
    return {**updated, **timing}
