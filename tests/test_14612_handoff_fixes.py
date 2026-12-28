"""1.46.12 handoff: case-insensitive sell failures, no BIG WIN on errors,
E*TRADE error 30 deferral, and a cache-only crypto throttle on the UI thread."""
import os
import time

import pytest

import auto_cycle as ac
import regime_daily as rd
import scoring

ROOT = os.path.dirname(os.path.dirname(__file__))


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


# ------------------------------------------------------------------ sell / buy status
@pytest.mark.parametrize(
    "status",
    [
        "E*TRADE sell error: E*TRADE POST /orders/place failed (400): [30] Extended Hours Disclosure was not signed.",
        "E*TRADE buy error: timed out",
        "Preview failed: {'Error': 'nope'}",
        "Buy execution error: boom",
        "Fail: broker rejected",
        "REJECTED by venue",
    ],
)
def test_error_and_failed_statuses_are_failures(status):
    assert ac.order_status_is_failure(status)
    assert not ac.order_status_accepted(status)
    assert ac.sell_status_should_backoff(status)


@pytest.mark.parametrize(
    "status",
    [
        "E*TRADE Sell Filled (LIMIT 2 AMC)",
        "Sell-All Filled (3)",
        "[PAPER] Sold 1.5 F",
        "E*TRADE Sell submitted pending fill (LIMIT 2 AMC; OPEN)",
    ],
)
def test_fills_and_working_orders_are_not_failures(status):
    assert not ac.order_status_is_failure(status)
    assert ac.order_status_accepted(status)
    assert not ac.sell_status_should_backoff(status)


def test_skipped_is_not_accepted_and_disclosure_skip_backs_off():
    st = (
        "Skipped: E*TRADE extended-hours disclosure unsigned (error 30) — "
        "defer until REGULAR"
    )
    assert ac.order_status_is_skipped(st)
    assert not ac.order_status_accepted(st)
    assert ac.sell_status_should_backoff(st)
    assert ac.buy_status_should_backoff(st)


def test_gui_sell_ok_and_big_win_use_the_shared_check():
    g = _read("Src", "gui.py")
    assert '"Fail" not in' not in g
    assert '"Fail" in' not in g
    assert "order_status_accepted" in g
    assert "order_status_is_failure(status)" in g
    # BIG WIN is gated on a non-failure status, not only on the ok flag.
    win = g.split("BIG WIN SELL", 1)[0][-1800:]
    assert "order_status_is_failure" in win


def test_working_order_book_rejects_lowercase_failed():
    import working_orders as wo
    assert wo.should_book_fill("E*TRADE Buy Filled (MARKET 1 A)", spent=10) is True
    assert wo.should_book_fill("Preview failed: x", spent=10) is False
    assert wo.should_book_fill("E*TRADE buy error: failed (400)", spent=10) is False


# ------------------------------------------------------------------ E*TRADE error 30
def test_error_30_detector():
    import etrade_broker as etb
    from etrade_client import ETradeAPIError

    err = ETradeAPIError(
        "E*TRADE POST /orders/preview failed (400): [30] Extended Hours Disclosure was not signed.",
        status_code=400,
        body="<Error><code>30</code><message>Extended Hours Disclosure was not signed.</message></Error>",
    )
    assert etb.etrade_extended_disclosure_unsigned(err)
    assert not etb.etrade_extended_disclosure_unsigned("E*TRADE sell error: timeout")
    assert not etb.etrade_extended_disclosure_unsigned("[1037] shares reserved")


def _et_adapter():
    import etrade_broker as etb
    from unittest.mock import MagicMock

    et = etb.ETradeAdapter()
    et.is_connected = True
    et.environment = "sandbox"
    et.live_trading_enabled = True
    et.account_id_key = "acct"
    et.client = MagicMock()
    et.client.preview_equity_order.return_value = {"PreviewIds": {"previewId": 1}}
    et.client.place_equity_order.return_value = {"OrderIds": {"orderId": 99}}
    et.confirm_order = MagicMock(return_value=(True, "EXECUTED"))
    return et


