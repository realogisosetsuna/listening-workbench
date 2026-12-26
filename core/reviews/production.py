"""Developer-only inspection of published regional production diagnostics."""

import json
import os
from contextlib import closing
from pathlib import Path
import re
import threading

from flask import jsonify, request, send_file

DEFAULT_REPORT = Path(
    os.environ.get("WORKBENCH_YIELD_REPORT", Path(os.environ.get("WORKBENCH_RUNTIME", "runtime")) / "reports")
)
SAMPLE = re.compile(r"(tianjin|shanghai|chuanyu)-[0-9]{2}")
WORKBENCH_REGION = {
    "tianjin": "tianjin",
    "shanghai": "shanghai",
    "chuanyu": "southwest",
}


def install(
    app,
    report_dir,
    *,
    connect,
    transaction,
    developer,
    allowed_region,
    actor,
    body,
    require,
    utcnow,
):
    report = Path(report_dir)
    cached = {}
    lock = threading.Lock()

    def authorize():
        developer()
        require(
            all(allowed_region(region) for region in WORKBENCH_REGION.values()),
            "forbidden",
            "此报告需要三个地区的开发者权限",
            403,
        )

    def publication():
        path = report / "data.json"
        try:
            with lock, path.open("rb") as source:
                # Opening first keeps the manifest and its allowlist in the same published generation.
                info = os.fstat(source.fileno())
                version = (
                    info.st_dev,
                    info.st_ino,
                    info.st_mtime_ns,
                    info.st_ctime_ns,
                    info.st_size,
                )
                if version != cached.get("version"):
                    document = json.load(source)
                    samples, audio = set(), set()
                    if not isinstance(document, dict) or not isinstance(document.get("samples"), list):
                        raise ValueError("Invalid published samples")
                    for sample in document["samples"]:
                        key = sample["id"]
                        if not isinstance(key, str) or not SAMPLE.fullmatch(key) or key in samples:
                            raise ValueError("Invalid published sample identity")
                        raw, model = sample["raw"], sample.get("audition")
                        if raw != key + "-source.wav" or model not in (
                            None,
                            key + "-model.wav",
                        ):
                            raise ValueError("Invalid published audio name")
                        samples.add(key)
                        audio.add(raw)
                        if model is not None:
                            audio.add(model)
                    cached.update(version=version, data=document, samples=samples, audio=audio)
                return cached["data"], cached["samples"], cached["audio"]
        except (OSError, ValueError, KeyError, TypeError):
            require(False, "yield_report_unavailable", "当前报告暂不可用", 503)

    @app.get("/api/yield-review/data")
    def yield_review_data():
        authorize()
        data, _, _ = publication()
        return jsonify(data)

    @app.get("/api/yield-review/audio/<name>")
    def yield_review_audio(name):
        authorize()
        _, _, allowed = publication()
        require(name in allowed, "audio_not_found", "音频未列入报告", 404)
        try:
            folder = (report / "audio").resolve(strict=True)
            path = (folder / name).resolve(strict=True)
            require(
                path.parent == folder and path.is_file(),
                "audio_not_found",
                "音频暂不可用",
                404,
            )
            return send_file(path, mimetype="audio/wav", conditional=True, max_age=0)
        except (FileNotFoundError, NotADirectoryError):
            require(False, "audio_not_found", "音频暂不可用", 404)

    @app.route("/api/yield-review/reviews", methods=["GET", "PUT"])
    def yield_review_reviews():
        authorize()
        _, samples, _ = publication()
        who = actor()
        if request.method == "GET":
            with closing(connect()) as db:
                rows = db.execute(
                    """SELECT sample_id,decision,note,revision,updated_at
                                  FROM yield_reviews WHERE actor=? ORDER BY sample_id""",
                    (who,),
                )
                return jsonify(reviews={r["sample_id"]: dict(r) for r in rows if r["sample_id"] in samples})
        data = body()
        require(
            set(data) == {"sample_id", "base_revision", "decision", "note"},
            "invalid_review",
            "请提交样本、原版本、判断和备注",
        )
        key, rev, decision, note = (data[name] for name in ("sample_id", "base_revision", "decision", "note"))
        require(
            isinstance(key, str) and key in samples,
            "invalid_sample",
            "样本未列入报告",
            404,
        )
        require(type(rev) is int and rev >= 0, "invalid_revision", "版本号无效")
        require(
            isinstance(decision, str) and decision in ("", "agree", "disagree", "unsure"),
            "invalid_decision",
            "请选择有效判断",
        )
        require(
            isinstance(note, str) and len(note) <= 4000,
            "invalid_note",
            "备注最多4000字",
        )
        with closing(connect()) as db, transaction(db):
            prior = db.execute(
                "SELECT revision,decision,note,updated_at FROM yield_reviews WHERE actor=? AND sample_id=?",
                (who, key),
            ).fetchone()
            current = prior["revision"] if prior else 0
            if (
                prior
                and rev in (current, current - 1)
                and (decision, note) == (prior["decision"], prior["note"])
            ):
                return jsonify(sample_id=key, **dict(prior))
            require(
                rev == current,
                "revision_conflict",
                "该样本的反馈已变更，请重新读取",
                409,
            )
            timestamp = utcnow()
            db.execute(
                """INSERT INTO yield_reviews(actor,sample_id,revision,decision,note,updated_at) VALUES(?,?,?,?,?,?)
                       ON CONFLICT(actor,sample_id) DO UPDATE SET revision=excluded.revision,
                       decision=excluded.decision,note=excluded.note,updated_at=excluded.updated_at""",
                (who, key, current + 1, decision, note, timestamp),
            )
            return jsonify(
                sample_id=key,
                revision=current + 1,
                decision=decision,
                note=note,
                updated_at=timestamp,
            )
