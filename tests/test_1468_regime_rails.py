"""1.46.8 daily-regime rails: crypto bear gate, vol sizing, SPY gate, paper dip watch, maker stats."""
import json
import os
import time
from types import SimpleNamespace

import pytest

import regime_daily as rd
import scoring


def _snap(close, sma200=100.0, vol30=0.5):
    return {"symbol": "X", "close": close, "sma20": close, "sma50": close, "sma200": sma200, "vol30": vol30}


# ------------------------------------------------------------------ crypto trend gate
def test_crypto_gate_blocks_below_200d():
    ok, why = rd.crypto_daily_trend_ok({}, snap_fn=lambda: _snap(90))
    assert not ok and "bear regime" in why and "200d" in why


def test_crypto_gate_allows_above_200d_and_equal():
    assert rd.crypto_daily_trend_ok({}, snap_fn=lambda: _snap(120))[0]
    assert rd.crypto_daily_trend_ok({}, snap_fn=lambda: _snap(100))[0]


def test_crypto_gate_fails_open_without_data():
    assert rd.crypto_daily_trend_ok({}, snap_fn=lambda: None)[0]
    assert rd.crypto_daily_trend_ok({}, snap_fn=lambda: {"close": 1, "sma200": None})[0]


def test_crypto_gate_can_be_disabled():
    ok, _ = rd.crypto_daily_trend_ok({"crypto_daily_trend_gate": False}, snap_fn=lambda: _snap(50))
    assert ok


# ------------------------------------------------------------------ vol sizing
def test_vol_mult_scales_down_with_floor():
    m, why = rd.crypto_vol_size_mult({}, snap_fn=lambda: _snap(1, vol30=0.50))
    assert abs(m - 0.8) < 1e-9 and "vol" in why
    m, _ = rd.crypto_vol_size_mult({}, snap_fn=lambda: _snap(1, vol30=2.0))
    assert m == 0.5  # floor


def test_vol_mult_noop_when_calm_disabled_or_no_data():
    assert rd.crypto_vol_size_mult({}, snap_fn=lambda: _snap(1, vol30=0.30)) == (1.0, "")
    assert rd.crypto_vol_size_mult({"crypto_vol_target_enabled": False}, snap_fn=lambda: _snap(1, vol30=2.0)) == (1.0, "")
    assert rd.crypto_vol_size_mult({}, snap_fn=lambda: None) == (1.0, "")


# ------------------------------------------------------------------ equity gate
def test_equity_gate_default_off_and_optional_block():
    assert rd.equity_daily_trend_ok({}, snap_fn=lambda: _snap(90))[0]  # default OFF
    on = {"equity_daily_trend_gate": True}
    ok, why = rd.equity_daily_trend_ok(on, snap_fn=lambda: _snap(90))
    assert not ok and "SPY" in why
    assert rd.equity_daily_trend_ok(on, snap_fn=lambda: _snap(110))[0]
    assert rd.equity_daily_trend_ok(on, snap_fn=lambda: None)[0]


# ------------------------------------------------------------------ snapshot + cache
def _series(n, start=100.0, step=0.0):
    return [start + i * step for i in range(n)]


@pytest.mark.real_daily_regime  # opt out of the offline stub; this test injects its own fetch
def test_trend_snapshot_math_and_cache_fallback():
    rd._cache.clear()
    calls = {"n": 0}

    def fetch(sym, period):
        calls["n"] += 1
        return _series(260, 100.0, 1.0)

    s = rd.trend_snapshot("BTC-USD", fetch=fetch, now=1000.0)
    assert s["close"] == 359.0
    assert abs(s["sma200"] - sum(_series(260, 100.0, 1.0)[-200:]) / 200) < 1e-9
    assert s["vol30"] > 0
    rd.trend_snapshot("BTC-USD", fetch=fetch, now=1100.0)
    assert calls["n"] == 1  # served from cache

    def boom(sym, period):
        raise RuntimeError("yahoo down")

    # stale (<24h) copy beats a failed fetch; beyond 24h → None
    assert rd.trend_snapshot("BTC-USD", fetch=boom, now=1000.0 + 7200)["close"] == 359.0
    assert rd.trend_snapshot("BTC-USD", fetch=boom, now=1000.0 + 90000) is None
    rd._cache.clear()


