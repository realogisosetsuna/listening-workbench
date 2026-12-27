"""Pull-only, staged deployment. Install a trusted copy next to serve.py.

The automatic path accepts only reviewed evaluation assets and documentation on
top of a trusted core. Promoting executable host changes requires an exact SHA.
"""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import http.cookiejar
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.request import build_opener, HTTPCookieProcessor, ProxyHandler, Request

OPS = Path(__file__).resolve().parent
if not __package__:
    sys.path.insert(0, str(OPS.parent))

from ops import publishing, retention

SHA = re.compile(r"[a-f0-9]{40}")
ASSET = re.compile(r"evaluations/[a-z0-9][a-z0-9_-]{0,79}/(task\.json|page\.html|style\.css|page\.js)")
DOC = re.compile(r"(?:docs/[a-zA-Z0-9_-]+|README|CONTRIBUTING)\.md")
CONFIGS = (
    "datasets.json",
    "seed_tasks.json",
    "gold_pool.json",
    "exclusions.json",
    "asr_supplements.json",
    "projects.json",
)


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def run(*args, cwd=None):
    return subprocess.check_output(args, cwd=cwd, timeout=120, text=True).strip()


def automatic(diff):
    lines = diff.splitlines()
    return bool(lines) and all(
        len(fields) == 2
        and fields[0] in ("A", "M")
        and (ASSET.fullmatch(fields[1]) or DOC.fullmatch(fields[1]))
        for fields in (line.split("\t") for line in lines)
    )


def release_for(cfg, approval):
    state, repo = Path(cfg["state"]), cfg["repo"]
    mirror = state / "main.git"
    if not mirror.exists():
        run("git", "init", "--quiet", "--bare", str(mirror))

    def git(*args):
        return run("git", "--git-dir", str(mirror), *args)

    git(
        "fetch",
        "--quiet",
        "--no-tags",
        "--no-recurse-submodules",
        f"https://github.com/{repo}.git",
        "refs/heads/main:refs/heads/main",
    )
    sha = git("rev-parse", "refs/heads/main")
    require(SHA.fullmatch(sha), "Invalid main SHA")
    current = (state / "current").resolve().name
    if approval:
        require(approval == sha, "main has changed since approval")
    elif current == sha:
        healthy(cfg["port"], sha, seconds=5)
        return None
    else:
        require(SHA.fullmatch(current), "Initial installation requires --approve-core SHA")
        protection = json.loads(run("gh", "api", f"repos/{repo}/branches/main/protection"))
        checks = protection["required_status_checks"]
        require(
            protection["enforce_admins"]["enabled"]
            and checks["strict"]
            and {"workbench-ci", "workbench-review"} <= set(checks["contexts"]),
            "Expected main protections not enabled",
        )
        git("merge-base", "--is-ancestor", current, sha)
        changes = git("diff", "--no-renames", "--name-status", current, sha, "--")
        require(automatic(changes), f"Independent core promotion required for {sha}")
    runs = json.loads(
        run("gh", "api", f"repos/{repo}/actions/workflows/ci.yml/runs?branch=main&event=push&head_sha={sha}")
    )
    require(
        any(
            row["head_sha"] == sha and row["conclusion"] == "success" and row["head_branch"] == "main"
            for row in runs["workflow_runs"]
        ),
        "Waiting for green main CI",
    )
    require(
        all(
            line.startswith(("100644 blob ", "100755 blob "))
            for line in git("ls-tree", "-r", sha).splitlines()
        ),
        "Release includes links or non-regular files",
    )
    target = state / "releases" / sha
    if not target.is_dir():
        target.parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as temp:
            scratch = Path(temp)
            git("archive", "--format=tar", "--output", str(scratch / "tree.tar"), sha)
            code = scratch / "code"
            code.mkdir()
            run("tar", "-xf", str(scratch / "tree.tar"), "-C", str(code), "--no-same-owner")
            code.rename(target)
    bindings = state / "bindings"
    bindings.mkdir(mode=0o700, exist_ok=True)
    frozen = bindings / (sha + ".json")
    # The deploy lock serializes all writers. Never regenerate an existing SHA's mapping.
    if os.path.lexists(frozen):
        require(frozen.is_file() and not frozen.is_symlink(), "Invalid frozen release")
    elif sha != current:
        active = Path(cfg["runtime"]) / "projects.json"
        temp = frozen.with_suffix(".tmp")
        private_review = state / "review.json"
        has_grants = private_review.exists() and "publish" in publishing.load(private_review)
        require(cfg.get("publisher", False) is has_grants, "Inconsistent publication configuration")
        if has_grants:
            mapping = publishing.compose(cfg, git, current, sha, target)
            temp.write_text(json.dumps(mapping, ensure_ascii=False) + "\n", encoding="utf-8")
        else:
            temp.write_bytes(active.read_bytes() if active.exists() else b"{}")
        require(not os.path.lexists(frozen), "Concurrent release binding")
        temp.replace(frozen)
        cfg["_fresh_binding"] = str(frozen)
    return target


