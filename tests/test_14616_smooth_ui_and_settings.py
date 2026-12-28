"""1.46.16: keep network work off the Qt thread and organize Settings into sidebar pages."""
import inspect
import os
import re
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication, QMainWindow, QTabWidget  # noqa: E402

import gui  # noqa: E402
import scoring  # noqa: E402


@pytest.fixture(scope="module")
def app():
    inst = QApplication.instance() or QApplication([])
    style, scale = inst.styleSheet(), gui.ui_scale()
    gui.set_ui_scale(1.0)
    yield inst
    inst.setStyleSheet(style)
    gui.set_ui_scale(scale)


class _SettingsHost(gui.MarketAdvisorGUI):
    def __init__(self, dark=True):
        QMainWindow.__init__(self)
        self.dark_mode = dark
        self.settings = {"advisor_ai_source": "gemini"}
        self.resize(1300, 860)
        self.tabs = QTabWidget()
        self.setCentralWidget(self.tabs)
        self.build_settings_screen()
        self.apply_theme()

    def closeEvent(self, event):
        QMainWindow.closeEvent(self, event)

    def resizeEvent(self, event):
        QMainWindow.resizeEvent(self, event)

    def _noop(self, *_a, **_k):
        return None

    _build_broker_login_dialogs = _build_discord_webhook_dialog = _noop
    _build_companion_monitor_dialog = _update_companion_monitor_status = _noop
    _update_discord_webhook_status = _refresh_desk_mode_settings_tip = _noop
    _update_advisor_settings_summary = _update_discord_settings_summary = _noop
    _open_robinhood_login_dialog = _open_coinbase_login_dialog = _noop
    _open_etrade_login_dialog = _open_first_run_wizard = _noop
    _apply_pasted_cost_basis = _acknowledge_profit_guard = _noop
    _test_advisor_ai_connection = _show_ollama_shadow_report = _noop
    _regenerate_cursor_monitor_token = _copy_cursor_mcp_config = _noop
    _open_companion_monitor_dialog = _open_discord_webhook_dialog = _noop
    _test_discord_webhook = _apply_growth_preset = save_custom_settings = _noop
    _on_risk_posture_changed = _on_desk_mode_changed = _noop
    _style_combo_popups = update_market_status = _noop


@pytest.fixture(scope="module")
def settings_host(app):
    import credentials
    mp = pytest.MonkeyPatch()
    mp.setattr(credentials, "resolve_advisor_api_key_for_provider", lambda *_a, **_k: "")
    host = _SettingsHost()
    host.show()
    app.processEvents()
    yield host
    host.close()
    host.deleteLater()
    app.processEvents()
    mp.undo()


def test_every_settings_control_lives_on_a_page(settings_host):
    src = inspect.getsource(gui.MarketAdvisorGUI.build_settings_screen)
    names = set(re.findall(
        r"self\.(\w+) = (?:QCheckBox|QComboBox|QSpinBox|QDoubleSpinBox|QLineEdit|QTextEdit|QPushButton)\(",
        src,
    ))
    assert len(names) > 80
    tab = settings_host._settings_tab
    for name in names:
        widget = getattr(settings_host, name)
        assert tab.isAncestorOf(widget), name
    for combo in settings_host._broker_posture_combos.values():
        assert tab.isAncestorOf(combo)
    for attr in re.findall(r'"(advisor_ai_key_\w+_edit)"', src):
        assert tab.isAncestorOf(getattr(settings_host, attr))


def test_sidebar_switches_pages(settings_host, app):
    assert settings_host._settings_page_order[0] == "brokers"
    for key in settings_host._settings_page_order:
        settings_host._settings_nav[key].click()
        app.processEvents()
        scroll, _lay, title, _sub = settings_host._settings_pages[key]
        assert settings_host._settings_stack.currentWidget() is scroll
        assert settings_host._settings_page_title.text() == title
        assert settings_host.settings_save_btn.isVisible()


def test_search_filters_to_matching_page(settings_host, app):
    settings_host._show_settings_page("brokers")
    settings_host.settings_search.setText("heartbeat")
    app.processEvents()
    assert settings_host._settings_current_page == "alerts"
    assert settings_host._settings_nav["brokers"].isHidden()
    settings_host.settings_search.clear()
    app.processEvents()
    assert all(not b.isHidden() for b in settings_host._settings_nav.values())
    assert all(not card.isHidden() for card, _l, _t in settings_host._settings_cards)


def test_pages_fit_without_horizontal_scroll(settings_host, app):
    for key in settings_host._settings_page_order:
        settings_host._show_settings_page(key)
        for _ in range(5):
            app.processEvents()
        scroll = settings_host._settings_pages[key][0]
        assert scroll.horizontalScrollBar().maximum() == 0, key


