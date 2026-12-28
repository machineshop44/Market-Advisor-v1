"""1.46.11: the five research-backed decisions (ET hold-with-stop, cost-aware stale exit,
rotation no looser than entry, futile-crypto-scan throttle, slots from free buying power; leftover under the minimum is already absorbed by the BP-slot cap\nand micro full-deploy, so there is no separate fold step)."""
import os
import time

import auto_cycle
import scoring

ROOT = os.path.dirname(os.path.dirname(__file__))


def _read(*p):
    with open(os.path.join(ROOT, *p), encoding="utf-8") as fh:
        return fh.read()


# ------------------------------------------------------------------ 1. ET hold-with-stop
def _et(ticker="XYZ", **kw):
    base = dict(price=10.0, avg_cost=9.98, has_broker_stop=True, earnings_next=False, settings={})
    base.update(kw)
    return auto_cycle.et_eod_overnight_decision(ticker, **base)


def test_et_small_winner_holds_overnight():
    assert _et()[0] == "hold"  # +0.2% used to flatten (bar was +0.5%)


def test_et_loss_inside_guard_holds_but_past_guard_flattens():
    assert _et(price=9.80, avg_cost=10.0)[0] == "hold"           # -2.0%
    action, why = _et(price=9.50, avg_cost=10.0)                  # -5.0%
    assert action == "flatten" and "hold bar" in why


def test_et_guards_still_flatten_gap_names_and_unstopped_and_earnings():
    a, why = _et("NOK")
    assert a == "flatten" and "gap" in why
    assert _et(has_broker_stop=False)[0] == "flatten"
    assert _et(earnings_next=True)[0] == "flatten"
    a, why = _et(price=1.50, avg_cost=1.49)
    assert a == "flatten" and "sub-$" in why


def test_et_gap_symbol_list_is_a_setting():
    assert auto_cycle.et_gap_risk_symbols({}) == set(auto_cycle.ET_GAP_RISK_DEFAULT)
    assert auto_cycle.et_gap_risk_symbols({"et_overnight_gap_risk_symbols": ""}) == set()
    assert _et("NOK", settings={"et_overnight_gap_risk_symbols": ""})[0] == "hold"
    assert auto_cycle.et_gap_risk_symbols({"et_overnight_gap_risk_symbols": "abc, DEF"}) == {"ABC", "DEF"}


def test_et_hold_defaults_agree_between_gui_and_example():
    import json
    ex = json.loads(_read("Src", "settings.example.json"))
    g = _read("Src", "gui.py")
    assert ex["et_overnight_hold_min_roi_pct"] == -3.5
    assert '"et_overnight_hold_min_roi_pct": -3.5' in g
    assert ex["et_overnight_gap_risk_symbols"] == "NOK,PLUG,NIO,SOFI,CIFR"


# ------------------------------------------------------------------ 2. stale exit
def test_stale_threshold_clears_round_trip_plus_one_percent():
    f = scoring.FEE_PROFILES
    rh = scoring.stale_roi_threshold(f["ROBINHOOD_CRYPTO"], "ROBINHOOD", "BTC", "cryptocurrency")
    cb = scoring.stale_roi_threshold(f["COINBASE"], "COINBASE", "BTC", "cryptocurrency")
    st = scoring.stale_roi_threshold(f["ROBINHOOD_STOCK"], "ROBINHOOD", "F", "stock")
    assert abs(rh - (-0.029)) < 1e-9          # 1.9% RT + 1%  (was -1.2%)
    assert abs(cb - (-0.028)) < 1e-9          # 1.8% RT + 1%
    assert abs(st - (-0.015)) < 1e-9          # equities keep -1.5% (already deeper than 0.2%+1%)
    assert rh > f["ROBINHOOD_CRYPTO"]["hard_stop"]  # the hard stop is still the disaster line


def test_stale_crypto_not_sold_at_old_trigger_but_sold_past_new_one():
    tick = "ZZTEST"
    for roi, expect_sell in ((-0.015, False), (-0.035, True)):
        scoring._portfolio_memory.setdefault("ROBINHOOD", {})
        scoring._portfolio_memory["ROBINHOOD"][tick] = {
            "highest": 100.0, "buy_time": time.time() - 200 * 60, "last_eval": time.time(),
        }
        out = scoring.evaluate_holding(
            tick, 100.0, "ROBINHOOD", "cryptocurrency", live_price=100.0 * (1 + roi),
        )
        assert ("Stale" in str(out)) == expect_sell, (roi, out)
    scoring._portfolio_memory["ROBINHOOD"].pop(tick, None)


