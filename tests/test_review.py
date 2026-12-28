"""Offline tests for the operator-installed review timer."""

from contextlib import chdir, redirect_stdout
import io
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
    "user": {"id": 123, "login": "owner"},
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
        self.statuses = []
        self.api = self.enterContext(patch.object(review, "api", side_effect=self.reply))
        self.diff = self.enterContext(
            patch.object(review, "read_patch", return_value=("demo", "new field", "doc"))
        )
        self.codex = self.enterContext(patch.object(review, "codex", return_value=PASS))

    def reply(self, repo, path, method="GET", payload=None):
        self.assertEqual(repo, REPO)
        if method != "GET":
            self.events.append((method, path, payload))
            if payload.get("context") == "workbench-data":
                self.statuses.insert(0, dict(payload, creator={"login": "owner"}))
            return {"merged": True, "sha": "d" * 40} if method == "PUT" else None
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
                    "description": f"2 review(s) passed against {BASE[:12]}",
                    "target_url": url + "1",
                }
            ] + self.statuses
        if "/check-runs?" in path:
            return {
                "check_runs": [
                    {
                        "id": 90,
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
        self.assertEqual(self.codex.call_count, 2)
        self.assertEqual([e[0] for e in self.events], ["POST", "POST", "PUT"])
        self.assertEqual(self.events[2][2], {"sha": HEAD, "merge_method": "squash"})
        self.assertEqual(json.loads(self.state.read_text())["stage"], "merged")

    def test_withdraw_before_issuing_any_proof(self):
        review.run_once(self.cfg)
        record = json.loads(self.state.read_text())
        record["withdraw"] = True
        review.save(self.state, record)
        self.events.clear()
        review.run_once(self.cfg)
        review.run_once(self.cfg)
        self.assertEqual(self.events, [])
        self.assertEqual(json.loads(self.state.read_text())["stage"], "expired")

    def test_withdrawal_rechecks_a_workflow_finishing_after_the_status(self):
        review.run_once(self.cfg)
        record = json.loads(self.state.read_text())
        record.update(data_attempt=True, withdraw=True)
        review.save(self.state, record)

        def in_progress(repo, path, method="GET", payload=None):
            result = self.reply(repo, path, method, payload)
            if path == "/actions/runs/1":
                result.update(status="in_progress", conclusion=None)
            return result

        self.api.side_effect = in_progress
        self.events.clear()
        review.run_once(self.cfg)
        self.assertFalse(self.events)
        self.api.side_effect = self.reply
        review.run_once(self.cfg)
        self.assertEqual([e[2]["context"] for e in self.events], ["workbench-review"])
        self.assertEqual(self.events[0][2]["state"], "failure")

    def test_terminal_cancelled_run_and_late_success_can_be_withdrawn(self):
        review.run_once(self.cfg)
        record = json.loads(self.state.read_text())
        record.update(data_attempt=True, withdraw=True)
        review.save(self.state, record)
        complete = False

        def concurrent(repo, path, method="GET", payload=None):
            nonlocal complete
            result = self.reply(repo, path, method, payload)
            if "/statuses?" in path and not complete:
                result[0]["state"] = "pending"
            if path == "/actions/runs/1":
                complete = True
                result["conclusion"] = "cancelled"
            return result

        self.api.side_effect = concurrent
        self.events.clear()
        review.run_once(self.cfg)
        self.assertEqual(self.events[0][2]["context"], "workbench-review")
        self.assertEqual(self.events[0][2]["state"], "failure")
        self.assertFalse(
            review.run_result(
                REPO,
                "https://github.com/owner/workbench/actions/runs/1",
                "review",
                "workflow_dispatch",
                BASE,
                HEAD,
                BASE,
                12,
            )
        )

    def test_core_requires_two_reviews_and_no_merge(self):
        self.diff.return_value = (None, "new core module", "doc")
        self.cfg["authors"] = {"123": ["*"]}
        review.run_once(self.cfg)
        review.run_once(self.cfg)
        self.assertEqual(self.codex.call_count, 2)
        self.assertIn("secondary", self.events[0][2]["inputs"])
        self.assertEqual(len(self.events), 1)

    def test_other_pr_same_head_is_neither_authorization_nor_veto(self):
        def duplicate(repo, path, method="GET", payload=None):
            if path.startswith("/pulls?"):
                return [dict(PR, number=13, user={"id": 456}, draft=True), PR]
            if path == "/actions/runs/3":
                data = self.reply(repo, "/actions/runs/2")
                data["display_title"] = f"CI PR-13 {BASE}..{HEAD}"
                return data
            data = self.reply(repo, path, method, payload)
            if "/check-runs?" in path:
                run = data["check_runs"][0]
                data["check_runs"].append(
                    dict(run, id=91, details_url=run["details_url"].replace("/2/", "/3/"))
                )
            return data

        self.api.side_effect = duplicate
        review.run_once(self.cfg)
        review.run_once(self.cfg)
        self.assertEqual(self.codex.call_count, 2)
        self.assertEqual(self.events[0][2]["inputs"]["pr"], "12")
        self.assertEqual(
            [e[1] for e in self.events],
            ["/actions/workflows/review.yml/dispatches", f"/statuses/{HEAD}", "/pulls/12/merge"],
        )

    def test_old_green_ci_does_not_override_failed_rerun_with_lower_id(self):
        def rerun(repo, path, method="GET", payload=None):
            if path == "/actions/runs/3":
                return dict(self.reply(repo, "/actions/runs/2"), conclusion="failure")
            data = self.reply(repo, path, method, payload)
            if "/check-runs?" in path:
                run = data["check_runs"][0]
                data["check_runs"].append(
                    dict(
                        run, id=89, details_url=run["details_url"].replace("/2/", "/3/"), conclusion="failure"
                    )
                )
            return data

        self.api.side_effect = rerun
        review.run_once(self.cfg)
        review.run_once(self.cfg)
        self.assertEqual([e[0] for e in self.events], ["POST"])

    def test_unverified_newer_check_blocks_fallback_to_past_success(self):
        def incomplete(repo, path, method="GET", payload=None):
            data = self.reply(repo, path, method, payload)
            if "/check-runs?" in path:
                run = data["check_runs"][0]
                data["check_runs"].append(dict(run, id=91, details_url=None, conclusion=None))
            return data

        self.api.side_effect = incomplete
        review.run_once(self.cfg)
        review.run_once(self.cfg)
        self.assertEqual([e[0] for e in self.events], ["POST"])

    def test_close_during_pagination_defers_missed_pr_until_next_poll(self):
        rows = [dict(PR, number=n, user={"id": 456}) for n in range(100, 200)] + [PR]

        def paged(repo, path, method="GET", payload=None):
            if path.startswith("/pulls?"):
                if path.endswith("page=1"):
                    first = rows[:100]
                    if len(rows) == 101:
                        rows.pop(1)
                    return first
                return rows[100:]
            return self.reply(repo, path, method, payload)

        self.api.side_effect = paged
        review.run_once(self.cfg)
        self.codex.assert_not_called()
        self.assertFalse(self.events)
        review.run_once(self.cfg)
        self.assertEqual(self.codex.call_count, 2)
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

    def test_recover_only_the_unfinished_opinion_with_bounded_attempts(self):
        rejected = dict(PASS, decision="changes", findings=["required"])
        self.codex.side_effect = [rejected, TimeoutError(), TimeoutError(), PASS]
        with patch.object(review.time, "time") as now:
            for tick in (1000, 1601):
                now.return_value = tick
                with self.assertRaises(TimeoutError):
                    review.run_once(self.cfg)
            now.return_value = 2300
            review.run_once(self.cfg)
            now.return_value = 3000
            review.run_once(self.cfg)
        self.assertEqual(self.codex.call_count, 4)
        self.assertEqual(len(self.events), 1)
        self.assertEqual(json.loads(self.events[0][2]["inputs"]["primary"]), rejected)
        self.assertEqual(json.loads(self.state.read_text())["stage"], "dispatched")

    def test_timeout_cap_is_durable(self):
        self.codex.side_effect = TimeoutError()
        with patch.object(review.time, "time") as now:
            for tick in (1000, 1601, 2202):
                now.return_value = tick
                with self.assertRaises(TimeoutError):
                    review.run_once(self.cfg)
            now.return_value = 4000
            review.run_once(self.cfg)
        self.assertEqual(self.codex.call_count, 3)
        self.assertFalse(self.events)

    def test_no_immediate_retry_after_timeout(self):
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
    def test_no_partial_host_context_or_arbitrary_project_paths(self):
        gate = review.gate
        with patch.object(gate, "git", return_value=b"base contract") as git:
            self.assertIn("base contract", gate.review_context(BASE, None))
            git.assert_called_once_with("cat-file", "blob", BASE + ":docs/project-api.md")
            git.reset_mock()
            with self.assertRaises(ValueError):
                gate.review_context(BASE, "../other")
            git.assert_not_called()
            git.side_effect = (b"base contract", b"")
            with self.assertRaisesRegex(ValueError, "Missing review evidence"):
                gate.review_context(BASE, "demo")

    def test_patch_is_data_and_never_checked_out(self):
        self.check_materials("page.js", "throw new Error('must not run')")

    def test_task_only_update_includes_existing_large_script(self):
        self.check_materials("task.json", '{"renderer":"custom","field":"rating","label":"must not run"}')

    def check_materials(self, file, candidate):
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
            for name in review.gate.HOST_FILES:
                src = d / name
                src.parent.mkdir(parents=True, exist_ok=True)
                src.write_text("trusted:" + name)
            (d / "docs/project-api.md").write_text("public interface")
            (d / "static/projects.js").write_text(" " * 25000 + "end of host implementation")
            demo = d / "evaluations/demo"
            demo.mkdir(parents=True)
            (demo / "task.json").write_text('{"renderer":"custom"}')
            script = " " * 100_000 + "workbench.saveDraft({score: 1})"
            if file == "task.json":
                (demo / "page.js").write_text(script)
            (demo / "page.html").write_text("old markup")
            (demo / "style.css").write_bytes(b"z" * (review.gate.BASE_PAGE_LIMIT + 1))
            (demo / "ignore").write_text("unrelated content")
            other = d / "evaluations/other"
            other.mkdir()
            (other / "task.json").write_text("another project")
            git("add", ".")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            git("switch", "-qc", "topic")
            page = demo / file
            page.write_text(candidate)
            git("add", f"evaluations/demo/{file}")
            git("commit", "-qm", "feature")
            head = git("rev-parse", "HEAD")
            git("update-ref", "refs/pull/12/head", head)
            git("switch", "-q", "main")
            (d / "docs/project-api.md").write_text("wrong working tree")
            (d / "static/projects.js").write_text("wrong working tree")
            git("remote", "add", "origin", d.as_uri())
            actual = review.gate.git

            def local(*args):
                if args[:2] == ("remote", "add"):
                    return actual("remote", "add", "origin", d.as_uri())
                return actual(*args)

            with patch.object(review.gate, "git", side_effect=local):
                slug, diff, contract = review.read_patch(REPO, 12, base, head)
                self.assertEqual(slug, "demo")
                self.assertIn("must not run", diff)
            for lens in review.gate.LENSES:
                local_prompt = review.gate.review_input(12, base, head, lens, slug, diff, contract)
                output = io.StringIO()
                with chdir(d), redirect_stdout(output):
                    review.gate.prompt(12, base, head, lens)
                self.assertEqual(output.getvalue(), local_prompt + "\n")
                for evidence in (
                    "public interface",
                    "end of host implementation",
                    "trusted:core/projects.py",
                    "trusted:static/sandbox.js",
                    "trusted:static/frame-bridge.js",
                    "trusted:core/contract.py",
                    "trusted:docs/custom-page.md",
                ):
                    self.assertIn(evidence, local_prompt)
                for unrelated in ("unrelated content", "another project", "wrong working tree"):
                    self.assertNotIn(unrelated, local_prompt)
                before = json.loads(
                    next(line for line in local_prompt.splitlines() if line.startswith('{"base_project":'))
                )
                self.assertEqual(
                    before["base_project"],
                    {
                        "evaluations/demo/task.json": '{"renderer":"custom"}',
                        **({"evaluations/demo/page.js": script} if file == "task.json" else {}),
                        "evaluations/demo/page.html": "old markup",
                    },
                )
                self.assertEqual(before["omitted_base_files"], ["evaluations/demo/style.css"])
                self.assertEqual(json.loads(local_prompt.splitlines()[-1]), {"patch": diff})
            if file == "task.json":
                self.assertEqual(page.read_text(), '{"renderer":"custom"}')
            else:
                self.assertFalse(page.exists())
