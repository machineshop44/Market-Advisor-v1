"""1.46.14: Home content wraps inside the default window instead of running off the right edge."""
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QPoint  # noqa: E402
from PyQt5.QtWidgets import (  # noqa: E402
    QApplication, QLabel, QMainWindow, QPushButton, QTabWidget, QWidget,
)

import gui  # noqa: E402

CHIPS = (
    "home_dd_chip", "home_loss_chip", "home_regime_chip", "home_stops_chip",
    "home_overnight_chip", "home_shadow_chip", "home_fill_chip", "home_pnl_chip",
    "home_frac_chip", "home_locked_chip", "home_ach_chip", "home_idle_chip",
    "home_sleeve_chip",
)

SAMPLE = {
    "home_master_val_lbl": "$175.78",
    "home_master_bp_lbl": "Combined Liquid Cash: $120.21",
    "home_master_pl_lbl": "Combined Day P&L: -$1.06",
    "home_et_val_lbl": "Portfolio: $95.78",
    "home_et_bp_lbl": "Buying Power: $40.21",
    "home_et_pl_lbl": "Day P&L: -$0.29",
    "home_et_env_chip": "Live · orders ON · GTC stops",
    "home_heat_lbl": "Open risk ≈ $0.00 (0.0% equity) · BP headroom ≈ $117.80 · Day P&L $-1.06",
    "home_session_strip": "Equities: REGULAR | Crypto: regime blocked (on purpose) | Sleeve: $120 free",
    "home_coach_lbl": "Desk: Swing/Risk — fee-aware multi-broker; TTP/PORTFOLIO exits; not a day-trade flatten routine",
    "home_profit_cmd_lbl": (
        "Capital: fragmented · primary — $0.00 (+$0.00 elsewhere) · 7d net $-0.72 · WR 50% · "
        "fee 0.0% — Next: Arm Robinhood to resume buys · Arm Coinbase to resume buys"
    ),
    "home_radar_lbl": " · ".join(f"TICK{i} BREAKOUT 9{i} ({i * 7}m)" for i in range(6)),
    "home_capital_lbl": "Capital (RIVN): deploy $35.41 · aim $24.65 · rotates 0/2 · regime blocked (on purpose)",
    "home_advisor_lbl": (
        "Desk handling buys automatically — AI/local decides; hard rails (DD / halt / min ticket) "
        "are final. Override Approve/Reject appear when a proposal is pending."
    ),
    "home_session_meter_lbl": "Session risk: 0% of $-limit (limit off or n/a)",
}


class _HomeHost(gui.MarketAdvisorGUI):
    """Just the Home tab of the main window, without brokers or startup work."""

    def __init__(self, width, height):
        QMainWindow.__init__(self)
        self.dark_mode = True
        self.settings = {}
        self.resize(width, height)
        self.tabs = QTabWidget()
        self.setCentralWidget(self.tabs)
        self.build_home_screen()
        self.apply_theme()

    def closeEvent(self, event):
        QMainWindow.closeEvent(self, event)

    def resizeEvent(self, event):
        QMainWindow.resizeEvent(self, event)

    def _noop(self, *_a, **_k):
        return None

    refresh_recent_trades = refresh_blotter = _noop
    _blotter_cancel_selected = _session_banner_reconnect = _noop
    _reset_day_pnl_baseline = _maybe_repair_protective_stops = _noop
    _advisor_approve_top = _advisor_reject_all = _noop
    _style_combo_popups = update_market_status = _noop


@pytest.fixture(scope="module")
def app():
    inst = QApplication.instance() or QApplication([])
    style, scale = inst.styleSheet(), gui.ui_scale()
    yield inst
    inst.setStyleSheet(style)
    gui.set_ui_scale(scale)


def _settle(app):
    for _ in range(10):
        app.processEvents()


@pytest.fixture(scope="module", params=[(1400, 976), (1200, 780), (920, 600), (760, 520)])
def home(app, request):
    width, height = request.param
    gui.set_ui_scale(gui.compute_ui_scale(width, height))
    host = _HomeHost(width, height)
    for name, text in SAMPLE.items():
        getattr(host, name).setText(text)
    for name in CHIPS:
        chip = getattr(host, name)
        chip.setText(f"{chip.text()} · sample status text")
    host.show()
    _settle(app)
    yield host
    host.close()
    host.deleteLater()
    _settle(app)


