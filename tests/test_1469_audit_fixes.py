"""1.46.9 full-app audit fixes: HALT clears advisor queue, BP prefilter matches sizing,
slot gate stays in step, crypto 200d gate visible on Home chip."""
import os
import time

import pytest

import regime_daily as rd
import scoring
import trader_context as tc

SRC = os.path.join(os.path.dirname(os.path.dirname(__file__)), "Src")


def _read(name):
    with open(os.path.join(SRC, name), encoding="utf-8") as fh:
        return fh.read()


# ------------------------------------------------------------------ HALT vs advisor queue
def test_panic_halt_rejects_pending_advisor_proposals():
    src = _read("gui.py")
    body = src.split("def panic_halt_all", 1)[1].split("def _panic_halt_followup", 1)[0]
    assert "reject_all" in body, "HALT must clear pending advisor proposals"


# ------------------------------------------------------------------ slot gate
def test_new_position_bumps_slot_count_after_buy():
    src = _read("gui.py")
    assert "slot_count = int(slot_count) + 1" in src


# ------------------------------------------------------------------ BP prefilter
def test_micro_book_prefilter_uses_full_deploy_util():
    # $5.60 book: 88% = $4.93 < $5 min (old behaviour dropped it pre-rank);
    # micro full-deploy util is 98% = $5.49 -> affordable.
    ok, why = scoring.buy_candidate_affordable(
        buying_power=5.60, price=1.0, is_crypto=False, broker_id="E*TRADE",
        equity=5.60, settings={"min_trade_dollars": 5.0},
    )
    assert ok, why


def test_prefilter_respects_auto_scale_off():
    ok, _ = scoring.buy_candidate_affordable(
        buying_power=5.60, price=1.0, is_crypto=False, broker_id="E*TRADE",
        equity=5.60, settings={"min_trade_dollars": 5.0, "auto_scale_growth": False},
    )
    assert not ok


def test_big_book_prefilter_unchanged():
    ok, _ = scoring.buy_candidate_affordable(
        buying_power=5.60, price=1.0, is_crypto=False, broker_id="E*TRADE",
        equity=5000.0, settings={"min_trade_dollars": 5.0},
    )
    assert not ok  # 88% of $5.60 < $5


# ------------------------------------------------------------------ Home chip
def _seed_btc(last, base=100.0):
    vals = [base] * 249 + [last]
    rd._cache[("BTC-USD", "2y")] = (time.time(), vals)


@pytest.mark.real_daily_regime
def test_chip_shows_crypto_bear_gate_amber():
    try:
        _seed_btc(60.0)
        ctx = {
            "broker": "Coinbase", "posture": "balanced", "supports_crypto": True,
            "crypto_gate_on": True, "regime": {"equity_ok": True, "crypto_ok": True},
        }
        label, tip, color = tc.format_regime_chip(ctx)
        assert "200d" in label and color == "#EF6C00"
        assert "Stocks are unaffected" in tip
    finally:
        rd._cache.pop(("BTC-USD", "2y"), None)


@pytest.mark.real_daily_regime
def test_chip_green_when_btc_above_200d_or_gate_off():
    try:
        _seed_btc(150.0)
        ctx = {"broker": "Coinbase", "posture": "balanced", "supports_crypto": True,
               "crypto_gate_on": True, "regime": {"equity_ok": True, "crypto_ok": True}}
        assert tc.format_regime_chip(ctx)[2] == "#2E7D32"
        _seed_btc(60.0)
        ctx["crypto_gate_on"] = False
        assert tc.format_regime_chip(ctx)[2] == "#2E7D32"
    finally:
        rd._cache.pop(("BTC-USD", "2y"), None)


@pytest.mark.real_daily_regime
def test_gate_status_is_cache_only_never_fetches(monkeypatch):
    rd._cache.pop(("BTC-USD", "2y"), None)

    def boom(*a, **k):
        raise AssertionError("network touched from UI helper")

    monkeypatch.setattr(rd, "_default_fetch", boom)
    assert rd.crypto_gate_status({})["state"] == "unknown"