def snapshot(runtime, destination):
    src = (runtime / "workbench.sqlite3").resolve(strict=True)
    require(not destination.exists(), "Refusing to overwrite an existing snapshot")
    with (
        closing(sqlite3.connect(src.as_uri() + "?mode=ro", uri=True)) as live,
        closing(sqlite3.connect(destination)) as copy,
    ):
        live.backup(copy, pages=1024)
        require(copy.execute("PRAGMA quick_check").fetchone() == ("ok",), "Invalid database snapshot")
        return counts(copy)


def counts(db):
    tables = ["tasks", "reviews", "task_items", "assets"]
    for name in ("project_answers", "dialect_enrollment"):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone():
            tables.append(name)
    return {key: db.execute(f"SELECT count(*) FROM {key}").fetchone()[0] for key in tables}


def client(port):
    opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(http.cookiejar.CookieJar()))

    token = None

    def fetch(path, body=None, binary=False, method=None):
        nonlocal token
        data = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"}
        if token and method == "PUT":
            headers["X-Workbench-Session"] = token
        req = Request(f"http://127.0.0.1:{port}" + path, data, headers, method=method)
        with opener.open(req, timeout=15) as response:
            result = response.read(32) if binary else json.load(response)
            if path == "/api/login":
                token = result.get("client_session_token")
            return result

    return fetch


def healthy(port, sha, proc=None, seconds=90):
    fetch = client(port)
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if proc and proc.poll() is not None:
            raise RuntimeError("Staged service stopped")
        try:
            result = fetch("/healthz")
            if result == {"release": sha, "status": "ok"}:
                return fetch
        except (OSError, URLError, ValueError):
            pass
        time.sleep(0.5)
    raise RuntimeError("Health check did not confirm the expected release")


def rehearse(config, cfg, release):
    runtime = Path(cfg["runtime"])
    with tempfile.TemporaryDirectory(dir=cfg["backup_dir"], prefix="stage-") as temporary:
        temp = Path(temporary)
        before = snapshot(runtime, temp / "workbench.sqlite3")
        for name in CONFIGS:
            if (runtime / name).is_file():
                shutil.copyfile(runtime / name, temp / name)
        frozen = Path(cfg["state"]) / "bindings" / (release.name + ".json")
        effective = None
        if frozen.exists():
            effective = publishing.restricted(cfg, publishing.load(frozen), release=release.name)
            (temp / "projects.json").write_text(json.dumps(effective), encoding="utf-8")
        if release.name == "legacy":
            (temp / "projects.json").unlink(missing_ok=True)
        credentials = json.loads((runtime / "credentials.json").read_text())
        credentials["session_secret"] = secrets.token_hex(32)
        for code in credentials["codes"]:
            code["passcode"] = secrets.token_urlsafe(24)
        (temp / "credentials.json").write_text(json.dumps(credentials))
        with subprocess.Popen(
            [cfg["python"], "-B", OPS / "serve.py", config, "--stage", temp, "--code", release],
            env=clean_environment(),
        ) as proc:
            try:
                fetch = healthy(cfg["stage_port"], release.name, proc)
                regions, projects, seen = set(), set(), set()
                expected_enrollments = set()
                rehearsal_id = "preflight-" + secrets.token_hex(8)
                for code in credentials["codes"]:
                    info = fetch("/api/login", {"reviewer": rehearsal_id, "passcode": code["passcode"]})
                    require(info["role"] == code["role"], "Login role mismatch")
                    seen.add(info["role"])
                    for project in fetch("/api/projects")["projects"]:
                        # This service runs only against the disposable database snapshot.
                        if project["renderer"] == "dialect" and info["role"] == "annotator":
                            expected_enrollments.add(project["id"])
                            fetch(
                                f"/api/projects/{project['id']}/enrollment",
                                {
                                    "version": project["version"],
                                    "native_proficiency": "native_daily_speaker",
                                    "headphones_confirmed": True,
                                },
                                method="PUT",
                            )
                        if project["id"] not in projects:
                            item = fetch(f"/api/projects/{project['id']}/items/1")
                            require(
                                fetch(item["tracks"][0]["url"], binary=True)[:4] == b"RIFF",
                                "Project audio failed",
                            )
                            projects.add(project["id"])
                    for task in fetch("/api/tasks")["tasks"]:
                        if task["region"] in regions or task["status"] != "published" or not task["count"]:
                            continue
                        base = "/api/tasks/" + task["id"] + "/items"
                        rows = fetch(base + "?limit=1")["items"]
                        if not rows:
                            continue
                        audio = fetch(base + "/" + rows[0]["id"] + "/audio/final", binary=True)
                        require(audio[:4] in (b"RIFF", b"fLaC"), "Legacy audio failed")
                        regions.add(task["region"])
                require(set(cfg.get("regions", [])) <= regions, "Missing legacy regions")
                if (temp / "projects.json").exists():
                    require(
                        set(json.loads((temp / "projects.json").read_text())) == projects,
                        "Unreachable project",
                    )
                with closing(sqlite3.connect(temp / "workbench.sqlite3")) as db:
                    after = counts(db)
                require(
                    after.get("dialect_enrollment", 0)
                    == before.get("dialect_enrollment", 0) + len(expected_enrollments),
                    "Enrollment mismatch",
                )
                require(all(after.get(k, -1) >= n for k, n in before.items()), "Data lost in rehearsal")
                print("Staging passed", sorted(seen), sorted(regions), len(projects), after, flush=True)
                return effective
            finally:
                proc.terminate()
                try:
                    proc.wait(10)
                except subprocess.TimeoutExpired:
                    proc.kill()


