"""Offline author submissions use a disposable local commit and synthetic audio."""

from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ops.intake import freeze
from run import lines, sample
from scripts import submit_project as cli
from tests.test_intake import acl


class SubmitProjectTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.code = tmp / "checkout"
        self.task = self.code / "evaluations" / "demo" / "task.json"
        self.task.parent.mkdir(parents=True)
        self.task.write_bytes((cli.ROOT / "evaluations/single/task.json").read_bytes())
        self.enterContext(patch.object(cli, "ROOT", self.code))

        def git(*args):
            return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=self.code)

        git("init", "-q")
        git("add", "evaluations")
        git(
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "user.name=Test",
            "commit",
            "-qm",
            "Demo",
            "--no-gpg-sign",
        )
        self.head = git("rev-parse", "HEAD").decode().strip()
        self.inbox = tmp / "private-inbox"
        self.data = self.inbox / "pack-v1"
        self.inbox.mkdir(mode=0o700)
        self.data.mkdir(mode=0o700)
        self.wav = self.data / "target.WAV"
        sample(self.wav, 400)
        self.wav.chmod(0o600)
        self.manifest = self.data / "manifest.jsonl"
        self.make_rows(self.wav.name)
        self.target = self.inbox / f"PR-12-{self.head}.json"

    def make_rows(self, path):
        lines(
            self.manifest, [dict(id=n, tracks=[dict(id="t", role="target", path=path)]) for n in ("a", "b")]
        )
        self.manifest.chmod(0o600)

    def invoke(self, *, ok=False, inbox=None, data=None, version="v1", previous=None):
        args = [
            "submit_project",
            "--pr",
            "12",
            "--project",
            "demo",
            "--inbox",
            str(inbox or self.inbox),
            "--data",
            str(data or self.data),
            "--version",
            version,
        ]
        if previous is not None:
            args.extend(["--replace-version", previous])
        captured = io.StringIO()
        with patch.object(sys, "argv", args), redirect_stdout(captured), redirect_stderr(captured):
            if ok:
                cli.main()
            else:
                with self.assertRaises(SystemExit) as failure:
                    cli.main()
                self.assertNotEqual(failure.exception.code, 0)
        self.assertNotIn(self.inbox.name, captured.getvalue())
        self.assertNotIn(self.data.name, captured.getvalue())

    def test_atomic_claim_replay_and_conflict(self):
        self.invoke(ok=True)
        digest = sha256(self.manifest.read_bytes() + sha256(self.wav.read_bytes()).hexdigest().encode() * 2)
        expected = dict(
            pr=12,
            head=self.head,
            project="demo",
            count=2,
            version="v1",
            data=self.data.name,
            digest=digest.hexdigest(),
        )
        self.assertEqual(json.loads(self.target.read_text()), expected)
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.target.stat().st_nlink, 1)
        self.invoke(ok=True)
        self.invoke(version="v2")
        self.assertEqual(json.loads(self.target.read_text()), expected)

    def test_hidden_entry_and_reader_agree(self):
        args = ["submit_project", "--pr", "12", "--project", "demo", "--version", "v1"]
        with (
            patch.object(sys, "argv", args),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(cli.getpass, "getpass", side_effect=[str(self.inbox), str(self.data)]),
            redirect_stdout(io.StringIO()),
        ):
            cli.main()
        result = freeze(
            inbox=self.inbox,
            owner_uid=os.getuid(),
            project="demo",
            pr=12,
            head=self.head,
            destination=self.inbox.parent / "frozen",
            max_bytes=1 << 20,
        )
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["digest"], json.loads(self.target.read_bytes())["digest"])

    def test_named_reader_and_interruption_after_rename(self):
        service = os.getuid() + 10000
        for path in (self.inbox, self.data, self.manifest, self.wav):
            acl(path, service)
        self.invoke()  # no default ACL
        acl(self.inbox, service, default=True)
        acl(self.wav, service + 1)
        self.invoke()
        self.assertFalse(self.target.exists())
        acl(self.wav, service)
        with patch.object(os, "fsync", side_effect=[None, OSError()]):
            self.invoke()
        self.assertEqual(self.target.stat().st_nlink, 1)
        self.assertEqual(cli.reader(self.target, self.target.stat()), service)
        self.invoke(ok=True)

    def test_group_readable_inbox_is_rejected(self):
        self.inbox.chmod(0o750)
        self.invoke()
        self.assertFalse(self.target.exists())

    def test_explicit_replacement(self):
        for invalid in ("v2", "tie", "../invalid"):
            self.invoke(version="v2", previous=invalid)
        self.assertFalse(self.target.exists())
        self.invoke(ok=True, version="v2", previous="v1")
        result = freeze(
            inbox=self.inbox,
            owner_uid=os.getuid(),
            project="demo",
            pr=12,
            head=self.head,
            destination=self.inbox.parent / "frozen",
            max_bytes=1 << 20,
        )
        self.assertEqual((result["version"], result["replace_version"]), ("v2", "v1"))

    def test_dirty_or_untracked_page(self):
        original = self.task.read_bytes()
        self.task.write_bytes(original + b"\n")
        self.invoke()
        self.task.write_bytes(original)
        self.task.with_name("page.js").write_text("// Pending")
        self.invoke()
        self.assertFalse(self.target.exists())

    def test_paths_permissions_and_wav_fail_closed(self):
        self.invoke(data=self.inbox)
        self.invoke(data=self.code)
        self.invoke(inbox=self.code, data=self.task.parent)
        link = self.inbox / "linked"
        link.symlink_to(self.data)
        self.invoke(data=link)
        (self.data / "linked.wav").symlink_to(self.wav)
        for path in ("linked.wav", str(self.wav), "../target.WAV", "not-a-wav.mp3"):
            self.make_rows(path)
            self.invoke()
        self.wav.rename(self.data / "not-a-wav.mp3")
        self.invoke()
        (self.data / "not-a-wav.mp3").rename(self.wav)
        self.make_rows(self.wav.name)
        self.wav.chmod(0o644)
        self.invoke()
        self.wav.chmod(0o600)
        self.wav.write_bytes(b"incomplete")
        self.invoke()
        self.assertFalse(self.target.exists())
