#!/usr/bin/env python3
"""Run at most one authorized public PR review or one deferred merge check.

Install this script and audit/ outside the automatic deployment tree. All rules,
schema and Codex invocations come from that trusted installation. Git fetches
objects only. It never checks out a PR, runs its tests or installs dependencies.
"""

import argparse
from collections import Counter
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from audit import gate  # noqa: E402


def configuration(path):
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    gate.need(re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9][A-Za-z0-9_.-]*", cfg["repo"]), "Invalid repo")
    gate.need(isinstance(cfg["authors"], dict), "Expected {numeric_id: [project,...]}")
    for uid, slugs in cfg["authors"].items():
        gate.need(
            re.fullmatch(r"[1-9][0-9]*", uid)
            and isinstance(slugs, list)
            and (
                slugs == ["*"]
                or all(isinstance(s, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", s) for s in slugs)
            ),
            "Invalid author or project grant",
        )
    gate.need(type(cfg.setdefault("auto_merge", False)) is bool, "Invalid auto_merge")
    state = Path(cfg["state"])
    gate.need(state.is_absolute() and not state.is_symlink(), "Use an absolute private state directory")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    gate.need(
        state.is_dir() and state.stat().st_uid == os.getuid() and not state.stat().st_mode & 0o077,
        "State must be private to this account",
    )
    cfg["state"] = state
    return cfg


def api(repo, path, method="GET", payload=None):
    # No review text, credentials or private file names in command line arguments.
    cmd = ["gh", "api", "--hostname", "github.com", "--method", method, "repos/" + repo + path]
    if payload is not None:
        cmd.extend(["--input", "-"])
    out = subprocess.run(
        cmd, input=json.dumps(payload), text=True, capture_output=True, check=True, timeout=40
    )
    return json.loads(out.stdout) if out.stdout.strip() else None


def current(repo, pr):
    number, base, head = pr["number"], pr["base"]["sha"], pr["head"]["sha"]
    gate.validate_refs(number, base, head)
    fresh = api(repo, f"/pulls/{number}")
    gate.check_pr(fresh, repo, base, head)
    gate.need(fresh["user"]["id"] == pr["user"]["id"], "Author changed")
    return fresh


def open_pulls(repo):
    """Fetch all pages. Never authorize using a partial or visibly inconsistent result."""
    rows = []
    seen = set()
    while True:
        page = len(rows) // 100 + 1
        batch = api(repo, f"/pulls?state=open&base=main&per_page=100&sort=created&direction=asc&page={page}")
        gate.need(isinstance(batch, list) and len(batch) <= 100, "Invalid PR page")
        for item in batch:
            gate.need(item["number"] not in seen, "PRs changed during pagination")
            seen.add(item["number"])
            rows.append(item)
        if len(batch) < 100:
            return rows


def unambiguous(repo, pr):
    """Commit statuses are shared by SHA. Authorize merges per PR, not via that status alone."""
    return [item["number"] for item in open_pulls(repo) if item["head"]["sha"] == pr["head"]["sha"]] == [
        pr["number"]
    ]


def read_patch(repo, number, base, head):
    with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
        gate.git("init", "--quiet", "--initial-branch=main")
        gate.git("remote", "add", "origin", f"https://github.com/{repo}.git")
        gate.git(
            "fetch",
            "--quiet",
            "--depth=1",
            "--no-tags",
            "--no-recurse-submodules",
            "origin",
            "refs/heads/main",
        )
        gate.need(gate.git("rev-parse", "FETCH_HEAD").decode().strip() == base, "Base moved")
        gate.git("update-ref", "refs/heads/main", base)
        project, diff = gate.patch(number, base, head)
        contract = gate.git("show", base + ":docs/project-api.md").decode("utf-8")
    return project, diff, contract


def codex(prompt, base, head):
    with tempfile.TemporaryDirectory() as tmp:
        result = Path(tmp) / "result.json"
        env = {
            k: v
            for k, v in os.environ.items()
            if k.lower()
            in ("home", "path", "lang", "lc_all", "codex_home", "https_proxy", "http_proxy", "no_proxy")
        }
        subprocess.run(
            [
                "codex",
                "exec",
                "--ephemeral",
                "--ignore-user-config",
                "--no-read-memories",
                "--no-subagents",
                "--skip-git-repo-check",
                "--disable",
                "shell_tool",
                "--disable",
                "apps",
                "--web-search",
                "disabled",
                "-s",
                "read-only",
                "--output-schema",
                str(ROOT / "audit/review.schema.json"),
                "-o",
                str(result),
                "-",
            ],
            cwd=tmp,
            env=env,
            input=prompt,
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=600,
            check=True,
        )
        return gate.report(result.read_text(encoding="utf-8"), base, head)


def save(path, record):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def allowed(grants, project):
    return grants == ["*"] or (project is not None and project in grants)


def dispatch(cfg, pr, path, record):
    """Revalidate stored evidence and live grants after a temporary duplicate disappears."""
    repo, uid = cfg["repo"], str(pr["user"]["id"])
    number, base, head = pr["number"], pr["base"]["sha"], pr["head"]["sha"]
    project = record["project"]
    gate.need(
        record["stage"] == "ready"
        and (record["repo"], record["pr"], record["base"], record["head"], record["uid"])
        == (repo, number, base, head, uid),
        "Mismatched local evidence",
    )
    if not allowed(cfg["authors"].get(uid, []), project) or time.time() - record["created"] > 86400:
        record["stage"] = "expired"
        save(path, record)
        return
    lenses = ("primary",) if project else ("primary", "secondary")
    gate.need(len(record["reports"]) == len(lenses), "Incomplete local evidence")
    inputs = {"pr": str(number), "base": base, "head": head, "mode": "local"}
    for lens, result in zip(lenses, record["reports"]):
        inputs[lens] = json.dumps(result, ensure_ascii=False)
        gate.report(inputs[lens], base, head)
    if not unambiguous(repo, pr):
        return
    current(repo, pr)
    record["stage"] = "dispatching"
    save(path, record)
    api(repo, "/actions/workflows/review.yml/dispatches", "POST", {"ref": "main", "inputs": inputs})
    approved = all(r["decision"] == "pass" for r in record["reports"])
    record["stage"] = "pending-checks" if approved and project and cfg["auto_merge"] else "dispatched"
    save(path, record)


def review(cfg, pr, path):
    number, base, head = pr["number"], pr["base"]["sha"], pr["head"]["sha"]
    uid = str(pr["user"]["id"])
    repo = cfg["repo"]
    record = dict(
        repo=repo, pr=number, base=base, head=head, uid=uid, stage="started", reports=[], created=time.time()
    )
    # Claim before any model request. A crash or timeout cannot create a paid retry loop.
    save(path, record)
    try:
        current(repo, pr)
        project, diff, contract = read_patch(repo, number, base, head)
        record["project"] = project
        if not allowed(cfg["authors"][uid], project):
            record["stage"] = "outside-grant"
            return
        lenses = ("primary",) if project else ("primary", "secondary")
        for lens in lenses:
            prompt = gate.review_input(number, base, head, lens, project, diff, contract)
            report = codex(prompt, base, head)
            record["reports"].append(report)
            save(path, record)
        record["stage"] = "ready"
    except Exception as exc:
        record.update(stage="error", error=type(exc).__name__)
        raise
    finally:
        save(path, record)
    dispatch(cfg, pr, path, record)


def run_passed(repo, url, name, event, base, head, sha, number):
    match = re.fullmatch(
        r"https://github\.com/" + re.escape(repo) + r"/actions/runs/([0-9]+)(?:/job/[0-9]+)?", url or ""
    )
    if not match:
        return False
    run = api(repo, "/actions/runs/" + match[1])
    title = "CI" if name == "ci" else "Review"
    return (
        run["event"] == event
        and run["head_sha"] == sha
        and run["path"] == f".github/workflows/{name}.yml"
        and run["display_title"] == f"{title} PR-{number} {base}..{head}"
        and run["status"] == "completed"
        and run["conclusion"] == "success"
        and (name == "ci" or run["actor"]["login"] == repo.split("/")[0])
    )


def verified(repo, pr):
    """Recheck the two required signals independent of a PR-supplied workflow."""
    if pr["mergeable"] is not True or pr["mergeable_state"] != "clean":
        return False
    base, head = pr["base"]["sha"], pr["head"]["sha"]
    protection = api(repo, "/branches/main/protection")
    checks = protection["required_status_checks"]
    if not (
        protection["enforce_admins"]["enabled"]
        and checks["strict"]
        and {"workbench-ci", gate.STATUS} <= set(checks["contexts"])
    ):
        return False
    statuses = api(repo, f"/commits/{head}/statuses?per_page=100")
    review = next((s for s in statuses if s["context"] == gate.STATUS), None)
    if not (
        review
        and review["state"] == "success"
        and review["creator"]["login"] == "github-actions[bot]"
        and review["description"] == f"1 review(s) passed against {base[:12]}"
        and run_passed(
            repo, review["target_url"], "review", "workflow_dispatch", base, head, base, pr["number"]
        )
    ):
        return False
    results = api(repo, f"/commits/{head}/check-runs?check_name=workbench-ci&per_page=100")
    runs = [r for r in results["check_runs"] if r["name"] == "workbench-ci"]
    return (
        len(runs) == 1
        and runs[0]["app"]["slug"] == "github-actions"
        and runs[0]["head_sha"] == head
        and runs[0]["conclusion"] == "success"
        and run_passed(repo, runs[0]["details_url"], "ci", "pull_request", base, head, head, pr["number"])
    )


def try_merge(cfg, pr, path, record):
    repo = cfg["repo"]
    number, base, head = pr["number"], pr["base"]["sha"], pr["head"]["sha"]
    uid = str(pr["user"]["id"])
    if not (
        cfg["auto_merge"] is True
        and record["stage"] == "pending-checks"
        and record.get("project")
        and (record["repo"], record["pr"], record["base"], record["head"], record["uid"])
        == (repo, number, base, head, uid)
        and allowed(cfg["authors"].get(uid, []), record["project"])
        and len(record["reports"]) == 1
        and gate.report(json.dumps(record["reports"][0]), base, head)["decision"] == "pass"
    ):
        return
    if time.time() - record["created"] > 86400:
        record["stage"] = "expired"
        save(path, record)
        return
    if not unambiguous(repo, pr) or not verified(repo, current(repo, pr)):
        return
    current(repo, pr)
    if not unambiguous(repo, pr):
        return
    # Require a protected, up-to-date base. GitHub also checks head at merge time.
    record["stage"] = "merge-requested"
    save(path, record)
    result = api(repo, f"/pulls/{number}/merge", "PUT", {"sha": head, "merge_method": "squash"})
    record["stage"] = "merged" if result.get("merged") is True else "merge-refused"
    save(path, record)


def run_once(cfg):
    repo = cfg["repo"]
    pending = []
    opened = open_pulls(repo)
    counts = Counter(p["head"]["sha"] for p in opened)
    for pr in opened:
        if counts[pr["head"]["sha"]] != 1:
            continue
        if pr["draft"] or not cfg["authors"].get(str(pr["user"]["id"])):
            continue
        number, base, head = pr["number"], pr["base"]["sha"], pr["head"]["sha"]
        gate.validate_refs(number, base, head)
        gate.check_pr(pr, repo, base, head)
        path = cfg["state"] / f"{number}-{base}-{head}.json"
        if not path.exists():
            review(cfg, pr, path)
            return
        record = json.loads(path.read_text(encoding="utf-8"))
        if record["stage"] == "ready":
            dispatch(cfg, pr, path, record)
            return
        if cfg["auto_merge"] and record["stage"] == "pending-checks":
            pending.append((path.stat().st_mtime, pr, path, record))
    if pending:
        _, pr, path, record = min(pending, key=lambda s: s[0])
        path.touch()
        try_merge(cfg, pr, path, record)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    cfg = configuration(args.config)
    os.environ.update(
        GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GH_PROMPT_DISABLED="1"
    )
    with (cfg["state"] / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        run_once(cfg)


if __name__ == "__main__":
    main()
