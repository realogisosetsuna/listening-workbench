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
def opened(path, *, receiving=False):
    """Anchor each lookup at an opened parent, without following symlinks.

    Only root or the serving user may own an ancestor. The final receiving
    directory cannot delegate access or pass default ACLs to new files.
    """
    p = Path(path)
    require(p.anchor == "/" and ".." not in p.parts and p.name)
    fd = os.open("/", TRAVERSE)
    try:
        for i, name in enumerate(p.parts[1:]):
            last = i == len(p.parts) - 2
            require(name not in ("", ".", ".."))
            new = os.open(name, FLAGS | os.O_DIRECTORY if last else TRAVERSE, dir_fd=fd)
            os.close(fd)
            fd = new
            st = os.fstat(fd)
            require(stat.S_ISDIR(st.st_mode) and st.st_uid in (0, os.getuid()))
            require(not st.st_mode & 0o022 or (st.st_uid == 0 and st.st_mode & stat.S_ISVTX))
        require(st.st_uid == os.getuid() and not st.st_mode & 0o077)
        if receiving:
            require(
                not {"system.posix_acl_access", "system.posix_acl_default"}.intersection(os.listxattr(fd))
            )
        yield fd
    finally:
        os.close(fd)


def directory(path):
    with opened(path):
        return Path(path)


# Operator JSON records are metadata only. Accept up to 8 MiB each, far
# above the two bounded review reports. Fail closed for larger legacy files.
MAX_RECORD = 8 << 20


def records(path):
    """Callers serialize writers. Check for unexpected changes during enumeration."""
    with opened(path) as fd:
        directory_before = os.fstat(fd)
        files = {}

        for name in os.listdir(fd):
            if not name.endswith(".json"):
                continue
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
            with os.fdopen(os.open(name, FLAGS, dir_fd=fd), "rb") as stream:
                before = os.fstat(stream.fileno())
                require(stable(st, before) and before.st_uid == os.getuid() and not before.st_mode & 0o077)
                require(0 < before.st_size <= MAX_RECORD)
                content = stream.read(before.st_size + 1)
                require(len(content) == before.st_size)
                value = json.loads(content, object_pairs_hook=unique)
                require(isinstance(value, dict) and stable(st, os.fstat(stream.fileno())))
                require(stable(st, os.stat(name, dir_fd=fd, follow_symlinks=False)))
            files[name] = st
            yield name, st.st_mtime, value
        require(set(files) == {n for n in os.listdir(fd) if n.endswith(".json")})
        for name, st in files.items():
            require(stable(st, os.stat(name, dir_fd=fd, follow_symlinks=False)))
        require(stable(directory_before, os.fstat(fd)) and stable(directory_before, Path(path).lstat()))


def size(vault, root):
    """Read an immutable operator copy while its writer is excluded by the caller."""
    require(root.parent == Path(vault) and (TEMP.fullmatch(root.name) or PACK.fullmatch(root.name)))
    with opened(vault) as parent:
        initial = os.fstat(parent)
        fd = os.open(root.name, FLAGS | os.O_DIRECTORY, dir_fd=parent)
        try:
            st = os.fstat(fd)
            require(st.st_uid == os.getuid() and not st.st_mode & 0o077 and st.st_dev == initial.st_dev)
            total, entries = _size(fd, st.st_dev, bool(TEMP.fullmatch(root.name)), True)
            require((total, entries) == _size(fd, st.st_dev, bool(TEMP.fullmatch(root.name)), True))
            require(stable(st, os.stat(root.name, dir_fd=parent, follow_symlinks=False)))
            require(stable(initial, os.fstat(parent)) and stable(initial, Path(vault).lstat()))
            return total
        finally:
            os.close(fd)


def _size(fd, device, temporary, top):
    total = 0
    before = os.fstat(fd)
    entries = {}
    for name in os.listdir(fd):
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        require(st.st_uid == os.getuid() and not st.st_mode & 0o077 and st.st_dev == device)
        entries[name] = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        if stat.S_ISDIR(st.st_mode):
            child = os.open(name, FLAGS | os.O_DIRECTORY, dir_fd=fd)
            try:
                require(stable(st, os.fstat(child)))
                child_total, sub = _size(child, device, temporary, False)
                total += child_total
                entries[name] += (sub,)
            finally:
                os.close(child)
        else:
            require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
            require(temporary or top and name == "manifest.jsonl" or name.lower().endswith(".wav"))
            total += st.st_size
            require(stable(st, os.stat(name, dir_fd=fd, follow_symlinks=False)))
    require(stable(before, os.fstat(fd)))
    return total, entries
