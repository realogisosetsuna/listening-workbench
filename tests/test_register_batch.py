"""Registration contract tests use temporary datasets only."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import wave
from scripts.register_batch import CODE, register, LANGUAGE_MIX


class ToolPathsTest(unittest.TestCase):
    def test_import_commands_from_outside_the_checkout(self):
        root = Path(__file__).resolve().parents[1]

        self.assertEqual(CODE, root)
        with tempfile.TemporaryDirectory() as other:
            for name in ("register_batch.py", "import_emotion.py"):
                with self.subTest(name=name):
                    subprocess.run(
                        [sys.executable, "-I", str(root / "scripts" / name), "--help"],
                        cwd=other,
                        check=True,
                        capture_output=True,
                        timeout=15,
                    )


class RegisterBatchTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.profile = {
            "id": "tianjin",
            "target_label": "天津话",
            "negative_label": "非天津话",
            "decision_options": ["", "天津话", "非天津话", "不确定"],
            "accent_options": ["", "天津口音"],
            "language_mix_options": LANGUAGE_MIX,
        }
        self.audio = self.root / "sample.wav"
        with wave.open(str(self.audio), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\x00\x01" * 16000)
        self.original = self.root / "original.jsonl"
        self.original.write_text("original batch unchanged\n")
        self.oldmeta = self.root / "oldmeta.json"
        self.oldmeta.write_text(json.dumps({"release_id": "old-release"}))
        self.db = self.root / "workbench.sqlite3"
        self.db.write_bytes(b"not-a-db-marker-preserve")
        self.config = {
            "datasets": [
                {
                    "region": "tianjin",
                    "profile": self.profile,
                    "catalog_path": str(self.original),
                    "meta_path": str(self.oldmeta),
                    "legacy_db_path": "/old/legacy.sqlite3",
                }
            ]
        }
        (self.root / "datasets.json").write_text(json.dumps(self.config))
        self.item = {
            "id": "clip01",
            "duration": 1.0,
            "audio_sha256": "1" * 64,
            "audio_variants": {
                "final": {
                    "path": str(self.audio),
                    "duration": 1.0,
                    "file_sha256": hashlib.sha256(self.audio.read_bytes()).hexdigest(),
                    "pcm_sha256": "1" * 64,
                }
            },
        }
        self.catalog = self.root / "incoming.jsonl"
        self.meta = self.root / "incoming-meta.json"
        self.input([self.item])

    def tearDown(self):
        self.temp.cleanup()

    def input(self, items, profile=None, release="new-release"):
        self.catalog.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in items))
        self.meta.write_text(
            json.dumps(
                {
                    "release_id": release,
                    "profile": profile or self.profile,
                    "total": len(items),
                    "catalog_sha256": hashlib.sha256(self.catalog.read_bytes()).hexdigest(),
                }
            )
        )

    def run_registration(self):
        return register("tianjin", self.catalog, self.meta, self.root)

    def test_register_preserves_originals_database_legacy_and_backups_config(self):
        before = [p.read_bytes() for p in (self.original, self.catalog, self.meta, self.db)]
        result = self.run_registration()
        self.assertTrue(result["server_restart_required"])
        after = [p.read_bytes() for p in (self.original, self.catalog, self.meta, self.db)]
        self.assertEqual(before, after)
        cfg = json.loads((self.root / "datasets.json").read_text())["datasets"][0]
        self.assertEqual(cfg["legacy_db_path"], "/old/legacy.sqlite3")
        imported = json.loads(Path(cfg["catalog_path"]).read_text())
        self.assertEqual(imported["scene"], "场景待核验")
        backup = json.loads(Path(result["config_backup"]).read_text())
        self.assertEqual(backup, self.config)
        self.assertFalse(result["existing_tasks_modified"])

    def test_repeat_exact_inputs_is_idempotent_and_does_not_backup_again(self):
        self.run_registration()
        result = self.run_registration()
        self.assertTrue(result["already_current"])
        self.assertFalse(result["server_restart_required"])
        self.assertEqual(len(list((self.root / "config_backups").glob("*.json"))), 1)

    def test_same_release_changed_assets_rejected_without_pointer_change(self):
        self.run_registration()
        before = (self.root / "datasets.json").read_bytes()
        self.input([{**self.item, "id": "different"}])
        with self.assertRaisesRegex(ValueError, "already archived"):
            self.run_registration()
        self.assertEqual((self.root / "datasets.json").read_bytes(), before)

    def test_duplicate_ids_rejected_before_switch(self):
        self.input([self.item, self.item])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.run_registration()
        self.assertEqual(json.loads((self.root / "datasets.json").read_text()), self.config)

    def test_cross_region_target_rejected(self):
        p = {**self.profile, "id": "shanghai", "target_label": "上海话"}
        self.input([self.item], profile=p)
        with self.assertRaisesRegex(ValueError, "Profile"):
            self.run_registration()

    def test_declared_hash_mismatch_and_unbounded_variant_rejected(self):
        m = json.loads(self.meta.read_text())
        m["catalog_sha256"] = "0" * 64
        self.meta.write_text(json.dumps(m))
        with self.assertRaisesRegex(ValueError, "catalog_sha256"):
            self.run_registration()
        bad = {
            **self.item,
            "audio_variants": {"final": {**self.item["audio_variants"]["final"], "duration": 120}},
        }
        self.input([bad])
        with self.assertRaisesRegex(ValueError, "variant duration"):
            self.run_registration()


if __name__ == "__main__":
    unittest.main()
