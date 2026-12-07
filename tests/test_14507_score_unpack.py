"""1.45.7 — score result 5- and 6-tuple unpack."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "Src"))

import auto_cycle as ac  # noqa: E402


class TestScoreUnpack(unittest.TestCase):
    def test_five_tuple(self):
        row, px, act, atype, err, tick = ac.unpack_score_result(
            (1, 2.5, "BUY", "cryptocurrency", None)
        )
        self.assertEqual(row, 1)
        self.assertEqual(px, 2.5)
        self.assertEqual(act, "BUY")
        self.assertIsNone(tick)

    def test_six_tuple(self):
        row, px, act, atype, err, tick = ac.unpack_score_result(
            (3, 46942.0, "DO NOT BUY", "cryptocurrency", None, "XRP")
        )
        self.assertEqual(row, 3)
        self.assertEqual(tick, "XRP")
        self.assertEqual(px, 46942.0)

    def test_count_buy_signals_six_tuple(self):
        n = ac.count_buy_signals(
            [
                (0, 1.0, "BUY", "cryptocurrency", None, "ETH"),
                (1, 2.0, "DO NOT BUY (regime)", "cryptocurrency", None, "BTC"),
            ]
        )
        self.assertEqual(n, 1)


if __name__ == "__main__":
    unittest.main()
