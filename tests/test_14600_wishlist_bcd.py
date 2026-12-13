"""1.46.0 — Phases B/C/D′ wishlist helpers."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "Src"))

import auto_cycle as ac  # noqa: E402
import scoring as sc  # noqa: E402


class TestAdvisorBullets(unittest.TestCase):
    def test_three_bullets(self):
        b = ac.advisor_packet_bullets(
            fee_ok=True,
            leftover_bp=32.0,
            top_ticket=8.0,
            alts=[{"ticker": "ADA", "score": 72}, {"ticker": "BONK", "score": 68}],
        )
        self.assertEqual(len(b), 3)
        self.assertIn("Fee bar: go", b[0])
        self.assertIn("$32", b[1])
        self.assertIn("ADA", b[2])


class TestRankExplainNC(unittest.TestCase):
    def test_news_catalyst_tag(self):
        s = ac.format_top_ranked(
            [{"ticker": "NVDA", "score": 90, "news_catalyst": True}],
            top_n=1,
        )
        self.assertIn("*NC", s)


class TestWashoutReclaim(unittest.TestCase):
    def test_off_by_default(self):
        ok, _ = sc.crypto_washout_reclaim_window(
            {"washout_reclaim_enabled": False},
            desk_mode="swing",
            snapshot_fn=lambda: (-0.10, 0.015),
        )
        self.assertFalse(ok)

    def test_opens_when_enabled_in_window(self):
        ok, why = sc.crypto_washout_reclaim_window(
            {"washout_reclaim_enabled": True, "washout_reclaim_4h_pct": 1.0},
            desk_mode="swing",
            snapshot_fn=lambda: (-0.10, 0.015),
        )
        self.assertTrue(ok)
        self.assertIn("Reclaim", why)

    def test_never_intraday(self):
        ok, _ = sc.crypto_washout_reclaim_window(
            {"washout_reclaim_enabled": True, "washout_reclaim_4h_pct": 1.0},
            desk_mode="intraday",
            snapshot_fn=lambda: (-0.10, 0.015),
        )
        self.assertFalse(ok)


class TestPacketBulletSplit(unittest.TestCase):
    def test_extracts_distinct_lines_from_joined_brief(self):
        brief = (
            "RH scan wants ~$8 of ADA | Fee bar: go | "
            "Leftover BP after top ticket ~$8: $32 | Sleeve alts: SOL(70)"
        )
        bullets = ac.extract_advisor_bullets(brief=brief, detail="")
        self.assertEqual(len(bullets), 3)
        self.assertTrue(bullets[0].startswith("Fee bar:"))
        shown = ac.brief_without_packet_bullets(brief, bullets)
        self.assertNotIn("Fee bar:", shown)
        self.assertIn("ADA", shown)


class TestSessionStrip(unittest.TestCase):
    def test_strip(self):
        s = ac.format_swing_session_strip(
            equity_session="WEEKEND",
            crypto_regime_blocked=True,
            sleeve_free_bp=40.0,
        )
        self.assertIn("WEEKEND", s)
        self.assertIn("regime blocked", s)
        self.assertIn("$40", s)


if __name__ == "__main__":
    unittest.main()
