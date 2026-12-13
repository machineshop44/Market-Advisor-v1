"""1.44.0 — agreed Plex audit items in one ship."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "Src"))

import market_calendar as mc  # noqa: E402
import pdt_guard as pdt  # noqa: E402
import scoring  # noqa: E402
import journal  # noqa: E402
import activity_log_util as alu  # noqa: E402
import auto_cycle  # noqa: E402


class TestPdtCountRetired(unittest.TestCase):
    def setUp(self):
        pdt._loaded = False
        pdt._buys = {}
        pdt._day_trades = []
        pdt._rebuy_until = {}
        pdt._unsettled = []

    def test_count_gates_off_by_default(self):
        self.assertFalse(pdt.count_gates_enabled({}))
        self.assertFalse(pdt.pdt_applies(65.0, {}))
        ok, _ = pdt.may_complete_day_trade("Robinhood", "F", equity=65.0, settings={})
        self.assertTrue(ok)

    def test_count_gates_opt_in(self):
        s = {"pdt_guard_enabled": True, "pdt_max_day_trades": 3}
        self.assertTrue(pdt.count_gates_enabled(s))
        self.assertTrue(pdt.pdt_applies(65.0, s))

    def test_unsettled_cash_trusts_broker_bp(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(pdt, "_state_path", return_value=os.path.join(td, "pdt.json")):
                pdt._loaded = False
                pdt.record_unsettled_sale("Robinhood", dollars=40.0, is_crypto=False)
                self.assertGreater(pdt.unsettled_dollars("Robinhood"), 0)
                # Broker BP already settled — ledger is visibility only (no double-subtract).
                ok, _ = pdt.may_buy_with_settled_cash(
                    "Robinhood",
                    30.0,
                    buying_power=50.0,
                    equity=65.0,
                    settings={"cash_settlement_guard": True},
                )
                self.assertTrue(ok)
                ok2, why2 = pdt.may_buy_with_settled_cash(
                    "Robinhood",
                    60.0,
                    buying_power=50.0,
                    equity=65.0,
                    settings={"cash_settlement_guard": True},
                )
                self.assertFalse(ok2)
                self.assertIn("settled cash", why2.lower())


class TestCoinbaseTaker(unittest.TestCase):
    def test_us_intro_taker_090(self):
        self.assertAlmostEqual(scoring._FEE_ONE_WAY_PCT["COINBASE"], 0.0090, places=4)
        self.assertAlmostEqual(
            scoring.estimate_round_trip_fee_pct("COINBASE", "ETH", "cryptocurrency"),
            0.018,
            places=4,
        )


class TestStaleOpenBlock(unittest.TestCase):
    def test_blocks_first_30m_rth(self):
        now = datetime(2026, 12, 7, 9, 45, 0)  # Monday
        with mock.patch("market_calendar.is_equity_session_day", return_value=True):
            self.assertTrue(scoring.equity_stale_open_block(is_crypto=False, now=now))
            self.assertFalse(scoring.equity_stale_open_block(is_crypto=True, now=now))
        later = datetime(2026, 12, 7, 10, 15, 0)
        with mock.patch("market_calendar.is_equity_session_day", return_value=True):
            self.assertFalse(scoring.equity_stale_open_block(is_crypto=False, now=later))


class TestEventWindows(unittest.TestCase):
    def test_fomc_dec9(self):
        now = datetime(2026, 12, 9, 14, 0, 0)
        blk, why = mc.equity_event_entry_block(now)
        self.assertTrue(blk)
        self.assertIn("FOMC", why)

    def test_cpi_dec10_morning(self):
        now = datetime(2026, 12, 10, 9, 0, 0)
        blk, why = mc.equity_event_entry_block(now)
        self.assertTrue(blk)
        self.assertIn("CPI", why)
        after = datetime(2026, 12, 10, 9, 45, 0)
        self.assertFalse(mc.equity_event_entry_block(after)[0])

    def test_auto_cycle_respects_setting(self):
        now = datetime(2026, 12, 9, 14, 0, 0)
        blk, _ = auto_cycle.equity_event_entry_block(
            now_et=now, settings={"equity_event_entry_block": False},
        )
        self.assertFalse(blk)


class TestMissingPriceCool(unittest.TestCase):
    def test_cools_after_three(self):
        store = {}
        for i in range(2):
            cooled, n = alu.note_missing_price_miss(
                store, "Robinhood", "UTZ", session_day="2026-12-06", miss_limit=3,
            )
            self.assertFalse(cooled)
            self.assertEqual(n, i + 1)
        cooled, n = alu.note_missing_price_miss(
            store, "Robinhood", "UTZ", session_day="2026-12-06", miss_limit=3,
        )
        self.assertTrue(cooled)
        self.assertEqual(n, 3)
        self.assertTrue(
            alu.missing_price_cooled(store, "Robinhood", "UTZ", session_day="2026-12-06")
        )


class TestDecisionRotate(unittest.TestCase):
    def test_rotate_when_large(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "decision_journal.jsonl")
            with open(path, "wb") as f:
                f.write(b"x" * 1000)
            with mock.patch.object(journal, "DECISION_FILE", path):
                self.assertIsNone(journal.maybe_rotate_decision_journal(max_bytes=5000))
                dest = journal.maybe_rotate_decision_journal(max_bytes=500)
                self.assertIsNotNone(dest)
                self.assertTrue(os.path.isfile(dest))
                self.assertFalse(os.path.isfile(path))

    def test_prune_drops_archives_keeps_live(self):
        with tempfile.TemporaryDirectory() as td:
            live = os.path.join(td, "decision_journal.jsonl")
            archive = os.path.join(td, "decision_journal.20261206-031500.jsonl")
            with open(live, "w", encoding="utf-8") as f:
                f.write("{}\n")
            with open(archive, "wb") as f:
                f.write(b"x" * 50)
            with mock.patch.object(journal, "DECISION_FILE", live):
                removed = journal.prune_decision_journal_archives()
            self.assertEqual(removed, [archive])
            self.assertTrue(os.path.isfile(live))
            self.assertFalse(os.path.isfile(archive))


class TestBuyBackoffInvalidSymbol(unittest.TestCase):
    def test_2009_backs_off(self):
        self.assertTrue(auto_cycle.buy_status_should_backoff("Fail: [2009] symbol invalid"))


if __name__ == "__main__":
    unittest.main()
