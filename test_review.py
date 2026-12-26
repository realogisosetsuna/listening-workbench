"""Offline tests for the operator-installed review timer."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ops import review

BASE, HEAD = "a" * 40, "b" * 40
REPO = "owner/workbench"
PR = {
    "number": 12,
    "state": "open",
    "draft": False,
    "user": {"id": 123},
    "base": {"sha": BASE, "ref": "main", "repo": {"full_name": REPO}},
    "head": {"sha": HEAD},
    "mergeable": True,
    "mergeable_state": "clean",
}
PASS = {"base": BASE, "head": HEAD, "decision": "pass", "findings": []}


class LocalReviewTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = root / "review.json"
        self.config.write_text(
            json.dumps(
                {"repo": REPO, "authors": {"123": ["demo"]}, "state": str(root / "state"), "auto_merge": True}
            )
        )
        self.cfg = review.configuration(self.config)
        self.state = self.cfg["state"] / f"12-{BASE}-{HEAD}.json"
        self.events = []
        self.api = self.enterContext(patch.object(review, "api", side_effect=self.reply))
        self.diff = self.enterContext(
            patch.object(review, "read_patch", return_value=("demo", "new field", "doc"))
        )
        self.codex = self.enterContext(patch.object(review, "codex", return_value=PASS))

    def reply(self, repo, path, method="GET", payload=None):
        self.assertEqual(repo, REPO)
        if method != "GET":
            self.events.append((method, path, payload))
            return {"merged": True} if method == "PUT" else None
        if path.startswith("/pulls?"):
            return [PR]
        if path == "/pulls/12":
            return PR
        if path == "/branches/main/protection":
            return {
                "enforce_admins": {"enabled": True},
                "required_status_checks": {"contexts": ["workbench-ci", "workbench-review"], "strict": True},
            }
        url = "https://github.com/" + repo + "/actions/runs/"
        if "/statuses?" in path:
            return [
                {
                    "context": "workbench-review",
                    "state": "success",
                    "creator": {"login": "github-actions[bot]"},
                    "description": f"1 review(s) passed against {BASE[:12]}",
                    "target_url": url + "1",
                }
            ]
        if "/check-runs?" in path:
            return {
                "check_runs": [
                    {
                        "name": "workbench-ci",
                        "app": {"slug": "github-actions"},
                        "head_sha": HEAD,
                        "conclusion": "success",
                        "details_url": url + "2/job/3",
                    }
                ]
            }
        if path.startswith("/actions/runs/"):
            ci = path.endswith("/2")
            return {
                "event": "pull_request" if ci else "workflow_dispatch",
                "actor": {"login": "owner"},
                "head_sha": HEAD if ci else BASE,
                "path": ".github/workflows/" + ("ci" if ci else "review") + ".yml",
                "display_title": ("CI" if ci else "Review") + f" PR-12 {BASE}..{HEAD}",
                "status": "completed",
                "conclusion": "success",
            }
        self.fail(path)

    def test_no_unauthorized_spend(self):
        review.run_once(dict(self.cfg, authors={"99": ["*"]}))
        self.diff.assert_not_called()
        review.run_once(dict(self.cfg, authors={"123": ["other"]}))
        self.codex.assert_not_called()
        self.assertEqual(self.events, [])

    def test_only_verified_same_project_can_merge_next_tick(self):
        review.run_once(self.cfg)
        self.assertEqual([e[0] for e in self.events], ["POST"])
        review.run_once(self.cfg)
        review.run_once(self.cfg)
        self.codex.assert_called_once()
        self.assertEqual([e[0] for e in self.events], ["POST", "PUT"])
        self.assertEqual(self.events[1][2], {"sha": HEAD, "merge_method": "squash"})
        self.assertEqual(json.loads(self.state.read_text())["stage"], "merged")

    def test_core_requires_two_reviews_and_no_merge(self):
        self.diff.return_value = (None, "new core module", "doc")
        self.cfg["authors"] = {"123": ["*"]}
        review.run_once(self.cfg)
        review.run_once(self.cfg)
        self.assertEqual(self.codex.call_count, 2)
        self.assertIn("secondary", self.events[0][2]["inputs"])
        self.assertEqual(len(self.events), 1)

    def test_duplicate_heads_block_review_and_merge_without_replacing_approval(self):
        def duplicate(repo, path, method="GET", payload=None):
            if path.startswith("/pulls?"):
                return [PR, dict(PR, number=13, user={"id": 456})]
            return self.reply(repo, path, method, payload)

        self.api.side_effect = duplicate
        review.run_once(self.cfg)
        self.assertFalse(self.events)
        self.assertFalse(self.state.exists())
        self.api.side_effect = self.reply
        review.run_once(self.cfg)
        self.assertEqual([e[0] for e in self.events], ["POST"])
        self.api.side_effect = duplicate
        review.run_once(self.cfg)
        review.try_merge(self.cfg, PR, self.state, json.loads(self.state.read_text()))
        self.assertEqual([e[0] for e in self.events], ["POST"])
        self.api.side_effect = self.reply
        review.run_once(self.cfg)
        self.assertEqual([e[0] for e in self.events], ["POST", "PUT"])

    def test_100_prs_and_duplicate_on_second_page(self):
        page_one = [PR] + [
            dict(PR, number=n, user={"id": 456}, head={"sha": str(n)}) for n in range(100, 199)
        ]
        page_two = [dict(PR, number=555, user={"id": 456})]

        def paged(repo, path, method="GET", payload=None):
            if path.startswith("/pulls?"):
                return page_one if path.endswith("page=1") else page_two
            return self.reply(repo, path, method, payload)

        self.api.side_effect = paged
        review.run_once(self.cfg)
        self.codex.assert_not_called()
        page_two.clear()
        review.run_once(self.cfg)
        self.codex.assert_called_once()
        self.assertEqual([e[0] for e in self.events], ["POST"])
        page_two.append(dict(PR, number=555, user={"id": 456}))
        review.run_once(self.cfg)
        self.assertEqual([e[0] for e in self.events], ["POST"])

    def test_duplicate_during_review_preserves_reports_without_rebilling(self):
        with patch.object(review, "unambiguous", return_value=False):
            review.run_once(self.cfg)
        self.assertEqual(json.loads(self.state.read_text())["stage"], "ready")
        self.assertFalse(self.events)
        review.run_once(self.cfg)
        self.codex.assert_called_once()
        self.assertEqual([e[0] for e in self.events], ["POST"])

    def test_same_sha_on_other_pr_cannot_merge(self):
        def wrong_pr(repo, path, method="GET", payload=None):
            data = self.reply(repo, path, method, payload)
            if path == "/actions/runs/1":
                data["display_title"] = f"Review PR-13 {BASE}..{HEAD}"
            return data

        self.api.side_effect = wrong_pr
        review.run_once(self.cfg)
        review.run_once(self.cfg)
        self.assertEqual([e[0] for e in self.events], ["POST"])

    def test_no_retry_after_timeout(self):
        self.codex.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            review.run_once(self.cfg)
        review.run_once(self.cfg)
        self.codex.assert_called_once()
        self.assertEqual(self.events, [])

    def test_stale_checks_cannot_merge(self):
        def stale(repo, path, method="GET", payload=None):
            answer = self.reply(repo, path, method, payload)
            if path == "/actions/runs/2":
                answer["display_title"] = "CI from another base"
            return answer

        self.api.side_effect = stale
        review.run_once(self.cfg)
        review.run_once(self.cfg)
        self.assertEqual([e[0] for e in self.events], ["POST"])

    def test_default_disabled_and_non_boolean_rejected(self):
        cfg = json.loads(self.config.read_text())
        cfg.pop("auto_merge")
        self.config.write_text(json.dumps(cfg))
        self.assertFalse(review.configuration(self.config)["auto_merge"])
        self.config.write_text(json.dumps(dict(cfg, auto_merge="false")))
        with self.assertRaises(ValueError):
            review.configuration(self.config)

    def test_model_starts_in_empty_directory_without_git_auth(self):
        def fake(cmd, *, cwd, env, input, **opts):
            self.assertEqual(list(Path(cwd).iterdir()), [])
            self.assertNotIn("GITHUB_TOKEN", env)
            self.assertNotIn(input, cmd)
            self.assertIn("read-only", cmd)
            self.assertIn("shell_tool", cmd)
            Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(PASS))

        with patch.dict(os.environ, {"GITHUB_TOKEN": "mock"}), patch("subprocess.run", side_effect=fake):
            self.assertEqual(REAL_CODEX("inert patch", BASE, HEAD), PASS)


REAL_CODEX = review.codex


class LocalFetchTests(unittest.TestCase):
    def test_patch_is_data_and_never_checked_out(self):
        with tempfile.TemporaryDirectory() as root:
            d = Path(root)

            def git(*args):
                return subprocess.check_output(
                    [
                        "git",
                        "-c",
                        "core.hooksPath=/dev/null",
                        "-c",
                        "commit.gpgSign=false",
                        "-c",
                        "user.name=test",
                        "-c",
                        "user.email=test@example.invalid",
                        *args,
                    ],
                    cwd=d,
                    text=True,
                ).strip()

            git("init", "--quiet", "--initial-branch=main")
            (d / "docs").mkdir()
            (d / "docs/project-api.md").write_text("public interface")
            git("add", "docs/project-api.md")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            git("switch", "-qc", "topic")
            page = d / "evaluations/demo/page.js"
            page.parent.mkdir(parents=True)
            page.write_text("throw new Error('must not run')")
            git("add", "evaluations/demo/page.js")
            git("commit", "-qm", "feature")
            head = git("rev-parse", "HEAD")
            git("update-ref", "refs/pull/12/head", head)
            actual = review.gate.git

            def local(*args):
                if args[:2] == ("remote", "add"):
                    return actual("remote", "add", "origin", d.as_uri())
                return actual(*args)

            with patch.object(review.gate, "git", side_effect=local):
                slug, diff, contract = review.read_patch(REPO, 12, base, head)
                self.assertEqual((slug, contract), ("demo", "public interface"))
                self.assertIn("must not run", diff)
