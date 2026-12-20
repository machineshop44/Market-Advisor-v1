import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "Src"))

import auto_cycle
import loss_streak
import scoring

ET = ZoneInfo("America/New_York")


def _et(h, m, day=2):
    return datetime(2026, 10, day, h, m, tzinfo=ET)


def test_etrade_entry_blocked_inside_flatten_window():
    blk, why = auto_cycle.etrade_entry_near_flatten_block(_et(15, 17), settings={})
    assert blk is True
    assert "EOD flatten" in why


def test_etrade_entry_allowed_before_window():
    blk, _ = auto_cycle.etrade_entry_near_flatten_block(_et(14, 30), settings={})
    assert blk is False


def test_etrade_entry_window_off_when_flatten_disabled():
    blk, _ = auto_cycle.etrade_entry_near_flatten_block(
        _et(15, 30), settings={"et_flatten_before_close": False},
    )
    assert blk is False


def test_etrade_entry_window_zero_disables():
    blk, _ = auto_cycle.etrade_entry_near_flatten_block(
        _et(15, 30), settings={"et_no_entry_before_flatten_min": 0},
    )
    assert blk is False


def test_etrade_entry_window_respects_early_close():
    # Day after Thanksgiving 2026 = Nov 27, close 13:00 → flatten 12:50
    blk, _ = auto_cycle.etrade_entry_near_flatten_block(
        datetime(2026, 11, 27, 12, 0, tzinfo=ET), settings={},
    )
    assert blk is True


def _decide(**kw):
    base = dict(price=2.90, avg_cost=2.775, has_broker_stop=True, earnings_next=False, settings={})
    base.update(kw)
    return auto_cycle.et_eod_overnight_decision("AMC", **base)


def test_eod_holds_stopped_winner():
    action, why = _decide()
    assert action == "hold"
    assert "riding overnight" in why


def test_eod_holds_small_loser_with_stop_under_hold_with_stop():
    # 1.46.11: AMC -0.4% used to flatten (bar was +0.5%) and be re-bought next day (spread
    # paid twice). A stopped, event-free name inside the -3.5% guard now holds.
    action, why = _decide(price=2.765)
    assert action == "hold" and "holding overnight" in why


def test_eod_flattens_loser_past_the_guard():
    action, why = _decide(price=2.60)  # -6.3%
    assert action == "flatten"
    assert "hold bar" in why


def test_eod_flattens_winner_without_stop():
    assert _decide(has_broker_stop=False)[0] == "flatten"


def test_eod_flattens_winner_into_earnings():
    action, why = _decide(earnings_next=True)
    assert action == "flatten"
    assert "earnings" in why


def test_eod_unknown_earnings_still_holds_on_stop():
    assert _decide(earnings_next=None)[0] == "hold"


def test_eod_flatten_all_mode():
    assert _decide(settings={"et_eod_flatten_mode": "all"})[0] == "flatten"


def test_eod_no_cost_basis_flattens():
    assert _decide(avg_cost=0)[0] == "flatten"


def test_small_book_peak_recovers_when_flat(monkeypatch):
    monkeypatch.setattr(scoring, "save_state", lambda force=False: None)
    scoring._equity_dd["COINBASE"] = {
        "day": "", "day_open": 20.3, "peak": 20.35,
        "pause_until": 9e12, "pause_reason": "Peak drawdown -14.2% ≤ −14%",
        "peak_dd_streak": 2, "dd_episode_active": True,
    }
    ok, msg = scoring.maybe_recover_peak_for_cash_heavy_book(
        "COINBASE", 17.46, 17.46, 0.0, settings={},
    )
    assert ok is True
    assert scoring._equity_dd["COINBASE"]["pause_until"] == 0.0
    assert "reset" in msg.lower()


def test_loss_streak_expires_after_24h(monkeypatch):
    monkeypatch.setattr(loss_streak, "save", lambda: None)
    monkeypatch.setattr(loss_streak, "_loaded", True)
    monkeypatch.setattr(loss_streak, "_streak", {})
    t0 = 1_000_000.0
    loss_streak.record_exit_result("Coinbase", was_loss=True, now=t0)
    loss_streak.record_exit_result("Coinbase", was_loss=True, now=t0 + 86400)
    loss_streak.record_exit_result("Coinbase", was_loss=True, now=t0 + 4 * 86400)
    assert loss_streak.streak_count("Coinbase") == 1
    tripped, _ = loss_streak.maybe_trip_pause("Coinbase", max_losses=3, now=t0 + 4 * 86400)
    assert tripped is False


def test_loss_streak_counts_within_window(monkeypatch):
    monkeypatch.setattr(loss_streak, "save", lambda: None)
    monkeypatch.setattr(loss_streak, "_loaded", True)
    monkeypatch.setattr(loss_streak, "_streak", {})
    t0 = 1_000_000.0
    for i in range(3):
        loss_streak.record_exit_result("Robinhood", was_loss=True, now=t0 + i * 3600)
    assert loss_streak.streak_count("Robinhood") == 3


class _FakeCB:
    def __init__(self, seq):
        self.seq = list(seq)

    def _available_base_qty(self, ticker):
        return self.seq.pop(0) if len(self.seq) > 1 else self.seq[0]


def test_coinbase_stop_qty_uses_fee_net_balance():
    from gui import MarketAdvisorGUI
    q = MarketAdvisorGUI._coinbase_stop_qty(_FakeCB([0.0521621]), "BCH", 0.05222, delay=0)
    assert abs(q - 0.0521621) < 1e-9


def test_coinbase_stop_qty_falls_back_haircut_when_unknown():
    from gui import MarketAdvisorGUI
    q = MarketAdvisorGUI._coinbase_stop_qty(_FakeCB([0.0]), "BCH", 0.05222, tries=2, delay=0)
    assert abs(q - 0.05222 * 0.99) < 1e-12
