from contextlib import closing
import os
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import fcntl

from core.projects import SCHEMA
from ops import deploy
import sys
from ops.export_version import export


class HistoryTests(unittest.TestCase):
    def test_post_switch_export_includes_last_committed_draft_and_its_own_mapping(self):
        self.addCleanup(os.umask, os.umask(0o077))
        state = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        vault = state / "vault"
        root = vault / ("wbpack-" + "b" * 32)
        for p in [vault, root, state / "bindings"]:
            p.mkdir(mode=0o700)
        old, new = "a" * 40, "b" * 40
        for release in [old, new]:
            (state / release).mkdir()
        link = state / "current"
        link.symlink_to(old)
        health = self.enterContext(patch("ops.export_version.healthy"))
        for file, value in (
            (
                "deploy",
                dict(
                    port=8080,
                    state=str(state),
                    publisher=True,
                    runtime=str(state),
                    backup_dir=str(state),
                    unit="temporary",
                ),
            ),
            (
                "bindings/" + ("e" * 40),
                {"speech": dict(version="v1", root=str(vault / ("wbpack-" + "d" * 32)))},
            ),
            ("review", dict(publish=dict(vault=str(vault), projects={"speech": {}}))),
            ("bindings/" + new, {"speech": dict(version="v2", root=str(vault / ("wbpack-" + "a" * 32)))}),
            ("bindings/" + old, {"speech": dict(version="v1", root=str(root))}),
        ):
            (state / (file + ".json")).write_text(json.dumps(value))
        with closing(sqlite3.connect(state / "workbench.sqlite3")) as db:
            db.executescript(SCHEMA)
            for name, version in [("speech", "v1"), ("speech", "v2"), ("other", "v1")]:
                db.execute("INSERT INTO project_versions VALUES (?,?,'fp',X'01','now')", (name, version))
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
                patch.object(deploy, "release_for", return_value=state / new),
                patch.object(deploy, "rehearse"),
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