def test_default_window_fits_the_desktop():
    assert gui.default_window_size(1920, 1040) == (1400, 976)
    assert gui.default_window_size(2560, 1400) == (1400, 1000)
    for avail_w, avail_h in ((1366, 728), (1280, 680), (1024, 728)):
        w, h = gui.default_window_size(avail_w, avail_h)
        assert w <= avail_w and h <= avail_h
        assert w >= gui.HOME_SPLIT_MIN_W
    assert gui.default_window_size(640, 480) == (gui.WINDOW_MIN_W, gui.WINDOW_MIN_H)


def test_home_content_stays_within_the_viewport(home):
    scroll = home._home_scroll
    viewport, inner = scroll.viewport(), scroll.widget()
    assert inner.width() == viewport.width()
    assert scroll.horizontalScrollBar().maximum() == 0
    for widget in inner.findChildren(QLabel) + inner.findChildren(QPushButton):
        if not widget.isVisible():
            continue
        right = widget.mapTo(viewport, QPoint(widget.width(), 0)).x()
        assert right <= viewport.width(), widget.text()


def test_home_text_is_not_clipped(home):
    inner = home._home_scroll.widget()
    for label in inner.findChildren(QLabel):
        if not label.isVisible() or not label.text():
            continue
        if label.wordWrap():
            assert label.height() >= label.heightForWidth(label.width()), label.text()
        else:
            assert label.width() >= label.sizeHint().width(), label.text()


def test_home_chips_wrap_and_stay_inside_portfolio_heat(home):
    flow = home._home_chip_layout
    assert isinstance(flow, gui.FlowLayout)
    box = flow.geometry()
    rows = set()
    for i in range(flow.count()):
        geo = flow.itemAt(i).geometry()
        assert box.contains(geo)
        rows.add(geo.center().y() // 4)
    assert len(rows) > 1
    for name in CHIPS:
        chip = getattr(home, name)
        assert chip.height() <= chip.heightForWidth(chip.width()) + 1


def test_home_bottom_is_reachable_by_scrolling(home):
    scroll = home._home_scroll
    inner = scroll.widget()
    table = home.blotter_table
    bottom = table.mapTo(inner, QPoint(0, table.height())).y()
    assert bottom <= inner.height()
    bar = scroll.verticalScrollBar()
    assert bar.maximum() + scroll.viewport().height() >= inner.height()
    # Wrapped rows must not inflate the page far beyond its content.
    assert home.recent_trades_table.height() <= max(
        home.recent_trades_table.sizeHint().height(), scroll.viewport().height()
    )


def test_home_reflows_when_live_text_grows(app, home):
    chip = home.home_idle_chip
    before = chip.text()
    chip.setText("Idle: " + "waiting on regime " * 12)
    _settle(app)
    flow = home._home_chip_layout
    for i in range(flow.count()):
        assert flow.geometry().contains(flow.itemAt(i).geometry())
    assert home._home_scroll.widget().width() == home._home_scroll.viewport().width()
    chip.setText(before)
    _settle(app)


def test_flow_layout_wraps_long_label_and_skips_hidden_items(app):
    host = QWidget()
    flow = gui.FlowLayout(host, h_spacing=6, v_spacing=4)
    labels = [QLabel("Status chip text") for _ in range(4)]
    for lbl in labels:
        lbl.setWordWrap(True)
        flow.addWidget(lbl)
    one = flow.sizeHint()
    assert flow.heightForWidth(one.width()) == one.height()
    narrow = one.width() // 2
    assert flow.heightForWidth(narrow) > one.height()

    labels[0].hide()
    assert flow.sizeHint().width() < one.width()

    long_lbl = QLabel("word " * 80)
    long_lbl.setWordWrap(True)
    flow.addWidget(long_lbl)
    host.resize(200, flow.heightForWidth(200))
    host.show()
    _settle(app)
    assert long_lbl.width() <= 200
    assert long_lbl.height() >= long_lbl.heightForWidth(long_lbl.width())
    host.close()
