#!/usr/bin/env python
"""
Cost-aware crypto strategy study (research only — nothing here trades or touches settings).

Tests the handful of ideas the literature says might survive costs, on daily bars, with
Coinbase-realistic fees, parameters FIXED from the papers (no tuning), and chronological
sub-periods so one lucky window can't carry the verdict.

    py -3.12 tools/crypto_strategy_study.py            # prints tables
    py -3.12 tools/crypto_strategy_study.py --json out.json

Caveats baked into the output: coins are today's survivors (survivorship bias flatters
alt baskets), daily bars (24/7 market so close[t] ~ open[t+1]), cash earns 0.
"""
from __future__ import annotations

import argparse
import json
import warnings

import numpy as np
import pandas as pd
import yfinance as yf

warnings.filterwarnings("ignore")

COINS = "BTC ETH SOL XRP ADA DOGE LTC BCH LINK DOT AVAX XLM ATOM NEAR AAVE SHIB FET".split()
COSTS = {"taker 0.90%/side": 0.0090, "maker 0.50%/side (optimistic: assumes every fill)": 0.0050}
PPY = 365.0


def load(sym: str) -> pd.Series | None:
    try:
        d = yf.download(f"{sym}-USD", period="max", interval="1d", progress=False, auto_adjust=False)
        if isinstance(d.columns, pd.MultiIndex):
            d.columns = d.columns.get_level_values(0)
        s = d["Close"].dropna()
        s.index = pd.to_datetime(s.index).tz_localize(None)
        return s if len(s) > 400 else None
    except Exception:
        return None


def run_positions(close: pd.Series, pos: pd.Series, cost: float) -> pd.Series:
    """Daily net returns: position decided at close t earns day t+1; cost on every change."""
    r = close.pct_change().fillna(0.0)
    p = pos.shift(1).fillna(0.0).clip(0, 1)
    turn = p.diff().abs().fillna(p.abs())
    return p * r - turn * cost


