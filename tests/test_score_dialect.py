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
