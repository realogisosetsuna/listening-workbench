"""Operator-only enrollment. Run the trusted installation, never a contributor branch."""

import argparse
from copy import deepcopy
from contextlib import closing, contextmanager
import fcntl
import getpass
import json
import os
from pathlib import Path
import pwd
import re
import sqlite3
import subprocess
import sys
import tempfile
import warnings

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ops import intake, publishing, retention

STATE = Path(__file__).resolve().parents[1]
INIT_BACKUP = ".review-before-init"
load = publishing.load
FAMILY_LIMIT = 20  # Includes the root and paused projects.


def need(ok, message):
    if not ok:
        raise SystemExit(message)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write(path, obj, *, create_only=False):
    stream = tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8")
    temp = Path(stream.name)
    try:
        with stream:
            json.dump(obj, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        if create_only:
            path.hardlink_to(temp)
        else:
            temp.replace(path)
        sync_directory(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def manual_bindings(path):
    message = "请核对原手工项目配置与线上绑定快照"
    need(path.is_file() and not path.is_symlink(), message)
    entries = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=intake.unique)
    need(isinstance(entries, dict), message)
    for slug, spec in entries.items():
        need(publishing.SLUG.fullmatch(slug) and isinstance(spec, dict), message)
        codes, version = spec.get("codes"), spec.get("version")
        need(
            spec.keys()
            <= {"root", "codes", "version", "listener_visible", "roles", "expected_fingerprint", "receipt"}
            and isinstance(spec.get("root"), str)
            and Path(spec["root"]).is_absolute()
            and isinstance(version, str)
            and re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", version)
            and version not in {"prototype", "constructor", "tie"}
            and type(spec.get("listener_visible", False)) is bool
            and isinstance(codes, list)
            and codes
            and all(isinstance(k, str) and k for k in codes)
            and len(set(codes)) == len(codes),
            message,
        )
        if "roles" in spec:
            roles = spec["roles"]
            need(
                isinstance(roles, dict)
                and roles.keys() == set(codes)
                and all(v in ("developer", "annotator", "listener") for v in roles.values()),
                message,
            )
    return entries


def check_manual(state, runtime):
    need(runtime.is_absolute() and runtime.is_dir(), "请核对运行目录")
    current = (state / "current").resolve(strict=True).name
    need(publishing.SHA.fullmatch(current), "请先核对当前发布版本")
    snapshot = manual_bindings(state / "bindings" / (current + ".json"))
    path = runtime / "projects.json"
    if not os.path.lexists(path):
        need(not snapshot, "当前站点有已绑定任务，请先恢复手工项目配置")
        # Older sites with no projects omitted this file. Do not replace a racing writer.
        write(path, {}, create_only=True)
    need(manual_bindings(path) == snapshot, "手工项目配置与线上版本不同，请先核对待发布变更")


def initialize(state, cfg, settings, publish, confirmed=None):
    # Both services are locked. Preserve the original inode so rollback works even
    # on a full disk. The deployment switch is the commit point for both files.
    review, deploy, backup = state / "review.json", state / "deploy.json", state / INIT_BACKUP
    need(not os.path.lexists(state / "switch-from"), "请先完成中断的部署恢复")
    retry = backup.exists()
    if retry:
        old = load(backup)
        need(
            "publish" not in old and cfg in (old, old | {"publish": publish}),
            "上次初始化中断，请核对配置后用原参数重试",
        )
    else:
        need("publish" not in cfg and not settings.get("publisher"), "请勿重复初始化")
    runtime = Path(settings["runtime"])
    check_manual(state, runtime)
    current = (state / "current").resolve(strict=True).name
    roles = publishing.credentials(runtime)
    for spec in publishing.manual_rules(runtime, Path(publish["vault"]), {}, strict=True).values():
        if "roles" not in spec:
            need(confirmed == current, "请核对当前授权与角色后指定 --confirm-current-roles 和完整线上 SHA")
        publishing.pin(spec, roles)
    if settings.get("publisher") is True:
        need("publish" in cfg, "请核对两份配置")
        backup.unlink()
        sync_directory(state)
        return
    if not retry:
        backup.hardlink_to(review)
    try:
        sync_directory(state)
        write(review, cfg | {"publish": publish})
        write(deploy, settings | {"publisher": True, "legacy_roles": roles, "legacy_sha": current})
    except BaseException:
        if load(deploy).get("publisher") is not True:
            if backup.samefile(review):
                backup.unlink()
            else:
                backup.replace(review)
            sync_directory(state)
        raise
    backup.unlink()
    sync_directory(state)


@contextmanager
def locked(state):
    # The same two locks are held by review and deployment while they use the grants.
    with (state / "review-state/lock").open("a") as a, (state / "deploy.lock").open("a") as b:
        for lock in (a, b):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def github_id(login):
    need(re.fullmatch("[a-zA-Z0-9-]{1,39}", login), "请检查 GitHub 用户名")
    data = json.loads(
        subprocess.run(
            ["gh", "api", "--hostname", "github.com", f"users/{login}"],
            capture_output=True,
            check=True,
            text=True,
            timeout=30,
        ).stdout
    )
    need(
        data["type"] == "User"
        and data["login"].lower() == login.lower()
        and type(data["id"]) is int
        and data["id"] > 0,
        "GitHub 账号不匹配",
    )
    return str(data["id"])


def synced(state, repo):
    sha = subprocess.run(
        ["gh", "api", "--hostname", "github.com", f"repos/{repo}/commits/main", "-q", ".sha"],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.strip()
    return bool(publishing.SHA.fullmatch(sha) and sha == (state / "current").resolve(strict=True).name)


def family_root(cfg, slug):
    families = cfg["publish"].get("families", [])
    publishing.check(isinstance(families, list) and all(p in cfg["publish"]["projects"] for p in families))
    roots = [p for p in families if slug == p or slug.startswith(p + "-")]
    publishing.check(len(roots) <= 1)
    return roots[0] if roots else None


def available(state, cfg, runtime, slug, *, family=False):
    def conflicts(name):
        return name == slug or (family and name.startswith(slug + "-"))

    snapshots = publishing.private(state / "bindings")
    active = (state / "current").resolve(strict=True)
    need((snapshots / (active.name + ".json")).is_file(), "请核对当前绑定快照")
    for snapshot in snapshots.iterdir():
        if snapshot.suffix == ".json" and any(map(conflicts, manual_bindings(snapshot))):
            return False
    existing = set(cfg["publish"]["projects"]) | set(manual_bindings(runtime / "projects.json"))
    for names in cfg["authors"].values():
        existing.update(names)
    pages = active / "evaluations"
    if os.path.lexists(pages):
        existing.update(p.name for p in pages.iterdir())
    if any(map(conflicts, existing)):
        return False
    # Old versions can outlive their release directories and their bindings.
    database = runtime / "workbench.sqlite3"
    if not database.is_file() or database.is_symlink():
        return False
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        return not db.execute(
            "SELECT 1 FROM project_versions WHERE project=? OR (? AND instr(project, ?)=1) LIMIT 1",
            (slug, family, slug + "-"),
        ).fetchone()


def check_inbox(inbox, uid):
    source = Path(inbox)
    need(uid not in (0, os.getuid()), "请使用协作者独立的普通系统账号")
    need(source.is_absolute() and str(source) == inbox, "请填写规范的绝对路径")
    with intake.directory(None, intake.parts(inbox[1:]), uid) as directory:
        info = os.fstat(directory)
        need(
            intake.reader(directory, info, default=True) == os.getuid() and not os.access(source, os.W_OK),
            "交付目录须通过默认 ACL 单独授权服务只读",
        )


def expand_family(cfg, uid, slug, base, review_lock):
    """Materialize one exact grant from the trusted base before charging a review.

    review_lock is the open file already held by review.main. A busy deploy
    lock or an outstanding release must be retried without a model invocation.
    """
    if not isinstance(slug, str) or not publishing.SLUG.fullmatch(slug) or "publish" not in cfg:
        return False
    root = family_root(cfg, slug)
    if not root or slug in cfg["publish"]["projects"] or not publishing.SLUG.fullmatch(slug[len(root) + 1 :]):
        return False
    rule = cfg["publish"]["projects"][root]
    names = cfg["authors"].get(uid, [])
    if rule["author"] != uid or rule["enabled"] is not True or root not in names:
        return False
    if sum(family_root(cfg, p) == root for p in cfg["publish"]["projects"]) >= FAMILY_LIMIT:
        return False
    review_state = publishing.private(cfg["state"])
    state = review_state.parent
    publishing.check(review_state.name == "review-state" and review_lock is not None)
    fd = review_lock.fileno()
    publishing.check(os.path.samestat(os.fstat(fd), (review_state / "lock").lstat()))
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with retention.locked(state / "deploy.lock"):
        path = state / "review.json"
        updated = retention.config(path)
        settings = retention.config(state / "deploy.json")
        publishing.check(updated == dict(cfg, state=str(review_state)))
        publishing.check(settings["state"] == str(state) and settings["repo"] == cfg["repo"])
        publishing.check(settings.get("publisher") is True and cfg.get("auto_merge") is True)
        publishing.check(publishing.SHA.fullmatch(base) and not (state / INIT_BACKUP).exists())
        current = state / "current"
        if (
            (state / "paused").exists()
            or os.path.lexists(state / "switch-from")
            or not (current.is_symlink() and current.resolve(strict=True).name == base)
        ):
            raise BlockingIOError("Waiting for active release")
        runtime = Path(settings["runtime"])
        publishing.authorized(cfg, root, uid)
        publishing.permissions(runtime, rule)
        try:
            check_inbox(rule["inbox"], rule["owner_uid"])
            if not available(state, cfg, runtime, slug):
                return False
        except SystemExit:
            raise ValueError("Cannot verify project history or private inbox") from None
        updated["publish"]["projects"][slug] = deepcopy(rule)
        updated["authors"][uid].append(slug)
        publishing.authorized(updated, slug, uid)
        write(path, updated)
        cfg.update(authors=updated["authors"], publish=updated["publish"])
        return True


def grant(state, cfg, settings, args, inbox):
    slug = args.project
    runtime = Path(settings["runtime"])
    family = getattr(args, "family", False)
    need(publishing.SLUG.fullmatch(slug) and (not family or len(slug) <= 78), "项目名无效")
    need(settings.get("publisher") is True and cfg.get("auto_merge") is True, "请先启用自助发布与自动合并")
    need(
        not family_root(cfg, slug) and available(state, cfg, runtime, slug, family=family),
        "项目名或前缀已占用，请核对所有权",
    )
    uid = pwd.getpwnam(args.unix).pw_uid
    check_inbox(inbox, uid)
    need(synced(state, cfg["repo"]), "请等本次主线版本上线再开通项目")
    author = github_id(args.github)
    for other in cfg["publish"]["projects"].values():
        if other["author"] != author:
            need(other["owner_uid"] != uid and other["inbox"] != inbox, "该交付账号或目录已绑定其他作者")
    rule = dict(
        author=author,
        owner_uid=uid,
        inbox=inbox,
        codes=args.code,
        listener_visible=args.listener,
        enabled=True,
        max_bytes=1 << 30,
    )
    rule["roles"] = publishing.check_codes(runtime, rule)
    names = cfg["authors"].setdefault(author, [])
    need(names != ["*"], "不可将普通项目授权与维护者通配权限混用")
    names.append(slug)
    cfg["publish"]["projects"][slug] = rule
    publishing.authorized(cfg, slug, author)
    if family:
        cfg["publish"].setdefault("families", []).append(slug)
    print(f"已核对 GitHub ID {author} 与文件所有者 UID {uid}")


def manage(state, args):
    cfg = load(state / "review.json")
    settings = load(state / "deploy.json")
    need(
        cfg["repo"] == settings["repo"]
        and settings["state"] == str(state)
        and cfg["state"] == str(state / "review-state"),
        "实例配置不一致",
    )
    if args.command == "init":
        need(all(v == ["*"] or not v for v in cfg["authors"].values()), "已有旧式授权，先迁移")
        vault = publishing.private(args.vault)
        need(not any(vault.iterdir()) and not vault.is_relative_to(state), "请使用独立的空目录")
        publish = dict(vault=str(vault), projects={})
        if getattr(args, "inbox_base", None):
            base = Path(args.inbox_base)
            need(
                base.is_absolute() and base.resolve(strict=True) == base and base.is_dir(),
                "请核对交付目录根路径",
            )
            publish["inbox_base"] = str(base)
        initialize(state, cfg, settings, publish, getattr(args, "confirm_current_roles", None))
        return
    need(not (state / INIT_BACKUP).exists(), "上次初始化中断，请按原参数重试 init")
    projects = cfg["publish"]["projects"]
    if args.command == "list":
        active = (state / "current").resolve(strict=True).name
        bound = load(state / "bindings" / (active + ".json"))
        print("当前版本", active, "自助项目数", len(projects), "自动合并", cfg.get("auto_merge"))
        for slug, rule in sorted(projects.items()):
            print(
                slug,
                "GitHub ID",
                rule["author"],
                "UID",
                rule["owner_uid"],
                "已启用" if slug in cfg["authors"][rule["author"]] else "已暂停投稿",
                "可创建子项目" if family_root(cfg, slug) == slug else "",
                bound.get(slug, {}).get("version", "尚未发布"),
            )
        return
    if args.command == "grant":
        need(not os.path.lexists(state / "switch-from"), "请先完成中断的部署恢复")
        base = cfg["publish"].get("inbox_base")
        if base and not args.custom_inbox:
            need(
                re.fullmatch(r"[a-zA-Z0-9_-]+", args.unix) and publishing.SLUG.fullmatch(args.project),
                "请核对账号和项目名",
            )
            inbox = str(Path(base) / args.unix / "listening-inbox" / args.project)
        else:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                inbox = getpass.getpass("请粘贴协作者交付目录绝对路径（输入隐藏）> ")
        grant(state, cfg, settings, args, inbox)
    else:
        rule = projects[args.project]
        names = cfg["authors"][rule["author"]]
        need(names != ["*"], "请核对通配权限")
        root = family_root(cfg, args.project)
        rule["enabled"] = args.command == "resume"
        if root and root != args.project and rule["enabled"]:
            need(projects[root]["enabled"] is True, "请先恢复根项目")
        # Keep each child's own pause flag while disabling the whole family.
        for slug, member in projects.items():
            if slug != args.project and not (root == args.project and family_root(cfg, slug) == root):
                continue
            need(member["author"] == rule["author"], "项目组归属不一致")
            if rule["enabled"] and member["enabled"]:
                publishing.permissions(Path(settings["runtime"]), member)
                if slug not in names:
                    names.append(slug)
            elif slug in names:
                names.remove(slug)
    write(state / "review.json", cfg)
    if args.command == "pause":
        scope = "根项目及全部子项目" if root == args.project else "该项目"
        print(f"暂停{scope}的投稿，已发布任务的访问权限保持不变。")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest="command")
    commands.add_parser("list")
    init = commands.add_parser("init")
    init.add_argument("--vault", required=True)
    init.add_argument("--inbox-base")
    init.add_argument("--confirm-current-roles", help="已核对当前手工项目的访问码角色，填写线上完整 SHA")
    for name in ("pause", "resume"):
        commands.add_parser(name).add_argument("--project", required=True)
    add = commands.add_parser("grant")
    for option in ("project", "github", "unix"):
        add.add_argument("--" + option, required=True)
    add.add_argument("--code", action="append", required=True, help="credential ID, never a passcode")
    add.add_argument("--listener", action="store_true")
    add.add_argument(
        "--family", action="store_true", help="授权同一作者使用项目名加连字符创建子项目，共限 20 个"
    )
    add.add_argument("--custom-inbox", action="store_true")
    args = parser.parse_args()
    try:
        with locked(publishing.private(STATE)):
            manage(STATE, args)
        if args.command != "list":
            print("配置已保存")
    except BlockingIOError:
        parser.exit(1, "审核或发布进行中，请稍后重试。\n")
    except Exception as error:
        parser.exit(1, f"未完成，请核查账号、角色、配置与目录权限。{type(error).__name__}\n")


if __name__ == "__main__":
    main()
