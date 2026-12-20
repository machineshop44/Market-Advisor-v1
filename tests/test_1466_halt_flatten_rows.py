"""HALT flatten row builder — crypto stays on TTP unless asked."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "Src"))

import auto_cycle as ac  # noqa: E402


def test_flatten_rows_skip_crypto_and_zero_shares():
    rows = ac.build_risk_flatten_rows(
        "Robinhood",
        [
            {"ticker": "BBD", "shares": 6, "price": 4.2, "cost": 4.0, "type": "stock"},
            {"ticker": "SHIB-USD", "shares": 10, "price": 0.01, "type": "crypto"},
            {"ticker": "PLUG", "shares": 0, "price": 2.0, "type": "stock"},
            {"ticker": "", "shares": 3, "type": "stock"},
        ],
        include_crypto=False,
        known_cryptos={"SHIB"},
    )
    assert [r["ticker"] for r in rows] == ["BBD"]
    assert rows[0]["sell_all"] is True
    assert rows[0]["action"] == "RISK FLATTEN"
    assert rows[0]["shares"] == 6


def test_flatten_rows_include_crypto_when_asked():
    rows = ac.build_risk_flatten_rows(
        "Coinbase",
        [{"ticker": "BTC-USD", "shares": 0.01, "last": 90000, "avg_cost": 80000}],
        include_crypto=True,
        known_cryptos={"BTC"},
    )
    assert len(rows) == 1
    assert rows[0]["ticker"] == "BTC"
    assert rows[0]["price"] == 90000
    assert rows[0]["avg_cost"] == 80000
    assert rows[0]["type"] == "crypto"