def clean_environment():
    return {k: os.environ[k] for k in ("LANG", "LC_ALL", "PATH", "TZ") if k in os.environ}


def switch(link, release):
    tmp = link.with_name("." + link.name + "-" + secrets.token_hex(6))
    tmp.symlink_to(release)
    tmp.replace(link)


def restore_interrupted(cfg):
    """A power loss or SIGKILL can interrupt a switch even after current moved."""
    state = Path(cfg["state"])
    pending = state / "switch-from"
    if not os.path.lexists(pending):
        return
    previous = pending.resolve(strict=True)
    switch(state / "current", previous)
    run("systemctl", "--user", "restart", cfg["unit"])
    healthy(cfg["port"], previous.name)
    pending.unlink()


def deploy(cfg, release, *, rollback=False, rehearsed=None):
    managed = publishing.configured(cfg)
    state = Path(cfg["state"])
    link = state / "current"
    previous = link.resolve(strict=True)
    if managed:
        # Refuse to switch away from a running process if its frozen mapping
        # cannot be loaded by the trusted launcher during recovery.
        if previous != release:
            publishing.check_snapshot(cfg, previous)
        if release.name != "legacy":
            active = publishing.check_snapshot(cfg, release, activating=not rollback)
            require(active == rehearsed, "Project permissions changed after rehearsal")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    runtime = Path(cfg["runtime"])
    snapshot(runtime, Path(cfg["backup_dir"]) / (stamp + ".sqlite3"))
    if previous == release and not managed:
        healthy(cfg["port"], release.name)
        return
    pending = state / "switch-from"
    require(not os.path.lexists(pending), "Unfinished deployment")
    switch(pending, previous)
    try:
        if previous != release:
            switch(link, release)
        run("systemctl", "--user", "restart", cfg["unit"])
        healthy(cfg["port"], release.name)
        if managed and release.name != "legacy":
            require(publishing.check_snapshot(cfg, release) == active, "Permissions changed during restart")
            for slug, spec in active.items():
                if "receipt" in spec:
                    publishing.check_version(
                        runtime, slug, spec["version"], replay=spec["expected_fingerprint"], required=True
                    )
            retention.mark_activated(
                state, release.name, {k: s["root"] for k, s in active.items() if "receipt" in s}
            )
        if previous != release:
            switch(state / "previous", previous)
        pending.unlink()
    except BaseException:
        try:
            (state / "paused").touch()
        finally:
            # Even a failure to record the pause must not strand the old service.
            restore_interrupted(cfg)
        raise
    print("Serving", release.name, flush=True)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True, type=Path)
    choices = parser.add_mutually_exclusive_group()
    choices.add_argument("--approve-core", help="exact reviewed main SHA")
    choices.add_argument("--stage-only", type=Path, help="rehearse a local checkout without switching")
    choices.add_argument("--rollback", action="store_true")
    args = parser.parse_args()
    config = args.config.resolve(strict=True)
    cfg = json.loads(config.read_text())
    state = Path(cfg["state"])
    with (state / "deploy.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cfg = json.loads(config.read_text())
        require(Path(cfg["state"]) == state, "Deployment configuration changed")
        cfg.pop("_fresh_binding", None)
        if not args.stage_only:
            restore_interrupted(cfg)
        if args.rollback:
            (state / "paused").touch()
            release = (state / "previous").resolve(strict=True)
        elif args.stage_only:
            release = args.stage_only.resolve(strict=True)
        elif (state / "paused").exists():
            print("Paused")
            return
        else:
            release = release_for(cfg, args.approve_core)
        if release:
            try:
                rehearsed = rehearse(config, cfg, release)
            except BaseException:
                # Only a new, never-activated binding can be set aside for a corrected retry.
                fresh = state / "bindings" / (release.name + ".json")
                if (
                    cfg.pop("_fresh_binding", None) == str(fresh)
                    and (state / "current").resolve(strict=True) != release
                ):
                    fresh.rename(fresh.with_suffix(".failed-" + secrets.token_hex(12)))
                raise
            if not args.stage_only:
                deploy(cfg, release, rollback=args.rollback, rehearsed=rehearsed)


if __name__ == "__main__":
    main()
