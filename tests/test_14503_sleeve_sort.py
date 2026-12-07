"""1.45.3 — sleeve-fill coach + sortable table helpers."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "Src"))

import auto_cycle as ac  # noqa: E402


class TestSleeveUnderfill(unittest.TestCase):
    def test_underfill_when_two_cleared_and_leftover_bp(self):
        note = ac.sleeve_underfill_note(
            "Robinhood",
            cleared_n=3,
            buys_done=1,
            used_dollars=8.0,
            bp_start=40.0,
            min_trade_dollars=5.0,
        )
        self.assertIsNotNone(note)
        self.assertIn("Sleeve underfilled", note)
        self.assertIn("3 names cleared", note)
        self.assertIn("$8 of $40", note)

    def test_no_note_when_bp_mostly_used(self):
        note = ac.sleeve_underfill_note(
            "Robinhood",
            cleared_n=3,
            buys_done=1,
            used_dollars=38.0,
            bp_start=40.0,
            min_trade_dollars=5.0,
        )
        self.assertIsNone(note)

    def test_no_note_when_fewer_than_two_cleared(self):
        note = ac.sleeve_underfill_note(
            "Coinbase",
            cleared_n=1,
            buys_done=0,
            used_dollars=0.0,
            bp_start=50.0,
        )
        self.assertIsNone(note)

    def test_zero_buys_with_free_bp(self):
        note = ac.sleeve_underfill_note(
            "E*TRADE",
            cleared_n=2,
            buys_done=0,
            used_dollars=0.0,
            bp_start=96.0,
            min_trade_dollars=5.0,
        )
        self.assertIsNotNone(note)
        chip, tip = ac.sleeve_underfill_chip(note)
        self.assertTrue(chip.startswith("Sleeve:"))
        self.assertIn("rails unchanged", tip.lower())


class TestSortableTableHelpers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt5.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def test_numeric_currency_sort_order(self):
        from gui import SortableTableItem, _parse_sort_number, table_item

        self.assertEqual(_parse_sort_number("$1,234.50"), 1234.50)
        self.assertEqual(_parse_sort_number("+12.5%"), 12.5)
        self.assertEqual(_parse_sort_number("45m"), 45.0)
        self.assertEqual(_parse_sort_number("1.5h"), 90.0)

        a = table_item("$99.00", sort_key=99.0)
        b = table_item("$1,200.00", sort_key=1200.0)
        self.assertTrue(a < b)
        self.assertFalse(b < a)

        t1 = SortableTableItem("BTC")
        t2 = SortableTableItem("ETH")
        self.assertTrue(t1 < t2)


if __name__ == "__main__":
    unittest.main()
