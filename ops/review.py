#!/usr/bin/env python3
"""Run at most one authorized public PR review or one deferred merge check.

Install this script and audit/ outside the automatic deployment tree. All rules,
schema and Codex invocations come from that trusted installation. Git fetches
objects only. It never checks out a PR, runs its tests or installs dependencies.
"""

import argparse
import contextlib
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from audit import gate  # noqa: E402
from ops import publishing, intake, retention
from ops import fork_ci, owner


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
    """Discovery only. A concurrent close may defer a PR to the next tick.
    Authorization never depends on the presence or absence of other PRs.
    """
    page = 1
    while True:
        batch = api(repo, f"/pulls?state=open&base=main&per_page=100&sort=created&direction=asc&page={page}")
        gate.need(isinstance(batch, list) and len(batch) <= 100, "Invalid PR page")
        yield from batch
        if len(batch) < 100:
            return
        page += 1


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
    with tmp.open("w", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(record, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def allowed(grants, project):
    return grants == ["*"] or (project is not None and project in grants)


def self_service(cfg, project):
    return project in cfg.get("publish", {}).get("projects", {})


def family(cfg, project):
    return owner.family_root(cfg, project) if project and cfg.get("publish", {}).get("families") else None


def data_mode(cfg, pr, project):
    if family(cfg, project) and not self_service(cfg, project):
        # An earlier wildcard review must not survive a prefix reservation.
        return "reserved"
    if self_service(cfg, project):
        return "frozen"
    if project:
        return "legacy"
    return None


def attestation(record):
    return gate.data_result(
        record["pr"], record["base"], record["head"], record["data_mode"], int(record["created"] + gate.DAY)
    )


def review(cfg, pr, path, *, resume=None, review_lock=None):
    number, base, head = pr["number"], pr["base"]["sha"], pr["head"]["sha"]
    uid = str(pr["user"]["id"])
    repo = cfg["repo"]
    record = dict(
        repo=repo, pr=number, base=base, head=head, uid=uid, stage="started", reports=[], created=time.time()
    )
    if resume and resume.get("withdraw"):
        return
    if resume:
        for key in ("repo", "pr", "base", "head", "uid"):
            gate.need(resume[key] == record[key], "Review identity changed")
        record = resume
        record.pop("error", None)
    # Reserve a bounded attempt before fetching or invoking a model. Preserve
    # any completed opinion, including a rejection, across a transient outage.
    record.update(stage="started", attempts=record.get("attempts", 0) + 1, last_attempt=time.time())
    save(path, record)
    try:
        current(repo, pr)
        project, diff, contract = read_patch(repo, number, base, head)
        gate.need(record.get("project", project) == project, "Scope changed")
        record["project"] = project
        root = family(cfg, project)
        if root and cfg["publish"]["projects"][root]["author"] != uid:
            record["stage"] = "outside-grant"
            return
        if not allowed(cfg["authors"][uid], project) or (root and not self_service(cfg, project)):
            try:
                if not owner.expand_family(cfg, uid, project, base, review_lock):
                    record["stage"] = "outside-grant"
                    return
            except BlockingIOError:
                record.update(stage="awaiting-release", attempts=0)
                return
        gate.need(allowed(cfg["authors"][uid], project), "Project grant missing")
        mode = data_mode(cfg, pr, project)
        gate.need(mode != "reserved", "Missing child grant")
        gate.need(record.get("data_mode", mode) == mode, "Grant changed")
        record["data_mode"] = mode
        if record["data_mode"] == "frozen":
            gate.need(cfg["auto_merge"], "Private submission requires automatic merge")
            record["waiting_for_pack"] = True
        lenses = ("primary", "secondary")
        inputs = {"pr": str(number), "base": base, "head": head, "mode": "local"}
        if record["data_mode"]:
            inputs["data_check"] = "required"
        for i, lens in enumerate(lenses):
            if i < len(record["reports"]):
                report = gate.report(json.dumps(record["reports"][i]), base, head)
            else:
                prompt = gate.review_input(number, base, head, lens, project, diff, contract)
                report = codex(prompt, base, head)
                record["reports"].append(report)
            inputs[lens] = json.dumps(report, ensure_ascii=False)
            save(path, record)
        current(repo, pr)
        approved = all(r["decision"] == "pass" for r in record["reports"])
        if approved and record["data_mode"] == "legacy" and not cfg["auto_merge"]:
            # A manual merge still needs evidence of the existing code-only grant.
            data_status(repo, path, record, "success", attestation(record))
        api(repo, "/actions/workflows/review.yml/dispatches", "POST", {"ref": "main", "inputs": inputs})
        record["stage"] = "pending-checks" if approved and project and cfg["auto_merge"] else "dispatched"
    except Exception as exc:
        transient = isinstance(exc, (subprocess.SubprocessError, OSError))
        record.update(stage="error", error=type(exc).__name__, retry=transient)
        raise
    finally:
        save(path, record)


def run_result(repo, url, name, event, base, head, sha, number, *, withdrawing=False):
    match = re.fullmatch(
        r"https://github\.com/" + re.escape(repo) + r"/actions/runs/([0-9]+)(?:/job/[0-9]+)?", url or ""
    )
    if not match:
        return False
    run = api(repo, "/actions/runs/" + match[1])
    title = "CI" if name == "ci" else "Review"
    if not (
        run["event"] == event
        and run["head_sha"] == sha
        and run["path"] == f".github/workflows/{name}.yml"
        and (name == "ci" or run["actor"]["login"] == repo.split("/")[0])
    ):
        return False
    # Only skip a positively identified check from a different pull request.
    # An unrecognized check cannot justify falling back to a previous success.
    identity = re.fullmatch(
        rf"{title} PR-([1-9][0-9]*) ([0-9a-f]{{40}})\.\.{head}", run["display_title"] or ""
    )
    if not identity:
        return False
    if identity[1] != str(number):
        return None
    return (
        identity[2] == base
        and run["status"] == "completed"
        and (withdrawing or run["conclusion"] == "success")
    )


def verified(repo, pr, *, reviews=2, retry_data=False, intake_only=False, proof=None):
    """Recheck the two required signals independent of a PR-supplied workflow."""
    states = ("clean", "unstable") if retry_data else ("clean",)
    if intake_only:
        states = (*states, "blocked")
    if pr["mergeable"] is not True or pr["mergeable_state"] not in states:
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
    if (
        not intake_only
        and reviews == 2
        and not gate.valid_data(statuses, repo.split("/")[0], pr["number"], base, head, proof)
    ):
        return False
    review = next((s for s in statuses if s["context"] == gate.STATUS), None)
    if not (
        review
        and review["creator"]["login"] == "github-actions[bot]"
        and (
            (
                review["state"] == "success"
                and review["description"] == f"{reviews} review(s) passed against {base[:12]}"
                and pr["mergeable_state"] != "blocked"
            )
            or (
                intake_only
                and reviews == 2
                and review["state"] == "pending"
                and review["description"] == gate.waiting(base)
            )
        )
        and run_result(
            repo, review["target_url"], "review", "workflow_dispatch", base, head, base, pr["number"]
        )
    ):
        return False
    # Fork check runs can have an empty pull_requests array. The run name
    # comes from trusted ci.yml for the single-project changes eligible here.
    results = api(repo, f"/commits/{head}/check-runs?check_name=workbench-ci&filter=all&per_page=100")
    if results.get("total_count", len(results["check_runs"])) != len(results["check_runs"]):
        return False
    # Every attempt for this PR must agree. IDs and response order are not clocks.
    matched = False
    for run in results["check_runs"]:
        if run["name"] != "workbench-ci" or run["app"]["slug"] != "github-actions" or run["head_sha"] != head:
            return False
        passed = run_result(
            repo, run.get("details_url"), "ci", "pull_request", base, head, head, pr["number"]
        )
        if passed is None:
            continue
        if not passed or run["conclusion"] != "success":
            return False
        matched = True
    return matched


def data_status(repo, path, record, state, message):
    if record.get("data_status") != message:
        # GitHub may accept a transition even when its response is lost.
        # Invalidate the previous status before sending, so a recovery can
        # re-publish it instead of incorrectly suppressing it as a duplicate.
        record.pop("data_status", None)
        record["data_attempt"] = True
        save(path, record)
        api(
            repo,
            f"/statuses/{record['head']}",
            "POST",
            {
                "context": "workbench-data",
                "state": state,
                "description": message,
            },
        )
        record["data_status"] = message
        save(path, record)


def ready(cfg, record, path):
    repo = cfg["repo"]
    try:
        rule = publishing.authorized(cfg, record["project"], record["uid"])
        if "publication" not in record:
            record["publication"] = publishing.prepare(cfg, record, gate.git)
            record.pop("waiting_for_pack", None)
            save(path, record)
        publishing.check(record["publication"]["rule"] == rule)
        publishing.recheck(cfg, record)
    except intake.MissingRequest:
        data_status(repo, path, record, "pending", "Waiting for the private application for this PR and HEAD")
        return False
    except Exception as exc:
        if record.get("data_status") == attestation(record):
            record["withdraw"] = True
            save(path, record)
            expired(path, record, revoked=True)
            return False
        record["data_error"] = type(exc).__name__
        save(path, record)
        data_status(
            repo, path, record, "failure", "Check private application, permissions, version and audio"
        )
        return False
    record.pop("data_error", None)
    return True


def approved(reports, count, base, head):
    try:
        return (
            isinstance(reports, list)
            and len(reports) == count
            and all(gate.report(json.dumps(item), base, head)["decision"] == "pass" for item in reports)
        )
    except (ValueError, TypeError):
        return False


def deployed(cfg, base):
    current = cfg["state"].parent / "current"
    if os.path.lexists(current.parent / "switch-from") or (current.parent / "paused").exists():
        return False
    try:
        return current.is_symlink() and current.is_dir() and current.resolve(strict=True).name == base
    except (OSError, RuntimeError):
        return False


def expired(path, record, revoked=False):
    """Revoke remote signals on polling. GitHub commit statuses have no local TTL.
    An offline node cannot prevent a manual GitHub merge. Only a confirmed
    in-window automatic squash can supply the trusted local release receipt.
    """
    now = time.time()
    if (
        not revoked
        and not record.get("withdraw")
        and record["created"] <= now < int(record["created"] + gate.DAY)
    ):
        return False
    if not record.get("withdraw"):
        record["withdraw"] = True
        save(path, record)
    # Never revoke another PR's attestation on a shared head.
    if record.get("data_attempt"):
        repo = record["repo"]
        rows = api(repo, f"/commits/{record['head']}/statuses?per_page=100")
        message = "Private approval expired or withdrawn. Refresh the PR."
        # Check both contexts independently. A data failure or another PR's
        # data attestation does not clear a stale required review.
        signal = next((s for s in rows if s["context"] == gate.STATUS), None)
        review_done = None
        if (
            signal
            and signal["state"] in ("success", "pending")
            and signal["creator"]["login"] == "github-actions[bot]"
        ):
            review_done = run_result(
                repo,
                signal["target_url"],
                "review",
                "workflow_dispatch",
                record["base"],
                record["head"],
                record["base"],
                record["pr"],
                withdrawing=True,
            )
        if review_done:
            # Completion need not imply success for a revocation. Re-read
            # after completion in case a final status raced the run query.
            rows = api(repo, f"/commits/{record['head']}/statuses?per_page=100")
            last = next((s for s in rows if s["context"] == gate.STATUS), None)
            if (
                not last
                or last.get("target_url") != signal["target_url"]
                or last["creator"] != signal["creator"]
            ):
                return True
            signal = last
        if review_done and signal["state"] == "success":
            # Revoke the required review first. A failed API call leaves the
            # record retryable until both statuses have been withdrawn.
            api(
                repo,
                f"/statuses/{record['head']}",
                "POST",
                dict(context=gate.STATUS, state="failure", description=message),
            )
        latest = next((s for s in rows if s["context"] == "workbench-data"), None)
        if (
            latest
            and latest["description"] == attestation(record)
            and latest["state"] == "success"
            and latest["creator"]["login"] == repo.split("/")[0]
        ):
            data_status(repo, path, record, "failure", message)
        if review_done is False:
            # A status can arrive before its workflow finishes. Keep the
            # withdrawal active until the run has a verifiable outcome.
            return True
    if record["stage"] != "expired":
        record["stage"] = "expired"
        save(path, record)
    return True


def interrupted(record):
    return (
        record.get("data_mode") == "frozen"
        and record["stage"] in ("merge-in-flight", "merge-refused")
        and re.fullmatch("[0-9a-f]{32}", record.get("merge_id", "")) is not None
    )


def awaiting_merge(record):
    return record["stage"] == "pending-checks" or (interrupted(record) and "observed_sha" not in record)


def recover(cfg, path, record):
    """Only a server-confirmed squash from this persisted request can supply a lost receipt."""
    repo, number, base, head = record["repo"], record["pr"], record["base"], record["head"]
    gate.validate_refs(number, base, head)
    proof = record["publication"]
    uid, project = record["uid"], record["project"]
    publishing.check(
        repo == cfg["repo"]
        and path.name == f"{number}-{base}-{head}.json" == proof["spec"]["receipt"]
        and not record.get("withdraw")
        and record.get("data_attempt") is True
        and record.get("data_status") == attestation(record)
        and approved(record["reports"], 2, base, head)
        and proof["rule"] == publishing.authorized(cfg, project, uid)
    )
    pr = api(repo, f"/pulls/{number}")
    if pr["state"] != "closed" or pr["merged"] is not True:
        return
    sha = pr["merge_commit_sha"]
    publishing.check(
        pr["number"] == number
        and pr["base"]["repo"]["full_name"] == repo
        and pr["base"]["ref"] == "main"
        and pr["head"]["sha"] == head
        and str(pr["user"]["id"]) == uid
        and pr["merged_by"]["login"] == repo.split("/")[0]
        and gate.SHA.fullmatch(sha)
        and record.get("observed_sha", sha) == sha
    )
    # GitHub timestamps have second precision. The unique trailer ties the
    # second containing the PUT to this request, including across reboots.
    merged = datetime.strptime(pr["merged_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    start = record["merge_started"]
    publishing.check(int(start) <= merged and max(start, merged) <= time.time())
    receipt = dict(record, stage="merged", merge_confirmed=max(start, merged), merge_sha=sha)
    publishing.confirmed(receipt)
    commit = api(repo, f"/git/commits/{sha}")
    publishing.check(
        commit["sha"] == sha
        and [p["sha"] for p in commit["parents"]] == [base]
        and gate.SHA.fullmatch(proof["tree"])
        and commit["tree"]["sha"] == proof["tree"]
        and f"Workbench-Request: {record['merge_id']}" in commit["message"].splitlines()
    )
    publishing.recheck(cfg, receipt)
    receipt.update(recovered_at=time.time(), merged_at=pr["merged_at"], merged_by=pr["merged_by"]["login"])
    save(path, receipt)


def reconcile(cfg):
    # Closed PRs disappear from open_pulls. Only the deployed base can
    # have an outstanding publication, since merges and deployment serialize.
    current = cfg["state"].parent / "current"
    if not (cfg["auto_merge"] and cfg.get("publish") and current.is_symlink()):
        return
    base = current.resolve().name
    if not gate.SHA.fullmatch(base):
        return
    for path in cfg["state"].glob(f"*-{base}-*.json"):
        if not retention.RECORD.fullmatch(path.name):
            continue
        try:
            record = retention.config(path)
            if not interrupted(record):
                continue
            with (cfg["state"].parent / "deploy.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                recover(cfg, path, record)
        except BlockingIOError:
            return
        except Exception as exc:
            print(
                f"PR-{path.name.split('-')[0]}: merge receipt deferred ({type(exc).__name__})",
                file=sys.stderr,
            )


def try_merge(cfg, pr, path, record):
    if not self_service(cfg, record.get("project")):
        return merge_locked(cfg, pr, path, record)
    with (cfg["state"].parent / "deploy.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        return merge_locked(cfg, pr, path, record)


def merge_locked(cfg, pr, path, record):
    repo = cfg["repo"]
    number, base, head = pr["number"], pr["base"]["sha"], pr["head"]["sha"]
    uid = str(pr["user"]["id"])
    mode = data_mode(cfg, pr, record.get("project"))
    if mode == "reserved":
        return
    managed = mode == "frozen"
    reviews = 2
    proof = None
    if not (
        cfg["auto_merge"] is True
        and not record.get("withdraw")
        and awaiting_merge(record)
        and record.get("project")
        and record.get("data_mode") == mode
        and (record["repo"], record["pr"], record["base"], record["head"], record["uid"])
        == (repo, number, base, head, uid)
        and allowed(cfg["authors"].get(uid, []), record["project"])
        and approved(record.get("reports"), reviews, base, head)
    ):
        return
    if expired(path, record):
        return
    fresh = current(repo, pr)
    if mode:
        if managed and not deployed(cfg, base):
            return
        if rid := fork_ci.approve(cfg, fresh, record, api):
            record["fork_ci"] = rid
            save(path, record)
            return
        # A pending/failed optional data status may itself make a PR unstable.
        # Allow that only to retry intake, never to authorize a merge.
        if not verified(
            repo, fresh, reviews=reviews, retry_data=bool(record.get("data_attempt")), intake_only=True
        ):
            return
        if managed:
            if not ready(cfg, record, path):
                return
        elif "publication" in record:
            return
        # Explicit legacy grants attest to a code-only change. They never
        # authorize reading or installing an external data package.
        if expired(path, record):
            return
        proof = attestation(record)

        def statuses():
            return api(repo, f"/commits/{head}/statuses?per_page=100")

        def confirmed(rows):
            return gate.valid_data(rows, repo.split("/")[0], number, base, head, proof)

        refresh = record.get("data_status") == proof and not confirmed(statuses())
        if refresh:
            record.pop("data_status")
        data_status(repo, path, record, "success", proof)
        fresh = current(repo, pr)
        rows = statuses()
        if not confirmed(rows):
            return
        signal = next((s for s in rows if s["context"] == gate.STATUS), {})
        if refresh or (signal.get("state") == "pending" and signal.get("description") == gate.waiting(base)):
            # The required Actions check remains pending until the owner data
            # status is visible. Reuse the same independent reports, no model retry.
            if time.time() - record.get("redispatched", 0) >= 300:
                inputs = dict(
                    pr=str(number),
                    base=base,
                    head=head,
                    mode="local",
                    data_check="required",
                    primary=json.dumps(record["reports"][0]),
                    secondary=json.dumps(record["reports"][1]),
                )
                api(
                    repo,
                    "/actions/workflows/review.yml/dispatches",
                    "POST",
                    {"ref": "main", "inputs": inputs},
                )
                record["redispatched"] = time.time()
                save(path, record)
            return
    elif "publication" in record:
        return
    if not verified(repo, fresh, reviews=reviews, proof=proof):
        return
    latest = current(repo, pr)
    if latest["mergeable_state"] != "clean" or latest["mergeable"] is not True:
        return
    if managed and not deployed(cfg, base):
        return
    if data_mode(cfg, latest, record["project"]) != mode:
        return
    if mode:
        rows = statuses()
        if not confirmed(rows) or next((s for s in rows if s["context"] == gate.STATUS), None) != signal:
            return
    # A large private data set can take minutes to copy and validate.
    if expired(path, record):
        return
    # Require a protected, up-to-date base. GitHub also checks head at merge time.
    payload = {"sha": head, "merge_method": "squash"}
    if managed:
        # Retrying the exact same open PR rechecks all gates and reuses
        # the original request ID in case GitHub is still processing it.
        record.setdefault("merge_id", secrets.token_hex(16))
        payload["commit_message"] = f"Workbench-Request: {record['merge_id']}"
    record["stage"] = "merge-in-flight"
    record.setdefault("merge_started", time.time())
    save(path, record)
    if expired(path, record):
        return
    result = api(repo, f"/pulls/{number}/merge", "PUT", payload)
    confirmed_at = time.time()
    if (
        result.get("merged") is True
        and gate.SHA.fullmatch(result.get("sha") or "")
        and record["created"] <= record["merge_started"] <= confirmed_at < int(record["created"] + gate.DAY)
    ):
        record.update(stage="merged", merge_confirmed=confirmed_at, merge_sha=result["sha"])
    else:
        record["stage"] = "merge-refused"
        if managed and result.get("merged") is True and gate.SHA.fullmatch(result.get("sha") or ""):
            record["observed_sha"] = result["sha"]
    save(path, record)


def retryable(record):
    # Only this version's unfinished claims qualify. Never reopen a final
    # decision, a manual hold, or a submission that has reached a status.
    now = time.time()
    return (
        "last_attempt" in record
        and record.get("attempts", 3) < 3
        and record["created"] <= now < int(record["created"] + gate.DAY)
        and now >= record["last_attempt"] + 300
        and not record.get("data_attempt")
        and (record["stage"] == "started" or (record["stage"] == "error" and record.get("retry")))
    )


def run_once(cfg, review_lock=None):
    reconcile(cfg)
    repo = cfg["repo"]
    pending = []
    first = None
    for pr in open_pulls(repo):
        number, base, head = pr["number"], pr["base"]["sha"], pr["head"]["sha"]
        gate.validate_refs(number, base, head)
        path = cfg["state"] / f"{number}-{base}-{head}.json"
        record = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        uid = str(pr["user"]["id"])
        grants = cfg["authors"].get(uid, [])
        # Also sweep manual or paused approvals and removed collaborators.
        # A newly discovered PR must not starve previously issued approvals.
        if record and record.get("withdraw") and not record.get("data_attempt"):
            if record["stage"] not in ("expired", "merged"):
                expired(path, record, revoked=True)
            continue
        if record and record.get("data_attempt") and record["stage"] != "merged":
            project = record["project"]
            revoked = record.get("withdraw") or (
                uid != record["uid"]
                or not allowed(grants, project)
                or record["data_mode"] != data_mode(cfg, pr, project)
            )
            if "publication" in record:
                revoked |= record["publication"]["rule"] != cfg.get("publish", {}).get("projects", {}).get(
                    project
                )
            try:
                if expired(path, record, revoked):
                    continue
            except (OSError, ValueError, subprocess.SubprocessError):
                # Retry withdrawal next poll without blocking other PRs.
                print(f"PR-{number}: could not withdraw stale approval", file=sys.stderr)
                continue
        if pr["draft"] or not grants:
            continue
        gate.check_pr(pr, repo, base, head)
        if record and record["stage"] == "awaiting-release" and not record["reports"]:
            pending.append((path.stat().st_mtime, pr, path, None))
        elif not record or retryable(record):
            first = first or (pr, path, record)
        elif cfg["auto_merge"] and awaiting_merge(record):
            pending.append((path.stat().st_mtime, pr, path, record))
    if first:
        return review(cfg, *first[:2], resume=first[2], review_lock=review_lock)
    if pending:
        _, pr, path, record = min(pending, key=lambda s: s[0])
        path.touch()
        if record is None:
            return review(cfg, pr, path, review_lock=review_lock)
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
        active = configuration(args.config)
        gate.need(active["state"] == cfg["state"], "Review directory changed while taking lock")
        run_once(active, lock)


if __name__ == "__main__":
    main()
