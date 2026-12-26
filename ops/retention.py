"""Read-only inventory and size accounting. No automatic deletion."""

import json
from contextlib import contextmanager
import os
from pathlib import Path
import re
import stat

from ops.intake import unique, stable, TRAVERSE, FLAGS

DAY = 86400
LIMIT = 8 << 30
PACK = re.compile(r"wbpack-[a-f0-9]{32}")
TEMP = re.compile(r"wbtemp-[a-f0-9]{32}")
RECORD = re.compile(r"[1-9][0-9]*-[a-f0-9]{40}-[a-f0-9]{40}\.json")
ERRORS = (OSError, RuntimeError, ValueError, TypeError, KeyError, OverflowError)


def require(valid):
    if not valid:
        raise ValueError("Uncertain private copy inventory")


@contextmanager
def opened(path):
    p = Path(path)
    require(p.anchor == "/" and ".." not in p.parts and p.name)
    fd = os.open("/", TRAVERSE)
    try:
        for i, name in enumerate(p.parts[1:]):
            last = i == len(p.parts) - 2
            new = os.open(name, FLAGS | os.O_DIRECTORY if last else TRAVERSE, dir_fd=fd)
            os.close(fd)
            fd = new
            st = os.fstat(fd)
            require(stat.S_ISDIR(st.st_mode) and st.st_uid in (0, os.getuid()))
            require(not st.st_mode & 0o022 or (st.st_uid == 0 and st.st_mode & stat.S_ISVTX))
        require(st.st_uid == os.getuid() and not st.st_mode & 0o077)
        yield fd
    finally:
        os.close(fd)


def directory(path):
    with opened(path):
        return Path(path)


def records(path):
    with opened(path) as fd:
        for name in os.listdir(fd):
            if not name.endswith(".json"):
                continue
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
            with os.fdopen(os.open(name, FLAGS, dir_fd=fd), "rb") as stream:
                before = os.fstat(stream.fileno())
                require(stable(st, before) and before.st_uid == os.getuid() and not before.st_mode & 0o022)
                value = json.loads(stream.read(), object_pairs_hook=unique)
                require(isinstance(value, dict) and stable(st, os.fstat(stream.fileno())))
                require(stable(st, os.stat(name, dir_fd=fd, follow_symlinks=False)))
            yield name, st.st_mtime, value


def size(root, folder):
    require(root == folder and (TEMP.fullmatch(root.name) or PACK.fullmatch(root.name)))
    with opened(root) as fd:
        return _size(fd, os.fstat(fd).st_dev, bool(TEMP.fullmatch(root.name)), True)


def _size(fd, device, temporary, top):
    total = 0
    before = os.fstat(fd)
    for name in os.listdir(fd):
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        require(st.st_uid == os.getuid() and not st.st_mode & 0o022 and st.st_dev == device)
        if stat.S_ISDIR(st.st_mode):
            child = os.open(name, FLAGS | os.O_DIRECTORY, dir_fd=fd)
            try:
                require(stable(st, os.fstat(child)))
                total += _size(child, device, temporary, False)
            finally:
                os.close(child)
        else:
            require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
            require(temporary or top and name == "manifest.jsonl" or name.lower().endswith(".wav"))
            total += st.st_size
    require(stable(before, os.fstat(fd)))
    return total
