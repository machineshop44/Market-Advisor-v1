"""
Daily-bar regime rails (1.46.8) — slow, cost-proof guards backed by the 2026 study.

Why these exist (tools/crypto_strategy_study.py, tools/stock_strategy_study.py):
  * Fast crypto signals lose after Coinbase fees (1.8% taker round trip). Only the slow
    BTC-above-200d trend rule cut drawdown (BTC 2022+: maxDD -37% vs -67%) without
    paying the fee wall, and below it every fast rule in the study lost money.
  * SPY 200d is crash insurance (maxDD -22% vs -34% since 2010), not a return edge,
    so the equity gate is OFF by default.
  * Realized-vol targeting (40%) trims crypto tickets when BTC is wild.
  * The capitulation-dip idea (coin -12% in 24h, hold 3d) is real in some years and
    negative in others (2018, 2022). It is PAPER-TRACKED here, never traded, until
    enough live out-of-sample trades settle net-positive.

All gates fail OPEN when daily data is unavailable (fee/score gates still apply).
Nothing in this module places orders.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from typing import Any, Callable, Optional

_TTL_SEC = 3600.0
_STALE_OK_SEC = 24 * 3600.0
_FETCH_TIMEOUT_SEC = 8.0
_FETCH_HARD_SEC = 12.0
_cache: dict = {}
_lock = threading.Lock()
_warm_lock = threading.Lock()
_warm_inflight = False

# Liquid majors only — small illiquid coins are where reversal lives but costs eat it.
DIP_WATCH_UNIVERSE = (
    "BTC", "ETH", "SOL", "XRP", "ADA", "DOGE", "LTC", "BCH", "LINK", "DOT",
    "AVAX", "XLM", "ATOM", "NEAR", "AAVE", "HBAR", "SHIB",
)

CB_TAKER_RT_PCT = 0.018
CB_MAKER_RT_PCT = 0.010
DIP_MIN_SETTLED_FOR_VERDICT = 30


def _flag(settings: Optional[dict], key: str, default: bool) -> bool:
    s = settings if isinstance(settings, dict) else {}
    if key not in s or s.get(key) is None:
        return default
    return bool(s.get(key))


def _num(settings: Optional[dict], key: str, default: float) -> float:
    s = settings if isinstance(settings, dict) else {}
    try:
        v = s.get(key)
        return float(default if v is None or v == "" else v)
    except (TypeError, ValueError):
        return float(default)


def _default_fetch(symbol: str, period: str) -> list:
    """Yahoo daily closes. Hard-capped so a hung request cannot stall a worker forever."""
    from scoring import _get_yf

    def _pull():
        df = _get_yf().Ticker(symbol).history(
            period=period, interval="1d", timeout=_FETCH_TIMEOUT_SEC,
        )
        if df is None or len(df) == 0:
            return []
        return [float(x) for x in df["Close"].dropna().tolist()]

    pool = ThreadPoolExecutor(max_workers=1)
    try:
        fut = pool.submit(_pull)
        try:
            return fut.result(timeout=_FETCH_HARD_SEC)
        except FuturesTimeout:
            return []
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def warm_btc_cache_async() -> None:
    """Refresh BTC daily bars on a daemon thread. Safe to call from the Qt UI thread."""
    global _warm_inflight
    with _warm_lock:
        if _warm_inflight:
            return
        _warm_inflight = True

    def _run():
        global _warm_inflight
        try:
            trend_snapshot("BTC-USD")
        except Exception:
            pass
        finally:
            with _warm_lock:
                _warm_inflight = False

    threading.Thread(target=_run, name="ma-btc-daily-warm", daemon=True).start()


def daily_closes(
    symbol: str,
    period: str = "2y",
    *,
    fetch: Optional[Callable[[str, str], list]] = None,
    now: Optional[float] = None,
) -> Optional[list]:
    """Daily closes oldest→newest, cached 1h; a stale copy (<24h) beats a failed fetch."""
    ts = float(now if now is not None else time.time())
    key = (symbol, period)
    with _lock:
        hit = _cache.get(key)
    if hit and ts - hit[0] < _TTL_SEC:
        return hit[1]
    vals = None
    try:
        raw = (fetch or _default_fetch)(symbol, period)
        vals = [float(x) for x in raw if x is not None and float(x) > 0 and not math.isnan(float(x))]
    except Exception:
        vals = None
    if vals and len(vals) >= 30:
        with _lock:
            _cache[key] = (ts, vals)
        return vals
    if hit and ts - hit[0] < _STALE_OK_SEC:
        return hit[1]
    return None


def _sma(vals: list, n: int) -> Optional[float]:
    if len(vals) < n:
        return None
    return sum(vals[-n:]) / float(n)


def trend_snapshot(
    symbol: str,
    *,
    fetch: Optional[Callable[[str, str], list]] = None,
    now: Optional[float] = None,
) -> Optional[dict]:
    """close / SMA20/50/200 / 30d annualized realized vol (365-day basis for crypto)."""
    v = daily_closes(symbol, "2y", fetch=fetch, now=now)
    if not v:
        return None
    vol30 = None
    if len(v) >= 31:
        rets = [v[i] / v[i - 1] - 1.0 for i in range(len(v) - 30, len(v))]
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / max(1, len(rets) - 1)
        days = 365.0 if symbol.upper().endswith("-USD") else 252.0
        vol30 = math.sqrt(var) * math.sqrt(days)
    return {
        "symbol": symbol,
        "close": v[-1],
        "sma20": _sma(v, 20),
        "sma50": _sma(v, 50),
        "sma200": _sma(v, 200),
        "vol30": vol30,
    }


# --------------------------------------------------------------------------- gates


def crypto_daily_trend_ok(
    settings: Optional[dict] = None,
    *,
    snap_fn: Optional[Callable[[], Optional[dict]]] = None,
) -> tuple[bool, str]:
    """
    Block NEW spot-crypto buys while BTC trades below its 200-day average.
    Default ON (crypto_daily_trend_gate). Fails open without data.
    """
    if not _flag(settings, "crypto_daily_trend_gate", True):
        return True, ""
    snap = (snap_fn or (lambda: trend_snapshot("BTC-USD")))()
    if not snap or not snap.get("sma200"):
        return True, ""
    close, sma = float(snap["close"]), float(snap["sma200"])
    if close >= sma:
        return True, ""
    return False, (
        f"DO NOT BUY (Crypto bear regime: BTC ${close:,.0f} below 200d ${sma:,.0f} — "
        f"cash until it reclaims; fast-signal edge is negative after fees)"
    )


def crypto_gate_status(settings: Optional[dict] = None) -> dict:
    """
    UI-safe view of the BTC 200d gate: CACHE ONLY — never touches the network, so the
    Home chip can call it on the Qt thread. state: blocked | ok | off | unknown.
    """
    if not _flag(settings, "crypto_daily_trend_gate", True):
        return {"state": "off", "text": "BTC 200d gate off"}
    try:
        snap = trend_snapshot("BTC-USD", fetch=lambda s, p: [])
    except Exception:
        snap = None
    if not snap or not snap.get("sma200"):
        return {"state": "unknown", "text": ""}
    close, sma = float(snap["close"]), float(snap["sma200"])
    if close < sma:
        return {
            "state": "blocked",
            "text": f"crypto cash: BTC ${close:,.0f} < 200d ${sma:,.0f}",
        }
    return {"state": "ok", "text": f"BTC above 200d (${sma:,.0f})"}


def crypto_vol_size_mult(
    settings: Optional[dict] = None,
    *,
    snap_fn: Optional[Callable[[], Optional[dict]]] = None,
) -> tuple[float, str]:
    """Scale crypto tickets by target_vol / BTC 30d realized vol (≤1.0, floored)."""
    if not _flag(settings, "crypto_vol_target_enabled", True):
        return 1.0, ""
    target = max(0.05, _num(settings, "crypto_vol_target_pct", 40.0) / 100.0)
    floor = min(1.0, max(0.1, _num(settings, "crypto_vol_size_floor", 0.5)))
    snap = (snap_fn or (lambda: trend_snapshot("BTC-USD")))()
    vol = snap.get("vol30") if snap else None
    if not vol or vol <= 0:
        return 1.0, ""
    mult = max(floor, min(1.0, target / float(vol)))
    if mult >= 0.999:
        return 1.0, ""
    return mult, f"crypto vol ×{mult:.2f} (BTC 30d vol {vol*100:.0f}% vs {target*100:.0f}% target)"


def equity_daily_trend_ok(
    settings: Optional[dict] = None,
    *,
    snap_fn: Optional[Callable[[], Optional[dict]]] = None,
) -> tuple[bool, str]:
    """Optional SPY-above-200d insurance gate for NEW equity buys. Default OFF."""
    if not _flag(settings, "equity_daily_trend_gate", False):
        return True, ""
    snap = (snap_fn or (lambda: trend_snapshot("SPY")))()
    if not snap or not snap.get("sma200"):
        return True, ""
    close, sma = float(snap["close"]), float(snap["sma200"])
    if close >= sma:
        return True, ""
    return False, f"DO NOT BUY (Equity bear regime: SPY {close:,.2f} below 200d {sma:,.2f})"


# ------------------------------------------------------------------ dip paper-tracker


def _state_path(override: Optional[str] = None) -> str:
    if override:
        return override
    try:
        from scoring import STATE_DIR

        base = STATE_DIR
    except Exception:
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    return os.path.join(str(base), "dip_watch.json")


def _load(path: str) -> dict:
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                raw.setdefault("open", [])
                raw.setdefault("done", [])
                return raw
    except Exception:
        pass
    return {"open": [], "done": [], "last_tick": 0.0}


def _save(path: str, data: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)
    except Exception:
        pass


def _default_hourly(symbols) -> dict:
    from scoring import _get_yf

    yf = _get_yf()
    tickers = [f"{s}-USD" for s in symbols]
    df = yf.download(
        " ".join(tickers), period="5d", interval="1h", progress=False,
        group_by="ticker", threads=True, auto_adjust=False,
    )
    out = {}
    for s in symbols:
        try:
            col = df[f"{s}-USD"]["Close"].dropna()
            out[s] = [float(x) for x in col.tolist()]
        except Exception:
            continue
    return out


def dip_watch_tick(
    settings: Optional[dict] = None,
    *,
    universe=DIP_WATCH_UNIVERSE,
    now: Optional[float] = None,
    fetch_hourly: Optional[Callable[[Any], dict]] = None,
    state_path: Optional[str] = None,
    force: bool = False,
) -> list:
    """
    Paper-track capitulation dips: record a coin the first time it is down ≥ drop% over
    24h, settle it after hold_days at the then-current price. No orders, ever.
    Returns human-readable notes for the activity log.
    """
    if not _flag(settings, "crypto_dip_watch", True):
        return []
    ts = float(now if now is not None else time.time())
    path = _state_path(state_path)
    data = _load(path)
    if not force and ts - float(data.get("last_tick") or 0.0) < 1800.0:
        return []
    drop = max(0.02, _num(settings, "crypto_dip_drop_pct", 12.0) / 100.0)
    hold_sec = max(1.0, _num(settings, "crypto_dip_hold_days", 3.0)) * 86400.0
    try:
        series = (fetch_hourly or _default_hourly)(list(universe))
    except Exception:
        series = {}
    data["last_tick"] = ts
    notes: list = []
    if not series:
        _save(path, data)
        return notes

    open_rows = list(data.get("open") or [])
    done = list(data.get("done") or [])
    still = []
    for row in open_rows:
        sym = str(row.get("sym") or "")
        age = ts - float(row.get("ts") or 0.0)
        v = series.get(sym) or []
        if age >= hold_sec and v:
            entry = float(row.get("px") or 0.0)
            if entry > 0:
                ret = float(v[-1]) / entry - 1.0
                row2 = dict(row, exit_px=float(v[-1]), exit_ts=ts, ret=ret)
                done.append(row2)
                notes.append(
                    f"[DIP-WATCH] {sym} settled {ret*100:+.2f}% gross after "
                    f"{age/86400:.1f}d (paper; taker net {(ret-CB_TAKER_RT_PCT)*100:+.2f}%)"
                )
                continue
        if age < hold_sec * 3:  # drop rows we can never settle
            still.append(row)

    recent = {str(r.get("sym")) for r in still}
    for r in done[-200:]:
        if ts - float(r.get("ts") or 0.0) < hold_sec:
            recent.add(str(r.get("sym")))
    for sym, v in series.items():
        if sym in recent or len(v) < 25 or v[-25] <= 0:
            continue
        r24 = float(v[-1]) / float(v[-25]) - 1.0
        if r24 <= -drop:
            still.append({"sym": sym, "ts": ts, "px": float(v[-1]), "drop24": r24})
            notes.append(
                f"[DIP-WATCH] {sym} flush {r24*100:+.1f}% in 24h — paper entry @ {float(v[-1]):.6g} "
                f"(hold {hold_sec/86400:.0f}d, no order placed)"
            )
    data["open"] = still[-100:]
    data["done"] = done[-500:]
    _save(path, data)
    return notes


def dip_summary(state_path: Optional[str] = None) -> dict:
    """Settled paper results. Verdict stays 'insufficient' until 30 settle."""
    data = _load(_state_path(state_path))
    done = list(data.get("done") or [])
    rets = [float(r["ret"]) for r in done if r.get("ret") is not None]
    n = len(rets)
    out = {"open": len(data.get("open") or []), "settled": n, "verdict": "insufficient"}
    if n:
        mean = sum(rets) / n
        out.update(
            mean_gross=mean,
            mean_net_taker=mean - CB_TAKER_RT_PCT,
            mean_net_maker=mean - CB_MAKER_RT_PCT,
            win_rate_net_taker=sum(1 for r in rets if r > CB_TAKER_RT_PCT) / n,
        )
        if n >= DIP_MIN_SETTLED_FOR_VERDICT:
            out["verdict"] = "edge" if out["mean_net_taker"] > 0 else "no_edge"
    return out
