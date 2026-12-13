import tempfile
import unittest
from pathlib import Path

from tools.safe_edit import EXCLUDED_SCAN_DIRS, ImpactAnalyzer


class ImpactAnalyzerTest(unittest.TestCase):
    def test_excludes_environment_and_generated_directories(self):
        self.assertTrue(
            {".venv", "cache_data", "downloads", "outputs"}.issubset(EXCLUDED_SCAN_DIRS)
        )

    def test_scan_resets_state_and_skips_excluded_directories(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "src").mkdir()
            (root / ".venv").mkdir()
            (root / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            (root / ".venv" / "dependency.py").write_text("VALUE = 2\n", encoding="utf-8")
            analyzer = ImpactAnalyzer(str(root))

            analyzer.scan_project()
            analyzer.scan_project()

            self.assertEqual([root / "src" / "app.py"], analyzer.python_files)


if __name__ == "__main__":
    unittest.main()