def test_version_stays_visible_in_settings(settings_host):
    from PyQt5.QtWidgets import QLabel
    ver = settings_host._settings_tab.findChild(QLabel, "settingsVersion")
    assert ver is not None and ver.isVisible()
    assert ver.text() == gui.display_name()


def _balances_host():
    calls = []

    def live(name):
        calls.append(name)
        return []

    host = SimpleNamespace(
        cycle_broker_name="Robinhood",
        paper_mode=False,
        brokers={"Robinhood": SimpleNamespace(is_connected=True, get_account_balances=lambda: live("bal"))},
        _last_balance_totals={"Robinhood": {"p_val": 200.0, "bp": 150.0, "ok": True}},
        _last_locked_by_broker={},
        _last_assets_snapshot=[],
        _holdings_cache_by_broker={"Robinhood": []},
        get_broker_holdings=live,
    )
    G = gui.MarketAdvisorGUI
    host.get_broker_balances = lambda n=None, **k: G.get_broker_balances(host, n, **k)
    host._locked_capital_value = lambda n=None, **k: G._locked_capital_value(host, n, **k)
    return host, calls


def test_cached_effective_balance_never_hits_broker(app):
    host, calls = _balances_host()
    eq, bp, _ = gui.MarketAdvisorGUI.get_effective_balances(host, "Robinhood", prefer_cache=True)
    assert (eq, bp) == (200.0, 150.0)
    host._last_balance_totals = {}
    gui.MarketAdvisorGUI.get_effective_balances(host, "Robinhood", prefer_cache=True)
    assert calls == []


def test_uncached_locked_capital_still_reads_broker(app):
    host, calls = _balances_host()
    gui.MarketAdvisorGUI._locked_capital_value(host, "Robinhood")
    assert calls == ["Robinhood"]


def test_ui_paths_use_cached_balances():
    G = gui.MarketAdvisorGUI
    for fn in (G.director_tick, G.process_queue, G._on_all_balances_fetched):
        src = inspect.getsource(fn)
        for call in re.findall(r"get_effective_balances\(([^)]*)\)", src):
            assert "prefer_cache=True" in call, fn.__name__


def test_monitor_probe_runs_off_the_ui_thread(monkeypatch):
    import threading
    seen = []
    monkeypatch.setattr(gui.monitor, "is_running", lambda: True)
    monkeypatch.setattr(gui.monitor, "probe_localhost", lambda timeout_sec=1.5: seen.append(threading.current_thread()) or True)
    tasks = []
    host = SimpleNamespace(
        settings={"monitor_enabled": True},
        _monitor_start_gen=0,
        _run_quiet_task=lambda w, d, f=None: tasks.append((w, d)),
        _apply_web_monitor_probe=lambda r, h, n: seen.append((r, h)),
    )
    gui.MarketAdvisorGUI._ensure_web_monitor_alive(host, 1000.0)
    assert seen == [] and len(tasks) == 1
    gui.MarketAdvisorGUI._ensure_web_monitor_alive(host, 1001.0)
    assert len(tasks) == 1
    work, done = tasks[0]
    done(work())
    assert seen[-1] == (True, True)


def test_cache_only_atr_and_regime_do_not_block(monkeypatch):
    warmed = []
    monkeypatch.setattr(scoring, "_warm_in_background", lambda key, fn, *a, **k: warmed.append(key))
    monkeypatch.setattr(scoring, "_atr_cache", {})
    monkeypatch.setattr(scoring, "_market_regime_result_cache", {})
    monkeypatch.setattr(scoring, "_get_yf", lambda: (_ for _ in ()).throw(AssertionError("network")))
    rows = [{"broker": "Robinhood", "broker_id": "ROBINHOOD", "equity": 100, "buying_power": 50,
             "holdings": [{"ticker": "AAPL", "value": 50, "asset_type": "stock"}]}]
    snap = scoring.portfolio_heat_snapshot(rows, settings={}, cache_only=True)
    assert snap["combined"]["open_risk_dollars"] > 0
    assert scoring.cached_market_regime(False) is None
    scoring._market_regime_result_cache[False] = (time.time() - 999, (False, "down"))
    assert scoring.cached_market_regime(False) == (False, "down")
    assert ("atr", "AAPL") in warmed and ("regime", False) in warmed


def test_news_catalysts_and_planner_are_backgrounded():
    G = gui.MarketAdvisorGUI
    src = inspect.getsource(G._maybe_propose_news_catalysts)
    assert "discover_catalyst_megacaps" not in src and "_run_quiet_task" in src
    assert "capital_planner_snapshot" not in inspect.getsource(G._refresh_home_desk_radar)
    assert "new_entry_clears_fees_ok," not in inspect.getsource(G.execute_scanner_trades).split(
        "def _bg_focus_clear_buy_batch", 1)[0]
