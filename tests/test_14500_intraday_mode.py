"""1.45.0 — desk mode hard separation + exit labels + regime clarity."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "Src"))

import auto_cycle as ac  # noqa: E402
import desk_mode as dm  # noqa: E402
import trader_context as tc  # noqa: E402


class TestDeskMode(unittest.TestCase):
    def test_default_swing(self):
        self.assertTrue(dm.is_swing({}))
        self.assertFalse(dm.is_intraday({}))
        self.assertEqual(dm.buy_engines_for_mode({}), ("CRYPTO", "CORE", "PENNY"))

    def test_intraday_engines_only(self):
        s = {"desk_mode": "intraday"}
        self.assertTrue(dm.is_intraday(s))
        self.assertEqual(dm.buy_engines_for_mode(s), ("INTRADAY",))

    def test_min_book_gate(self):
        s = {"desk_mode": "intraday", "intraday_min_equity": 2000}
        ok, why = dm.intraday_can_arm_buys(equity=177, settings=s, broker_name="E*TRADE")
        self.assertFalse(ok)
        self.assertIn("2000", why)
        ok2, _ = dm.intraday_can_arm_buys(equity=2500, settings=s)
        self.assertTrue(ok2)

    def test_boundary_pre_close_no_buys(self):
        s = {"desk_mode": "intraday"}
        self.assertEqual(
            dm.session_boundary_buy_tasks("pre_close", settings=s),
            (),
        )
        self.assertEqual(
            dm.session_boundary_buy_tasks("open", settings=s),
            ("INTRADAY",),
        )


class TestExitLabels(unittest.TestCase):
    def test_ttp_class(self):
        cls, _ = ac.classify_portfolio_exit(
            "SELL (TTP Triggered - Peak: +2.10%, Exit: +1.40%)"
        )
        self.assertEqual(cls, "ttp")
        lab = ac.exit_reason_label(
            "SELL (TTP Triggered - Peak: +2.10%, Exit: +1.40%)"
        )
        self.assertIn("[TTP]", lab)

    def test_hard_stop_and_stale_and_eod(self):
        self.assertEqual(ac.classify_portfolio_exit("SELL (Hard Stop: -4.1%)")[0], "hard_stop")
        self.assertEqual(ac.classify_portfolio_exit("SELL (Stale > 3h, ROI: -0.2%)")[0], "stale")
        self.assertEqual(ac.classify_portfolio_exit("EOD FLATTEN")[0], "eod")

    def test_intraday_r(self):
        self.assertEqual(
            ac.classify_portfolio_exit("SELL (Intraday 2R: +8.0% / 2.0R)")[0],
            "ttp",
        )
        self.assertEqual(
            ac.classify_portfolio_exit(
                "SELL_PARTIAL (Intraday 1R Scale-Out 33% — 1.1R, +4.4%)"
            )[0],
            "scale_out",
        )


class TestRegimeClarity(unittest.TestCase):
    def test_blocked_on_purpose(self):
        label, tip, color = tc.format_regime_chip({
            "posture": "balanced",
            "regime": {
                "equity_ok": False,
                "crypto_ok": False,
                "equity_reason": "SPY 1H downtrend",
                "crypto_reason": "BTC downtrend bounce",
            },
        })
        self.assertIn("on purpose", label.lower())
        self.assertIn("Not a hang", tip)
        self.assertEqual(color, "#C62828")


if __name__ == "__main__":
    unittest.main()
