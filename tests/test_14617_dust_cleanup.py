"""1.46.17: dust cleanup sells exactly and only tops up when the user approves it."""
from decimal import Decimal as D
from types import SimpleNamespace
from unittest import mock

import broker
import dust_cleanup as dc
import etrade_broker


class FakeCrypto:
    def __init__(self, bal, step="1", min_qty="800", reject_below=0, sell_ok=True):
        self.bal = D(bal)
        self.step, self.min_qty = D(step), D(min_qty)
        self.reject_below = D(str(reject_below))
        self.sell_ok = sell_ok
        self.orders = []

    def dust_balance(self, t, c=True):
        return self.bal, self.bal

    def dust_release(self, t):
        pass

    def dust_limits(self, t):
        return {"step": self.step, "min_qty": self.min_qty, "min_notional": D("1"),
                "topup": D("1.25"), "topup_fallback": D("5.25"), "try_exact": False,
                "bid": D("0.001"), "ask": D("0.001")}

    def dust_order(self, side, t, qty, *, exact=False, attempt=0):
        self.orders.append((side, D(qty)))
        if side == "buy":
            if qty < self.reject_below:
                return dc.order_result(False, "too small", size_reject=True)
            self.bal += qty
            return dc.order_result(True, "Buy Filled", "b1", qty=qty)
        if not self.sell_ok:
            return dc.order_result(False, "sell rejected")
        self.bal -= qty
        return dc.order_result(True, "Sell Filled", "s1", qty=qty)


def _plan(fake):
    return dc.scan_broker("Robinhood", fake, [{"ticker": "SHIB", "shares": fake.bal,
                                               "price": "0.001", "type": "crypto"}],
                          regular_session=True)[0]


def test_candidates():
    assert dc.is_dust_candidate("Robinhood", 100, "0.001", is_crypto=True)
    assert dc.is_dust_candidate("Robinhood", 1300, "0.001", is_crypto=True, cost=0)
    assert not dc.is_dust_candidate("Robinhood", 1300, "0.001", is_crypto=True, cost="0.001")
    assert dc.is_dust_candidate("E*TRADE", "0.001", 2, is_crypto=False)
    assert not dc.is_dust_candidate("Robinhood", 10, "0.01", is_crypto=False)


def test_topup_requires_approval():
    fake = FakeCrypto(500)
    plan = _plan(fake)
    assert plan["action"] == dc.TOPUP
    res = dc.run_plan(fake, plan, sleep=lambda s: None)
    assert not res["ok"] and fake.orders == []


def test_topup_then_full_sell_clears():
    fake = FakeCrypto(500, reject_below=5000)
    plan = _plan(fake)
    booked = []
    res = dc.run_plan(fake, plan, allow_topup=True, cash=20, journal=booked.append,
                      sleep=lambda s: None)
    assert res["ok"] and fake.bal == 0
    assert [s for s, _ in fake.orders] == ["buy", "buy", "sell"]
    assert fake.orders[-1][1] == D(500) + fake.orders[1][1]
    assert [b["side"] for b in booked] == ["BUY", "SELL"]


def test_direct_sell_never_buys():
    fake = FakeCrypto(1300)
    plan = _plan(fake)
    assert plan["action"] == dc.SELL
    assert dc.run_plan(fake, plan, sleep=lambda s: None)["ok"]
    assert fake.orders == [("sell", D(1300))]


def test_sub_step_crumb_is_not_topped_up():
    fake = FakeCrypto("500.5")
    assert _plan(fake)["action"] == dc.BLOCKED


def test_align_buy_lands_on_step():
    plan = dc.plan_crypto("Robinhood", "SHIB", "500.4", bid="0.001", ask="0.001", step=1,
                          min_qty=800, min_notional=1, topup_dollars="1.25", fine_step="0.01")
    assert plan["action"] == dc.ALIGN
    assert dc.remainder_of(D("500.4") + plan["topup_qty"], D(1)) == 0


def test_failed_resale_is_flagged():
    fake = FakeCrypto(500, sell_ok=False)
    res = dc.run_plan(fake, _plan(fake), allow_topup=True, cash=20, sleep=lambda s: None)
    assert res["stranded"] and not res["ok"]


def test_balance_change_aborts_topup():
    fake = FakeCrypto(500)
    plan = _plan(fake)
    fake.bal = D(600)
    res = dc.run_plan(fake, plan, allow_topup=True, cash=20, sleep=lambda s: None)
    assert not res["ok"] and fake.orders == []


def test_rh_balance_keeps_raw_precision(monkeypatch):
    pos = {"currency": {"code": "SHIB"}, "quantity": "800.37", "quantity_available": "800.37"}
    monkeypatch.setattr(broker, "r", SimpleNamespace(crypto=SimpleNamespace(
        get_crypto_positions=lambda: [pos])))
    rh = broker.RobinhoodAdapter.__new__(broker.RobinhoodAdapter)
    assert rh.dust_balance("SHIB", True) == (D("800.37"), D("800.37"))
    assert rh.dust_balance("BTC", True) == (D(0), D(0))


