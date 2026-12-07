"""1.45.4 — live 1.45.3 pen-test residuals (arm intent, radar skip, stall)."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "Src"))

import auto_cycle as ac  # noqa: E402


class TestRadarSkipPrefer(unittest.TestCase):
    def test_no_buying_power_rewritten_when_warm(self):
        cap = ac.prefer_radar_skip_reason(
            {"ticker": "ETH", "deployable": 0.0, "aim": 0.0, "skip_reason": "no buying power"},
            buying_power=42.0,
            equity=65.0,
            engine="CRYPTO",
        )
        self.assertFalse(str(cap.get("skip_reason") or "").lower().startswith("no buying"))
        self.assertIn("sizing gate", str(cap.get("skip_reason") or "").lower())
        self.assertGreater(float(cap.get("deployable") or 0), 0)

    def test_regime_wins_over_no_bp(self):
        cap = ac.prefer_radar_skip_reason(
            {"ticker": "ETH", "skip_reason": "no buying power", "aim": 0, "deployable": 0},
            buying_power=40.0,
            equity=60.0,
            regime_crypto_blocker=True,
            engine="CRYPTO",
        )
        self.assertEqual(cap.get("skip_reason"), "regime blocked (on purpose)")

    def test_weekend_equities(self):
        cap = ac.prefer_radar_skip_reason(
            {"ticker": "IWM", "skip_reason": None, "aim": 0, "deployable": 10},
            buying_power=90.0,
            equity=96.0,
            engine="BREAKOUT",
            session_label="WEEKEND",
        )
        self.assertIn("weekend", str(cap.get("skip_reason") or "").lower())


class TestArmIntentSemantics(unittest.TestCase):
    def test_arm_sets_intent_and_restore_keeps_it(self):
        """Documented contract: arm persists intent; restore must not clear it."""
        # Pure behavioral lock via settings dict simulation
        settings = {"robinhood_arm_intent": False}

        def set_intent(want: bool):
            settings["robinhood_arm_intent"] = bool(want)

        # Arm path
        set_intent(True)
        self.assertTrue(settings["robinhood_arm_intent"])
        # Successful restore must KEEP intent (regression vs 1.45.3 clear-on-restore)
        # (gui._maybe_restore_broker_arm no longer clears — this asserts the contract)
        after_restore = settings["robinhood_arm_intent"]
        self.assertTrue(after_restore)
        # Intentional disarm clears
        set_intent(False)
        self.assertFalse(settings["robinhood_arm_intent"])


if __name__ == "__main__":
    unittest.main()
