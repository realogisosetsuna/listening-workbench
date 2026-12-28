"""Release one pending public-fork test run. This cannot approve a review or a merge."""

from datetime import datetime
import re
import time
from urllib.parse import urlencode

from audit import gate

# Trusted Git blob of the public, read-only, hosted CI. Re-audit before changing
# this pin. The caller's read_patch checks base ancestry and allows page files only.
CI = ".github/workflows/ci.yml"
BLOB = "f570aa9dba2b8bd22406057ccff9ef6dc828284d"


def same_repo(actual, expected):
    return (
        actual["id"] == expected["id"]
        and actual["full_name"] == expected["full_name"]
        and actual["private"] is False
    )


def same_pr(pr, original):
    base, head = original["base"], original["head"]
    gate.check_pr(pr, base["repo"]["full_name"], base["sha"], head["sha"])
    return (
        pr["number"] == original["number"]
        and pr["user"]["id"] == original["user"]["id"]
        and same_repo(pr["base"]["repo"], base["repo"])
        and same_repo(pr["head"]["repo"], head["repo"])
        and pr["head"]["ref"] == head["ref"]
        and pr["head"]["repo"]["fork"] is True
        and pr["head"]["repo"]["owner"]["id"] == pr["user"]["id"]
    )


def eligible(run, pr):
    base, head, number = pr["base"], pr["head"], pr["number"]
    # A first fork run may display the PR title instead of the run-name.
    # A contradictory CI identity is disqualifying. Neither title proves provenance.
    title = run.get("display_title") or ""
    expected = f"CI PR-{number} {base['sha']}..{head['sha']}"
    if title != expected and (
        (run["status"], run["conclusion"]) != ("completed", "action_required")
        or title.startswith("CI PR-")
        or not title
        or title != pr.get("title")
    ):
        return False
    linked = run["pull_requests"]
    if linked != [] and not (
        len(linked) == 1
        and linked[0]["number"] == number
        and all(
            linked[0][part]["repo"]["id"] == pr[part]["repo"]["id"]
            and linked[0][part]["sha"] == pr[part]["sha"]
            and linked[0][part]["ref"] == pr[part]["ref"]
            for part in ("base", "head")
        )
    ):
        return False
    return (
        (run["status"], run["conclusion"])
        in {("completed", "action_required"), ("action_required", None), ("waiting", None)}
        and run["event"] == "pull_request"
        and run["path"] == CI
        and run["run_attempt"] == 1
        and run["head_sha"] == head["sha"]
        and run["head_branch"] == head["ref"]
        and run["actor"]["id"] == run["triggering_actor"]["id"] == pr["user"]["id"]
        and same_repo(run["repository"], base["repo"])
        and same_repo(run["head_repository"], head["repo"])
        and not run.get("referenced_workflows")
    )


def pending_evidence(repo, pr, run, api):
    """Corroborate the only possible source PR and the current GitHub test merge."""
    head = pr["head"]
    merge = pr.get("merge_commit_sha")
    if not (pr.get("mergeable") is True and gate.SHA.fullmatch(merge or "")):
        return False
    # Filter by the actual source owner and ref, across all states and targets.
    # Another closed PR or another base would make an unlinked run ambiguous.
    if not run["pull_requests"]:
        owner = head["repo"]["full_name"].split("/")[0]
        query = urlencode(dict(state="all", head=f"{owner}:{head['ref']}", per_page=100))
        matches = api(repo, "/pulls?" + query)
        if not (len(matches) == 1 and matches[0]["number"] == pr["number"] and same_pr(matches[0], pr)):
            return False
    preview = api(repo, "/git/commits/" + merge)
    source = run.get("head_commit") or {}
    base = pr["base"]["sha"]
    if not (
        preview["sha"] == merge
        and [p["sha"] for p in preview["parents"]] == [base, head["sha"]]
        and source.get("id") == head["sha"]
        and gate.SHA.fullmatch(source.get("tree_id") or "")
        and preview["tree"]["sha"] == source["tree_id"]
    ):
        return False
    try:
        created = datetime.fromisoformat(run["created_at"])
        if created < max(
            datetime.fromisoformat(pr["created_at"]), datetime.fromisoformat(preview["committer"]["date"])
        ):
            return False
    except (KeyError, ValueError, TypeError):
        return False
    # The preview must still be based on the trusted main. A stale pull object
    # can retain the prior base even after a different project was merged.
    blob = api(repo, f"/contents/{CI}?ref={merge}")
    return (
        blob["type"] == "file"
        and blob["path"] == CI
        and blob["sha"] == BLOB
        and api(repo, "/commits/main")["sha"] == base
    )


