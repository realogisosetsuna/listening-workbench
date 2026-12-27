"""Guard private copies. Only the active staging operation removes its own
scratch directory. Frozen packages are never retired by this module.
The staging lock serializes all admissions and promotions. A newly published
activation receipt only changes a pack from charged to retained, never the reverse.
"""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat

from ops.intake import read, UnconfirmedCopy, exclusive_move, unique, stable, TRAVERSE, FLAGS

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
def opened(path, *, runtime=False, receiving=False):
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
        require(st.st_uid == os.getuid() and not st.st_mode & (0o022 if runtime else 0o077))
        if receiving:
            require(not runtime)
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


def _tree_digest(root):
    # Inventory callers cache each unique root only for one locked scan.
    def visit(fd):
        before = os.fstat(fd)
        require(before.st_uid == os.getuid() and not before.st_mode & 0o077)
        entries = {}
        for name in sorted(os.listdir(fd)):
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(st.st_mode):
                child = os.open(name, FLAGS | os.O_DIRECTORY, dir_fd=fd)
                try:
                    require(stable(st, os.fstat(child)))
                    entries[name] = ["dir", visit(child)]
                finally:
                    os.close(child)
            else:
                entries[name] = ["file", hashlib.sha256(read(fd, name, os.getuid(), 64 << 20)).hexdigest()]
            require(stable(st, os.stat(name, dir_fd=fd, follow_symlinks=False)))
        require(stable(before, os.fstat(fd)))
        return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()

    with opened(root) as fd:
        return visit(fd)


def _package_key(spec, cache):
    # Audience changes have no bearing on physical storage. The same
    # approved material keeps its storage identity on a narrower rollback.
    root = directory(spec["root"])
    require(PACK.fullmatch(root.name))
    stored = os.getxattr(root, MARK, follow_symlinks=False).decode("ascii")
    require(re.fullmatch(r"[0-9]+:[0-9]+:" + root.name, stored))
    immutable = {k: v for k, v in spec.items() if k not in ("codes", "roles", "listener_visible")}
    binding = hashlib.sha256(json.dumps(immutable, sort_keys=True).encode()).hexdigest()
    if root not in cache:
        cache[root] = _tree_digest(root)
    return dict(binding=binding, marker=stored, tree=cache[root])


def _activated(state, filename, snapshot, cache):
    receipt = state / "activated" / filename
    if not os.path.lexists(receipt):
        return {}
    proof = config(receipt)
    require(proof["release"] + ".json" == filename)
    projects = proof["projects"]
    require(isinstance(projects, dict))
    # If a study is omitted from a later view it loses quota credit. Its
    # unreferenced files remain charged and are never deleted here.
    projects = {k: v for k, v in projects.items() if k in snapshot}
    for slug, key in projects.items():
        require(_package_key(snapshot[slug], cache) == key)
    return projects


def mark_activated(state, sha, active_roots):
    """Called under deploy.lock only after the production health and version probes."""
    # Inputs are the trusted operator's verified project -> pack paths.
    # No runtime binding or change to the application schema is made here.
    projects = set(active_roots)
    if not projects:
        return
    state = directory(state)
    require(re.fullmatch(r"[a-f0-9]{40}", sha) and (state / "current").resolve(strict=True).name == sha)
    filename = sha + ".json"
    snapshot = config(state / "bindings" / filename)
    for slug in projects:
        root = directory(active_roots[slug])
        require(str(root) == snapshot[slug]["root"] and PACK.fullmatch(root.name))
    # A later restart may narrow the visible set. Keep older evidence for
    # rollback without crediting any project that has never actually run.
    folder = state / "activated"
    folder.mkdir(mode=0o700, exist_ok=True)
    directory(folder)
    cache = {}
    previous = _activated(state, filename, snapshot, cache)
    if projects <= previous.keys():
        return
    updated = dict(previous)
    for slug in projects - previous.keys():
        spec = snapshot[slug]
        key = _package_key(spec, cache)
        # A different deployment may reuse a restored package. Check all
        # matching receipts before crediting it for this release. A new pack
        # without an existing approved identity still needs its original inode.
        known = False
        for name, _, row in records(folder):
            require(row["release"] + ".json" == name)
            prior = row["projects"].get(slug)
            if prior and prior["binding"] == key["binding"]:
                require(prior == key)
                known = True
        require(known or owned(Path(spec["root"])))
        updated[slug] = key
    proof = dict(release=sha, projects=updated)
    tmp = folder / (".staging-" + secrets.token_hex(16))
    with tmp.open("x", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(proof, stream)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(folder / filename)
    with opened(folder) as fd:
        os.fsync(fd)
    with opened(state) as parent:
        os.fsync(parent)


def disjoint(path, vault):
    """Compare filesystem paths as well as visible names across Linux bind mounts.

    The operator controls the mount namespace. Nested mounts inside either
    data tree are unsupported. Old, absent manual roots can still be compared.
    """
    path = Path(path)
    require(path.is_absolute())
    path, vault = path.resolve(), Path(vault).resolve()
    require(not path.is_relative_to(vault) and not vault.is_relative_to(path))

    def decode(field):
        return Path(os.fsdecode(re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), field)))

    mounts = {}
    for line in Path("/proc/self/mountinfo").read_bytes().splitlines():
        _, _, device, root, point, _ = line.split(b" ", 5)
        point = decode(point)
        for location in (path, vault):
            require(point == location or not point.is_relative_to(location))
            if location.is_relative_to(point):
                row = (len(point.parts), device, decode(root) / location.relative_to(point))
                if location not in mounts or mounts[location][0] < row[0]:
                    mounts[location] = row
                elif mounts[location][0] == row[0]:
                    require(mounts[location] == row)
    _, a, source = mounts[path]
    _, b, private = mounts[vault]
    require(a != b or (not source.is_relative_to(private) and not private.is_relative_to(source)))


