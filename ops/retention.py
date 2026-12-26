"""Read-only inventory and size accounting. No automatic deletion."""

import json
import math
import os
from pathlib import Path
import re
import stat

from ops.intake import unique

DAY = 86400
LIMIT = 8 << 30
PACK = re.compile(r"wbpack-[a-f0-9]{32}")
TEMP = re.compile(r"wbtemp-[a-f0-9]{32}")
RECORD = re.compile(r"[1-9][0-9]*-[a-f0-9]{40}-[a-f0-9]{40}\.json")
ERRORS = (OSError, RuntimeError, ValueError, TypeError, KeyError, OverflowError)


def require(valid):
    if not valid:
        raise ValueError("Uncertain private copy inventory")


def directory(path):
    p = Path(path)
    require(p.anchor == "/" and ".." not in p.parts)
    # Trust each prefix before looking up its child. Root-owned sticky directories
    # such as /tmp protect existing names owned by root or our own service account.
    for ancestor in reversed(p.parents):
        st = ancestor.lstat()
        require(stat.S_ISDIR(st.st_mode) and st.st_uid in (0, os.getuid()))
        require(not st.st_mode & 0o022 or (st.st_uid == 0 and st.st_mode & stat.S_ISVTX))
    st = p.lstat()
    require(stat.S_ISDIR(st.st_mode))
    require(st.st_uid == os.getuid() and not st.st_mode & 0o077)
    return p


def records(path):
    # iterdir, unlike glob, reports unreadable directories.
    for file in directory(path).iterdir():
        if file.suffix != ".json":
            continue
        st = file.lstat()
        require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o022)
        value = json.loads(file.read_text(encoding="utf-8"), object_pairs_hook=unique)
        require(isinstance(value, dict))
        yield file.name, st.st_mtime, value


def size(root, folder):
    total = 0
    for path in folder.iterdir():
        st = path.lstat()
        require(st.st_uid == os.getuid() and not st.st_mode & 0o022)
        require(st.st_dev == root.stat().st_dev)
        if stat.S_ISDIR(st.st_mode):
            total += size(root, path)
        else:
            require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
            require(
                TEMP.fullmatch(root.name)
                or path == root / "manifest.jsonl"
                or path.name.lower().endswith(".wav")
            )
            total += st.st_size
    return total
