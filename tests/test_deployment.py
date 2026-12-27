"""Deployment contracts, never touch a running unit or real Git remote."""

from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from ops import deploy


class DeploymentTests(unittest.TestCase):
    def test_automatic_scope(self):
        self.assertTrue(deploy.automatic("A\tevaluations/ab/task.json\nM\tdocs/guide.md"))
        for modification in (
            "M\tserver.py",
            "D\tevaluations/ab/page.js",
            "M\t.github/workflows/ci.yml",
            "M\tcore/contract.py",
            "A\tevaluations/../page.js",
            "",
        ):
            self.assertFalse(deploy.automatic(modification))

    def test_interrupted_switch_restores_previous_even_if_first_restart_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            old, new = state / "old", state / "new"
            old.mkdir()
            new.mkdir()
            deploy.switch(state / "switch-from", old)
            deploy.switch(state / "current", new)
            cfg = dict(state=folder, unit="unused", port=1)
            with (
                patch.object(deploy, "run", side_effect=[OSError("offline"), ""]) as run,
                patch.object(deploy, "healthy") as healthy,
            ):
                with self.assertRaises(OSError):
                    deploy.restore_interrupted(cfg)
                self.assertEqual((state / "current").resolve(), old)
                self.assertTrue((state / "switch-from").exists())
                deploy.restore_interrupted(cfg)
                deploy.restore_interrupted(cfg)
                self.assertEqual(run.call_count, 2)
                healthy.assert_called_once_with(1, old.name)
                self.assertFalse((state / "switch-from").exists())

    def test_live_backup_and_failed_switch(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            old, new = root / "old", root / "new"
            old.mkdir()
            new.mkdir()
            deploy.switch(root / "current", old)
            cfg = dict(runtime=folder, backup_dir=folder, state=folder, unit="unused", port=1)
            database = sqlite3.connect(root / "workbench.sqlite3")
            try:
                database.execute("pragma journal_mode=WAL")
                for table in ["tasks", "reviews", "task_items", "assets"]:
                    database.execute(f"CREATE TABLE {table}(id)")
                database.execute("INSERT INTO reviews VALUES('before')")
                database.commit()

                def health(port, version):
                    if version == "new":
                        database.execute("INSERT INTO reviews VALUES('during')")
                        database.commit()
                        raise RuntimeError("test failure")

                with patch.object(deploy, "healthy", side_effect=health), patch.object(deploy, "run") as run:
                    with self.assertRaisesRegex(RuntimeError, "test failure"):
                        deploy.deploy(cfg, new)
                    self.assertEqual(run.call_count, 2)
                self.assertTrue((root / "paused").exists())
                self.assertEqual((root / "current").resolve(), old)
                self.assertEqual(deploy.counts(database)["reviews"], 2)
                backup = next(p for p in root.glob("*.sqlite3") if p.name != "workbench.sqlite3")
                saved = sqlite3.connect(backup)
                try:
                    self.assertEqual(deploy.counts(saved)["reviews"], 1)
                finally:
                    saved.close()
            finally:
                database.close()
