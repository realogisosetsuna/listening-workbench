"""Import immutable, audio-bound ASR supplements without changing frozen assets."""

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path


def import_supplements(db, path):
    path = Path(path)
    if not path.exists():
        return 0
    data = json.loads(path.read_text())
    if data.get("version") != 1 or not isinstance(data.get("items"), list):
        raise ValueError("Invalid transcript supplement format")
    seen = set()
    added = 0
    for item in data["items"]:
        identity = item["asset_id"]
        if identity in seen:
            raise ValueError("Duplicate transcript supplement")
        seen.add(identity)
        asset = db.execute("SELECT pcm_sha,data FROM assets WHERE id=?", (identity,)).fetchone()
        if not asset or asset["pcm_sha"] != item["pcm_sha"]:
            raise ValueError("Transcript supplement audio identity mismatch")
        texts, provenance = item["texts"], item["provenance"]
        if set(texts) != {"firered", "qwen", "final"} or any(
            not isinstance(v, str) or not v.strip() for v in texts.values()
        ):
            raise ValueError("All three ASR texts are required")
        if (
            provenance.get("reference_text_used") is not False
            or provenance.get("method") != "dual_asr_audio_only"
        ):
            raise ValueError("Supplement must originate from audio-only ASR")
        raw = json.loads(asset["data"])
        audio = raw["audio_variants"]["final"]
        expected = provenance["file_sha256"]
        if (
            audio.get("file_sha256") != expected
            or hashlib.sha256(Path(audio["path"]).read_bytes()).hexdigest() != expected
        ):
            raise ValueError("Supplement source audio file changed")
        for key, text in texts.items():
            old = (raw.get("texts") or {}).get(key)
            if old and old != text:
                raise ValueError("Supplement cannot replace existing ASR")
        encoded = lambda value: json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
        values = (item["pcm_sha"], encoded(texts), encoded(provenance))
        existing = db.execute(
            "SELECT pcm_sha,texts,provenance FROM asset_transcripts WHERE asset_id=?", (identity,)
        ).fetchone()
        if existing:
            if tuple(existing) != values:
                raise ValueError("An installed transcript supplement is immutable")
            continue
        db.execute(
            "INSERT INTO asset_transcripts VALUES(?,?,?,?,?)",
            (identity, *values, datetime.now(timezone.utc).isoformat()),
        )
        added += 1
    return added
