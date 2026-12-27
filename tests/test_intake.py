"""Use a disposable, owner-only inbox and synthetic audio."""

import fcntl
import stat
import hashlib
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import wave

from ops import intake


def acl(path, *uids, group=0, default=False):
    # Build the Linux format used by setfacl, without requiring the utility on CI.
    mask = 5 if path.is_dir() else 4
    entries = [(1, mask | 2, -1), *((2, 5, uid) for uid in uids), (4, group, -1), (16, mask, -1), (32, 0, -1)]
    raw = struct.pack("<I", 2) + b"".join(struct.pack("<HHi", *entry) for entry in entries)
    os.setxattr(path, "system.posix_acl_default" if default else "system.posix_acl_access", raw)


class IntakeTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        inbox = base / "drop"
        self.root = inbox / "v1"
        self.audio = self.root / "音频"
        for p in (inbox, self.root, self.audio):
            p.mkdir(mode=0o700)
        self.wav = self.audio / "a.WAV"
        with wave.open(str(self.wav), "wb") as stream:
            stream.setparams((1, 2, 24000, 0, "NONE", ""))
            stream.writeframes(bytes(2048))
        self.wav.chmod(0o600)
        self.manifest = self.root / "manifest.jsonl"
        self.target = base / "new"
        head = "b" * 40
        self.args = dict(
            inbox=inbox,
            owner_uid=os.getuid(),
            project="ab",
            pr=2,
            head=head,
            destination=self.target,
            max_bytes=4096,
        )
        self.request = inbox / f"PR-2-{head}.json"
        self.bind()

    def bind(self, n=2, path="音频/a.WAV", **changes):
        tracks = [dict(path=path, role="candidate", id=f"x{i}") for i in range(n)]
        raw = (json.dumps(dict(id="item", tracks=tracks)) + "\n").encode()
        self.manifest.write_bytes(raw)
        self.manifest.chmod(0o600)
        digest = hashlib.sha256(raw + hashlib.sha256(self.wav.read_bytes()).hexdigest().encode() * n)
        obj = dict(
            project="ab", pr=2, head="b" * 40, data="v1", version="v1", count=1, digest=digest.hexdigest()
        )
        self.request.write_text(json.dumps(obj | changes))
        self.request.chmod(0o600)
        return digest.hexdigest()

    def rejected(self, **changes):
        before = set(self.target.parent.iterdir())
        with self.assertRaises(intake.IntakeError) as error:
            intake.freeze(**(self.args | changes))
        self.assertNotIsInstance(error.exception, intake.MissingRequest)
        self.assertNotIn(str(self.target.parent), str(error.exception))
        self.assertEqual(before, set(self.target.parent.iterdir()))

    def test_commit_preserves_a_racing_empty_directory(self):
        original = intake.exclusive_move
        competing = []

        def compete(source, dest):
            dest.mkdir()
            competing.append(dest.stat())
            original(source, dest)

        with patch.object(intake, "exclusive_move", compete), self.assertRaises(intake.IntakeError):
            intake.freeze(**self.args)
        self.assertTrue(os.path.samestat(self.target.stat(), competing[0]))
        self.assertEqual(list(self.target.iterdir()), [])
        self.target.rmdir()
        with patch.object(intake.shutil, "rmtree", side_effect=AssertionError("post-commit cleanup")):
            self.assertEqual(intake.freeze(**self.args)["count"], 1)

    def test_no_scratch_in_delegated_or_indirect_output(self):
        ancestor = self.target.parent / "parent"
        ancestor.mkdir(mode=0o700)
        out = ancestor / "out"
        out.mkdir(mode=0o700)
        link = ancestor.with_name("alias")
        link.symlink_to(ancestor)
        with patch.object(tempfile, "mkdtemp") as create:
            self.rejected(destination=link / "out/data")
            ancestor.chmod(0o770)
            self.rejected(destination=out / "data")
            ancestor.chmod(0o700)
            for default in (False, True):
                acl(out, os.getuid() + 1000, default=default)
                self.rejected(destination=out / "data")
                from ops.retention import directory

                out.chmod(0o700)
                self.assertEqual(directory(out), out)
                self.rejected(destination=out / "data")
                os.removexattr(out, "system.posix_acl_default" if default else "system.posix_acl_access")
                out.chmod(0o700)
            create.assert_not_called()
            self.assertEqual(list(out.iterdir()), [])

    def test_embedded_nul_in_destination_never_reaches_native_api(self):
        with patch.object(tempfile, "mkdtemp") as create:
            self.rejected(destination=self.target.with_name("release\x00suffix"))
            create.assert_not_called()
        self.assertFalse(self.target.with_name("release").exists())

    def test_named_source_replacement_is_never_opened_for_io(self):
        original = os.open
        swapped = []

        def replace(name, flags, *a, **kw):
            if name == self.wav.name:
                self.assertTrue(flags & os.O_PATH)
                fd = original(name, flags, *a, **kw)
                self.wav.rename(self.wav.with_name("saved"))
                os.mkfifo(self.wav, 0o600)
                swapped.append(name)
                return fd
            return original(name, flags, *a, **kw)

        with patch.object(os, "open", side_effect=replace):
            self.rejected()
        self.assertEqual(swapped, [self.wav.name])

    def test_nonprivate_output_and_parent_exchange(self):
        parent = self.target.parent / "out"
        parent.mkdir(mode=0o700)
        self.target = parent / "result"
        self.args["destination"] = self.target
        parent.chmod(0o770)
        self.rejected()
        parent.chmod(0o700)
        real = intake.exclusive_move
        old = parent.with_name("old")

        def exchange(src, dst):
            parent.rename(old)
            parent.mkdir(mode=0o700)
            (parent / src.name).mkdir()
            (parent / src.name / "unrelated").write_text("other")
            real(src, dst)

        with (
            patch.object(intake, "exclusive_move", side_effect=exchange),
            self.assertRaises(intake.UnconfirmedCopy),
        ):
            intake.freeze(**self.args)
        self.assertFalse(self.target.exists())
        self.assertEqual(next(parent.glob("*/unrelated")).read_text(), "other")
        self.assertEqual((old / "result/manifest.jsonl").read_bytes(), self.manifest.read_bytes())

    def test_metadata_capacity_required_before_any_outputs(self):
        for field in ("f_favail", "f_bavail"):
            with patch.object(os, "statvfs") as disk:
                disk.return_value.f_favail = disk.return_value.f_bavail = 1000000
                disk.return_value.f_frsize = 4096
                setattr(disk.return_value, field, 30)
                with patch.object(Path, "write_bytes") as write, patch.object(tempfile, "mkdtemp") as create:
                    self.rejected()
                    write.assert_not_called()
                    create.assert_not_called()

    def test_wave_without_filename_suffix(self):
        self.wav = self.wav.rename(self.audio / "voice")
        self.bind(path="音频/voice")
        self.assertEqual(intake.freeze(**self.args)["count"], 1)
        self.assertEqual((self.target / "音频/voice").read_bytes(), self.wav.read_bytes())

    def test_truncated_audio_and_duplicate_ids_rejected_before_any_promotion(self):
        valid = self.wav.read_bytes()
        bad_bits = valid[:34] + struct.pack("<H", 12) + valid[36:]
        bad_chunk = valid[:12] + b"JUNK" + struct.pack("<I", 2**32 - 1) + valid[20:]
        excessive = valid[:12] + (b"JUNK" + bytes(4)) * 1025 + valid[12:]
        excessive = excessive[:4] + struct.pack("<I", len(excessive) - 8) + excessive[8:]
        for bad in (valid[:-2], bad_bits, bad_chunk, excessive):
            self.wav.write_bytes(bad)
            self.bind()
            self.rejected()
        self.wav.write_bytes(valid)
        self.bind()
        raw = self.manifest.read_bytes() * 2
        self.manifest.write_bytes(raw)
        request = json.loads(self.request.read_text())
        digest = hashlib.sha256(raw + hashlib.sha256(valid).hexdigest().encode() * 4)
        self.request.write_text(json.dumps(dict(request, count=2, digest=digest.hexdigest())))
        self.rejected()
        self.bind()
        self.assertEqual(intake.freeze(**self.args)["count"], 1)

    def test_original_descriptors_synced_before_commit(self):
        real = os.fsync
        writes = []

        def sync(fd):
            st = os.fstat(fd)
            if stat.S_ISREG(st.st_mode):
                self.assertEqual(fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE, os.O_WRONLY)
                writes.append(st.st_size)
                if len(writes) == 2:
                    raise OSError("asynchronous write failure")
            real(fd)

        with patch.object(os, "fsync", side_effect=sync):
            self.rejected()
        self.assertEqual(writes, [self.manifest.stat().st_size, self.wav.stat().st_size])

    def test_sync_failure_before_and_after_the_move(self):
        with patch.object(os, "fsync", side_effect=OSError):
            self.rejected()
        with patch.object(intake, "sync_directory", side_effect=OSError):
            with self.assertRaises(intake.UnconfirmedCopy):
                intake.freeze(**self.args)
        self.assertEqual((self.target / "音频/a.WAV").read_bytes(), self.wav.read_bytes())
        with self.assertRaises(intake.IntakeError):
            intake.freeze(**self.args)
        intake.exclusive_move(self.target, self.target.with_name("unconfirmed"))
        self.assertEqual(intake.freeze(**self.args)["count"], 1)

    def test_interrupted_copy_can_be_quarantined_and_retried_offline(self):
        # A hard stop cannot run finally. The offline operator moves only the
        # interrupted scratch directory, never an active package or the source.
        saved = self.target.with_name("previous-release")
        saved.write_text("untouched")
        pid = os.fork()
        if not pid:
            with patch.object(intake, "exclusive_move", side_effect=lambda *a: os._exit(15)):
                try:
                    intake.freeze(**self.args)
                except BaseException:
                    os._exit(2)
            os._exit(0)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 15)
        self.assertFalse(self.target.exists())
        (pending,) = self.target.parent.glob(".wb-upload-*")
        archive = saved.with_name("quarantine")
        intake.exclusive_move(pending, archive)
        self.assertEqual(intake.freeze(**self.args)["count"], 1)
        self.assertEqual(saved.read_text(), "untouched")
        self.assertEqual((archive / "manifest.jsonl").read_bytes(), self.manifest.read_bytes())

    def test_frozen_copy_and_repeated_reference(self):
        (self.root / "private.txt").write_text("ignored")
        digest = self.bind()
        wav = self.wav.read_bytes()
        self.assertEqual(
            intake.freeze(**self.args), dict(root=str(self.target), version="v1", count=1, digest=digest)
        )
        self.wav.write_bytes(b"changed")
        self.assertEqual((self.target / "音频/a.WAV").read_bytes(), wav)
        self.assertFalse((self.target / "private.txt").exists())
        self.rejected()

    @unittest.skipUnless(hasattr(os, "O_PATH"), "Needs Linux path descriptors")
    def test_ancestors_may_be_search_only_but_not_links(self):
        parent = self.target.parent / "private-parent"
        parent.mkdir(mode=0o700)
        inbox = self.args["inbox"].rename(parent / "drop")
        alias = parent.with_name("alias")
        alias.symlink_to(parent)
        self.addCleanup(parent.chmod, 0o700)
        parent.chmod(0o100)
        self.rejected(inbox=alias / "drop")
        if os.geteuid() != 0:
            inbox.chmod(0o100)
            self.rejected(inbox=inbox)
            inbox.chmod(0o700)
        self.assertEqual(intake.freeze(**(self.args | {"inbox": inbox}))["count"], 1)

    def test_disappearing_request_is_an_integrity_failure(self):
        initial = os.stat

        def remove(name, *a, **kw):
            if name == self.request.name:
                self.request.unlink()
            return initial(name, *a, **kw)

        with patch.object(os, "stat", side_effect=remove):
            with self.assertRaises(intake.IntakeError) as error:
                intake.freeze(**self.args)
        self.assertNotIsInstance(error.exception, intake.MissingRequest)
        self.assertFalse(self.request.exists() or self.target.exists())

    def test_outer_close_error_preserves_an_unconfirmed_copy(self):
        close = os.close
        synced = []

        def finish(fd):
            close(fd)
            if fd in synced:
                raise OSError("directory close failed")

        with (
            patch.object(intake, "sync_directory", side_effect=synced.append),
            patch.object(os, "close", side_effect=finish),
        ):
            with self.assertRaises(intake.UnconfirmedCopy):
                intake.freeze(**self.args)
        self.assertEqual((self.target / "manifest.jsonl").read_bytes(), self.manifest.read_bytes())
        self.rejected()

    def test_exact_request_and_quota(self):
        with self.assertRaises(intake.MissingRequest):
            intake.freeze(**(self.args | {"head": "c" * 40}))
        self.rejected(owner_uid=os.getuid() + 1)
        self.rejected(max_bytes=2000)
        for change in [
            dict(pr=3),
            dict(head="c" * 40),
            dict(project="other"),
            dict(codes=[]),
            dict(count=2),
            dict(count=True),
            dict(data="."),
            dict(version="../v"),
            dict(replace_version="v1"),
            dict(replace_version="../v"),
            dict(replace_version=None),
            dict(n=10),
        ]:
            with self.subTest(change=change):
                self.bind(**change)
                self.rejected()
        self.bind()
        self.wav.write_bytes(self.wav.read_bytes() + b"changed")
        self.rejected()

    def test_only_owner_and_exact_service_may_read(self):
        inbox = self.args["inbox"]
        service = os.getuid() + 10000
        for path in (inbox, self.request, self.root, self.audio, self.manifest, self.wav):
            acl(path, service)
        with patch.object(intake, "os", SimpleNamespace(**(vars(os) | {"getuid": lambda: service}))):
            self.rejected()  # no default ACL for fresh requests
            acl(inbox, service, default=True)
            for users, group in [([service], 4), ([service + 1], 0), ([service, service + 1], 0)]:
                acl(self.wav, *users, group=group)
                self.rejected()
            acl(self.wav, service)
            self.assertEqual(intake.freeze(**self.args)["count"], 1)

    @unittest.skipUnless(
        os.environ.get("WORKBENCH_DISPOSABLE_UID_TEST") == "1" and os.geteuid() == 0,
        "opt-in only inside a disposable Linux container with a private user namespace",
    )
    def test_cross_account_kernel_access(self):
        # Run only in a disposable Unix test environment with multiple UIDs.
        # The reader drops all groups and both real and effective IDs.
        uid, service = 61001, 61002
        mapping = Path("/proc/self/uid_map").read_text().splitlines()
        if len(mapping) != 1:
            self.skipTest("requires one private user namespace mapping")
        start, outer, count = map(int, mapping[0].split())
        if start != 0 or outer == 0 or not 61004 <= count <= 65536:
            self.skipTest("requires a dedicated subordinate UID range")
        inbox = self.args["inbox"]
        base = inbox.parent
        base.chmod(0o700)
        out = base / "service"
        out.mkdir(mode=0o700)
        os.chown(out, service, service)
        for p in (inbox, self.request, self.root, self.audio, self.manifest, self.wav):
            os.chown(p, uid, uid)
            acl(p, service)
        acl(inbox, service, default=True)
        # A private service-owned search-only parent is also a supported
        # layout. Ownership checks on the inbox itself remain unchanged.
        parent = base / "incoming"
        parent.mkdir(mode=0o711)
        parent.chmod(0o711)
        os.chown(parent, service, service)
        subpath = self.wav.relative_to(inbox)
        self.args["inbox"] = inbox.rename(parent / "drop")
        self.wav = self.args["inbox"] / subpath
        for extra in (True, False):
            acl(self.wav, *([service, service + 1] if extra else [service]))
            base.chmod(0o711)
            target = out / "data"
            pid = os.fork()
            if not pid:
                try:
                    os.setgroups([])
                    os.setgid(service)
                    os.setuid(service)
                    intake.freeze(**dict(self.args, owner_uid=uid, destination=target))
                except intake.IntakeError:
                    os._exit(1)
                except BaseException:
                    os._exit(2)
                os._exit(0)
            self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), int(extra))
            base.chmod(0o700)
            self.assertEqual(target.exists(), not extra)

    def test_bad_paths_links_permissions_and_fifo(self):
        for path in ["../a.wav", "/audio/a.wav", "音频//a.WAV", "音频/./a.WAV", "音频/../音频/a.WAV"]:
            self.bind(path=path)
            self.rejected()
        self.bind()
        for p in (self.args["inbox"], self.request, self.root, self.audio, self.manifest, self.wav):
            with self.subTest(p=p):
                mode = p.stat().st_mode
                p.chmod(mode | 0o004)
                self.rejected()
                p.chmod(mode | 0o020)
                self.rejected()
                p.chmod(mode)
                other = p.with_name("original")
                p.rename(other)
                p.symlink_to(other)
                self.rejected()
                p.unlink()
                other.rename(p)
        (self.audio / "alias").hardlink_to(self.wav)
        self.rejected()
        self.wav.unlink()
        os.mkfifo(self.wav, 0o600)
        self.rejected()

    def test_copy_permissions_are_independent_of_umask(self):
        self.addCleanup(os.umask, os.umask(0o022))
        intake.freeze(**self.args)
        for p in [self.target, *self.target.rglob("*")]:
            self.assertEqual(p.stat().st_mode & 0o777, 0o700 if p.is_dir() else 0o600)

    def test_operator_stages_only_validated_copies(self):
        from ops import retention

        state = self.target.parent / "private"
        for p in [state, state / "review-state", state / "bindings", state / "vault"]:
            p.mkdir(mode=0o700)
        self.addCleanup(os.umask, os.umask(0o077))
        rule = dict(inbox=str(self.args["inbox"]), enabled=True, owner_uid=os.getuid(), max_bytes=4096)
        access = dict(
            codes=["example", "admin"],
            roles={"example": "annotator", "admin": "developer"},
            listener_visible=False,
        )
        rule.update(access)
        cfg = dict(
            state=str(state / "review-state"), publish=dict(vault=str(state / "vault"), projects={"ab": rule})
        )
        (state / "deploy.json").write_text(json.dumps(dict(runtime=str(state), state=str(state))))
        (state / "projects.json").write_text("{}")
        (state / "review.json").write_text(json.dumps(cfg))
        trusted = Path(__file__).resolve().parents[1]

        def stage(limit=5, prev=None):
            def page(folder, data):
                p = folder / "evaluations" / "ab"
                p.mkdir(parents=True)
                question = dict(id="value", kind="scale", min=1, max=limit, label="感受")
                (p / "task.json").write_text(
                    json.dumps(dict(title="合成", steps=[dict(listen=["candidate"], fields=[question])]))
                )
                return dict(
                    root=data["root"],
                    version=data["version"],
                    **access,
                    receipt="2-" + "a" * 40 + "-" + "b" * 40 + ".json",
                ), "f" * 40

            return intake.stage_submission(cfg, rule, "ab", 2, "b" * 40, trusted, prev, page)

        for args in [dict(prev="unrelated"), dict(limit=1)]:
            with self.assertRaises(ValueError):
                stage(**args)
        self.assertEqual(list((state / "vault").iterdir()), [])
        receipt = stage()
        package = Path(receipt["spec"]["root"])
        self.assertTrue(retention.owned(package))
        self.assertEqual(receipt["fingerprint"], receipt["spec"]["expected_fingerprint"])
        self.assertEqual((package / "音频/a.WAV").read_bytes(), self.wav.read_bytes())
        self.assertFalse((state / "bindings/ab.json").exists())
