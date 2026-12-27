"""Freeze one private application into a trusted operator-owned parent directory.

No project code is imported. The caller must use the trusted project loader to
validate question semantics and media on the frozen copy before activation.
"""

from contextlib import contextmanager, nullcontext
import ctypes
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import tempfile
import wave
import subprocess
import sys

LIMIT = 64 << 20
FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
# Linux can traverse an ancestor without asking to list its contents.
TRAVERSE = getattr(os, "O_PATH", os.O_RDONLY) | os.O_NOFOLLOW | os.O_DIRECTORY


class IntakeError(ValueError):
    """Only constant diagnostics are safe to surface outside the drop directory."""


class UnconfirmedCopy(IntakeError):
    """A renamed scratch copy may exist, but was never approved for use."""


class MissingRequest(IntakeError):
    """An application has not yet been submitted for this exact revision."""


def require(condition):
    if not condition:
        raise IntakeError("Invalid or unsafe private application")


def parts(relative):
    require(isinstance(relative, str) and "\\" not in relative and "\x00" not in relative)
    require(all(ord(c) >= 32 and ord(c) != 127 for c in relative))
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
    require(uid != info.st_uid and uid < 2**32 - 1)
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
            if ancestor:
                st = os.fstat(fd)
                require(
                    st.st_uid in (0, uid, os.getuid())
                    and (not st.st_mode & 0o022 or (st.st_uid == 0 and st.st_mode & stat.S_ISVTX))
                )
            else:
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