def inventory(cfg):
    """Keep charging frozen candidates until the production worker has served them.

    A snapshot, PR merge, version registration or current link alone cannot
    establish successful activation. Interrupted attempts remain charged.
    """
    state = directory(cfg["state"])
    vault = directory(cfg["publish"]["vault"])
    final = set()
    cache = {}
    settings = config(state.parent / "deploy.json")
    require(settings["state"] == str(state.parent))
    manual = Path(settings["runtime"]) / "projects.json"
    with opened(manual.parent, runtime=True) as fd:
        try:
            os.stat(manual.name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pending = {}
        else:
            pending = config(manual)
        require(os.path.samestat(os.fstat(fd), manual.parent.lstat()))
    for spec in pending.values():
        path = Path(spec["root"])
        disjoint(path, vault)
    for filename, _, snapshot in records(state.parent / "bindings"):
        activated = _activated(state.parent, filename, snapshot, cache)
        for slug, spec in snapshot.items():
            path = Path(spec["root"])
            require(path.is_absolute() and not vault.is_relative_to(path.resolve()))
            if path.resolve().is_relative_to(vault):
                require(path.parent == vault and PACK.fullmatch(path.name))
                require(re.fullmatch(r"[a-f0-9]{40}\.json", filename) and path == path.resolve())
                directory(path)
                if slug in activated:
                    final.add(path)
            else:
                disjoint(path, vault)
    for root in vault.iterdir():
        require(PACK.fullmatch(root.name) or TEMP.fullmatch(root.name))
        directory(root)
        if root not in final:
            yield root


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
            if not (temporary or top and name == "manifest.jsonl" or name.lower().endswith(".wav")):
                with os.fdopen(os.open(name, FLAGS, dir_fd=fd), "rb") as stream:
                    require(stable(st, os.fstat(stream.fileno())))
                    header = stream.read(12)
                    require(header[:4] == b"RIFF" and header[8:] == b"WAVE")
            total += st.st_size
            require(stable(st, os.stat(name, dir_fd=fd, follow_symlinks=False)))
    require(stable(before, os.fstat(fd)))
    return total, entries


def check_capacity(cfg, max_bytes):
    """Read-only estimate. No reservations. Any writer must lock across checks and writes."""
    try:
        require(type(max_bytes) is int and 0 < max_bytes <= LIMIT)
        for root in inventory(cfg):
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
    lock = state.parent / "staging.lock"
    with locked(lock) as fd:

        def verify_lock():
            st = os.fstat(fd)
            require(st.st_nlink == 1 and os.path.samestat(st, lock.lstat()))

        check_capacity(cfg, max_bytes)
        vault = directory(cfg["publish"]["vault"])
        path = vault / ("wbtemp-" + secrets.token_hex(16))
        path.mkdir(mode=0o700)
        before = path.lstat()
        quarantine = False
        try:
            claim(path)
            os.setxattr(path, RESERVED, str(max_bytes).encode(), os.XATTR_CREATE, follow_symlinks=False)
            yield path, verify_lock
        except UnconfirmedCopy:
            # freeze committed inside this directory but could not confirm
            # durability. Preserve the evidence under the charged temp name.
            quarantine = True
            require(os.path.samestat(before, path.lstat()))
            os.removexattr(path, RESERVED, follow_symlinks=False)
            raise
        finally:
            require(os.path.samestat(before, path.lstat()))
            if not quarantine:
                shutil.rmtree(path)


def finish_copy(path, verify_lock):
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
    with opened(source) as child:
        os.fsync(child)
    verify_lock()
    exclusive_move(source, destination)
    # A directory sync error leaves an identifiable, unconfirmed candidate
    # charged to the quota. Do not hand the name to the publication layer.
    with opened(path) as parent, opened(path.parent) as vault:
        os.fsync(vault)
        os.fsync(parent)
    verify_lock()
    require(os.path.samestat(before, destination.lstat()) and size(path.parent, destination) <= budget)
    require(owned(destination))
    return destination
