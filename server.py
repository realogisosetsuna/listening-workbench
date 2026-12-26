#!/usr/bin/env python3
"""Shared task-based listening service; immutable audio assets and role-scoped access."""

from __future__ import annotations
import argparse
from collections import Counter
from contextlib import contextmanager, closing
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import hmac
import ipaddress
import json
import math
import os
from pathlib import Path
import random
import re
import secrets
import sqlite3
import subprocess
import threading
import time
import unicodedata
from urllib.parse import urlsplit
import wave
from flask import Flask, jsonify, request, send_file, session, g, has_request_context
from flask.sessions import SecureCookieSessionInterface
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from core.reviews.transcripts import import_supplements
from core.reviews.tasks import select_reviews
from core.settings import roots_for
from core.emotion import audio as emotion_audio
from core.emotion import review as emotion

CODE = Path(__file__).resolve().parent
DEFAULT_RUNTIME = Path(os.environ.get("WORKBENCH_RUNTIME", CODE / "runtime"))
DEFAULT_FFMPEG = Path(os.environ.get("WORKBENCH_FFMPEG", "ffmpeg"))
DIALECT_REGIONS = ("tianjin", "shanghai", "southwest")
REGIONS = (*DIALECT_REGIONS, "emotion")
ROLES = ("developer", "annotator", "listener")
SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,100}\Z")
HEX = re.compile(r"[0-9a-f]{64}\Z")
BVID = re.compile(r"BV[0-9A-Za-z]{10}\Z")
BILIBILI_SOURCE = re.compile(r"bilibili:(BV[0-9A-Za-z]{10})(?::p[1-9][0-9]*)?\Z")
BASE_FIELDS = {
    "decision": "",
    "accent": "",
    "language_mix": "",
    "confidence": "",
    "quality": "",
    "quality_issues": [],
    "asr_preference": "",
    "punctuation": "",
    "transcript_correct": None,
    "corrected_text": "",
    "dialect_words": "",
    "notes": "",
    "model_evidence_seen": False,
}
ENUMS = {
    "confidence": ["", "高", "中", "低"],
    "quality": ["", "可用", "有瑕疵", "不可用"],
    "asr_preference": ["", "FireRed", "Qwen", "均可", "均有错误"],
    "punctuation": ["", "正确", "需修改", "不确定"],
}
LANGUAGE_MIX = ["", "主要为目标方言", "目标方言与普通话混合", "主要为非目标语言", "不确定"]
# Published tasks keep their original description. Project only the two known
# generated descriptions for non-developers; custom task instructions stay intact.
NON_DEVELOPER_TASK_DESCRIPTIONS = {
    "独立判断方言与片内混语。任务可能包含随机质检题，并记录有效用时及播放时长；结果用于复核反馈，不据单一分数自动认定标注者是否认真。": "独立判断方言与片内混语。任务可能包含随机质检题；结果用于复核反馈，不据单一分数自动认定标注者是否认真。",
    "完整保留此前批次及历史个人标注，可继续听辨与转写检查。历史记录没有计时数据，不补造用时；不作为质检真值。": "完整保留此前批次及历史个人标注，可继续听辨与转写检查。历史个人标注不作为质检真值。",
}


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def encoded(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True, allow_nan=False)


def digest(x):
    return hashlib.sha256(encoded(x).encode()).hexdigest()


def unpack(x):
    return json.loads(x) if isinstance(x, str) else x


def public(value):
    if isinstance(value, dict):
        return {
            k: public(v)
            for k, v in value.items()
            if k not in {"path", "paths", "inference_snapshots"} and not k.endswith(("_path", "_paths"))
        }
    if isinstance(value, list):
        return [public(v) for v in value]
    if isinstance(value, str) and (value.startswith(("/", "~/")) or "/mnt/" in value):
        return "[服务器本地路径已隐藏]"
    return value


class LoopbackProxy:
    def __init__(self, app):
        self.app = app
        self.proxy = ProxyFix(app, x_for=0, x_proto=1, x_host=0, x_port=0, x_prefix=0)

    def __call__(self, environ, start_response):
        try:
            trusted = ipaddress.ip_address(environ.get("REMOTE_ADDR", "")).is_loopback
        except ValueError:
            trusted = False
        return (self.proxy if trusted else self.app)(environ, start_response)


class SchemeSession(SecureCookieSessionInterface):
    def get_cookie_secure(self, app):
        return request.is_secure


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise


class APIError(Exception):
    def __init__(self, code, message, status=400):
        self.code = code
        self.message = message
        self.status = status


def require(condition, code, message, status=400):
    if not condition:
        raise APIError(code, message, status)


def source_bvid(item):
    """Parse an exact BV identity; never infer exclusions from title substrings."""
    explicit = item.get("bvid")
    if isinstance(explicit, str) and BVID.fullmatch(explicit):
        return explicit
    for key in ("source_id", "source_group"):
        match = BILIBILI_SOURCE.fullmatch(str(item.get(key) or ""))
        if match:
            return match.group(1)
    return None


def validate_exclusions(value):
    selectors = ("album_ids", "source_ids", "source_groups", "item_ids", "asset_ids", "bvids", "pcm_sha256")
    if not isinstance(value, dict) or value.get("version") != 1 or not isinstance(value.get("rules"), list):
        raise ValueError("Exclusion policy requires version 1 and rules")
    seen = set()
    for rule in value["rules"]:
        if (
            not isinstance(rule, dict)
            or not isinstance(rule.get("id"), str)
            or not rule["id"]
            or rule["id"] in seen
            or rule.get("region") not in REGIONS
            or not isinstance(rule.get("reason"), str)
            or not rule["reason"].strip()
        ):
            raise ValueError("Exclusion rule needs a unique id, exact region and reason")
        seen.add(rule["id"])
        if not any(rule.get(key) for key in selectors):
            raise ValueError("Exclusion rule requires explicit identifiers")
        for key in selectors:
            if key in rule and (
                not isinstance(rule[key], list) or any(not isinstance(v, str) or not v for v in rule[key])
            ):
                raise ValueError("Exclusion identifiers must be nonempty strings")
        if any(not BVID.fullmatch(v) for v in rule.get("bvids", [])):
            raise ValueError("Invalid exact BV identifier")
        if any(not HEX.fullmatch(v) for v in rule.get("pcm_sha256", [])):
            raise ValueError("Invalid PCM identifier")
    return value


def exclusion_matches(rule, region, asset_id, item):
    if rule["region"] != region:
        return False
    values = {
        "album_ids": str(item.get("album_id") or ""),
        "source_ids": str(item.get("source_id") or ""),
        "source_groups": str(item.get("source_group") or ""),
        "item_ids": str(item.get("id") or ""),
        "asset_ids": asset_id,
        "bvids": source_bvid(item),
        "pcm_sha256": item.get("audio_sha256"),
    }
    return any(value and value in rule.get(key, []) for key, value in values.items())