def read(parent, name, uid, limit, *, application=False):
    require(parts(name) == [name])
    try:
        handle = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
    except FileNotFoundError:
        if application:
            raise MissingRequest("Private application pending") from None
        raise
    try:
        initial = os.fstat(handle)
        if stat.S_ISLNK(initial.st_mode):
            raise OSError(errno.ELOOP, "Symbolic link")
        require(stat.S_ISREG(initial.st_mode) and initial.st_uid == uid)
        with os.fdopen(os.open(f"/proc/self/fd/{handle}", os.O_RDONLY | os.O_NONBLOCK), "rb") as source:
            info = os.fstat(source.fileno())
            require(stable(initial, info))
            owner(source.fileno(), uid)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= limit)
            data = source.read(info.st_size + 1)
            require(len(data) == info.st_size and stable(info, os.fstat(source.fileno())))
            require(stable(info, os.stat(name, dir_fd=parent, follow_symlinks=False)))
            return data
    finally:
        os.close(handle)


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def request(fd, uid, project, pr, head):
    require(type(pr) is int and pr > 0 and re.fullmatch("[a-f0-9]{40}", head))
    require(re.fullmatch("[a-z0-9][a-z0-9_-]{0,79}", project))
    data = read(fd, f"PR-{pr}-{head}.json", uid, 8192, application=True)
    obj = json.loads(data.decode(), object_pairs_hook=unique)
    require(
        isinstance(obj, dict)
        and obj.keys() - {"replace_version"}
        == {"project", "pr", "head", "data", "version", "count", "digest"}
    )
    require(type(obj["pr"]) is int and (obj["project"], obj["pr"], obj["head"]) == (project, pr, head))
    require(type(obj["count"]) is int and 1 <= obj["count"] <= 10000)
    for key in ("version", "replace_version"):
        if key in obj:
            require(re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", obj[key]))
            require(obj[key] not in {"prototype", "constructor", "tie"})
    require(obj.get("replace_version") != obj["version"])
    require(re.fullmatch("[a-f0-9]{64}", obj["digest"]))
    return obj


def check_layout(data):
    """Check declared word size before wave rounds it up to a byte width."""
    require(data[:4] == b"RIFF" and data[8:12] == b"WAVE")
    end = 8 + struct.unpack_from("<I", data, 4)[0]
    require(12 <= end <= len(data))
    offset, frame_size = 12, 0
    for _ in range(1024):
        require(offset + 8 <= end)
        name, length = struct.unpack_from("<4sI", data, offset)
        offset += 8
        require(offset + length <= end)
        if name == b"fmt ":
            require(frame_size == 0 and length >= 16)
            tag, channels, rate, bps, frame_size, bits = struct.unpack_from("<HHIIHH", data, offset)
            require(tag in (1, 65534) and bits == 16 and channels in (1, 2))
            require(frame_size == channels * 2 and bps == rate * frame_size)
            if tag == 65534:
                require(length >= 40)
                extra, valid_bits = struct.unpack_from("<HH", data, offset + 16)
                require(22 <= extra <= length - 18 and valid_bits == 16)
        elif name == b"data":
            require(frame_size and length > 0 and length % frame_size == 0)
            return
        offset += length + length % 2
    raise IntakeError("Missing sound data")


def write_copy(path, data):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        require(stream.write(data) == len(data))
        stream.flush()
        # Linux reports asynchronous write errors on the original description.
        os.fsync(stream.fileno())


def copy_set(fd, uid, target, obj, budget):
    data = read(fd, "manifest.jsonl", uid, min(LIMIT, budget))
    write_copy(target / "manifest.jsonl", data)
    require(b"\r" not in data.replace(b"\r\n", b"\n"))
    digest = hashlib.sha256(data)
    available = budget - len(data)
    folders_used, questions = set(), set()
    count = references = playback_bytes = 0
    seen = {}
    for line in io.BytesIO(data):
        if not line.strip():
            continue
        count += 1
        require(count <= obj["count"] and len(line) <= 1 << 20)
        item = json.loads(line.decode(), object_pairs_hook=unique)
        question = item["id"]
        require(isinstance(question, str) and question and question not in questions)
        questions.add(question)
        tracks = item["tracks"]
        require(isinstance(tracks, list) and 1 <= len(tracks) <= 64)
        references += len(tracks)
        require(references <= 20000)
        for track in tracks:
            path = track["path"]
            if path not in seen:
                *folders, filename = parts(path)
                folders_used.update(tuple(folders[:n]) for n in range(1, len(folders) + 1))
                require(len(folders_used) <= 2048)
                with directory(fd, folders, uid) if folders else nullcontext(fd) as parent:
                    wav = read(parent, filename, uid, min(LIMIT, available))
                # Match the service's PCM contract. Do not parse untrusted metadata
                # in an external decoder. Refuse a short payload even with a valid digest.
                check_layout(wav)
                with wave.open(io.BytesIO(wav), "rb") as stream:
                    n = stream.getnframes()
                    channels = stream.getnchannels()
                    require(channels in (1, 2) and stream.getsampwidth() == 2)
                    require(8000 <= stream.getframerate() <= 192000 and 0 < 2 * channels * n <= len(wav))
                    require(len(stream.readframes(n)) == 2 * n * channels)
                output = target / path
                directory_path = target
                for part in folders:
                    directory_path /= part
                    directory_path.mkdir(mode=0o700, exist_ok=True)
                write_copy(output, wav)
                available -= len(wav)
                seen[path] = hashlib.sha256(wav).hexdigest(), len(wav)
            checksum, size = seen[path]
            digest.update(checksum.encode("ascii"))
            playback_bytes += size
            require(playback_bytes <= 4 * budget)
    require(count == obj["count"] and digest.hexdigest() == obj["digest"])


def exclusive_move(source, destination):
    # Linux renameat2(AT_FDCWD, ..., RENAME_NOREPLACE). Never fall back to
    # overwriting a competing directory if the filesystem lacks this call.
    for path in (source, destination):
        require(b"\x00" not in os.fsencode(path))
    move = ctypes.CDLL(None, use_errno=True).renameat2
    move.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    require(move(-100, os.fsencode(source), -100, os.fsencode(destination), 1) == 0)


def sync_directory(fd):
    os.fsync(fd)


def sync_copy(root):
    def failed(exc):
        raise exc

    for _, _, _, folder in os.fwalk(root, topdown=False, onerror=failed):
        os.fsync(folder)


def capacity(parent, budget):
    # The trusted caller serializes reservations. Budget for worst-case block
    # rounding, directory metadata and a separate free-inode margin.
    disk = os.statvfs(parent)
    require(disk.f_favail >= 24000)
    require(disk.f_bavail * disk.f_frsize > budget + 48000 * max(4096, disk.f_frsize))


def freeze(*, inbox, owner_uid, project, pr, head, destination, max_bytes):
    """Copy only referenced WAV files. No writable link to the sender survives."""
    committed = False
    try:
        require(type(owner_uid) is int and owner_uid >= 0 and type(max_bytes) is int and max_bytes > 0)
        require(b"\x00" not in os.fsencode(destination))
        target = Path(destination)
        require(target.is_absolute() and target.name not in ("", ".."))
        root = os.fspath(inbox)
        require(root.startswith("/"))
        # opened rejects symlinks, foreign owners, writable ancestors (except
        # root sticky directories), and non-private target parents.
        from ops.retention import opened

        with opened(target.parent, receiving=True) as parent:
            pinned = Path(f"/proc/self/fd/{parent}")
            require(os.path.samestat(os.fstat(parent), pinned.stat()))
            anchored = pinned / target.name
            require(not os.path.lexists(anchored))
            capacity(pinned, max_bytes)
            stage = Path(tempfile.mkdtemp(prefix=".wb-upload-", dir=pinned))
            try:
                with directory(None, parts(root[1:]), owner_uid) as base:
                    obj = request(base, owner_uid, project, pr, head)
                    with directory(base, parts(obj["data"]), owner_uid) as fd:
                        copy_set(fd, owner_uid, stage, obj, max_bytes)
                result = dict(
                    root=str(target),
                    **{
                        k: v for k, v in obj.items() if k in ("version", "replace_version", "count", "digest")
                    },
                )
                sync_copy(stage)
                # All descriptors have closed. Moving the entire directory is the
                # commit point. No post-commit cleanup or second rename is needed.
                original = stage.lstat()
                exclusive_move(stage, anchored)
                committed = True
            except BaseException:
                if stage.exists():
                    shutil.rmtree(stage)
                raise
            try:
                sync_directory(parent)
                with opened(target.parent, receiving=True) as again:
                    require(os.path.samestat(os.fstat(parent), os.fstat(again)))
                    require(
                        os.path.samestat(original, os.stat(target.name, dir_fd=again, follow_symlinks=False))
                    )
            except (OSError, ValueError):
                raise UnconfirmedCopy("Unconfirmed private copy. Verify offline before retry.") from None
            return result
    except IntakeError:
        raise
    except (
        AttributeError,
        KeyError,
        OSError,
        ValueError,
        TypeError,
        OverflowError,
        RuntimeError,
        wave.Error,
        EOFError,
        ZeroDivisionError,
        struct.error,
    ):
        if committed:
            raise UnconfirmedCopy("Unconfirmed private copy. Verify offline before retry.") from None
        raise IntakeError("Unreadable or malformed private application") from None


def validate(trusted, pages, slug, spec, count):
    # Only the site's trusted loader is on the isolated import path. The
    # candidate data and public task are read as files, never imported.
    script = """
import json, sys, resource
from pathlib import Path
resource.setrlimit(resource.RLIMIT_AS, (1536 << 20, 1536 << 20))
resource.setrlimit(resource.RLIMIT_CPU, (120, 120))
sys.path.insert(0, sys.argv[1])
from core.private_steps import load_submission
p = load_submission(Path(sys.argv[2]), sys.argv[3], json.load(sys.stdin))
if len(p['items']) != int(sys.argv[4]):
    sys.exit(2)
print(p['fingerprint'])
"""
    result = subprocess.run(
        [sys.executable, "-IB", "-c", script, trusted, pages, slug, str(count)],
        input=json.dumps(spec),
        capture_output=True,
        text=True,
        timeout=240,
        env={},
    )
    require(result.returncode == 0 and re.fullmatch("[0-9a-f]{64}", result.stdout.strip()))
    return result.stdout.strip()


def stage_submission(cfg, rule, project, pr, head, trusted, previous, make_spec):
    """Produce a private, unbound copy only. No approval, deployment, or Git writes.

    Inputs except the inbox contents must come from the installed operator,
    with the caller holding its author and deploy locks. The private staging
    lock additionally serializes space checks across the entire write.
    """
    from ops.retention import staging, finish_copy

    require(cfg["publish"]["projects"][project] == rule and rule["enabled"] is True)
    with staging(cfg, rule["max_bytes"]) as (path, verify_lock):
        data = freeze(
            inbox=rule["inbox"],
            owner_uid=rule["owner_uid"],
            project=project,
            pr=pr,
            head=head,
            destination=path / "data",
            max_bytes=rule["max_bytes"],
        )
        require(data.get("replace_version") == previous)
        # Only the private material uses the staging quota. The shallow Git
        # checkout lives in a separate disposable directory.
        with tempfile.TemporaryDirectory(prefix="wb-public-") as checkout:
            pages = Path(checkout)
            spec, tree = make_spec(pages, data)
            require(spec["root"] == data["root"] and spec["version"] == data["version"])
            require(re.fullmatch("[a-f0-9]{40}", tree))
            require(re.fullmatch(str(pr) + r"-[0-9a-f]{40}-" + head + r"[.]json", spec.get("receipt", "")))
            for key in ("codes", "roles", "listener_visible"):
                require(key in rule and spec.get(key) == rule[key])
            fingerprint = validate(trusted, pages, project, spec, data["count"])
        destination = finish_copy(path, verify_lock)
        spec.update(root=str(destination), expected_fingerprint=fingerprint)
        return dict(
            tree=tree,
            spec=spec,
            rule=rule,
            count=data["count"],
            digest=data["digest"],
            fingerprint=fingerprint,
            replace_version=previous,
        )
