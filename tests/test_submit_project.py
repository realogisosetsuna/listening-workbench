"""Offline author submissions use a disposable local commit and synthetic audio."""

from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
import io
import json
import os
import shutil
from pathlib import Path
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from run import lines, sample
from scripts import submit_project as cli


def acl(path, *uids, group=0, default=False):
    # Build the Linux format used by setfacl, without requiring the utility on CI.
    mask = 5 if path.is_dir() else 4
    entries = [(1, mask | 2, -1), *((2, 5, uid) for uid in uids), (4, group, -1), (16, mask, -1), (32, 0, -1)]
    raw = struct.pack("<I", 2) + b"".join(struct.pack("<HHi", *entry) for entry in entries)
    os.setxattr(path, "system.posix_acl_default" if default else "system.posix_acl_access", raw)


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
        captured = io.StringIO()
        with redirect_stdout(captured), redirect_stderr(captured):

            def offline():
                cli.submit("demo", 12, inbox or self.inbox, data or self.data, version, previous)

            if ok:
                offline()
            else:
                with self.assertRaises((ValueError, OSError, KeyError)):
                    offline()
        self.assertNotIn(self.inbox.name, captured.getvalue())
        self.assertNotIn(self.data.name, captured.getvalue())

    def test_invalid_questions_do_not_claim_commit(self):
        track = dict(id="t", role="target", path=self.wav.name)
        item = dict(id="a", tracks=[track])
        for rows in (
            [item, item],
            [dict(item, id="tie")],
            [dict(item, extra=True)],
            [dict(item, tracks=[track, track])],
            [dict(item, tracks=[dict(track, id="prototype")])],
            [dict(item, tracks=[dict(track, extra=True)])],
            [dict(item, tracks=[track, dict(track, id="other", role="unknown")])],
            [dict(item, tracks=[{"id": "missing", "role": "target"}])],
            [dict(item, tracks=[dict(track, path=None)])],
        ):
            lines(self.manifest, rows)
            self.invoke()
            self.assertEqual(list(self.inbox.iterdir()), [self.data])
        self.make_rows(self.wav.name)
        self.invoke(ok=True)
        self.assertTrue(self.target.exists())

    def test_reject_bare_cr_before_claiming_head(self):
        raw = self.manifest.read_bytes()
        self.manifest.write_bytes(raw.replace(b"{", b"{\r", 1))
        self.invoke()
        self.assertFalse(self.target.exists())
        self.manifest.write_bytes(raw.replace(b"\n", b"\r\n"))
        self.invoke(ok=True)

    def test_misdeclared_pcm_can_be_fixed_at_same_commit(self):
        raw = self.wav.read_bytes()
        forged = bytearray(raw)
        struct.pack_into("<H", forged, 34, 12)  # wave rounds 12 bits to two bytes
        self.wav.write_bytes(forged)
        self.invoke()
        self.assertEqual(list(self.inbox.iterdir()), [self.data])
        self.wav.write_bytes(raw)
        self.invoke(ok=True)
        self.assertTrue(self.target.exists())

    def test_budget_counts_unique_files_and_all_references(self):
        self.assertEqual(cli.MAX_BYTES, 1 << 30)
        size = self.wav.stat().st_size
        budget = size + self.manifest.stat().st_size
        with patch.object(cli, "MAX_BYTES", budget - 1):
            self.invoke()
        track = dict(id="t", role="target", path=self.wav.name)
        lines(self.manifest, [dict(id=str(n), tracks=[track]) for n in range(5)])
        with patch.object(cli, "MAX_BYTES", size + self.manifest.stat().st_size):
            self.invoke()
        self.assertFalse(self.target.exists())
        self.make_rows(self.wav.name)
        with patch.object(cli, "MAX_BYTES", budget):
            self.invoke(ok=True)
        self.assertTrue(self.target.exists())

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

    def shared(self, uid):
        for path in (self.inbox, self.data, self.manifest, self.wav):
            acl(path, uid)
        acl(self.inbox, uid, default=True)

    def test_replaced_commit(self):
        self.task.write_bytes(self.task.read_bytes() + b"\n")

        def git(*args):
            return (
                subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=self.code)
                .decode()
                .strip()
            )

        git("add", "evaluations")
        alternate = git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit-tree",
            git("write-tree"),
            "-m",
            "alternative",
        )
        git("replace", self.head, alternate)
        self.assertEqual(git("status", "--porcelain"), "")
        self.invoke()
        self.assertFalse(self.target.exists())

    def test_hidden_entry_for_current_commit(self):
        service = os.getuid() + 10000
        self.shared(service)
        self.inbox.parent.chmod(0o711)
        args = [
            "submit_project",
            "--service-user",
            "operator",
            "--pr",
            "12",
            "--project",
            "demo",
            "--version",
            "v1",
        ]
        with (
            patch.object(sys, "argv", args),
            patch.object(cli.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=service, pw_gid=service)),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(cli.getpass, "getpass", side_effect=[str(self.inbox), str(self.data)]),
            redirect_stdout(io.StringIO()),
        ):
            cli.main()
        result = json.loads(self.target.read_bytes())
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["head"], self.head)

    def test_named_reader_and_interruption_after_rename(self):
        service = os.getuid() + 10000
        identity = self.enterContext(
            patch.object(cli.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=service, pw_gid=service))
        )

        def shared():
            cli.submit("demo", 12, self.inbox, self.data, "v1", service_user="operator")

        self.inbox.parent.chmod(0o711)
        for path in (self.inbox, self.data, self.manifest, self.wav):
            acl(path, service)
        with self.assertRaises(ValueError):
            shared()
        acl(self.inbox, service, default=True)
        acl(self.wav, service + 1)
        with self.assertRaises(ValueError):
            shared()
        acl(self.wav, service)
        identity.return_value.pw_uid = service + 1
        with self.assertRaises(ValueError):
            shared()
        self.assertFalse(self.target.exists())
        identity.return_value.pw_uid = service
        self.inbox.parent.chmod(0o700)
        with self.assertRaises(cli.RequestError):
            shared()
        self.assertFalse(self.target.exists())
        acl(self.inbox.parent, service)
        with patch.object(os, "fsync", side_effect=[None, OSError()]), self.assertRaises(OSError):
            shared()
        self.assertEqual(self.target.stat().st_nlink, 1)
        self.assertEqual(cli.reader(self.target, self.target.stat()), service)
        with redirect_stdout(io.StringIO()):
            shared()

    def test_isolated_independent_tools_never_import_candidate_modules(self):
        script = Path(cli.__file__).resolve()
        marker = self.code / "imported"
        for package in ("core", "ops"):
            path = self.code / package
            path.mkdir()
            (path / "__init__.py").write_text("open('imported', 'w').close()")
        local = self.code / "scripts" / script.name
        local.parent.mkdir()
        shutil.copyfile(script, local)

        def execute(*args, pipe=None):
            return subprocess.run(
                [sys.executable, *args],
                input=pipe,
                cwd=self.code,
                env=dict(os.environ, PYTHONPATH=str(self.code)),
                capture_output=True,
                timeout=30,
            ).returncode

        self.assertNotEqual(execute("-B", script, "--help"), 0)
        self.assertNotEqual(execute("-IB", local, "--help"), 0)
        self.assertEqual(execute("-IB", script, "--help"), 0)
        self.assertNotIn("--inbox", Path(cli.__file__).read_text())
        self.assertNotIn("--data", Path(cli.__file__).read_text())
        service = os.getuid() + 10000
        self.shared(service)
        self.inbox.parent.chmod(0o711)
        wrapper = f"""
import os,pwd,runpy,sys,types
pwd.getpwnam=lambda _: types.SimpleNamespace(pw_uid={service},pw_gid={service})
os.getgrouplist=lambda name, group: [group]
sys.argv=sys.argv[1:]
runpy.run_path(sys.argv[0],run_name="__main__")
"""
        self.assertEqual(
            execute(
                "-IB",
                "-c",
                wrapper,
                script,
                "--project",
                "demo",
                "--pr",
                "12",
                "--service-user",
                "operator",
                "--version",
                "v1",
                "--paths-stdin",
                pipe=f"{self.inbox}\n{self.data}\n".encode(),
            ),
            0,
        )
        self.assertTrue(self.target.exists())
        self.assertFalse(marker.exists())

    def test_private_file_replaced_during_descriptor_validation(self):
        original = cli.checked_fd
        for victim in (self.manifest, self.wav):
            stamp = victim.stat()
            replaced = []

            def swap(fd, service, directory):
                result = original(fd, service, directory)
                if not replaced and os.path.samestat(stamp, os.fstat(fd)):
                    other = self.inbox / "substitute"
                    other.write_bytes(victim.read_bytes())
                    other.chmod(0o640)
                    other.replace(victim)
                    replaced.append(True)
                return result

            with patch.object(cli, "checked_fd", side_effect=swap):
                self.invoke()
            self.assertTrue(replaced)
            self.assertFalse(self.target.exists())
            victim.chmod(0o600)

    def test_swapped_data_directory_after_read(self):
        original = cli.pcm

        def swap(raw):
            old = self.data.rename(self.inbox / "old")
            shutil.copytree(old, self.data)
            return original(raw)

        with patch.object(cli, "pcm", side_effect=swap) as called:
            self.invoke()
            called.assert_called_once()
        self.assertFalse(self.target.exists())

    def test_group_readable_inbox_is_rejected(self):
        self.inbox.chmod(0o750)
        self.invoke()
        self.assertFalse(self.target.exists())

    def test_explicit_replacement(self):
        for invalid in ("v2", "tie", "../invalid"):
            self.invoke(version="v2", previous=invalid)
        self.assertFalse(self.target.exists())
        self.invoke(ok=True, version="v2", previous="v1")
        result = json.loads(self.target.read_bytes())
        self.assertEqual((result["version"], result["replace_version"]), ("v2", "v1"))

    def test_no_external_git_monitors_and_swapped_inbox(self):
        marker = self.code / "called"
        hook = self.code / "monitor"
        hook.write_text("#!/bin/sh\ntouch called\n")
        hook.chmod(0o700)
        subprocess.check_call(["git", "config", "core.fsmonitor", str(hook)], cwd=self.code)
        subprocess.check_call(["git", "config", "filter.private.clean", str(hook)], cwd=self.code)
        (self.code / ".gitattributes").write_text("*.json filter=private\n")
        self.task.touch()
        old = cli.publish
        displaced = self.inbox.parent / "displaced"

        def swap(*args):
            self.inbox.rename(displaced)
            self.inbox.mkdir(mode=0o700)
            old(*args)

        with patch.object(cli, "publish", side_effect=swap) as attempted:
            self.invoke()
            attempted.assert_called_once()
        self.assertFalse(marker.exists())
        self.assertFalse(self.target.exists())
        self.assertFalse((displaced / self.target.name).exists())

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
        (self.data / "not-a-wav.mp3").write_bytes(b"not audio")
        self.invoke()
        (self.data / "not-a-wav.mp3").unlink()
        self.make_rows(self.wav.name)
        self.wav.chmod(0o644)
        self.invoke()
        self.wav.chmod(0o600)
        self.wav.write_bytes(b"incomplete")
        self.invoke()
        self.assertFalse(self.target.exists())
