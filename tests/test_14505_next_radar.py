"""1.45.5 — Next:Arm while AT ON + Capital no-BP under regime."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "Src"))

import auto_cycle as ac  # noqa: E402
import desk_orchestration as do  # noqa: E402


def _armed_regime_ctx(name="Robinhood"):
    return {
        "armed": True,
        "can_place_new_buy": True,  # stale can_buy during regime
        "equity": 65.0,
        "buying_power": 40.0,
        "regime_blocks_entry": True,
        "blockers": [
            {"code": "regime_crypto", "message": "crypto regime blocked"},
        ],
    }


class TestNextWhileArmed(unittest.TestCase):
    def test_next_not_arm_when_any_armed(self):
        by = {
            "Robinhood": _armed_regime_ctx("Robinhood"),
            "Coinbase": {
                "armed": False,
                "can_place_new_buy": False,
                "equity": 16.0,
                "buying_power": 16.0,
                "blockers": [{"code": "disarmed", "message": "disarmed"}],
            },
            "E*TRADE": {
                "armed": True,
                "can_place_new_buy": False,
                "equity": 96.0,
                "buying_power": 96.0,
                "blockers": [{"code": "disarmed", "message": "stale disarmed"}],
            },
        }
        action = do.next_desk_action(by, settings={})
        self.assertNotIn("arm", action.lower())
        self.assertIn("regime", action.lower())

    def test_next_prefers_regime_over_scan(self):
        action = do.next_desk_action(
            {"Robinhood": _armed_regime_ctx()},
            settings={},
        )
        self.assertNotIn("scan", action.lower())
        self.assertIn("regime blocked", action.lower())


class TestRadarSkipRegimeWins(unittest.TestCase):
    def test_no_bp_becomes_regime_when_idle_would(self):
        cap = ac.prefer_radar_skip_reason(
            {
                "ticker": "ETH",
                "deployable": 0.0,
                "aim": 0.0,
                "skip_reason": "no buying power",
            },
            buying_power=40.0,
            equity=65.0,
            regime_blocks_entry=True,
            engine="CRYPTO",
        )
        self.assertEqual(cap.get("skip_reason"), "regime blocked (on purpose)")
        self.assertNotIn("buying power", str(cap.get("skip_reason") or "").lower())
        label = ac.format_capital_planner_label(cap, money_fn=lambda x: f"${float(x):.2f}")
        self.assertNotIn("buying power", label.lower())
        self.assertIn("regime blocked", label.lower())

    def test_label_never_emits_no_buying_power(self):
        # Stale cap that skipped prefer — format must still sanitize.
        label = ac.format_capital_planner_label(
            {
                "ticker": "ETH",
                "deployable": 0.0,
                "aim": 0.0,
                "skip_reason": "no buying power",
                "_prefer_regime": True,
            },
            money_fn=lambda x: f"${float(x):.2f}",
        )
        self.assertNotIn("buying power", label.lower())
        self.assertIn("regime", label.lower())


if __name__ == "__main__":
    unittest.main()
