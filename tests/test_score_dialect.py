"""The private scoring program is never fetched, imported or executed by CI."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import score_dialect


class ScoringGuardTests(unittest.TestCase):
    def test_changed_script_never_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts").mkdir()
            (root / "scripts/score_responses_reference.py").write_text(
                "from pathlib import Path\nPath('test-marker').touch()\n"
            )
            with patch("subprocess.run") as run:
                with self.assertRaises(ValueError):
                    score_dialect.score(root, root / "responses", root / "report.json")
                run.assert_not_called()
            self.assertFalse((root / "report.json").exists())

    def test_unified_report_requires_matching_raters_and_four_complete_tables(self):
        def counts(n):
            return {"n_matched_pairs": n}

        tables = dict(
            valid_raters_count=1,
            table2_paired_icl_vs_xvec_38pairs=dict(
                overall=counts(38),
                mandarin_text=counts(18),
                dialect_text=counts(20),
                native_ref=counts(30),
                mandarin_ref=counts(8),
            ),
            table3_same_speaker_same_sentence_triplets_8groups={"n_matched_triplets": 8},
        )
        for key in ("table1_overall_5dim", "table4_defect_tag_attribution"):
            tables[key] = {k: {"n_ratings": n} for k, n in (("GT", 18), ("ICL", 38), ("XVEC", 38))}
        report = dict(
            schema_version="2.0",
            evaluation_format="unified_single_clip_5dim",
            total_submissions_found=2,
            valid_submissions_after_qc=1,
            rejected_submissions_after_qc=1,
            qc_audit_log=[
                dict(submission_id=name, dialect="shanghai", passed_qc=accepted)
                for name, accepted in (("a", True), ("b", False))
            ],
            dialects={"shanghai": tables},
        )

        def validate():
            score_dialect.validate_report(report, {"shanghai"}, {"a": "shanghai", "b": "shanghai"})

        validate()
        for section, key, invalid in (
            (report, "schema_version", "1.0"),
            (report["qc_audit_log"][1], "submission_id", "a"),
            (tables["table1_overall_5dim"]["GT"], "n_ratings", 13),
            (tables["table2_paired_icl_vs_xvec_38pairs"]["overall"], "n_matched_pairs", 37),
            (tables["table2_paired_icl_vs_xvec_38pairs"]["native_ref"], "n_matched_pairs", 0),
            (tables["table3_same_speaker_same_sentence_triplets_8groups"], "n_matched_triplets", 7),
            (tables["table4_defect_tag_attribution"]["ICL"], "n_ratings", 39),
        ):
            with self.subTest(field=key), patch.dict(section, {key: invalid}), self.assertRaises(ValueError):
                validate()
