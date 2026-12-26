"""Bound private staging copies. Writers hold review and deployment locks in order.

The operator also serializes updates to runtime/projects.json under deploy.lock.
A final staging lock serializes admission through promotion. There is no
automatic retirement here. The inventory and candidate list are read-only.
"""

from contextlib import contextmanager
import fcntl
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import time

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
def opened(path, *, runtime=False):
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
        require(st.st_uid == os.getuid() and not st.st_mode & (0o022 if runtime else 0o077))
        yield fd
    finally:
        os.close(fd)


def directory(path):
    with opened(path):
        return Path(path)


# Operator JSON records are metadata only. Accept up to 8 MiB each, far
# above the two bounded review reports. Fail closed for larger legacy files.
MAX_RECORD = 8 << 20


def _record(fd, name):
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
    return st, value


def config(path):
    # Existing runtime directories can be 0755. Only this named private file
    # is read there. Deployment state and staging directories remain private.
    projects = path.name == "projects.json"
    with opened(path.parent, runtime=projects) as fd:
        st, value = _record(fd, path.name)
        require(not projects or stat.S_IMODE(st.st_mode) == 0o600)
        require(os.path.samestat(os.fstat(fd), path.parent.lstat()) and stable(st, path.lstat()))
        return value


def records(path):
    """Callers serialize writers. Check for unexpected changes during enumeration."""
    with opened(path) as fd:
        directory_before = os.fstat(fd)
        files = {}

        for name in os.listdir(fd):
            if not name.endswith(".json"):
                continue
            st, value = _record(fd, name)
            files[name] = st
            yield name, st.st_mtime, value
        require(set(files) == {n for n in os.listdir(fd) if n.endswith(".json")})
        for name, st in files.items():
            require(stable(st, os.stat(name, dir_fd=fd, follow_symlinks=False)))
        require(stable(directory_before, os.fstat(fd)) and stable(directory_before, Path(path).lstat()))


def reference(spec):
    p = Path(spec["root"])
    require(p.is_absolute())
    return p.resolve()


def active_snapshots(state):
    names = set()
    for alias in ("current", "previous"):
        link = state.parent / alias
        require(link.is_symlink())
        release = link.resolve(strict=True)
        require(release.is_dir() and re.fullmatch("[a-f0-9]{40}", release.name))
        names.add(release.name + ".json")
    return names


def inventory(cfg, *, for_retirement=False):
    state = directory(cfg["state"])
    vault = directory(cfg["publish"]["vault"])
    final = set()
    settings = config(state.parent / "deploy.json")
    require(settings["state"] == str(state.parent))
    pending = config(Path(settings["runtime"]) / "projects.json")
    # Pending bindings never expire, but are charged until published.
    keep_until = {reference(spec): math.inf for spec in pending.values()}
    require(all(p.parent == vault for p in keep_until if p.is_relative_to(vault)))
    # Admission also works before a first deploy. Retirement needs positive
    # evidence that both live and rollback bindings were included in this scan.
    required = active_snapshots(state) if for_retirement else set()
    found = set()
    for filename, _, snapshot in records(state.parent / "bindings"):
        found.add(filename)
        for spec in snapshot.values():
            root = reference(spec)
            if root.is_relative_to(vault):
                require(root.parent == vault)
                final.add(root)
    require(required <= found)
    if for_retirement:
        require(required == active_snapshots(state))
    for name, modified, record in records(state):
        require(RECORD.fullmatch(name))
        stage = record["stage"]
        require(isinstance(stage, str))
        merging = any(record.get(k) is not None for k in ("merge_sha", "merge_confirmed", "merge_started"))
        if "publication" not in record:
            # Existing code-only reviews have no receipt. New frozen reviews
            # must explicitly distinguish "not yet submitted" from a lost receipt.
            mode = record.get("data_mode")
            if mode == "frozen":
                require(record.get("waiting_for_pack") is True and not merging)
                require(stage in ("started", "error", "dispatched", "pending-checks", "expired"))
            else:
                require(mode in (None, "legacy") and "waiting_for_pack" not in record)
            continue
        require("waiting_for_pack" not in record)
        root = reference(record["publication"]["spec"])
        require(root.parent == vault and PACK.fullmatch(root.name))
        # In-flight merge requests and unknown states must never expire automatically.
        deadline = math.inf
        if stage == "merged":
            final.add(root)
        elif stage in ("expired", "merge-refused") and not merging:
            deadline = modified + DAY
        keep_until[root] = max(deadline, keep_until.get(root, 0))
    for root in vault.iterdir():
        if (PACK.fullmatch(root.name) or TEMP.fullmatch(root.name)) and root not in final:
            directory(root)
            if TEMP.fullmatch(root.name):
                require(stat.S_IMODE(root.lstat().st_mode) == 0o700)
            yield root, max(keep_until.get(root, 0), root.stat().st_mtime + DAY)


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


