"""Exercise the PR policy without GitHub credentials, real answer data or Codex calls."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from audit import gate

BASE, HEAD = "a" * 40, "b" * 40
REPO = "owner/workbench"
PASS = {"base": BASE, "head": HEAD, "decision": "pass", "findings": []}
PR = {
    "number": 12,
    "user": {"login": "contributor"},
    "state": "open",
    "draft": False,
    "base": {"ref": "main", "repo": {"full_name": REPO}, "sha": BASE},
    "head": {"sha": HEAD},
}


class ReviewGateTests(unittest.TestCase):
    def test_only_ordinary_single_project_files_qualify_for_data_review(self):
        def record(name, new="100644", change="A"):
            return f":000000 {new} 00 ff {change}\0{name}\0".encode()

        page = record("evaluations/comparison/page.js")
        self.assertEqual(gate.single_project(page + record("evaluations/comparison/task.json")), "comparison")
        for other in (
            record("evaluations/other/page.js"),
            record(".github/workflows/ci.yml"),
            record("evaluations/comparison/page.html", "120000"),
            record("evaluations/comparison/task.json", "000000", "D"),
            record("evaluations/comparison/hide\npage.js"),
            record("audit/gate.py"),
        ):
            with self.subTest(path=other):
                self.assertIsNone(gate.single_project(page + other))
        with self.assertRaises(ValueError):
            gate.single_project(b"")

    def test_deletion_is_manual_single_study_rollback_only(self):
        deleted = b":100644 000000 aa bb D\0evaluations/demo/page.js\0"
        self.assertTrue(gate.rollback_only(deleted))
        self.assertIsNone(gate.single_project(deleted))
        for extra in (
            deleted.replace(b"demo", b"other"),
            deleted.replace(b" D", b" M"),
            deleted.replace(b"page.js", b"data"),
        ):
            self.assertFalse(gate.rollback_only(deleted + extra))
        self.states = []
        good = json.dumps(PASS)
        self.simulate("local", 2, good, good, raw=deleted)
        self.assertEqual(self.states[-1], (HEAD, "success"))
        with self.assertRaises(ValueError):
            self.simulate("local", 2, good, good, raw=deleted, who="contributor")
        self.assertEqual(self.states[-1], (HEAD, "failure"))

    def test_external_pr_cannot_spend_key(self):
        for event_name in ("pull_request_target", "pull_request", "push"):
            with self.subTest(event=event_name), self.assertRaises(ValueError):
                gate.mode_for(event_name, {"pull_request": PR}, "owner", "owner", True)
        hosted = {"inputs": {"mode": "codex"}}
        with self.assertRaises(ValueError):
            gate.mode_for("workflow_dispatch", hosted, "owner", "owner", False)
        self.assertEqual(gate.mode_for("workflow_dispatch", hosted, "owner", "owner", True), "codex")
        dispatch = {"inputs": {"mode": "local"}}
        with self.assertRaises(ValueError):
            gate.mode_for("workflow_dispatch", dispatch, "contributor", "owner", True)
        self.assertEqual(
            gate.mode_for("workflow_dispatch", dispatch, "owner", "owner", False),
            "local",
        )

    def test_live_pr_and_revision_guards(self):
        gate.validate_refs("12", BASE, HEAD)
        gate.check_pr(PR, REPO, BASE, HEAD)
        for pr in (
            dict(PR, draft=True),
            dict(PR, state="closed"),
            dict(PR, base=dict(PR["base"], ref="elsewhere")),
            dict(PR, head={"sha": "c" * 40}),
        ):
            with self.assertRaises(ValueError):
                gate.check_pr(pr, REPO, BASE, HEAD)
        for number, base, head in (
            ("0", BASE, HEAD),
            ("1\n", BASE, HEAD),
            ("1", HEAD, HEAD),
            (1, BASE, "HEAD"),
            ("--", BASE, HEAD),
        ):
            with self.assertRaises(ValueError):
                gate.validate_refs(number, base, head)

    def test_denies_malformed_or_stale_report(self):
        for obj in (
            None,
            {},
            dict(PASS, head="c" * 40),
            dict(PASS, base="d" * 40),
            dict(PASS, extra="x"),
            dict(PASS, findings=["unresolved"]),
            dict(PASS, findings=""),
            dict(PASS, decision="unknown"),
            dict(PASS, decision="changes"),
        ):
            with self.subTest(case=obj), self.assertRaises(ValueError):
                gate.report(json.dumps(obj), BASE, HEAD)
        self.assertEqual(gate.report(json.dumps(PASS), BASE, HEAD), PASS)

    def simulate(self, mode, rounds, primary, secondary=None, *, hosted=False, raw=b"", who="owner"):
        inputs = {
            "mode": mode,
            "pr": "12",
            "head": HEAD,
            "base": BASE,
            "primary": primary,
            "secondary": secondary,
        }
        with tempfile.TemporaryDirectory() as directory:
            event = Path(directory) / "event.json"
            summary = Path(directory) / "summary.md"
            event.write_text(json.dumps({"inputs": inputs}), encoding="utf-8")
            env = {
                "GITHUB_REPOSITORY": REPO,
                "GITHUB_REPOSITORY_OWNER": "owner",
                "GITHUB_SHA": BASE,
                "GITHUB_REF": "refs/heads/main",
                "GITHUB_ACTOR": "owner",
                "GITHUB_EVENT_NAME": "workflow_dispatch",
                "GITHUB_EVENT_PATH": str(event),
                "GITHUB_STEP_SUMMARY": str(summary),
                "ENABLED": "true",
                "ROUNDS": str(rounds),
                "FIRST_JOB": "success",
                "SECOND_JOB": "success" if secondary else "skipped",
                "FIRST": primary,
                "SECOND": secondary or "",
            }
            with (
                patch.dict(os.environ, env),
                patch.object(gate, "api", return_value=dict(PR, user={"login": who})),
                patch.object(gate, "git", return_value=raw),
                patch.object(gate, "patch", return_value=("task" if rounds == 1 else None, "test")),
                patch.object(
                    gate,
                    "status",
                    side_effect=lambda head, state, _: self.states.append((head, state)),
                ),
            ):
                gate.actions("finish" if hosted else "plan")

    def test_local_and_hosted_require_fresh_independent_results(self):
        good = json.dumps(PASS)
        for hosted, mode in ((True, "codex"), (False, "local")):
            self.states = []
            with self.assertRaises(ValueError):
                self.simulate(mode, 1, good, hosted=hosted)
            self.assertNotIn((HEAD, "success"), self.states)
            self.simulate(mode, 2, good, good, hosted=hosted)
            self.assertEqual(self.states[-1], (HEAD, "success"))
            for second in (None, "", json.dumps(dict(PASS, head="e" * 40)), "bogus"):
                self.states = []
                with self.assertRaises(ValueError):
                    self.simulate(mode, 2, good, second, hosted=hosted)
                self.assertEqual(self.states[-1], (HEAD, "error"))
            for decision in ("changes", "policy"):
                self.states = []
                with self.assertRaises(ValueError):
                    self.simulate(
                        mode,
                        2,
                        good,
                        json.dumps(dict(PASS, decision=decision, findings=["fix"])),
                        hosted=hosted,
                    )
                self.assertEqual(self.states[-1], (HEAD, "failure"))

    def test_unapproved_public_event_rejected_before_github_or_git(self):
        with tempfile.TemporaryDirectory() as directory:
            event = Path(directory) / "event.json"
            event.write_text(json.dumps({"pull_request": PR}), encoding="utf-8")
            env = {
                "GITHUB_REPOSITORY": REPO,
                "GITHUB_REPOSITORY_OWNER": "owner",
                "GITHUB_SHA": BASE,
                "GITHUB_REF": "refs/heads/main",
                "GITHUB_ACTOR": "contributor",
                "GITHUB_EVENT_NAME": "pull_request_target",
                "GITHUB_EVENT_PATH": str(event),
                "ENABLED": "true",
            }
            with (
                patch.dict(os.environ, env),
                patch.object(gate, "api", return_value=PR),
                patch.object(gate, "patch") as fetch,
                patch.object(gate, "status") as status,
            ):
                with self.assertRaisesRegex(ValueError, "Unsupported trigger"):
                    gate.actions("plan")
                fetch.assert_not_called()
                status.assert_not_called()
