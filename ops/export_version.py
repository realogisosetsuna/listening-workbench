"""Site operator only. Point-in-time snapshot of a replaced self-service study.

Deployments hold deploy.lock through worker restart. A later rollback or
another writer can add rows after this snapshot. Only committed rows are read.
No HTTP route, access code or collaborator grant is added.
"""

import argparse
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ops import retention
from ops.deploy import healthy
from ops.publishing import confirmed
from ops.retention import PACK, RECORD, directory, locked, opened, records, require
from ops.retention import config as read_config


def worker(unit, release):
    """Check the site's own systemd worker, not only a SHA returned by a port.

    serve.py changes cwd to the deployment before loading that SHA's binding.
    Use the lower tick boundary of Linux starttime. Refuse ambiguous timing.
    """
    pid = subprocess.check_output(
        ["systemctl", "--user", "show", "-p", "MainPID", "--value", "--", unit],
        text=True,
        timeout=5,
        stderr=subprocess.DEVNULL,
    ).strip()
    require(re.fullmatch("[1-9][0-9]*", pid))
    proc = Path("/proc") / pid
    require(proc.stat().st_uid == os.getuid() and (proc / "cwd").resolve(strict=True) == release)
    # The installed unit starts from the station directory using serve.py deploy.json.
    state = release.parent.parent
    argv = (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
    require(len(argv) >= 3)
    require((state / os.fsdecode(argv[-2])).resolve(strict=True) == state / "ops/serve.py")
    require((state / os.fsdecode(argv[-1])).resolve(strict=True) == state / "deploy.json")
    ticks = int((proc / "stat").read_text().rsplit(")", 1)[1].split()[19])
    boot = time.time_ns() - time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    return pid, ticks, boot + ticks * 1_000_000_000 // os.sysconf("SC_CLK_TCK")


def database(runtime):
    with opened(runtime, runtime=True) as fd:
        name = "workbench.sqlite3"
        parent = os.fstat(fd)
        primary = None
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                st = os.stat(name + suffix, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                require(suffix)
                continue
            require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.getuid())
            require(not st.st_mode & 0o022)
            if not suffix:
                primary = st
        require(os.path.samestat(parent, runtime.lstat()))
        return parent.st_dev, parent.st_ino, primary.st_dev, primary.st_ino


def history(state, project, version, active, config):
    """Multiple release SHAs may share exactly the same immutable receipt."""
    old = None
    for filename, _, data in records(state / "bindings"):
        if project in data and data[project]["version"] == version:
            require(re.fullmatch(r"[a-f0-9]{40}[.]json", filename))
            with opened(state / "releases" / filename[:-5], runtime=True):
                pass
            require(old is None or data[project] == old)
            old = data[project]
    require(old is not None and old["root"] != active["root"])
    review = read_config(state / "review.json")
    require(review["repo"] == config["repo"] and Path(review["state"]) == state / "review-state")
    policy = review["publish"]
    vault = directory(policy["vault"])
    for spec in (old, active):
        root = directory(spec["root"])
        require(root.parent == vault and PACK.fullmatch(root.name))
        require(RECORD.fullmatch(spec["receipt"]))
        proof = read_config(state / "review-state" / spec["receipt"])
        confirmed(proof)
        require(spec["receipt"] == "{pr}-{base}-{head}.json".format(**proof))
        require(proof["repo"] == config["repo"] and proof["project"] == project)
        require(proof["uid"] == policy["projects"][project]["author"])
        require(proof["publication"]["spec"] == spec)
        require(re.fullmatch("[a-f0-9]{64}", spec["expected_fingerprint"]))
        require(proof["publication"]["fingerprint"] == spec["expected_fingerprint"])
    return old


def export(state, project, version):
    state = directory(state)
    require(re.fullmatch("[a-z0-9][a-z0-9_-]{0,79}", project))
    require(re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", version))
    lock_path = state / "deploy.lock"
    with locked(lock_path) as fd:
        require(not os.path.lexists(state / "switch-from"))
        config = read_config(state / "deploy.json")
        require(config["publisher"] is True and Path(config["state"]) == state)
        runtime = Path(config["runtime"])
        release = (state / "current").resolve(strict=True)
        live = release.name
        require(release.parent == state / "releases" and re.fullmatch("[0-9a-f]{40}", live))
        binding = state / "bindings" / (live + ".json")
        active = read_config(binding)
        spec = active.get(project)
        require(isinstance(spec, dict) and isinstance(spec.get("version"), str))
        require(
            re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", spec["version"]) and spec["version"] != version
        )
        old = history(state, project, version, spec, config)
        identity = database(runtime)
        pid, ticks, started = worker(config["unit"], release)

        def verify():
            require(not os.path.lexists(state / "switch-from"))
            require(project in retention._activated(state, binding.name, active, {}))
            healthy(config["port"], live, seconds=5)
            require(os.path.samestat(os.fstat(fd), lock_path.lstat()) and os.fstat(fd).st_nlink == 1)
            require((state / "current").resolve(strict=True) == release)
            require(read_config(state / "deploy.json") == config and read_config(binding) == active)
            require(history(state, project, version, spec, config) == old)
            require(database(runtime) == identity)
            # No re-binding of a published SHA is permitted. Even a same-name
            # replacement of either file after process startup blocks the export.
            require(max(binding.lstat().st_ctime_ns, (state / "deploy.json").lstat().st_ctime_ns) < started)
            require(worker(config["unit"], release)[:2] == (pid, ticks))

        verify()
        return _write(state, runtime, project, version, verify, old, spec)


def _write(state, runtime, project, version, verify, old, spec):
    db = runtime / "workbench.sqlite3"
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        for item in old, spec:
            row = conn.execute(
                "SELECT fingerprint FROM project_versions WHERE project=? AND version=?",
                (project, item["version"]),
            ).fetchone()
            require(row and row[0] == item["expected_fingerprint"])
        args = project, version
        rows = conn.execute(
            """SELECT item, number, reviewer, role, revision, state, track_map, done, updated_at
            FROM project_answers WHERE project=? AND version=? ORDER BY actor, number""",
            args,
        )
        dest = state / "exports"
        dest.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=directory(dest)) as work:
            tmp = Path(work) / "answers"
            with tmp.open("x", encoding="utf-8") as stream:
                stream.write(
                    '{"project":' + json.dumps(project) + ',"version":' + json.dumps(version) + ',"answers":['
                )
                for n, row in enumerate(rows):
                    if n:
                        stream.write(",")
                    data = dict(row)
                    for key in ("state", "track_map"):
                        data[key] = json.loads(row[key])
                    data["done"] = bool(data["done"])
                    json.dump(data, stream, ensure_ascii=False, allow_nan=False)
                stream.write("]}\n")
                os.fchmod(stream.fileno(), 0o600)
                stream.flush()
                os.fsync(stream.fileno())
            path = dest / (Path(work).name + ".json")
            verify()
            path.hardlink_to(tmp)
    return path


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    try:
        result = export(Path(__file__).resolve().parents[1], args.project, args.version)
    except Exception:
        parser.exit(1, "导出失败，请核对站点私有配置、历史项目、版本及数据库。\n")
    print("已生成站长私有文件 exports/" + result.name)
