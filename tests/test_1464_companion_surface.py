"""Companion surfaces paint the decision kit and still have no order ticket."""
import os
import sys
import unittest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "Src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import monitor  # noqa: E402


class TestCompanionSurface(unittest.TestCase):
    def test_holdings_keep_action_and_cap(self):
        rows = monitor.compact_holdings(
            [
                {"ticker": "bbd", "broker": "Robinhood", "shares": 6, "cost": 4.2},
                {"ticker": "SHIB-USD", "broker": "Coinbase", "shares": 0.01, "cost": 0},
                {"ticker": "", "broker": "E*TRADE", "shares": 1},
            ],
            actions={("Robinhood", "BBD"): "HOLD", "SHIB": "HOLD"},
            limit=2,
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["ticker"], "BBD")
        self.assertEqual(rows[0]["action"], "HOLD")
        self.assertEqual(rows[0]["shares"], 6)
        self.assertAlmostEqual(rows[0]["cost"], 4.2)
        self.assertEqual(rows[1]["ticker"], "SHIB")
        self.assertEqual(rows[1]["cost"], 0)
        self.assertEqual(rows[1]["action"], "HOLD")

    def test_page_paints_decision_kit_without_orders(self):
        page = monitor.HTML_PAGE
        for marker in (
            'id="holdings"',
            'id="radar"',
            'id="capital"',
            'id="overnight"',
            'id="advisor"',
            'id="exit_blocked"',
            'id="signal_alert"',
            'data-act="approve"',
            'data-act="reject"',
            'data-act="arm"',
            'data-act="eod"',
            "/api/advisor/approve",
            "/api/auto",
            "/api/halt",
        ):
            self.assertIn(marker, page, marker)
        lowered = page.lower()
        for banned in ("/api/buy", "/api/sell", "/api/order", "place_order"):
            self.assertNotIn(banned, lowered, banned)
        for path in monitor._CONTROL_POST_PATHS:
            self.assertNotIn("order", path)
            self.assertNotIn("buy", path)
            self.assertNotIn("sell", path)


if __name__ == "__main__":
    unittest.main()
