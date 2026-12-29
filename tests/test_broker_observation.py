"""Broker observation responses must not expose win-rate metrics."""

from __future__ import annotations

import unittest

from tw_brokers import latest_large_buy, public_broker_monitor, public_broker_report, public_broker_scan


class BrokerObservationTests(unittest.TestCase):
    def test_report_drops_win_rates_and_sorts_by_date_then_count(self):
        payload = public_broker_report({
            "code": "2330",
            "name": "台積電",
            "generated_at": "2026-12-29 20:00:00",
            "last_date": "2026/12/29",
            "brokers": [
                {"name": "甲", "last_big_date": "2026/12/20", "last_big_net": 40, "recent_5d": 10, "big_n3": 4, "big_exwin3": 100, "yearly20": [{"win": 80}]},
                {"name": "乙", "last_big_date": "2026/12/28", "last_big_net": 55, "recent_5d": 30, "big_n3": 2, "buy_exwin20": 90, "cont_given3": 70},
                {"name": "丙", "last_big_date": "2026/12/28", "last_big_net": 80, "recent_5d": 12, "big_n3": 8, "big_exwavg3": 3.2},
            ],
        })
        self.assertEqual([row["broker"] for row in payload["brokers"]], ["丙", "乙", "甲"])
        blob = str(payload)
        for word in ("big_exwin3", "buy_exwin20", "yearly20", "cont_given3", "勝率"):
            self.assertNotIn(word, blob)
        self.assertEqual(payload["brokers"][0]["observations"], 8)

    def test_scan_and_monitor_keep_observation_fields_only(self):
        scan = public_broker_scan({
            "generated_at": "2026-12-29 20:00:00",
            "scanned": 2,
            "picks": [{"code": "2330", "name": "台積電", "broker": "甲", "last_big_date": "2026/12/28", "recent_5d": 20, "big_n3": 5, "big_exwin3": 88}],
        })
        monitor = public_broker_monitor({
            "generated_at": "2026-12-29 20:00:00",
            "list_updated_at": "2026-12-22",
            "scanned_stocks": 10,
            "total_pairs": 1,
            "pairs": [{
                "code": "5515",
                "name": "建國",
                "broker": "元大",
                "last_buy_date": "2026/12/16",
                "last_big_date": "2026/12/10",
                "last_big_net": 120,
                "recent_1d": 40,
                "recent_5d": 15,
                "big_n3": 4,
                "big_exwin3": 100,
                "specificity": 50,
            }],
        })
        self.assertNotIn("big_exwin3", str(scan))
        self.assertNotIn("specificity", str(monitor))
        self.assertEqual(monitor["pairs"][0]["observations"], 4)
        self.assertEqual(monitor["pairs"][0]["last_big_date"], "2026/12/10")
        self.assertEqual(monitor["pairs"][0]["day_net"], 120)
        self.assertEqual(monitor["pairs"][0]["recent_5d"], 15)
        self.assertNotEqual(monitor["pairs"][0]["last_big_date"], "2026/12/16")

    def test_large_buy_date_and_shares_come_from_the_same_fresh_row(self):
        rows = [
            {"date": "2026/12/21", "net": 8},
            {"date": "2026/12/18", "net": 90},
            {"date": "2026/12/16", "net": 40},
        ]
        date, net = latest_large_buy(rows, 50)
        self.assertEqual(date, "2026/12/18")
        self.assertEqual(net, 90)
        missing_date, missing_net = latest_large_buy(rows, 200)
        self.assertEqual(missing_date, "")
        self.assertIsNone(missing_net)

    def test_public_row_does_not_fall_back_to_other_dates_or_nets(self):
        monitor = public_broker_monitor({
            "pairs": [{
                "code": "5515",
                "name": "建國",
                "broker": "元大",
                "last_buy_date": "2026/12/16",
                "signal_date": "2026/12/15",
                "last_date": "2026/12/21",
                "recent_1d": 40,
                "big_n3": 4,
            }],
        })
        row = monitor["pairs"][0]
        self.assertEqual(row["last_big_date"], "")
        self.assertIsNone(row["day_net"])
        self.assertIsNone(row["recent_5d"])


if __name__ == "__main__":
    unittest.main()