# ------------------------------------------------------------------ 3. rotation
def test_rotation_slope_not_looser_than_entry_slope():
    entry_stock = scoring.estimated_signal_edge_pct(41.0, is_crypto=False)
    entry_crypto = scoring.estimated_signal_edge_pct(41.0, is_crypto=True)
    for posture in ("balanced", "growth", "aggressive"):
        # the picker caps the posture slope at the entry slope for the candidate's class
        assert min(scoring.opportunity_swap_params(posture)["score_to_edge_pct"], entry_stock) == entry_stock
        assert min(scoring.opportunity_swap_params(posture)["score_to_edge_pct"], entry_crypto) == entry_crypto
    assert "min(edge_per_pt, float(_entry_slope))" in _read("Src", "scoring.py")


def test_crypto_rotation_unreachable_at_entry_slope():
    scoring._portfolio_memory.setdefault("ROBINHOOD", {})
    scoring._portfolio_memory["ROBINHOOD"]["DOGE"] = {
        "highest": 1.0, "buy_time": time.time() - 400 * 60, "last_eval": time.time(),
    }
    fund = scoring.pick_rotation_funding(
        "ETH", 95, True,
        [{"ticker": "DOGE", "price": 1.0, "avg_cost": 1.0, "value": 40.0, "is_crypto": True,
          "shares": 40.0, "asset_type": "cryptocurrency"}],
        posture="aggressive", broker_id="ROBINHOOD", block_reason="max_open",
        score_fn=lambda t, is_crypto=False: 20.0 if t == "DOGE" else 95.0,
        skip_regime_check=True,
    )
    assert fund is None  # a 75-pt gap is 3.0% at 0.0004/pt < 1.25x RT 1.9% + buffer


# ------------------------------------------------------------------ 4. futile crypto scan
def test_scan_futile_when_btc_below_200d(monkeypatch):
    import regime_daily as rd
    scoring._scan_futile_cache.clear()
    monkeypatch.setattr(rd, "crypto_daily_trend_ok", lambda s=None, **k: (False, "DO NOT BUY (bear)"))
    assert scoring.crypto_scan_futile("COINBASE", {})[0] is True
    scoring._scan_futile_cache.clear()


def test_scan_futile_when_max_score_cannot_clear_fee_bar(monkeypatch):
    import regime_daily as rd
    scoring._scan_futile_cache.clear()
    monkeypatch.setattr(rd, "crypto_daily_trend_ok", lambda s=None, **k: (True, ""))
    futile, why = scoring.crypto_scan_futile("ROBINHOOD", {}, equity=130.0)
    assert futile and "fee bar" in why
    scoring._scan_futile_cache.clear()


def test_scan_throttle_can_be_disabled_and_is_cached(monkeypatch):
    import regime_daily as rd
    scoring._scan_futile_cache.clear()
    monkeypatch.setattr(rd, "crypto_daily_trend_ok", lambda s=None, **k: (False, "x"))
    assert scoring.crypto_scan_futile("COINBASE", {"crypto_scan_throttle_when_futile": False}) == (False, "")
    scoring._scan_futile_cache.clear()
    t0 = 1_000_000.0
    assert scoring.crypto_scan_futile("COINBASE", {}, now=t0)[0] is True
    monkeypatch.setattr(rd, "crypto_daily_trend_ok", lambda s=None, **k: (True, ""))
    assert scoring.crypto_scan_futile("COINBASE", {}, now=t0 + 60)[0] is True     # cached 5 min
    scoring._scan_futile_cache.clear()


def test_director_uses_the_throttle_and_keeps_scanning_for_the_shadow_book():
    g = _read("Src", "gui.py")
    assert "crypto_scan_futile(" in g and "crypto_scan_idle_interval_sec" in g
    assert "cache_only=True" in g
    # throttled, not removed: the CRYPTO task is still enqueued on the longer interval
    assert 'task = (broker_name, "CRYPTO")' in g


# ------------------------------------------------------------------ 5. slots from free BP
def _size(bp, equity=1000.0, **kw):
    args = dict(
        equity=equity, buying_power=bp, stop_distance_pct=0.04, alloc_ceiling_pct=0.05,
        min_dollars=5.0, open_count=0, max_open_positions=8,
        target_bp_utilization=0.88, sizing_focus_slots=6, soft_name_equity_frac=0.40,
        risk_pct_per_trade=2.0, max_open_risk_pct=25.0,
    )
    args.update(kw)
    return scoring.risk_sizing_breakdown(**args)


def test_slots_capped_by_free_bp_not_just_focus():
    out = _size(45.0)
    assert out.get("bp_slots_cap") == 2            # $39.6 deployable // $15 ideal = 2
    assert out["trade"] >= 19.0                    # ~$19.8, not ~$6.6 (1/6th)


def test_slots_noop_when_bp_funds_every_slot():
    out = _size(2000.0)
    assert "bp_slots_cap" not in out
