"""Check private prompts against fixed public questions after normal schema validation."""

import re
from .contract import check, validate_steps

SLOT = "{{private"


def check_prompts(public, steps, tracks):
    """Only a delayed label can fill an explicit, reviewed placeholder."""
    validate_steps(public, tracks)
    validate_steps(steps, tracks)
    check(len(public) == len(steps), "不能替换步骤")
    for index, (source, row) in enumerate(zip(public, steps)):
        check(source["listen"] == row["listen"], "不能更改必听条件")
        check(len(source["fields"]) == len(row["fields"]), "不能替换问题")
        for expected, field in zip(source["fields"], row["fields"]):
            pattern = expected["label"]
            label = field["label"]
            if SLOT not in pattern:
                check(expected == field, "不能替换公开问题")
                continue
            match = re.fullmatch(r"([^{}]*)\{\{private:([^{}]+)\}\}([^{}]*)", pattern)
            check(index > 0 and match, "请在初判后的题干中指定可用提示语")
            left, choices, right = match.groups()
            options = choices.split("|")
            check(
                (left + right).strip()
                and 2 <= len(options) == len(set(options)) <= 100
                and all(option.strip() == option and 0 < len(option) <= 120 for option in options),
                "请固定评价问题，列出至少两个不同的可公开提示词",
            )
            check(
                field == dict(expected, label=label) and label in {left + opt + right for opt in options},
                "只允许使用已审核的提示词，不能改写题干",
            )


def load_submission(code, slug, binding):
    """Trusted intake entry for a complete copy. Never execute custom code.

    Existing manually bound projects keep their own private evaluation rules
    and use the original load_project. Only staged self-service copies use
    this stricter entry, before their fingerprint can be accepted.
    """
    from .projects import load_project

    project = load_project(code, slug, binding, provisional=True)
    check(project["renderer"] in ("standard", "custom"), "专用任务需要独立核验")
    steps = project["task"]["steps"]
    for item in project["items"]:
        check_prompts(steps, item.get("steps", steps), item["tracks"])
    return project
