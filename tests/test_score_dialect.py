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

    def test_key_requires_all_unique_local_questions_and_all_qc_types(self):
        sources = (
            [("GT", None)] * 18
            + [("XVEC", None)] * 38
            + [("ICL", None)] * 38
            + [("QC_MANDARIN_GT", "mandarin_low_authenticity_trap")] * 3
            + [
                ("QC_WRONG_WORDS", "wrong_words_trap"),
                ("QC_WRONG_WORDS", "late_session_wrong_words_trap"),
                ("QC_WRONG_SPEAKER_AND_WORDS", "wrong_speaker_and_words_trap"),
            ]
        )
        rows = [
            dict(
                question_index=n,
                question_id=f"m1_sh_q{n:03}",
                dialect="shanghai",
                hidden_source=source,
                is_qc=kind is not None,
                qc_type=kind,
            )
            for n, (source, kind) in enumerate(sources, 1)
        ]
        key = dict(
            schema_version="2.0",
            evaluation_format="unified_single_clip_5dim",
            total_questions=100,
            dialect="shanghai",
            answer_key=rows,
        )

        def validate():
            return score_dialect.validate_key(key, "shanghai")

        self.assertEqual(len(validate()), 100)
        for section, changes in (
            (key, dict(answer_key=rows[:-1])),
            (key, dict(answer_key=rows[:-1] + [rows[0]])),
            (key, dict(dialect="tianjin")),
            (rows[0], dict(dialect="tianjin")),
            (rows[0], dict(question_id="m1_tj_q001")),
            (rows[-1], dict(is_qc=False)),
            (rows[-1], dict(hidden_source="QC_WRONG_WORDS", qc_type="wrong_words_trap")),
        ):
            with (
                self.subTest(fields=list(changes)),
                patch.dict(section, changes),
                self.assertRaises(ValueError),
            ):
                validate()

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
