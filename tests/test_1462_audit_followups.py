"""1.46.2 leftovers from the three-way audit."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "Src"))

import activity_log_util as alu  # noqa: E402
import auto_cycle as ac  # noqa: E402
import desk_advisor_ai  # noqa: E402


def test_weekend_skip_backs_off_until_open():
    ok, why = ac.etrade_equity_session_ok({"label": "WEEKEND"})
    assert ok is False
    status = ac.etrade_session_skip_status(why)
    assert status.startswith("Skipped:")
    assert "REGULAR-only" in status
    assert ac.sell_status_should_backoff(status)
    assert alu.sell_fail_ttl_for_status(status) >= 30 * 60


def test_local_brief_keeps_overnight_behind_desk_mode():
    prop = {
        "ticker": "AMC",
        "broker": "E*TRADE",
        "dollars": 19.0,
        "price": 2.77,
        "score": 121,
        "engine": "BREAKOUT",
        "asset_type": "stock",
        "overnight": {"ok": True, "summary": "Overnight OK: gap-down tail -1.2% inside stop"},
    }
    out = desk_advisor_ai.local_analyze_proposal(prop, {"buying_power": 80, "equity": 100})
    assert out["verdict"] == desk_advisor_ai.VERDICT_APPROVE
    brief = out["brief"].lower()
    assert "desk mode" in brief
    assert "overnight" in brief
