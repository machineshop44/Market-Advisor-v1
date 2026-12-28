"""1.46.13: calmer theme keeps the version visible; UI-thread fee check does not read the journal."""
import os

import scoring

ROOT = os.path.dirname(os.path.dirname(__file__))


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


def test_theme_uses_calmer_surfaces_and_keeps_version_label():
    g = _read("Src", "gui.py")
    theme = g.split("def apply_theme", 1)[1].split("QApplication.instance().setStyleSheet", 1)[0]
    assert "#1C1C1E" in theme and "#F5F5F7" in theme
    assert "#0F1115" not in theme and "#F7F8FA" not in theme
    assert "Segoe UI" in theme
    assert 'ver_lbl = QLabel(display_name())' in g
    assert "setWindowTitle(window_title())" in g


def test_ui_thread_fee_check_does_not_read_the_journal(monkeypatch):
    scoring._realized_edge_cache.clear()
    scoring._scan_futile_cache.clear()

    def boom(*_a, **_k):
        raise AssertionError("journal read on the UI-thread throttle path")

    import journal
    monkeypatch.setattr(journal, "read_since_days", boom)
    # Cold cache: multiplier stays 1.0 and the journal is not opened.
    assert scoring.realized_crypto_edge_mult("ROBINHOOD", {}, cache_only=True) == (1.0, "")
    scoring.crypto_scan_futile("ROBINHOOD", {}, equity=130.0, cache_only=True)
    scoring._scan_futile_cache.clear()
    scoring._realized_edge_cache.clear()
