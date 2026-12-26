from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from core.projects import SCHEMA
from ops.export_version import export


class HistoryTests(unittest.TestCase):
    def test_post_switch_export_includes_last_committed_draft_and_its_own_mapping(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        vault = state / "vault"
        root = vault / ("wbpack-" + "b" * 32)
        for p in [vault, root, state / "bindings"]:
            p.mkdir(mode=0o700)
        for file, value in (
            ("deploy", dict(state=str(state), publisher=True, runtime=str(state))),
            ("review", dict(publish=dict(vault=str(vault), projects={"speech": {}}))),
            ("bindings/old", {"speech": dict(version="v1", root=str(root))}),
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
            before = export(state, "speech", "v1")
            db.execute("""INSERT INTO project_answers VALUES ('speech','v1','two',1,'q','two','annotator',1,
                '{"draft":{"pick":"a"}}','[{"id":"a","source":"y"}]',0,'later')""")
            db.commit()
        after = export(state, "speech", "v1")
        self.assertEqual(after.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(json.loads(before.read_text())["answers"]), 1)
        answers = json.loads(after.read_text())["answers"]
        self.assertEqual(
            [(a["done"], a["track_map"][0]["source"]) for a in answers], [(True, "x"), (False, "y")]
        )
        self.assertEqual(answers[1]["state"]["draft"], {"pick": "a"})
        for pair in [("other", "v1"), ("speech", "v2"), ("../speech", "v1")]:
            with self.assertRaises(ValueError):
                export(state, *pair)
