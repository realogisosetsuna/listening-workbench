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
        return self.age(p, days)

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