def stats(net: pd.Series, pos: pd.Series | None = None) -> dict:
    net = net.dropna()
    if len(net) < 30:
        return {}
    eq = (1 + net).cumprod()
    yrs = len(net) / PPY
    cagr = eq.iloc[-1] ** (1 / yrs) - 1 if eq.iloc[-1] > 0 else -1.0
    vol = net.std() * np.sqrt(PPY)
    sharpe = (net.mean() * PPY) / vol if vol > 0 else 0.0
    dd = (eq / eq.cummax() - 1).min()
    out = {"cagr": cagr, "vol": vol, "sharpe": sharpe, "maxdd": dd, "final": float(eq.iloc[-1])}
    if pos is not None:
        p = pos.reindex(net.index).shift(1).fillna(0.0)
        out["time_in_mkt"] = float((p > 0).mean())
        out["trades"] = int((p.diff().abs() > 0).sum() // 2 + (p.iloc[-1] > 0))
    return out


def fmt(s: dict) -> str:
    if not s:
        return "n/a"
    t = f" inMkt={s['time_in_mkt']*100:3.0f}% trades={s['trades']:>3}" if "time_in_mkt" in s else ""
    return (f"CAGR {s['cagr']*100:7.1f}%  Sharpe {s['sharpe']:5.2f}  maxDD {s['maxdd']*100:6.1f}%  "
            f"x{s['final']:6.2f}{t}")


def sma_pos(close: pd.Series, n: int) -> pd.Series:
    return (close > close.rolling(n).mean()).astype(float)


def mom_pos(close: pd.Series, n: int) -> pd.Series:
    return (close.pct_change(n) > 0).astype(float)


def vol_target_pos(close: pd.Series, base: pd.Series, target=0.40, win=30) -> pd.Series:
    sig = close.pct_change().rolling(win).std() * np.sqrt(PPY)
    w = (target / sig).clip(upper=1.0)
    return (base * w).fillna(0.0)


def basket_trend(closes: pd.DataFrame, n: int, rebalance: int, cost: float) -> pd.Series:
    """Equal-weight the coins above their n-day SMA; rebalance every `rebalance` days; cost on turnover."""
    sig = (closes > closes.rolling(n).mean()) & closes.notna()
    rets = closes.pct_change().fillna(0.0)
    w = pd.DataFrame(0.0, index=closes.index, columns=closes.columns)
    last = None
    for i, t in enumerate(closes.index):
        if i % rebalance == 0 or last is None:
            s = sig.loc[t]
            k = int(s.sum())
            last = (s.astype(float) / k) if k > 0 else s.astype(float) * 0.0
        w.loc[t] = last
    wp = w.shift(1).fillna(0.0)
    turn = wp.diff().abs().sum(axis=1).fillna(wp.abs().sum(axis=1))
    return (wp * rets).sum(axis=1) - turn * cost


def dip_events(closes: pd.DataFrame, drop=-0.08, hold=3, confirm=False) -> pd.DataFrame:
    rows = []
    for sym in closes.columns:
        c = closes[sym].dropna()
        r1 = c.pct_change()
        idx = np.where(r1.values <= drop)[0]
        last_exit = -1
        for i in idx:
            if i <= last_exit or i + 1 + hold >= len(c):
                continue
            ei = i + 1
            if confirm:  # wait for a green day after the flush, then enter at that close
                if c.iloc[i + 1] <= c.iloc[i]:
                    continue
                ei = i + 1
                px_in = c.iloc[ei]
                px_out = c.iloc[ei + hold] if ei + hold < len(c) else np.nan
            else:
                px_in = c.iloc[i]  # enter at the flush day's close
                px_out = c.iloc[i + hold]
            if np.isnan(px_out):
                continue
            rows.append((sym, c.index[i], px_out / px_in - 1))
            last_exit = i + hold
    return pd.DataFrame(rows, columns=["sym", "date", "ret"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="")
    a = ap.parse_args()

    px = {s: load(s) for s in COINS}
    px = {k: v for k, v in px.items() if v is not None}
    closes = pd.DataFrame(px).sort_index()
    btc, eth = px["BTC"], px.get("ETH")
    end = closes.index[-1]
    print(f"data through {end.date()}  coins={len(px)}  BTC since {btc.index[0].date()}  (survivor list; daily bars)\n")
    print(f"NOW: BTC {btc.iloc[-1]:,.0f}  vs SMA200 {btc.rolling(200).mean().iloc[-1]:,.0f}  "
          f"({'ABOVE' if btc.iloc[-1] > btc.rolling(200).mean().iloc[-1] else 'BELOW'})  "
          f"vs SMA20 {btc.rolling(20).mean().iloc[-1]:,.0f}")
    above20 = int((closes.iloc[-1] > closes.rolling(20).mean().iloc[-1]).sum())
    above200 = int((closes.iloc[-1] > closes.rolling(200).mean().iloc[-1]).sum())
    print(f"coins above SMA20: {above20}/{closes.shape[1]}   above SMA200: {above200}/{closes.shape[1]}\n")

    windows = {
        "2018-01 -> now (BTC)": ("2018-01-01", None),
        "2022-01 -> now": ("2022-01-01", None),
        "2024-01 -> now": ("2024-01-01", None),
        "last 12 months": (str((end - pd.Timedelta(days=365)).date()), None),
    }
    out = {}
    for cname, cost in COSTS.items():
        print("=" * 110)
        print(f"COST MODEL: {cname}")
        print("=" * 110)
        for wname, (w0, w1) in windows.items():
            print(f"\n--- BTC single-asset, window {wname}")
            b = btc[w0:w1] if w0 else btc
            strategies = {
                "Buy & hold BTC": pd.Series(1.0, index=btc.index),
                "Trend: close > SMA200": sma_pos(btc, 200),
                "Trend: close > SMA20 (Monash)": sma_pos(btc, 20),
                "Momentum: 28d return > 0 (AUT)": mom_pos(btc, 28),
                "Vol-target 40% x SMA200": vol_target_pos(btc, sma_pos(btc, 200)),
                "Vol-target 40% x SMA20": vol_target_pos(btc, sma_pos(btc, 20)),
            }
            for name, pos in strategies.items():
                net = run_positions(btc, pos, cost if name != "Buy & hold BTC" else cost).loc[b.index[0]:]
                s = stats(net, pos.loc[b.index[0]:])
                out[(cname, wname, name)] = s
                print(f"  {name:<34} {fmt(s)}")
        # basket
        print(f"\n--- 17-coin equal-weight trend basket (SURVIVOR-BIASED), cost {cname}")
        for wname, (w0, w1) in windows.items():
            if wname.endswith("(BTC)"):
                continue
            cl = closes.loc[w0:]
            for n, reb in ((20, 7), (50, 7), (200, 7)):
                full = basket_trend(closes, n, reb, cost).loc[cl.index[0]:]
                s = stats(full)
                out[(cname, wname, f"basket SMA{n}/wk")] = s
                print(f"  {wname:<22} basket SMA{n:<3} weekly-rebal      {fmt(s)}")
            ew = closes.pct_change().loc[cl.index[0]:].mean(axis=1).fillna(0.0)
            s = stats(ew)
            print(f"  {wname:<22} equal-weight buy&hold (no costs)  {fmt(s)}")
        print()

    print("=" * 110)
    print("DIP BUYING per-trade stats (enter flush-day close, hold N days), net of 1.8% taker round trip")
    print("=" * 110)
    rt = 2 * COSTS["taker 0.90%/side"]
    rt_m = 2 * COSTS["maker 0.50%/side (optimistic: assumes every fill)"]
    for label, kwargs in (("24h <= -8%, no confirm, 3d", dict(drop=-0.08, hold=3, confirm=False)),
                          ("24h <= -8%, green-day confirm, 3d", dict(drop=-0.08, hold=3, confirm=True)),
                          ("24h <= -8%, no confirm, 7d", dict(drop=-0.08, hold=7, confirm=False)),
                          ("24h <= -12%, no confirm, 3d", dict(drop=-0.12, hold=3, confirm=False))):
        ev = dip_events(closes, **kwargs)
        for per, sub in (("all", ev), ("2022+", ev[ev.date >= "2022-01-01"]), ("last 12m", ev[ev.date >= end - pd.Timedelta(days=365)])):
            if len(sub) < 20:
                continue
            print(f"  {label:<36} {per:<9} n={len(sub):>5} gross mean {sub.ret.mean()*100:5.2f}% median {sub.ret.median()*100:5.2f}%  "
                  f"win>RT {(sub.ret > rt).mean()*100:4.1f}%  net(taker) {(sub.ret-rt).mean()*100:5.2f}%  net(maker) {(sub.ret-rt_m).mean()*100:5.2f}%")
        print()

    # random-schedule null: does the SMA200 timing beat randomly placed in-market days?
    print("=" * 110)
    print("NULL TEST: SMA200 timing vs 1000 random schedules with the same in-market fraction (BTC, taker cost)")
    print("=" * 110)
    rng = np.random.default_rng(7)
    cost = COSTS["taker 0.90%/side"]
    pos = sma_pos(btc, 200)
    real = stats(run_positions(btc, pos, cost).iloc[200:])
    frac = float((pos.iloc[200:] > 0).mean())
    # block-shuffle in 20-day blocks to keep persistence
    n = len(btc.iloc[200:])
    sharpes, dds = [], []
    for _ in range(1000):
        blocks = rng.random(n // 20 + 1) < frac
        rp = pd.Series(np.repeat(blocks, 20)[:n].astype(float), index=btc.index[200:])
        rp = rp.reindex(btc.index).fillna(0.0)
        st = stats(run_positions(btc, rp, cost).iloc[200:])
        sharpes.append(st["sharpe"])
        dds.append(st["maxdd"])
    print(f"  real SMA200: Sharpe {real['sharpe']:.2f} maxDD {real['maxdd']*100:.1f}%  in-mkt {frac*100:.0f}%")
    print(f"  random schedules: Sharpe median {np.median(sharpes):.2f} p95 {np.percentile(sharpes,95):.2f}; "
          f"real beats {np.mean(np.array(sharpes) < real['sharpe'])*100:.0f}% on Sharpe, "
          f"{np.mean(np.array(dds) < real['maxdd'])*100:.0f}% of randoms had a WORSE drawdown than real")

    if a.json:
        json.dump({" | ".join(k): v for k, v in out.items()}, open(a.json, "w"), indent=1, default=float)


if __name__ == "__main__":
    main()
