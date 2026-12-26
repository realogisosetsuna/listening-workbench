"""Descriptor-based reads of private Linux files with a single named ACL recipient."""

from contextlib import contextmanager
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import struct
import tempfile

LIMIT = 64 << 20
FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
# Linux can traverse an ancestor without asking to list its contents.
TRAVERSE = getattr(os, "O_PATH", os.O_RDONLY) | os.O_NOFOLLOW | os.O_DIRECTORY


class IntakeError(ValueError):
    """Only constant diagnostics are safe to surface outside the drop directory."""


class MissingRequest(IntakeError):
    """An application has not yet been submitted for this exact revision."""


def require(condition):
    if not condition:
        raise IntakeError("Invalid or unsafe private application")


def parts(relative):
    require(isinstance(relative, str) and "\\" not in relative and "\x00" not in relative)
    relative.encode("utf-8")  # Reject escaped surrogate spellings of a filename.
    items = relative.split("/")
    require(len(items) <= 16 and all(i not in ("", ".", "..") for i in items))
    return items


def reader(node, info, *, default=False):
    """Linux POSIX ACL. Group mode bits alone only report the ACL mask."""
    try:
        raw = os.getxattr(node, "system.posix_acl_default" if default else "system.posix_acl_access")
    except OSError as exc:
        require(exc.errno == errno.ENODATA and not info.st_mode & 0o077)
        return info.st_uid  # Owner-only, for same-account offline checks.
    require(raw[:4] == b"\x02\0\0\0" and len(raw) == 44)
    entries = list(struct.iter_unpack("<HHI", raw[4:]))
    # owner, one named user, owning group, mask, other. No extra users or groups.
    require([tag for tag, _, _ in entries] == [1, 2, 4, 16, 32])
    _, (_, perm, uid), group, mask, other = entries
    expected = 5 if stat.S_ISDIR(info.st_mode) else 4
    require(group[1] == other[1] == 0 and mask[1] == expected and perm in (expected, 5))
    require(uid != info.st_uid)
    return uid


def owner(fd, uid, *, inbox=False):
    info = os.fstat(fd)
    require(info.st_uid == uid and reader(fd, info) == os.getuid())
    if inbox:
        require(reader(fd, info, default=True) == os.getuid())


@contextmanager
def directory(parent, names, uid):
    require(not isinstance(names, (str, bytes)))
    names = tuple(names)
    require(names and len(names) <= 16 and all(parts(n) == [n] for n in names))
    fd = os.dup(parent) if parent is not None else os.open("/", TRAVERSE)
    try:
        for i, name in enumerate(names):
            ancestor = parent is None and i < len(names) - 1
            child = os.open(name, TRAVERSE if ancestor else FLAGS | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
            if not ancestor:
                owner(fd, uid, inbox=parent is None)
        yield fd
    finally:
        os.close(fd)


def stable(before, after):
    return (
        os.path.samestat(before, after)
        and before.st_size == after.st_size
        and before.st_mtime_ns == after.st_mtime_ns
        and before.st_ctime_ns == after.st_ctime_ns
    )


def read(parent, name, uid, limit):
    require(parts(name) == [name])
    with os.fdopen(os.open(name, FLAGS, dir_fd=parent), "rb") as source:
        info = os.fstat(source.fileno())
        owner(source.fileno(), uid)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= limit)
        data = source.read(info.st_size + 1)
        require(len(data) == info.st_size and stable(info, os.fstat(source.fileno())))
        require(stable(info, os.stat(name, dir_fd=parent, follow_symlinks=False)))
        return data


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj
