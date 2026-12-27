"""Prepare a private request for the checked-out project. No network or Git writes.

This offline client can only create an untrusted request. It cannot activate a
study, approve a PR, change grants or provide the service with any credential.
An independent operator installation is required to receive requests. It must
obtain ownership from the host, recheck the exact Git commit and experiment
rules against the reviewed code, freeze and validate data, and gate publication
against current access and review decisions. Never deploy the source directory.
"""

import sys

if __name__ == "__main__" and not sys.flags.isolated:
    raise SystemExit("请在候选仓库根目录使用 python -IB 运行独立可信工具。")

import argparse
from contextlib import contextmanager
import ctypes
import errno
import getpass
import hashlib
import io
import json
import os
from pathlib import Path
import re
import pwd
import secrets
import stat
import struct
import subprocess
import warnings

# The operator distributes a separate trusted checkout. Never put the candidate
# or its dependencies on sys.path. Isolated mode also ignores PYTHONPATH.
TOOLS = Path(__file__).resolve().parents[1]
ROOT = Path.cwd() if __name__ == "__main__" else TOOLS
if __name__ == "__main__":
    if ROOT.is_relative_to(TOOLS) or TOOLS.is_relative_to(ROOT) or not (ROOT / ".git").exists():
        raise SystemExit("请在候选仓库根目录运行另一独立目录中的可信登记工具。")
    sys.path.insert(0, str(TOOLS))

from core.contract import ROLES, identifier, validate_task
from core.dialect import PROJECTS as DIALECT_PROJECTS
from core.private_steps import check_prompts
from core.projects import SLUG, pcm, read_beneath
from ops.intake import LIMIT, IntakeError, check_layout, parts, reader, unique

MAX_BYTES = 1 << 30


class RequestError(ValueError):
    """Only fixed messages may be shown to the contributor."""


def require(ok, message):
    if not ok:
        raise RequestError(message)


def checked_head(project):
    def git(*args):
        return subprocess.check_output(
            ["git", "--no-replace-objects", "--no-optional-locks", *args],
            cwd=ROOT,
            env=dict(
                PATH=os.defpath,
                GIT_CONFIG_NOSYSTEM="1",
                GIT_CONFIG_GLOBAL=os.devnull,
                GIT_ALLOW_PROTOCOL="",
                GIT_NO_LAZY_FETCH="1",
            ),
            stderr=subprocess.PIPE,
            timeout=30,
        )

    head = git("rev-parse", "HEAD").decode().strip()
    path = f"evaluations/{project}"
    changed = "请先提交并推送项目文件，确认当前分支与 PR 的最新提交一致。"
    require(re.fullmatch("[a-f0-9]{40}", head), changed)
    # Only read raw objects. Never invoke status, filters or working-tree hooks.
    names = {"task.json", "page.html", "style.css", "page.js"}
    tracked = {}
    for entry in git("ls-tree", "-rz", head, "--", path).split(b"\0"):
        if entry:
            meta, name = entry.decode().split("\t", 1)
            mode, kind, oid = meta.split()
            require(
                mode == "100644" and kind == "blob" and name in {f"{path}/{n}" for n in names},
                "请仅提交 task.json 及可选的 page.html、page.js 和 style.css 普通文件。",
            )
            tracked[name] = oid
    task = f"{path}/task.json"
    require(
        task in tracked and set(tracked) == {path + "/" + p.name for p in (ROOT / path).iterdir()}, changed
    )
    blobs = {}
    for key, oid in tracked.items():
        require(int(git("cat-file", "-s", oid)) <= 512 << 10, changed)
        blobs[key] = git("cat-file", "blob", oid)
        require(blobs[key] == read_beneath(ROOT, key, 512 << 10), changed)
    definition = json.loads(blobs[task].decode(), object_pairs_hook=unique)
    validate_task(definition)
    require(definition.get("renderer", "standard") in ("standard", "custom"), "只支持通用或自定义页面。")
    if definition.get("renderer") == "custom":
        # Match read_components using the already-checked bytes, never a
        # second path lookup in a potentially changing checkout.
        for name, closing in (("page.html", None), ("style.css", "</style"), ("page.js", "</script")):
            raw = blobs.get(f"{path}/{name}")
            require(raw is not None and len(raw) <= 256 << 10, "自定义页面组件缺失或过大。")
            content = raw.decode()
            require(not closing or closing not in content.lower(), "自定义页面包含不允许的闭合标签。")
    return head, definition


def searchable(path, uid, groups):
    """Check Linux DAC search permission. Only the receiving host can confirm actual receipt."""
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode), "父路径必须为普通目录。")
    if info.st_uid == uid:
        return info.st_mode & stat.S_IXUSR
    try:
        acl = os.getxattr(path, "system.posix_acl_access")
    except OSError as exc:
        if exc.errno != errno.ENODATA:
            raise
        return info.st_mode & (stat.S_IXGRP if info.st_gid in groups else stat.S_IXOTH)
    require(acl[:4] == b"\x02\0\0\0", "无法核对父目录的访问权限。")
    matches = []
    for tag, bits, identity in struct.iter_unpack("<HHI", acl[4:]):
        if tag == 2 and identity == uid:
            return bits & 1 and info.st_mode & stat.S_IXGRP
        if (tag == 4 and info.st_gid in groups) or (tag == 8 and identity in groups):
            matches.append(bits & 1)
    if matches:
        return any(matches) and info.st_mode & stat.S_IXGRP
    return info.st_mode & stat.S_IXOTH


def checked_fd(fd, service, directory):
    info = os.fstat(fd)
    require(info.st_uid == os.getuid(), "请核对目录及文件的所有者。")
    if directory:
        try:
            os.stat(".git", dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise RequestError("请使用仓库外的真实目录。")
    else:
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "只允许无硬链接的普通文件。")
    require(reader(fd, info) == service, "目录与文件须向相同的服务账号单独授权。")
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size


@contextmanager
def beneath(parent, relative, service, *, directory=False):
    """Walk from an open directory and validate each actual descriptor."""
    names = parts(relative)
    fd = os.dup(parent)
    try:
        for i, name in enumerate(names):
            folder = directory or i < len(names) - 1
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            child = os.open(name, flags | (os.O_DIRECTORY if folder else 0), dir_fd=fd)
            os.close(fd)
            fd = child
            stamp = checked_fd(fd, service, folder)
        yield fd, stamp
        require(checked_fd(fd, service, directory) == stamp, "材料读取期间发生变化，请重试。")
    finally:
        os.close(fd)


def read_private(parent, relative, service, stamps, limit=LIMIT):
    with beneath(parent, relative, service) as (fd, stamp):
        size = stamp[-1]
        require(0 < size <= limit, "文件为空或过大。")
        with os.fdopen(os.dup(fd), "rb") as source:
            raw = source.read(size + 1)
        require(len(raw) == size, "文件长度已变化。")
        stamps[relative] = stamp
        return raw


def publish(inbox, request, service, pinned):
    name = f"PR-{request['pr']}-{request['head']}.json"
    raw = json.dumps(request, ensure_ascii=False).encode()
    require(len(raw) <= 8192, "申请过大，请缩短数据目录名称。")
    # Keep a single link even if interrupted immediately after RENAME_NOREPLACE.
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    tmp = ".submit-" + secrets.token_hex(16)
    base = os.dup(pinned)
    try:
        info = os.fstat(base)
        require(os.path.samestat(info, inbox.lstat()), "交付目录已变化。")
        require(
            info.st_uid == os.getuid() and reader(base, info) == reader(base, info, default=True) == service,
            "请核对交付目录及默认 ACL。",
        )
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=base)
        try:
            with os.fdopen(fd, "wb") as temp:
                if service != os.getuid():
                    os.fchmod(fd, 0o640)
                require(reader(fd, os.fstat(fd)) == service, "请核对交付目录的默认 ACL。")
                temp.write(raw)
                temp.flush()
                os.fsync(fd)
            if rename(base, tmp.encode(), base, name.encode(), 1) != 0:
                require(ctypes.get_errno() == errno.EEXIST, "文件系统不支持安全登记，请联系维护者。")
                require(
                    read_private(base, name, service, {}, 8192) == raw,
                    "已有不同申请。请更新 PR 提交后重新登记。",
                )
            os.fsync(base)
        finally:
            try:
                os.unlink(tmp, dir_fd=base)
            except FileNotFoundError:
                pass
    finally:
        os.close(base)


