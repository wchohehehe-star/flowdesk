"""Published board snapshots must be validated, dated, and never downgraded."""

from __future__ import annotations

import json
import unittest

from board_snapshot import better_snapshot, parse_snapshot_bytes, prepare_snapshot_board, validate_snapshot


def _board(**overrides):
    payload = {
        "schema": 1,
        "status": "ready",
        "quote_date": "2026-12-29",
        "quote_time": "收盤",
        "generated_at": "2026-12-29 18:10:00",
        "rankings_valid": True,
        "has_institutions": True,
        "institutions_listed": True,
        "institutions_otc": True,
        "coverage": {"received": 1988, "requested": 1999, "trustworthy": True},
        "sectors": [{"name": "半導體", "inst_value": 100, "share_delta": 1.2, "change_pct": 0.8}],
        "notes": [],
    }
    payload.update(overrides)
    return payload


class SnapshotValidationTests(unittest.TestCase):
    def test_valid_snapshot_is_accepted(self):
        ok, reason = validate_snapshot(_board())
        self.assertTrue(ok, reason)

    def test_partial_institutions_cannot_look_complete(self):
        ok, reason = validate_snapshot(_board(has_institutions=True, institutions_listed=False))
        self.assertFalse(ok)
        self.assertIn("法人", reason)

    def test_untrustworthy_coverage_is_rejected(self):
        ok, _reason = validate_snapshot(_board(coverage={"received": 100, "trustworthy": False}))
        self.assertFalse(ok)

    def test_oversized_or_invalid_json_is_rejected(self):
        payload, reason = parse_snapshot_bytes(b"not-json")
        self.assertIsNone(payload)
        self.assertTrue(reason)
        payload, reason = parse_snapshot_bytes(b"{" + b"a" * (8 * 1024 * 1024) + b"}")
        self.assertIsNone(payload)
        self.assertIn("太大", reason)

    def test_worse_same_date_snapshot_is_rejected(self):
        current = _board()
        worse = _board(coverage={"received": 1900, "requested": 1999, "trustworthy": True}, generated_at="2026-12-29 18:40:00")
        chosen = better_snapshot(current, worse)
        self.assertEqual(chosen["coverage"]["received"], 1988)
        incomplete = _board(has_institutions=False, institutions_listed=False, sectors=[{"name": "半導體", "inst_value": None}])
        chosen = better_snapshot(current, incomplete)
        self.assertTrue(chosen["has_institutions"])

    def test_equal_quality_prefers_newer_generated_at(self):
        current = _board(generated_at="2026-12-29 18:10:00")
        newer = _board(generated_at="2026-12-29 20:50:00")
        chosen = better_snapshot(current, newer)
        self.assertEqual(chosen["generated_at"], "2026-12-29 20:50:00")

    def test_official_otc_ranks_above_mis_fallback(self):
        mis = _board(coverage={"received": 1988, "requested": 1999, "trustworthy": True, "otc_source": "mis_fallback"})
        official = _board(
            generated_at="2026-12-29 18:40:00",
            coverage={"received": 1988, "requested": 1999, "trustworthy": True, "otc_source": "official_close"},
        )
        chosen = better_snapshot(mis, official)
        self.assertEqual(chosen["coverage"]["otc_source"], "official_close")
        fuller_mis = _board(coverage={"received": 1991, "requested": 1999, "trustworthy": True, "otc_source": "mis_fallback"})
        fewer_official = _board(
            generated_at="2026-12-29 20:10:00",
            coverage={"received": 1964, "requested": 2002, "trustworthy": True, "otc_source": "official_close"},
        )
        chosen = better_snapshot(fuller_mis, fewer_official)
        self.assertEqual(chosen["coverage"]["otc_source"], "official_close")

    def test_newer_date_can_replace_older_snapshot(self):
        current = _board()
        newer = _board(quote_date="2026-12-30", generated_at="2026-12-30 18:10:00")
        chosen = better_snapshot(current, newer)
        self.assertEqual(chosen["quote_date"], "2026-12-30")

    def test_old_or_intraday_snapshot_is_labelled_and_not_live(self):
        stale = prepare_snapshot_board(_board(quote_date="2026-12-28"), "2026-12-29", False)
        self.assertFalse(stale["live"])
        self.assertTrue(stale["snapshot_stale"])
        self.assertTrue(any("不是今天的盤" in note for note in stale["notes"]))
        self.assertTrue(any("2026-12-28" in note and "18:10:00" in note for note in stale["notes"]))
        intraday = prepare_snapshot_board(_board(), "2026-12-29", True)
        self.assertFalse(intraday["live"])
        self.assertTrue(any("不是即時行情" in note for note in intraday["notes"]))

    def test_missing_snapshot_falls_back(self):
        payload, reason = parse_snapshot_bytes(json.dumps({"schema": 1}).encode())
        self.assertIsNone(payload)
        self.assertTrue(reason)


if __name__ == "__main__":
    unittest.main()
