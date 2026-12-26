"""Temporary private packs only, with synthetic records and snapshots."""

import fcntl
import json
import os
from pathlib import Path
import tempfile
import time
import unittest

from ops import retention as r


class RetentionTests(unittest.TestCase):
    def setUp(self):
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
        self.assertEqual(len(list(self.state.iterdir())), 6)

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
        r.reserve(self.cfg, r.LIMIT - 30)
        with self.assertRaises(ValueError):
            r.reserve(self.cfg, r.LIMIT - 29)

    def test_orphans_charge_real_bytes_but_other_names_not_owned(self):
        self.pack(1)
        private = self.pack(2).rename(self.vault / "operator-material")
        r.reserve(self.cfg, r.LIMIT - 10)
        with self.assertRaises(ValueError):
            r.reserve(self.cfg, r.LIMIT - 9)
        r.prune(self.cfg)
        self.assertTrue((private / "audio/q.wav").exists())

    def test_wav_dotfile_is_accounted_for_like_intake(self):
        pack = self.pack(1)
        (pack / "audio/q.wav").rename(pack / "audio/.wav")
        r.reserve(self.cfg, 1)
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
                    r.reserve(self.cfg, 1)
                path.unlink()

    def test_during_deployment_nothing_is_removed(self):
        pack = self.pack(1)
        with (self.base / "deploy.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            r.prune(self.cfg)
            self.assertTrue(pack.exists())
        r.prune(self.cfg)
        self.assertFalse(pack.exists())

    def test_temporary_trees_count_until_cleaned_after_one_day(self):
        fresh, stale = [self.vault / f"wbtemp-{i:032x}" for i in range(2)]
        for folder, days in ((fresh, 0.5), (stale, 1.5)):
            folder.mkdir(mode=0o700)
            (folder / "pages/.git").mkdir(parents=True)
            (folder / "pages/.git/HEAD").write_bytes(b"commit")
            (folder / "data").mkdir()
            self.age(folder, days)
        r.reserve(self.cfg, r.LIMIT - 12)
        with self.assertRaises(ValueError):
            r.reserve(self.cfg, r.LIMIT - 11)
        r.prune(self.cfg)
        self.assertTrue(fresh.exists())
        self.assertFalse(stale.exists())
        r.reserve(self.cfg, r.LIMIT - 6)

    def test_uncertain_temp_and_writable_ancestors_block_cleanup(self):
        temp = self.pack(1).rename(self.vault / ("wbtemp-" + "f" * 32))
        for unsafe in (self.base, temp):
            unsafe.chmod(0o770)
            with self.assertRaises(ValueError):
                r.reserve(self.cfg, 1)
            r.prune(self.cfg)
            self.assertTrue(temp.exists())
            unsafe.chmod(0o700)
        link = temp / "pages"
        for method in (link.symlink_to, link.hardlink_to):
            method(temp / "audio/q.wav")
            self.age(temp, 2)
            with self.assertRaises(ValueError):
                r.reserve(self.cfg, 1)
            r.prune(self.cfg)
            self.assertTrue(temp.exists())
            link.unlink()