def create_app(
    runtime_dir=DEFAULT_RUNTIME,
    *,
    default_region="tianjin",
    ffmpeg=DEFAULT_FFMPEG,
    allowed_audio_roots=None,
    clock=None,
    yield_report_dir=None,
):
    runtime = Path(runtime_dir).resolve()
    runtime.mkdir(parents=True, exist_ok=True)
    now = clock or time.time
    require(default_region in REGIONS, "invalid_region", "未知地区")

    def credentials():
        value = json.loads((runtime / "credentials.json").read_text())
        if not isinstance(value.get("session_secret"), str) or len(value["session_secret"]) < 32:
            raise ValueError("Missing persistent session secret")
        if not isinstance(value.get("version"), int):
            raise ValueError("Credentials require version")
        seen = set()
        for code in value["codes"]:
            if (
                code["id"] in seen
                or code["role"] not in ROLES
                or not isinstance(code["passcode"], str)
                or len(code["passcode"]) < 12
            ):
                raise ValueError("Invalid role access configuration")
            if not set(code.get("regions", DIALECT_REGIONS)) <= set(REGIONS):
                raise ValueError("Invalid credential regions")
            seen.add(code["id"])
        return value

    initial_access = credentials()
    app = Flask(__name__, static_folder=None)
    app.session_interface = SchemeSession()
    app.config.update(
        SECRET_KEY=initial_access["session_secret"],
        MAX_CONTENT_LENGTH=256 * 1024,
        SESSION_COOKIE_NAME="listening_tasks_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        PERMANENT_SESSION_LIFETIME=timedelta(days=7),
        SESSION_REFRESH_EACH_REQUEST=False,
    )
    app.wsgi_app = LoopbackProxy(app.wsgi_app)
    path = runtime / "workbench.sqlite3"

    def connect():
        db = sqlite3.connect(path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    exclusion_lock = threading.Lock()
    exclusion_cache = {"key": None, "index": {}, "policy": {"version": 1, "rules": []}}

    def retirement_index(db):
        # A policy replacement takes effect in every worker without touching frozen assets.
        # Memoize once per request so one response cannot mix two policy generations.
        if has_request_context() and hasattr(g, "retirement_index"):
            return g.retirement_index
        policy_path = runtime / "exclusions.json"
        try:
            stamp = policy_path.stat()
            file_key = (stamp.st_ino, stamp.st_size, stamp.st_mtime_ns, stamp.st_ctime_ns)
        except FileNotFoundError:
            file_key = None
        asset_generation = db.execute("SELECT coalesce(max(rowid),0) FROM assets").fetchone()[0]
        key = (file_key, asset_generation)
        with exclusion_lock:
            if key != exclusion_cache["key"]:
                try:
                    policy = (
                        validate_exclusions(json.loads(policy_path.read_text()))
                        if file_key
                        else {"version": 1, "rules": []}
                    )
                except (OSError, ValueError, TypeError) as exc:
                    app.logger.error("Invalid exclusion policy: %s", type(exc).__name__)
                    raise APIError("exclusion_policy_unavailable", "素材状态配置暂不可用，请联系维护者", 503)
                index = {}
                regions = sorted({r["region"] for r in policy["rules"]})
                for region in regions:
                    rules = [r for r in policy["rules"] if r["region"] == region]
                    for row in db.execute("SELECT id,data FROM assets WHERE region=?", (region,)):
                        item = unpack(row["data"])
                        matches = [public(r) for r in rules if exclusion_matches(r, region, row["id"], item)]
                        if matches:
                            index[row["id"]] = {
                                "retired": True,
                                "rules": matches,
                                "policy_version": 1,
                                "policy_sha256": digest(policy),
                            }
                exclusion_cache.update(key=key, index=index, policy=policy)
            result = exclusion_cache["index"]
        if has_request_context():
            g.retirement_index = result
        return result

    def task_members(db, task_id):
        if has_request_context():
            cache = g.setdefault("task_member_cache", {})
            if task_id in cache:
                return cache[task_id]
        rows = list(
            db.execute(
                "SELECT ti.id,ti.asset_id,ti.is_gold,a.scene FROM task_items ti JOIN assets a ON a.id=ti.asset_id WHERE ti.task_id=? ORDER BY ti.ordinal",
                (task_id,),
            )
        )
        retired_assets = retirement_index(db)
        retired = {r["id"]: retired_assets[r["asset_id"]] for r in rows if r["asset_id"] in retired_assets}
        active = {r["id"] for r in rows if r["id"] not in retired}
        result = (rows, active, retired)
        if has_request_context():
            cache[task_id] = result
        return result

    def sql_retirements(db):
        """Expose the request's exclusion snapshot to bounded SQL reads.

        A temporary indexed table avoids both large IN parameter lists and
        copying every task member into Python. It is local to this connection,
        never changes frozen assets, and disappears when the request closes it.
        """
        connections = g.setdefault("retirement_sql_connections", set())
        if db in connections:
            return
        db.execute("CREATE TEMP TABLE request_retired_assets(asset_id TEXT PRIMARY KEY) WITHOUT ROWID")
        db.executemany(
            "INSERT INTO request_retired_assets(asset_id) VALUES(?)",
            ((asset_id,) for asset_id in retirement_index(db)),
        )
        connections.add(db)

    def task_counts(db, task_id):
        sql_retirements(db)
        return db.execute(
            """SELECT count(*) AS frozen_count,
            coalesce(sum(ex.asset_id IS NOT NULL),0) AS retired_count
            FROM task_items ti LEFT JOIN request_retired_assets ex ON ex.asset_id=ti.asset_id
            WHERE ti.task_id=?""",
            (task_id,),
        ).fetchone()

    roots = [Path(p).resolve() for p in (allowed_audio_roots or roots_for(runtime))]

    def valid_audio(item):
        if not isinstance(item.get("audio_sha256"), str) or not HEX.fullmatch(item["audio_sha256"]):
            raise ValueError("Audio asset requires PCM hash")
        if not isinstance(item.get("audio_variants"), dict) or "final" not in item["audio_variants"]:
            raise ValueError("Audio asset requires final variant")
        if (
            type(item.get("duration")) not in (int, float)
            or not math.isfinite(item["duration"])
            or not 0 < item["duration"] <= 60
        ):
            raise ValueError("Invalid asset duration")
        for name, desc in item["audio_variants"].items():
            if not SAFE_ID.fullmatch(name) or not isinstance(desc, dict):
                raise ValueError("Invalid audio variant")
            p = Path(desc["path"])
            if not p.is_absolute() or not any(p.resolve().is_relative_to(r) for r in roots):
                raise ValueError("Asset path is not allowed")

    def insert_asset(db, region, release, item, kind):
        valid_audio(item)
        if region == "emotion":
            emotion.validate_asset(item)
        identity = str(item["id"])
        key = digest([region, release, identity, kind])
        raw = encoded(item)
        sha = hashlib.sha256(raw.encode()).hexdigest()
        existing = db.execute("SELECT data_sha FROM assets WHERE id=?", (key,)).fetchone()
        if existing and existing["data_sha"] != sha:
            raise ValueError(f"Frozen asset changed: {region}/{identity}")
        db.execute(
            "INSERT OR IGNORE INTO assets VALUES(?,?,?,?,?,?,?,?,?)",
            (
                key,
                region,
                release,
                identity,
                kind,
                str(item.get("scene") or "待细分"),
                item["audio_sha256"],
                raw,
                sha,
            ),
        )
        return key

    def load_profile(region, profile):
        if region == "emotion":
            return dict(emotion.PROFILE)
        p = dict(profile or {})
        target = {"tianjin": "天津话", "shanghai": "上海话", "southwest": "川渝方言"}[region]
        p.setdefault("id", region)
        p.setdefault("target_label", target)
        p.setdefault("negative_label", "非" + target)
        p.setdefault(
            "title",
            {
                "tianjin": "津声 · 听辨工作台",
                "shanghai": "沪声 · 听辨工作台",
                "southwest": "川渝 · 听辨工作台",
            }[region],
        )
        p.setdefault("decision_options", ["", target, "非" + target, "不确定"])
        p.setdefault("accent_options", ["", "天津口音", "普通话", "其他北方口音", "其他口音", "无法细分"])
        p.setdefault("language_mix_options", LANGUAGE_MIX)
        p.setdefault("scope_note", "按实际音频判断天津话；来源、模型结果不是真值，普通话混入另行记录。")
        if (
            p["id"] != region
            or p["target_label"] != target
            or p["decision_options"] != ["", target, "非" + target, "不确定"]
        ):
            raise ValueError("Profile label scope mismatch")
        if region == "southwest" and p.get("scope_version") != "chuanyu_handi_v1":
            raise ValueError("Chuanyu scope must be explicit")
        return p

    with (runtime / ".init.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with closing(connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
            CREATE TABLE IF NOT EXISTS datasets(region TEXT PRIMARY KEY,profile TEXT NOT NULL,release_id TEXT NOT NULL,legacy_path TEXT,metadata TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS assets(id TEXT PRIMARY KEY,region TEXT NOT NULL,release_id TEXT NOT NULL,original_id TEXT NOT NULL,kind TEXT NOT NULL,scene TEXT NOT NULL,pcm_sha TEXT NOT NULL,data TEXT NOT NULL,data_sha TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS asset_transcripts(asset_id TEXT PRIMARY KEY REFERENCES assets(id),pcm_sha TEXT NOT NULL,texts TEXT NOT NULL,provenance TEXT NOT NULL,created_at TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS assets_region ON assets(region,kind,scene);
            CREATE TABLE IF NOT EXISTS gold(id TEXT PRIMARY KEY,region TEXT NOT NULL,asset_id TEXT NOT NULL REFERENCES assets(id),decision TEXT NOT NULL,status TEXT NOT NULL,provenance TEXT NOT NULL,approved_by TEXT,approved_at TEXT);
            CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY,region TEXT NOT NULL,title TEXT NOT NULL,description TEXT NOT NULL,mode TEXT NOT NULL,status TEXT NOT NULL,listener_visible INTEGER NOT NULL,show_asr INTEGER NOT NULL,definition TEXT NOT NULL,created_at TEXT NOT NULL,published_at TEXT,created_by TEXT NOT NULL,publication_error TEXT);
            CREATE TABLE IF NOT EXISTS task_items(id TEXT PRIMARY KEY,task_id TEXT NOT NULL REFERENCES tasks(id),ordinal INTEGER NOT NULL,asset_id TEXT NOT NULL REFERENCES assets(id),is_gold INTEGER NOT NULL,truth TEXT,UNIQUE(task_id,ordinal));
            CREATE TABLE IF NOT EXISTS audit_sources(item_id TEXT PRIMARY KEY REFERENCES task_items(id),source_task_id TEXT NOT NULL REFERENCES tasks(id),source_item_id TEXT NOT NULL REFERENCES task_items(id),source_actor TEXT NOT NULL,snapshot TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS task_members ON task_items(task_id,ordinal);
            CREATE TABLE IF NOT EXISTS reviews(item_id TEXT NOT NULL REFERENCES task_items(id),actor TEXT NOT NULL,reviewer TEXT NOT NULL,role TEXT NOT NULL,revision INTEGER NOT NULL,payload TEXT NOT NULL,completed INTEGER NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(item_id,actor));
            CREATE TABLE IF NOT EXISTS review_history(id INTEGER PRIMARY KEY AUTOINCREMENT,item_id TEXT NOT NULL,actor TEXT NOT NULL,reviewer TEXT NOT NULL,role TEXT NOT NULL,revision INTEGER NOT NULL,payload TEXT NOT NULL,completed INTEGER NOT NULL,submitted INTEGER NOT NULL,active_ms INTEGER NOT NULL,listen_ms INTEGER NOT NULL,created_at TEXT NOT NULL,UNIQUE(item_id,actor,revision));
            CREATE TABLE IF NOT EXISTS timers(item_id TEXT NOT NULL,actor TEXT NOT NULL,active_ms INTEGER NOT NULL DEFAULT 0,listen_ms INTEGER NOT NULL DEFAULT 0,running INTEGER NOT NULL DEFAULT 0,listening INTEGER NOT NULL DEFAULT 0,last_at REAL NOT NULL,owner TEXT,PRIMARY KEY(item_id,actor));
            CREATE TABLE IF NOT EXISTS timer_events(actor TEXT NOT NULL,event_id TEXT NOT NULL,item_id TEXT NOT NULL,fingerprint TEXT NOT NULL,result TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(actor,event_id));
            CREATE TABLE IF NOT EXISTS task_audit(id INTEGER PRIMARY KEY AUTOINCREMENT,task_id TEXT,event TEXT,actor TEXT,data TEXT,created_at TEXT);
            CREATE TABLE IF NOT EXISTS emotion_order_prefix(task_id TEXT NOT NULL REFERENCES tasks(id),
                actor TEXT NOT NULL,start INTEGER NOT NULL,PRIMARY KEY(task_id,actor));
            CREATE TABLE IF NOT EXISTS emotion_key_history(item_id TEXT NOT NULL REFERENCES task_items(id),
                revision INTEGER NOT NULL,expected TEXT,evidence TEXT NOT NULL,actor TEXT NOT NULL,
                updated_at TEXT NOT NULL,PRIMARY KEY(item_id,revision));
            CREATE TABLE IF NOT EXISTS emotion_key_intensity(item_id TEXT NOT NULL,revision INTEGER NOT NULL,
                intensity_min TEXT NOT NULL,intensity_max TEXT NOT NULL,PRIMARY KEY(item_id,revision),
                FOREIGN KEY(item_id,revision) REFERENCES emotion_key_history(item_id,revision));
            CREATE TABLE IF NOT EXISTS emotion_key_descriptions(item_id TEXT NOT NULL,revision INTEGER NOT NULL,
                description_key TEXT NOT NULL,PRIMARY KEY(item_id,revision),
                FOREIGN KEY(item_id,revision) REFERENCES emotion_key_history(item_id,revision));
            CREATE TABLE IF NOT EXISTS emotion_phase(actor TEXT PRIMARY KEY,started_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS initialization(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS gold_audit(id INTEGER PRIMARY KEY AUTOINCREMENT,gold_id TEXT NOT NULL,action TEXT NOT NULL,actor TEXT NOT NULL,old_decision TEXT NOT NULL,new_decision TEXT NOT NULL,old_status TEXT NOT NULL,new_status TEXT NOT NULL,evidence TEXT NOT NULL,created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS yield_reviews(actor TEXT NOT NULL,sample_id TEXT NOT NULL,revision INTEGER NOT NULL,
                decision TEXT NOT NULL,note TEXT NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(actor,sample_id));
            CREATE TABLE IF NOT EXISTS review_imports(item_id TEXT NOT NULL,actor TEXT NOT NULL,origin TEXT NOT NULL,imported_at TEXT NOT NULL,PRIMARY KEY(item_id,actor));
            """)
            config = json.loads((runtime / "datasets.json").read_text())
            with transaction(db):
                for dataset in config["datasets"]:
                    region = dataset["region"]
                    meta = json.loads(Path(dataset["meta_path"]).read_text())
                    profile = load_profile(region, dataset.get("profile") or meta.get("profile"))
                    old = db.execute(
                        "SELECT release_id,profile FROM datasets WHERE region=?", (region,)
                    ).fetchone()
                    db.execute(
                        "INSERT INTO datasets VALUES(?,?,?,?,?) ON CONFLICT(region) DO UPDATE SET profile=excluded.profile,release_id=excluded.release_id,legacy_path=excluded.legacy_path,metadata=excluded.metadata",
                        (
                            region,
                            encoded(profile),
                            meta["release_id"],
                            dataset.get("legacy_db_path"),
                            encoded(meta),
                        ),
                    )
                    initkey = (
                        "catalog:"
                        + region
                        + ":"
                        + meta["release_id"]
                        + ":"
                        + hashlib.sha256(Path(dataset["catalog_path"]).read_bytes()).hexdigest()
                    )
                    if not db.execute("SELECT 1 FROM initialization WHERE key=?", (initkey,)).fetchone():
                        for line in Path(dataset["catalog_path"]).read_text().splitlines():
                            if line.strip():
                                insert_asset(db, region, meta["release_id"], json.loads(line), "ordinary")
                        db.execute("INSERT INTO initialization VALUES(?,?)", (initkey, utcnow()))
                if (runtime / "gold_pool.json").exists():
                    for gold in json.loads((runtime / "gold_pool.json").read_text())["items"]:
                        existing = db.execute("SELECT 1 FROM gold WHERE id=?", (gold["id"],)).fetchone()
                        if existing:
                            continue
                        profile = unpack(
                            db.execute(
                                "SELECT profile FROM datasets WHERE region=?", (gold["region"],)
                            ).fetchone()[0]
                        )
                        if gold.get("decision") not in profile["decision_options"][1:3]:
                            raise ValueError("Gold truth must be a definite in-scope positive or negative")
                        status = gold.get("status", "pending")
                        prov = gold.get("provenance")
                        if status not in ("approved", "pending") or not prov:
                            raise ValueError("Gold provenance/status required")
                        asset = insert_asset(db, gold["region"], "gold-pool-v1", gold, "gold")
                        db.execute(
                            "INSERT INTO gold VALUES(?,?,?,?,?,?,?,?)",
                            (
                                gold["id"],
                                gold["region"],
                                asset,
                                gold["decision"],
                                status,
                                encoded(prov),
                                "dataset-reviewed-import" if status == "approved" else None,
                                utcnow() if status == "approved" else None,
                            ),
                        )

            with transaction(db):
                import_supplements(db, runtime / "asr_supplements.json")

    def profile_for(db, region):
        row = db.execute("SELECT profile FROM datasets WHERE region=?", (region,)).fetchone()
        require(row, "unknown_region", "此地区暂未配置", 404)
        return unpack(row[0])

    def asset_texts(db, asset_id, item):
        # Add missing ASR without rewriting frozen assets, audio or reference labels.
        texts = dict(item.get("texts") or {})
        extra = db.execute("SELECT * FROM asset_transcripts WHERE asset_id=?", (asset_id,)).fetchone()
        if extra:
            require(
                extra["pcm_sha"] == item["audio_sha256"],
                "transcript_audio_mismatch",
                "转写与音频版本不匹配，请联系负责人",
                503,
            )
            for key, value in unpack(extra["texts"]).items():
                if key in ("firered", "qwen", "final") and not texts.get(key):
                    texts[key] = value
        return texts

    def require_asr_coverage(db, asset_ids):
        missing = 0
        for asset_id in asset_ids:
            row = db.execute("SELECT data FROM assets WHERE id=?", (asset_id,)).fetchone()
            require(row, "asset_missing", "部分音频资产不存在")
            texts = asset_texts(db, asset_id, unpack(row["data"]))
            if any(
                not isinstance(texts.get(key), str) or not texts[key].strip()
                for key in ("firered", "qwen", "final")
            ):
                missing += 1
        require(
            not missing,
            "asr_not_ready",
            f"还有 {missing} 条音频缺少完整转写。请先补齐 FireRed、Qwen 和最终正文，再开放含质检题任务的转写评测。",
        )

    def selected_assets(db, region, selection, *, historical_seed=False):
        require(isinstance(selection, dict), "invalid_selection", "选择条件格式错误")
        item_ids = selection.get("item_ids")
        queue = selection.get("queue")
        scene = selection.get("scene")
        limit = selection.get("limit", 100)
        require(type(limit) is int and 1 <= limit <= 20000, "invalid_limit", "数量必须在 1–20000 之间")
        if item_ids is not None:
            require(
                isinstance(item_ids, list)
                and 0 < len(item_ids) <= 20000
                and all(isinstance(s, str) for s in item_ids),
                "invalid_items",
                "样本清单格式错误",
            )
            require(len(set(item_ids)) == len(item_ids), "duplicate_items", "普通题不能包含重复样本")
        rows = list(
            db.execute(
                "SELECT a.* FROM assets a JOIN datasets d ON d.region=a.region AND d.release_id=a.release_id WHERE a.region=? AND a.kind=? ORDER BY a.original_id",
                (region, "ordinary"),
            )
        )
        mapping = {r["original_id"]: r for r in rows}
        if item_ids is not None:
            require(all(k in mapping for k in item_ids), "unknown_items", "清单包含未登记样本")
            rows = [mapping[k] for k in item_ids]
        retired = retirement_index(db)
        if not historical_seed:
            if item_ids is not None:
                require(
                    not any(r["id"] in retired for r in rows),
                    "retired_assets",
                    "清单包含已撤下素材，请重新选择",
                )
            rows = [r for r in rows if r["id"] not in retired]
        if queue:
            rows = [r for r in rows if queue in unpack(r["data"]).get("queues", [])]
        if scene:
            rows = [r for r in rows if r["scene"] == scene]
        if item_ids is None:
            # Deterministic selection of a task's population; publish shuffles presentation.
            rows.sort(key=lambda r: digest([region, queue, scene, r["original_id"]]))
            rows = rows[:limit]
        require(rows, "empty_selection", "筛选后没有音频，不能创建空任务")
        return rows

    def task_data(db, data, creator, seed=False):
        require(isinstance(data, dict), "invalid_task", "任务格式错误")
        region = data.get("region")
        require(region in REGIONS, "invalid_region", "请选择地区")
        profile_for(db, region)
        title = data.get("title", "")
        description = data.get("description", "")
        require(
            isinstance(title, str) and 1 <= len(title.strip()) <= 160,
            "invalid_title",
            "请填写 1–160 字任务名称",
        )
        require(
            isinstance(description, str) and len(description) <= 8000, "invalid_description", "任务说明过长"
        )
        mode = data.get("mode", "annotation")
        require(mode in ("annotation", "showcase"), "invalid_mode", "未知任务类型")
        gold_count = data.get("gold_count", 0)
        require(
            type(gold_count) is int and 0 <= gold_count <= 100,
            "invalid_gold_count",
            "质检题数量必须在 0–100 之间",
        )
        visible = data.get("listener_visible", False)
        show_asr = data.get("show_asr", True)
        require(type(visible) is bool and type(show_asr) is bool, "invalid_flags", "权限和显示开关应为布尔值")
        require(not (gold_count and mode != "annotation"), "invalid_gold_mode", "只有盲标任务可混入质检题")
        require(not (gold_count and visible), "gold_not_public", "含质检题的任务不能开放给试听者")
        selection = data.get("selection") or {
            "item_ids": data.get("item_ids"),
            "limit": data.get("limit", 100),
        }
        rows = selected_assets(db, region, selection, historical_seed=seed)
        identity = data.get("id") if seed else secrets.token_hex(12)
        require(isinstance(identity, str) and SAFE_ID.fullmatch(identity), "invalid_task_id", "无效任务编号")
        if region == "emotion":
            require(
                seed and identity in emotion.PARTS and mode == "annotation" and not (gold_count or show_asr),
                "invalid_emotion_task",
                "情感听审按冻结的两阶段任务包发布",
            )
            require(
                all(unpack(r["data"])["emotion"]["part"] == emotion.PARTS[identity] for r in rows),
                "invalid_emotion_task",
                "情感听审题目与阶段不符",
            )
        definition = {
            "asset_ids": [r["id"] for r in rows],
            "gold_count": gold_count,
            "profile_sha": digest(profile_for(db, region)),
            "selection": selection,
            "seed_task": bool(seed),
            "profile": profile_for(db, region),
        }
        if region == "emotion":
            definition["emotion_part"] = emotion.PARTS[identity]
            definition["release_id"] = rows[0]["release_id"]
        db.execute(
            "INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                identity,
                region,
                title.strip(),
                description,
                mode,
                "draft",
                int(visible),
                int(show_asr),
                encoded(definition),
                utcnow(),
                None,
                creator,
                None,
            ),
        )
        return identity

    def publish(db, identity, creator):
        task = db.execute("SELECT * FROM tasks WHERE id=?", (identity,)).fetchone()
        require(task and task["status"] == "draft", "invalid_status", "仅草稿可以发布")
        definition = unpack(task["definition"])
        gcount = definition["gold_count"]
        rows = [
            db.execute("SELECT * FROM assets WHERE id=?", (i,)).fetchone() for i in definition["asset_ids"]
        ]
        require(all(rows), "asset_missing", "部分音频资产不存在")
        retired = retirement_index(db)
        if creator != "initial-seed":
            require(
                not any(r["id"] in retired for r in rows),
                "retired_assets",
                "草稿中有素材已经撤下，请重新创建任务",
            )
        require(
            definition["profile_sha"] == digest(profile_for(db, task["region"])),
            "scope_changed",
            "任务目标范围已变更，请重新创建任务",
        )
        ordinary_hashes = {r["pcm_sha"] for r in rows}
        pool = list(
            db.execute(
                "SELECT g.*,a.pcm_sha FROM gold g JOIN assets a ON a.id=g.asset_id WHERE g.region=? AND g.status=? ORDER BY g.id",
                (task["region"], "approved"),
            )
        )
        pool = [g for g in pool if g["pcm_sha"] not in ordinary_hashes and g["asset_id"] not in retired]
        unique = {}
        for g in pool:
            if g["pcm_sha"] not in unique:
                unique[g["pcm_sha"]] = g
        pool = list(unique.values())
        require(
            len(pool) >= gcount,
            "insufficient_gold",
            f"经确认且与普通题不重复的质检音频只有 {len(pool)} 条，需要 {gcount} 条",
        )
        rng = random.SystemRandom()
        rng.shuffle(pool)
        # Balance positive/negative when possible; use remaining verified examples otherwise.
        bylabel = {}
        for g in pool:
            bylabel.setdefault(g["decision"], []).append(g)
        chosen = []
        while len(chosen) < gcount:
            for label in sorted(bylabel):
                if bylabel[label] and len(chosen) < gcount:
                    chosen.append(bylabel[label].pop())
        members = [(r["id"], 0, None) for r in rows] + [
            (
                g["asset_id"],
                1,
                encoded(
                    {
                        "decision": g["decision"],
                        "gold_id": g["id"],
                        "provenance": unpack(g["provenance"]),
                        "approved_by": g["approved_by"],
                        "approved_at": g["approved_at"],
                    }
                ),
            )
            for g in chosen
        ]
        if gcount and task["show_asr"]:
            require_asr_coverage(db, [m[0] for m in members])
        if gcount:
            rng.shuffle(members)
        for index, (asset, isgold, truth) in enumerate(members, 1):
            db.execute(
                "INSERT INTO task_items VALUES(?,?,?,?,?,?)",
                (secrets.token_hex(16), identity, index, asset, isgold, truth),
            )
        db.execute(
            "UPDATE tasks SET status='published',published_at=?,publication_error=NULL WHERE id=?",
            (utcnow(), identity),
        )
        db.execute(
            "INSERT INTO task_audit(task_id,event,actor,data,created_at) VALUES(?,?,?,?,?)",
            (identity, "publish", creator, encoded({"ordinary": len(rows), "gold": gcount}), utcnow()),
        )

    # Extend the known emotion package once, then publish any previously absent seeds.
    from core.emotion.upgrade import upgrade_existing

    with (runtime / ".init.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with closing(connect()) as db:
            seeds = (
                json.loads((runtime / "seed_tasks.json").read_text()).get("tasks", [])
                if (runtime / "seed_tasks.json").exists()
                else []
            )
            with transaction(db):
                upgrade_existing(db, seeds)
            for seed in seeds:
                if db.execute("SELECT 1 FROM tasks WHERE id=?", (seed["id"],)).fetchone():
                    continue
                with transaction(db):
                    identity = task_data(db, seed, "initial-seed", True)
                    if seed.get("status") == "published":
                        try:
                            publish(db, identity, "initial-seed")
                        except APIError as exc:
                            if exc.code != "insufficient_gold":
                                raise
                            db.execute(
                                "UPDATE tasks SET publication_error=? WHERE id=?", (exc.message, identity)
                            )

    # Import prior progress only into the explicit no-GT historical task, never new tasks.
    with (runtime / ".init.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with closing(connect()) as db, transaction(db):
            for dataset in db.execute("SELECT * FROM datasets").fetchall():
                region = dataset["region"]
                identity = region + "-legacy-review"
                initkey = "legacy-import:" + identity
                task = db.execute("SELECT * FROM tasks WHERE id=?", (identity,)).fetchone()
                if (
                    not task
                    or task["status"] != "published"
                    or db.execute("SELECT 1 FROM initialization WHERE key=?", (initkey,)).fetchone()
                ):
                    continue
                if unpack(task["definition"])["gold_count"]:
                    raise ValueError("Legacy task must not contain quality controls")
                mapping = {
                    r["original_id"]: r["id"]
                    for r in db.execute(
                        "SELECT ti.id,a.original_id FROM task_items ti JOIN assets a ON a.id=ti.asset_id WHERE ti.task_id=?",
                        (identity,),
                    )
                }
                oldpath = Path(dataset["legacy_path"]) if dataset["legacy_path"] else None
                if oldpath and oldpath.is_file():
                    with closing(
                        sqlite3.connect(f"file:{oldpath.resolve()}?mode=ro", uri=True, timeout=30)
                    ) as old:
                        old.row_factory = sqlite3.Row
                        for record in old.execute("SELECT * FROM reviews"):
                            assigned = mapping.get(record["item_id"])
                            if not assigned:
                                continue
                            who = "annotator:" + record["reviewer"]
                            payload = unpack(record["payload"])
                            # Preserve original JSON exactly. New form fills missing optional fields on read.
                            db.execute(
                                "INSERT OR IGNORE INTO reviews VALUES(?,?,?,?,?,?,?,?)",
                                (
                                    assigned,
                                    who,
                                    record["reviewer"],
                                    "annotator",
                                    record["revision"],
                                    record["payload"],
                                    int(bool(payload.get("decision"))),
                                    record["updated_at"],
                                ),
                            )
                            db.execute(
                                "INSERT OR IGNORE INTO review_imports VALUES(?,?,?,?)",
                                (assigned, who, str(oldpath), utcnow()),
                            )
                db.execute("INSERT INTO initialization VALUES(?,?)", (initkey, utcnow()))

    def access_context():
        cfg = credentials()
        if session.get("access_version") != cfg["version"]:
            return None
        c = next(
            (
                c
                for c in cfg["codes"]
                if c["id"] == session.get("credential_id") and c["role"] == session.get("role")
            ),
            None,
        )
        if not c or not session.get("reviewer") or not session.get("sid"):
            return None
        return c

    def role():
        return session.get("role")

    def actor():
        return str(session["role"]) + ":" + str(session["reviewer"])

    def allowed_region(region):
        c = access_context()
        return bool(c and region in c.get("regions", DIALECT_REGIONS))

    def developer():
        require(role() == "developer", "forbidden", "仅开发者可以访问此功能", 403)

    def writable():
        require(role() in ("developer", "annotator"), "read_only", "试听者不能写入标注或计时记录", 403)

    def load_task(db, identity):
        task = db.execute("SELECT * FROM tasks WHERE id=?", (identity,)).fetchone()
        require(task, "task_not_found", "任务不存在", 404)
        require(allowed_region(task["region"]), "forbidden", "此访问码没有该地区权限", 403)
        if role() != "developer":
            require(
                not unpack(task["definition"]).get("developer_only"),
                "forbidden",
                "此审核任务仅对开发者开放",
                403,
            )
            require(task["status"] == "published", "task_not_open", "任务未开放", 403)
            if role() == "listener":
                require(task["listener_visible"], "task_not_open", "此任务未向试听者开放", 403)
        return task

    def phase_started(db):
        return bool(db.execute("SELECT 1 FROM emotion_phase WHERE actor=?", (actor(),)).fetchone())

    def phase_status(db):
        if role() != "annotator":
            return {"part1_locked": False, "part2_started": role() == "developer", "part2_available": True}
        started = phase_started(db)
        sql_retirements(db)
        count, done = db.execute(
            """SELECT count(*),count(r.item_id) FROM task_items ti
            LEFT JOIN reviews r ON r.item_id=ti.id AND r.actor=? AND r.completed=1
            WHERE ti.task_id=? AND ti.asset_id NOT IN (SELECT asset_id FROM request_retired_assets)""",
            (actor(), emotion.COMPARISON),
        ).fetchone()
        return {
            "part1_locked": started,
            "part2_started": started,
            "part2_available": started or (count > 0 and done == count),
        }

    def require_phase_entry(db, task):
        if task["id"] == emotion.RATING and role() == "annotator":
            require(phase_started(db), "emotion_part2_not_started", "请完成第一部分，再确认进入第二部分", 403)

    def load_item(db, task_id, identity, *, developer_playback=False):
        task = load_task(db, task_id)
        if developer_playback:
            developer()
            require(task["region"] == "emotion", "invalid_task", "此复核入口仅用于情感听审", 404)
        else:
            require_phase_entry(db, task)
        item = db.execute(
            "SELECT ti.*,a.data,a.scene,a.original_id,a.pcm_sha FROM task_items ti JOIN assets a ON a.id=ti.asset_id WHERE ti.id=? AND ti.task_id=?",
            (identity, task_id),
        ).fetchone()
        require(item, "item_not_found", "题目不属于此任务", 404)
        require(
            item["asset_id"] not in retirement_index(db),
            "asset_retired",
            "这条素材已从当前任务撤下，请刷新任务列表",
            410,
        )
        return task, item, unpack(item["data"])

    def task_profile(db, task):
        return unpack(task["definition"]).get("profile") or profile_for(db, task["region"])

    def get_review(db, identity, part=None):
        defaults = emotion.initial(part) if part else BASE_FIELDS
        row = db.execute("SELECT * FROM reviews WHERE item_id=? AND actor=?", (identity, actor())).fetchone()
        return (
            {
                "revision": row["revision"],
                "payload": {**defaults, **unpack(row["payload"])},
                "completed": bool(row["completed"]),
                "updated_at": row["updated_at"],
                "legacy_import": bool(
                    db.execute(
                        "SELECT 1 FROM review_imports WHERE item_id=? AND actor=?", (identity, actor())
                    ).fetchone()
                ),
            }
            if row
            else {"revision": 0, "payload": dict(defaults), "completed": False, "updated_at": None}
        )

    def get_timer(db, identity):
        row = db.execute("SELECT * FROM timers WHERE item_id=? AND actor=?", (identity, actor())).fetchone()
        if not row:
            return {"active_ms": 0, "listen_ms": 0, "running": False, "server_now": now(), "measured": False}
        running = bool(
            row["running"] and row["owner"] == session["sid"] and 0 <= now() - row["last_at"] <= 25
        )
        return {
            "active_ms": row["active_ms"],
            "listen_ms": row["listen_ms"],
            "running": running,
            "server_now": now(),
            "measured": True,
        }

    def visible_timer(timing):
        # Keep complete timing in storage for analysis; annotation clients only
        # need the running state to drive automatic start/pause/heartbeat events.
        return timing if role() == "developer" else {"running": bool(timing.get("running"))}

    def public_task(db, task):
        counts = task_counts(db, task["id"])
        retired_count = counts["retired_count"]
        count = counts["frozen_count"] - retired_count
        reviewed = db.execute(
            """SELECT count(*) FROM reviews r JOIN task_items ti ON ti.id=r.item_id
            WHERE ti.task_id=? AND r.actor=? AND r.completed=1
              AND ti.asset_id NOT IN (SELECT asset_id FROM request_retired_assets)""",
            (task["id"], actor()),
        ).fetchone()[0]
        scenes = {}
        gold_count = 0
        if role() == "developer" or task["mode"] == "showcase":
            for row in db.execute(
                """SELECT a.scene,count(*) AS count,sum(ti.is_gold!=0) AS gold_count
                FROM task_items ti JOIN assets a ON a.id=ti.asset_id
                WHERE ti.task_id=? AND ti.asset_id NOT IN (SELECT asset_id FROM request_retired_assets)
                GROUP BY a.scene""",
                (task["id"],),
            ):
                scenes[row["scene"]] = row["count"]
                gold_count += row["gold_count"]
        data = {
            k: task[k]
            for k in ("id", "region", "title", "description", "mode", "status", "created_at", "published_at")
        }
        if role() != "developer":
            data["description"] = NON_DEVELOPER_TASK_DESCRIPTIONS.get(
                data["description"], data["description"]
            )
        data.update(
            listener_visible=bool(task["listener_visible"]),
            show_asr=bool(task["show_asr"]),
            count=count,
            reviewed=reviewed,
            frozen_count=counts["frozen_count"],
            retired_count=retired_count,
            retirement_notice="已撤下素材不再试听、标注或计入当前产出；历史记录保留。"
            if retired_count
            else None,
            scene_counts=scenes,
            quality_notice="标注任务可能包含已知答案的质量检查题，具体题目及答案不展示。",
        )
        if task["region"] == "emotion":
            data.update(
                emotion_part=emotion.PARTS[task["id"]], read_only=role() == "listener", **phase_status(db)
            )
            data["quality_notice"] = "请按听感独立作答。"
        if role() == "developer":
            data["timer_notice"] = (
                "任务记录有效标注时长和播放时长；可暂停，切后台或闲置会暂停。时长仅供过程核查。"
            )
            definition = unpack(task["definition"])
            data.update(
                gold_count=gold_count,
                ordinary_count=count - gold_count,
                frozen_gold_count=definition["gold_count"],
                frozen_ordinary_count=len(definition["asset_ids"]),
                publication_error=task["publication_error"],
                selection=definition["selection"],
                retired_audit_url=f"/api/tasks/{task['id']}/retired",
            )
            if task["region"] == "emotion":
                totals = db.execute(
                    """SELECT json_extract(a.data,'$.emotion.qc.kind') AS kind,count(*) AS frozen,
                    count(*)-count(ex.asset_id) AS active FROM task_items ti JOIN assets a ON a.id=ti.asset_id
                    LEFT JOIN request_retired_assets ex ON ex.asset_id=ti.asset_id WHERE ti.task_id=? GROUP BY kind""",
                    (task["id"],),
                )
                sizes = {r["kind"]: (r["active"], r["frozen"]) for r in totals}
                data["ordinary_count"], data["frozen_ordinary_count"] = sizes.get(None, (0, 0))
                data["gold_count"], data["frozen_gold_count"] = sizes.get("acted", (0, 0))
                data["repeat_count"], data["frozen_repeat_count"] = sizes.get("repeat", (0, 0))
            if definition.get("developer_only"):
                data.update(developer_only=True, audit_summary=definition.get("audit_summary"))
        return data

    def body():
        value = request.get_json(silent=True)
        require(isinstance(value, dict), "invalid_json", "请提交 JSON 对象")
        return value

    def pagination():
        try:
            page = int(request.args.get("page", 1))
            limit = int(request.args.get("limit", 50))
        except (TypeError, ValueError):
            raise APIError("invalid_pagination", "分页参数错误")
        require(page >= 1 and 1 <= limit <= 200, "invalid_pagination", "分页参数错误")
        return page, limit

    @app.errorhandler(APIError)
    def api_error(exc):
        return jsonify(error=exc.code, message=exc.message), exc.status

    @app.errorhandler(HTTPException)
    def http_error(exc):
        return jsonify(error=exc.name.lower().replace(" ", "_"), message="请求无效"), exc.code

    @app.before_request
    def protect():
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = request.headers.get("Origin")
            if origin:
                parsed = urlsplit(origin)
                require(
                    parsed.scheme in ("http", "https") and parsed.netloc == request.host,
                    "invalid_origin",
                    "请求来源不匹配",
                    403,
                )
            require(
                request.headers.get("Sec-Fetch-Site") not in ("cross-site",),
                "invalid_origin",
                "不接受跨站修改",
                403,
            )
        if request.path.startswith("/api/") and request.path not in ("/api/login", "/api/session"):
            require(access_context(), "unauthorized", "请重新登录", 401)
            if request.method in ("POST", "PUT", "PATCH", "DELETE"):
                require(
                    hmac.compare_digest(
                        request.headers.get("X-Workbench-Session", ""), session.get("sid", "")
                    ),
                    "session_changed",
                    "登录身份已在另一窗口变化，请保留当前草稿后重新登录",
                    409,
                )

    @app.after_request
    def headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.endpoint == "custom_frame" and response.status_code == 200:
            response.headers["Cache-Control"] = "no-store"
            return response
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; media-src 'self' blob:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def index():
        return send_file(CODE / "static/index.html", max_age=0)

    @app.get("/yield-review", strict_slashes=False)
    def yield_review_page():
        return send_file(CODE / "static/yield-review.html", max_age=0)

    @app.get("/static/<name>")
    def static_file(name):
        require(
            name
            in (
                "app.js",
                "style.css",
                "styles.css",
                "favicon.svg",
                "yield-review.js",
                "yield-review.css",
                "yield-review-metrics.js",
                "emotion.js",
                "projects.js",
                "dialect.js",
                "dialect.css",
                "dialect-fields.js",
                "dialect-fields.css",
                "projects.css",
                "sandbox.js",
            ),
            "not_found",
            "文件不存在",
            404,
        )
        require((CODE / "static" / name).is_file(), "not_found", "文件不存在", 404)
        return send_file(CODE / "static" / name, max_age=0)

    @app.get("/api/session")
    def session_info():
        c = access_context()
        with closing(connect()) as db:
            profiles = {
                r["region"]: public(unpack(r["profile"]))
                for r in db.execute("SELECT * FROM datasets")
                if not c or r["region"] in c.get("regions", DIALECT_REGIONS)
            }
        return jsonify(
            authenticated=bool(c),
            reviewer=session.get("reviewer") if c else None,
            role=session.get("role") if c else None,
            client_session_token=session.get("sid") if c else None,
            default_region=default_region,
            profiles=profiles,
            regions=list(profiles),
            permissions={
                "developer": bool(c and role() == "developer"),
                "annotate": bool(c and role() in ("developer", "annotator")),
            },
        )

    failures = {}
    failure_lock = threading.Lock()

    @app.post("/api/login")
    def login():
        data = body()
        reviewer = data.get("reviewer")
        passcode = data.get("passcode")
        require(isinstance(reviewer, str), "invalid_reviewer", "请填写姓名或固定代号")
        reviewer = unicodedata.normalize("NFC", reviewer).strip()
        require(
            0 < len(reviewer) <= 64 and not any(unicodedata.category(c).startswith("C") for c in reviewer),
            "invalid_reviewer",
            "姓名长度为 1–64 字且不能含控制字符",
        )
        key = request.remote_addr or "unknown"
        timestamp = now()
        with failure_lock:
            recent = [t for t in failures.get(key, []) if timestamp - t < 60]
            failures[key] = recent
            require(len(recent) < 15, "rate_limited", "访问码错误次数过多，请一分钟后再试", 429)
            cfg = credentials()
            matched = None
            for c in cfg["codes"]:
                if isinstance(passcode, str) and hmac.compare_digest(
                    passcode.encode(), c["passcode"].encode()
                ):
                    matched = c
            if matched is None:
                recent.append(timestamp)
                raise APIError("invalid_passcode", "访问码错误", 401)
            failures.pop(key, None)
        session.clear()
        session.update(
            reviewer=reviewer,
            role=matched["role"],
            credential_id=matched["id"],
            access_version=cfg["version"],
            sid=secrets.token_hex(20),
        )
        session.permanent = True
        return jsonify(
            authenticated=True,
            reviewer=reviewer,
            role=matched["role"],
            regions=matched.get("regions", list(DIALECT_REGIONS)),
            client_session_token=session["sid"],
        )

    @app.post("/api/logout")
    def logout():
        with closing(connect()) as db, transaction(db):
            for row in db.execute("SELECT * FROM timers WHERE actor=? AND running=1", (actor(),)).fetchall():
                settle_timer(db, row, False, False)
        session.clear()
        return jsonify(authenticated=False)

    @app.get("/api/tasks")
    def tasks():
        region = request.args.get("region")
        with closing(connect()) as db:
            out = []
            for task in db.execute("SELECT * FROM tasks ORDER BY created_at DESC,id"):
                if region and region != task["region"] or not allowed_region(task["region"]):
                    continue
                if role() != "developer" and unpack(task["definition"]).get("developer_only"):
                    continue
                if role() != "developer" and task["status"] != "published":
                    continue
                if role() == "listener" and not task["listener_visible"]:
                    continue
                value = public_task(db, task)
                if role() != "developer" and value["count"] == 0:
                    continue
                out.append(value)
        return jsonify(tasks=out)

    @app.get("/api/tasks/<identity>")
    def task_detail(identity):
        with closing(connect()) as db:
            task = load_task(db, identity)
            return jsonify(task=public_task(db, task), profile=public(task_profile(db, task)))

    @app.post("/api/tasks")
    def task_create():
        developer()
        data = body()
        require(allowed_region(data.get("region")), "forbidden", "没有该地区权限", 403)
        with closing(connect()) as db, transaction(db):
            identity = task_data(db, data, actor())
            task = db.execute("SELECT * FROM tasks WHERE id=?", (identity,)).fetchone()
            return jsonify(task=public_task(db, task)), 201

    def audit_input(source_id, data):
        require(
            set(data)
            <= {
                "source_actor",
                "task_id",
                "audit_kind",
                "positive_count",
                "control_count",
                "feedback_policy",
                "title",
                "expected_plan_sha256",
            },
            "invalid_audit",
            "审核任务参数无效",
        )
        source_actor = data.get("source_actor")
        identity = data.get("task_id")
        count = data.get("positive_count", 15)
        policy = data.get("feedback_policy", "issues")
        title = data.get("title")
        kind = data.get("audit_kind", "dialect")
        controls = data.get("control_count", 10)
        require(
            isinstance(source_actor, str)
            and source_actor.startswith("annotator:")
            and 10 < len(source_actor) <= 75,
            "invalid_actor",
            "请选择原标注者的完整身份",
        )
        require(
            isinstance(identity, str) and SAFE_ID.fullmatch(identity) and identity != source_id,
            "invalid_task_id",
            "无效审核任务编号",
        )
        require(type(count) is int and 0 <= count <= 2000, "invalid_count", "正例抽样数量必须在0–2000之间")
        require(
            type(controls) is int and 0 <= controls <= 2000, "invalid_count", "ASR对照数量必须在0–2000之间"
        )
        require(kind in ("dialect", "asr"), "invalid_audit_kind", "审核类型应为方言或ASR")
        require(policy in ("issues", "all_filled"), "invalid_feedback_policy", "未知ASR反馈范围")
        require(
            title is None or (isinstance(title, str) and 1 <= len(title.strip()) <= 160),
            "invalid_title",
            "任务名称应为1–160字",
        )
        expected = data.get("expected_plan_sha256")
        require(
            expected is None or isinstance(expected, str) and HEX.fullmatch(expected),
            "invalid_plan",
            "选样校验值无效",
        )
        return {
            "source_task_id": source_id,
            "source_actor": source_actor,
            "task_id": identity,
            "audit_kind": kind,
            "positive_count": count,
            "control_count": controls,
            "feedback_policy": policy,
            "title": title.strip() if title else None,
        }

    def audit_plan(db, source, options):
        require(source["region"] != "emotion", "invalid_source", "情感听审可通过任务统计和结果导出复核")
        require(
            not unpack(source["definition"]).get("developer_only"),
            "invalid_source",
            "请从原始标注任务创建审核任务",
        )
        records = []
        retired_count = 0
        retired = retirement_index(db)
        rows = db.execute(
            """SELECT r.*,ti.ordinal,ti.asset_id,ti.is_gold,ti.truth FROM reviews r
            JOIN task_items ti ON ti.id=r.item_id WHERE ti.task_id=? AND r.actor=?
            AND r.role='annotator' AND r.completed=1 ORDER BY ti.ordinal""",
            (source["id"], options["source_actor"]),
        )
        for row in rows:
            if row["asset_id"] in retired:
                retired_count += 1
                continue
            records.append(
                {
                    "task_id": source["id"],
                    "task_title": source["title"],
                    "item_id": row["item_id"],
                    "ordinal": row["ordinal"],
                    "asset_id": row["asset_id"],
                    "actor": row["actor"],
                    "reviewer": row["reviewer"],
                    "role": row["role"],
                    "revision": row["revision"],
                    "updated_at": row["updated_at"],
                    "completed": True,
                    "payload": unpack(row["payload"]),
                    "is_gold": bool(row["is_gold"]),
                    "gold_truth": unpack(row["truth"]) if row["truth"] else None,
                }
            )
        require(records, "no_completed_reviews", "该标注者没有可审核的已完成题目")
        profile = task_profile(db, source)
        selected, selection_stats = select_reviews(
            records,
            profile["target_label"],
            options["positive_count"],
            options["feedback_policy"],
            [source["id"], options["source_actor"], options["task_id"]],
            options["audit_kind"],
            options["control_count"],
        )
        require(selected, "empty_selection", "没有符合审核条件的题目")
        summary = {
            "kind": options["audit_kind"],
            "source_task_id": source["id"],
            "source_task_title": source["title"],
            "source_actor": options["source_actor"],
            "source_reviewer": records[0]["reviewer"],
            "source_completed": len(records) + retired_count,
            "retired_excluded": retired_count,
            "total": len(selected),
            "ordinary": sum(not r["is_gold"] for r in selected),
            "ordinary_negative_or_uncertain": sum(
                not r["is_gold"] and "negative_or_uncertain" in r["selection_reasons"] for r in selected
            ),
            "gold": sum(r["is_gold"] for r in selected),
            **selection_stats,
            "feedback_policy": options["feedback_policy"],
            "reason_counts": {
                reason: sum(reason in r["selection_reasons"] for r in selected)
                for reason in (
                    "negative_or_uncertain",
                    "gold",
                    "asr_feedback",
                    "positive_sample",
                    "asr_control",
                )
            },
        }
        plan = {"summary": summary, "items": selected, "profile": profile}
        return {**plan, "plan_sha256": digest(plan)}

    @app.post("/api/tasks/<source_id>/audit-preview")
    def audit_preview(source_id):
        developer()
        options = audit_input(source_id, body())
        with closing(connect()) as db:
            db.execute("BEGIN")
            source = load_task(db, source_id)
            return jsonify(public(audit_plan(db, source, options)))

    @app.post("/api/tasks/<source_id>/audit-tasks")
    def audit_create(source_id):
        developer()
        data = body()
        options = audit_input(source_id, data)
        request_hash = digest(options)
        with closing(connect()) as db, transaction(db):
            source = load_task(db, source_id)
            existing = db.execute("SELECT * FROM tasks WHERE id=?", (options["task_id"],)).fetchone()
            if existing:
                require(allowed_region(existing["region"]), "forbidden", "没有该地区权限", 403)
                definition = unpack(existing["definition"])
                require(
                    definition.get("audit_request_sha256") == request_hash,
                    "task_id_conflict",
                    "此任务编号已用于不同的审核请求",
                    409,
                )
                require(
                    data.get("expected_plan_sha256") in (None, definition.get("audit_plan_sha256")),
                    "audit_plan_changed",
                    "选样版本已变化，请重新预览",
                    409,
                )
                return jsonify(
                    task=public_task(db, existing), summary=definition["audit_summary"], already_exists=True
                )
            plan = audit_plan(db, source, options)
            require(
                data.get("expected_plan_sha256") in (None, plan["plan_sha256"]),
                "audit_plan_changed",
                "原标注或素材状态已变化，请重新预览",
                409,
            )
            summary = plan["summary"]
            profile = plan["profile"]
            stamp = utcnow()
            identity = options["task_id"]
            kind_label = "转写审核" if options["audit_kind"] == "asr" else "方言审核"
            title = (
                options["title"] or f"{profile['target_label']} · {summary['source_reviewer']}{kind_label}"
            )
            require(len(title) <= 160, "invalid_title", "审核任务名称过长，请指定较短名称")
            if options["audit_kind"] == "asr":
                description = (
                    f"复核{summary['source_reviewer']}已完成版本中的{summary['asr_issue_count']}条转写／标点问题与修订反馈，"
                    f"另抽取{summary['asr_control_count']}条已判正确／均可的对照样本。完成本任务只需提交ASR评价或修订，不要求重复判断方言。"
                )
            else:
                description = f"审核{summary['source_reviewer']}已完成的方言判断：全部否／不确定、原质检题，以及{summary['positive_sample_count']}条肯定样本抽检。"
            description += "原标注与修订文本以创建时快照展示；本任务保存独立审核意见。"
            definition = {
                "asset_ids": [r["asset_id"] for r in plan["items"] if not r["is_gold"]],
                "gold_count": summary["gold"],
                "profile": profile,
                "profile_sha": digest(profile),
                "seed_task": False,
                "selection": {"kind": "completed_review_audit", **options},
                "developer_only": True,
                "audit_summary": summary,
                "audit_request_sha256": request_hash,
                "audit_plan_sha256": plan["plan_sha256"],
            }
            db.execute(
                "INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    identity,
                    source["region"],
                    title,
                    description,
                    "annotation",
                    "published",
                    0,
                    1,
                    encoded(definition),
                    stamp,
                    stamp,
                    actor(),
                    None,
                ),
            )
            for ordinal, record in enumerate(plan["items"], 1):
                assignment = digest(["audit-item", identity, record["item_id"]])[:32]
                truth = encoded(record["gold_truth"]) if record["gold_truth"] is not None else None
                db.execute(
                    "INSERT INTO task_items VALUES(?,?,?,?,?,?)",
                    (assignment, identity, ordinal, record["asset_id"], int(record["is_gold"]), truth),
                )
                snapshot = {**record, "snapshot_at": stamp}
                db.execute(
                    "INSERT INTO audit_sources VALUES(?,?,?,?,?)",
                    (assignment, source["id"], record["item_id"], record["actor"], encoded(snapshot)),
                )
            db.execute(
                "INSERT INTO task_audit(task_id,event,actor,data,created_at) VALUES(?,?,?,?,?)",
                (
                    identity,
                    "create_developer_audit",
                    actor(),
                    encoded({"summary": summary, "plan_sha256": plan["plan_sha256"]}),
                    stamp,
                ),
            )
            task = db.execute("SELECT * FROM tasks WHERE id=?", (identity,)).fetchone()
            return jsonify(task=public_task(db, task), summary=summary, already_exists=False), 201

    @app.post("/api/tasks/<identity>/publish")
    def task_publish(identity):
        developer()
        with closing(connect()) as db, transaction(db):
            load_task(db, identity)
            publish(db, identity, actor())
            task = db.execute("SELECT * FROM tasks WHERE id=?", (identity,)).fetchone()
            return jsonify(task=public_task(db, task))

    @app.post("/api/tasks/<identity>/archive")
    def task_archive(identity):
        developer()
        with closing(connect()) as db, transaction(db):
            load_task(db, identity)
            db.execute("UPDATE tasks SET status='archived' WHERE id=?", (identity,))
            db.execute(
                "INSERT INTO task_audit(task_id,event,actor,data,created_at) VALUES(?,?,?,?,?)",
                (identity, "archive", actor(), "{}", utcnow()),
            )
        return jsonify(archived=True)

    @app.patch("/api/tasks/<identity>")
    def task_update(identity):
        developer()
        data = body()
        require(
            set(data) <= {"title", "description", "listener_visible", "show_asr"},
            "immutable_task",
            "题目成员和真值发布后冻结；请新建任务调整",
        )
        with closing(connect()) as db, transaction(db):
            task = load_task(db, identity)
            definition = unpack(task["definition"])
            values = dict(task)
            for key, value in data.items():
                if key in ("listener_visible", "show_asr"):
                    require(type(value) is bool, "invalid_flags", "显示开关应为布尔值")
                    require(
                        task["region"] != "emotion" or key != "show_asr" or not value,
                        "invalid_emotion_task",
                        "情感听审任务隐藏转写",
                    )
                    require(
                        not (key == "listener_visible" and definition.get("developer_only") and value),
                        "developer_only",
                        "审核任务只能对开发者开放",
                    )
                    require(
                        not (key == "listener_visible" and definition["gold_count"] and value),
                        "gold_visibility",
                        "含质检题任务不向试听者开放",
                    )
                else:
                    require(
                        isinstance(value, str)
                        and len(value) <= (160 if key == "title" else 8000)
                        and (value.strip() or key == "description"),
                        "invalid_text",
                        "任务名称或说明格式错误",
                    )
                values[key] = value
            if values["show_asr"] and definition["gold_count"] and task["status"] == "published":
                members, active, _ = task_members(db, identity)
                require_asr_coverage(db, [r["asset_id"] for r in members if r["id"] in active])
            db.execute(
                "UPDATE tasks SET title=?,description=?,listener_visible=?,show_asr=? WHERE id=?",
                (
                    values["title"],
                    values["description"],
                    int(values["listener_visible"]),
                    int(values["show_asr"]),
                    identity,
                ),
            )
            db.execute(
                "INSERT INTO task_audit(task_id,event,actor,data,created_at) VALUES(?,?,?,?,?)",
                (identity, "edit", actor(), encoded(data), utcnow()),
            )
            return jsonify(
                task=public_task(db, db.execute("SELECT * FROM tasks WHERE id=?", (identity,)).fetchone())
            )

    @app.post("/api/tasks/<identity>/begin")
    def begin_emotion_rating(identity):
        writable()
        with closing(connect()) as db, transaction(db):
            task = load_task(db, identity)
            require(
                identity == emotion.RATING and task["status"] == "published",
                "invalid_task",
                "只能进入已发布的第二部分",
                403,
            )
            if role() == "annotator":
                require(
                    phase_status(db)["part2_available"],
                    "emotion_part1_incomplete",
                    "请先完成第一部分全部题目",
                    409,
                )
                db.execute("INSERT OR IGNORE INTO emotion_phase VALUES(?,?)", (actor(), utcnow()))
            return jsonify(task=public_task(db, task))

    @app.get("/api/tasks/<identity>/items")
    def task_items(identity):
        page, limit = pagination()
        scene = request.args.get("scene")
        reviewed = request.args.get("reviewed", "all")
        require(reviewed in ("all", "yes", "no"), "invalid_filter", "无效评审筛选")
        with closing(connect()) as db:
            # Keep count and page filters on one WAL read snapshot even if the
            # same reviewer saves in another tab between these queries.
            db.execute("BEGIN")
            task = load_task(db, identity)
            out = []
            counts = task_counts(db, identity)
            require_phase_entry(db, task)
            order_by = "ti.ordinal"
            if task["region"] == "emotion":
                ranks = {
                    key: n
                    for n, key in enumerate(emotion.task_order(db, identity, session["reviewer"], actor()))
                }
                db.create_function("emotion_position", 1, ranks.__getitem__)
                order_by = "emotion_position(ti.id)"
            filters = []
            parameters = [actor(), identity]
            if scene and (role() == "developer" or task["mode"] == "showcase"):
                filters.append("a.scene=?")
                parameters.append(scene)
            if reviewed == "yes":
                filters.append("coalesce(r.completed,0)!=0")
            elif reviewed == "no":
                filters.append("coalesce(r.completed,0)=0")
            predicate = " AND ".join(filters) or "1=1"
            total = db.execute(
                f"""SELECT count(*) FROM task_items ti
                JOIN assets a ON a.id=ti.asset_id
                LEFT JOIN reviews r ON r.item_id=ti.id AND r.actor=?
                WHERE ti.task_id=? AND ti.asset_id NOT IN (SELECT asset_id FROM request_retired_assets)
                  AND {predicate}""",
                parameters,
            ).fetchone()[0]
            # Rank all active members before filters, preserving the displayed
            # ordinal across scenes and review states. Only the requested page
            # joins assets.data; large evidence JSON never enters the full scan.
            offset = (page - 1) * limit
            rows = (
                []
                if offset >= total
                else db.execute(
                    f"""WITH active AS (
                SELECT ti.id,ti.asset_id,ti.ordinal,ti.is_gold,
                       row_number() OVER (ORDER BY {order_by}) AS position
                FROM task_items ti WHERE ti.task_id=?
                  AND ti.asset_id NOT IN (SELECT asset_id FROM request_retired_assets)
            ), page AS (
                SELECT ti.*,r.payload,r.completed,a.scene FROM active ti
                JOIN assets a ON a.id=ti.asset_id
                LEFT JOIN reviews r ON r.item_id=ti.id AND r.actor=?
                WHERE {predicate} ORDER BY ti.position LIMIT ? OFFSET ?
            ) SELECT page.*,a.data FROM page JOIN assets a ON a.id=page.asset_id ORDER BY page.position""",
                    [identity, actor(), *parameters[2:], limit, offset],
                )
            )
            for r in rows:
                completed = bool(r["completed"])
                item = unpack(r["data"])
                payload = unpack(r["payload"]) if r["payload"] else {}
                value = {
                    "id": r["id"],
                    "ordinal": r["position"],
                    "duration": item["duration"],
                    "scene": r["scene"]
                    if role() == "developer" or task["mode"] == "showcase"
                    else "听辨片段",
                    "decision": payload.get("decision", ""),
                    "reviewed": completed,
                }
                if role() == "developer":
                    value.update(
                        is_gold=bool(r["is_gold"]), original_id=item["id"], frozen_ordinal=r["ordinal"]
                    )
                    if task["region"] == "emotion":
                        kind = item["emotion"].get("qc", {}).get("kind")
                        value.update(is_gold=kind == "acted", qc_kind=kind)
                out.append(value)
            return jsonify(
                items=out,
                total=total,
                page=page,
                limit=limit,
                frozen_count=counts["frozen_count"],
                retired_count=counts["retired_count"],
            )

    @app.get("/api/tasks/<identity>/retired")
    def retired_items(identity):
        developer()
        page, limit = pagination()
        with closing(connect()) as db:
            task = load_task(db, identity)
            members, active, retired = task_members(db, identity)
            ids = [r["id"] for r in members if r["id"] in retired]
            items = []
            for assignment in ids[(page - 1) * limit : page * limit]:
                row = db.execute(
                    "SELECT ti.*,a.original_id,a.data FROM task_items ti JOIN assets a ON a.id=ti.asset_id WHERE ti.id=?",
                    (assignment,),
                ).fetchone()
                item = unpack(row["data"])
                items.append(
                    {
                        "id": row["id"],
                        "original_id": row["original_id"],
                        "frozen_ordinal": row["ordinal"],
                        "source_id": item.get("source_id"),
                        "source_title": item.get("source_title"),
                        "album_id": item.get("album_id"),
                        "album_title": item.get("album_title"),
                        "bvid": source_bvid(item),
                        "retirement": retired[assignment],
                        "is_gold": bool(row["is_gold"]),
                        "review_count": db.execute(
                            "SELECT count(*) FROM reviews WHERE item_id=?", (assignment,)
                        ).fetchone()[0],
                        "history_preserved": True,
                    }
                )
            return jsonify(
                items=public(items),
                total=len(ids),
                active_count=len(active),
                frozen_count=len(members),
                page=page,
                limit=limit,
                note="撤下仅改变可用性，原题目、标签和历史仍保留。撤下素材不计入当前产出或质检评分。",
            )

    @app.get("/api/tasks/<task_id>/items/<identity>")
    def item_detail(task_id, identity):
        with closing(connect()) as db:
            task, row, item = load_item(db, task_id, identity)
            sql_retirements(db)
            position = db.execute(
                """SELECT count(*) FROM task_items ti WHERE ti.task_id=? AND ti.ordinal<=?
                AND ti.asset_id NOT IN (SELECT asset_id FROM request_retired_assets)""",
                (task_id, row["ordinal"]),
            ).fetchone()[0]
            if task["region"] == "emotion":
                part = emotion.PARTS[task_id]
                order = emotion.task_order(db, task_id, session["reviewer"], actor())
                retired = retirement_index(db)
                if retired:
                    inactive = {
                        r["id"]
                        for r in db.execute(
                            """SELECT id FROM task_items WHERE task_id=?
                        AND asset_id IN (SELECT asset_id FROM request_retired_assets)""",
                            (task_id,),
                        )
                    }
                    order = [key for key in order if key not in inactive]
                variants = []
                for key in ("final", "A", "B") if part == 1 else ("final",):
                    label = emotion.LABELS[key] if part == 1 else "听审音频"
                    variants.append(
                        {
                            "id": key,
                            "label": label,
                            "url": f"/api/tasks/{task_id}/items/{identity}/audio/{key}",
                            "duration": item["audio_variants"][key]["duration"],
                        }
                    )
                result = {
                    "id": identity,
                    "ordinal": order.index(identity) + 1,
                    "duration": item["duration"],
                    "profile": public(task_profile(db, task)),
                    "scene": "情感听审",
                    "show_asr": False,
                    "texts": {},
                    "audio_variants": variants,
                }
                confirmed = False
                if role() != "listener":
                    review = get_review(db, identity, part)
                    confirmed = review["payload"].get("confirmed", False)
                    result.update(review=review, timer=visible_timer(get_timer(db, identity)))
                result["emotion"] = emotion.display_form(item, session["reviewer"], confirmed)
                return jsonify(result)
            variants = (
                item["audio_variants"]
                if role() == "developer"
                else {"final": item["audio_variants"]["final"]}
            )
            texts = asset_texts(db, row["asset_id"], item)
            visible_texts = (
                texts
                if role() == "developer"
                else {key: texts.get(key, "") for key in ("firered", "qwen", "final")}
            )
            out = {
                "id": identity,
                "ordinal": position,
                "duration": item["duration"],
                "scene": row["scene"] if role() == "developer" or task["mode"] == "showcase" else "听辨片段",
                "profile": public(task_profile(db, task)),
                "review": get_review(db, identity),
                "audio_variants": [
                    {
                        "id": k,
                        "label": v.get("label", k) if role() == "developer" else "最终音频",
                        "url": f"/api/tasks/{task_id}/items/{identity}/audio/{k}",
                    }
                    for k, v in variants.items()
                ],
                "texts": public(visible_texts)
                if (task["show_asr"] and role() != "listener") or role() == "developer"
                else {},
                "show_asr": bool((task["show_asr"] and role() != "listener") or role() == "developer"),
            }
            if role() in ("developer", "annotator"):
                out["timer"] = visible_timer(get_timer(db, identity))
            if role() == "developer":
                out["frozen_ordinal"] = row["ordinal"]
                out["evidence"] = public(item)
                out["is_gold"] = bool(row["is_gold"])
                out["gold_truth"] = public(unpack(row["truth"])) if row["truth"] else None
                extra = db.execute(
                    "SELECT provenance FROM asset_transcripts WHERE asset_id=?", (row["asset_id"],)
                ).fetchone()
                if extra:
                    out["evidence"]["asr_supplement_provenance"] = public(unpack(extra["provenance"]))
                out["other_reviews"] = [
                    {
                        "reviewer": r["reviewer"],
                        "role": r["role"],
                        "revision": r["revision"],
                        "payload": unpack(r["payload"]),
                        "completed": bool(r["completed"]),
                        "updated_at": r["updated_at"],
                    }
                    for r in db.execute("SELECT * FROM reviews WHERE item_id=?", (identity,))
                ]
                source = db.execute(
                    "SELECT snapshot FROM audit_sources WHERE item_id=?", (identity,)
                ).fetchone()
                if source:
                    out["source_review"] = public(unpack(source["snapshot"]))
            return jsonify(out)

    def validate_payload(value, profile):
        require(
            isinstance(value, dict) and not (set(value) - set(BASE_FIELDS)),
            "invalid_payload",
            "评测字段格式错误",
        )
        payload = {**BASE_FIELDS, **value}
        enums = {
            **ENUMS,
            "decision": profile["decision_options"],
            "accent": profile["accent_options"],
            "language_mix": profile["language_mix_options"],
        }
        for key, choices in enums.items():
            require(payload[key] in choices, "invalid_payload", f"无效选项：{key}")
        require(
            payload["transcript_correct"] is None or type(payload["transcript_correct"]) is bool,
            "invalid_payload",
            "转写正确性必须是布尔值",
        )
        require(type(payload["model_evidence_seen"]) is bool, "invalid_payload", "证据查看状态格式错误")
        require(
            isinstance(payload["quality_issues"], list)
            and len(payload["quality_issues"]) <= 30
            and all(isinstance(s, str) and len(s) <= 100 for s in payload["quality_issues"]),
            "invalid_payload",
            "音质问题格式错误",
        )
        for key, limit in [("corrected_text", 20000), ("dialect_words", 5000), ("notes", 10000)]:
            require(
                isinstance(payload[key], str) and len(payload[key]) <= limit,
                "invalid_payload",
                f"{key}格式错误或过长",
            )
        if role() != "developer":
            payload["model_evidence_seen"] = False
        return payload

    def settle_timer(db, row, running, listening):
        stamp = now()
        delta = stamp - row["last_at"]
        credited = int(delta * 1000) if row["running"] and 0 <= delta <= 25 else 0
        credited = min(credited, 15000)
        active = row["active_ms"] + credited
        heard = row["listen_ms"] + (credited if row["listening"] else 0)
        db.execute(
            "UPDATE timers SET active_ms=?,listen_ms=?,running=?,listening=?,last_at=?,owner=? WHERE item_id=? AND actor=?",
            (
                active,
                heard,
                int(running),
                int(listening and running),
                stamp,
                session["sid"],
                row["item_id"],
                row["actor"],
            ),
        )
        return {
            "active_ms": active,
            "listen_ms": heard,
            "running": bool(running),
            "server_now": stamp,
            "measured": True,
        }

    @app.put("/api/tasks/<task_id>/items/<identity>/review")
    def save_review(task_id, identity):
        writable()
        data = body()
        revision = data.get("revision")
        submitted = data.get("complete", False)
        require(
            type(revision) is int and revision >= 0 and type(submitted) is bool,
            "invalid_revision",
            "修订号或完成标记格式错误",
        )
        with closing(connect()) as db, transaction(db):
            task, row, item = load_item(db, task_id, identity)
            require(task["status"] == "published", "task_not_open", "任务未发布或已归档，不能标注", 403)
            part = emotion.PARTS.get(task_id)
            current = get_review(db, identity, part)
            if current["revision"] != revision:
                return jsonify(
                    error="revision_conflict",
                    message="另一窗口已保存，请保留当前内容后重新加载",
                    current=current,
                ), 409
            if part:
                if part == 1 and role() == "annotator":
                    require(
                        not phase_started(db), "emotion_part1_locked", "进入第二部分后不能修改第一部分", 409
                    )
                payload, has_answer = emotion.answer(data.get("payload"), current["payload"], part, require)
                require(
                    not submitted or has_answer, "emotion_answer_required", "请完整听音并填写本题全部必填项"
                )
            else:
                payload = validate_payload(data.get("payload"), task_profile(db, task))
                asr_audit = unpack(task["definition"]).get("audit_summary", {}).get("kind") == "asr"
                has_answer = (
                    (
                        payload["transcript_correct"] is not None
                        or any(
                            payload[k].strip()
                            for k in ("asr_preference", "punctuation", "corrected_text", "dialect_words")
                        )
                    )
                    if asr_audit
                    else bool(payload["decision"])
                )
                require(
                    not submitted or has_answer,
                    "asr_feedback_required" if asr_audit else "decision_required",
                    "完成转写审核前请填写ASR评价或修订文本" if asr_audit else "完成标注前请选择方言判断",
                )
                if role() == "developer" and current["payload"].get("model_evidence_seen"):
                    payload["model_evidence_seen"] = True
            completed = bool(submitted or current["completed"]) and has_answer
            timer = db.execute(
                "SELECT * FROM timers WHERE item_id=? AND actor=?", (identity, actor())
            ).fetchone()
            if timer and timer["owner"] == session["sid"]:
                timing = settle_timer(
                    db,
                    timer,
                    bool(timer["running"] and not submitted),
                    bool(timer["listening"] and not submitted),
                )
            else:
                timing = get_timer(db, identity)
            timestamp = utcnow()
            nextrev = revision + 1
            db.execute(
                "INSERT INTO reviews VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(item_id,actor) DO UPDATE SET revision=excluded.revision,payload=excluded.payload,completed=excluded.completed,updated_at=excluded.updated_at",
                (
                    identity,
                    actor(),
                    session["reviewer"],
                    role(),
                    nextrev,
                    encoded(payload),
                    int(completed),
                    timestamp,
                ),
            )
            db.execute(
                "INSERT INTO review_history(item_id,actor,reviewer,role,revision,payload,completed,submitted,active_ms,listen_ms,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    identity,
                    actor(),
                    session["reviewer"],
                    role(),
                    nextrev,
                    encoded(payload),
                    int(completed),
                    int(submitted),
                    timing["active_ms"],
                    timing["listen_ms"],
                    timestamp,
                ),
            )
            extra = (
                {"emotion": emotion.display_form(item, session["reviewer"], payload.get("confirmed", False))}
                if part
                else {}
            )
            return jsonify(
                revision=nextrev,
                payload=payload,
                completed=completed,
                updated_at=timestamp,
                timer=visible_timer(timing),
                **extra,
            )

    @app.get("/api/tasks/<task_id>/items/<identity>/history")
    def review_history(task_id, identity):
        writable()
        with closing(connect()) as db:
            load_item(db, task_id, identity)
            rows = [
                dict(r)
                for r in db.execute(
                    "SELECT revision,payload,completed,submitted,active_ms,listen_ms,created_at FROM review_history WHERE item_id=? AND actor=? ORDER BY revision DESC",
                    (identity, actor()),
                )
            ]
            for r in rows:
                r["payload"] = unpack(r["payload"])
                if role() != "developer":
                    r.pop("active_ms", None)
                    r.pop("listen_ms", None)
        return jsonify(history=rows)

    @app.post("/api/tasks/<task_id>/items/<identity>/timer")
    def timer_event(task_id, identity):
        writable()
        data = body()
        event_id = data.get("event_id")
        action = data.get("action")
        listening = data.get("listening", False)
        require(
            isinstance(event_id, str) and SAFE_ID.fullmatch(event_id), "invalid_event", "需要唯一事件编号"
        )
        require(
            action in ("start", "heartbeat", "pause") and type(listening) is bool,
            "invalid_timer",
            "计时事件格式错误",
        )
        revision = data.get("review_revision")
        require(
            "review_revision" not in data or (type(revision) is int and revision >= 0),
            "invalid_revision",
            "计时修订号格式错误",
        )
        fingerprint = digest(
            [task_id, identity, action, listening] + ([revision] if "review_revision" in data else [])
        )
        with closing(connect()) as db, transaction(db):
            task, _, _ = load_item(db, task_id, identity)
            require(task["status"] == "published", "task_not_open", "未开放任务不能计时", 403)
            old = db.execute(
                "SELECT * FROM timer_events WHERE actor=? AND event_id=?", (actor(), event_id)
            ).fetchone()
            if old:
                require(
                    old["fingerprint"] == fingerprint, "event_conflict", "同一事件编号不能用于不同操作", 409
                )
                return jsonify(visible_timer(unpack(old["result"])))
            if action == "start" and revision is not None:
                current = db.execute(
                    "SELECT revision FROM reviews WHERE item_id=? AND actor=?", (identity, actor())
                ).fetchone()
                if revision != (current["revision"] if current else 0):
                    # A background start may arrive after a completed review was
                    # committed. Do not reopen that item's timer or stop the next
                    # item's timer. Legacy clients omit this optional guard.
                    result = get_timer(db, identity)
                    db.execute(
                        "INSERT INTO timer_events VALUES(?,?,?,?,?,?)",
                        (actor(), event_id, identity, fingerprint, encoded(result), utcnow()),
                    )
                    return jsonify(visible_timer(result))
            row = db.execute(
                "SELECT * FROM timers WHERE item_id=? AND actor=?", (identity, actor())
            ).fetchone()
            if action == "start":
                for other in db.execute(
                    "SELECT * FROM timers WHERE actor=? AND running=1 AND item_id<>?", (actor(), identity)
                ).fetchall():
                    settle_timer(db, other, False, False)
            if not row:
                db.execute(
                    "INSERT INTO timers VALUES(?,?,?,?,?,?,?,?)",
                    (identity, actor(), 0, 0, 0, 0, now(), session["sid"]),
                )
                row = db.execute(
                    "SELECT * FROM timers WHERE item_id=? AND actor=?", (identity, actor())
                ).fetchone()
            isowner = row["owner"] == session["sid"]
            running = action == "start" or (
                action == "heartbeat" and isowner and row["running"] and 0 <= now() - row["last_at"] <= 25
            )
            if not isowner and action != "start":
                result = get_timer(db, identity)
            else:
                result = settle_timer(db, row, running, listening)
            db.execute(
                "INSERT INTO timer_events VALUES(?,?,?,?,?,?)",
                (actor(), event_id, identity, fingerprint, encoded(result), utcnow()),
            )
            return jsonify(visible_timer(result))

    @app.get("/api/tasks/<identity>/emotion-keys")
    def emotion_keys(identity):
        developer()
        with closing(connect()) as db:
            db.execute("BEGIN")
            task = load_task(db, identity)
            require(task["region"] == "emotion", "invalid_task", "此操作仅用于情感听审", 404)
            part = emotion.PARTS[identity]
            controls = emotion.qc_catalog(db, identity)
            retired = retirement_index(db)
            items = []
            for row in db.execute(
                """SELECT ti.id,ti.asset_id,a.data FROM task_items ti
                    JOIN assets a ON a.id=ti.asset_id WHERE ti.task_id=? ORDER BY ti.ordinal""",
                (identity,),
            ):
                key = controls.get(row["id"])
                if not key or key["kind"] != "acted" or row["asset_id"] in retired:
                    continue
                asset = unpack(row["data"])
                urls = {
                    v: f"/api/tasks/{identity}/items/{row['id']}/audit-audio/{v}"
                    for v in asset["audio_variants"]
                }
                entry = {**key, "audio_urls": urls}
                if part == 2:
                    entry["descriptions"] = sorted(asset["emotion"]["descs"], key=lambda d: d["id"])
                items.append(entry)
            return jsonify(
                part=part,
                options=["A", "B", "tie"] if part == 1 else list(emotion.CATEGORIES),
                intensity_options=list(emotion.INTENSITIES) if part == 2 else [],
                items=items,
            )

    @app.put("/api/tasks/<identity>/emotion-keys/<item_id>")
    def set_emotion_key(identity, item_id):
        developer()
        data = body()
        with closing(connect()) as db, transaction(db):
            task, assignment, item = load_item(db, identity, item_id, developer_playback=True)
            require(
                item["emotion"].get("qc", {}).get("kind") == "acted",
                "invalid_key_item",
                "仅能为表演埋点题登记答案",
            )
            options = ("A", "B", "tie") if identity == emotion.COMPARISON else emotion.CATEGORIES
            range_supplied = "intensity_min" in data or "intensity_max" in data
            desc_supplied = "description_key" in data
            require(
                ("expected" in data or (range_supplied or desc_supplied) and identity == emotion.RATING)
                and (data.get("expected") is None or data["expected"] in options),
                "invalid_key",
                "标准答案超出题目选项",
            )
            if range_supplied:
                require(
                    "intensity_min" in data and "intensity_max" in data,
                    "invalid_intensity_range",
                    "请同时填写强度范围的上下限，或同时清空",
                )
                lower, upper = data["intensity_min"], data["intensity_max"]
                if lower is not None or upper is not None:
                    require(identity == emotion.RATING, "invalid_intensity_range", "仅第二部分可登记强度范围")
                    require(
                        lower in emotion.INTENSITIES and upper in emotion.INTENSITIES,
                        "invalid_intensity_range",
                        "强度的上下限都应为低、中或高",
                    )
                    require(
                        emotion.INTENSITIES.index(lower) <= emotion.INTENSITIES.index(upper),
                        "invalid_intensity_range",
                        "强度下限不能高于上限",
                    )
            if desc_supplied:
                desc_key = data["description_key"]
                require(identity == emotion.RATING, "invalid_description_key", "仅第二部分可登记描述标准答案")
                if desc_key is not None:
                    require(
                        isinstance(desc_key, dict)
                        and desc_key.keys() == set("abcd")
                        and all(type(value) is bool for value in desc_key.values()),
                        "invalid_description_key",
                        "请为四条描述分别登记相符或不相符",
                    )
            evidence = data.get("evidence")
            require(
                isinstance(evidence, str) and 0 < len(evidence.strip()) <= 2000,
                "key_evidence_required",
                "请填写答案来源或本次修订依据（1–2000 字）",
            )
            current = db.execute(
                """SELECT revision,expected,intensity_min,intensity_max,description_key FROM emotion_key_history
                               LEFT JOIN emotion_key_intensity USING(item_id,revision)
                               LEFT JOIN emotion_key_descriptions USING(item_id,revision)
                               WHERE item_id=? ORDER BY revision DESC LIMIT 1""",
                (item_id,),
            ).fetchone()
            revision = current["revision"] if current else 0
            require(
                type(data.get("revision")) is int and data["revision"] == revision,
                "revision_conflict",
                "标准答案已更新，请重新读取后核对",
                409,
            )
            expected = data.get("expected", current["expected"] if current else None)
            if not range_supplied:
                lower, upper = (
                    (current["intensity_min"], current["intensity_max"]) if current else (None, None)
                )
            if not desc_supplied:
                desc_key = unpack(current["description_key"]) if current else None
            require(
                any(v is not None for v in (expected, lower, desc_key))
                or current
                and any(current[k] is not None for k in ("expected", "intensity_min", "description_key")),
                "no_current_key",
                "该题当前没有生效的答案",
            )
            stamp = utcnow()
            db.execute(
                "INSERT INTO emotion_key_history VALUES(?,?,?,?,?,?)",
                (item_id, revision + 1, expected, evidence.strip(), actor(), stamp),
            )
            if lower is not None:
                db.execute(
                    "INSERT INTO emotion_key_intensity(item_id,revision,intensity_min,intensity_max) VALUES(?,?,?,?)",
                    (item_id, revision + 1, lower, upper),
                )
            if desc_key is not None:
                db.execute(
                    "INSERT INTO emotion_key_descriptions(item_id,revision,description_key) VALUES(?,?,?)",
                    (item_id, revision + 1, encoded(desc_key)),
                )
            return jsonify(
                item_id=item_id,
                revision=revision + 1,
                expected=expected,
                intensity_min=lower,
                intensity_max=upper,
                description_key=desc_key,
                evidence=evidence.strip(),
                updated_at=stamp,
                updated_by=actor(),
            )

    @app.get("/api/tasks/<identity>/stats")
    def task_stats(identity):
        with closing(connect()) as db:
            db.execute("BEGIN")
            task = load_task(db, identity)
            require(role() != "listener", "forbidden", "试听者不能查看标注统计", 403)
            audit_kind = unpack(task["definition"]).get("audit_summary", {}).get("kind")
            score_dialect_gold = task["region"] != "emotion" and audit_kind != "asr"
            members, active, retired = task_members(db, identity)

            def records(who):
                return list(
                    db.execute(
                        "SELECT r.*,ti.is_gold,ti.truth FROM reviews r JOIN task_items ti ON ti.id=r.item_id WHERE ti.task_id=? AND r.actor=?",
                        (identity, who),
                    )
                )

            def time_totals(who):
                timers = [
                    r
                    for r in db.execute(
                        "SELECT t.* FROM timers t JOIN task_items ti ON ti.id=t.item_id WHERE ti.task_id=? AND t.actor=?",
                        (identity, who),
                    )
                    if r["item_id"] in active
                ]
                return sum(r["active_ms"] for r in timers), sum(r["listen_ms"] for r in timers)

            def submitted_rows(who):
                return [
                    r
                    for r in db.execute(
                        "SELECT h.*,ti.is_gold,ti.truth FROM review_history h JOIN task_items ti ON ti.id=h.item_id WHERE ti.task_id=? AND h.actor=? AND h.submitted=1 ORDER BY h.id",
                        (identity, who),
                    )
                    if r["item_id"] in active
                ]

            def measured(rows, who):
                return sum(
                    bool(
                        db.execute(
                            "SELECT 1 FROM timers WHERE item_id=? AND actor=?", (r["item_id"], who)
                        ).fetchone()
                    )
                    for r in rows
                )

            def unmeasured(rows, who):
                return sum(
                    bool(
                        db.execute(
                            "SELECT 1 FROM review_imports WHERE item_id=? AND actor=?", (r["item_id"], who)
                        ).fetchone()
                    )
                    and not bool(
                        db.execute(
                            "SELECT 1 FROM timers WHERE item_id=? AND actor=?", (r["item_id"], who)
                        ).fetchone()
                    )
                    for r in rows
                )

            allown = records(actor())
            own = [r for r in allown if r["item_id"] in active]
            out = {
                "task_id": identity,
                "count": len(active),
                "frozen_count": len(members),
                "retired_count": len(retired),
                "reviewed": sum(bool(r["completed"]) for r in own),
                "saved": len(own),
                "retired_saved": len(allown) - len(own),
                "submissions": len(submitted_rows(actor())),
                "scope_note": "撤下素材及其历史标注不计入当前产出，原记录仍保留。",
            }
            if task["region"] == "emotion":
                out.update(emotion_part=emotion.PARTS[identity], gold_scoring_enabled=False)
            if audit_kind:
                out.update(audit_kind=audit_kind, gold_scoring_enabled=score_dialect_gold)
            if role() == "developer":
                if task["region"] == "emotion":
                    frozen_controls = emotion.qc_catalog(db, identity)
                    controls = {k: v for k, v in frozen_controls.items() if k in active}
                    out["emotion_qc"] = emotion.qc_totals(controls, out["emotion_part"])
                    out["gold_scoring_enabled"] = any(
                        out["emotion_qc"].get(k)
                        for k in ("keyed_count", "intensity_keyed_count", "description_keyed_count")
                    )
                timing = time_totals(actor())
                out.update(
                    active_ms=timing[0],
                    listen_ms=timing[1],
                    timing_measured_count=measured(own, actor()),
                    unmeasured_legacy_count=unmeasured(own, actor()),
                    scope_note="撤下素材及其历史标注不计入当前产出、用时或质检评分，原记录仍保留。旧记录迁移前用时未知，不计作零秒效率。时长是服务器心跳估计，不直接代表认真程度。",
                )
                reviewers = []
                actors = db.execute(
                    "SELECT DISTINCT r.actor,r.reviewer,r.role FROM reviews r JOIN task_items ti ON ti.id=r.item_id WHERE ti.task_id=?",
                    (identity,),
                ).fetchall()
                for a in actors:
                    allrows = records(a["actor"])
                    rows = [r for r in allrows if r["item_id"] in active]
                    retired_rows = [r for r in allrows if r["item_id"] in retired]
                    goldall = (
                        [r for r in rows if r["is_gold"] and r["completed"]] if score_dialect_gold else []
                    )

                    def usable(r):
                        if not score_dialect_gold:
                            return False
                        truth = unpack(r["truth"])
                        current = db.execute(
                            "SELECT status,decision FROM gold WHERE id=?", (truth["gold_id"],)
                        ).fetchone()
                        return bool(
                            current
                            and current["status"] == "approved"
                            and current["decision"] == truth["decision"]
                        )

                    gold = [r for r in goldall if usable(r)]
                    ordinary = [r for r in rows if not r["is_gold"] and r["completed"]]
                    correct = sum(
                        unpack(r["payload"])["decision"] == unpack(r["truth"])["decision"] for r in gold
                    )
                    h = submitted_rows(a["actor"])
                    first = {}
                    for r in h:
                        if r["is_gold"] and usable(r):
                            first.setdefault(r["item_id"], r)
                    firstcorrect = sum(
                        unpack(r["payload"])["decision"] == unpack(r["truth"])["decision"]
                        for r in first.values()
                    )
                    tm = time_totals(a["actor"])
                    reviewers.append(
                        {
                            "reviewer": a["reviewer"],
                            "role": a["role"],
                            "ordinary_completed": len(ordinary),
                            "retired_saved": len(retired_rows),
                            "retired_completed": sum(bool(r["completed"]) for r in retired_rows),
                            "gold_retired": sum(bool(r["is_gold"] and r["completed"]) for r in retired_rows),
                            "gold_completed": len(gold),
                            "gold_invalidated": len(goldall) - len(gold),
                            "gold_correct": correct,
                            "gold_accuracy": correct / len(gold) if gold else None,
                            "gold_first_completed": len(first),
                            "gold_first_correct": firstcorrect,
                            "gold_first_accuracy": firstcorrect / len(first) if first else None,
                            "active_ms": tm[0],
                            "listen_ms": tm[1],
                            "submissions": len(h),
                            "timing_measured_count": measured(rows, a["actor"]),
                            "unmeasured_legacy_count": unmeasured(rows, a["actor"]),
                            "gold_invalidated_items": [r["item_id"] for r in goldall if not usable(r)],
                            "gold_errors": [
                                {
                                    "item_id": r["item_id"],
                                    "answer": unpack(r["payload"])["decision"],
                                    "expected": unpack(r["truth"])["decision"],
                                }
                                for r in gold
                                if unpack(r["payload"])["decision"] != unpack(r["truth"])["decision"]
                            ],
                        }
                    )
                    if task["region"] == "emotion":
                        field = "choice" if identity == emotion.COMPARISON else "category"
                        business_rows = [r for r in ordinary if r["item_id"] not in controls]
                        reviewers[-1].update(
                            answer_counts=dict(Counter(unpack(r["payload"])[field] for r in business_rows)),
                            ordinary_completed=len(business_rows),
                            completed_count=len(ordinary),
                            emotion_qc=emotion.qc_summary(controls, rows, emotion.PARTS[identity]),
                        )
                    if audit_kind == "asr":
                        reviewers[-1].update(
                            asr_completed=sum(bool(r["completed"]) for r in rows),
                            source_gold_completed=sum(bool(r["is_gold"] and r["completed"]) for r in rows),
                        )
                out["reviewers"] = reviewers
                out["gold_count"] = sum(bool(r["is_gold"]) for r in members if r["id"] in active)
                out["ordinary_count"] = sum(not r["is_gold"] for r in members if r["id"] in active)
                out["frozen_gold_count"] = unpack(task["definition"])["gold_count"]
                out["frozen_ordinary_count"] = len(unpack(task["definition"])["asset_ids"])
                if audit_kind == "asr":
                    out["scope_note"] = (
                        "本任务审核ASR反馈，不按方言判断计算质检分；原题是否为质检题仅作来源追溯。"
                    )
            if task["region"] == "emotion":
                out["scope_note"] = "按本人已完成的听审题统计。"
                if role() == "developer":
                    out["ordinary_count"] = len(active) - len(controls)
                    out["gold_count"] = out["emotion_qc"]["acted_count"]
                    out["frozen_gold_count"] = emotion.qc_totals(frozen_controls, out["emotion_part"])[
                        "acted_count"
                    ]
                    out["frozen_ordinary_count"] = len(members) - len(frozen_controls)
                    out["scope_note"] = (
                        "普通题汇总个人判断。表演题按最新有效标准答案核对，重复一致性按同一人已完成的题对统计。"
                    )
            return jsonify(out)

    @app.get("/api/tasks/<identity>/export")
    def export(identity):
        developer()
        with closing(connect()) as db:
            db.execute("BEGIN")
            task = load_task(db, identity)
            rows = []
            retired = retirement_index(db)
            controls = emotion.qc_catalog(db, identity) if task["region"] == "emotion" else {}
            asset_columns = ",a.release_id,a.data AS asset_data" if task["region"] == "emotion" else ""
            for r in db.execute(
                f"SELECT r.*,ti.is_gold,ti.truth,ti.asset_id,a.original_id,a.pcm_sha{asset_columns} FROM reviews r JOIN task_items ti ON ti.id=r.item_id JOIN assets a ON a.id=ti.asset_id WHERE ti.task_id=? ORDER BY r.actor,ti.ordinal",
                (identity,),
            ):
                value = dict(r)
                if task["region"] == "emotion":
                    asset = unpack(value.pop("asset_data"))
                    value["audio_urls"] = {
                        k: f"/api/tasks/{identity}/items/{r['item_id']}/audit-audio/{k}"
                        for k in asset["audio_variants"]
                    }
                    value["emotion"] = emotion.display_form(asset, r["reviewer"], True)
                    value["audio_file_sha256"] = {
                        k: v["file_sha256"] for k, v in asset["audio_variants"].items()
                    }
                value["payload"] = unpack(value["payload"])
                value["truth"] = public(unpack(value["truth"])) if value["truth"] else None
                value["retired"] = r["asset_id"] in retired
                value["retirement"] = retired.get(r["asset_id"])
                value["eligible_for_current_output"] = not value["retired"] and not bool(r["is_gold"])
                if r["is_gold"]:
                    current = db.execute(
                        "SELECT status,decision FROM gold WHERE id=?", (unpack(r["truth"])["gold_id"],)
                    ).fetchone()
                    value["current_gold_status"] = current["status"] if current else "missing"
                    value["valid_for_scoring"] = bool(
                        current
                        and current["status"] == "approved"
                        and current["decision"] == unpack(r["truth"])["decision"]
                    )
                    value["invalidation_reason"] = (
                        None
                        if value["valid_for_scoring"]
                        else (
                            "truth_changed"
                            if current and current["status"] == "approved"
                            else "gold_not_approved"
                        )
                    )
                    if value["retired"]:
                        value["valid_for_scoring"] = False
                        value["invalidation_reason"] = "asset_retired"
                else:
                    value["current_gold_status"] = None
                    value["valid_for_scoring"] = None
                    value["invalidation_reason"] = None
                if r["is_gold"] and unpack(task["definition"]).get("audit_summary", {}).get("kind") == "asr":
                    value["valid_for_scoring"] = False
                    value["invalidation_reason"] = "asr_audit_not_scored"
                if task["region"] == "emotion":
                    control = controls.get(r["item_id"])
                    value["emotion_qc"] = control
                    if control:
                        value["eligible_for_current_output"] = False
                        value["is_gold"] = control["kind"] == "acted"
                        eligible = value["is_gold"] and not value["retired"] and bool(r["completed"])
                        scored = eligible and control["expected"] is not None
                        value["valid_for_scoring"] = scored
                        has_key = any(
                            control[k] is not None for k in ("expected", "intensity_min", "description_key")
                        )
                        if has_key:
                            value["truth"] = {
                                k: control[k]
                                for k in (
                                    "expected",
                                    "intensity_min",
                                    "intensity_max",
                                    "description_key",
                                    "evidence",
                                    "revision",
                                    "updated_by",
                                    "updated_at",
                                )
                            }
                        field = "choice" if identity == emotion.COMPARISON else "category"
                        value["matches_key"] = (
                            value["payload"][field] == control["expected"] if scored else None
                        )
                        if identity == emotion.RATING:
                            intensity_scored = eligible and control["intensity_min"] is not None
                            value["valid_for_intensity_scoring"] = intensity_scored
                            value["matches_intensity_key"] = (
                                emotion.intensity_matches(value["payload"]["intensity"], control)
                                if intensity_scored
                                else None
                            )
                            description_scored = eligible and control["description_key"] is not None
                            value["valid_for_description_scoring"] = description_scored
                            value["description_results"] = (
                                emotion.description_results(
                                    value["payload"]["desc"], control["description_key"]
                                )
                                if description_scored
                                else None
                            )
                        value["current_gold_status"] = (
                            ("approved" if has_key else "revoked" if control["revision"] else "pending")
                            if value["is_gold"]
                            else None
                        )
                        value["invalidation_reason"] = (
                            "asset_retired"
                            if value["retired"]
                            else "repeat_consistency_only"
                            if not value["is_gold"]
                            else "no_current_key"
                            if not has_key
                            else "no_category_key"
                            if control["expected"] is None
                            else "incomplete"
                            if not r["completed"]
                            else None
                        )
                value["legacy_import"] = bool(
                    db.execute(
                        "SELECT 1 FROM review_imports WHERE item_id=? AND actor=?", (r["item_id"], r["actor"])
                    ).fetchone()
                )
                value["timing_measured"] = bool(
                    db.execute(
                        "SELECT 1 FROM timers WHERE item_id=? AND actor=?", (r["item_id"], r["actor"])
                    ).fetchone()
                )
                value["timing_history"] = [
                    dict(h)
                    for h in db.execute(
                        "SELECT revision,submitted,active_ms,listen_ms,created_at FROM review_history WHERE item_id=? AND actor=? ORDER BY revision",
                        (r["item_id"], r["actor"]),
                    )
                ]
                source = db.execute(
                    "SELECT snapshot FROM audit_sources WHERE item_id=?", (r["item_id"],)
                ).fetchone()
                if source:
                    value["source_review"] = public(unpack(source["snapshot"]))
                rows.append(value)
            extra = {}
            if task["region"] == "emotion":
                extra["emotion_key_history"] = [
                    emotion.key_record(r)
                    for r in db.execute(
                        """SELECT k.*,i.intensity_min,i.intensity_max,d.description_key
                    FROM emotion_key_history k LEFT JOIN emotion_key_intensity i USING(item_id,revision)
                    LEFT JOIN emotion_key_descriptions d USING(item_id,revision)
                    JOIN task_items ti ON ti.id=k.item_id WHERE ti.task_id=? ORDER BY ti.ordinal,k.revision""",
                        (identity,),
                    )
                ]
            note = "人工个人评测，不自动认证训练金标。retired=true保留历史但不计当前产出；eligible_for_current_output仅表示未撤下的普通题，不代表人工确认可训练。is_gold应从普通语料统计剔除。"
            note += (
                "类别、强度和描述分别按 valid_for_scoring、valid_for_intensity_scoring 和 valid_for_description_scoring 筛选。"
                "描述按原始编号逐条核对：相符给 4–5 分或不相符给 1–2 分记 aligned，3 分记 partial，反向给分记 opposed。"
                if identity == emotion.RATING
                else "valid_for_scoring=false必须从质检评分分母排除。"
            )
            response = jsonify(
                task=public_task(db, task),
                profile=public(task_profile(db, task)),
                exported_at=utcnow(),
                reviews=rows,
                is_gold=False,
                **extra,
                note=note,
            )
            response.headers["Content-Disposition"] = f'attachment; filename="task-{identity}.json"'
            return response

    @app.get("/api/tasks/<identity>/my-export")
    def emotion_personal_export(identity):
        writable()
        with closing(connect()) as db:
            db.execute("BEGIN")
            task = load_task(db, identity)
            require(task["region"] == "emotion", "unknown_form", "此任务使用方言结果导出", 404)
            rows = db.execute(
                """SELECT ti.id,a.original_id,r.revision,r.payload,r.completed,r.updated_at
                FROM task_items ti JOIN assets a ON a.id=ti.asset_id
                LEFT JOIN reviews r ON r.item_id=ti.id AND r.actor=? WHERE ti.task_id=?""",
                (actor(), identity),
            ).fetchall()
            by_id = {r["id"]: r for r in rows}
            order = [by_id[key] for key in emotion.task_order(db, identity, session["reviewer"], actor())]
            label = "original_id" if role() == "developer" else "id"
            data = [
                {
                    "item_id": r[label],
                    "revision": r["revision"],
                    "payload": unpack(r["payload"]),
                    "completed": bool(r["completed"]),
                    "updated_at": r["updated_at"],
                }
                for r in order
                if r["revision"]
            ]
            response = jsonify(
                bundle="emotion_listening",
                task_id=identity,
                release_id=unpack(task["definition"])["release_id"],
                exported_at=utcnow(),
                reviewer=session["reviewer"],
                role=role(),
                order=[r[label] for r in order],
                reviews=data,
            )
            response.headers["Content-Disposition"] = f'attachment; filename="{identity}-reviews.json"'
            return response

    @app.get("/api/catalog")
    def catalog():
        developer()
        region = request.args.get("region", default_region)
        require(allowed_region(region), "forbidden", "没有该地区权限", 403)
        page, limit = pagination()
        scene = request.args.get("scene")
        queue = request.args.get("queue")
        query = request.args.get("q", "").casefold()
        with closing(connect()) as db:
            frozen = list(
                db.execute(
                    "SELECT a.* FROM assets a JOIN datasets d ON d.region=a.region AND d.release_id=a.release_id WHERE a.region=? AND a.kind=?",
                    (region, "ordinary"),
                )
            )
            retired = retirement_index(db)
            allrows = [r for r in frozen if r["id"] not in retired]
            scenes = Counter(r["scene"] for r in allrows)
            queues = Counter()
            items = []
            for r in allrows:
                item = unpack(r["data"])
                queues.update(item.get("queues", []))
                if scene and r["scene"] != scene or queue and queue not in item.get("queues", []):
                    continue
                if (
                    query
                    and query
                    not in encoded([item.get("source_title"), item.get("album_title"), item["id"]]).casefold()
                ):
                    continue
                items.append(
                    {
                        "id": r["original_id"],
                        "scene": r["scene"],
                        "duration": item["duration"],
                        "candidate": bool(item.get("candidate")),
                        "source_title": item.get("source_title", ""),
                        "album_title": item.get("album_title", ""),
                        "queues": item.get("queues", []),
                        "scene_evidence": public(item.get("scene_evidence")),
                    }
                )
            meta = unpack(db.execute("SELECT metadata FROM datasets WHERE region=?", (region,)).fetchone()[0])
            titles = {q["id"]: q.get("title", q["id"]) for q in meta.get("queues", [])}
            return jsonify(
                items=items[(page - 1) * limit : page * limit],
                total=len(items),
                page=page,
                frozen_count=len(frozen),
                retired_count=len(frozen) - len(allrows),
                scenes=[{"id": k, "label": k, "count": v} for k, v in scenes.items()],
                queues=[{"id": k, "title": titles.get(k, k), "count": v} for k, v in queues.items()],
            )

    def gold_source(db, identity):
        row = db.execute(
            "SELECT a.data FROM gold g JOIN assets a ON a.id=g.asset_id WHERE g.id=?", (identity,)
        ).fetchone()
        return unpack(row["data"]).get("provenance") if row else None

    def gold_history(db, identity):
        result = []
        for row in db.execute(
            "SELECT action,actor,old_decision,new_decision,old_status,new_status,evidence,created_at FROM gold_audit WHERE gold_id=? ORDER BY id",
            (identity,),
        ):
            value = dict(row)
            value["evidence"] = unpack(value["evidence"])
            result.append(value)
        return result

    def audit_gold(db, row, action, new_decision, new_status, evidence):
        db.execute(
            "INSERT INTO gold_audit(gold_id,action,actor,old_decision,new_decision,old_status,new_status,evidence,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                row["id"],
                action,
                actor(),
                row["decision"],
                new_decision,
                row["status"],
                new_status,
                encoded(evidence),
                utcnow(),
            ),
        )
        # The initial trusted source remains frozen in assets.data. Updates only append review events.
        return {
            "source_provenance": gold_source(db, row["id"]),
            "review_history": gold_history(db, row["id"]),
        }

    @app.get("/api/gold")
    def gold_list():
        developer()
        region = request.args.get("region", default_region)
        require(allowed_region(region), "forbidden", "没有该地区权限", 403)
        with closing(connect()) as db:
            result = []
            retired = retirement_index(db)
            for r in db.execute(
                "SELECT g.*,a.data FROM gold g JOIN assets a ON a.id=g.asset_id WHERE g.region=? ORDER BY g.id",
                (region,),
            ):
                item = unpack(r["data"])
                result.append(
                    {
                        "id": r["id"],
                        "region": r["region"],
                        "decision": r["decision"],
                        "status": r["status"],
                        "retired": r["asset_id"] in retired,
                        "retirement": retired.get(r["asset_id"]),
                        "provenance": public(
                            {
                                "source_provenance": item.get("provenance"),
                                "review_history": gold_history(db, r["id"]),
                            }
                        ),
                        "source_provenance": public(item.get("provenance")),
                        "review_history": public(gold_history(db, r["id"])),
                        "duration": item["duration"],
                        "audio_url": None if r["asset_id"] in retired else f"/api/gold/{r['id']}/audio",
                        "approved_by": r["approved_by"],
                        "approved_at": r["approved_at"],
                    }
                )
            return jsonify(items=result, total=len(result))

    @app.post("/api/gold/<identity>/approve")
    def gold_approve(identity):
        developer()
        data = body()
        with closing(connect()) as db, transaction(db):
            row = db.execute("SELECT * FROM gold WHERE id=?", (identity,)).fetchone()
            require(row, "not_found", "质检题不存在", 404)
            require(allowed_region(row["region"]), "forbidden", "没有该地区权限", 403)
            require(
                row["asset_id"] not in retirement_index(db),
                "asset_retired",
                "这条素材已撤下，不能重新批准质检资格",
                410,
            )
            truth = data.get("decision")
            provenance = data.get("provenance")
            p = profile_for(db, row["region"])
            require(
                truth in p["decision_options"][1:3]
                and isinstance(provenance, (dict, str))
                and bool(provenance),
                "invalid_truth",
                "请填写明确正负判断及核验依据",
            )
            require(len(encoded(provenance)) <= 10000, "invalid_truth", "核验依据过长")
            provenance = audit_gold(db, row, "approve", truth, "approved", provenance)
            db.execute(
                "UPDATE gold SET decision=?,status='approved',provenance=?,approved_by=?,approved_at=? WHERE id=?",
                (truth, encoded(provenance), session["reviewer"], utcnow(), identity),
            )
        return jsonify(
            approved=True,
            note="新任务使用当前答案；已发布题目答案快照保留，如当前答案改变，旧答案对应题目将从评分分母排除",
        )

    @app.post("/api/gold/<identity>/revoke")
    def gold_revoke(identity):
        developer()
        data = body()
        reason = data.get("reason")
        require(
            isinstance(reason, str) and 1 <= len(reason.strip()) <= 4000, "reason_required", "请填写撤回原因"
        )
        with closing(connect()) as db, transaction(db):
            row = db.execute("SELECT * FROM gold WHERE id=?", (identity,)).fetchone()
            require(row, "not_found", "质检题不存在", 404)
            require(allowed_region(row["region"]), "forbidden", "没有该地区权限", 403)
            provenance = audit_gold(db, row, "revoke", row["decision"], "revoked", {"reason": reason})
            db.execute(
                "UPDATE gold SET status='revoked',provenance=? WHERE id=?", (encoded(provenance), identity)
            )
        return jsonify(revoked=True, note="已有题目及答案快照保留；该题从评分分母中排除，新任务不再选用")

    @app.get("/api/legacy")
    def legacy():
        developer()
        region = request.args.get("region", default_region)
        require(allowed_region(region), "forbidden", "没有该地区权限", 403)
        page, limit = pagination()
        with closing(connect()) as db:
            row = db.execute("SELECT legacy_path FROM datasets WHERE region=?", (region,)).fetchone()
        if not row or not row[0] or not Path(row[0]).is_file():
            return jsonify(items=[], total=0)
        with closing(sqlite3.connect(f"file:{Path(row[0]).resolve()}?mode=ro", uri=True, timeout=20)) as old:
            old.row_factory = sqlite3.Row
            total = old.execute("SELECT count(*) FROM reviews").fetchone()[0]
            items = []
            for r in old.execute(
                "SELECT * FROM reviews ORDER BY updated_at DESC LIMIT ? OFFSET ?", (limit, (page - 1) * limit)
            ):
                value = dict(r)
                value["payload"] = unpack(value["payload"])
                value["history"] = [
                    {**dict(h), "payload": unpack(h["payload"])}
                    for h in old.execute(
                        "SELECT * FROM review_history WHERE item_id=? AND reviewer=? ORDER BY revision DESC",
                        (r["item_id"], r["reviewer"]),
                    )
                ]
                items.append(public(value))
        return jsonify(
            items=items,
            total=total,
            page=page,
            note="原评测库只读记录，不自动算作新任务完成，也不用于回填质检答案",
        )

    conversions = threading.BoundedSemaphore(4)

    def cached_audio(item, variant):
        require(variant in item["audio_variants"], "audio_not_found", "音频版本不存在", 404)
        desc = item["audio_variants"][variant]
        p = Path(desc["path"]).resolve(strict=True)
        if not p.is_file() or not any(p.is_relative_to(r) for r in roots):
            raise FileNotFoundError
        start, end = desc.get("start"), desc.get("end")
        expected = desc.get("duration", item["duration"])
        if (start is None) != (end is None):
            raise ValueError("Incomplete interval")
        if start is not None:
            if (
                any(type(v) not in (int, float) or not math.isfinite(v) for v in (start, end))
                or not 0 <= start < end
            ):
                raise ValueError("Invalid interval")
            expected = end - start
        if type(expected) not in (int, float) or not math.isfinite(expected) or not 0 < expected <= 60:
            raise ValueError("Invalid duration")

        def fingerprint():
            s = p.stat()
            return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns]

        before = fingerprint()
        expected_file_sha = desc.get("file_sha256")
        if expected_file_sha is not None:
            if not isinstance(expected_file_sha, str) or not HEX.fullmatch(expected_file_sha):
                raise ValueError("Invalid declared container hash")
            verification_key = digest([str(p), before, expected_file_sha])
            verification_dir = runtime / "verified_audio" / verification_key[:2]
            verification_dir.mkdir(parents=True, exist_ok=True)
            verified = verification_dir / (verification_key + ".ok")
            # Process-shared verification avoids repeatedly hashing a long source for adjacent crops.
            with (verification_dir / (verification_key + ".lock")).open("a") as verify_lock:
                fcntl.flock(verify_lock, fcntl.LOCK_EX)
                if not verified.is_file():
                    file_hash = hashlib.sha256()
                    with p.open("rb") as source:
                        for chunk in iter(lambda: source.read(4 * 1024 * 1024), b""):
                            file_hash.update(chunk)
                    if file_hash.hexdigest() != expected_file_sha or fingerprint() != before:
                        raise ValueError("Frozen audio container hash mismatch")
                    verified.write_text(expected_file_sha + "\n")
            if fingerprint() != before:
                raise ValueError("Audio changed after hash verification")
        key = digest(["wav24mono-v1", str(p), before, start, end, expected])
        cache = runtime / "wav_cache" / key[:2]
        cache.mkdir(parents=True, exist_ok=True)
        target = cache / (key + ".wav")
        if not target.is_file():
            if not conversions.acquire(timeout=30):
                raise TimeoutError
            try:
                with (cache / (key + ".lock")).open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    if not target.is_file():
                        temporary = cache / f"{key}.{os.getpid()}.{threading.get_ident()}.tmp"
                        cmd = [str(ffmpeg), "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1"]
                        if start is not None:
                            cmd += ["-ss", str(start)]
                        cmd += [
                            "-i",
                            str(p),
                            "-t",
                            str(expected),
                            "-map",
                            "0:a:0",
                            "-vn",
                            "-ac",
                            "1",
                            "-ar",
                            "24000",
                            "-c:a",
                            "pcm_s16le",
                            "-f",
                            "wav",
                            "-y",
                            str(temporary),
                        ]
                        try:
                            subprocess.run(cmd, check=True, capture_output=True, timeout=60)
                            with wave.open(str(temporary), "rb") as wav:
                                duration = wav.getnframes() / wav.getframerate()
                                if (
                                    wav.getnchannels() != 1
                                    or wav.getsampwidth() != 2
                                    or wav.getframerate() != 24000
                                    or abs(duration - expected) > 0.06
                                ):
                                    raise ValueError("Unexpected converted format")
                            if fingerprint() != before or Path(desc["path"]).resolve() != p:
                                raise ValueError("Audio changed during preparation")
                            temporary.replace(target)
                        finally:
                            temporary.unlink(missing_ok=True)
            finally:
                conversions.release()
        if expected_file_sha is None:
            raise ValueError("Missing immutable container hash; complete the asset manifest before playback")
        if fingerprint() != before:
            raise ValueError("Audio changed while preparing playback")
        return target, key

    def serve_audio(item, variant):
        if "emotion" in item:
            return emotion_audio.serve(item, variant, roots)
        try:
            p, key = cached_audio(item, variant)
        except FileNotFoundError:
            return jsonify(error="audio_not_found", message="音频暂不可用"), 404
        except (OSError, ValueError, TimeoutError, subprocess.SubprocessError, wave.Error) as exc:
            app.logger.warning("Audio preparation: %s", type(exc).__name__)
            return jsonify(error="audio_unavailable", message="音频准备失败，请稍后重试"), 503
        return send_file(
            p,
            mimetype="audio/wav",
            conditional=True,
            etag=False,
            download_name="listening-audio.wav",
            max_age=0,
        )

    @app.get("/api/tasks/<task_id>/items/<identity>/audio/<variant>")
    def item_audio(task_id, identity, variant):
        with closing(connect()) as db:
            task, row, item = load_item(db, task_id, identity)
        require(
            role() == "developer"
            or variant == "final"
            or task_id == emotion.COMPARISON
            and variant in ("A", "B"),
            "forbidden",
            "此音频版本仅对开发者开放",
            403,
        )
        return serve_audio(item, variant)

    @app.get("/api/tasks/<task_id>/items/<identity>/audit-audio/<variant>")
    def emotion_audit_audio(task_id, identity, variant):
        developer()
        with closing(connect()) as db:
            _, _, item = load_item(db, task_id, identity, developer_playback=True)
        return serve_audio(item, variant)

    @app.get("/api/gold/<identity>/audio")
    def gold_audio(identity):
        developer()
        with closing(connect()) as db:
            row = db.execute(
                "SELECT g.region,g.asset_id,a.data FROM gold g JOIN assets a ON a.id=g.asset_id WHERE g.id=?",
                (identity,),
            ).fetchone()
            require(row, "not_found", "质检题不存在", 404)
            require(allowed_region(row["region"]), "forbidden", "没有该地区权限", 403)
            require(
                row["asset_id"] not in retirement_index(db),
                "asset_retired",
                "这条素材已撤下，不能继续试听",
                410,
            )
            return serve_audio(unpack(row["data"]), "final")

    from core import projects, frames

    projects.install(
        app,
        runtime=runtime,
        code=CODE,
        connect=connect,
        transaction=transaction,
        access=access_context,
        role=role,
        actor=actor,
        body=body,
        require=require,
        now=utcnow,
    )
    frames.install(app, CODE, require)

    @app.get("/healthz")
    def health_check():
        with closing(connect()) as db:
            db.execute("SELECT id FROM tasks LIMIT 1").fetchone()
        return jsonify(status="ok", release=os.environ.get("WORKBENCH_RELEASE", "local"))

    from core.reviews import production as yield_review

    yield_review.install(
        app,
        yield_report_dir or yield_review.DEFAULT_REPORT,
        connect=connect,
        transaction=transaction,
        developer=developer,
        allowed_region=allowed_region,
        actor=actor,
        body=body,
        require=require,
        utcnow=utcnow,
    )
    app.extensions.update(workbench_runtime=str(runtime), connect=connect)
    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, default=DEFAULT_RUNTIME)
    parser.add_argument("--region", choices=REGIONS, default="tianjin")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--ffmpeg", type=Path, default=DEFAULT_FFMPEG)
    args = parser.parse_args()
    app = create_app(args.runtime, default_region=args.region, ffmpeg=args.ffmpeg)
    from waitress import serve

    print(f"Listening workbench {args.region} at {args.host}:{args.port}", flush=True)
    serve(app, host=args.host, port=args.port, threads=12, clear_untrusted_proxy_headers=False)


if __name__ == "__main__":
    main()
