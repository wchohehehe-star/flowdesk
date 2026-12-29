"""Sample-size labels for broker-branch pairs."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from tw_brokers import SAMPLE_MIN, pair_sample_status, sample_label, sample_wins


ROOT = Path(__file__).resolve().parents[1]


class SampleLabelTests(unittest.TestCase):
    def test_four_of_four(self):
        self.assertEqual(sample_wins(100.0, 4), 4)
        self.assertEqual(sample_label(100.0, 4), "100.0%（4 次中 4 次）")
        self.assertEqual(pair_sample_status(4), "觀察中（樣本太少）")

    def test_three_of_four(self):
        self.assertEqual(sample_wins(75.0, 4), 3)
        self.assertEqual(sample_label(75.0, 4), "75.0%（4 次中 3 次）")

    def test_twenty_samples_are_not_called_too_small(self):
        self.assertGreaterEqual(SAMPLE_MIN, 20)
        self.assertNotEqual(pair_sample_status(20), "觀察中（樣本太少）")
        self.assertEqual(pair_sample_status(19), "觀察中（樣本太少）")

    def test_current_pair_file_is_all_small_samples(self):
        book = json.loads((ROOT / "special_brokers.json").read_text(encoding="utf-8"))
        pairs = book.get("pairs") or []
        self.assertEqual(len(pairs), 22)
        for pair in pairs:
            n = pair["big_n3"]
            self.assertGreaterEqual(n, 4)
            self.assertLessEqual(n, 8)
            self.assertLess(n, SAMPLE_MIN)
            self.assertEqual(pair_sample_status(n), "觀察中（樣本太少）")
            wins = sample_wins(pair["big_exwin3"], n)
            self.assertGreaterEqual(wins, 0)
            self.assertLessEqual(wins, n)
            self.assertIn(f"{n} 次中 {wins} 次", sample_label(pair["big_exwin3"], n))


if __name__ == "__main__":
    unittest.main()
