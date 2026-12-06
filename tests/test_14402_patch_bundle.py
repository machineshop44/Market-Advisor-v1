"""1.44.2 — crypto miss TTL, shadow dirty-save, fail-closed quote, holiday overnight."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "Src"))

import activity_log_util as alu  # noqa: E402
import auto_cycle  # noqa: E402
import market_calendar as mc  # noqa: E402
import shadow_book as sb  # noqa: E402


def _at(iso: str) -> datetime:
    from zoneinfo import ZoneInfo
    return datetime.fromisoformat(iso).replace(tzinfo=ZoneInfo("America/New_York"))


class TestCryptoMissingPriceTTL(unittest.TestCase):
    def test_crypto_cools_30m_then_expires(self):
        store = {}
        now = 1_700_000_000.0
        cooled, n = alu.note_missing_price_miss(
            store, "Coinbase", "MATIC", miss_limit=3, now=now, is_crypto=True,
        )
        self.assertFalse(cooled)
        cooled, n = alu.note_missing_price_miss(
            store, "Coinbase", "MATIC", miss_limit=3, now=now + 1, is_crypto=True,
        )
        cooled, n = alu.note_missing_price_miss(
            store, "Coinbase", "MATIC", miss_limit=3, now=now + 2, is_crypto=True,
        )
        self.assertTrue(cooled)
        self.assertTrue(alu.missing_price_cooled(
            store, "Coinbase", "MATIC", is_crypto=True, now=now + 60,
        ))
        # After 30m TTL from cooled_at (now+2), cool-down lifts
        self.assertFalse(alu.missing_price_cooled(
            store, "Coinbase", "MATIC", is_crypto=True, now=now + 2 + 1801,
        ))

    def test_equity_stays_session_day(self):
        store = {}
        now = 1_700_000_000.0
        for i in range(3):
            alu.note_missing_price_miss(
                store, "Robinhood", "F", session_day="2026-12-08",
                miss_limit=3, now=now + i, is_crypto=False,
            )
        self.assertTrue(alu.missing_price_cooled(
            store, "Robinhood", "F", session_day="2026-12-08", is_crypto=False,
            now=now + 10_000,
        ))
        self.assertFalse(alu.missing_price_cooled(
            store, "Robinhood", "F", session_day="2026-12-09", is_crypto=False,
            now=now + 10_000,
        ))


class TestShadowDirtySave(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        sb._state_path = lambda: os.path.join(self._td.name, "shadow.json")

    def test_no_save_when_nothing_due(self):
        now = __import__("time").time()
        sb.record_decision(
            broker="Robinhood", ticker="F", action="BUY",
            score=80, price=10.0, ts=now - 60,
        )
        path = sb._state_path()
        mtime_before = os.path.getmtime(path)
        with mock.patch.object(sb, "_save") as save:
            n = sb.fill_due(now=now, max_fill=5)
            self.assertEqual(n, 0)
            save.assert_not_called()
        # file unchanged path still exists
        self.assertAlmostEqual(os.path.getmtime(path), mtime_before, places=2)

    def test_save_on_failed_lookup_backoff(self):
        now = __import__("time").time()
        sb.record_decision(
            broker="Robinhood", ticker="F", action="BUY",
            score=80, price=10.0, ts=now - 5 * 3600,
        )
        with mock.patch.object(sb, "_yf_forward", return_value={
            "fwd_1h": None, "fwd_4h": None, "mfe_4h": None, "mae_4h": None,
        }):
            with mock.patch.object(sb, "_save") as save:
                n = sb.fill_due(now=now, max_fill=3)
                self.assertEqual(n, 0)
                save.assert_called_once()


class TestFailClosedQuoteCheck(unittest.TestCase):
    def test_bid_ask_exception_fails_closed(self):
        import scoring
        scoring.configure_entry_filters({
            "liquidity_gate_enabled": True,
            "max_entry_spread_pct_stock": 0.60,
            "min_entry_dollar_volume_stock": 0,
        })
        snap = {
            "bid": 10.0, "ask": 10.05,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "last_trade_price": 10.02, "last_extended_hours_trade_price": 10.03,
            "previous_close": 10.0,
        }
        with mock.patch.object(
            scoring, "entry_liquidity_block", side_effect=RuntimeError("boom"),
        ):
            ok, why, meta = auto_cycle.equity_premarket_quote_ok(
                "F", session_label="EXTENDED", quote_snapshot=snap,
                broker_name="Robinhood",
                settings={"equity_premarket_volume_check": True},
            )
        self.assertFalse(ok)
        self.assertIn("quote check failed", why)


class TestHolidayEveningOvernight(unittest.TestCase):
    def test_holiday_daytime_closed(self):
        # 2026-01-01 is NYSE holiday (Thu)
        info = mc.equity_session_info(_at("2026-01-01T12:00:00"))
        self.assertEqual(info["label"], "HOLIDAY")
        self.assertFalse(info["equity_tradeable"])

    def test_holiday_evening_opens_overnight_into_session(self):
        # Thu Jan 1 2026 holiday → Fri Jan 2 is a session day
        info = mc.equity_session_info(_at("2026-01-01T20:05:00"))
        self.assertEqual(info["label"], "OVERNIGHT")
        self.assertTrue(info["equity_tradeable"])
        self.assertEqual(info["market_hours"], "all_day_hours")

    def test_eve_of_holiday_stays_holiday(self):
        # Wed Dec 31 2025 20:00 → Thu Jan 1 2026 holiday
        info = mc.equity_session_info(_at("2025-12-31T20:05:00"))
        self.assertEqual(info["label"], "HOLIDAY")


class TestEventCalendarJson(unittest.TestCase):
    def test_loads_fomc_and_cpi(self):
        blocks = mc.load_equity_event_blocks(force_reload=True)
        days = {d for d, _s, _e, _l in blocks}
        self.assertIn(date(2026, 12, 9), days)
        self.assertIn(date(2026, 12, 10), days)
        blocked, why = mc.equity_event_entry_block(_at("2026-12-09T14:00:00"))
        self.assertTrue(blocked)
        self.assertIn("FOMC", why)


class TestRhAllDayTypeErrorGuard(unittest.TestCase):
    def test_typeerror_returns_skip(self):
        import broker
        rh = broker.RobinhoodAdapter.__new__(broker.RobinhoodAdapter)
        rh._rh_24h_blocked = lambda: set()
        rh._rh_remember_24h_reject = lambda *a, **k: False
        with mock.patch.object(broker, "r") as rmod:
            rmod.order.side_effect = TypeError(
                "float() argument must be a string or a real number, not 'NoneType'"
            )
            kind, msg = rh._rh_submit_all_day_limit("META", "buy", 1, 500.0)
        self.assertEqual(kind, "skip")
        self.assertIn("META", msg)
        self.assertTrue("unavailable" in msg or "TypeError" in msg)


class TestWeekendCapitalCoach(unittest.TestCase):
    def test_playbook_pauses_ach_on_weekend(self):
        import desk_orchestration as do
        ctx = {
            "Robinhood": {"buying_power": 50, "deployable_bp": 50, "can_place_new_buy": True, "blockers": []},
            "E*TRADE": {"buying_power": 200, "deployable_bp": 200, "can_place_new_buy": True, "blockers": []},
        }
        text = do.format_consolidation_playbook(
            ctx, settings={"desk_preferred_primary": "E*TRADE"},
            equity_session_label="WEEKEND",
        )
        self.assertIn("paused", text.lower())
        self.assertNotIn("ACH idle cash", text)


if __name__ == "__main__":
    unittest.main()
