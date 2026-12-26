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

    def test_readonly_sizes_and_records(self):
        pack = self.pack(1)
        self.assertEqual(r.size(pack, pack), 10)
        (pack / "audio/alias.wav").symlink_to(pack / "audio/q.wav")
        with self.assertRaises(ValueError):
            r.size(pack, pack)
        record = self.snap / "study.json"
        record.write_text("{}")
        self.assertEqual(list(r.records(self.snap))[0][-1], {})
        record.write_text('{"k":1,"k":2}')
        with self.assertRaises(ValueError):
            list(r.records(self.snap))
        record.unlink()
        record.symlink_to(self.state)
        with self.assertRaises(ValueError):
            list(r.records(self.snap))
