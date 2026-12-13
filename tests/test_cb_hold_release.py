"""Coinbase sell-all must release a protective hold or stay on a short retry."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "Src"))

import activity_log_util as alu  # noqa: E402
from broker import CoinbaseAdapter  # noqa: E402


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, dt):
        self.t += float(dt)


class TestReleaseBaseForExit(unittest.TestCase):
    def _adapter(self, quantities):
        cb = CoinbaseAdapter.__new__(CoinbaseAdapter)
        cb.exit_blocked = {}
        seq = list(quantities)

        def _avail(_ticker):
            if not seq:
                return seq[-1] if False else 0.0
            if len(seq) == 1:
                return seq[0]
            return seq.pop(0)

        cb._available_base_qty = _avail
        cb.cancel_open_sells = lambda _ticker: 1
        return cb

    def test_still_held_after_sweep(self):
        clock = _Clock()
        cb = self._adapter([0.0])
        avail, swept, released = cb.release_base_for_exit(
            "AERO", 10.0, sleep_fn=clock.sleep, clock=clock, wait_sec=15.0, sweep_wait_sec=12.0,
        )
        self.assertFalse(released)
        self.assertEqual(swept, 1)
        self.assertEqual(avail, 0.0)
        self.assertGreaterEqual(clock.t, 15.0)
        self.assertLess(clock.t, 15.0 + 12.0 + 5.0)

    def test_releases_after_orphan_cancel(self):
        clock = _Clock()
        cb = self._adapter([0.0])
        state = {"cancelled": False}

        def _avail(_ticker):
            return 9.8 if state["cancelled"] else 0.0

        def _cancel(_ticker):
            state["cancelled"] = True
            return 1

        cb._available_base_qty = _avail
        cb.cancel_open_sells = _cancel
        avail, swept, released = cb.release_base_for_exit(
            "AERO", 10.0, sleep_fn=clock.sleep, clock=clock, wait_sec=1.0, sweep_wait_sec=12.0,
        )
        self.assertTrue(released)
        self.assertEqual(swept, 1)
        self.assertAlmostEqual(avail, 9.8)

    def test_already_available_does_not_cancel(self):
        clock = _Clock()
        cb = self._adapter([10.0])
        cb.cancel_open_sells = lambda _ticker: (_ for _ in ()).throw(AssertionError("cancel"))
        avail, swept, released = cb.release_base_for_exit(
            "BCH", 10.0, sleep_fn=clock.sleep, clock=clock,
        )
        self.assertTrue(released)
        self.assertEqual(swept, 0)
        self.assertEqual(avail, 10.0)
        self.assertEqual(clock.t, 0.0)


class TestPlaceSellHoldBranches(unittest.TestCase):
    def _ready(self):
        cb = CoinbaseAdapter.__new__(CoinbaseAdapter)
        cb.is_connected = True
        cb.live_trading_enabled = True
        cb.exit_blocked = {}
        cb.client = object()
        cb._get_product_limits = lambda _t: {
            "base_increment": 0.01,
            "base_min_size": 0.01,
            "quote_min_size": 1.0,
        }
        cb._cb_call = lambda *a, **k: (_ for _ in ()).throw(AssertionError("order placed"))
        return cb

    def test_still_held_does_not_sell(self):
        cb = self._ready()
        cb.release_base_for_exit = lambda *a, **k: (0.0, 1, False)
        status, oid = cb.place_sell_order(
            "AERO", "crypto", 1.5, 10.0, 0.0, False, sell_all=True,
        )
        self.assertIn("exit blocked: unsettled hold", status)
        self.assertIn("available 0", status)
        self.assertIsNone(oid)
        self.assertEqual(cb.exit_blocked.get("AERO"), "exit blocked: unsettled hold")

    def test_released_size_is_what_gets_sold(self):
        cb = self._ready()
        cb.release_base_for_exit = lambda *a, **k: (2.5, 1, True)
        placed = {}

        class _Client:
            def close_position(self, **kwargs):
                return None

            def market_order_sell(self, **kwargs):
                return None

        def _call(fn, **kwargs):
            name = getattr(fn, "__name__", "")
            placed["name"] = name
            placed["kwargs"] = kwargs
            if name == "close_position":
                return {"success": False}
            return {"success": True, "success_response": {"order_id": "oid-1"}}

        cb.client = _Client()
        cb._cb_call = _call
        cb._cb_payload = lambda res: res
        cb.confirm_order = lambda *a, **k: (True, "filled")
        status, oid = cb.place_sell_order(
            "AERO", "crypto", 2.0, 10.0, 0.0, False, sell_all=True,
        )
        self.assertIn("Sell-All", status)
        self.assertEqual(oid, "oid-1")
        self.assertEqual(placed["kwargs"].get("base_size"), "2.50")
        self.assertEqual(cb.exit_blocked, {})

    def test_cycle_wait_is_short_and_partial_stays_blocked(self):
        cb = self._ready()
        seen = {}

        def _rel(*_a, **k):
            seen["wait"] = k.get("wait_sec")
            seen["sweep"] = k.get("sweep_wait_sec")
            return (2.5, 0, False)

        class _Client:
            def close_position(self, **kwargs):
                return None

            def market_order_sell(self, **kwargs):
                return None

        placed = {}

        def _call(fn, **kwargs):
            name = getattr(fn, "__name__", "")
            placed["name"] = name
            placed["kwargs"] = kwargs
            if name == "close_position":
                return {"success": False}
            return {"success": True, "success_response": {"order_id": "oid-2"}}

        cb.release_base_for_exit = _rel
        cb.client = _Client()
        cb._cb_call = _call
        cb._cb_payload = lambda res: res
        cb.confirm_order = lambda *a, **k: (True, "filled")
        status, oid = cb.place_sell_order(
            "AERO", "crypto", 2.0, 10.0, 0.0, False, sell_all=True,
        )
        self.assertLessEqual(seen["wait"], 2.0)
        self.assertLessEqual(seen["sweep"], 2.0)
        self.assertIn("Sell-All", status)
        self.assertEqual(oid, "oid-2")
        self.assertEqual(placed["kwargs"].get("base_size"), "2.50")
        self.assertEqual(cb.exit_blocked.get("AERO"), "exit blocked: unsettled hold")


class TestHoldBackoff(unittest.TestCase):
    def test_unsettled_hold_retries_in_seconds(self):
        st = (
            "Fail: exit blocked: unsettled hold "
            "(available 0 < position 10) — retry shortly"
        )
        self.assertEqual(alu.sell_fail_ttl_for_status(st), 20)
        legacy = "Fail: Coinbase hold not released (available 0.05 < position 68.6) — retry shortly"
        self.assertEqual(alu.sell_fail_ttl_for_status(legacy), 20)
        store = {}
        again, note = alu.record_sell_fail_backoff(store, "Coinbase", "AERO", st, now=1000.0)
        self.assertFalse(again)
        self.assertIn("exit blocked: unsettled hold", note)
        self.assertIn("~20s", note)
        self.assertTrue(alu.sell_fail_should_skip(store, "Coinbase", "AERO", now=1010.0))
        self.assertFalse(alu.sell_fail_should_skip(store, "Coinbase", "AERO", now=1021.0))


if __name__ == "__main__":
    unittest.main()
