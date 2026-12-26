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