def test_error_30_latches_and_later_extended_orders_skip_without_calling_api():
    from unittest.mock import patch
    from etrade_client import ETradeAPIError

    et = _et_adapter()
    et.client.preview_equity_order.side_effect = ETradeAPIError(
        "E*TRADE POST /orders/preview failed (400): [30] Extended Hours Disclosure was not signed.",
        status_code=400,
        body="<code>30</code><message>Extended Hours Disclosure was not signed.</message>",
    )
    with patch.object(et, "get_live_price", return_value=40.0):
        status, spent, oid = et.place_buy_order(
            "SMCI", "stock", 40.0, 80.0, 0.0, True,
            market_hours="extended_hours", session_label="EXTENDED",
        )
    assert "disclosure unsigned" in status and status.startswith("Skipped")
    assert spent == 0.0 and oid is None
    assert et._ext_disclosure_unsigned is True
    calls_after_first = et.client.preview_equity_order.call_count

    with patch.object(et, "get_live_price", return_value=40.0):
        status2, _, _ = et.place_buy_order(
            "SMCI", "stock", 40.0, 80.0, 0.0, True,
            market_hours="extended_hours", session_label="EXTENDED",
        )
        sell_st, sell_oid = et.place_sell_order(
            "SMCI", "stock", 40.0, 2, 0.0, True,
            market_hours="extended_hours", session_label="EXTENDED",
        )
    assert status2.startswith("Skipped") and "REGULAR" in status2
    assert sell_st.startswith("Skipped") and sell_oid is None
    # No further preview/place while the disclosure stays unsigned.
    assert et.client.preview_equity_order.call_count == calls_after_first

    # Regular session still places.
    et.client.preview_equity_order.side_effect = None
    et.client.preview_equity_order.return_value = {"PreviewIds": {"previewId": 1}}
    with patch.object(et, "get_live_price", return_value=40.0):
        reg, spent, _ = et.place_buy_order(
            "SMCI", "stock", 40.0, 80.0, 0.0, False,
            market_hours="regular_hours", session_label="REGULAR",
        )
    assert "Filled" in reg and spent > 0


def test_login_clears_the_disclosure_latch():
    et = _et_adapter()
    et._ext_disclosure_unsigned = True
    et._ext_disclosure_logged = True
    et.logout()
    assert et._ext_disclosure_unsigned is False


# ------------------------------------------------------------------ UI-thread lag
@pytest.mark.real_daily_regime
def test_cache_only_throttle_never_fetches_yahoo(monkeypatch):
    scoring._scan_futile_cache.clear()
    rd._cache.pop(("BTC-USD", "2y"), None)

    def boom(*_a, **_k):
        raise AssertionError("Yahoo fetch on the UI-thread throttle path")

    monkeypatch.setattr(rd, "_default_fetch", boom)
    futile, _why = scoring.crypto_scan_futile(
        "ROBINHOOD", {}, equity=130.0, cache_only=True,
    )
    # Cold cache is unknown, not a reason to fetch. Fee bar may still say futile.
    assert isinstance(futile, bool)
    scoring._scan_futile_cache.clear()


@pytest.mark.real_daily_regime
def test_cache_only_throttle_sees_cached_btc_bear(monkeypatch):
    scoring._scan_futile_cache.clear()
    vals = [100.0] * 249 + [60.0]
    rd._cache[("BTC-USD", "2y")] = (time.time(), vals)

    def boom(*_a, **_k):
        raise AssertionError("Yahoo fetch on the UI-thread throttle path")

    monkeypatch.setattr(rd, "_default_fetch", boom)
    try:
        futile, why = scoring.crypto_scan_futile(
            "COINBASE", {}, equity=130.0, cache_only=True,
        )
        assert futile and "200d" in why
    finally:
        rd._cache.pop(("BTC-USD", "2y"), None)
        scoring._scan_futile_cache.clear()


def test_yahoo_daily_fetch_returns_within_hard_cap(monkeypatch):
    monkeypatch.setattr(rd, "_FETCH_HARD_SEC", 0.3)

    class _Slow:
        def history(self, **_k):
            time.sleep(2.0)
            raise AssertionError("fetch should have been cut off")

    class _YF:
        def Ticker(self, _sym):
            return _Slow()

    import scoring as sc
    monkeypatch.setattr(sc, "_get_yf", lambda: _YF())
    t0 = time.time()
    out = rd._default_fetch("BTC-USD", "2y")
    assert out == []
    assert time.time() - t0 < 1.5


def test_director_tick_does_not_call_balances_without_cache():
    g = _read("Src", "gui.py")
    tick = g.split("def director_tick", 1)[1].split("def ", 1)[0]
    assert "prefer_cache=True" in tick
    assert "cache_only=True" in tick
    assert "warm_btc_cache_async" in tick