# ------------------------------------------------------------------ scoring integration
def test_fee_gate_blocks_new_crypto_below_btc_200d(monkeypatch):
    monkeypatch.setattr(rd, "trend_snapshot", lambda symbol, **k: _snap(80))
    ok, why = scoring.new_entry_clears_fees_ok(
        "COINBASE", "ETH", 200.0, is_crypto=True, asset_type="cryptocurrency",
        equity=500.0, settings={},
    )
    assert not ok and "bear regime" in why


def test_fee_gate_gate_off_falls_through_to_fee_logic(monkeypatch):
    monkeypatch.setattr(rd, "trend_snapshot", lambda symbol, **k: _snap(80))
    ok, why = scoring.new_entry_clears_fees_ok(
        "COINBASE", "ETH", 60.0, is_crypto=True, asset_type="cryptocurrency",
        equity=500.0, settings={"crypto_daily_trend_gate": False},
    )
    assert not ok and "Fee gate" in why  # normal fee bar, not the regime message


def test_equity_entries_untouched_by_crypto_gate(monkeypatch):
    monkeypatch.setattr(rd, "trend_snapshot", lambda symbol, **k: _snap(80))
    ok, why = scoring.new_entry_clears_fees_ok(
        "ROBINHOOD", "AAPL", 90.0, is_crypto=False, asset_type="stock", equity=500.0, settings={},
    )
    assert "bear regime" not in (why or "")


def test_entry_regime_equity_spy_gate_optional(monkeypatch):
    monkeypatch.setattr(rd, "trend_snapshot", lambda symbol, **k: _snap(80))
    ok, why = scoring.entry_regime_ok(
        is_crypto=False, posture="balanced", ticker="AAPL", settings={"equity_daily_trend_gate": True},
    )
    assert not ok and "Equity bear regime" in why
    # default OFF: the daily gate must not be the reason
    ok2, why2 = scoring.entry_regime_ok(is_crypto=False, posture="balanced", ticker="AAPL", settings={})
    assert "Equity bear regime" not in (why2 or "")
    # BTC-proxy equities are not judged by SPY
    ok3, why3 = scoring.entry_regime_ok(
        is_crypto=False, posture="balanced", ticker="IBIT", settings={"equity_daily_trend_gate": True},
    )
    assert "Equity bear regime" not in (why3 or "")


# ------------------------------------------------------------------ dip watch (paper only)
def _hourly(last, prior24):
    v = [prior24] * 30
    v[-25] = prior24
    v[-1] = last
    return v


def test_dip_watch_records_flush_once_and_settles(tmp_path):
    path = str(tmp_path / "dip.json")
    t0 = 1_000_000.0
    series = {"SOL": _hourly(80.0, 100.0), "ETH": _hourly(99.0, 100.0)}  # SOL -20%, ETH -1%
    notes = rd.dip_watch_tick({}, universe=("SOL", "ETH"), now=t0, fetch_hourly=lambda u: series,
                              state_path=path, force=True)
    assert len(notes) == 1 and "SOL" in notes[0] and "no order placed" in notes[0]
    # same flush again → no duplicate
    notes2 = rd.dip_watch_tick({}, universe=("SOL", "ETH"), now=t0 + 3600, fetch_hourly=lambda u: series,
                               state_path=path, force=True)
    assert notes2 == []
    # after 3 days it settles at the then-current price
    later = {"SOL": [88.0] * 30, "ETH": [100.0] * 30}
    notes3 = rd.dip_watch_tick({}, universe=("SOL", "ETH"), now=t0 + 3 * 86400 + 60,
                               fetch_hourly=lambda u: later, state_path=path, force=True)
    assert any("settled" in n and "+10.00%" in n for n in notes3)
    summ = rd.dip_summary(path)
    assert summ["settled"] == 1 and summ["verdict"] == "insufficient"
    assert abs(summ["mean_gross"] - 0.10) < 1e-9
    assert abs(summ["mean_net_taker"] - (0.10 - 0.018)) < 1e-9


