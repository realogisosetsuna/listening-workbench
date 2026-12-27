"""The private publication step participates in the existing offline review fixture."""

from contextlib import chdir, nullcontext
from datetime import datetime, timezone
import fcntl
import json
import os
import sys
import unittest
from unittest.mock import patch

from ops import review
from tests import test_review as fixture


class ReviewIntakeTests(unittest.TestCase):
    def setUp(self):
        self.local = fixture.LocalReviewTests()
        self.addCleanup(self.local.doCleanups)
        self.local.setUp()
        self.rule = {"author": "123", "inbox": "/private/example"}
        self.proof = {"rule": self.rule, "tree": "e" * 40, "spec": {"receipt": self.local.state.name}}
        self.cfg = dict(self.local.cfg, publish={"projects": {"demo": self.rule}})
        base = self.cfg["state"].parent / fixture.BASE
        base.mkdir()
        self.current = self.cfg["state"].parent / "current"
        self.current.symlink_to(base)
        self.recheck = self.enterContext(patch.object(review.publishing, "recheck"))
        self.authorized = self.enterContext(
            patch.object(review.publishing, "authorized", return_value=self.rule)
        )
        self.prepare = self.enterContext(patch.object(review.publishing, "prepare", return_value=self.proof))
        self.mergeable = "clean"
        self.ci_success = True
        self.data = []
        self.reviews = 2
        self.local.api.side_effect = self.reply
        review.run_once(self.cfg)
        self.dispatch = self.local.events.pop()[2]["inputs"]

    def reply(self, repo, path, method="GET", payload=None):
        response = self.local.reply(repo, path, method, payload)
        if method == "POST" and payload.get("context") == "workbench-data":
            self.data.insert(0, dict(payload, creator={"login": "owner"}))
        if "/statuses?" in path:
            response[1:] = self.data
            if any(
                body.get("context") == "workbench-review" and body["state"] == "failure"
                for _, _, body in self.local.events
            ):
                response[0].update(state="failure", creator={"login": "owner"})
            response[0]["description"] = f"{self.reviews} review(s) passed against {fixture.BASE[:12]}"
        if path == "/pulls/12":
            return dict(response, mergeable_state=self.mergeable)
        if path == "/actions/runs/2" and not self.ci_success:
            return dict(response, conclusion="failure")
        if method == "PUT":
            record = self.record()
            self.assertEqual(record["stage"], "merge-in-flight")
            if record["data_mode"] == "frozen":
                self.assertEqual(record["publication"], self.proof)
            else:
                self.assertNotIn("publication", record)
            return dict(response, sha="d" * 40)
        return response

    def record(self):
        return json.loads(self.local.state.read_text())

    def signals(self):
        return [
            body["state"] if method == "POST" and body.get("context") == "workbench-data" else method
            for method, _, body in self.local.events
        ]

    def test_cannot_request_private_data_without_auto_merge(self):
        self.local.state.unlink()
        with self.assertRaisesRegex(ValueError, "automatic merge"):
            review.run_once(dict(self.cfg, auto_merge=False))
        self.assertEqual(self.record()["stage"], "error")
        self.prepare.assert_not_called()

    def test_two_independent_prompts_and_two_matching_reports(self):
        first, second = [call.args[0] for call in self.local.codex.call_args_list]
        self.assertIn(review.gate.LENSES["primary"], first)
        self.assertIn(review.gate.LENSES["secondary"], second)
        self.assertIn("required_reviews=2", first)
        self.assertIn("required_reviews=2", second)
        self.assertNotIn(self.dispatch["primary"], second)
        for name in ("primary", "secondary"):
            self.assertEqual(json.loads(self.dispatch[name]), fixture.PASS)
        self.assertEqual(self.record()["reports"], [fixture.PASS, fixture.PASS])
        self.reviews = 1
        review.run_once(self.cfg)
        self.prepare.assert_not_called()
        self.reviews = 2
        review.run_once(self.cfg)
        self.assertEqual(self.signals(), ["success", "PUT"])

    def test_local_actions_plan_reports_for_single_page_reach_both_merge_checks(self):
        # Real local git objects and a pull ref. Only the network and the two
        # model responses are simulated across the review -> Actions boundary.
        root = self.cfg["state"].parent
        repo = root / "repo"
        repo.mkdir()
        self.enterContext(chdir(repo))
        git = review.gate.git
        git("init", "--quiet", "--initial-branch=main")
        git("remote", "add", "origin", ".")
        commit = (
            "-c",
            "user.name=Demo",
            "-c",
            "user.email=demo@example.invalid",
            "-c",
            "commit.gpgSign=false",
            "commit",
            "--quiet",
        )
        git(*commit, "--allow-empty", "-m", "Base")
        base = git("rev-parse", "HEAD").decode().strip()
        page = repo / "evaluations/demo/task.json"
        page.parent.mkdir(parents=True)
        page.write_text('{"title":"Demo"}')
        git("add", "evaluations/demo/task.json")
        git(*commit, "-m", "Page")
        head = git("rev-parse", "HEAD").decode().strip()
        git("update-ref", "refs/pull/12/head", head)
        git("switch", "--quiet", "--detach", base)
        project, diff = review.gate.patch("12", base, head)
        self.assertEqual(project, "demo")
        pr = dict(
            fixture.PR,
            user={"id": 123, "login": "colleague"},
            base=dict(fixture.PR["base"], sha=base),
            head={"sha": head},
        )
        self.enterContext(patch.multiple(fixture, BASE=base, HEAD=head, PR=pr))
        self.current.unlink()
        (root / base).mkdir()
        self.current.symlink_to(root / base)
        self.local.state = self.cfg["state"] / f"12-{base}-{head}.json"
        self.local.diff.return_value = (project, diff, "doc")
        passing = dict(fixture.PASS, base=base, head=head)
        self.local.codex.return_value = passing
        review.run_once(self.cfg)
        dispatch = self.local.events.pop()[2]["inputs"]

        event = root / "event.json"
        self.enterContext(
            patch.dict(
                os.environ,
                GITHUB_EVENT_NAME="workflow_dispatch",
                GITHUB_EVENT_PATH=str(event),
                GITHUB_REPOSITORY=fixture.REPO,
                GITHUB_REPOSITORY_OWNER="owner",
                GITHUB_ACTOR="owner",
                GITHUB_RUN_ID="1",
                GITHUB_SHA=base,
                GITHUB_REF="refs/heads/main",
                GITHUB_STEP_SUMMARY=str(root / "summary.md"),
            )
        )
        statuses = []

        signals = self.data

        def actions_api(path, data=None):
            if "/statuses?" in path:
                return signals
            if path == "/pulls/12":
                return pr
            self.assertEqual(path, f"/statuses/{head}")
            self.assertEqual(data["context"], "workbench-review")
            statuses.append(dict(data, creator={"login": "github-actions[bot]"}))

        def node_api(repo, path, method="GET", payload=None):
            if "/statuses?" in path:
                return [statuses[-1], *signals]
            if method == "POST" and path.endswith("dispatches"):
                self.assertEqual(payload["inputs"]["secondary"], dispatch["secondary"])
                return None
            return self.reply(repo, path, method, payload)

        self.enterContext(patch.object(review.gate, "api", side_effect=actions_api))
        self.local.api.side_effect = node_api
        # Keep the trusted local pair valid throughout. The remote result must
        # independently prevent intake, even when a single opinion was green.
        for secondary, state, accept in (
            ("", "error", False),
            (json.dumps(dict(passing, decision="changes", findings=["fix"])), "failure", False),
            (json.dumps(dict(passing, head=base)), "error", False),
            (dispatch["secondary"], "pending", True),
        ):
            with self.subTest(state=state, accept=accept):
                event.write_text(json.dumps({"inputs": dict(dispatch, secondary=secondary)}))
                with nullcontext() if accept else self.assertRaises(ValueError):
                    review.gate.actions("plan")
                self.assertEqual(statuses[-1]["state"], state)
                self.assertFalse(review.verified(fixture.REPO, pr, reviews=2))
                review.try_merge(self.cfg, pr, self.local.state, self.record())
                self.assertEqual(self.signals(), ["success"] if accept else [])
                self.assertEqual(self.prepare.call_count, int(accept))
        review.gate.actions("plan")
        self.assertEqual(statuses[-1]["state"], "success")
        # The Actions gate independently expires an old success even when the
        # review machine was offline and never got to post its revocation.
        with patch.object(
            review.gate.time, "time", return_value=self.record()["created"] + 3 * review.gate.DAY
        ):
            review.gate.actions("plan")
            self.assertEqual(statuses[-1]["state"], "pending")
            review.try_merge(self.cfg, pr, self.local.state, self.record())
        self.assertEqual(self.signals(), ["success", "failure"])
        self.assertEqual(self.record()["stage"], "expired")

        # Simulate a fresh registration, and legacy projects before/after
        # enabling private data intake. All three pass through Actions twice.
        for config, mode in (
            (self.cfg, "frozen"),
            (dict(self.local.cfg, authors={"123": ["*"]}), "legacy"),
            (dict(self.local.cfg, publish={"projects": {}}), "legacy"),
            (dict(self.local.cfg, authors={"123": ["*"]}, publish={"projects": {}}), "legacy"),
        ):
            self.local.state.unlink()
            self.local.events.clear()
            signals.clear()
            self.local.api.side_effect = self.reply
            review.run_once(config)
            dispatch = self.local.events.pop()[2]["inputs"]
            self.assertIn("secondary", dispatch)
            self.local.api.side_effect = node_api
            event.write_text(json.dumps({"inputs": dispatch}))
            review.gate.actions("plan")
            self.assertEqual(statuses[-1]["state"], "pending")
            review.try_merge(config, pr, self.local.state, self.record())
            self.assertEqual(self.signals(), ["success"])
            self.assertIn(f" {mode} until ", signals[0]["description"])
            review.gate.actions("plan")
            self.assertEqual(statuses[-1]["state"], "success")
            review.try_merge(config, pr, self.local.state, self.record())
            self.assertEqual(self.signals(), ["success", "PUT"])
        self.assertEqual(self.prepare.call_count, 2)

        # A mixed patch loses the single-project classification. Even two
        # reports must not silently bypass the data policy in that case.
        git("switch", "--quiet", "--detach", head)
        (repo / "guide.md").write_text("docs")
        git("add", "guide.md")
        git(*commit, "-m", "Mixed")
        head = git("rev-parse", "HEAD").decode().strip()
        git("update-ref", "refs/pull/12/head", head)
        git("switch", "--quiet", "--detach", base)
        pr["head"]["sha"] = head
        good = json.dumps(dict(passing, head=head))
        signals.clear()
        for login, policy, ok in (
            ("colleague", "auto", False),
            ("colleague", "required", False),
            ("owner", "required", False),
            ("owner", "auto", False),
        ):
            with self.subTest(login=login, policy=policy):
                pr["user"]["login"] = login
                inputs = dict(dispatch, head=head, data_check=policy, primary=good, secondary=good)
                event.write_text(json.dumps({"inputs": inputs}))
                with nullcontext() if ok else self.assertRaisesRegex(ValueError, "isolated evaluation"):
                    review.gate.actions("plan")
                self.assertEqual(statuses[-1]["state"], "success" if ok else "failure")

    def test_legacy_manual_review_still_attests_to_existing_grant(self):
        self.local.state.unlink()
        with patch.dict(fixture.PR, user={"login": "contributor", "id": 123}):
            review.run_once(dict(self.local.cfg, auto_merge=False))
        self.assertEqual(self.record()["stage"], "dispatched")
        self.assertEqual(self.signals(), ["success", "POST"])
        self.assertIn(" legacy until ", self.data[0]["description"])
        self.prepare.assert_not_called()
        self.local.events.clear()
        with (
            patch.dict(fixture.PR, user={"login": "contributor", "id": 123}),
            patch.object(review.time, "time", return_value=int(self.record()["created"] + review.gate.DAY)),
        ):
            review.run_once(dict(self.local.cfg, auto_merge=False))
            review.run_once(dict(self.local.cfg, auto_merge=False))
        self.assertEqual(
            [(p["context"], p["state"]) for _, _, p in self.local.events],
            [("workbench-review", "failure"), ("workbench-data", "failure")],
        )
        self.assertEqual(self.record()["stage"], "expired")

    def test_failed_revocation_retries_without_blocking_other_reviews(self):
        self.recheck.side_effect = lambda *_: setattr(self, "ci_success", False)
        review.run_once(self.cfg)
        deadline = self.record()["created"] + review.gate.DAY

        def outage(repo, path, method="GET", payload=None):
            if path.startswith("/pulls?"):
                return [dict(fixture.PR, number=13), fixture.PR]
            if method == "POST":
                raise TimeoutError
            return self.reply(repo, path, method, payload)

        self.local.api.side_effect = outage
        with (
            patch.object(review.time, "time", return_value=deadline),
            patch.object(sys, "stderr"),
            patch.object(review, "review") as review_next,
        ):
            review.run_once(self.cfg)
            self.assertEqual(review_next.call_args.args[1]["number"], 13)
            self.assertEqual(self.record()["stage"], "pending-checks")
            self.local.api.side_effect = self.reply
            review.run_once(self.cfg)
        self.assertEqual(self.record()["stage"], "expired")
        self.assertEqual(self.signals(), ["success", "POST", "failure"])

    def test_revocation_preserves_another_pr_review_on_same_head(self):
        self.prepare.side_effect = [review.intake.MissingRequest(), self.proof]
        review.run_once(self.cfg)
        self.mergeable = "unstable"
        review.run_once(self.cfg)
        self.assertEqual(self.signals(), ["pending", "success"])

        def other_pr(repo, path, method="GET", payload=None):
            result = self.reply(repo, path, method, payload)
            if path == "/actions/runs/1":
                result["display_title"] = result["display_title"].replace("PR-12", "PR-13")
            return result

        self.local.api.side_effect = other_pr
        review.run_once(dict(self.cfg, authors={}))
        self.assertEqual(self.record()["stage"], "expired")
        self.assertEqual(self.signals(), ["pending", "success", "failure"])

    def lose_response(self):
        def drop(repo, path, method="GET", payload=None):
            result = self.reply(repo, path, method, payload)
            if method == "PUT":
                raise TimeoutError()
            return result

        self.local.api.side_effect = drop
        with self.assertRaises(TimeoutError):
            review.run_once(self.cfg)
        self.assertEqual(self.record()["stage"], "merge-in-flight")
        self.local.api.side_effect = self.reply

    def server_receipt(self):
        record = self.record()
        sha = "d" * 40
        merged = datetime.fromtimestamp(record["merge_started"], timezone.utc)
        pr = dict(
            fixture.PR,
            state="closed",
            merged=True,
            merge_commit_sha=sha,
            merged_by={"login": "owner"},
            merged_at=merged.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        commit = dict(
            sha=sha,
            parents=[{"sha": fixture.BASE}],
            tree={"sha": self.proof["tree"]},
            message="Example\n\n" + self.local.events[-1][2]["commit_message"],
        )

        def closed(repo, path, method="GET", payload=None):
            self.assertEqual(repo, fixture.REPO)
            self.assertEqual(method, "GET")
            if path.startswith("/pulls?"):
                return []
            return {"/pulls/12": pr, f"/git/commits/{sha}": commit}[path]

        self.local.api.side_effect = closed
        return pr, commit

    def test_recover_lost_response_after_restart_and_deadline(self):
        self.lose_response()
        pr, _ = self.server_receipt()
        now = self.record()["created"] + review.gate.DAY * 2
        with patch.object(review.time, "time", return_value=now):
            review.run_once(self.cfg)
            review.run_once(self.cfg)
        receipt = self.record()
        review.publishing.confirmed(receipt)
        self.assertEqual(receipt["recovered_at"], now)
        self.assertEqual(receipt["merged_at"], pr["merged_at"])
        self.assertEqual(receipt["merge_sha"], pr["merge_commit_sha"])
        self.assertEqual(self.signals(), ["success", "PUT"])
        self.assertEqual(self.recheck.call_count, 2)
        self.assertEqual(self.local.codex.call_count, 2)

    def test_recovery_requires_exact_remote_and_local_evidence(self):
        self.lose_response()
        pr, commit = self.server_receipt()
        record = self.record()
        other = "f" * 40
        deadline = datetime.fromtimestamp(record["created"] + review.gate.DAY, timezone.utc)
        self.enterContext(patch.object(review.time, "time", return_value=deadline.timestamp() + 1))
        for target, changes in [
            (pr, dict(merged=False)),
            (pr, dict(merged_by={"login": "someone"})),
            (pr, dict(merged_at=deadline.strftime("%Y-%m-%dT%H:%M:%SZ"))),
            (pr, dict(merged_at="2020-10-10T00:00:00Z")),
            (pr, dict(number=13)),
            (pr, dict(user={"id": 777})),
            (pr, dict(head={"sha": other})),
            (pr, dict(merge_commit_sha=other)),
            (commit, dict(tree={"sha": other})),
            (commit, dict(sha=other)),
            (commit, dict(parents=[{"sha": fixture.BASE}, {"sha": other}])),
            (commit, dict(parents=[{"sha": other}])),
            (commit, dict(message="Manual merge")),
            (record, dict(reports=[fixture.PASS])),
            (record, dict(data_status="withdrawn")),
            (record, dict(observed_sha=other)),
            (record, dict(withdraw=True)),
        ]:
            with self.subTest(change=changes), patch.dict(target, changes):
                review.save(self.local.state, record)
                with patch("sys.stderr"):
                    review.run_once(self.cfg)
                self.assertNotIn("merge_sha", self.record())
        review.save(self.local.state, record)
        with patch("sys.stderr"):
            self.authorized.side_effect = PermissionError()
            review.run_once(self.cfg)
            self.assertNotIn("merge_sha", self.record())
            self.authorized.side_effect = None
            self.recheck.side_effect = ValueError()
            review.run_once(self.cfg)
            self.assertNotIn("merge_sha", self.record())

    def test_retry_still_open_request_rechecks_ci_and_reuses_request_id(self):
        self.lose_response()
        original = self.local.events[-1][2]
        self.ci_success = False
        review.run_once(self.cfg)
        self.assertEqual(self.signals(), ["success", "PUT"])
        self.ci_success = True
        review.run_once(self.cfg)
        self.assertEqual(self.signals(), ["success", "PUT", "PUT"])
        self.assertEqual(self.local.events[-1][2], original)
        self.assertEqual(self.record()["stage"], "merged")

    def test_late_response_does_not_create_a_merge_receipt(self):
        start = self.record()["created"]
        clock = self.enterContext(patch.object(review.time, "time", return_value=start + 1))

        def delay(repo, path, method="GET", payload=None):
            result = self.reply(repo, path, method, payload)
            if method == "PUT":
                clock.return_value = start + review.gate.DAY
            return result

        self.local.api.side_effect = delay
        review.run_once(self.cfg)
        result = self.record()
        self.assertEqual(result["stage"], "merge-refused")
        self.assertNotIn("merge_sha", result)
        self.assertNotIn("merge_confirmed", result)
        self.server_receipt()
        review.run_once(self.cfg)
        self.assertEqual(self.record()["stage"], "merged")

    def test_poll_holds_review_lock_with_or_without_publication(self):
        events = []

        def tick(cfg, review_lock):
            self.assertTrue(os.path.samestat(os.fstat(review_lock.fileno()), (cfg["state"] / "lock").stat()))
            with (cfg["state"] / "lock").open("a") as other:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            events.append("run")

        with (
            patch.object(sys, "argv", ["review", "--config", str(self.local.config)]),
            patch.dict(os.environ),
            patch.object(os, "umask"),
            patch.object(review, "run_once", side_effect=tick),
        ):
            review.main()
            settings = json.loads(self.local.config.read_text())
            settings["publish"] = self.cfg["publish"]
            self.local.config.write_text(json.dumps(settings))
            review.main()
        self.assertEqual(events, ["run", "run"])

    def test_changed_data_status_requires_new_owner_proof(self):
        self.recheck.side_effect = lambda *_: setattr(self, "ci_success", False)
        review.run_once(self.cfg)
        self.ci_success = True
        self.recheck.side_effect = None
        original = self.data[0]
        other = dict(original, description=original["description"].replace("PR-12", "PR-13"))
        self.data.insert(0, other)
        self.assertFalse(review.verified(fixture.REPO, fixture.PR, reviews=2))
        review.run_once(self.cfg)
        self.assertEqual(self.data[0], original)
        self.assertNotIn("PUT", self.signals())
        self.data.insert(0, other)
        with patch.object(review.time, "time", return_value=self.record()["created"] + 2 * review.gate.DAY):
            review.run_once(self.cfg)
        self.assertEqual(self.data[0], other)
        self.assertEqual(self.record()["stage"], "expired")
        self.assertNotIn("PUT", self.signals())

    def test_status_replaced_during_final_pr_read_stops_merge(self):
        def replace(repo, path, method="GET", payload=None):
            result = self.reply(repo, path, method, payload)
            if path == "/pulls/12" and self.data and self.reads == 1:
                self.data.insert(0, dict(self.data[0], creator={"login": "stranger"}))
            if path == "/pulls/12" and self.data:
                self.reads += 1
            return result

        self.reads = 0
        self.local.api.side_effect = replace
        review.run_once(self.cfg)
        self.assertEqual(self.reads, 2)
        self.assertEqual(self.signals(), ["success"])

    def test_switch_in_progress_prevents_automerge(self):
        with (self.cfg["state"].parent / "deploy.lock").open("a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            review.run_once(self.cfg)
        self.prepare.assert_not_called()
        self.assertFalse(self.signals())

    def test_missing_negative_stale_or_expired_reviews_never_reach_intake(self):
        record = self.record()
        for reports in (
            [fixture.PASS],
            [fixture.PASS, dict(fixture.PASS, decision="changes", findings=["please revise"])],
            [fixture.PASS, dict(fixture.PASS, head="f" * 40)],
            [dict(fixture.PASS, base="f" * 40), fixture.PASS],
        ):
            review.save(self.local.state, dict(record, reports=reports))
            review.run_once(self.cfg)
        review.save(self.local.state, dict(record, created=0))
        review.run_once(self.cfg)
        self.assertEqual(self.record()["stage"], "expired")
        self.prepare.assert_not_called()
        self.assertEqual(self.signals(), [])

    def test_expiration_during_intake_prevents_merge(self):
        def expire(cfg, record):
            record["created"] = 0

        self.recheck.side_effect = expire
        review.run_once(self.cfg)
        self.assertEqual(self.record()["stage"], "expired")
        self.assertNotIn("PUT", self.signals())

    def test_pending_deployment_cannot_be_skipped(self):
        self.current.unlink()
        self.current.symlink_to(self.cfg["state"])
        review.run_once(self.cfg)
        self.prepare.assert_not_called()
        self.current.unlink()
        self.current.symlink_to(self.current.parent / fixture.BASE)
        marker = self.current.parent / "switch-from"
        marker.symlink_to(self.cfg["state"])
        review.run_once(self.cfg)
        self.prepare.assert_not_called()
        self.assertFalse(self.signals())
        marker.unlink()
        self.recheck.side_effect = lambda *_: self.current.unlink()
        review.run_once(self.cfg)
        self.assertNotIn("PUT", self.signals())

    def test_recheck_rejects_a_previously_staged_copy(self):
        self.prepare.side_effect = [review.intake.MissingRequest(), self.proof]
        review.run_once(self.cfg)
        self.mergeable = "unstable"
        review.run_once(self.cfg)
        self.recheck.side_effect = ValueError("expired")
        self.mergeable = "clean"
        review.run_once(self.cfg)
        self.assertEqual(self.signals(), ["pending", "success", "POST", "failure"])
        self.assertEqual(self.record()["stage"], "expired")
        self.assertEqual(self.recheck.call_count, 2)

    def test_missing_then_staged_then_clean_without_repeating_reviews(self):
        self.prepare.side_effect = [review.intake.MissingRequest(), self.proof]
        review.run_once(self.cfg)
        self.assertEqual(self.record()["stage"], "pending-checks")
        self.assertTrue(self.record()["waiting_for_pack"])
        self.assertEqual(self.signals(), ["pending"])
        self.mergeable = "unstable"
        review.run_once(self.cfg)
        self.assertEqual(self.signals(), ["pending", "success"])
        self.assertEqual(self.record()["publication"], self.proof)
        self.assertNotIn("waiting_for_pack", self.record())
        self.mergeable = "clean"
        review.run_once(self.cfg)
        self.assertEqual(self.signals(), ["pending", "success", "PUT"])
        self.assertEqual(
            self.local.events[-1][2],
            {
                "sha": fixture.HEAD,
                "merge_method": "squash",
                "commit_message": "Workbench-Request: " + self.record()["merge_id"],
            },
        )
        self.assertEqual(self.record()["merge_sha"], "d" * 40)
        self.assertEqual(self.record()["stage"], "merged")
        self.assertEqual(self.prepare.call_count, 2)
        self.assertEqual(self.local.codex.call_count, 2)
        self.assertEqual(self.recheck.call_count, 2)
        self.assertNotIn(self.rule["inbox"], str(self.local.events))

    def test_private_errors_are_redacted_and_do_not_repeat_status(self):
        self.prepare.side_effect = PermissionError(self.rule["inbox"])
        review.run_once(self.cfg)
        review.run_once(self.cfg)
        self.assertEqual(self.signals(), ["failure"])
        self.assertEqual(self.record()["data_error"], "PermissionError")
        self.assertNotIn(self.rule["inbox"], self.local.state.read_text())
        self.assertNotIn(self.rule["inbox"], str(self.local.events))

    def test_ci_rechecked_after_data_and_stale_grant_cannot_be_reused(self):
        self.ci_success = False
        review.run_once(self.cfg)
        self.prepare.assert_not_called()
        self.ci_success = True

        def invalidate(*args):
            self.ci_success = False
            return self.proof

        self.prepare.side_effect = invalidate
        review.run_once(self.cfg)
        self.assertEqual(self.signals(), ["success"])
        self.ci_success = True
        self.authorized.return_value = dict(self.rule, inbox="/private/reassigned")
        review.run_once(self.cfg)
        self.assertEqual(self.signals(), ["success", "POST", "failure"])
        self.cfg["publish"]["projects"].clear()
        review.run_once(self.cfg)
        self.prepare.assert_called_once()
        self.assertEqual(self.record()["stage"], "expired")
        self.assertNotIn("PUT", self.signals())

    def test_status_api_outage_keeps_proof_but_cannot_request_merge(self):
        def outage(repo, path, method="GET", payload=None):
            if method == "POST" and path == f"/statuses/{fixture.HEAD}":
                raise TimeoutError
            return self.reply(repo, path, method, payload)

        self.local.api.side_effect = outage
        with self.assertRaises(TimeoutError):
            review.run_once(self.cfg)
        self.assertEqual(self.signals(), [])
        self.assertEqual(self.record()["publication"], self.proof)
        self.local.api.side_effect = self.reply
        self.mergeable = "unstable"
        review.run_once(self.cfg)
        self.assertEqual(self.signals(), ["success"])
        self.mergeable = "clean"
        review.run_once(self.cfg)
        self.assertEqual(self.signals(), ["success", "PUT"])
        self.prepare.assert_called_once()

    def test_lost_failure_response_must_not_suppress_recovery_status(self):
        def lose_response(repo, path, method="GET", payload=None):
            response = self.reply(repo, path, method, payload)
            if (
                method == "POST"
                and payload.get("context") == "workbench-data"
                and payload["state"] == "failure"
            ):
                self.assertNotIn("data_status", self.record())
                self.assertTrue(self.record()["data_attempt"])
                raise TimeoutError
            return response

        self.local.api.side_effect = lose_response
        self.recheck.side_effect = lambda *_: setattr(self, "ci_success", False)
        review.run_once(self.cfg)
        self.assertEqual(self.signals(), ["success"])
        self.ci_success = True
        self.recheck.side_effect = PermissionError()
        with self.assertRaises(TimeoutError):
            review.run_once(self.cfg)
        self.assertEqual(self.signals(), ["success", "POST", "failure"])
        self.local.api.side_effect = self.reply
        self.recheck.side_effect = None
        review.run_once(self.cfg)
        self.assertNotIn("PUT", self.signals())
        self.assertEqual(self.record()["stage"], "expired")
        self.prepare.assert_called_once()

    def test_new_unstable_or_blocked_pr_is_not_a_data_retry(self):
        self.mergeable = "unstable"
        review.run_once(self.cfg)
        self.prepare.assert_not_called()
        self.mergeable = "clean"
        self.prepare.side_effect = review.intake.MissingRequest()
        review.run_once(self.cfg)
        self.mergeable = "blocked"
        review.run_once(self.cfg)
        self.prepare.assert_called_once()
        self.assertEqual(self.signals(), ["pending"])
