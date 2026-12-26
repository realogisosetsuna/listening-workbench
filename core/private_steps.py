"""Check private prompts against fixed public questions after normal schema validation."""

from .contract import check, validate_steps

SLOT = "{{private}}"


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
            check(index > 0 and pattern.count(SLOT) == 1, "保密提示只可用于初判之后的题干")
            left, right = pattern.split(SLOT)
            check(
                field == dict(expected, label=label)
                and SLOT not in label
                and label.startswith(left)
                and label.endswith(right)
                and label[len(left) : len(label) - len(right)].strip(),
                "请仅填写后续步骤的保密提示",
            )


def load_submission(code, slug, binding):
    """Trusted intake entry for a complete copy. Never execute custom code.

    Existing manually bound projects keep their own private evaluation rules
    and use the original load_project. Only staged self-service copies use
    this stricter entry, before their fingerprint can be accepted.
    """
    from .projects import load_project

    project = load_project(code, slug, binding)
    check(project["renderer"] in ("standard", "custom"), "专用任务需要独立核验")
    steps = project["task"]["steps"]
    for item in project["items"]:
        check_prompts(steps, item.get("steps", steps), item["tracks"])
    return project
