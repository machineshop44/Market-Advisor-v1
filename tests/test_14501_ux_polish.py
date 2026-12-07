"""1.45.1 — Settings/Home UX polish helpers (no Qt)."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "Src"))

import desk_mode as dm  # noqa: E402
import desk_advisor_ai as dai  # noqa: E402


class TestDeskModeTips(unittest.TestCase):
    def test_intraday_underfund_gate(self):
        s = {"desk_mode": "intraday", "intraday_min_equity": 2000}
        ok, why = dm.intraday_can_arm_buys(equity=177, settings=s, broker_name="E*TRADE")
        self.assertFalse(ok)
        self.assertIn("2000", why)


class TestAdvisorPacketDeskMode(unittest.TestCase):
    def test_local_skips_crypto_in_intraday(self):
        prop = {
            "ticker": "ETH",
            "broker": "Coinbase",
            "dollars": 20,
            "price": 3000,
            "score": 90,
            "engine": "CRYPTO",
            "asset_type": "crypto",
        }
        ctx = {
            "desk_mode": "intraday",
            "intraday_buys_ok": True,
            "buying_power": 100,
            "equity": 2500,
            "posture": "balanced",
            "blockers": [],
        }
        out = dai.local_analyze_proposal(prop, ctx)
        self.assertEqual(str(out.get("verdict") or "").lower(), "skip")
        self.assertIn("crypto", str(out.get("detail") or "").lower())


if __name__ == "__main__":
    unittest.main()
