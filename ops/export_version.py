"""Site operator only. Export a frozen generic study after it has been replaced.

Read the live database *after* the previous worker has stopped. Only fully
committed rows can be recovered. No HTTP route or collaborator grant is added.
"""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ops.deploy import healthy
from ops.retention import config as read_config
from ops.retention import locked, directory, PACK, records, require


def export(state, project, version):
    state = directory(state)
    require(re.fullmatch("[a-z0-9][a-z0-9_-]{0,79}", project))
    require(re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", version))
    # All deployments and rollbacks hold this lock through service restart.
    # Verify the listening worker agrees with the active binding before reading.
    lock_path = state / "deploy.lock"
    with locked(lock_path) as fd:
        config = read_config(state / "deploy.json")

        def verify():
            require(os.path.samestat(os.fstat(fd), lock_path.lstat()) and os.fstat(fd).st_nlink == 1)
            require((state / "current").resolve(strict=True).name == live)
            require(read_config(binding) == active)

        live = (state / "current").resolve(strict=True).name
        require(re.fullmatch("[0-9a-f]{40}", live))
        binding = state / "bindings" / (live + ".json")
        active = read_config(binding)
        spec = active.get(project)
        require(isinstance(spec, dict) and isinstance(spec.get("version"), str))
        require(
            re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", spec["version"]) and spec["version"] != version
        )
        healthy(config["port"], live, seconds=5)
        verify()
        return _write(state, config, project, version, verify, spec)


def _write(state, config, project, version, verify, spec):
    policy = read_config(state / "review.json")["publish"]
    require(config["publisher"] is True and Path(config["state"]) == state)
    require(project in policy["projects"])
    vault = directory(policy["vault"])
    live_root = Path(spec["root"])
    require(live_root.parent == vault and PACK.fullmatch(live_root.name))
    roots = {
        Path(data[project]["root"])
        for _, _, data in records(state / "bindings")
        if project in data and data[project]["version"] == version
    }
    # Historical files can have moved within the vault. The original immutable
    # project/version pair in SQLite, not a directory, identifies the answer rows.
    require(roots and all(root.parent == vault and PACK.fullmatch(root.name) for root in roots))
    db = Path(config["runtime"]) / "workbench.sqlite3"
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        require(
            conn.execute(
                "SELECT 1 FROM project_versions WHERE project=? AND version=?", (project, spec["version"])
            ).fetchone()
        )
        args = project, version
        require(conn.execute("SELECT 1 FROM project_versions WHERE project=? AND version=?", args).fetchone())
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
