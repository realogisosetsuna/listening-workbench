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


def reference(spec):
    p = Path(spec["root"])
    require(p.is_absolute())
    return p.resolve()


def inventory(cfg):
    state = directory(cfg["state"])
    vault = directory(cfg["publish"]["vault"])
    final = set()
    for _, _, snapshot in records(state.parent / "bindings"):
        for spec in snapshot.values():
            root = reference(spec)
            if root.is_relative_to(vault):
                require(root.parent == vault)
                final.add(root)
    keep_until = {}
    for name, modified, record in records(state):
        require(RECORD.fullmatch(name))
        if "publication" not in record:
            continue
        root = reference(record["publication"]["spec"])
        require(root.parent == vault and PACK.fullmatch(root.name))
        stage = record["stage"]
        # In-flight merge requests and unknown states must never expire automatically.
        deadline = math.inf
        if stage == "merged":
            final.add(root)
        elif stage in ("expired", "merge-refused") and not record.get("merge_sha"):
            deadline = modified + DAY
        elif stage == "pending-checks" and not record.get("merge_sha"):
            started = record["created"]
            require(type(started) in (float, int) and math.isfinite(started) and started > 0)
            deadline = max(started + DAY, modified) + DAY
        keep_until[root] = max(deadline, keep_until.get(root, 0))
    for root in vault.iterdir():
        if (PACK.fullmatch(root.name) or TEMP.fullmatch(root.name)) and root not in final:
            directory(root)
            if TEMP.fullmatch(root.name):
                require(stat.S_IMODE(root.lstat().st_mode) == 0o700)
            yield root, max(keep_until.get(root, 0), root.stat().st_mtime + DAY)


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


def check_capacity(cfg, max_bytes):
    """Read-only estimate. No reservations. Any writer must lock across checks and writes."""
    try:
        require(type(max_bytes) is int and 0 < max_bytes <= LIMIT)
        for root, _ in inventory(cfg):
            max_bytes += size(root, root)
            require(max_bytes <= LIMIT)
    except ERRORS:
        raise ValueError("Private staging quota or inventory check failed") from None
