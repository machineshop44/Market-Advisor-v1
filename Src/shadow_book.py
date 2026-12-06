"""
Shadow outcome book — log ranked decisions, fill 1h/4h forward returns later.

Does not change fee bars. Analytics only until a study shows edge.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from typing import Any, Optional

_STATE_NAME = "shadow_book.json"
_MAX_PENDING = 400
_MAX_DONE = 2000


def _state_path() -> str:
    try:
        from scoring import STATE_DIR
        base = STATE_DIR
    except Exception:
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    return os.path.join(str(base), _STATE_NAME)


def _load() -> dict:
    path = _state_path()
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                return raw
    except Exception:
        pass
    return {"pending": [], "done": []}


def _save(data: dict) -> None:
    path = _state_path()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, default=str)
    except Exception:
        pass


def record_decision(
    *,
    broker: str,
    ticker: str,
    action: str,
    score: float | None = None,
    price: float | None = None,
    is_crypto: bool = False,
    reason: str = "",
    ts: Optional[float] = None,
) -> None:
    """Queue one ranked propose/skip/buy for later 1h/4h fill."""
    sym = str(ticker or "").upper().replace("-USD", "").strip()
    if not sym:
        return
    try:
        px = float(price or 0.0)
    except (TypeError, ValueError):
        px = 0.0
    if px <= 0:
        return
    data = _load()
    pending = list(data.get("pending") or [])
    row = {
        "id": f"{int(ts or time.time())}-{sym}-{str(action or '').upper()[:12]}",
        "ts": float(ts or time.time()),
        "broker": str(broker or ""),
        "ticker": sym,
        "action": str(action or "").upper(),
        "score": float(score) if score is not None else None,
        "price": px,
        "is_crypto": bool(is_crypto),
        "reason": str(reason or "")[:160],
        "fwd_1h": None,
        "fwd_4h": None,
        "mfe_4h": None,
        "mae_4h": None,
        "filled_at": None,
    }
    pending.append(row)
    data["pending"] = pending[-_MAX_PENDING:]
    _save(data)


def _yf_forward(ticker: str, *, is_crypto: bool, entry_ts: float, entry_px: float) -> dict:
    """Yahoo 5m bars → 1h/4h close return and MFE/MAE within 4h. Empty on failure."""
    out = {"fwd_1h": None, "fwd_4h": None, "mfe_4h": None, "mae_4h": None}
    if entry_px <= 0:
        return out
    try:
        from scoring import _get_yf, _safe_ticker
        sym = f"{ticker}-USD" if is_crypto else _safe_ticker(ticker)
        df = _get_yf().Ticker(sym).history(period="5d", interval="5m")
        if df is None or len(df) < 3:
            return out
        # Align to bars at/after entry
        idx = df.index
        try:
            import pandas as pd
            entry_dt = pd.Timestamp(datetime.utcfromtimestamp(entry_ts), tz="UTC")
            if getattr(idx, "tz", None) is None:
                entry_dt = entry_dt.tz_localize(None)
            else:
                entry_dt = entry_dt.tz_convert(idx.tz)
        except Exception:
            return out
        after = df[idx >= entry_dt]
        if after is None or len(after) < 2:
            return out
        closes = after["Close"].astype(float)
        highs = after["High"].astype(float)
        lows = after["Low"].astype(float)
        # ~12 bars/hour on 5m
        i1 = min(len(closes) - 1, 12)
        i4 = min(len(closes) - 1, 48)
        c1 = float(closes.iloc[i1])
        c4 = float(closes.iloc[i4])
        hi = float(highs.iloc[: i4 + 1].max())
        lo = float(lows.iloc[: i4 + 1].min())
        out["fwd_1h"] = round((c1 - entry_px) / entry_px, 6)
        out["fwd_4h"] = round((c4 - entry_px) / entry_px, 6)
        out["mfe_4h"] = round((hi - entry_px) / entry_px, 6)
        out["mae_4h"] = round((lo - entry_px) / entry_px, 6)
    except Exception:
        return out
    return out


def fill_due(*, now: Optional[float] = None, max_fill: int = 12) -> int:
    """
    Fill pending rows that are at least ~4h old (also writes 1h).
    Returns number completed this pass.
    """
    ts = float(now if now is not None else time.time())
    data = _load()
    pending = list(data.get("pending") or [])
    done = list(data.get("done") or [])
    still = []
    filled = 0
    for row in pending:
        if filled >= max_fill:
            still.append(row)
            continue
        age = ts - float(row.get("ts") or 0)
        if age < 4 * 3600 - 60:
            still.append(row)
            continue
        stats = _yf_forward(
            str(row.get("ticker") or ""),
            is_crypto=bool(row.get("is_crypto")),
            entry_ts=float(row.get("ts") or 0),
            entry_px=float(row.get("price") or 0),
        )
        if stats.get("fwd_4h") is None:
            # Keep a few retries; drop after 36h with no data
            if age < 36 * 3600:
                still.append(row)
            continue
        row.update(stats)
        row["filled_at"] = ts
        done.append(row)
        filled += 1
    data["pending"] = still[-_MAX_PENDING:]
    data["done"] = done[-_MAX_DONE:]
    _save(data)
    return filled


def summary(*, limit: int = 50) -> dict[str, Any]:
    data = _load()
    done = list(data.get("done") or [])[-int(limit or 50):]
    pending_n = len(data.get("pending") or [])
    return {
        "pending": pending_n,
        "done": len(data.get("done") or []),
        "recent": done,
    }
