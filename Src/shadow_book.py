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
_SAMPLE_SEC = 30 * 60  # one row per ticker/broker per 30 minutes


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
) -> bool:
    """
    Queue one ranked propose/skip/buy for later 1h/4h fill.
    Samples at most one row per broker+ticker per 30 minutes (BUY always recorded).
    Returns True when a row was stored.
    """
    sym = str(ticker or "").upper().replace("-USD", "").strip()
    if not sym:
        return False
    try:
        px = float(price or 0.0)
    except (TypeError, ValueError):
        px = 0.0
    if px <= 0:
        return False
    act = str(action or "").upper()
    now = float(ts or time.time())
    data = _load()
    pending = list(data.get("pending") or [])
    done = list(data.get("done") or [])
    if act not in ("BUY", "BUY_WORKING"):
        for row in reversed(pending + done):
            if str(row.get("broker") or "") != str(broker or ""):
                continue
            if str(row.get("ticker") or "").upper() != sym:
                continue
            if now - float(row.get("ts") or 0) < _SAMPLE_SEC:
                return False
            break
    row = {
        "id": f"{int(now)}-{sym}-{act[:12]}",
        "ts": now,
        "broker": str(broker or ""),
        "ticker": sym,
        "action": act,
        "score": float(score) if score is not None else None,
        "price": px,
        "is_crypto": bool(is_crypto),
        "reason": str(reason or "")[:160],
        "fwd_1h": None,
        "fwd_4h": None,
        "mfe_4h": None,
        "mae_4h": None,
        "filled_at": None,
        "fail_count": 0,
        "next_try_ts": 0.0,
    }
    pending.append(row)
    data["pending"] = pending[-_MAX_PENDING:]
    _save(data)
    return True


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
    Counts successful fills AND failed lookups toward max_fill.
    Backs off a row after a failed lookup (5m, 15m, 60m…).
    """
    ts = float(now if now is not None else time.time())
    data = _load()
    pending = list(data.get("pending") or [])
    done = list(data.get("done") or [])
    still = []
    attempts = 0
    filled = 0
    for row in pending:
        if attempts >= max_fill:
            still.append(row)
            continue
        age = ts - float(row.get("ts") or 0)
        if age < 4 * 3600 - 60:
            still.append(row)
            continue
        next_try = float(row.get("next_try_ts") or 0)
        if next_try > ts:
            still.append(row)
            continue
        attempts += 1
        stats = _yf_forward(
            str(row.get("ticker") or ""),
            is_crypto=bool(row.get("is_crypto")),
            entry_ts=float(row.get("ts") or 0),
            entry_px=float(row.get("price") or 0),
        )
        if stats.get("fwd_4h") is None:
            fails = int(row.get("fail_count") or 0) + 1
            row["fail_count"] = fails
            # 5m, 15m, 60m, then 2h backoff
            delay = 300 if fails <= 1 else (900 if fails == 2 else (3600 if fails == 3 else 7200))
            row["next_try_ts"] = ts + delay
            if age < 36 * 3600:
                still.append(row)
            continue
        row.update(stats)
        row["filled_at"] = ts
        done.append(row)
        filled += 1
    new_pending = still[-_MAX_PENDING:]
    new_done = done[-_MAX_DONE:]
    dirty = (
        filled > 0
        or attempts > 0
        or len(new_pending) != len(pending)
        or len(new_done) != len(data.get("done") or [])
    )
    if dirty:
        data["pending"] = new_pending
        data["done"] = new_done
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
