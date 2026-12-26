"""Evaluation schema and answer checks. These helpers do not depend on Flask."""

import math
import re

IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
ROLES = {"target", "reference", "candidate"}
PARAMS = {
    "choice": {"options"},
    "multiple_choice": {"options", "min", "max"},
    "text": {"limit"},
    "scale": {"min", "max"},
    "each_scale": {"min", "max"},
    "pick": {"tie"},
    "rank": set(),
    "interval": set(),
}


def check(condition, message):
    if not condition:
        raise ValueError(message)


def text(value, size):
    return (
        isinstance(value, str)
        and 0 < len(value) <= size
        and bool(value.strip())
        and not re.search(r"[\x00\ud800-\udfff]", value)
    )


def identifier(value):
    return (
        isinstance(value, str)
        and IDENTIFIER.fullmatch(value)
        and value not in {"constructor", "prototype", "tie"}
    )


def strings(values):
    return (
        isinstance(values, list)
        and all(isinstance(v, str) for v in values)
        and len(set(values)) == len(values)
    )


def validate_field(field):
    check(isinstance(field, dict) and identifier(field.get("id")), "问题编号格式错误")
    kind = field.get("kind")
    check(isinstance(kind, str) and kind in PARAMS, "不支持的问题类型")
    check(set(field) <= {"id", "kind", "label", "optional"} | PARAMS[kind], "存在未知问题属性")
    check(text(field.get("label"), 4000), "问题缺少标题或标题过长")
    optional = field.get("optional", False)
    check(type(optional) is bool, "optional 必须是布尔值")
    if kind in ("choice", "multiple_choice"):
        choices = field.get("options")
        check(
            strings(choices) and 1 <= len(choices) <= 200 and all(text(c, 500) for c in choices),
            "选项无效或存在重复",
        )
        if kind == "multiple_choice":
            lo = field.get("min", 0 if optional else 1)
            hi = field.get("max", len(choices))
            check(
                type(lo) is type(hi) is int and int(not optional) <= lo <= hi <= len(choices) and hi > 0,
                "多选项数量范围错误",
            )
    elif kind in ("scale", "each_scale"):
        lo, hi = field.get("min"), field.get("max")
        check(type(lo) is type(hi) is int and -100000 <= lo < hi <= 100000, "评分范围错误")
    elif kind == "text":
        limit = field.get("limit", 2000)
        check(type(limit) is int and 1 <= limit <= 10000, "文本长度限制无效")
    elif kind == "pick":
        check(type(field.get("tie", False)) is bool, "tie 必须是布尔值")


def validate_steps(steps, tracks=None):
    check(isinstance(steps, list) and 1 <= len(steps) <= 50, "请提供 1 到 50 个作答步骤")
    seen = set()
    for step in steps:
        check(isinstance(step, dict) and step.keys() == {"listen", "fields"}, "步骤属性错误")
        listen, fields = step["listen"], step["fields"]
        check(strings(listen) and set(listen) <= ROLES, "必听音轨角色错误")
        if tracks is not None:
            check(set(listen) <= {t["role"] for t in tracks}, "缺少必听音轨")
        check(isinstance(fields, list) and 1 <= len(fields) <= 100, "请提供 1 到 100 个问题")
        for field in fields:
            validate_field(field)
            check(field["id"] not in seen, "步骤之间的问题编号也必须唯一")
            seen.add(field["id"])
            if tracks is not None and field["kind"] in ("pick", "each_scale", "rank"):
                check(sum(t["role"] == "candidate" for t in tracks) >= 2, "缺少候选音轨")


def validate_task(task):
    """Check a public task definition before loading any private data."""
    check(
        isinstance(task, dict) and set(task) <= {"title", "description", "shuffle", "steps", "renderer"},
        "任务定义包含未支持的字段",
    )
    check(text(task.get("title"), 160), "任务名称格式错误")
    check(task.get("description", "") == "" or text(task["description"], 8000), "任务说明格式错误")
    check(type(task.get("shuffle", True)) is bool, "shuffle 必须是布尔值")
    check(task.get("renderer", "standard") in ("standard", "custom", "dialect"), "未知渲染方式")
    if task.get("renderer") == "dialect":
        check("steps" not in task and task.get("shuffle") is False, "方言音轨顺序与题型须由系统固定")
    else:
        validate_steps(task.get("steps"))


def valid_value(field, value, candidates, durations, draft):
    kind = field["kind"]

    def score(n):
        return type(n) is int and field["min"] <= n <= field["max"]

    if kind == "scale":
        return score(value)
    if kind == "text":
        return (
            isinstance(value, str)
            and len(value) <= field.get("limit", 2000)
            and not re.search(r"[\x00\ud800-\udfff]", value)
            and (draft or field.get("optional") or value.strip())
        )
    if kind == "choice":
        return value in field["options"]
    if kind == "multiple_choice":
        opts = field["options"]
        minimum = field.get("min", 0 if field.get("optional") else 1)
        return (
            strings(value)
            and set(value) <= set(opts)
            and len(value) <= field.get("max", len(opts))
            and (draft or len(value) >= minimum)
        )
    if kind == "pick":
        return isinstance(value, str) and (value in candidates or (field.get("tie") and value == "tie"))
    if kind == "each_scale":
        return (
            isinstance(value, dict)
            and value.keys() <= candidates
            and (draft or value.keys() == candidates)
            and all(map(score, value.values()))
        )
    if kind == "rank":
        return strings(value) and set(value) <= candidates and (draft or len(value) == len(candidates))
    if kind == "interval":
        if not isinstance(value, dict) or value.keys() != {"track", "start", "end"}:
            return False
        track, start, end = value["track"], value["start"], value["end"]
        if not isinstance(track, str) or track not in durations:
            return False
        for n in (start, end):
            if n is None and draft:
                continue
            if type(n) not in (float, int) or not 0 <= n <= durations[track] or not math.isfinite(n):
                return False
        return draft or start < end
    return False


def advance(steps, tracks, state, data):
    """Validate a full snapshot of the current step and return a new state."""
    check(state["index"] < len(steps), "本题已经提交")
    step = steps[state["index"]]
    fields = {f["id"]: f for f in step["fields"]}
    heard, values, confirm = data.get("heard"), data.get("values"), data.get("confirm", False)
    check(
        not data.keys() - {"version", "revision", "heard", "values", "confirm"} and type(confirm) is bool,
        "作答请求格式错误",
    )
    durations = {t["id"]: t["duration"] for t in tracks}
    check(strings(heard) and set(state["heard"]) <= set(heard) <= durations.keys(), "播放记录无效")
    check(isinstance(values, dict) and values.keys() <= fields.keys(), "未知字段或步骤已锁定")
    required = {t["id"] for t in tracks if t["role"] in step["listen"]}
    if values or confirm:
        check(required <= set(heard), "请先完整听完要求的音轨")
    if confirm:
        check(all(f.get("optional") or name in values for name, f in fields.items()), "缺少必填项")
    candidates = {t["id"] for t in tracks if t["role"] == "candidate"}
    for key, value in values.items():
        check(valid_value(fields[key], value, candidates, durations, not confirm), "答案无效 " + key)
    return {
        "heard": heard,
        "index": state["index"] + int(confirm),
        "locked": {**state["locked"], **values} if confirm else state["locked"],
        "draft": {} if confirm else values,
    }
