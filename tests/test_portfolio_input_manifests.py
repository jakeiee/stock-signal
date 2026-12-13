import hashlib
import json
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
LOCKED = ROOT / "data" / "manifests" / "portfolio_stage1"
CACHE = ROOT / "cache_data" / "portfolio_stage1"
PAIRS = {
    "fixed_income_2026-12-10.json": "fixed_income_2026-12-10/manifest.json",
    "execution_inputs_2026-12-10.json": "execution_inputs_2026-12-10/manifest.json",
    "bond_etf_candidates_2026-12-10.json": "bond_etf_candidates_2026-12-10/manifest.json",
}


class PortfolioInputManifestTests(unittest.TestCase):
    def test_locked_manifests_have_hashes_and_no_private_paths(self):
        for locked_name in PAIRS:
            path = LOCKED / locked_name
            data = json.loads(path.read_text(encoding="utf-8"))
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("/Users/", text)
            entries = data.get("files", data.get("sources", {}))
            hashes = [
                item.get("csv_sha256")
                for item in entries.values()
                if isinstance(item, dict) and item.get("csv_sha256")
            ]
            self.assertTrue(hashes)
            self.assertTrue(all(len(value) == 64 for value in hashes))

    def test_present_local_cache_matches_locked_manifest(self):
        for locked_name, cache_name in PAIRS.items():
            cached = CACHE / cache_name
            if not cached.exists():
                continue
            self.assertEqual(
                json.loads((LOCKED / locked_name).read_text(encoding="utf-8")),
                json.loads(cached.read_text(encoding="utf-8")),
            )
            data = json.loads(cached.read_text(encoding="utf-8"))
            entries = data.get("files", data.get("sources", {}))
            for filename, item in entries.items():
                if not isinstance(item, dict) or not item.get("csv_sha256"):
                    continue
                source = cached.parent / filename
                self.assertTrue(source.exists(), source)
                self.assertEqual(
                    hashlib.sha256(source.read_bytes()).hexdigest(),
                    item["csv_sha256"],
                    source,
                )


if __name__ == "__main__":
    unittest.main()
