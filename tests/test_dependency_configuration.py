import unittest
from pathlib import Path


REQUIREMENTS = Path(__file__).parents[1] / "requirements" / "runtime.txt"
EXPECTED = {
    "akshare": "1.18.64",
    "baostock": "0.8.9",
    "beautifulsoup4": "4.15.0",
    "dashscope": "1.25.17",
    "lxml": "6.1.1",
    "matplotlib": "3.9.4",
    "numpy": "2.5.1",
    "pandas": "3.0.3",
    "pypdf": "6.19.0",
    "python-dotenv": "1.2.1",
    "requests": "2.34.2",
    "scipy": "1.18.0",
    "tushare": "1.4.25",
    "xalpha": "0.12.4",
}


class DependencyConfigurationTest(unittest.TestCase):
    def test_runtime_dependencies_are_exactly_pinned(self):
        lines = [
            line.strip()
            for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        actual = dict(line.split("==", 1) for line in lines)

        self.assertEqual(actual, EXPECTED)
        self.assertEqual(len(lines), len(set(lines)))


if __name__ == "__main__":
    unittest.main()
