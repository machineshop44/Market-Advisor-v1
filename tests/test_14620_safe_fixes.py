"""Tests for Jan 1, 2027 safe audit fixes:
1. Robinhood crypto idempotent order submission (reuse ref_id, reconcile before retry,
   fail closed with 'order state unknown' instead of blind re-firing).
2. Exact dependency pins in requirements.txt and requirements-mcp.txt, plus Windows tzdata.
3. Loud WARNING logs on timezone fallback paths.
4. Money-path warning logging (ticker + order_id context) in broker.py confirm/balance paths.
"""
import logging
import os
import re
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC = os.path.join(ROOT, "Src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import broker  # noqa: E402
import etrade_client  # noqa: E402
import pdt_guard  # noqa: E402
import profit_lock  # noqa: E402


def _make_fake_rh(orders_result=None, orders_exc=None, quote=None, crypto_positions_exc=None):
    """Build a lightweight fake robin_stocks module without requiring robin_stocks installed."""
    orders_ns = SimpleNamespace()
    if orders_exc is not None:
        orders_ns.get_all_crypto_orders = MagicMock(side_effect=orders_exc)
    else:
        orders_ns.get_all_crypto_orders = MagicMock(return_value=orders_result)
    orders_ns.get_crypto_order_info = MagicMock(side_effect=RuntimeError("rh poll boom"))
    orders_ns.get_stock_order_info = MagicMock(side_effect=RuntimeError("rh stock poll boom"))

    crypto_ns = SimpleNamespace()
    crypto_ns.get_crypto_quote = MagicMock(
        return_value=quote if quote is not None else {"ask_price": "100.0", "bid_price": "99.9"}
    )
    if crypto_positions_exc is not None:
        crypto_ns.get_crypto_positions = MagicMock(side_effect=crypto_positions_exc)
    else:
        crypto_ns.get_crypto_positions = MagicMock(return_value=[])

    return SimpleNamespace(orders=orders_ns, crypto=crypto_ns)


# ---------------------------------------------------------------------------
# 1. Robinhood crypto idempotent order submission
# ---------------------------------------------------------------------------

def test_rh_crypto_reuses_same_ref_id_on_confirmed_not_found_retry(monkeypatch):
    """When first call returns None and broker order list confirms no match, retry ONCE with SAME ref_id."""
    adapter = broker.RobinhoodAdapter()
    adapter.is_connected = True
    fake_r = _make_fake_rh(orders_result=[{"id": "other-1", "ref_id": "unrelated"}])
    monkeypatch.setattr(broker, "r", fake_r)
    monkeypatch.setattr(broker.time, "sleep", lambda _s: None)

    seen_ref_ids = []

    def fake_market_order(side, ticker, qty_str, collar_pct=0.0, ref_id=None):
        seen_ref_ids.append(ref_id)
        if len(seen_ref_ids) == 1:
            return None
        return {"id": "ord-retry-ok", "ref_id": ref_id, "state": "filled"}

    adapter._rh_crypto_market_order = fake_market_order
    res, unknown = adapter._rh_submit_crypto_market_order_safe("buy", "BTC", "0.001")

    assert unknown is False
    assert res["id"] == "ord-retry-ok"
    assert len(seen_ref_ids) == 2
    assert seen_ref_ids[0] is not None
    assert seen_ref_ids[0] == seen_ref_ids[1]


def test_rh_crypto_reconciles_existing_order_and_skips_retry(monkeypatch, caplog):
    """If RH accepted the order before timing out (None), reconcile by ref_id and DO NOT retry."""
    adapter = broker.RobinhoodAdapter()
    adapter.is_connected = True
    captured_ref = {}

    def fake_market_order(side, ticker, qty_str, collar_pct=0.0, ref_id=None):
        captured_ref["id"] = ref_id
        return None

    def fake_get_all_crypto_orders():
        return [{"id": "ord-existing-99", "ref_id": captured_ref["id"], "state": "filled"}]

    fake_r = _make_fake_rh()
    fake_r.orders.get_all_crypto_orders = MagicMock(side_effect=fake_get_all_crypto_orders)
    monkeypatch.setattr(broker, "r", fake_r)
    monkeypatch.setattr(broker.time, "sleep", lambda _s: None)

    mock_order = MagicMock(side_effect=fake_market_order)
    adapter._rh_crypto_market_order = mock_order

    with caplog.at_level(logging.WARNING, logger=broker.__name__):
        res, unknown = adapter._rh_submit_crypto_market_order_safe("buy", "ETH", "0.05")

    assert unknown is False
    assert res["id"] == "ord-existing-99"
    assert mock_order.call_count == 1  # Never re-fired!
    assert "reconciled existing order" in caplog.text


def test_rh_crypto_reconcile_failure_returns_unknown_without_retry(monkeypatch, caplog):
    """If order reconciliation fails after None, fail closed as order state unknown and DO NOT retry."""
    adapter = broker.RobinhoodAdapter()
    adapter.is_connected = True
    fake_r = _make_fake_rh(orders_exc=RuntimeError("network down"))
    monkeypatch.setattr(broker, "r", fake_r)
    monkeypatch.setattr(broker.time, "sleep", lambda _s: None)

    mock_order = MagicMock(return_value=None)
    adapter._rh_crypto_market_order = mock_order

    with caplog.at_level(logging.WARNING, logger=broker.__name__):
        res, unknown = adapter._rh_submit_crypto_market_order_safe("sell", "SOL", "1.0")

    assert res is None
    assert unknown is True
    assert mock_order.call_count == 1  # Must NOT retry when reconciliation fails
    assert "order state unknown" in caplog.text.lower()


def test_rh_crypto_buy_and_sell_return_order_state_unknown(monkeypatch):
    """End-to-end: place_buy_order and place_sell_order return Fail: Order state unknown."""
    adapter = broker.RobinhoodAdapter()
    adapter.is_connected = True
    fake_r = _make_fake_rh(orders_exc=RuntimeError("timeout"))
    monkeypatch.setattr(broker, "r", fake_r)
    monkeypatch.setattr(broker.time, "sleep", lambda _s: None)
    adapter._get_crypto_order_limits = MagicMock(return_value=(0.0001, 0.0001))
    adapter._rh_crypto_market_order = MagicMock(return_value=None)

    buy_msg, spent, buy_oid = adapter.place_buy_order("BTC", "Crypto", 100.0, 20.0, 0.0, False)
    assert "order state unknown" in buy_msg.lower()
    assert spent == 0.0
    assert buy_oid is None
    assert adapter._rh_crypto_market_order.call_count == 1

    adapter._rh_crypto_market_order.reset_mock()
    sell_msg, sell_oid = adapter.place_sell_order("BTC", "Crypto", 100.0, 0.2, 0.0, False)
    assert "order state unknown" in sell_msg.lower()
    assert sell_oid is None
    assert adapter._rh_crypto_market_order.call_count == 1


# ---------------------------------------------------------------------------
# 2. Pinned requirements & Windows tzdata
# ---------------------------------------------------------------------------

def test_requirements_are_exact_pinned_and_include_win32_tzdata():
    req_path = os.path.join(ROOT, "requirements.txt")
    mcp_path = os.path.join(ROOT, "requirements-mcp.txt")

    with open(req_path, encoding="utf-8") as f:
        req_lines = [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]
    with open(mcp_path, encoding="utf-8") as f:
        mcp_lines = [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]

    assert req_lines, "requirements.txt should not be empty"
    assert mcp_lines, "requirements-mcp.txt should not be empty"

    for ln in req_lines + mcp_lines:
        pkg_part = ln.split(";", 1)[0].strip()
        assert "==" in pkg_part, f"Unpinned requirement: {ln}"
        assert ">=" not in pkg_part and "<=" not in pkg_part, f"Range pin not allowed: {ln}"

    tz_lines = [ln for ln in req_lines if ln.lower().startswith("tzdata==")]
    assert len(tz_lines) == 1, "tzdata must be pinned in requirements.txt"
    assert "sys_platform == 'win32'" in tz_lines[0] or 'sys_platform == "win32"' in tz_lines[0]


# ---------------------------------------------------------------------------
# 3. Loud timezone fallback logging
# ---------------------------------------------------------------------------

def test_pdt_guard_logs_loudly_on_tz_fallback(monkeypatch, caplog):
    monkeypatch.setattr(pdt_guard, "ZoneInfo", None)
    with caplog.at_level(logging.WARNING, logger=pdt_guard.__name__):
        dt = pdt_guard._et_now(1700000000.0)
    assert dt is not None
    assert "tzdata" in caplog.text.lower()


def test_profit_lock_logs_loudly_on_tz_fallback(monkeypatch, caplog):
    monkeypatch.setattr(profit_lock, "ZoneInfo", None)
    with caplog.at_level(logging.WARNING, logger=profit_lock.__name__):
        day = profit_lock._day_key(1700000000.0)
    assert len(day) == 10
    assert "tzdata" in caplog.text.lower()


def test_etrade_client_midnight_logs_loudly_on_tz_fallback(caplog):
    with patch("zoneinfo.ZoneInfo", side_effect=KeyError("America/New_York")):
        with caplog.at_level(logging.WARNING, logger=etrade_client.__name__):
            ts = etrade_client.midnight_et_epoch(1700000000.0)
    assert ts == pytest.approx(1700000000.0 + 24 * 3600)
    assert "tzdata" in caplog.text.lower()


# ---------------------------------------------------------------------------
# 4. Money-path warning logging in broker.py
# ---------------------------------------------------------------------------

def test_rh_confirm_order_logs_warning_with_context(monkeypatch, caplog):
    adapter = broker.RobinhoodAdapter()
    fake_r = _make_fake_rh()
    monkeypatch.setattr(broker, "r", fake_r)
    monkeypatch.setattr(broker.time, "sleep", lambda _s: None)

    ticks = iter([100.0, 100.1, 102.0])
    monkeypatch.setattr(broker.time, "time", lambda: next(ticks, 102.0))

    with caplog.at_level(logging.WARNING, logger=broker.__name__):
        ok, state = adapter.confirm_order("rh-ord-77", is_crypto=True, timeout_sec=1, ticker="BTC")

    assert ok is False
    assert state == "unknown"
    assert "rh-ord-77" in caplog.text
    assert "BTC" in caplog.text


def test_cb_confirm_order_logs_warning_with_context(monkeypatch, caplog):
    adapter = broker.CoinbaseAdapter()
    adapter.client = SimpleNamespace(get_order=MagicMock(side_effect=RuntimeError("cb 503")))
    monkeypatch.setattr(broker.time, "sleep", lambda _s: None)

    ticks = iter([100.0, 100.1, 102.0])
    monkeypatch.setattr(broker.time, "time", lambda: next(ticks, 102.0))

    with caplog.at_level(logging.WARNING, logger=broker.__name__):
        ok, state = adapter.confirm_order("cb-ord-42", is_crypto=True, timeout_sec=1, ticker="ETH")

    assert ok is False
    assert state == "unknown"
    assert "cb-ord-42" in caplog.text
    assert "ETH" in caplog.text


def test_rh_balance_helpers_log_warning_and_preserve_return(monkeypatch, caplog):
    adapter = broker.RobinhoodAdapter()
    fake_r = _make_fake_rh(crypto_positions_exc=RuntimeError("session expired"))
    monkeypatch.setattr(broker, "r", fake_r)

    with caplog.at_level(logging.WARNING, logger=broker.__name__):
        bal = adapter.dust_balance("DOGE", is_crypto=True)
        qty = adapter._live_sellable_qty("DOGE", is_crypto=True)

    assert bal is None
    assert qty is None
    assert "DOGE" in caplog.text
    assert "session expired" in caplog.text