def test_dip_watch_throttle_disable_and_no_orders(tmp_path):
    path = str(tmp_path / "dip.json")
    series = {"SOL": _hourly(80.0, 100.0)}
    assert rd.dip_watch_tick({"crypto_dip_watch": False}, now=1.0, fetch_hourly=lambda u: series,
                             state_path=path, force=True) == []
    rd.dip_watch_tick({}, universe=("SOL",), now=5000.0, fetch_hourly=lambda u: series, state_path=path)
    # within 30 minutes and not forced → throttled
    assert rd.dip_watch_tick({}, universe=("SOL",), now=5100.0, fetch_hourly=lambda u: {"SOL": _hourly(50.0, 100.0)},
                             state_path=path) == []
    # fetch failure never raises
    def boom(u):
        raise RuntimeError("net")
    assert rd.dip_watch_tick({}, now=9_999_999.0, fetch_hourly=boom, state_path=path) == []


def test_dip_summary_verdict_needs_thirty(tmp_path):
    path = str(tmp_path / "dip.json")
    good = [{"sym": "X", "ts": 1.0, "px": 1.0, "ret": 0.05} for _ in range(30)]
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"open": [], "done": good, "last_tick": 0}, f)
    assert rd.dip_summary(path)["verdict"] == "edge"
    bad = [{"sym": "X", "ts": 1.0, "px": 1.0, "ret": 0.01} for _ in range(30)]
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"open": [], "done": bad, "last_tick": 0}, f)
    assert rd.dip_summary(path)["verdict"] == "no_edge"  # +1% gross < 1.8% taker round trip


def test_regime_module_places_no_orders():
    src = open(rd.__file__, encoding="utf-8").read()
    for banned in ("place_buy_order", "place_sell_order", "market_order", "limit_order"):
        assert banned not in src


# ------------------------------------------------------------------ settings + wording
def test_defaults_and_example_agree():
    here = os.path.dirname(rd.__file__)
    ex = json.load(open(os.path.join(here, "settings.example.json"), encoding="utf-8"))
    assert ex["pdt_guard_enabled"] is False  # PDT retired 2026-06-04
    assert ex["crypto_daily_trend_gate"] is True and ex["equity_daily_trend_gate"] is False
    assert ex["max_entry_spread_pct_stock"] == 0.35
    gui_src = open(os.path.join(here, "gui.py"), encoding="utf-8").read()
    for key in ("crypto_daily_trend_gate", "crypto_vol_target_enabled", "crypto_dip_watch",
                "equity_daily_trend_gate"):
        assert f'"{key}"' in gui_src


def test_advisor_prompt_says_all_day_trader():
    import desk_advisor_ai as ai

    src = open(ai.__file__, encoding="utf-8").read()
    assert "beginner retail day-trader" not in src
    assert "all-day trader" in src


# ------------------------------------------------------------------ maker fill counters
def test_maker_fill_stats_counts():
    import broker

    ns = SimpleNamespace()
    assert broker.CoinbaseAdapter.maker_fill_stats(ns)["fill_rate"] is None
    for k in ("attempts", "attempts", "attempts", "filled", "partial", "unfilled"):
        broker.CoinbaseAdapter._maker_count(ns, k)
    st = broker.CoinbaseAdapter.maker_fill_stats(ns)
    assert st["attempts"] == 3 and st["filled"] == 1 and st["partial"] == 1 and st["unfilled"] == 1
    assert abs(st["fill_rate"] - 2 / 3) < 1e-9