def approve(cfg, pr, record, api):
    """Call inside merge_locked, after approved() and current(), before verified().

    Return the run ID on success. Network errors propagate for the next poll.
    No fallback to another run, deployment approvals or workflow reruns.
    """
    fork = pr["head"].get("repo")
    if not fork or not fork.get("fork") or record.get("fork_ci"):
        return
    number, base, head = pr["number"], pr["base"]["sha"], pr["head"]["sha"]
    uid, repo, project = str(pr["user"]["id"]), cfg["repo"], record.get("project")
    grants = cfg["authors"].get(uid, [])
    gate.validate_refs(number, base, head)
    gate.check_pr(pr, repo, base, head)
    rule = cfg.get("publish", {}).get("projects", {}).get(project)
    if not (
        cfg["auto_merge"] is True
        and record["stage"] == "pending-checks"
        and not record.get("withdraw")
        and (record["repo"], record["pr"], record["base"], record["head"], record["uid"])
        == (repo, number, base, head, uid)
        and project
        and re.fullmatch("[a-z0-9][a-z0-9_-]{0,79}", project)
        and (grants == ["*"] or project in grants)
        and (rule is None or (rule["author"] == uid and rule["enabled"] is True))
        and pr["base"]["repo"]["private"] is False
        and fork["id"] != pr["base"]["repo"]["id"]
        and fork["private"] is False
        and fork["owner"]["id"] == pr["user"]["id"]
        and record["created"] <= time.time() < int(record["created"] + gate.DAY)
    ):
        return
    # Include completed and running attempts so a newer attempt cannot be
    # hidden by a filter for action_required. Refuse pagination or ambiguity.
    page = api(repo, f"/actions/workflows/ci.yml/runs?event=pull_request&head_sha={head}&per_page=100")
    runs = page["workflow_runs"]
    if page["total_count"] != 1 or len(runs) != 1:
        return
    run = runs[0]
    if not eligible(run, pr):
        return
    rid = run["id"]
    if type(rid) is not int or rid < 1:
        return
    workflow = api(repo, "/actions/workflows/ci.yml")
    if workflow["path"] != CI or workflow["state"] != "active" or workflow["id"] != run["workflow_id"]:
        return
    blob = api(repo, f"/contents/{CI}?ref={base}")
    if blob["path"] != CI or blob["type"] != "file" or blob["sha"] != BLOB:
        return
    if not pending_evidence(repo, pr, run, api):
        return
    detail = api(repo, f"/actions/runs/{rid}")
    if detail["id"] != rid or detail["workflow_id"] != workflow["id"] or not eligible(detail, pr):
        return
    fresh = api(repo, f"/pulls/{number}")
    if not same_pr(fresh, pr):
        return
    if not (
        fresh.get("mergeable") is True
        and fresh.get("merge_commit_sha") == pr["merge_commit_sha"]
        and detail["display_title"] == run["display_title"]
        and detail.get("head_commit") == run["head_commit"]
        and detail["created_at"] == run["created_at"]
        and detail["pull_requests"] == run["pull_requests"]
    ):
        return
    if record["created"] <= time.time() < int(record["created"] + gate.DAY):
        api(repo, f"/actions/runs/{rid}/approve", "POST")
        return rid
