"""Tests for Jan 1, 2027 entry-safety switches + 0b5a3f8 review fixes.

1. block_extended_hours_entries / block_new_entries_after_1600_et:
   both OFF by default (current behavior preserved exactly), entry
   path only (place_buy_order), exits/stops untouched.
2. Robinhood crypto reconciliation hardening: scan the whole order
   list, ref_id match without id is state-unknown (no retry), raised
   exceptions reconcile instead of propagating, poll before retry.
3. Extended-hours fractional buy: unknown outcome fails closed
   instead of falling through to a whole-share limit (audit #3);
   a definitive rejection dict still falls through as before.
4. Money-path log redaction (_safe_exc).
"""
import json
import os
import sys
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC = os.path.join(ROOT, "Src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import broker  # noqa: E402
import entry_safety  # noqa: E402

ET = ZoneInfo("America/New_York")
# Monday Jan 4, 2027 -- a regular session day.
MON = (2027, 1, 4)


def _at(hour, minute=0):
    return datetime(*MON, hour, minute, tzinfo=ET)


EXT_ON = {"block_extended_hours_entries": True}
LATE_ON = {"block_new_entries_after_1600_et": True}


# ---------------------------------------------------------------------------
# 1. Entry-safety switches: defaults preserve current behavior exactly
# ---------------------------------------------------------------------------

def test_both_switches_off_never_blocks():
    for settings in (None, {}, {**EXT_ON, **LATE_ON} | {
        "block_extended_hours_entries": False,
        "block_new_entries_after_1600_et": False,
    }):
        for label in ("REGULAR", "EXTENDED", "OVERNIGHT"):
            blocked, why = entry_safety.entry_safety_block(
                settings, is_crypto=False, session_label=label, now_et=_at(17)
            )
            assert blocked is False and why == ""
        blocked, _ = entry_safety.entry_safety_block(
            settings, is_crypto=True, now_et=_at(23)
        )
        assert blocked is False


def test_extended_hours_switch_blocks_equity_ext_and_overnight_only():
    for label in ("EXTENDED", "OVERNIGHT"):
        blocked, why = entry_safety.entry_safety_block(
            EXT_ON, is_crypto=False, session_label=label, now_et=_at(10)
        )
        assert blocked and "block_extended_hours_entries" in why
    blocked, _ = entry_safety.entry_safety_block(
        EXT_ON, is_crypto=False, session_label="REGULAR", now_et=_at(10)
    )
    assert blocked is False
    # Crypto has no extended-hours session -- exempt from this switch.
    blocked, _ = entry_safety.entry_safety_block(
        EXT_ON, is_crypto=True, session_label="OVERNIGHT", now_et=_at(2)
    )
    assert blocked is False
    # Flags-only callers (Robinhood place_buy_order) work too.
    blocked, _ = entry_safety.entry_safety_block(
        EXT_ON, is_crypto=False, use_ext_hours=True,
        market_hours="extended_hours", now_et=_at(10),
    )
    assert blocked is True
    blocked, _ = entry_safety.entry_safety_block(
        EXT_ON, is_crypto=False, use_ext_hours=False,
        market_hours="regular_hours", now_et=_at(10),
    )
    assert blocked is False
    # No session info at all: derive from the shared equity clock.
    blocked, _ = entry_safety.entry_safety_block(
        EXT_ON, is_crypto=False, now_et=_at(17)
    )
    assert blocked is True
    blocked, _ = entry_safety.entry_safety_block(
        EXT_ON, is_crypto=False, now_et=_at(10)
    )
    assert blocked is False


def test_after_1600_switch_blocks_at_and_after_1600_all_assets():
    for is_crypto in (False, True):
        blocked, why = entry_safety.entry_safety_block(
            LATE_ON, is_crypto=is_crypto, session_label="REGULAR", now_et=_at(16, 0)
        )
        assert blocked and "16:00" in why
        blocked, _ = entry_safety.entry_safety_block(
            LATE_ON, is_crypto=is_crypto, now_et=_at(19, 30)
        )
        assert blocked is True
        blocked, _ = entry_safety.entry_safety_block(
            LATE_ON, is_crypto=is_crypto, now_et=_at(15, 59)
        )
        assert blocked is False
        # Pre-market is before 16:00 -- this switch alone allows it.
        blocked, _ = entry_safety.entry_safety_block(
            LATE_ON, is_crypto=is_crypto, now_et=_at(8)
        )
        assert blocked is False


def test_settings_loader_extracts_only_the_two_switches(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({
        "block_extended_hours_entries": True,
        "block_new_entries_after_1600_et": "true",
        "some_credential": "do-not-return-me",
    }))
    loaded = entry_safety.load_entry_safety_settings(str(path))
    assert loaded == {
        "block_extended_hours_entries": True,
        "block_new_entries_after_1600_et": True,
    }
    assert "do-not-return-me" not in repr(loaded)


def test_settings_loader_missing_or_corrupt_means_off(tmp_path, caplog):
    assert entry_safety.load_entry_safety_settings(
        str(tmp_path / "nope.json")) == {}
    path = tmp_path / "settings.json"
    path.write_text("{corrupt marker-xyz")
    assert entry_safety.load_entry_safety_settings(str(path)) == {}
    assert "marker-xyz" not in caplog.text  # contents never logged


def test_settings_example_ships_both_switches_off():
    with open(os.path.join(SRC, "settings.example.json"), encoding="utf-8") as f:
        example = json.load(f)
    assert example["block_extended_hours_entries"] is False
    assert example["block_new_entries_after_1600_et"] is False


def test_gate_wired_into_buy_paths_only():
    with open(os.path.join(SRC, "broker.py"), encoding="utf-8") as f:
        broker_src = f.read()
    with open(os.path.join(SRC, "etrade_broker.py"), encoding="utf-8") as f:
        etrade_src = f.read()
    # broker.py: helper definition + Robinhood buy + Coinbase buy.
    assert broker_src.count("_entry_safety_skip(") == 3
    # etrade_broker.py: E*TRADE buy only. No sell/stop path consults it.
    assert etrade_src.count("_entry_safety_skip(") == 1


def test_place_buy_order_returns_skipped_when_blocked(monkeypatch):
    monkeypatch.setattr(
        entry_safety, "check_entry_safety",
        lambda **k: (True, "blocked by test switch"),
    )
    rh = broker.RobinhoodAdapter()
    msg, spent, oid = rh.place_buy_order(
        "SPY", "Stock", 100.0, 50.0, 0.0, True,
        market_hours="extended_hours",
    )
    assert msg.startswith("Skipped:") and spent == 0.0 and oid is None

    cb = broker.CoinbaseAdapter()
    msg, spent, oid = cb.place_buy_order("BTC", "Crypto", 100.0, 50.0, 0.0, False)
    assert msg.startswith("Skipped:") and spent == 0.0 and oid is None

    import etrade_broker
    et = etrade_broker.ETradeAdapter()
    msg, spent, oid = et.place_buy_order(
        "SPY", "Stock", 100.0, 50.0, 0.0, True, session_label="EXTENDED",
    )
    assert msg.startswith("Skipped:") and spent == 0.0 and oid is None


# ---------------------------------------------------------------------------
# 2. Robinhood crypto reconciliation hardening
# ---------------------------------------------------------------------------

def _fake_rh(orders):
    return SimpleNamespace(
        orders=SimpleNamespace(get_all_crypto_orders=MagicMock(return_value=orders)),
        crypto=SimpleNamespace(),
    )


def test_rh_find_scans_beyond_first_50_orders(monkeypatch):
    orders = [{"id": f"o{i}", "ref_id": f"r{i}"} for i in range(60)]
    orders.append({"id": "target", "ref_id": "want-me"})
    monkeypatch.setattr(broker, "r", _fake_rh(orders))
    adapter = broker.RobinhoodAdapter()
    status, match = adapter._rh_find_crypto_order_by_ref_id("want-me")
    assert status == "found" and match["id"] == "target"


def test_rh_ref_match_without_id_is_unknown_not_retry(monkeypatch):
    captured = {}

    def fake_order(side, ticker, qty_str, collar_pct=0.0, ref_id=None):
        captured["ref_id"] = ref_id
        return None

    def getter():
        return [{"ref_id": captured["ref_id"]}]  # matched, no id yet

    fake_r = SimpleNamespace(
        orders=SimpleNamespace(get_all_crypto_orders=MagicMock(side_effect=getter)),
        crypto=SimpleNamespace(),
    )
    monkeypatch.setattr(broker, "r", fake_r)
    monkeypatch.setattr(broker.time, "sleep", lambda _s: None)
    adapter = broker.RobinhoodAdapter()
    adapter._rh_crypto_market_order = MagicMock(side_effect=fake_order)
    res, unknown = adapter._rh_submit_crypto_market_order_safe("buy", "BTC", "0.001")
    assert res is None and unknown is True
    assert adapter._rh_crypto_market_order.call_count == 1


def test_rh_raised_exception_reconciles_and_never_retries(monkeypatch):
    captured = {}

    def fake_order(side, ticker, qty_str, collar_pct=0.0, ref_id=None):
        captured["ref_id"] = ref_id
        raise TimeoutError("read timed out")

    def getter():
        return [{"id": "ord-accepted", "ref_id": captured["ref_id"]}]

    fake_r = SimpleNamespace(
        orders=SimpleNamespace(get_all_crypto_orders=MagicMock(side_effect=getter)),
        crypto=SimpleNamespace(),
    )
    monkeypatch.setattr(broker, "r", fake_r)
    monkeypatch.setattr(broker.time, "sleep", lambda _s: None)
    adapter = broker.RobinhoodAdapter()
    adapter._rh_crypto_market_order = MagicMock(side_effect=fake_order)
    res, unknown = adapter._rh_submit_crypto_market_order_safe("sell", "ETH", "0.05")
    assert unknown is False and res["id"] == "ord-accepted"
    assert adapter._rh_crypto_market_order.call_count == 1

    # Exception + no matching order: state unknown, still no retry.
    monkeypatch.setattr(broker, "r", _fake_rh([]))
    adapter._rh_crypto_market_order = MagicMock(side_effect=fake_order)
    res, unknown = adapter._rh_submit_crypto_market_order_safe("sell", "ETH", "0.05")
    assert res is None and unknown is True
    assert adapter._rh_crypto_market_order.call_count == 1


def test_rh_polls_order_list_before_retrying(monkeypatch):
    captured = {}

    def fake_order(side, ticker, qty_str, collar_pct=0.0, ref_id=None):
        captured["ref_id"] = ref_id
        return None

    pages = iter([[], [], None])  # third poll built from captured ref_id

    def getter():
        page = next(pages)
        if page is None:
            return [{"id": "ord-late", "ref_id": captured["ref_id"]}]
        return page

    fake_r = SimpleNamespace(
        orders=SimpleNamespace(get_all_crypto_orders=MagicMock(side_effect=getter)),
        crypto=SimpleNamespace(),
    )
    monkeypatch.setattr(broker, "r", fake_r)
    monkeypatch.setattr(broker.time, "sleep", lambda _s: None)
    adapter = broker.RobinhoodAdapter()
    adapter._rh_crypto_market_order = MagicMock(side_effect=fake_order)
    res, unknown = adapter._rh_submit_crypto_market_order_safe("buy", "SOL", "1.0")
    assert unknown is False and res["id"] == "ord-late"
    assert adapter._rh_crypto_market_order.call_count == 1


# ---------------------------------------------------------------------------
# 3. Extended-hours fractional fallback fails closed on unknown outcome
# ---------------------------------------------------------------------------

def _rh_equity_adapter(monkeypatch):
    monkeypatch.setattr(
        entry_safety, "check_entry_safety", lambda **k: (False, ""))
    fake_r = SimpleNamespace(
        order_buy_limit=MagicMock(return_value={"id": "lim-1", "state": "filled"}),
        orders=SimpleNamespace(),
        crypto=SimpleNamespace(),
    )
    monkeypatch.setattr(broker, "r", fake_r)
    adapter = broker.RobinhoodAdapter()
    adapter.confirm_order = MagicMock(return_value=(True, "filled"))
    return adapter, fake_r


def test_ext_fractional_unknown_outcome_no_whole_share_fallback(monkeypatch):
    for outcome in (None, RuntimeError("timeout")):
        adapter, fake_r = _rh_equity_adapter(monkeypatch)
        if isinstance(outcome, Exception):
            adapter._rh_place_fractional_order = MagicMock(side_effect=outcome)
        else:
            adapter._rh_place_fractional_order = MagicMock(return_value=outcome)
        msg, spent, oid = adapter.place_buy_order(
            "META", "Stock", 100.0, 150.0, 0.0, True,
            market_hours="extended_hours", allow_fractional=True,
        )
        assert "order state unknown" in msg.lower()
        assert spent == 0.0 and oid is None
        fake_r.order_buy_limit.assert_not_called()


def test_ext_fractional_definitive_rejection_still_falls_back(monkeypatch):
    adapter, fake_r = _rh_equity_adapter(monkeypatch)
    adapter._rh_place_fractional_order = MagicMock(
        return_value={"detail": "fractional not eligible in extended hours"})
    msg, spent, oid = adapter.place_buy_order(
        "META", "Stock", 100.0, 150.0, 0.0, True,
        market_hours="extended_hours", allow_fractional=True,
    )
    assert "Buy Limit Ext" in msg and oid == "lim-1"
    fake_r.order_buy_limit.assert_called_once()


# ---------------------------------------------------------------------------
# 4. Log redaction
# ---------------------------------------------------------------------------

def test_safe_exc_redacts_credential_shaped_text():
    text = broker._safe_exc(RuntimeError(
        "401 Authorization: Bearer abc123token "
        "https://x.test/?access_token=zzz999&order_id=keep-me "
        "api_key: qqq111 password=hunter2"
    ))
    for secret in ("abc123token", "zzz999", "qqq111", "hunter2"):
        assert secret not in text
    assert "keep-me" in text  # order ids stay visible for reconciliation
    assert len(broker._safe_exc(RuntimeError("x" * 5000))) <= 300
