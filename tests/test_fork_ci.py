"""Offline first-contribution CI approval. All API replies are local fixtures."""

import copy
import hashlib
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from ops import fork_ci, review

BASE, HEAD, REPO = "a" * 40, "b" * 40, "owner/workbench"
MERGE, TREE = "c" * 40, "d" * 40


class ForkApproval(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(repo=REPO, authors={"42": ["demo"]}, auto_merge=True)
        self.record = dict(
            repo=REPO,
            uid="42",
            project="demo",
            pr=12,
            base=BASE,
            head=HEAD,
            stage="pending-checks",
            created=time.time(),
        )
        user = dict(id=42)
        base = dict(id=1, full_name=REPO, private=False)
        fork = dict(id=2, full_name="user/myfork", fork=True, owner=user, private=False)
        self.pr = dict(
            number=12,
            title="Audio ratings",
            created_at="2026-01-01T01:00:00Z",
            mergeable=True,
            merge_commit_sha=MERGE,
            user=user,
            state="open",
            draft=False,
            base=dict(sha=BASE, ref="main", repo=base),
            head=dict(sha=HEAD, ref="feat/test+v1", repo=fork),
        )
        self.run = dict(
            id=13,
            workflow_id=5,
            path=fork_ci.CI,
            run_attempt=1,
            event="pull_request",
            display_title=f"CI PR-12 {BASE}..{HEAD}",
            status="completed",
            conclusion="action_required",
            actor=user,
            triggering_actor=user,
            head_sha=HEAD,
            head_branch=self.pr["head"]["ref"],
            head_commit=dict(id=HEAD, tree_id=TREE),
            created_at="2026-01-01T01:10:02Z",
            repository=base,
            head_repository=fork,
            pull_requests=[],
        )
        self.page = dict(total_count=1, workflow_runs=[self.run])
        self.workflow = dict(id=5, path=fork_ci.CI, state="active")
        self.blob = dict(path=fork_ci.CI, type="file", sha=fork_ci.BLOB)
        self.preview_blob = dict(self.blob)
        self.matches = [copy.deepcopy(self.pr)]
        self.preview = dict(
            sha=MERGE,
            parents=[dict(sha=BASE), dict(sha=HEAD)],
            tree=dict(sha=TREE),
            committer=dict(date="2026-01-01T01:10:00Z"),
        )
        self.main = dict(sha=BASE)
        self.fresh, self.detail = copy.deepcopy((self.pr, self.run))
        self.writes = []

    def api(self, repo, path, method="GET"):
        self.assertEqual(repo, REPO)
        if method != "GET":
            self.writes.append((method, path))
            return
        return {
            f"/actions/workflows/ci.yml/runs?event=pull_request&head_sha={HEAD}&per_page=100": self.page,
            "/actions/workflows/ci.yml": self.workflow,
            f"/contents/{fork_ci.CI}?ref={BASE}": self.blob,
            "/pulls?state=all&head=user%3Afeat%2Ftest%2Bv1&per_page=100": self.matches,
            f"/git/commits/{MERGE}": self.preview,
            f"/contents/{fork_ci.CI}?ref={MERGE}": self.preview_blob,
            "/commits/main": self.main,
            "/actions/runs/13": self.detail,
            "/pulls/12": self.fresh,
        }[path]

    def approve(self):
        return fork_ci.approve(self.cfg, self.pr, self.record, self.api)

    def test_ci_pin(self):
        content = (Path(__file__).resolve().parents[1] / fork_ci.CI).read_bytes()
        self.assertEqual(hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest(), fork_ci.BLOB)

    def test_empty_fork_association_and_explicit_association(self):
        for linked in ([], [self.pr]):
            self.run["pull_requests"] = self.detail["pull_requests"] = linked
            self.assertEqual(self.approve(), 13)
            self.assertEqual(self.writes, [("POST", "/actions/runs/13/approve")])
            self.writes.clear()

    def test_wrong_or_ambiguous_or_stale_evidence(self):
        for target, changes in [
            (self.cfg, dict(authors={})),
            (self.cfg, dict(publish={"projects": {"demo": {"author": "42", "enabled": False}}})),
            (self.cfg, dict(auto_merge=False)),
            (self.record, dict(project=None)),
            (self.record, dict(project="other")),
            (self.record, dict(head=BASE)),
            (self.record, dict(withdraw=True)),
            (self.record, dict(created=0)),
            (self.record, dict(fork_ci=13)),
            (self.pr["head"]["repo"], dict(owner={"id": 99})),
            (self.page, dict(total_count=101)),
            (self.page, dict(workflow_runs=[self.run] * 2)),
            (self.run, dict(display_title=f"CI PR-13 {BASE}..{HEAD}")),
            (self.run, dict(display_title=f"CI PR-12 {HEAD}..{HEAD}")),
            (self.run, dict(event="pull_request_target")),
            (self.run, dict(path="review.yml")),
            (self.run, dict(actor={"id": 7})),
            (self.run, dict(triggering_actor={"id": 7})),
            (self.run, dict(run_attempt=2)),
            (self.run, dict(head_sha=BASE)),
            (self.run, dict(pull_requests=[dict(self.pr, number=13)])),
            (self.run, dict(head_repository=dict(self.run["head_repository"], id=5))),
            (self.workflow, dict(id=4)),
            (self.blob, dict(sha=HEAD)),
            (self.detail, dict(conclusion="failure")),
            (self.detail, dict(id=10)),
            (self.fresh, dict(user={"id": 7})),
            (self.fresh["head"], dict(ref="other")),
        ]:
            with self.subTest(changes=changes), patch.dict(target, changes):
                self.assertIsNone(self.approve())
                self.assertEqual(self.writes, [])

    def test_head_change_at_final_read(self):
        self.fresh["head"]["sha"] = "c" * 40
        with self.assertRaisesRegex(ValueError, "Base or head changed"):
            self.approve()
        self.assertEqual(self.writes, [])

    def test_pending_fork_title_with_and_without_link(self):
        self.run["display_title"] = self.detail["display_title"] = self.pr["title"]
        for linked in ([], [self.pr]):
            self.run["pull_requests"] = self.detail["pull_requests"] = linked
            self.assertEqual(self.approve(), 13)
            self.assertEqual(self.writes, [("POST", "/actions/runs/13/approve")])
            self.writes.clear()

    def test_no_title_can_replace_missing_or_stale_evidence(self):
        for title in (self.pr["title"], self.run["display_title"]):
            self.run["display_title"] = self.detail["display_title"] = title
            for target, changes in [
                (self.pr, dict(mergeable=None)),
                (self.pr, dict(merge_commit_sha=None)),
                (self.pr, dict(created_at="2026-01-02T02:00:00Z")),
                (self.matches[0], dict(number=21)),
                (self.preview, dict(sha=HEAD)),
                (self.preview, dict(parents=[dict(sha=HEAD), dict(sha=BASE)])),
                (self.preview, dict(tree=dict(sha=BASE))),
                (self.run, dict(head_commit=None)),
                (self.run, dict(head_commit=dict(id=BASE, tree_id=TREE))),
                (self.run, dict(created_at="2026-01-01T01:09:59Z")),
                (self.run, dict(created_at=None)),
                (self.preview_blob, dict(sha=HEAD)),
                (self.main, dict(sha=HEAD)),
                (self.detail, dict(head_commit=dict(id=HEAD, tree_id=BASE))),
                (self.detail, dict(created_at="2026-01-01T01:10:03Z")),
                (self.detail, dict(pull_requests=[self.pr])),
                (self.fresh, dict(mergeable=False)),
                (self.fresh, dict(merge_commit_sha=HEAD)),
            ]:
                with self.subTest(title=title, changes=changes), patch.dict(target, changes):
                    self.assertIsNone(self.approve())
                    self.assertEqual(self.writes, [])
            for results in ([], [self.pr, dict(self.pr, state="closed", number=21)]):
                with patch.object(self, "matches", results):
                    self.assertIsNone(self.approve())
                    self.assertEqual(self.writes, [])

    def test_free_text_is_only_supported_for_a_first_pending_run(self):
        self.run["display_title"] = self.detail["display_title"] = self.pr["title"]
        for changes in (
            dict(status="waiting", conclusion=None),
            dict(display_title="Other PR"),
            dict(run_attempt=2),
            dict(conclusion="success"),
            dict(triggering_actor=dict(id=7)),
            dict(pull_requests=[dict(self.pr, number=21)]),
        ):
            with self.subTest(changes=changes), patch.dict(self.run, changes):
                self.assertIsNone(self.approve())
                self.assertEqual(self.writes, [])
        finished = dict(self.run, conclusion="success")
        url = f"https://github.com/{REPO}/actions/runs/13"
        with patch.object(review, "api", return_value=finished):
            self.assertFalse(review.run_result(REPO, url, "ci", "pull_request", BASE, HEAD, HEAD, 12))
            finished["display_title"] = f"CI PR-12 {BASE}..{HEAD}"
            self.assertTrue(review.run_result(REPO, url, "ci", "pull_request", BASE, HEAD, HEAD, 12))
