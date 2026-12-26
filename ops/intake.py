"""Common Linux request validation for offline submitters. No reader or publication service."""

import errno
import os
import stat
import struct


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


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj
