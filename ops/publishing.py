"""Operator-side publication gates. Never execute or import code from a PR."""

import contextlib
import hashlib
import os
import json
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing

from ops import intake, retention
from ops.retention import (
    RECORD,
    DAY,
    MAX_RECORD,
    opened,
    check_capacity as reserve,
    directory as private,
    disjoint,
)

SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,79}")
SHA = re.compile("[a-f0-9]{40}")


def check(value):
    if not value:
        raise ValueError("Project release authorization or evidence mismatch")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=intake.unique)


ROLES = ("developer", "annotator", "listener")


def credentials(runtime):
    rows = load(runtime / "credentials.json")["codes"]
    roles = {c["id"]: c["role"] for c in rows}
    check(len(roles) == len(rows) and all(v in ROLES for v in roles.values()))
    return roles


def scope(rule, fallback=None):
    ids = rule["codes"]
    check(isinstance(ids, list) and len(ids) == len(set(ids)) and all(isinstance(k, str) and k for k in ids))
    check(type(rule.get("listener_visible", False)) is bool)
    if "roles" not in rule:
        check(fallback is not None)
        return {k: fallback.get(k) for k in ids}
    roles = rule["roles"]
    check(isinstance(roles, dict) and roles.keys() == set(ids) and all(v in ROLES for v in roles.values()))
    return roles


def pin(spec, roles):
    frozen = scope(spec, roles)
    check(frozen and all(v in ROLES for v in frozen.values()))
    return frozen


def check_codes(runtime, rule):
    roles = credentials(runtime)
    scope(rule, roles)
    ids = rule["codes"]
    expected = {"developer", "annotator"}
    if rule["listener_visible"]:
        expected.add("listener")
    check({roles[k] for k in ids} == expected)
    actual = {k: roles[k] for k in ids}
    check("roles" not in rule or actual == rule["roles"])
    return actual


def permissions(runtime, rule):
    check("roles" in rule)
    check_codes(runtime, rule)
    return {key: rule[key] for key in ("codes", "roles", "listener_visible")}


def configured(settings):
    review = Path(settings["state"]) / "review.json"
    enabled = review.exists() and "publish" in load(review)
    check(settings.get("publisher", False) is enabled)
    check(enabled or not ({"legacy_sha", "legacy_roles"} & settings.keys()))
    return enabled


def outside(spec, vault):
    disjoint(spec["root"], vault)
    root = Path(spec["root"])
    check(
        root.is_absolute()
        and root == root.resolve()
        and not root.is_relative_to(vault)
        and not vault.is_relative_to(root)
    )


def manual_rules(runtime, vault, projects, *, strict):
    # A malformed proposal may hide a manual task but cannot prevent a
    # restart of unrelated tasks or grant additional access on rollback.
    errors = (ValueError, TypeError, KeyError, RuntimeError, OSError, RecursionError)
    try:
        manual = load(runtime / "projects.json")
        check(isinstance(manual, dict))
    except errors:
        if strict:
            raise
        return {}
    valid = {}
    for slug, rule in manual.items():
        try:
            check(slug not in projects and "receipt" not in rule and "expected_fingerprint" not in rule)
            if vault is not None:
                outside(rule, vault)
            scope(rule, {})
            valid[slug] = rule
        except errors:
            if strict:
                raise
    return valid


def confirmed(record):
    check(record["stage"] == "merged" and SHA.fullmatch(record["merge_sha"]))
    created = record["created"]
    check(created <= record["merge_started"] <= record["merge_confirmed"] < int(created + DAY))


def restricted(settings, snapshot, *, activating=False, release=None):
    """Derive live access without modifying the release or its approved publication record."""
    if not configured(settings):
        check(not any({"receipt", "roles", "expected_fingerprint"} & s.keys() for s in snapshot.values()))
        if not snapshot:
            return {}
        manual = manual_rules(Path(settings["runtime"]), None, {}, strict=False)
        live = credentials(Path(settings["runtime"]))
        effective = {}
        for slug, spec in snapshot.items():
            if slug not in manual:
                continue
            rule = manual[slug]
            visible = spec.get("listener_visible", False) and rule.get("listener_visible", False)
            limit = scope(rule, live)
            ids = [
                k
                for k in scope(spec, live)
                if k in live and live[k] == limit.get(k) and (live[k] != "listener" or visible)
            ]
            if ids:
                active = dict(spec, codes=ids)
                if "listener_visible" in spec:
                    active["listener_visible"] = visible
                effective[slug] = active
        return effective
    state = private(settings["state"])
    cfg = load(state / "review.json")
    policy = cfg["publish"]
    vault = private(policy["vault"])
    runtime = Path(settings["runtime"])
    live = credentials(runtime)
    projects = policy["projects"]
    manual = manual_rules(runtime, vault, projects, strict=False)
    effective = {}
    for slug, spec in snapshot.items():
        if slug in projects:
            check(private(spec["root"]).parent == vault and RECORD.fullmatch(spec["receipt"]))
            # A committed receipt is immutable. Reading only the exact file
            # also avoids racing atomic replacement of unrelated PR records.
            with opened(state / "review-state") as fd:
                raw = intake.read(fd, spec["receipt"], os.getuid(), MAX_RECORD)
            proof = json.loads(raw, object_pairs_hook=intake.unique)
            confirmed(proof)
            check(proof["project"] == slug and proof["repo"] == cfg["repo"])
            check(
                proof["publication"]["spec"] == spec
                and proof["publication"]["fingerprint"] == spec["expected_fingerprint"]
            )
            # enabled controls new submissions only. Codes and roles control existing participation.
            rule = projects[slug]
            check(proof["uid"] == rule["author"])
            if activating:
                check_activation(cfg, runtime, slug, proof["publication"])
            frozen = scope(spec)
            ceiling = scope(rule)
        else:
            if slug not in manual:
                continue
            check("roles" in spec or (release and release == settings.get("legacy_sha")))
            outside(spec, vault)
            rule = manual[slug]
            frozen = scope(spec, settings.get("legacy_roles"))
            ceiling = scope(rule, frozen)
        visible = spec.get("listener_visible", False) and rule.get("listener_visible", False)
        ids = [
            k
            for k in frozen
            if k in live and live[k] == frozen[k] == ceiling.get(k) and (live[k] != "listener" or visible)
        ]
        if ids:
            active = dict(spec, codes=ids)
            if "listener_visible" in spec:
                active["listener_visible"] = spec["listener_visible"] and rule.get("listener_visible", False)
            if "roles" in spec:
                active["roles"] = {k: live[k] for k in ids}
            # A site owner can add one read-only listener to an already served
            # publication. Never inherit the grant across revisions or families.
            grant = policy.get("listener_grants", {}).get(slug)
            if (
                slug in projects
                and grant
                and grant["receipt"] == spec["receipt"]
                and not spec["listener_visible"]
                and not rule["listener_visible"]
                and active["roles"] == frozen == ceiling
                and grant["code"] not in frozen
                and live.get(grant["code"]) == "listener"
                and activated(cfg, slug, spec)
            ):
                active["codes"].append(grant["code"])
                active["roles"][grant["code"]] = "listener"
                active["listener_visible"] = True
            effective[slug] = active
    return effective


def check_snapshot(settings, release, *, activating=False):
    if configured(settings) and release.name != "legacy":
        state = private(settings["state"])
        snapshot = load(state / "bindings" / (release.name + ".json"))
        return restricted(settings, snapshot, activating=activating, release=release.name)


def check_content(proof):
    """Recompute the private intake digest before granting a cached submission."""
    uid = os.getuid()
    budget = proof["rule"]["max_bytes"]
    with intake.directory(None, intake.parts(proof["spec"]["root"][1:]), uid) as root:
        manifest = intake.read(root, "manifest.jsonl", uid, min(intake.LIMIT, budget))
        digest = hashlib.sha256(manifest)
        budget -= len(manifest)
        seen = {}
        for line in manifest.splitlines():
            if line.strip():
                for track in json.loads(line, object_pairs_hook=intake.unique)["tracks"]:
                    path = track["path"]
                    if path not in seen:
                        *parents, name = intake.parts(path)
                        with (
                            intake.directory(root, parents, uid)
                            if parents
                            else contextlib.nullcontext(root) as fd
                        ):
                            data = intake.read(fd, name, uid, min(intake.LIMIT, budget))
                        seen[path] = hashlib.sha256(data).hexdigest().encode()
                        budget -= len(data)
                    digest.update(seen[path])
        check(digest.hexdigest() == proof["digest"])


def recheck(cfg, record):
    """Do not let a cached copy cross an activation or authorization change."""
    state = private(Path(cfg["state"]).parent)
    settings = load(state / "deploy.json")
    runtime = Path(settings["runtime"])
    slug = record["project"]
    proof = record["publication"]
    spec = proof["spec"]
    check(
        settings.get("publisher") is True
        and not (state / "paused").exists()
        and not os.path.lexists(state / "switch-from")
    )
    check((state / "current").resolve(strict=True).name == record["base"])
    check(slug not in load(runtime / "projects.json"))
    check(
        proof["replace_version"]
        == load(state / "bindings" / (record["base"] + ".json")).get(slug, {}).get("version")
    )
    check(private(spec["root"]).parent == private(cfg["publish"]["vault"]))
    allowed = permissions(runtime, authorized(cfg, slug, record["uid"]))
    check(all(spec[key] == value for key, value in allowed.items()))
    check_version(runtime, slug, spec["version"])
    check_content(proof)


def authorized(cfg, slug, uid):
    rule = cfg["publish"]["projects"][slug]
    check(SLUG.fullmatch(slug) and rule["enabled"] is True and rule["author"] == uid)
    check(slug in cfg["authors"][uid] or cfg["authors"][uid] == ["*"])
    check(type(rule["max_bytes"]) is int and 0 < rule["max_bytes"] <= 8 << 30)
    return rule


def project_files(record, directory, git):
    """Read only the four possible regular blobs at the exact reviewed head."""
    slug, head = record["project"], record["head"]
    number = record["pr"]
    git("init", "--quiet", "--initial-branch=main")
    git(
        "fetch",
        "--quiet",
        "--no-tags",
        "--depth=1",
        "--no-recurse-submodules",
        "https://github.com/" + record["repo"] + ".git",
        f"refs/pull/{number}/head",
    )
    check(git("rev-parse", "FETCH_HEAD").decode().strip() == head)
    prefix = "evaluations/" + slug + "/"
    folder = directory / prefix
    folder.mkdir(parents=True)
    for line in git("ls-tree", "-z", head, "--", prefix).split(b"\0"):
        if not line:
            continue
        metadata, name = line.decode().split("\t", 1)
        mode, kind, oid = metadata.split()
        check(mode == "100644" and kind == "blob" and SHA.fullmatch(oid))
        check(name in {prefix + n for n in ("task.json", "page.html", "page.js", "style.css")})
        check(int(git("cat-file", "-s", oid)) <= 512 << 10)
        (directory / name).write_bytes(git("cat-file", "blob", oid))
    return git("rev-parse", head + "^{tree}").decode().strip()


def check_version(runtime, slug, version, *, replay=None, required=False):
    db = runtime / "workbench.sqlite3"
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        row = conn.execute(
            "SELECT fingerprint FROM project_versions WHERE project=? AND version=?", (slug, version)
        ).fetchone()
        if row is None:
            check(not required)
        else:
            check(replay is not None and row[0] == replay)
        return row is not None


validate = intake.validate


def prepare(cfg, record, git):
    """Freeze the request only after CI, review, author and branch checks."""
    slug = record["project"]
    check(record["repo"] == cfg["repo"])
    rule = authorized(cfg, slug, record["uid"])
    state = private(Path(cfg["state"]).parent)
    settings = load(state / "deploy.json")
    check(
        settings.get("publisher") is True
        and settings["repo"] == cfg["repo"]
        and settings["state"] == str(state)
    )
    runtime = Path(settings["runtime"])
    access = permissions(runtime, rule)
    check(slug not in load(runtime / "projects.json"))
    vault = private(cfg["publish"]["vault"])
    current = (state / "current").resolve(strict=True)
    check(not (state / "paused").exists() and not os.path.lexists(state / "switch-from"))
    check(shutil.disk_usage(vault).free > rule["max_bytes"] + (2 << 30))
    previous = load(state / "bindings" / (record["base"] + ".json")).get(slug, {})

    def make_spec(pages, data):
        check_version(runtime, slug, data["version"])
        with contextlib.chdir(pages):
            tree = project_files(record, pages, git)
        return dict(
            root=data["root"],
            **access,
            version=data["version"],
            receipt="{pr}-{base}-{head}.json".format(**record),
        ), tree

    return intake.stage_submission(
        cfg, rule, slug, record["pr"], record["head"], current, previous.get("version"), make_spec
    )


