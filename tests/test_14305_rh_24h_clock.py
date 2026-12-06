"""1.43.5 — Robinhood 24 Hour Market clock, all_day_hours orders, 20:00 trade date."""
import os
import sys
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "Src"))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import broker as broker_mod
import pdt_guard
from market_calendar import equity_boundary_window, equity_session_info, equity_trade_date

ET = ZoneInfo("America/New_York")


def _at(iso: str) -> datetime:
    return datetime.fromisoformat(iso).replace(tzinfo=ET)


def test_sunday_evening_opens_overnight_whole_shares():
    closed = equity_session_info(_at("2026-12-06T19:59:00"))
    assert closed["label"] == "WEEKEND"
    assert closed["equity_tradeable"] is False

    opened = equity_session_info(_at("2026-12-06T20:00:00"))
    assert opened["label"] == "OVERNIGHT"
    assert opened["market_hours"] == "all_day_hours"
    assert opened["fractional_ok"] is False
    assert opened["use_ext"] is True
    assert opened["equity_tradeable"] is True


def test_weekday_session_map():
    monday_night = equity_session_info(_at("2026-12-07T02:00:00"))
    assert monday_night["label"] == "OVERNIGHT"
    assert monday_night["market_hours"] == "all_day_hours"

    premarket = equity_session_info(_at("2026-12-07T08:00:00"))
    assert premarket["label"] == "EXTENDED"
    assert premarket["fractional_ok"] is True
    assert premarket["market_hours"] == "extended_hours"

    late_monday = equity_session_info(_at("2026-12-07T20:30:00"))
    assert late_monday["label"] == "OVERNIGHT"
    assert late_monday["market_hours"] == "all_day_hours"

    friday_late = equity_session_info(_at("2026-12-11T19:59:00"))
    assert friday_late["label"] == "EXTENDED"
    assert friday_late["fractional_ok"] is False

    friday_close = equity_session_info(_at("2026-12-11T20:00:00"))
    assert friday_close["label"] == "WEEKEND"
    assert friday_close["equity_tradeable"] is False

    saturday = equity_session_info(_at("2026-12-12T12:00:00"))
    assert saturday["label"] == "WEEKEND"


def test_sunday_open_wakes_once_window_keeps_regular_opens():
    assert equity_boundary_window(_at("2026-12-06T19:59:30")) is None
    assert equity_boundary_window(_at("2026-12-06T20:00:10")) == "overnight"
    assert equity_boundary_window(_at("2026-12-06T20:01:00")) is None
    assert equity_boundary_window(_at("2026-12-12T20:00:10")) is None
    assert equity_boundary_window(_at("2026-12-07T09:30:05")) == "open"
    assert equity_boundary_window(_at("2026-12-07T15:50:05")) == "pre_close"


def test_pdt_trade_date_rolls_at_8pm():
    sunday_night = _at("2026-12-06T20:30:00").timestamp()
    monday_morning = _at("2026-12-07T10:00:00").timestamp()
    monday_afternoon = _at("2026-12-07T15:00:00").timestamp()
    monday_night = _at("2026-12-07T20:30:00").timestamp()
    assert pdt_guard._day_key(sunday_night) == pdt_guard._day_key(monday_morning)
    assert pdt_guard._day_key(sunday_night) == "2026-12-07"
    assert pdt_guard._day_key(monday_afternoon) != pdt_guard._day_key(monday_night)
    assert pdt_guard._day_key(monday_night) == "2026-12-08"
    raw_sunday = equity_trade_date(_at("2026-12-06T15:00:00"))
    assert raw_sunday.isoformat() == "2026-12-06"
    assert raw_sunday.weekday() == 6
    assert pdt_guard._is_business_day(datetime(2026, 12, 6)) is False


def test_pdt_sunday_night_buy_and_monday_sell_is_one_day_trade(tmp_path, monkeypatch):
    monkeypatch.setattr(pdt_guard, "_state_path", lambda: str(tmp_path / "pdt.json"))
    pdt_guard._loaded = False
    pdt_guard._buys = {}
    pdt_guard._day_trades = []
    sunday_night = _at("2026-12-06T20:30:00").timestamp()
    monday_morning = _at("2026-12-07T10:00:00").timestamp()
    pdt_guard.record_buy("Robinhood", "AAPL", qty=1, ts=sunday_night)
    assert pdt_guard.record_sell("Robinhood", "AAPL", qty=1, ts=monday_morning) is True
    monday_afternoon = _at("2026-12-07T15:00:00").timestamp()
    monday_night = _at("2026-12-07T20:30:00").timestamp()
    pdt_guard.record_buy("E*TRADE", "MSFT", qty=1, ts=monday_afternoon)
    assert pdt_guard.record_sell("E*TRADE", "MSFT", qty=1, ts=monday_night) is False


def _adapter():
    adapter = broker_mod.RobinhoodAdapter.__new__(broker_mod.RobinhoodAdapter)
    adapter.is_connected = True
    adapter.confirm_order = MagicMock(return_value=(False, "queued"))
    adapter.cancel_order = MagicMock(return_value=(True, "cancelled"))
    return adapter


