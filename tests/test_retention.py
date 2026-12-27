"""Temporary private packs only, with synthetic records and snapshots."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import shutil
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from ops import retention as r


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state, self.snap, self.vault = [self.base / p for p in ("review-state", "bindings", "vault")]
        for path in self.state, self.snap, self.vault:
            path.mkdir(mode=0o700)
        for i, name in enumerate(("current", "previous"), 1):
            release = self.base / "releases" / f"{i:040x}"
            release.mkdir(parents=True)
            (self.base / name).symlink_to(release)
            (self.snap / (release.name + ".json")).write_text("{}")
        self.projects = self.base / "runtime/projects.json"
        self.projects.parent.mkdir(mode=0o700)
        self.projects.write_text("{}")
        (self.base / "deploy.json").write_text(
            json.dumps(dict(state=str(self.base), runtime=str(self.projects.parent)))
        )
        self.cfg = dict(state=self.state, publish=dict(vault=str(self.vault)))
        self.now = time.time()

    def age(self, path, days):
        timestamp = self.now - days * r.DAY
        os.utime(path, (timestamp, timestamp))
        return path

    def pack(self, n, days=4):
        p = self.vault / f"wbpack-{n:032x}"
        p.mkdir(mode=0o700)
        (p / "manifest.jsonl").write_bytes(b"{}")
        (p / "audio").mkdir(mode=0o700)
        (p / "audio/q.wav").write_bytes(b"12345678")
        r.claim(p)
        return self.age(p, days)

    def record(self, n, pack, stage, days=4):
        f = self.state / f"{n}-{'a' * 40}-{'b' * 40}.json"
        record = dict(stage=stage, publication={"spec": {"root": str(pack)}})
        if stage == "pending-checks":
            record["created"] = self.now - days * r.DAY
        f.write_text(json.dumps(record))
        return self.age(f, days)

    def submit(self):
        with r.staging(self.cfg, 10) as (path, verify):
            self.assertTrue(r.owned(path))
            data = path / "data"
            data.mkdir()
            (data / "manifest.jsonl").write_bytes(b"{}")
            (data / "q.wav").write_bytes(b"12345678")
            self.assertFalse(r.owned(data))
            before = data.stat()
            pack = r.finish_copy(path, verify)
            self.assertTrue(os.path.samestat(before, pack.stat()) and r.owned(pack))
        self.assertFalse(path.exists())
        return pack

    def test_uncertain_inner_freeze_is_quarantined(self):
        from tests.test_intake import IntakeTests
        from ops import intake

        fixture = IntakeTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        with self.assertRaises(intake.UnconfirmedCopy), r.staging(self.cfg, 4096) as (path, verify):
            with patch.object(intake, "sync_directory", side_effect=OSError()):
                intake.freeze(**dict(fixture.args, destination=path / "data"))
        self.assertEqual(list(r.inventory(self.cfg)), [path])
        self.assertTrue((path / "data/manifest.jsonl").is_file())
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, r.LIMIT)
        with self.assertRaises(OSError):
            r.finish_copy(path, lambda: None)

    def test_failed_directory_sync_never_hands_out_the_pack(self):
        sync = os.fsync
        seen = []

        def fail(fd):
            seen.append(os.fstat(fd).st_ino)
            if len(seen) == 3:
                raise OSError("sync")
            sync(fd)

        with patch.object(r.os, "fsync", fail), self.assertRaises(OSError):
            self.submit()
        (pack,) = self.vault.iterdir()
        self.assertEqual(seen[:2], [pack.stat().st_ino, self.vault.stat().st_ino])
        self.assertTrue(r.owned(pack))
        self.assertEqual(list(r.inventory(self.cfg)), [pack])

    def test_admission_lock_covers_copy_and_promotion(self):
        with patch.object(r, "LIMIT", 15), ThreadPoolExecutor(1) as pool:
            original = r.check_capacity

            def during_admission(*args):
                original(*args)
                with self.assertRaises(BlockingIOError):
                    pool.submit(self.submit).result(timeout=5)

            with patch.object(r, "check_capacity", side_effect=during_admission):
                pack = self.submit()
            with self.assertRaises(ValueError):
                self.submit()
            self.assertEqual(list(self.vault.iterdir()), [pack])
            self.age(pack, 2)
            with self.assertRaises(ValueError):
                r.check_capacity(self.cfg, 10)
            self.assertTrue(pack.exists())

    def test_replaced_storage_lock_blocks_finalization(self):
        with r.staging(self.cfg, 2) as (folder, verify):
            (folder / "data").mkdir()
            (folder / "data/manifest.jsonl").write_bytes(b"{}")
            (self.state.parent / "staging.lock").unlink()
            with r.locked(self.state.parent / "staging.lock"), self.assertRaises(ValueError):
                r.finish_copy(folder, verify)
        self.assertFalse(list(self.vault.iterdir()))

    def test_replaced_lock_after_final_rename_never_removes_a_pack(self):
        rename = r.exclusive_move
        lock = self.state.parent / "staging.lock"
        with self.assertRaises(ValueError), r.staging(self.cfg, 10) as (path, verify):
            (path / "data").mkdir()
            (path / "data/manifest.jsonl").write_bytes(b"{}")

            def replace(source, target):
                rename(source, target)
                lock.unlink()
                self.enterContext(r.locked(lock))

            with patch.object(r, "exclusive_move", replace):
                r.finish_copy(path, verify)
        (pack,) = self.vault.iterdir()
        self.assertTrue(r.owned(pack))
        self.assertEqual(list(r.inventory(self.cfg)), [pack])

    def test_absent_manual_projects_is_distinct_from_an_invalid_file(self):
        self.projects.unlink()
        r.check_capacity(self.cfg, 10)
        self.projects.symlink_to("missing")
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, 10)
        self.projects.unlink()
        self.projects.write_text("bad json")
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, 10)

    def test_no_extraneous_pages_beside_the_copy(self):
        with r.staging(self.cfg, 2) as (folder, verify):
            (folder / "data").mkdir()
            (folder / "data/manifest.jsonl").write_bytes(b"{}")
            (folder / "pages").write_bytes(b"oversize")
            with self.assertRaises(ValueError):
                r.finish_copy(folder, verify)
        self.assertFalse(folder.exists())

    def test_promotion_rejects_oversize_or_already_marked_data(self):
        for extra in (False, True):
            with r.staging(self.cfg, 1) as (path, verify):
                child = path / "data"
                child.mkdir()
                (child / "manifest.jsonl").write_bytes(b"{}" if extra else b"0")
                if not extra:
                    r.claim(child)
                with self.assertRaises(ValueError):
                    r.finish_copy(path, verify)
            self.assertEqual(list(self.vault.iterdir()), [])

    def test_interrupted_rename_is_recognized_before_any_later_write(self):
        rename = r.exclusive_move

        def crash(source, destination):
            rename(source, destination)
            raise SystemExit

        with patch.object(r, "exclusive_move", crash), self.assertRaises(SystemExit):
            self.submit()
        (pack,) = self.vault.iterdir()
        self.assertTrue(r.owned(pack))
        foreign = self.pack(1)
        os.removexattr(foreign, r.MARK)
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, r.LIMIT)
        self.assertTrue(pack.exists() and foreign.exists())

    def test_no_orphan_or_temporary_discount(self):
        path = self.pack(1)
        self.record(1, path, "expired", days=99)
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, r.LIMIT)
        file = self.snap / f"{2:040x}.json"
        file.write_text(json.dumps({"old": {"root": str(path)}}))
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, r.LIMIT)
        temp = path.rename(self.vault / ("wbtemp-" + "1" * 32))
        file.write_text(json.dumps({"old": {"root": str(temp)}}))
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, r.LIMIT)
        self.assertTrue(temp.exists())

    def test_restored_package_must_match_original_bytes(self):
        sha = (self.base / "current").resolve().name
        root = self.pack(1)
        (self.snap / (sha + ".json")).write_text(json.dumps({"test": {"root": str(root)}}))
        r.mark_activated(self.base, sha, {"test": str(root)})
        (root / "audio/q.wav").write_bytes(b"changed!")
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, r.LIMIT)
        (root / "audio/q.wav").write_bytes(b"12345678")
        backup = root.rename(self.base / "backup")
        shutil.copytree(backup, root)
        r.check_capacity(self.cfg, r.LIMIT)
        r.mark_activated(self.base, sha, {"test": str(root)})
        other = (self.base / "previous").resolve().name
        (self.snap / (other + ".json")).write_bytes((self.snap / (sha + ".json")).read_bytes())
        for release in [other, sha]:
            (self.base / "current").unlink()
            (self.base / "current").symlink_to(self.base / "releases" / release)
            r.mark_activated(self.base, release, {"test": str(root)})
            r.check_capacity(self.cfg, r.LIMIT)
        (root / "audio/q.wav").write_bytes(b"replaced")
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, 1)

    def test_only_confirmed_visible_projects_receive_credit(self):
        sha = (self.base / "current").resolve().name
        file = self.snap / (sha + ".json")
        snapshot = {
            key: dict(root=str(self.pack(n)), version="v1", codes=["demo"])
            for n, key in enumerate(("active", "hidden"))
        }
        file.write_text(json.dumps(snapshot))
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, r.LIMIT - 10)
        r.mark_activated(self.base, sha, {"active": snapshot["active"]["root"]})
        r.check_capacity(self.cfg, r.LIMIT - 10)
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, r.LIMIT)
        snapshot["active"]["codes"] = ["restricted"]
        file.write_text(json.dumps(snapshot))
        r.mark_activated(self.base, sha, {"active": snapshot["active"]["root"]})
        r.check_capacity(self.cfg, r.LIMIT - 10)
        root = Path(snapshot["active"]["root"])
        backup = root.rename(self.base / "moved")
        root.mkdir()
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, 1)
        r.claim(root)
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, 1)
        root.rmdir()
        backup.rename(root)
        # Neither replacing a confirmed binding nor reusing a receipt for
        # another SHA should allow a second pack to escape the quota.
        file.write_text(json.dumps({"active": snapshot["hidden"]}))
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, r.LIMIT - 10)
        file.write_text(json.dumps(snapshot))
        r.mark_activated(self.base, sha, {"hidden": snapshot["hidden"]["root"]})
        r.check_capacity(self.cfg, r.LIMIT)
        file.write_text(json.dumps({"active": snapshot["active"]}))
        r.check_capacity(self.cfg, 1)
        self.assertEqual(list(r.inventory(self.cfg)), [Path(snapshot["hidden"]["root"])])
        (self.base / "activated" / file.name).rename(self.base / "activated" / f"{2:040x}.json")
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, r.LIMIT)

    def test_no_unverified_snapshot_can_exempt_a_pack(self):
        path = self.pack(1)
        (self.snap / "old.json").write_text(json.dumps({"old": {"root": str(path)}}))
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, r.LIMIT)
        self.assertTrue(path.exists())

    def test_no_ancestor_can_reach_staged_audio_through_its_manifest(self):
        pack = self.pack(49)
        relative = str((pack / "audio/q.wav").relative_to(self.base))
        (self.base / "manifest.jsonl").write_text(json.dumps({"tracks": [{"path": relative}]}))
        for file in (self.projects, *self.snap.glob("*.json")):
            for root in (self.vault, self.base):
                file.write_text(json.dumps({"manual": {"root": str(root)}}))
                with self.assertRaises(ValueError):
                    r.check_capacity(self.cfg, 1)
                file.write_text("{}")
        self.assertTrue((self.base / relative).is_file())

    def test_another_mount_name_is_not_an_isolation_boundary(self):
        aliases = b"1 0 8:1 / / rw\n2 1 8:1 /secure /alias rw\n3 1 8:1 /secure/pack /child rw\n"
        with patch.object(Path, "read_bytes", return_value=aliases):
            r.disjoint("/public", "/secure/pack")
            for name in ("/alias", "/alias/pack", "/child/private"):
                with self.assertRaises(ValueError):
                    r.disjoint(name, "/secure/pack")

    def test_operator_lock_remains_exclusive_and_refuses_aliases(self):
        lockfile = self.base / "deploy.lock"
        with r.locked(lockfile) as fd:
            self.assertTrue(os.path.samestat(os.fstat(fd), lockfile.lstat()))
            with self.assertRaises(BlockingIOError), r.locked(lockfile):
                self.fail("unexpected lock")
        lockfile.unlink()
        lockfile.symlink_to(self.base / "absent")
        with self.assertRaises(OSError), r.locked(lockfile):
            self.fail("lock opened through alias")
        self.assertFalse((self.base / "absent").exists())

    def test_readonly_sizes_and_records(self):
        pack = self.pack(1)
        self.assertEqual(r.size(self.vault, pack), 10)
        (pack / "audio/alias.wav").symlink_to(pack / "audio/q.wav")
        with self.assertRaises(ValueError):
            r.size(self.vault, pack)
        record = self.snap / "study.json"
        record.write_text("{}")
        record.chmod(0o600)
        self.assertEqual(list(r.records(self.snap))[0][-1], {})
        record.write_text('{"k":1,"k":2}')
        with self.assertRaises(ValueError):
            list(r.records(self.snap))
        record.unlink()
        record.symlink_to(self.state)
        with self.assertRaises(ValueError):
            list(r.records(self.snap))

    def test_no_external_aliases_or_reopen_after_stat(self):
        pack = self.pack(1)
        outside = self.base / "outside"
        outside.mkdir(mode=0o700)
        alias = self.vault / ("wbpack-" + "b" * 32)
        alias.symlink_to(pack)
        with self.assertRaises((ValueError, OSError)):
            r.size(self.vault, alias)
        external = outside / "foreign.json"
        external.write_text("{}")
        external.chmod(0o600)
        record = self.snap / "test.json"
        record.hardlink_to(external)
        with self.assertRaises(ValueError):
            list(r.records(self.snap))
        record.unlink()
        record.write_text("{}")
        record.chmod(0o600)
        original = os.open
        for obj, other, call in [
            (record, external, lambda: list(r.records(self.snap))),
            (pack / "audio", outside, lambda: r.size(self.vault, pack)),
        ]:

            def swap(name, *args, **kw):
                if name == obj.name:
                    obj.rename(self.base / ("saved-" + name))
                    obj.symlink_to(other)
                return original(name, *args, **kw)

            with patch.object(os, "open", side_effect=swap), self.assertRaises((ValueError, OSError)):
                call()
            self.assertTrue(obj.is_symlink())

    def test_changed_inventory_and_upper_bound(self):
        record = self.snap / "one.json"
        record.write_text("{}")
        seq = r.records(self.snap)
        next(seq)
        (self.snap / "two.json").write_text("{}")
        with self.assertRaises(ValueError):
            list(seq)
        with record.open("wb") as out:
            out.truncate(r.MAX_RECORD + 1)
        with self.assertRaises(ValueError):
            list(r.records(self.snap))
        pack = self.pack(2)
        with self.assertRaises(ValueError):
            r.size(self.snap, pack)
        wav = pack / "audio/q.wav"
        real = os.stat

        def grow(name, *a, **kw):
            info = real(name, *a, **kw)
            if name == "q.wav":
                with wav.open("ab") as f:
                    f.write(b"x")
            return info

        with patch.object(os, "stat", side_effect=grow), self.assertRaises(ValueError):
            r.size(self.vault, pack)

    def test_extra_reader_and_swapped_vault(self):
        pack = self.pack(1)
        wav = pack / "audio/q.wav"
        wav.chmod(0o640)
        with self.assertRaises(ValueError):
            r.size(self.vault, pack)
        wav.chmod(0o600)
        f = self.snap / "private.json"
        f.write_text("{}")
        f.chmod(0o640)
        with self.assertRaises(ValueError):
            list(r.records(self.snap))
        original = os.open

        def swap(name, *args, **kwargs):
            if name == pack.name:
                self.vault.rename(self.base / "saved")
                self.vault.mkdir()
                self.vault.chmod(0o755)
                pack.mkdir(mode=0o700)
            return original(name, *args, **kwargs)

        with patch.object(os, "open", side_effect=swap), self.assertRaises(ValueError):
            r.size(self.vault, pack)
        self.assertTrue((self.base / "saved").exists())
