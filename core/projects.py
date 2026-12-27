"""Bound evaluation modules. Only a server-local binding can activate a project."""

import hashlib
import hmac
import io
import json
import os
import re
import secrets
import stat
import wave
from contextlib import closing
from pathlib import Path

from flask import jsonify, request, send_file, session

from . import dialect
from .contract import (
    ROLES,
    advance,
    check,
    identifier,
    strings,
    validate_steps,
    validate_task,
)
from .frames import read_components

SCHEMA = """
CREATE TABLE IF NOT EXISTS project_versions (
    project TEXT NOT NULL, version TEXT NOT NULL, fingerprint TEXT NOT NULL,
    seed BLOB NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY(project,version)
);
CREATE TABLE IF NOT EXISTS dialect_enrollment (
    project TEXT NOT NULL, version TEXT NOT NULL, actor TEXT NOT NULL,
    native_proficiency TEXT NOT NULL, enrolled_at TEXT NOT NULL,
    PRIMARY KEY(project,version,actor),
    FOREIGN KEY(project,version) REFERENCES project_versions(project,version)
);
CREATE TABLE IF NOT EXISTS project_answers (
    project TEXT NOT NULL, version TEXT NOT NULL, actor TEXT NOT NULL,
    number INTEGER NOT NULL, item TEXT NOT NULL, reviewer TEXT NOT NULL, role TEXT NOT NULL,
    revision INTEGER NOT NULL, state TEXT NOT NULL, track_map TEXT NOT NULL,
    done INTEGER NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY(project,version,actor,number),
    FOREIGN KEY(project,version) REFERENCES project_versions(project,version)
);
"""
SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,79}")
MAX_AUDIO_BYTES = 64 * 1024 * 1024


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def read_beneath(root, relative, limit):
    """Use directory handles so swapping a path component for a symlink fails."""
    check(
        isinstance(relative, str) and relative and "\\" not in relative and "\x00" not in relative,
        "文件名无效",
    )
    parts = relative.split("/")
    check(all(p not in ("", ".", "..") for p in parts), "文件必须在项目数据目录内")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    parent = os.open(root, flags | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
            os.close(parent)
            parent = child
        with os.fdopen(os.open(parts[-1], flags, dir_fd=parent), "rb") as source:
            check(stat.S_ISREG(os.fstat(source.fileno()).st_mode), "仅允许普通文件")
            data = source.read(limit + 1)
            check(len(data) <= limit, "文件过大")
            return data
    finally:
        os.close(parent)


def pcm(data):
    """Read and validate samples, omitting embedded identifying WAV metadata."""
    try:
        with wave.open(io.BytesIO(data)) as audio:
            count, rate = audio.getnframes(), audio.getframerate()
            check(
                audio.getnchannels() in (1, 2)
                and audio.getsampwidth() == 2
                and count > 0
                and 8000 <= rate <= 192000,
                "请使用 16 位单声道或双声道 PCM WAV",
            )
            frames = audio.readframes(count)
            check(len(frames) == count * audio.getnchannels() * 2, "音频数据不完整")
            return audio.getparams(), frames
    except (EOFError, wave.Error, ZeroDivisionError) as exc:
        raise ValueError("无法解析 WAV") from exc


def read_item(root, obj, task):
    study = task.get("renderer") == "dialect"
    permitted = {"id", "tracks", "target_text", "question_template"} if study else {"id", "tracks", "steps"}
    check(
        isinstance(obj, dict) and identifier(obj.get("id")) and obj.keys() <= permitted,
        "题目编号或属性无效",
    )
    tracks = obj.get("tracks")
    check(isinstance(tracks, list) and 1 <= len(tracks) <= 64, "请提供 1 到 64 条音轨")
    seen = set()
    for track in tracks:
        check(
            isinstance(track, dict)
            and track.keys() == {"id", "role", "path"}
            and identifier(track["id"])
            and track["id"] not in seen
            and isinstance(track["role"], str)
            and track["role"] in ROLES,
            "音轨属性或编号无效",
        )
        seen.add(track["id"])
        data = read_beneath(root, track["path"], MAX_AUDIO_BYTES)
        params, _ = pcm(data)
        track.update(sha=hashlib.sha256(data).hexdigest(), duration=params.nframes / params.framerate)
    if study:
        dialect.prepare(obj)
    validate_steps(obj.get("steps", task["steps"]), tracks)
    return obj


def proof(digest, manifest, hashes):
    return hashlib.sha256(digest.encode() + manifest + "".join(hashes).encode()).hexdigest()


def load_project(code, slug, binding, *, provisional=False):
    check(SLUG.fullmatch(slug), "项目名无效")
    check(
        isinstance(binding, dict)
        and binding.keys()
        <= {"root", "version", "codes", "listener_visible", "roles", "expected_fingerprint", "receipt"}
        and identifier(binding.get("version"))
        and strings(binding.get("codes"))
        and binding["codes"]
        and all(binding["codes"])
        and type(binding.get("listener_visible", False)) is bool,
        "项目绑定或访问码 ID 无效",
    )
    check(
        isinstance(binding.get("root"), str) and Path(binding["root"]).is_absolute(),
        "请提供数据目录的绝对路径",
    )
    if "receipt" in binding or "expected_fingerprint" in binding:
        check(
            "roles" in binding
            and isinstance(binding.get("receipt"), str)
            and re.fullmatch(r"[1-9][0-9]*-[a-f0-9]{40}-[a-f0-9]{40}[.]json", binding["receipt"])
            and (provisional or "expected_fingerprint" in binding),
            "自助项目缺少审核记录、权限或指纹",
        )
    if "roles" in binding:
        roles = binding["roles"]
        check(
            isinstance(roles, dict)
            and roles.keys() == set(binding["codes"])
            and all(r in ("developer", "annotator", "listener") for r in roles.values()),
            "项目角色授权不完整",
        )
    root = Path(binding["root"]).resolve(strict=True)
    task = json.loads(read_beneath(code, f"evaluations/{slug}/task.json", 512 * 1024))
    validate_task(task)
    study = task.get("renderer") == "dialect"
    check(study == (slug in dialect.PROJECTS), "方言评测项目名与渲染方式不匹配")
    if study:
        task["description"] = (
            "戴上耳机，先听参考原声，再对一段方言语音进行五项评价。进度自动保存，可分次完成。"
        )
        task["steps"] = dialect.steps_for(dialect.SINGLE)
    components = read_components(code / "evaluations" / slug) if task.get("renderer") == "custom" else None
    items, ids = [], set()
    manifest = read_beneath(root, "manifest.jsonl", 64 * 1024 * 1024)
    for line_number, line in enumerate(manifest.splitlines(), 1):
        if line.strip():
            try:
                obj = read_item(root, json.loads(line), task)
                check(obj["id"] not in ids, "题目编号重复")
            except (ValueError, OSError) as exc:
                raise ValueError(f"{slug} 清单第 {line_number} 行有误") from exc
            ids.add(obj["id"])
            items.append(obj)
    check(items, f"{slug} 没有可用题目")
    identity = {}
    if study:
        demo = len(items) == 3 and binding["version"] == "demo-v1" and "WORKBENCH_RELEASE" not in os.environ
        dialect.validate_sequence(slug, items, demo=demo)
        if not demo:
            release = json.loads(read_beneath(root, "release.json", 4096))
            check(
                isinstance(release, dict)
                and release.keys() == {"digest", "proof"}
                and isinstance(release["digest"], str)
                and re.fullmatch(r"[0-9a-f]{64}", release["digest"])
                and release["proof"]
                == proof(release["digest"], manifest, (t["sha"] for i in items for t in i["tracks"])),
                "方言听评数据版本摘要无效",
            )
            identity = dict(
                release_digest=release["digest"], content_digest=hashlib.sha256(manifest).hexdigest()
            )
    fingerprint_parts = [task, items, components]
    if "receipt" in binding:
        fingerprint_parts.append(hashlib.sha256(manifest).hexdigest())
    if identity:
        fingerprint_parts.append(identity)
        for name in ("dialect.js", "dialect-fields.js"):
            fingerprint_parts.append(
                hashlib.sha256(read_beneath(code, "static/" + name, 512 << 10)).hexdigest()
            )
    fingerprint = hashlib.sha256(encode(fingerprint_parts).encode()).hexdigest()
    # Check these exact in-memory items before init_projects opens the database.
    check(binding.get("expected_fingerprint", fingerprint) == fingerprint, f"{slug} 内容与审核记录不一致")
    return {
        "identity": identity,
        "id": slug,
        "task": task,
        "components": components,
        "version": binding["version"],
        "root": root,
        "items": items,
        "codes": binding["codes"],
        "roles": binding.get("roles"),
        "listener_visible": binding.get("listener_visible", False),
        "renderer": task.get("renderer", "standard"),
        "fingerprint": fingerprint,
    }


def init_projects(code, runtime, connect, transaction, now):
    path = Path(os.environ.get("WORKBENCH_BINDINGS", runtime / "projects.json"))
    if not path.is_file():
        return {}
    bindings = json.loads(path.read_text(encoding="utf-8"))
    check(isinstance(bindings, dict), "projects.json 必须是项目映射")
    projects = {slug: load_project(code, slug, spec) for slug, spec in bindings.items()}
    with closing(connect()) as db:
        db.executescript(SCHEMA)
        with transaction(db):
            for slug, project in projects.items():
                key = slug, project["version"]
                db.execute(
                    "INSERT OR IGNORE INTO project_versions VALUES(?,?,?,?,?)",
                    (*key, project["fingerprint"], secrets.token_bytes(32), now()),
                )
                row = db.execute(
                    "SELECT * FROM project_versions WHERE project=? AND version=?", key
                ).fetchone()
                check(row["fingerprint"] == project["fingerprint"], f"{slug} 内容已变化，请指定新版本")
                project["seed"] = row["seed"]
    return projects


def present(project, number, actor):
    """Keep reference positions fixed. Use per-version, actor and trial opaque IDs."""
    item = project["items"][number - 1]
    tracks = []
    for track in item["tracks"]:
        key = encode([actor, item["id"], track["id"]]).encode()
        token = hmac.digest(project["seed"], key, "sha256")
        tracks.append({**track, "token": token[:16].hex(), "sort": token[16:]})
    if project["task"].get("shuffle", True):
        pool = iter(sorted((t for t in tracks if t["role"] == "candidate"), key=lambda t: t["sort"]))
        tracks = [next(pool) if t["role"] == "candidate" else t for t in tracks]
    return tracks


def install(app, *, runtime, code, connect, transaction, access, role, actor, body, require, now):
    projects = init_projects(code, runtime, connect, transaction, now)

    def allowed(project, credential):
        return (
            credential
            and credential["id"] in project["codes"]
            and (project["roles"] is None or project["roles"][credential["id"]] == role())
            and (role() != "listener" or project["listener_visible"])
        )

    def authorized(slug):
        project = projects.get(slug)
        require(project and allowed(project, access()), "project_missing", "项目不存在或未开放", 404)
        return project

    app.extensions["project_access"] = authorized

    @app.get("/api/projects")
    def project_list():
        credential = access()
        results = []
        with closing(connect()) as db:
            for slug, project in projects.items():
                if not allowed(project, credential):
                    continue
                completed = {
                    row[0]
                    for row in db.execute(
                        "SELECT number FROM project_answers WHERE project=? AND version=? AND actor=? AND done=1",
                        (slug, project["version"], actor()),
                    )
                }
                count = len(project["items"])
                resume = next((i for i in range(1, count + 1) if i not in completed), 1)
                results.append(
                    {
                        "id": slug,
                        "count": count,
                        "reviewed": len(completed),
                        "resume": resume,
                        "renderer": project["renderer"],
                        "version": project["version"],
                        "listener_visible": project["listener_visible"],
                        "title": project["task"]["title"],
                        "description": project["task"].get("description", ""),
                    }
                )
        return jsonify(projects=results)

    def proficiency(db, key):
        row = db.execute(
            "SELECT native_proficiency FROM dialect_enrollment WHERE project=? AND version=? AND actor=?",
            key,
        ).fetchone()
        return row[0] if row else None

    @app.route("/api/projects/<slug>/enrollment", methods=["GET", "PUT"])
    def enrollment(slug):
        project = authorized(slug)
        require(project["renderer"] == "dialect", "project_missing", "项目不支持此设置", 404)
        version = project["version"]
        key = slug, version, actor()
        with closing(connect()) as db:
            if request.method == "PUT":
                require(role() == "annotator", "forbidden", "仅标注者需要登记", 403)
                data = body()
                require(data.get("version") == version, "version_changed", "实验版本已更新，请刷新页面", 409)
                level = data.get("native_proficiency")
                require(
                    data.keys() == {"version", "native_proficiency", "headphones_confirmed"}
                    and level in dialect.PROFICIENCIES
                    and data["headphones_confirmed"] is True,
                    "invalid_enrollment",
                    "请确认方言背景和耳机佩戴情况",
                )
                # Every enrollment records an affirmative headphone check.
                # Identical retries succeed, concurrent changes cannot replace the first choice.
                with transaction(db):
                    db.execute(
                        """INSERT INTO dialect_enrollment VALUES(?,?,?,?,?)
                           ON CONFLICT(project,version,actor) DO NOTHING""",
                        (*key, level, now()),
                    )
                    require(
                        proficiency(db, key) == level,
                        "enrollment_conflict",
                        "已登记其他背景，请刷新页面",
                        409,
                    )
            else:
                level = proficiency(db, key)
        return jsonify(version=version, native_proficiency=level, headphones_confirmed=level is not None)

    def lookup(slug, number):
        project = authorized(slug)
        require(1 <= number <= len(project["items"]), "item_missing", "题目不存在", 404)
        if project["renderer"] == "dialect" and role() == "annotator":
            # Enrollment and completed answers are immutable for this project version.
            key = slug, project["version"], actor()
            with closing(connect()) as db:
                require(proficiency(db, key), "enrollment_required", "请先确认方言背景与耳机", 403)
                completed = db.execute(
                    """SELECT count(*) FROM project_answers
                       WHERE project=? AND version=? AND actor=? AND done=1 AND number>=1 AND number<?""",
                    (*key, number),
                ).fetchone()[0]
                require(completed == number - 1, "prior_items_required", "请先完成之前的题目", 403)
        return project, present(project, number, actor())

    @app.get("/api/projects/<slug>/items/<int:number>/audio/<token>")
    def project_audio(slug, number, token):
        project, sources = lookup(slug, number)
        track = next((s for s in sources if s["token"] == token), None)
        require(track, "unknown_track", "音轨无效", 404)
        try:
            data = read_beneath(project["root"], track["path"], MAX_AUDIO_BYTES)
            check(hashlib.sha256(data).hexdigest() == track["sha"], "音频已变更")
            params, frames = pcm(data)
        except (OSError, ValueError):
            require(False, "audio_unavailable", "音频不可用或版本已变更，请联系负责人", 503)
        payload = io.BytesIO()
        with wave.open(payload, "wb") as wavefile:
            wavefile.setparams(params)
            wavefile.writeframes(frames)
        payload.seek(0)
        return send_file(
            payload, mimetype="audio/wav", download_name="track.wav", conditional=True, etag=False, max_age=0
        )

    @app.route("/api/projects/<slug>/items/<int:number>", methods=["GET", "PUT"])
    def project_item(slug, number):
        project, sources = lookup(slug, number)
        version = project["version"]
        item = project["items"][number - 1]
        steps = item.get("steps", project["task"]["steps"])
        tracks = [
            {
                "id": t["token"],
                "role": t["role"],
                "duration": t["duration"],
                "url": f"/api/projects/{slug}/items/{number}/audio/{t['token']}",
            }
            for t in sources
        ]
        key = slug, version, actor(), number
        study = project["renderer"] == "dialect"

        def view():
            done = state["index"] == len(steps)
            locked_fields = [
                {k: f[k] for k in ("id", "label", "kind")}
                for step in steps[: state["index"]]
                for f in step["fields"]
            ]
            result = {
                "id": str(number),
                "number": number,
                "count": len(project["items"]),
                "title": project["task"]["title"],
                "renderer": project["renderer"],
                "revision": revision,
                "version": version,
                "done": done,
                "step": {} if done else steps[state["index"]],
                "step_index": state["index"],
                "step_count": len(steps),
                "tracks": tracks,
                "heard": state["heard"],
                "locked_fields": locked_fields,
                "locked": state["locked"],
                "draft": state["draft"],
            }
            if study:
                result.update(
                    target_text=item["target_text"],
                    question_template=item["question_template"],
                    listen_ms=state.get("listen_ms", 0),
                    elapsed_ms=state.get("elapsed_ms", 0),
                )
            return result

        with closing(connect()) as db:
            if request.method == "PUT":
                require(role() in ("developer", "annotator"), "read_only", "试听者不能保存回答", 403)
                data = body()
                require(data.get("version") == version, "version_changed", "实验版本已变化，请刷新页面", 409)
                require(type(data.get("revision")) is int, "invalid_revision", "缺少有效修订号")
            with transaction(db) if request.method == "PUT" else db:
                row = db.execute(
                    """SELECT state, revision FROM project_answers
                                    WHERE project=? AND version=? AND actor=? AND number=?""",
                    key,
                ).fetchone()
                revision = row["revision"] if row else 0
                state = (
                    json.loads(row["state"]) if row else {"index": 0, "heard": [], "draft": {}, "locked": {}}
                )
                if request.method != "PUT":
                    return jsonify(view())
                if data["revision"] != revision:
                    return jsonify(
                        error="revision_conflict", message="其他窗口已保存修改，请重新载入", current=view()
                    ), 409
                try:
                    save = dialect.save if study else advance
                    state = save(steps, tracks, state, data)
                except ValueError as exc:
                    require(False, "invalid_answer", str(exc))
                revision += 1
                track_map = [
                    {
                        "id": t["token"],
                        "source": t["id"],
                        "role": t["role"],
                        **({"sha256": t["sha"]} if study else {}),
                    }
                    for t in sources
                ]
                db.execute(
                    """INSERT INTO project_answers
                              (project,version,actor,number,item,reviewer,role,revision,state,track_map,done,updated_at)
                              VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                              ON CONFLICT(project,version,actor,number) DO UPDATE SET
                              revision=excluded.revision,state=excluded.state,done=excluded.done,
                              updated_at=excluded.updated_at""",
                    (
                        *key,
                        item["id"],
                        session["reviewer"],
                        role(),
                        revision,
                        encode(state),
                        encode(track_map),
                        int(state["index"] == len(steps)),
                        now(),
                    ),
                )
                return jsonify(view())

    def admin_project(slug):
        project = authorized(slug)
        require(role() == "developer", "forbidden", "仅开发者可查看", 403)
        return project

    @app.get("/api/projects/<slug>/stats")
    def project_stats(slug):
        project = admin_project(slug)
        with closing(connect()) as db:
            rows = db.execute(
                """SELECT reviewer, role, sum(done) AS completed, count(*)-sum(done) AS drafts
                                 FROM project_answers WHERE project=? AND version=?
                                 GROUP BY actor ORDER BY role, reviewer""",
                (slug, project["version"]),
            )
            return jsonify(count=len(project["items"]), reviewers=[dict(r) for r in rows])

    @app.get("/api/projects/<slug>/export")
    def project_export(slug):
        project = admin_project(slug)
        with closing(connect()) as db:
            rows = db.execute(
                """SELECT item,number,reviewer,role,revision,state,track_map,done,updated_at,native_proficiency
                     FROM project_answers LEFT JOIN dialect_enrollment USING (project,version,actor)
                     WHERE project=? AND version=? ORDER BY actor,number""",
                (slug, project["version"]),
            )
            answers = [
                {
                    **r,
                    "state": json.loads(r["state"]),
                    "track_map": json.loads(r["track_map"]),
                    "done": bool(r["done"]),
                }
                for r in rows
            ]
        for answer in answers:
            if project["renderer"] == "dialect":
                answer["headphones_confirmed"] = answer["native_proficiency"] is not None
            else:
                answer.pop("native_proficiency")
        response = jsonify(project=slug, version=project["version"], answers=answers, **project["identity"])
        response.headers["Content-Disposition"] = f'attachment; filename="{slug}-{project["version"]}.json"'
        return response
