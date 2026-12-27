import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from core.projects import SCHEMA
from ops import deploy
from ops.export_version import export, worker


class HistoryTests(unittest.TestCase):
    def test_post_switch_export_includes_last_committed_draft_and_its_own_mapping(self):
        self.addCleanup(os.umask, os.umask(0o077))
        state = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        vault = state / "vault"
        releases = state / "releases"
        review = state / "review-state"
        for p in [vault, releases, review, state / "bindings"]:
            p.mkdir(mode=0o700)
        old, new = "a" * 40, "b" * 40
        repo = "example/site"

        def bind(index, sha):
            (releases / sha).mkdir()
            root = vault / ("wbpack-" + sha[:32])
            root.mkdir(mode=0o700)
            deploy.retention.claim(root)
            fp = str(index) * 64
            receipt = f"{index}-{'c' * 40}-{'d' * 40}.json"
            spec = dict(version=f"v{index}", root=str(root), expected_fingerprint=fp, receipt=receipt)
            proof = dict(
                stage="merged",
                merge_sha=sha,
                created=1,
                merge_started=2,
                merge_confirmed=3,
                pr=index,
                base="c" * 40,
                head="d" * 40,
                repo=repo,
                project="speech",
                uid="123",
                publication=dict(spec=spec, fingerprint=fp),
            )
            (review / receipt).write_text(json.dumps(proof))
            (state / "bindings" / (sha + ".json")).write_text(json.dumps({"speech": spec}))
            return spec

        original = bind(1, old)
        latest = bind(2, new)
        link = state / "current"
        link.symlink_to(releases / old)
        health = self.enterContext(patch("ops.export_version.healthy"))
        proc = self.enterContext(patch("ops.export_version.worker"))
        proc.return_value = ("10", 20, time.time_ns() + 1000_000_000_000)
        (state / "deploy.json").write_text(
            json.dumps(
                dict(
                    port=8080,
                    state=str(state),
                    publisher=True,
                    repo=repo,
                    runtime=str(state),
                    backup_dir=str(state),
                    unit="temporary",
                )
            )
        )
        (state / "review.json").write_text(
            json.dumps(
                dict(
                    repo=repo,
                    state=str(review),
                    publish=dict(vault=str(vault), projects={"speech": {"author": "123"}}),
                )
            )
        )
        with closing(sqlite3.connect(state / "workbench.sqlite3")) as db:
            db.executescript(SCHEMA)
            for name, version in [("speech", "v1"), ("speech", "v2"), ("other", "v1")]:
                db.execute(
                    "INSERT INTO project_versions VALUES (?,?,?,X'01','now')",
                    (name, version, version[-1] * 64),
                )
                db.execute(
                    """INSERT INTO project_answers VALUES (?,?,'one',1,'q','one','annotator',2,
                '{"locked":{"pick":"a"}}','[{"id":"a","source":"x"}]',1,'now')""",
                    (name, version),
                )
            db.commit()
            with self.assertRaises(ValueError):
                export(state, "speech", "v1")
            health.assert_not_called()

            def finishing(*cmd):
                self.assertEqual(cmd, ("systemctl", "--user", "restart", "temporary"))
                self.assertEqual(link.resolve().name, new)
                with self.assertRaises(BlockingIOError):
                    export(state, "speech", "v1")
                db.execute("""INSERT INTO project_answers VALUES ('speech','v1','two',1,'q','two','annotator',1,
                '{"draft":{"pick":"a"}}','[{"id":"a","source":"y"}]',0,'later')""")
                db.commit()

            with (
                patch.object(sys, "argv", ["deploy", "--config", str(state / "deploy.json")]),
                patch.object(deploy, "release_for", return_value=releases / new),
                patch.object(deploy, "rehearse", return_value={"speech": latest}),
                patch.object(deploy.publishing, "check_snapshot", return_value={"speech": latest}),
                patch.object(deploy, "run", side_effect=finishing),
                patch.object(deploy, "snapshot"),
                patch.object(deploy, "healthy"),
                patch("builtins.print"),
            ):
                deploy.main()
        with (state / "deploy.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                export(state, "speech", "v1")
        lock_path = state / "deploy.lock"
        lock_path.unlink()
        other = state / "not-a-lock"
        lock_path.symlink_to(other)
        with self.assertRaises((ValueError, OSError)):
            export(state, "speech", "v1")
        self.assertFalse(other.exists())
        lock_path.unlink()

        def replace_lock(*a, **kw):
            lock_path.rename(other)
            lock_path.touch()

        health.side_effect = replace_lock
        with self.assertRaises(ValueError):
            export(state, "speech", "v1")
        self.assertFalse((state / "exports").exists())
        health.side_effect = RuntimeError
        with self.assertRaises(RuntimeError):
            export(state, "speech", "v1")
        health.side_effect = None
        current = state / "bindings" / (new + ".json")
        saved = current.read_bytes()
        for broken in [
            "{}",
            '{"speech":{}}',
            '{"speech":{"version":"v1","version":"v2"}}',
            '{"speech":{"version":""}}',
        ]:
            current.write_text(broken)
            with self.assertRaises(ValueError):
                export(state, "speech", "v1")
            self.assertFalse((state / "exports").exists())
        current.write_bytes(saved)

        def denied():
            with self.assertRaises((ValueError, OSError)):
                export(state, "speech", "v1")
            self.assertFalse((state / "exports").exists())

        pending = state / "switch-from"
        pending.symlink_to(releases / old)
        denied()
        pending.unlink()
        activation = state / "activated" / current.name
        activation.rename(activation.with_suffix(".backup"))
        denied()
        activation.with_suffix(".backup").rename(activation)
        started = proc.return_value
        proc.return_value = ("10", 20, current.lstat().st_ctime_ns - 1)
        denied()  # Same service SHA, on-disk binding newer than worker
        proc.return_value = started
        first = state / "bindings" / (old + ".json")
        backup = first.with_name("backup.json")
        first.rename(backup)
        denied()
        backup.rename(first)
        duplicate = first.with_name("e" * 40 + ".json")
        (releases / duplicate.stem).mkdir()
        duplicate.write_text(json.dumps({"speech": dict(original, root=latest["root"])}))
        denied()
        duplicate.write_bytes(first.read_bytes())
        receipt = review / original["receipt"]
        data = json.loads(receipt.read_text())
        receipt.write_text(json.dumps(dict(data, stage="dispatched")))
        denied()
        receipt.write_text(json.dumps(data))
        self.assertFalse((state / "exports").exists())
        dbpath = state / "workbench.sqlite3"
        with closing(sqlite3.connect(dbpath)) as conn:
            for v in ("v1", "v2"):
                conn.execute("UPDATE project_versions SET fingerprint='other' WHERE version=?", (v,))
                conn.commit()
                denied()
                conn.execute("UPDATE project_versions SET fingerprint=? WHERE version=?", (v[-1] * 64, v))
                conn.commit()
        another = state / "second.sqlite3"
        saved_db = state / "saved.sqlite3"
        dbpath.rename(saved_db)
        shutil.copy(saved_db, another)
        with closing(sqlite3.connect(another)) as conn:
            conn.execute("UPDATE project_answers SET reviewer='other'")
            conn.commit()
        dbpath.symlink_to(another)
        denied()
        dbpath.unlink()
        saved_db.rename(dbpath)
        # A restart during streaming should discard the private partial file.
        proc.side_effect = [started, started, ("11", 30, started[2])]
        with self.assertRaises(ValueError):
            export(state, "speech", "v1")
        self.assertEqual(list((state / "exports").iterdir()), [])
        proc.side_effect = None
        after = export(state, "speech", "v1")
        self.assertEqual(after.stat().st_mode & 0o777, 0o600)
        health.assert_called_with(8080, new, seconds=5)
        answers = json.loads(after.read_text())["answers"]
        self.assertEqual(
            [(a["done"], a["track_map"][0]["source"]) for a in answers], [(True, "x"), (False, "y")]
        )
        self.assertEqual(answers[1]["state"]["draft"], {"pick": "a"})
        for pair in [("other", "v1"), ("speech", "v2"), ("../speech", "v1")]:
            with self.assertRaises(ValueError):
                export(state, *pair)

    def test_main_worker_identity_and_release(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        release = state / "releases" / ("a" * 40)
        release.mkdir(parents=True)
        (state / "ops").mkdir()
        (state / "deploy.json").write_text("{}")
        (state / "ops/serve.py").write_text(
            "import os,time\nos.chdir('releases/'+'a'*40)\nprint('ready',flush=True)\ntime.sleep(10)\n"
        )
        with subprocess.Popen(
            [sys.executable, "-IB", "ops/serve.py", "deploy.json"],
            cwd=state,
            stdout=subprocess.PIPE,
            text=True,
        ) as child:
            try:
                self.assertEqual(child.stdout.readline().strip(), "ready")
                with patch("ops.export_version.subprocess.check_output", return_value=str(child.pid)):
                    pid, ticks, started = worker("example", release)
                    self.assertEqual(pid, str(child.pid))
                    self.assertGreater(ticks, 0)
                    self.assertLess(started, time.time_ns())
                    with self.assertRaises(ValueError):
                        worker("example", release.parent)
            finally:
                child.terminate()