def check_capacity(cfg, max_bytes):
    """Read-only estimate. No reservations. Any writer must lock across checks and writes."""
    try:
        require(type(max_bytes) is int and 0 < max_bytes <= LIMIT)
        for root, _ in inventory(cfg):
            max_bytes += size(directory(cfg["publish"]["vault"]), root)
            require(max_bytes <= LIMIT)
    except ERRORS:
        raise ValueError("Private staging quota or inventory check failed") from None


MARK = "user.listening_workbench"


def marker(root, name=None):
    st = root.lstat()
    return f"{st.st_dev}:{st.st_ino}:{name or root.name}".encode("ascii")


def claim(root):
    # Set only on a just-created, operator-owned directory. A matching name
    # alone must never grant us permission to remove someone else's files.
    directory(root)
    os.setxattr(root, MARK, marker(root), os.XATTR_CREATE, follow_symlinks=False)


def owned(root):
    try:
        return os.getxattr(root, MARK, follow_symlinks=False) == marker(root)
    except OSError:
        return False


@contextmanager
def locked(path):
    with opened(path.parent) as parent:
        fd = os.open(path.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
        try:
            st = os.fstat(fd)
            require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
            require(st.st_uid == os.getuid() and not st.st_mode & 0o077)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            require(os.path.samestat(st, path.lstat()))
            yield fd
        finally:
            os.close(fd)


RESERVED = MARK + ".reservation"


@contextmanager
def staging(cfg, max_bytes):
    """Hold admission from the capacity check through the final rename and cleanup."""
    state = directory(cfg["state"])
    with locked(state.parent / "staging.lock"):
        check_capacity(cfg, max_bytes)
        vault = directory(cfg["publish"]["vault"])
        path = vault / ("wbtemp-" + secrets.token_hex(16))
        path.mkdir(mode=0o700)
        before = path.lstat()
        try:
            claim(path)
            os.setxattr(path, RESERVED, str(max_bytes).encode(), os.XATTR_CREATE, follow_symlinks=False)
            yield path
        finally:
            require(os.path.samestat(before, path.lstat()))
            shutil.rmtree(path)


def finish_copy(path):
    """Finalize storage only. A pack name confers no right to serve any data."""
    path = directory(path)
    require(TEMP.fullmatch(path.name) and owned(path))
    budget = int(os.getxattr(path, RESERVED, follow_symlinks=False))
    require(set(os.listdir(path)) == {"data"} and size(path.parent, path) <= budget)
    source = directory(path / "data")
    require(MARK not in os.listxattr(source) and stat.S_ISREG((source / "manifest.jsonl").lstat().st_mode))
    before = source.lstat()
    destination = path.parent / ("wbpack-" + secrets.token_hex(16))
    require(not os.path.lexists(destination))
    # Commit the final name and inode to the data child before making that
    # name visible. A crash on either side leaves an identifiable copy.
    os.setxattr(source, MARK, marker(source, destination.name), os.XATTR_CREATE, follow_symlinks=False)
    os.removexattr(path, RESERVED, follow_symlinks=False)
    source.rename(destination)
    try:
        require(os.path.samestat(before, destination.lstat()) and size(path.parent, destination) <= budget)
        require(owned(destination))
        return destination
    except BaseException:
        if os.path.samestat(before, destination.lstat()) and not os.path.lexists(source):
            destination.rename(source)
        raise


def candidates(cfg):
    """Return a read-only inventory of stale, marked copies, never delete them.

    Callers must serialize review, deployment and staging in that order for a
    consistent view. The returned identities are valid only under those locks.
    The reviewer alone can declare a pending review expired.
    """
    state = directory(cfg["state"])
    require(state.name == "review-state")
    vault = directory(cfg["publish"]["vault"])
    now = time.time()

    def due():
        return {p for p, deadline in inventory(cfg, for_retirement=True) if now > deadline and owned(p)}

    roots = {p: p.lstat() for p in due()}
    for root in roots:
        if PACK.fullmatch(root.name):
            require(stat.S_ISREG((root / "manifest.jsonl").lstat().st_mode))
        size(vault, root)
    if roots:
        require(roots.keys() == due())
        require(all(stable(st, root.lstat()) for root, st in roots.items()))
    return roots