def test_coinbase_topup_uses_exact_base_size():
    cb = broker.CoinbaseAdapter.__new__(broker.CoinbaseAdapter)
    cb.live_trading_enabled = True
    sent = {}
    cb.client = SimpleNamespace(limit_order_ioc_buy=lambda **kw: sent.update(kw) or {
        "success": True, "success_response": {"order_id": "o1"}})
    cb._cb_call = lambda fn, *a, **kw: fn(*a, **kw)
    cb._cb_payload = lambda r: r
    cb.dust_limits = lambda t: {"tick": D("0.00000001"), "ask": D("0.00000305")}
    cb.confirm_order = lambda *a, **k: (True, "filled")
    res = cb.dust_order("buy", "SHIB", D(410000))
    assert res["filled"] and sent["base_size"] == "410000"
    assert sent["limit_price"] == "0.00000309"


def _et(preview):
    et = etrade_broker.ETradeAdapter.__new__(etrade_broker.ETradeAdapter)
    et.is_connected, et.account_id_key, et._last_order_meta = True, "k", {}
    et._orders_allowed = lambda: (True, "")
    et.client = mock.Mock()
    et.client.preview_equity_order.return_value = preview
    et.client.place_equity_order.return_value = {"orderId": "9"}
    et.confirm_order = lambda *a, **k: (True, "EXECUTED")
    return et


def test_etrade_only_places_matching_preview():
    good = _et({"PreviewIds": {"previewId": 1}, "Instrument": {"quantity": "0.001"}})
    assert good.dust_sell_equity("PLUG", D("0.001"))["filled"]
    assert "ALL_I_OWN" in good.client.place_equity_order.call_args[0][1]
    bad = _et({"PreviewIds": {"previewId": 1}, "Instrument": {"quantity": "1"}})
    assert not bad.dust_sell_equity("PLUG", D("0.001"))["filled"]
    bad.client.place_equity_order.assert_not_called()


def test_equity_waits_for_regular_session():
    assert dc.plan_equity("Robinhood", "F", "0.01", 12, regular_session=False)["action"] == dc.BLOCKED


def test_gui_dust_flow(monkeypatch):
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtWidgets import QApplication, QMainWindow, QTableWidget
    import gui
    _app = QApplication.instance() or QApplication([])
    import working_orders as wo
    monkeypatch.setattr(wo, "has_open_sell", lambda *a: False)
    monkeypatch.setattr(wo, "has_open_buy", lambda *a: False)
    monkeypatch.setattr(wo, "resolve", lambda *a: None)

    host = gui.MarketAdvisorGUI.__new__(gui.MarketAdvisorGUI)
    QMainWindow.__init__(host)
    fake = FakeCrypto(1300)
    fake.is_connected = True
    host.brokers = {"Robinhood": fake}
    host.paper_mode = False
    host.settings = {}
    host.cost_basis_cache = {"Robinhood": {}}
    host.get_equity_session_info = lambda: {"label": "CLOSED"}
    host.get_broker_holdings = lambda b: [{"ticker": "SHIB", "shares": 1300.0, "price": 0.001,
                                           "type": "Ready (Crypto)", "cost": 0}]
    host._avg_cost_for = lambda b, t: 0.0
    host._buy_pause_reason = lambda b: ""
    host.get_broker_balances = lambda b: (100.0, 50.0)
    host.set_working_state = lambda *a: None
    logs, fills = [], []
    host.log_event = logs.append
    host._journal_fill = lambda *a, **k: fills.append(k)
    host._cancel_protective_stop = lambda *a: None
    host._clear_protective_gap = lambda *a: None
    host._after_confirmed_sell_fill = lambda *a, **k: None
    host._schedule_portfolio_refresh_after_fill = lambda *a, **k: None

    plans = host._bg_scan_dust()
    assert len(plans) == 1 and plans[0]["action"] == dc.SELL

    seen = {}

    def fake_exec(dlg):
        tbl = dlg.findChild(QTableWidget)
        seen["state"] = tbl.item(0, 0).checkState()
        return gui.QDialog.Accepted

    monkeypatch.setattr(gui.QDialog, "exec_", fake_exec)
    monkeypatch.setattr(gui.QMessageBox, "question", staticmethod(lambda *a, **k: gui.QMessageBox.Yes))
    monkeypatch.setattr(gui.QMessageBox, "information", staticmethod(lambda *a, **k: None))
    host._run_quiet_task = lambda work, done, fail=None: done(work())
    host.open_dust_cleanup()
    assert seen["state"] == gui.Qt.Checked
    assert fake.bal == 0 and fills[0]["broker_override"] == "Robinhood"
    assert any("Cleared" in l for l in logs)
    assert not host._dust_busy

    notes = []
    fake.bal = D(500)
    assert host._auto_clear_dust("Robinhood", {"ticker": "SHIB", "shares": 500.0, "value": 0.5,
                                               "is_crypto": True}, notes)
    assert "Clear Dust" in notes[0] and fake.bal == 500
