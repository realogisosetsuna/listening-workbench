"""Private publication from a local PR ref through real Git and the trusted loader."""

from contextlib import closing
import os
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from audit import gate
from core.projects import init_projects, load_project
from ops import publishing, deploy, retention
from run import lines, sample, write
from hashlib import sha256

TRUSTED = Path(__file__).resolve().parents[1]
REPO = "example/workbench"


class PublishingTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        self.enterContext(
            patch.dict(
                os.environ,
                GIT_ALLOW_PROTOCOL="file",
                GIT_CONFIG_GLOBAL=os.devnull,
                GIT_CONFIG_NOSYSTEM="1",
                GIT_TERMINAL_PROMPT="0",
            )
        )
        self.enterContext(patch.object(publishing.shutil, "disk_usage")).return_value.free = 10 << 30
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.code, self.inbox, self.state = root / "source", root / "drop", root / "operator"
        vault, runtime = root / "vault", root / "runtime"
        self.records, self.snapshots = self.state / "review-state", self.state / "bindings"
        for path in (self.code, self.inbox, self.state, self.records, self.snapshots, vault, runtime):
            path.mkdir(mode=0o700)
        (self.state / "current").symlink_to(TRUSTED)
        self.git("init", "-q", "-b", "main")
        self.git("commit", "--allow-empty", "-qm", "Base")
        self.base = self.git("rev-parse", "HEAD")
        self.settings = dict(state=str(self.state), repo=REPO, runtime=str(runtime), publisher=True)
        self.settings["legacy_roles"] = dict(dev="developer", rate="annotator")
        write(self.state / "deploy.json", self.settings)
        grants = {}
        for uid, slug in (("11", "first"), ("22", "second")):
            (self.inbox / slug).mkdir(mode=0o700)
            grants[slug] = dict(
                enabled=True,
                author=uid,
                inbox=str(self.inbox / slug),
                owner_uid=os.getuid(),
                max_bytes=1 << 20,
                codes=["dev", "rate"],
                roles={"dev": "developer", "rate": "annotator"},
                listener_visible=False,
            )
        self.cfg = dict(
            repo=REPO,
            state=str(self.records),
            authors={"11": ["first"], "22": ["second"]},
            publish=dict(vault=str(vault), projects=grants),
        )
        write(self.state / "review.json", self.cfg)
        write(
            runtime / "credentials.json",
            dict(codes=[dict(id="dev", role="developer"), dict(id="rate", role="annotator")]),
        )
        self.manual = {"manual": {"root": str(root / "legacy"), "codes": ["dev"]}}
        write(runtime / "projects.json", self.manual)
        self.snapshot(self.base, self.manual)
        with closing(sqlite3.connect(runtime / "workbench.sqlite3")) as db:
            db.execute("CREATE TABLE project_versions(project TEXT, version TEXT, fingerprint TEXT)")

    def git(self, *args):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                *args,
            ],
            cwd=self.code,
            text=True,
        ).strip()

    def fetch(self, *args):
        # Redirect only the upstream transport. All checked objects come from real local refs.
        url = f"https://github.com/{REPO}.git"
        return gate.git(*(self.code.as_uri() if x == url else x for x in args))

    def deliver(self, slug, number, data, version="v1", previous=None):
        # Write the private wire format directly. Even a modified client must
        # have its complete payload validated independently by the receiver.
        head = self.git("rev-parse", "HEAD")
        digest = sha256((data / "manifest.jsonl").read_bytes())
        digest.update(sha256((data / "a.wav").read_bytes()).hexdigest().encode())
        out = data.parent / f"PR-{number}-{head}.json"
        write(
            out,
            dict(
                project=slug,
                pr=number,
                head=head,
                data=data.name,
                version=version,
                count=1,
                digest=digest.hexdigest(),
                **({"replace_version": previous} if previous else {}),
            ),
        )
        out.chmod(0o600)

    def request(self, slug="first", number=12, template="single"):
        base = self.git("rev-parse", "HEAD")
        page = self.code / "evaluations" / slug
        page.mkdir(parents=True)
        for source in (TRUSTED / "evaluations" / template).iterdir():
            (page / source.name).write_bytes(source.read_bytes())
        self.git("add", "evaluations")
        self.git("commit", "-qm", "Proposed page")
        head = self.git("rev-parse", "HEAD")
        self.git("update-ref", f"refs/pull/{number}/head", head)
        data = self.inbox / slug / "batch"
        data.mkdir(mode=0o700)
        sample(data / "a.wav", 440)
        lines(data / "manifest.jsonl", [dict(id="q", tracks=[dict(id="t", role="target", path="a.wav")])])
        for p in data.iterdir():
            p.chmod(0o600)
        self.deliver(slug, number, data)
        return dict(
            pr=number,
            project=slug,
            uid=self.cfg["publish"]["projects"][slug]["author"],
            repo=REPO,
            head=head,
            base=base,
        )

    def merge(self, record):
        proof = publishing.prepare(self.cfg, record, self.fetch)
        self.git("commit", "--amend", "-qm", "Arbitrary squash message")
        commit = self.git("rev-parse", "HEAD")
        path = self.records / "{pr}-{base}-{head}.json".format(**record)
        write(
            path,
            dict(
                record,
                publication=proof,
                stage="merged",
                merge_sha=commit,
                created=1000,
                merge_started=1001,
                merge_confirmed=1002,
            ),
        )
        return path

    def snapshot(self, commit, mapping):
        write(self.snapshots / (commit + ".json"), mapping)

    def compose(self, current=None):
        return publishing.compose(
            self.settings,
            self.git,
            current or self.base,
            self.git("rev-parse", "HEAD"),
            self.code,
        )

    def test_legacy_bootstrap_only_carries_pinned_manual_projects(self):
        manual = self.compose("legacy")
        self.assertEqual(manual, {"manual": dict(self.manual["manual"], roles={"dev": "developer"})})
        with self.assertRaises(FileNotFoundError):
            self.compose("a" * 40)
        write(Path(self.settings["runtime"]) / "projects.json", {"first": self.manual["manual"]})
        with self.assertRaises(ValueError):
            self.compose("legacy")

    def test_independent_publications_and_future_releases_keep_private_copies(self):
        self.merge(self.request())
        self.snapshot(self.git("rev-parse", "HEAD"), self.compose())
        (self.inbox / "first/batch/a.wav").write_bytes(b"replaced")
        self.merge(self.request("second", 13))
        bindings = self.compose()
        self.assertEqual(set(bindings), {"manual", "first", "second"})
        self.assertEqual(bindings["manual"], dict(self.manual["manual"], roles=dict(dev="developer")))
        self.assertNotEqual(bindings["first"]["root"], bindings["second"]["root"])
        self.assertEqual(len(load_project(self.code, "first", bindings["first"])["items"]), 1)
        current = self.git("rev-parse", "HEAD")
        self.snapshot(current, bindings)
        (self.code / "README.md").write_text("Documentation")
        self.git("add", "README.md")
        self.git("commit", "-qm", "Documentation")
        self.assertEqual(self.compose(current), bindings)

    def test_changed_ref_or_author_is_rejected_before_freezing(self):
        record = self.request()
        with self.assertRaises(ValueError):
            publishing.prepare(self.cfg, dict(record, uid="22"), self.fetch)
        with self.assertRaises(ValueError):
            publishing.prepare(self.cfg, dict(record, repo="other/workbench"), self.fetch)
        self.git("update-ref", "refs/pull/12/head", self.base)
        with self.assertRaises(ValueError):
            publishing.prepare(self.cfg, record, self.fetch)
        self.assertFalse(list(Path(self.cfg["publish"]["vault"]).iterdir()))

    def test_custom_page_freezes_and_reloads_with_the_same_components(self):
        path = self.merge(self.request(template="custom"))
        item = load_project(self.code, "first", self.compose()["first"])
        self.assertEqual(item["renderer"], "custom")
        self.assertEqual(len(item["components"]), 3)
        self.assertEqual(item["fingerprint"], publishing.load(path)["publication"]["fingerprint"])

    def test_startup_ignores_other_reviews_and_checks_the_same_loaded_bytes(self):
        evidence = publishing.load(self.merge(self.request()))
        saved = self.compose()
        (self.records / "unrelated.json").write_text("{")
        view = publishing.restricted(self.settings, saved)
        spec = view["first"]
        self.assertEqual(load_project(self.code, "first", spec)["fingerprint"], spec["expected_fingerprint"])
        for key in ("receipt", "roles", "expected_fingerprint"):
            with self.assertRaises(ValueError):
                load_project(self.code, "first", {k: v for k, v in spec.items() if k != key})
        manifest = Path(spec["root"]) / "manifest.jsonl"
        original = manifest.read_bytes()
        manifest.write_bytes(b" " + original)
        with self.assertRaisesRegex(ValueError, "审核记录"):
            load_project(self.code, "first", spec)
        manifest.write_bytes(original)
        sample(Path(spec["root"]) / "a.wav", 880)
        with self.assertRaises(ValueError):
            publishing.check_content(evidence["publication"])
        write(self.inbox / "projects.json", {"first": spec})
        with patch.dict(os.environ, WORKBENCH_BINDINGS=str(self.inbox / "projects.json")):
            with self.assertRaisesRegex(ValueError, "审核记录"):
                init_projects(self.code, self.inbox, self.fail, self.fail, self.fail)

    def test_redeploy_retains_original_binding_and_applies_current_ceiling(self):
        receipt = self.merge(self.request())
        sha = self.git("rev-parse", "HEAD")
        release = self.state / "releases" / sha
        release.mkdir(parents=True)
        self.snapshot(sha, self.compose())
        snapshot = self.snapshots / (sha + ".json")
        before = snapshot.read_bytes()
        deploy.switch(self.state / "current", release)
        deploy.switch(self.state / "current", TRUSTED)
        write(
            Path(self.settings["runtime"]) / "projects.json",
            {"manual": dict(root=str(self.inbox), version="future", codes=["rate"])},
        )

        def run(*args):
            if args[0] == "gh":
                return json.dumps(
                    {"workflow_runs": [dict(head_sha=sha, conclusion="success", head_branch="main")]}
                )
            return sha if "rev-parse" in args else ""

        with patch.object(deploy, "run", run), patch.object(publishing, "compose", self.fail):
            self.assertEqual(deploy.release_for(self.settings, sha), release)
        self.assertEqual(snapshot.read_bytes(), before)
        view = publishing.check_snapshot(self.settings, release)
        self.assertEqual(set(view), {"first"})
        self.assertEqual(view["first"]["version"], "v1")
        deploy.switch(self.state / "current", release)
        self.activate(receipt)
        cfg = dict(self.settings, port=8000, unit="test", backup_dir=str(self.inbox))
        with (
            patch.object(deploy, "run") as call,
            patch.object(deploy, "snapshot"),
            patch.object(deploy, "healthy"),
        ):
            deploy.deploy(cfg, release, rehearsed=view)
            call.assert_called_once_with("systemctl", "--user", "restart", "test")

    def test_quota_follows_successful_activation_not_snapshot_or_version_registration(self):
        receipt = self.merge(self.request())
        sha = self.git("rev-parse", "HEAD")
        release = self.state / "releases" / sha
        release.mkdir(parents=True)
        previous = release.parent / self.base
        previous.mkdir()
        self.settings.update(legacy_sha=self.base, port=1, unit="test", backup_dir=str(self.inbox))
        self.snapshot(sha, self.compose())
        deploy.switch(self.state / "current", previous)
        active = publishing.check_snapshot(self.settings, release, activating=True)
        with self.assertRaises(ValueError):
            retention.check_capacity(self.cfg, retention.LIMIT)

        def failed(port, version):
            if version == sha:
                self.activate(receipt)
                raise RuntimeError("no health response")

        with patch.object(deploy, "snapshot"), patch.object(deploy, "run"):
            with patch.object(deploy, "healthy", failed), self.assertRaisesRegex(RuntimeError, "no health"):
                deploy.deploy(self.settings, release, rehearsed=active)
            self.assertEqual((self.state / "current").resolve(), previous)
            with self.assertRaises(ValueError):
                retention.check_capacity(self.cfg, retention.LIMIT)
            (self.state / "paused").unlink()
            cfg = publishing.load(self.state / "review.json")
            cfg["publish"]["projects"]["first"]["enabled"] = False
            cfg["authors"] = {}
            write(self.state / "review.json", cfg)
            with self.assertRaises(ValueError):
                publishing.check_snapshot(self.settings, release, activating=True)
            write(self.state / "review.json", self.cfg)
            with patch.object(deploy, "healthy"):
                deploy.deploy(self.settings, release, rehearsed=active)
                retention.check_capacity(self.cfg, retention.LIMIT)
                legacy = publishing.check_snapshot(self.settings, previous)
                deploy.deploy(self.settings, previous, rollback=True, rehearsed=legacy)
                self.assertEqual((self.state / "current").resolve(), previous)
                retention.check_capacity(self.cfg, retention.LIMIT)

    def test_previous_version_must_not_be_reused(self):
        record = self.request()
        with closing(sqlite3.connect(Path(self.settings["runtime"]) / "workbench.sqlite3")) as db:
            db.execute("INSERT INTO project_versions VALUES('first', 'v1','different')")
            db.commit()
        with self.assertRaises(ValueError):
            publishing.prepare(self.cfg, record, self.fetch)
        self.assertFalse(list(Path(self.cfg["publish"]["vault"]).iterdir()))

    def test_receipt_requires_verified_origin_tree_and_current_grant(self):
        path = self.merge(self.request())
        evidence = publishing.load(path)
        write(path, dict(evidence, publication=dict(evidence["publication"], tree="0" * 40)))
        with self.assertRaises(ValueError):
            self.compose()
        write(path, dict(evidence, merge_sha=evidence["head"]))
        with self.assertRaises(ValueError):
            self.compose()
        for change in [dict(stage="merge-in-flight"), dict(merge_confirmed=100000)]:
            write(path, evidence | change)
            with self.assertRaises(ValueError):
                self.compose()
        write(path, evidence)
        self.cfg["publish"]["projects"]["first"]["enabled"] = False
        write(self.state / "review.json", self.cfg)
        with self.assertRaises(ValueError):
            self.compose()

    def test_live_revocation_applies_to_manual_and_private_projects(self):
        self.merge(self.request())
        mapping = self.compose()
        mapping["manual"].update(codes=["dev", "rate"], roles=self.settings["legacy_roles"])
        current = publishing.restricted(self.settings, mapping)
        self.assertEqual(current["manual"]["codes"], ["dev"])
        credentials = Path(self.settings["runtime"]) / "credentials.json"
        write(credentials, dict(codes=[dict(id="dev", role="developer")]))
        narrowed = publishing.restricted(self.settings, mapping)
        self.assertEqual(narrowed["first"]["codes"], ["dev"])
        self.assertIn("manual", narrowed)
        with self.assertRaises(ValueError):
            publishing.restricted(dict(self.settings, publisher=False), mapping)

    def test_legacy_restart_isolates_unavailable_manual_rules(self):
        cfg = dict(self.settings)
        for name in ("publisher", "legacy_roles", "legacy_sha"):
            cfg.pop(name, None)
        write(self.state / "review.json", {})
        manual = Path(cfg["runtime"]) / "projects.json"
        snapshot = dict(self.manual, second=self.manual["manual"])
        wide = {"manual": dict(snapshot["manual"], codes=["dev", "rate"])}
        self.assertEqual(publishing.restricted(cfg, wide), self.manual)
        manual.unlink()
        self.assertEqual(publishing.restricted(cfg, snapshot), {})
        manual.write_text("{")
        self.assertEqual(publishing.restricted(cfg, snapshot), {})
        write(manual, dict(self.manual, second={"codes": "dev"}))
        self.assertEqual(publishing.restricted(cfg, snapshot), self.manual)

    def mark_served(self, sha):
        snap = publishing.load(self.snapshots / (sha + ".json"))
        release = self.state / "releases" / sha
        release.mkdir(parents=True, exist_ok=True)
        previous = (self.state / "current").resolve()
        deploy.switch(self.state / "current", release)
        try:
            retention.mark_activated(self.state, sha, {"first": snap["first"]["root"]})
        finally:
            deploy.switch(self.state / "current", previous)

    def test_disabled_config_does_not_restore_revoked_access(self):
        self.merge(self.request())
        snapshot = self.compose()
        with self.assertRaises(ValueError):
            publishing.restricted(self.settings, self.manual, release="b" * 40)
        self.cfg["publish"]["projects"]["first"]["enabled"] = False
        self.cfg["authors"] = {}
        write(self.state / "review.json", self.cfg)
        self.assertIn("first", publishing.restricted(self.settings, snapshot))
        cfg = dict(self.settings)
        for key in ("legacy_sha", "legacy_roles", "publisher"):
            cfg.pop(key, None)
        write(self.state / "review.json", {})
        with self.assertRaises(ValueError):
            publishing.restricted(cfg, snapshot)

    def test_pending_manual_scope_and_vault_alias_are_checked_on_restart(self):
        self.merge(self.request())
        before = self.compose()
        alias = self.inbox / "alias"
        alias.symlink_to(before["first"]["root"])
        spec = self.manual["manual"]
        for update in [dict(codes="developer"), dict(listener_visible="false"), dict(root=str(alias))]:
            write(Path(self.settings["runtime"]) / "projects.json", {"manual": spec | update})
            self.assertEqual(set(publishing.restricted(self.settings, before)), {"first"})
            with self.assertRaises(ValueError):
                self.compose()
        (Path(self.settings["runtime"]) / "projects.json").write_text("{")
        self.assertEqual(set(publishing.restricted(self.settings, before)), {"first"})
        write(Path(self.settings["runtime"]) / "projects.json", self.manual)
        with self.assertRaises(ValueError):
            publishing.restricted(self.settings, {"second": before["first"]})

    def activate(self, receipt):
        proof = publishing.load(receipt)["publication"]
        with closing(sqlite3.connect(Path(self.settings["runtime"]) / "workbench.sqlite3")) as db:
            db.execute("INSERT INTO project_versions VALUES('first','v1',?)", (proof["fingerprint"],))
            db.commit()

    def test_temporary_revocation_preserves_frozen_version(self):
        receipt = self.merge(self.request())
        saved = self.compose()
        self.activate(receipt)
        current = self.git("rev-parse", "HEAD")
        self.snapshot(current, saved)
        self.mark_served(current)
        path = Path(self.settings["runtime"]) / "credentials.json"
        original = publishing.load(path)
        for credentials in [dict(codes=[]), original]:
            write(path, credentials)
            self.git("commit", "--allow-empty", "-qm", "Later")
            new = self.compose(current)
            self.assertEqual(new, saved)
            self.assertEqual(bool(publishing.restricted(self.settings, new)), bool(credentials["codes"]))
            current = self.git("rev-parse", "HEAD")
            self.snapshot(current, new)

    def test_legacy_role_cannot_change_after_startup(self):
        from flask import Flask
        from ops.serve import legacy_guard

        app = Flask(__name__)
        app.secret_key = os.urandom(24)
        app.get("/api/projects/manual/export")(lambda: "allowed")
        legacy_guard(app, self.settings, self.manual)
        client = app.test_client()
        for role, status in [("developer", 200), ("annotator", 403)]:
            with client.session_transaction() as session:
                session.update(credential_id="dev", role=role)
            self.assertEqual(client.get("/api/projects/manual/export").status_code, status)

    def test_replacement_requires_explicit_previous_version(self):
        record = self.request()
        self.snapshot(record["base"], {"first": {"root": str(self.inbox), "version": "prior"}})
        with self.assertRaises(ValueError):
            publishing.prepare(self.cfg, record, self.fetch)

    def test_owner_listener_grant_is_pinned_to_one_served_receipt_and_role(self):
        receipt = self.merge(self.request())
        current = self.git("rev-parse", "HEAD")
        original = self.compose()
        self.snapshot(current, original)
        path = Path(self.settings["runtime"]) / "credentials.json"
        creds = publishing.load(path)
        creds["codes"].append(dict(id="preview", role="listener"))
        write(path, creds)
        grant = dict(receipt=receipt.name, code="preview")
        policy = self.cfg["publish"]
        policy["listener_grants"] = {"first": grant, "manual": grant}

        def view():
            write(self.state / "review.json", self.cfg)
            return publishing.restricted(self.settings, original)

        self.assertEqual(view(), original)
        self.activate(receipt)
        self.mark_served(current)
        access = view()
        self.assertEqual(access["manual"], original["manual"])
        self.assertTrue(access["first"]["listener_visible"])
        self.assertEqual(access["first"]["codes"], ["dev", "rate", "preview"])
        self.assertEqual(
            access["first"]["roles"], dict(dev="developer", rate="annotator", preview="listener")
        )
        self.assertEqual(original, publishing.load(self.snapshots / (current + ".json")))
        with patch.dict(grant, receipt="other.json"):
            self.assertEqual(view(), original)
        with patch.dict(policy["projects"]["first"], codes=["dev"], roles={"dev": "developer"}):
            self.assertEqual(view()["first"]["codes"], ["dev"])
        for role in ["annotator", "developer"]:
            creds["codes"][-1]["role"] = role
            write(path, creds)
            self.assertEqual(view(), original)
        creds["codes"].pop()
        write(path, creds)
        self.assertEqual(view(), original)
        creds["codes"].append(dict(id="preview", role="listener"))
        write(path, creds)
        del policy["listener_grants"]
        self.assertEqual(view(), original)

    def test_roles_are_pinned_and_rollback_cannot_widen_access(self):
        runtime = Path(self.settings["runtime"])
        creds = runtime / "credentials.json"
        stored = publishing.load(creds)
        stored["codes"].extend([dict(id="observer", role="listener"), dict(id="other", role="developer")])
        write(creds, stored)
        rule = self.cfg["publish"]["projects"]["first"]
        rule["roles"].update(observer="listener", other="developer")
        rule["codes"].extend(["observer", "other"])
        rule["listener_visible"] = True
        write(self.state / "review.json", self.cfg)
        receipt = self.merge(self.request())
        current = self.git("rev-parse", "HEAD")
        old = self.compose()
        self.snapshot(current, old)
        publishing.check_snapshot(self.settings, self.state / current)
        with patch.dict(rule, codes=["observer"], roles={"observer": "listener"}, listener_visible=False):
            write(self.state / "review.json", self.cfg)
            self.assertEqual(set(publishing.restricted(self.settings, old)), {"manual"})
        write(self.state / "review.json", self.cfg)
        swapped = publishing.load(creds)
        swapped["codes"][0]["role"], swapped["codes"][1]["role"] = "annotator", "developer"
        write(creds, swapped)
        with self.assertRaises(ValueError):
            self.compose()
        write(creds, stored)
        rule.update(
            codes=["dev", "rate"], roles=dict(dev="developer", rate="annotator"), listener_visible=False
        )
        write(self.state / "review.json", self.cfg)
        with self.assertRaises(ValueError):
            publishing.check_snapshot(self.settings, self.state / current, activating=True)
        self.activate(receipt)
        self.mark_served(current)
        updated = publishing.check_snapshot(self.settings, self.state / current)["first"]
        self.git("commit", "--allow-empty", "-qm", "Later")
        self.assertEqual(self.compose(current), old)
        self.assertEqual(updated["codes"], ["dev", "rate"])
        self.assertFalse(updated["listener_visible"])
        self.assertEqual(updated["root"], old["first"]["root"])

        self.assertEqual(publishing.restricted(self.settings, old)["first"], updated)
        # A failed switch restores the prior code with the reduced audience.
        previous = self.state / current
        previous.mkdir()
        new = self.state / self.git("rev-parse", "HEAD")
        new.mkdir()
        self.snapshot(new.name, self.compose(current))
        deploy.switch(self.state / "current", previous)
        self.settings.update(unit="isolated", port=1, backup_dir=str(self.state))
        seen = []

        def probe(port, version):
            active = (self.state / "current").resolve()
            self.assertEqual(active.name, version)
            view = publishing.restricted(self.settings, publishing.load(self.snapshots / (version + ".json")))
            self.assertEqual(view["first"]["codes"], ["dev", "rate"])
            seen.append(version)
            if active == new:
                (runtime / "projects.json").write_text("{")
                raise RuntimeError("simulated startup failure")
            self.assertNotIn("manual", view)

        with (
            patch.object(deploy, "snapshot"),
            patch.object(deploy, "run"),
            patch.object(deploy, "healthy", probe),
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated startup failure"):
                deploy.deploy(self.settings, new, rehearsed=publishing.restricted(self.settings, old))
        self.assertEqual(seen, [new.name, current])
        self.assertEqual((self.state / "current").resolve(), previous)
        self.assertEqual(publishing.load(self.snapshots / (current + ".json")), old)

    def test_replay_after_rollback_only_accepts_the_same_frozen_versions(self):
        self.merge(self.request())
        sha1 = self.git("rev-parse", "HEAD")
        self.snapshot(sha1, self.compose())
        data = self.inbox / "first/batch"
        page = self.code / "evaluations/first/task.json"
        database = Path(self.settings["runtime"]) / "workbench.sqlite3"
        for n in (2, 3):
            pr = 10 + n * 10
            version = f"v{n}"
            base = self.git("rev-parse", "HEAD")
            write(page, dict(publishing.load(page), title=version))
            self.git("commit", "-qam", version)
            head = self.git("rev-parse", "HEAD")
            self.git("update-ref", f"refs/pull/{pr}/head", head)
            self.deliver("first", pr, data, version, f"v{n - 1}")
            record = dict(project="first", repo=REPO, uid="11", head=head, base=base, pr=pr)
            receipt = publishing.load(self.merge(record))
            expected = self.compose(sha1)
            self.snapshot(self.git("rev-parse", "HEAD"), expected)
            self.assertEqual(expected["first"]["version"], version)
            with closing(sqlite3.connect(database)) as db:
                db.execute(
                    "INSERT INTO project_versions VALUES('first',?,?)",
                    (version, receipt["publication"]["fingerprint"]),
                )
                db.commit()
            self.mark_served(self.git("rev-parse", "HEAD"))
            self.assertEqual(self.compose(sha1), expected)
        self.cfg["publish"]["projects"]["first"].update(
            enabled=False, codes=["rate"], roles={"rate": "annotator"}
        )
        write(self.state / "review.json", self.cfg)
        self.assertEqual(self.compose(sha1), expected)
        self.assertEqual(publishing.restricted(self.settings, expected)["first"]["codes"], ["rate"])
        with closing(sqlite3.connect(database)) as db:
            db.execute("UPDATE project_versions SET fingerprint='different' WHERE version='v2'")
            db.commit()
        with self.assertRaises(ValueError):
            self.compose(sha1)

    def test_cached_versions_rechecked_and_multiple_unpublished_batches_refused(self):
        path = self.merge(self.request())
        record = publishing.load(path)
        ref = self.state / self.base
        ref.mkdir()
        (self.state / "current").unlink()
        (self.state / "current").symlink_to(ref)
        publishing.recheck(self.cfg, record)
        with closing(sqlite3.connect(Path(self.settings["runtime"]) / "workbench.sqlite3")) as db:
            db.execute("INSERT INTO project_versions VALUES('first','v1','different')")
            db.commit()
        with self.assertRaises(ValueError):
            publishing.recheck(self.cfg, record)
        with self.assertRaises(ValueError):
            self.compose()
        with closing(sqlite3.connect(Path(self.settings["runtime"]) / "workbench.sqlite3")) as db:
            db.execute("DELETE FROM project_versions")
            db.commit()
        page = self.code / "evaluations/first/task.json"
        page.write_text(page.read_text() + "\n")
        self.git("commit", "-am", "Different release", "-q")
        with self.assertRaises(ValueError):
            self.compose()

    def test_private_manifest_may_not_supersede_reviewed_rules(self):
        record = self.request()
        manifest = self.inbox / "first/batch/manifest.jsonl"
        row = publishing.load(manifest)
        row["steps"] = [dict(listen=[], fields=[dict(id="other", kind="text", label="Other")])]
        lines(manifest, [row])
        self.deliver("first", 12, manifest.parent)
        with self.assertRaises(ValueError):
            publishing.prepare(self.cfg, record, self.fetch)
        spec = dict(root=str(manifest.parent), codes=["dev"], version="v1")
        with self.assertRaises(ValueError):
            publishing.validate(TRUSTED, self.code, "first", spec, 1)
