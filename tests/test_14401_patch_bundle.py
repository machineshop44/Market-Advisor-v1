"""1.44.1 — working-sell skip, shadow fill backoff, RH overnight quote ladder."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "Src"))

import auto_cycle  # noqa: E402
import working_orders as wo  # noqa: E402
import shadow_book as sb  # noqa: E402


class TestHasOpenSell(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        wo._orders = {}
        wo._loaded = True
        wo._state_path = lambda: os.path.join(self._td.name, "wo.json")

    def test_open_sell_detected(self):
        wo.register(
            broker="Robinhood", order_id="s1", side="SELL",
            ticker="RKT", qty=1, dollars=10, status="pending",
        )
        self.assertTrue(wo.has_open_sell("Robinhood", "RKT"))
        self.assertFalse(wo.has_open_buy("Robinhood", "RKT"))
        self.assertFalse(wo.has_open_sell("Robinhood", "F"))


class TestShadowSampleAndFill(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        sb._state_path = lambda: os.path.join(self._td.name, "shadow.json")

    def test_skip_sampled_once_per_30m(self):
        self.assertTrue(sb.record_decision(
            broker="Robinhood", ticker="F", action="SKIP", score=90, price=11.0,
        ))
        self.assertFalse(sb.record_decision(
            broker="Robinhood", ticker="F", action="SKIP", score=91, price=11.1,
        ))
        self.assertTrue(sb.record_decision(
            broker="Robinhood", ticker="F", action="BUY", score=92, price=11.2,
        ))

    def test_fill_counts_failures_toward_cap(self):
        now = time_mod = __import__("time").time()
        for i in range(5):
            sb.record_decision(
                broker="Robinhood", ticker=f"T{i}", action="BUY",
                score=80, price=10.0, ts=now - 5 * 3600,
            )
        with mock.patch.object(sb, "_yf_forward", return_value={
            "fwd_1h": None, "fwd_4h": None, "mfe_4h": None, "mae_4h": None,
        }):
            n = sb.fill_due(now=now, max_fill=3)
        self.assertEqual(n, 0)
        data = sb._load()
        backed = [r for r in data["pending"] if float(r.get("next_try_ts") or 0) > now]
        self.assertEqual(len(backed), 3)


class TestOvernightQuoteLadder(unittest.TestCase):
    def _fresh(self, seconds_ago=60):
        return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()

    def test_fresh_bid_ask_pass(self):
        import scoring
        scoring.configure_entry_filters({
            "liquidity_gate_enabled": True,
            "max_entry_spread_pct_stock": 0.60,
            "min_entry_dollar_volume_stock": 0,
        })
        snap = {
            "bid": 10.0, "ask": 10.05, "updated_at": self._fresh(),
            "last_trade_price": 10.02, "last_extended_hours_trade_price": 10.03,
            "last_trade_price_source": "consolidated", "previous_close": 10.0,
        }
        with mock.patch.object(scoring, "stock_avg_dollar_volume", return_value=1e9):
            ok, why, meta = auto_cycle.equity_premarket_quote_ok(
                "F", session_label="EXTENDED", quote_snapshot=snap,
                offset_pct=0.001, broker_name="Robinhood",
                settings={"equity_premarket_volume_check": True},
            )
        self.assertTrue(ok, why)
        self.assertEqual(meta.get("reference"), "bid/ask")

    def test_wide_spread_skip(self):
        import scoring
        scoring.configure_entry_filters({
            "liquidity_gate_enabled": True,
            "max_entry_spread_pct_stock": 0.60,
            "max_entry_spread_pct_crypto": 1.0,
            "min_entry_dollar_volume_stock": 0,
        })
        snap = {
            "bid": 10.0, "ask": 10.20, "updated_at": self._fresh(),
            "last_trade_price": 0, "last_extended_hours_trade_price": 0,
            "last_trade_price_source": "", "previous_close": 10.0,
        }
        with mock.patch.object(scoring, "stock_avg_dollar_volume", return_value=1e9):
            ok, why, meta = auto_cycle.equity_premarket_quote_ok(
                "F", session_label="EXTENDED", quote_snapshot=snap,
                broker_name="Robinhood",
                settings={"equity_premarket_volume_check": True},
            )
        self.assertFalse(ok, why)
        self.assertEqual(meta.get("reference"), "bid/ask")

    def test_extended_last_fallback(self):
        snap = {
            "bid": 0, "ask": 0, "updated_at": self._fresh(),
            "last_trade_price": 9.5, "last_extended_hours_trade_price": 10.0,
            "last_trade_price_source": "regular", "previous_close": 10.0,
        }
        ok, why, meta = auto_cycle.equity_premarket_quote_ok(
            "F", session_label="OVERNIGHT", quote_snapshot=snap,
            offset_pct=0.001, broker_name="Robinhood",
            settings={"equity_premarket_volume_check": True},
        )
        self.assertTrue(ok, why)
        self.assertEqual(meta.get("reference"), "extended last")
        self.assertAlmostEqual(meta.get("suggested_limit"), 10.0 * 1.001, places=5)

    def test_stale_or_regular_last_skips(self):
        snap = {
            "bid": 0, "ask": 0,
            "updated_at": self._fresh(seconds_ago=3600),
            "last_trade_price": 10.0, "last_extended_hours_trade_price": 0,
            "last_trade_price_source": "consolidated", "previous_close": 10.0,
        }
        ok, why, _ = auto_cycle.equity_premarket_quote_ok(
            "F", session_label="EXTENDED", quote_snapshot=snap,
            broker_name="Robinhood",
            settings={"equity_premarket_volume_check": True},
        )
        self.assertFalse(ok)
        self.assertIn("no broker reference", why)

    def test_nothing_skips(self):
        ok, why, _ = auto_cycle.equity_premarket_quote_ok(
            "F", session_label="EXTENDED", quote_snapshot={},
            broker_name="Robinhood",
            settings={"equity_premarket_volume_check": True},
        )
        self.assertFalse(ok)
        self.assertIn("no broker reference", why)

    def test_regular_unchanged(self):
        ok, why, _ = auto_cycle.equity_premarket_quote_ok(
            "F", session_label="REGULAR", quote_snapshot=None,
            broker_name="Robinhood",
        )
        self.assertTrue(ok)
        self.assertEqual(why, "")

    def test_non_rh_skipped(self):
        ok, _, _ = auto_cycle.equity_premarket_quote_ok(
            "F", session_label="EXTENDED", quote_snapshot=None,
            broker_name="E*TRADE",
        )
        self.assertTrue(ok)


class TestQuoteFreshness(unittest.TestCase):
    def test_parse_updated_at(self):
        fresh = datetime.now(timezone.utc).isoformat()
        self.assertTrue(auto_cycle._quote_updated_within(fresh, max_age_sec=300))
        old = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
        self.assertFalse(auto_cycle._quote_updated_within(old, max_age_sec=300))


if __name__ == "__main__":
    unittest.main()
