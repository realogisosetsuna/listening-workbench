"""Temporary private packs only, with synthetic records and snapshots."""

import fcntl
import json
import os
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

    def test_expired_refused_or_abandoned_packs_have_grace(self):
        old = [self.pack(i) for i in range(1, 5)]
        new = [self.pack(i) for i in range(5, 8)] + [self.pack(8, days=0)]
        for i, stage in enumerate(("expired", "merge-refused", "pending-checks")):
            self.record(i + 1, old[i], stage)
            self.record(i + 5, new[i], stage, days=1.5 if i == 2 else 0)
        r.prune(self.cfg)
        self.assertEqual(set(self.vault.iterdir()), set(new))
        self.assertEqual(len(list(self.state.glob("*.json"))), 6)

    def test_any_snapshot_or_live_reference_wins(self):
        for i, stage in enumerate(("merged", "merge-requested", "unknown", "pending-checks"), 1):
            pack = self.pack(i)
            self.record(i, pack, stage, days=0.5 if i == 4 else 4)
            self.record(i + 10, pack, "expired")
        for i in (5, 6):
            pack = self.pack(i)
            (self.snap / f"{i:040x}.json").write_text(json.dumps({"task": {"root": str(pack)}}))
            self.record(i, pack, "merge-refused")
        r.prune(self.cfg)
        self.assertEqual(len(list(self.vault.iterdir())), 6)
        # Active, unknown and unconfirmed packs count. Merged and both snapshots do not.
        r.check_capacity(self.cfg, r.LIMIT - 30)
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, r.LIMIT - 29)

    def test_orphans_charge_real_bytes_but_other_names_not_owned(self):
        self.pack(1)
        private = self.pack(2).rename(self.vault / "operator-material")
        r.check_capacity(self.cfg, r.LIMIT - 10)
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, r.LIMIT - 9)
        r.prune(self.cfg)
        self.assertTrue((private / "audio/q.wav").exists())

    def test_wav_dotfile_is_accounted_for_like_intake(self):
        pack = self.pack(1)
        (pack / "audio/q.wav").rename(pack / "audio/.wav")
        r.check_capacity(self.cfg, 1)
        r.prune(self.cfg)
        self.assertFalse(pack.exists())

    def test_links_and_ambiguous_records_are_preserved(self):
        pack = self.pack(1)
        for path in (
            self.snap / "invalid.json",
            self.state / f"1-{'a' * 40}-{'b' * 40}.json",
            self.vault / ("wbpack-" + "f" * 32),
            pack / "audio/link.wav",
        ):
            with self.subTest(path=path.name):
                if path.suffix == ".json":
                    path.write_text('{"publication":{}}')
                else:
                    path.symlink_to(self.base)
                r.prune(self.cfg)
                self.assertTrue((pack / "manifest.jsonl").exists())
                with self.assertRaises(ValueError):
                    r.check_capacity(self.cfg, 1)
                path.unlink()

    def test_operator_directory_with_reserved_name_never_removed(self):
        foreign = self.vault / ("wbtemp-" + "a" * 32)
        foreign.mkdir(mode=0o700)
        (foreign / "note").write_text("not ours")
        self.age(foreign, 4)
        r.prune(self.cfg)
        self.assertEqual((foreign / "note").read_text(), "not ours")
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, r.LIMIT)

    def test_during_deployment_nothing_is_removed(self):
        pack = self.pack(1)
        for lockfile in (self.state / "lock", self.base / "deploy.lock"):
            with lockfile.open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                r.prune(self.cfg)
                self.assertTrue(pack.exists())
        r.prune(self.cfg)
        self.assertFalse(pack.exists())

    def test_legacy_reviews_and_missing_frozen_receipt(self):
        orphan = self.pack(1)
        old = self.record(2, self.pack(2), "merge-refused")
        old.write_text(json.dumps(dict(json.loads(old.read_text()), merge_sha="c" * 40)))
        self.age(old, 4)
        record = self.record(3, orphan, "merge-requested")
        record.write_text(json.dumps(dict(stage="merge-requested", data_mode="frozen")))
        r.prune(self.cfg)
        self.assertTrue(orphan.exists())
        record.write_text(json.dumps(dict(stage="merged", merge_sha="d" * 40)))
        r.prune(self.cfg)
        self.assertFalse(orphan.exists())
        self.assertEqual(len(list(self.vault.iterdir())), 1)

    def test_both_locks_held_and_new_reference_stops_batch(self):
        p = self.pack(1)
        self.pack(2)
        original = r.size

        def inspect(vault, root):
            for lock in (self.state / "lock", self.base / "deploy.lock"):
                with lock.open("a") as other, self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            (self.snap / "old.json").write_text(json.dumps({"task": {"root": str(p)}}))
            return original(vault, root)

        with patch.object(r, "size", side_effect=inspect) as checked:
            r.prune(self.cfg)
            self.assertTrue(checked.called)
        self.assertEqual(len(list(self.vault.iterdir())), 2)

    def test_lock_alias_or_replaced_claim_stops_cleanup(self):
        p = self.pack(1)
        alias = self.state / "lock"
        alias.symlink_to(p / "manifest.jsonl")
        r.prune(self.cfg)
        self.assertTrue(p.exists())
        alias.unlink()
        changed = p.rename(self.vault / ("wbpack-" + "f" * 32))
        r.prune(self.cfg)
        self.assertTrue(changed.exists())

    def test_temporary_trees_count_until_cleaned_after_one_day(self):
        fresh, stale = [self.vault / f"wbtemp-{i:032x}" for i in range(2)]
        for folder, days in ((fresh, 0.5), (stale, 1.5)):
            folder.mkdir(mode=0o700)
            (folder / "pages/.git").mkdir(parents=True)
            (folder / "pages/.git/HEAD").write_bytes(b"commit")
            (folder / "data").mkdir()
            r.claim(folder)
            self.age(folder, days)
        r.check_capacity(self.cfg, r.LIMIT - 12)
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, r.LIMIT - 11)
        r.prune(self.cfg)
        self.assertTrue(fresh.exists())
        self.assertFalse(stale.exists())
        r.check_capacity(self.cfg, r.LIMIT - 6)

    def test_uncertain_temp_and_writable_ancestors_block_cleanup(self):
        temp = self.pack(1).rename(self.vault / ("wbtemp-" + "f" * 32))
        os.removexattr(temp, r.MARK)
        r.claim(temp)
        for unsafe in (self.base, temp):
            unsafe.chmod(0o770)
            with self.assertRaises(ValueError):
                r.check_capacity(self.cfg, 1)
            r.prune(self.cfg)
            self.assertTrue(temp.exists())
            unsafe.chmod(0o700)
        link = temp / "pages"
        for method in (link.symlink_to, link.hardlink_to):
            method(temp / "audio/q.wav")
            self.age(temp, 2)
            with self.assertRaises(ValueError):
                r.check_capacity(self.cfg, 1)
            r.prune(self.cfg)
            self.assertTrue(temp.exists())
            link.unlink()

    def test_unknown_and_in_flight_protect_files_before_any_cleanup(self):
        for i, status in enumerate(
            ["merged", "merge-requested", "unknown", "pending-checks", "merge-refused", "expired"], 1
        ):
            self.record(i, self.pack(i), status)
        rollback = self.pack(7)
        orphan = self.pack(8)
        (self.snap / "old.json").write_text(json.dumps({"s": {"root": str(rollback)}}))
        found = dict(r.inventory(self.cfg))
        self.assertEqual({int(p.name.split("-")[1], 16) for p in found}, {2, 3, 4, 5, 6, 8})
        self.assertEqual(
            {int(p.name.split("-")[1], 16) for p, t in found.items() if t < self.now}, {4, 5, 6, 8}
        )
        r.check_capacity(self.cfg, r.LIMIT - 60)
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, r.LIMIT - 59)
        (orphan / "link").symlink_to(self.base)
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, 1)
        (orphan / "link").unlink()
        (self.snap / "old.json").write_text("malformed")
        with self.assertRaises(ValueError):
            r.check_capacity(self.cfg, 1)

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
