"""1.45.2 — Next/disconnected trust-killer + live-book heal."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "Src"))

import desk_orchestration as do  # noqa: E402
import trader_context as tc  # noqa: E402


class TestLiveBookHealsOffline(unittest.TestCase):
    def test_funded_book_not_offline_blocker(self):
        ctx = tc.build_trader_context(
            "Robinhood",
            equity=65.0,
            buying_power=40.0,
            settings={"risk_posture": "balanced", "min_trade_dollars": 5},
            armed=False,
            connected=False,  # stale flag
            supports_equities=True,
            supports_crypto=True,
        )
        codes = {b.get("code") for b in (ctx.get("blockers") or [])}
        self.assertNotIn("offline", codes)
        self.assertIn("disarmed", codes)

    def test_next_says_arm_not_disconnected(self):
        by = {
            "Robinhood": {
                "armed": False,
                "can_place_new_buy": False,
                "equity": 65.0,
                "buying_power": 40.0,
                "blockers": [
                    {"code": "offline", "message": "Robinhood disconnected"},
                    {"code": "disarmed", "message": "Robinhood auto-trader disarmed"},
                ],
            },
            "Coinbase": {
                "armed": False,
                "can_place_new_buy": False,
                "equity": 16.0,
                "buying_power": 16.0,
                "blockers": [
                    {"code": "offline", "message": "Coinbase disconnected"},
                    {"code": "disarmed", "message": "Coinbase auto-trader disarmed"},
                ],
            },
            "E*TRADE": {
                "armed": False,
                "can_place_new_buy": False,
                "equity": 96.0,
                "buying_power": 96.0,
                "blockers": [
                    {"code": "offline", "message": "E*TRADE disconnected"},
                    {"code": "disarmed", "message": "E*TRADE auto-trader disarmed"},
                ],
            },
        }
        action = do.next_desk_action(by, settings={})
        self.assertNotIn("disconnected", action.lower())
        self.assertIn("arm", action.lower())


if __name__ == "__main__":
    unittest.main()
