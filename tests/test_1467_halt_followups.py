"""1.46.7 — handoff follow-ups on the 1.46.6 HALT flatten (stops kept when the exit can't place,
queued second flatten, stuck-guard reset, halt clears every arm intent, registry lock/atomic state)."""
import json
import os
import sys
import threading
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "Src"))

import auto_cycle as ac  # noqa: E402
import scoring  # noqa: E402

CRYPTOS = {"SHIB", "BTC"}
WEEKEND = {"label": "WEEKEND", "equity_tradeable": False, "fractional_ok": False}
REGULAR = {"label": "REGULAR", "equity_tradeable": True, "fractional_ok": True}
OVERNIGHT = {"label": "OVERNIGHT", "equity_tradeable": True, "fractional_ok": False}


def _row(broker, ticker, shares=5, typ="stock", price=10.0):
    return {"broker": broker, "ticker": ticker, "shares": shares, "type": typ, "price": price}


# -- finding 1: only cancel the stop when the exit can place ------------------------
class TestFlattenCanPlace:
    def test_rh_equity_closed_session_keeps_stop(self):
        ok, why = ac.flatten_row_can_place_now(_row("Robinhood", "CIFR"), WEEKEND, known_cryptos=CRYPTOS)
        assert not ok and "closed" in why

    def test_rh_equity_regular_places(self):
        assert ac.flatten_row_can_place_now(_row("Robinhood", "CIFR"), REGULAR, known_cryptos=CRYPTOS)[0]

    def test_crypto_always_places(self):
        for sess in (WEEKEND, REGULAR, OVERNIGHT):
            assert ac.flatten_row_can_place_now(_row("Coinbase", "BTC", typ="crypto"), sess, known_cryptos=CRYPTOS)[0]
            assert ac.flatten_row_can_place_now(_row("Robinhood", "SHIB", typ="crypto"), sess, known_cryptos=CRYPTOS)[0]

    def test_et_weekend_blocked_regular_ok(self):
        ok, why = ac.flatten_row_can_place_now(_row("E*TRADE", "NOK"), WEEKEND, known_cryptos=CRYPTOS)
        assert not ok and "WEEKEND" in why
        assert ac.flatten_row_can_place_now(_row("E*TRADE", "NOK"), REGULAR, known_cryptos=CRYPTOS)[0]

    def test_et_overnight_only_for_etfs(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        night = datetime(2026, 12, 21, 21, 30, tzinfo=ZoneInfo("America/New_York"))
        ok, why = ac.flatten_row_can_place_now(_row("E*TRADE", "NOK"), OVERNIGHT, known_cryptos=CRYPTOS, now_et=night)
        assert not ok and "overnight" in why.lower()
        assert ac.flatten_row_can_place_now(_row("E*TRADE", "SPY"), OVERNIGHT, known_cryptos=CRYPTOS, now_et=night)[0]

    def test_unknown_session_keeps_legacy_behavior(self):
        assert ac.flatten_row_can_place_now(_row("Robinhood", "CIFR"), None)[0]
        assert ac.flatten_row_can_place_now(_row("Robinhood", "CIFR"), {})[0]


def _gui():
    gui = pytest.importorskip("gui")
    return gui


class _FakeBroker:
    is_connected = True

    def __init__(self, rows):
        self._rows = rows

    def get_current_holdings(self):
        return list(self._rows)


def _prepare(session, holdings):
    gui = _gui()
    cancels = []
    fake = types.SimpleNamespace(
        brokers={"Robinhood": _FakeBroker(holdings)},
        _sync_equity_session_state=lambda: session,
        _cancel_protective_stop=lambda b, t, a="": cancels.append((b, t)),
    )
    out = gui.MarketAdvisorGUI._bg_prepare_risk_flatten(fake, ["Robinhood"], False, False, None, fake.brokers)
    return out, cancels


class TestPrepareKeepsStops:
    HOLD = [{"ticker": "CIFR", "shares": 7, "price": 12.0, "cost": 11.0, "type": "stock"}]

    def test_closed_session_does_not_cancel_stop(self):
        out, cancels = _prepare(WEEKEND, self.HOLD)
        assert cancels == []
        assert [r["ticker"] for r in out["rows"]] == ["CIFR"]  # still queued so the deferral is logged
        assert out["rows"][0]["keep_stop"] is True
        assert any("Keeping protective stop" in n for n in out["notes"])

    def test_open_session_cancels_stop_before_sell(self):
        out, cancels = _prepare(REGULAR, self.HOLD)
        assert cancels == [("Robinhood", "CIFR")]
        assert not out["rows"][0].get("keep_stop")

    def test_unknown_session_still_cancels(self):
        out, cancels = _prepare(None, self.HOLD)
        assert cancels == [("Robinhood", "CIFR")]


# -- findings 2 + 3: queued second flatten, stuck guard -------------------------------
class TestFlattenGuard:
    def _fake(self, monkeypatch):
        gui = _gui()
        monkeypatch.setattr(gui.QTimer, "singleShot", staticmethod(lambda ms, fn: fn()))
        calls, logs = [], []
        fake = types.SimpleNamespace(
            paper_mode=False, brokers={}, _risk_flatten_prep=False,
            log_event=logs.append, set_working_state=lambda *a, **k: None,
            _snapshot_paper_flatten_books=lambda n: {},
            _on_risk_flatten_prepared=lambda payload, reason="": None,
        )
        fake._risk_flatten_equities = lambda *a, **k: calls.append((a, k))
        return gui, fake, calls, logs

    def test_second_request_is_queued_and_merged_then_replayed(self, monkeypatch):
        gui, fake, calls, logs = self._fake(monkeypatch)
        captured = {}
        fake.run_thread = lambda work, done: captured.update(work=work, done=done)
        gui.MarketAdvisorGUI._risk_flatten_equities(fake, ["Robinhood", "E*TRADE"], reason="panic_halt", already_disarmed=True)
        assert fake._risk_flatten_prep is True
        # Ctrl+Shift+F while the halt flatten is still preparing
        gui.MarketAdvisorGUI._risk_flatten_equities(
            fake, ["Coinbase", "Robinhood"], reason="hotkey_flatten_all", already_disarmed=True, include_crypto=True)
        assert any("queued" in m for m in logs)
        captured["done"]({"rows": [], "notes": []})
        assert fake._risk_flatten_prep is False
        assert len(calls) == 1
        (args, kwargs) = calls[0]
        assert kwargs["include_crypto"] is True
        assert set(args[0]) == {"Coinbase", "Robinhood"}
        assert "hotkey_flatten_all" in kwargs["reason"]
        assert fake._risk_flatten_queued is None

    def test_run_thread_failure_resets_guard(self, monkeypatch):
        gui, fake, calls, logs = self._fake(monkeypatch)

        def boom(work, done):
            raise RuntimeError("pool gone")

        fake.run_thread = boom
        gui.MarketAdvisorGUI._risk_flatten_equities(fake, ["Robinhood"], reason="panic_halt", already_disarmed=True)
        assert fake._risk_flatten_prep is False
        assert any("could not start" in m for m in logs)


# -- finding 7: HALT must survive a restart ------------------------------------------------
def test_panic_halt_clears_every_arm_intent(monkeypatch):
    gui = _gui()
    monkeypatch.setattr(gui.QTimer, "singleShot", staticmethod(lambda ms, fn: None))
    intents = []
    fake = types.SimpleNamespace(
        task_queue=["x"], auto_trade_enabled={n: True for n in gui.BROKER_NAMES},
        settings={"panic_halt_flatten": False}, _panic_halted=False,
        _set_broker_arm_intent=lambda n, want: intents.append((n, want)),
        log_event=lambda *a, **k: None, _note_exits_still_managed=lambda h: None,
        _update_autotrade_ui=lambda: None, _panic_halt_followup=lambda *a, **k: None,
    )
    res = gui.MarketAdvisorGUI.panic_halt_all(fake, flatten=False)
    assert res["ok"] and set(res["halted"]) == set(gui.BROKER_NAMES)
    assert {n for n, w in intents if w is False} == set(gui.BROKER_NAMES)
    assert not any(fake.auto_trade_enabled.values()) and fake._panic_halted is True


# -- finding 4: registry lock + atomic state file ----------------------------------------------
class TestScoringStateSafety:
    def test_save_state_is_atomic_and_valid_json(self, tmp_path, monkeypatch):
        path = tmp_path / "scoring_state.json"
        monkeypatch.setattr(scoring, "STATE_FILE", str(path))
        scoring.save_state(force=True)
        assert json.loads(path.read_text(encoding="utf-8"))["protective"] is not None
        assert [p.name for p in tmp_path.iterdir()] == ["scoring_state.json"]

    def test_concurrent_registry_use_never_raises(self, tmp_path, monkeypatch):
        monkeypatch.setattr(scoring, "STATE_FILE", str(tmp_path / "s.json"))
        errors = []

        def writer(k):
            try:
                for i in range(120):
                    scoring.set_protective_order("ROBINHOOD", f"T{k}{i % 9}", {"order_id": f"o{i}"})
                    scoring.clear_protective_order("ROBINHOOD", f"T{k}{(i + 3) % 9}")
            except Exception as e:  # pragma: no cover
                errors.append(e)

        def reader():
            try:
                for _ in range(300):
                    scoring.list_protective_orders()
                    scoring.get_protective_order("ROBINHOOD", "T00")
            except Exception as e:  # pragma: no cover
                errors.append(e)

        ts = [threading.Thread(target=writer, args=(k,)) for k in range(3)] + [threading.Thread(target=reader) for _ in range(2)]
        [t.start() for t in ts]
        [t.join(30) for t in ts]
        for k in range(3):
            for i in range(9):
                scoring.clear_protective_order("ROBINHOOD", f"T{k}{i}")
        assert not errors


# -- finding 5: honest key name ----------------------------------------------------------
def test_scorecard_exposes_et_equity_count_and_legacy_key():
    sc = ac.overnight_scorecard(et_equity_count=3, session_label="OVERNIGHT", auto_armed=True)
    assert sc["et_equity_count"] == 3 and sc["et_naked"] == 3