def receipt(cfg, slug, commit, git):
    """Resolve a squash by its exact parent and full tree, never by its title."""
    parent = git("show", "-s", "--format=%P", commit)
    tree = git("rev-parse", commit + "^{tree}")
    check(SHA.fullmatch(parent) and SHA.fullmatch(tree))
    for path in private(cfg["state"]).glob(f"*-{parent}-*.json"):
        record = load(path)
        proof = record.get("publication")
        if (
            not proof
            or record["project"] != slug
            or record["stage"] != "merged"
            or record.get("merge_sha") != commit
            or path.name != proof["spec"]["receipt"]
            or proof["tree"] != tree
            or record["base"] != parent
            or record["repo"] != cfg["repo"]
        ):
            continue
        confirmed(record)
        check(cfg["publish"]["projects"][slug]["author"] == record["uid"] == proof["rule"]["author"])
        return proof
    raise ValueError("Waiting for exact PR publication evidence")


def activated(cfg, slug, spec):
    state = private(Path(cfg["state"]).parent)
    receipts = state / "activated"
    if not os.path.lexists(receipts):
        return False
    key = retention._package_key(spec, {})
    for name, _, row in retention.records(receipts):
        check(name == row["release"] + ".json" and SHA.fullmatch(row["release"]))
        if row["projects"].get(slug) == key:
            snapshot = retention.config(state / "bindings" / name)
            check(snapshot.get(slug) == spec)
            return True
    return False


def check_activation(cfg, runtime, slug, evidence):
    spec = evidence["spec"]
    # Only a previously activated fingerprint may cross a later pause or revocation.
    if not check_version(runtime, slug, spec["version"], replay=evidence["fingerprint"]) or not activated(
        cfg, slug, spec
    ):
        rule = authorized(cfg, slug, evidence["rule"]["author"])
        check(rule == evidence["rule"])
        check(all(spec[key] == value for key, value in permissions(runtime, rule).items()))


def compose(settings, git, current, sha, release):
    """Merge manual projects with previously deployed and newly reviewed bindings."""
    state = private(settings["state"])
    cfg = load(state / "review.json")
    check(cfg["repo"] == settings["repo"] and Path(cfg["state"]) == state / "review-state")
    runtime = Path(settings["runtime"])
    # The initial legacy launcher has no project loader or Git base.
    # Never treat a missing snapshot for a real release as a fresh install.
    previous = {} if current == "legacy" else load(state / "bindings" / (current + ".json"))
    projects = cfg["publish"]["projects"]
    vault = private(cfg["publish"]["vault"])
    manual = manual_rules(runtime, vault, projects, strict=True)
    baseline = credentials(runtime) | settings.get("legacy_roles", {})
    for slug, spec in manual.items():
        prior = previous.get(slug, {}).get("roles", {})
        spec["roles"] = pin(spec, baseline | prior)
    for slug, spec in previous.items():
        if slug in projects:
            manual[slug] = spec
        elif "receipt" not in spec:
            outside(spec, vault)
        else:
            check(slug not in manual)
    for slug in projects:
        check(SLUG.fullmatch(slug))
        if current == "legacy":
            # Private publications require an exact reviewed parent SHA.
            continue
        directory = "evaluations/" + slug + "/"
        commit = git("log", "--first-parent", "--format=%H", current + ".." + sha, "--", directory)
        if not commit:
            continue
        latest, *older = commit.splitlines()
        check(all(SHA.fullmatch(c) for c in [latest, *older]))
        # After rollback, allow crossing earlier versions only when the database
        # confirms the exact frozen releases were already activated.
        for prior in older:
            proof = receipt(cfg, slug, prior, git)
            check(activated(cfg, slug, proof["spec"]))
            check_version(runtime, slug, proof["spec"]["version"], replay=proof["fingerprint"], required=True)
        evidence = receipt(cfg, slug, latest, git)
        spec = evidence["spec"]
        check(private(spec["root"]).parent == vault)
        check(
            validate((state / "current").resolve(strict=True), release, slug, spec, evidence["count"])
            == evidence["fingerprint"]
        )
        manual[slug] = spec
    restricted(settings, manual, activating=True)
    return manual