def test_overnight_buy_sends_all_day_hours_and_does_not_retry_the_list(monkeypatch):
    adapter = _adapter()
    calls = []

    def _order(**kwargs):
        calls.append(kwargs)
        return {"detail": "XYZ is not available in the 24 Hour Market"}

    monkeypatch.setattr(broker_mod.r, "order", _order)
    monkeypatch.setattr(broker_mod.r, "order_buy_limit", MagicMock())
    status, spent, oid = adapter.place_buy_order(
        "XYZ", "Stock", 10.0, 25.0, 0.001, True,
        market_hours="all_day_hours", allow_fractional=False,
    )
    assert "24 Hour Market" in status
    assert spent == 0.0 and oid is None
    assert calls[0]["market_hours"] == "all_day_hours"
    assert calls[0]["timeInForce"] == "gfd"
    assert calls[0]["extendedHours"] is True
    assert calls[0]["quantity"] == 2
    assert calls[0]["side"] == "buy"
    status2, _, _ = adapter.place_buy_order(
        "XYZ", "Stock", 10.0, 25.0, 0.001, True,
        market_hours="all_day_hours", allow_fractional=False,
    )
    assert "24 Hour Market" in status2
    assert len(calls) == 1
    broker_mod.r.order_buy_limit.assert_not_called()


def test_overnight_sell_is_a_limit_and_a_wrong_session_ticket_is_cancelled(monkeypatch):
    adapter = _adapter()
    adapter._rh_equity_sellable = MagicMock(return_value=(True, "iid", ""))
    calls = []

    def _order(**kwargs):
        calls.append(kwargs)
        return {"id": "ord-1", "state": "queued", "market_hours": "extended_hours"}

    monkeypatch.setattr(broker_mod.r, "order", _order)
    monkeypatch.setattr(broker_mod.r, "order_sell_market", MagicMock())
    status, oid = adapter.place_sell_order(
        "AAPL", "Stock", 100.0, 1, 0.0, True,
        market_hours="all_day_hours", allow_fractional=False,
    )
    assert "24 Hour Market" in status
    assert oid is None
    assert calls[0]["side"] == "sell"
    assert calls[0]["market_hours"] == "all_day_hours"
    assert calls[0]["timeInForce"] == "gfd"
    assert calls[0]["quantity"] == 1
    adapter.cancel_order.assert_called_once()
    broker_mod.r.order_sell_market.assert_not_called()


def test_extended_buy_still_uses_extended_hours_limit(monkeypatch):
    adapter = _adapter()
    adapter.confirm_order = MagicMock(return_value=(True, "filled"))
    monkeypatch.setattr(broker_mod.r, "order", MagicMock())
    monkeypatch.setattr(
        broker_mod.r, "order_buy_limit",
        MagicMock(return_value={"id": "ext-1", "state": "filled"}),
    )
    status, spent, oid = adapter.place_buy_order(
        "AAPL", "Stock", 10.0, 20.0, 0.001, True,
        market_hours="extended_hours", allow_fractional=False,
    )
    assert "Ext" in status and oid == "ext-1"
    kwargs = broker_mod.r.order_buy_limit.call_args.kwargs
    assert kwargs["extendedHours"] is True
    assert kwargs["timeInForce"] == "gfd"
    broker_mod.r.order.assert_not_called()


def test_minor_spy_dip_reopens_only_when_es_futures_turn():
    import scoring
    dip = lambda: (-0.006, -0.012)  # -0.6% vs trend, -1.2% on the day
    assert scoring.spy_soft_regime_ok(dip, futures_fn=lambda: (-0.0002, -0.015))[0] is False
    ok, _why = scoring.spy_soft_regime_ok(dip, futures_fn=lambda: (0.006, -0.002))
    assert ok is True
    # A real break stays shut even if futures bounce.
    crash = lambda: (-0.02, -0.03)
    assert scoring.spy_soft_regime_ok(crash, futures_fn=lambda: (0.01, 0.01))[0] is False


def test_crypto_bounce_inside_a_downtrend_stays_blocked():
    import scoring
    blocked, why = scoring.crypto_downtrend_bounce_block(lambda: (-0.22, 0.005))
    assert blocked is False and "bounce" in why
    opened, _ = scoring.crypto_downtrend_bounce_block(lambda: (-0.22, 0.025))
    assert opened is True
    quiet, _ = scoring.crypto_downtrend_bounce_block(lambda: (0.04, 0.002))
    assert quiet is True


def test_preopen_nag_sees_an_expired_token_without_the_manual_flag():
    import gui as gui_mod
    sent = []
    et = SimpleNamespace(token_expires_at=1.0)
    s = SimpleNamespace(
        paper_mode=False,
        brokers={"E*TRADE": et, "Robinhood": object(), "Coinbase": object()},
        settings={"etrade_arm_intent": True},
        _broker_manual_auth_needed={"E*TRADE": False},
        _soft_auth_dead_since={},
        auto_trade_enabled={"E*TRADE": False, "Robinhood": True, "Coinbase": False},
        log_event=lambda *_a, **_k: None,
        send_discord_alert=lambda msg, **kw: sent.append((msg, kw)),
    )
    # Monday 2026-12-07 08:50 ET, token already dead.
    ts = _at("2026-12-07T08:50:00").timestamp()
    gui_mod.MarketAdvisorGUI._maybe_etrade_preopen_reauth_nag(s, ts)
    assert len(sent) == 1
    assert "before midnight" in sent[0][0]
    assert sent[0][1]["prefix"] == "[REAUTH]"
