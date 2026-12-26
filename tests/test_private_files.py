import os
from pathlib import Path
import tempfile
import unittest

from ops import intake


class PrivateFileTests(unittest.TestCase):
    def test_anchored_reads(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        original = base / "one"
        original.mkdir(mode=0o700)
        uid = os.getuid()
        with intake.directory(None, intake.parts(str(original)[1:]), uid) as fd:
            with intake.directory(None, iter(intake.parts(str(original)[1:])), uid) as same:
                self.assertTrue(os.path.samestat(os.fstat(same), os.fstat(fd)))
            with self.assertRaises(ValueError), intake.directory(None, [], uid):
                pass
            pinned = original.rename(base / "two")
            original.mkdir(mode=0o700)
            (original / "test").write_bytes(b"other")
            f = pinned / "test"
            f.write_bytes(b"original")
            f.chmod(0o600)
            self.assertEqual(intake.read(fd, "test", uid, 8), b"original")
            for name in ("../one/test", str(f), "test"):
                with self.assertRaises(ValueError):
                    intake.read(fd, name, uid, 7)
            f.chmod(0o640)
            with self.assertRaises(ValueError):
                intake.read(fd, "test", uid, 8)
            f.chmod(0o600)
            (pinned / "hard").hardlink_to(f)
            with self.assertRaises(ValueError):
                intake.read(fd, "test", uid, 8)
            (pinned / "link").symlink_to(f)
            with self.assertRaises(OSError):
                intake.read(fd, "link", uid, 8)

    def test_changed_during_read(self):
        from unittest.mock import patch

        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        item = base / "test"
        item.write_bytes(b"first")
        item.chmod(0o600)
        real = os.fdopen
        from contextlib import contextmanager

        @contextmanager
        def interleave(*a):
            with real(*a, buffering=0) as source:

                class Reader:
                    fileno = source.fileno

                    def read(self, n):
                        prefix = source.read(2)
                        item.write_bytes(b"other")
                        os.utime(item, (1, 1))
                        return prefix + source.read(n - 2)

                yield Reader()

        with intake.directory(None, intake.parts(str(base)[1:]), os.getuid()) as fd:
            with patch.object(os, "fdopen", interleave), self.assertRaises(ValueError):
                intake.read(fd, "test", os.getuid(), 6)
