"""1.43.4 — a failed 1-share exit must not close the name."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "Src"))

from activity_log_util import record_sell_fail_backoff, sell_fail_should_skip
from blotter_reconcile import confirm_ghost_drops
from broker import open_equity_sell_ids


def test_open_sell_ids_skip_buys_and_other_symbols():
    orders = [
        {"id": "stop-rkt", "side": "sell", "symbol": "RKT", "type": "market"},
        {"id": "buy-rkt", "side": "buy", "symbol": "RKT"},
        {"id": "stop-f", "side": "sell", "symbol": "F"},
        {"id": "no-sym", "side": "sell"},
    ]
    assert open_equity_sell_ids(orders, "rkt") == ["stop-rkt"]


def test_sell_fail_blocks_ghost_drop():
    store = {}
    record_sell_fail_backoff(
        store, "Robinhood", "RKT",
        "Fail: {'detail': 'Not enough shares to sell.'}",
        now=1_000.0,
    )
    ghosts = ["RKT", "CCC"]
    live = [t for t in ghosts if not sell_fail_should_skip(store, "Robinhood", t, now=1_100.0)]
    drop, pending = confirm_ghost_drops(live, prior_missing=["RKT", "CCC"], book_is_live=True)
    assert "RKT" not in drop
    assert drop == ["CCC"]
    assert "RKT" not in pending


def test_sell_fail_blocks_external_sell_decision():
    store = {}
    record_sell_fail_backoff(
        store, "Robinhood", "F",
        "Fail: Not enough shares to sell.",
        now=2_000.0,
    )
    assert sell_fail_should_skip(store, "Robinhood", "F", now=2_500.0)
    assert not sell_fail_should_skip(store, "Robinhood", "STLA", now=2_500.0)
