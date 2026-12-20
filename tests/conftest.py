import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "Src"))


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "real_crypto_gates: run the wall-clock/network crypto entry gates for real",
    )
    config.addinivalue_line(
        "markers", "real_daily_regime: run the Yahoo-backed daily regime snapshot for real",
    )


@pytest.fixture(autouse=True)
def _neutral_daily_regime(request, monkeypatch):
    """1.46.8 daily-regime rails fetch Yahoo (and BTC really is below its 200d right now).
    No data → fail-open, so unrelated tests stay offline and deterministic."""
    if request.node.get_closest_marker("real_daily_regime"):
        yield
        return
    import regime_daily

    monkeypatch.setattr(regime_daily, "trend_snapshot", lambda symbol, **k: None)
    yield


@pytest.fixture(autouse=True)
def _neutral_crypto_time_gates(request, monkeypatch):
    """Overnight-hours and live-BTC gates depend on the clock and Yahoo; keep other tests stable."""
    if request.node.get_closest_marker("real_crypto_gates"):
        yield
        return
    import scoring

    monkeypatch.setattr(scoring, "crypto_overnight_entry_ok", lambda settings=None, now=None: (True, ""))
    monkeypatch.setattr(scoring, "crypto_btc_drop_ok", lambda settings=None, **k: (True, ""))
    # Soft SPY gate with no snapshot falls back to the (usually patched) strict gate.
    monkeypatch.setattr(scoring, "_spy_soft_snapshot", lambda: None)
    yield