def submit(project, pr, inbox, data, version, replace_version=None, service_user=None):
    require(
        isinstance(project, str)
        and SLUG.fullmatch(project)
        and project not in DIALECT_PROJECTS
        and type(pr) is int
        and pr > 0
        and identifier(version),
        "请核对项目名、PR 编号和版本。",
    )
    if replace_version is not None:
        require(
            identifier(replace_version) and replace_version != version, "请核对旧版本号，新旧版本不能相同。"
        )
    head, task = checked_head(project)
    require(
        all(p.is_absolute() and p.resolve(strict=True) == p for p in (inbox, data))
        and data != inbox
        and data.is_relative_to(inbox),
        "请填写交付目录和其下数据子目录的绝对路径，不使用软链接。",
    )
    require(not any((p / ".git").exists() for p in inbox.parents), "请将私有目录放在仓库外。")
    parts(str(inbox)[1:])
    # The operator supplies the expected service login separately. Never infer
    # that identity from the ACL being checked. Owner-only directories are
    # useful in isolated same-uid tests, but cannot serve as shared inboxes.
    service = pwd.getpwnam(service_user).pw_uid if service_user else os.getuid()
    require(not service_user or service not in (os.getuid(), 0), "服务账号须为单独的非特权用户。")
    if service_user:
        groups = os.getgrouplist(service_user, pwd.getpwnam(service_user).pw_gid)
        require(all(searchable(p, service, groups) for p in inbox.parents), "服务账号缺少父目录穿越权限。")
    for parent in reversed(inbox.parents):
        st = parent.lstat()
        require(
            stat.S_ISDIR(st.st_mode)
            and st.st_uid in (0, os.getuid(), service)
            and (not st.st_mode & 0o022 or (st.st_uid == 0 and st.st_mode & stat.S_ISVTX)),
            "请检查父目录的归属及写权限。",
        )
    pinned = os.open(inbox, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        checked_fd(pinned, service, True)
        _submit(project, pr, inbox, data, version, replace_version, service, head, pinned, task)
    finally:
        os.close(pinned)


def checked_tracks(item, task, questions):
    # Match read_item's schema without reopening audio through unpinned paths.
    require(
        isinstance(item, dict)
        and item.keys() <= {"id", "tracks", "steps"}
        and identifier(item.get("id"))
        and item["id"] not in questions,
        "题目编号无效、重复或包含未知字段。",
    )
    questions.add(item["id"])
    tracks = item.get("tracks")
    require(isinstance(tracks, list) and 1 <= len(tracks) <= 64, "每题请提供 1 至 64 条音轨。")
    ids = set()
    for track in tracks:
        require(
            isinstance(track, dict)
            and track.keys() == {"id", "role", "path"}
            and identifier(track["id"])
            and track["id"] not in ids
            and isinstance(track["role"], str)
            and track["role"] in ROLES
            and isinstance(track["path"], str),
            "音轨编号、角色、路径或属性无效，同题音轨编号须唯一。",
        )
        ids.add(track["id"])
    check_prompts(task["steps"], item.get("steps", task["steps"]), tracks)
    return tracks


def _submit(project, pr, inbox, data, version, replace_version, service, head, pinned, task):
    folder = data.relative_to(inbox).as_posix()
    stamps, hashes = {}, {}
    folders, questions = set(), set()
    total = count = playback = 0
    with beneath(pinned, folder, service, directory=True) as (root, identity):
        manifest = read_private(root, "manifest.jsonl", service, stamps, min(LIMIT, MAX_BYTES))
        available = MAX_BYTES - len(manifest)
        require(b"\r" not in manifest.replace(b"\r\n", b"\n"), "请用 LF 或 CRLF 分隔清单行。")
        digest = hashlib.sha256(manifest)
        for row in io.BytesIO(manifest):
            if not row.strip():
                continue
            count += 1
            require(len(row) <= 1 << 20, "题单每行最多 1 MiB。")
            tracks = checked_tracks(json.loads(row.decode(), object_pairs_hook=unique), task, questions)
            total += len(tracks)
            require(count <= 10000 and total <= 20000, "申请上限为 10000 题及 20000 次音轨引用。")
            for track in tracks:
                path = track["path"]
                if path not in hashes:
                    names = parts(path)
                    folders.update(tuple(names[:n]) for n in range(1, len(names)))
                    require(len(folders) <= 2048, "音频子目录总数超过 2048。")
                    raw = read_private(root, path, service, stamps, min(LIMIT, available))
                    check_layout(raw)
                    pcm(raw)
                    available -= len(raw)
                    hashes[path] = hashlib.sha256(raw).hexdigest().encode("ascii")
                digest.update(hashes[path])
                playback += stamps[path][-1]
                require(playback <= 4 * MAX_BYTES, "音轨按引用次数累计的字节数超过授权额度的四倍。")
    require(count and (head, task) == checked_head(project), "题单为空或项目已变化，请重新核对。")
    # Check names once more after reading. The receiver must independently freeze,
    # rehash and validate every file before it can consider the request.
    with beneath(pinned, folder, service, directory=True) as (root, current):
        require(current == identity, "数据目录已变化。")
        for path, stamp in stamps.items():
            with beneath(root, path, service) as (_, actual):
                require(actual == stamp, "材料已变化。")
    publish(
        inbox,
        dict(
            project=project,
            pr=pr,
            head=head,
            data=folder,
            version=version,
            count=count,
            digest=digest.hexdigest(),
            **({"replace_version": replace_version} if replace_version is not None else {}),
        ),
        service,
        pinned,
    )
    print(
        f"已在交付目录写入申请，等候服务端确认。PR #{pr}，提交 {head}，共 {count} 题。请确认已推送此提交，更新提交后需重新登记。"
    )


class Parser(argparse.ArgumentParser):
    def error(self, message):
        super().error("参数有误，请用 --help 查看用法。")


def main():
    parser = Parser(description="使用已推送的提交，在私有交付目录登记 PR 绑定申请。不会上传到 GitHub。")
    parser.add_argument("--project", required=True)
    parser.add_argument("--service-user", required=True, help="站长通过可信渠道告知的服务账号")
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--paths-stdin", action="store_true", help="从私有管道按行读取交付目录与数据目录")
    parser.add_argument("--version", required=True)
    parser.add_argument(
        "--replace-version", help="换版时填写当前线上版本号，表示已安排旧答卷导出并同意换版。首次上线省略。"
    )
    try:
        args = parser.parse_args()
        require(args.service_user, "请指定服务账号。")
        if vars(args).pop("paths_stdin"):
            require(stat.S_ISFIFO(os.fstat(sys.stdin.fileno()).st_mode), "请用私有管道传入两行路径。")
            rows = sys.stdin.read(8193)
            require(len(rows) <= 8192 and len(rows.splitlines()) == 2, "请检查两行路径。")
            args.inbox, args.data = map(Path, rows.splitlines())
        else:
            require(sys.stdin.isatty(), "请在交互终端运行，或用私有管道配合 --paths-stdin。")
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                args.inbox = Path(getpass.getpass("请粘贴交付目录的绝对路径，输入将隐藏 > "))
                args.data = Path(getpass.getpass("请粘贴数据子目录的绝对路径，输入将隐藏 > "))
        submit(**vars(args))
    except RequestError as error:
        parser.exit(1, f"{error}\n")
    except IntakeError:
        parser.exit(1, "请核对交付目录的访问和默认 ACL、材料读取权限、相对路径及题单格式。\n")
    except subprocess.SubprocessError:
        parser.exit(1, "请检查 Git 仓库和当前提交。\n")
    except Exception:
        parser.exit(1, "无法登记。请检查目录权限、题单、WAV 和页面定义，并用本地预览复测。\n")


if __name__ == "__main__":
    main()
