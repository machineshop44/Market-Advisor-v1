#!/usr/bin/env python
"""
Cost-aware equity strategy study for the E*TRADE / Robinhood desk (research only).

    py -3.12 tools/stock_strategy_study.py

Tests with FIXED, literature-standard parameters (no tuning) and realistic retail costs:
  - Schwarz (J. Finance 2025) measured round-trip market-order cost: E*TRADE ~23 bps, Robinhood ~31 bps
    on a broad stock sample; Brown/Johnson/Kothari/So: <6 bps for liquid round lots.
  Costs here are given as ROUND-TRIP bps and split half per side.

Caveats printed with results: large-cap list is today's survivors, daily bars only.
"""
from __future__ import annotations

import warnings

import numpy as np
import pandas as pd
import yfinance as yf

warnings.filterwarnings("ignore")

LARGE = ("AAPL MSFT AMZN GOOGL META NVDA AVGO ORCL ADBE CRM CSCO INTC AMD QCOM TXN IBM "
         "JPM BAC WFC GS MS C V MA AXP BLK UNH JNJ PFE MRK LLY ABBV TMO ABT MDT BMY "
         "XOM CVX COP SLB PG KO PEP WMT COST HD LOW MCD NKE SBUX DIS CAT DE BA HON GE UPS LMT "
         "T VZ NEE DUK SO LIN").split()
COSTS_BPS = (6, 25, 31)  # round trip: liquid best case, E*TRADE-like, Robinhood-like
PPY = 252.0


def dl(tickers, start="1999-01-01"):
    d = yf.download(list(tickers), start=start, auto_adjust=True, progress=False, group_by="ticker", threads=True)
    return d


def stats(net: pd.Series) -> str:
    net = net.dropna()
    eq = (1 + net).cumprod()
    yrs = len(net) / PPY
    cagr = eq.iloc[-1] ** (1 / yrs) - 1
    vol = net.std() * np.sqrt(PPY)
    sh = net.mean() * PPY / vol if vol > 0 else 0
    dd = (eq / eq.cummax() - 1).min()
    return f"CAGR {cagr*100:6.1f}%  Sharpe {sh:5.2f}  maxDD {dd*100:6.1f}%  x{eq.iloc[-1]:7.2f}"


def trend_filter(spy: pd.Series, n: int, rt_bps: float) -> pd.Series:
    pos = (spy > spy.rolling(n).mean()).astype(float).shift(1).fillna(0.0)
    r = spy.pct_change().fillna(0.0)
    turn = pos.diff().abs().fillna(0.0)
    return pos * r - turn * (rt_bps / 2e4)


def overnight_intraday(o: pd.Series, c: pd.Series):
    on = o / c.shift(1) - 1.0
    intra = c / o - 1.0
    return on.dropna(), intra.dropna()


def main():
    print("Downloading ...")
    idx = dl(["SPY", "QQQ", "IWM"])
    spy = idx["SPY"]["Close"].dropna()
    end = spy.index[-1]
    sma200 = spy.rolling(200).mean().iloc[-1]
    sma50 = spy.rolling(50).mean().iloc[-1]
    print(f"\ndata through {end.date()}  SPY {spy.iloc[-1]:.2f}  SMA50 {sma50:.2f}  SMA200 {sma200:.2f}  "
          f"=> {'ABOVE' if spy.iloc[-1] > sma200 else 'BELOW'} 200d, {'ABOVE' if spy.iloc[-1] > sma50 else 'BELOW'} 50d")

    print("\n" + "=" * 100 + "\n1) SPY trend filter (hold SPY above SMA, cash below; cash earns 0)\n" + "=" * 100)
    for wname, w0 in (("1999 ->", "1999-01-01"), ("2010 ->", "2010-01-01"), ("2018 ->", "2018-01-01"), ("2022 ->", "2022-01-01")):
        s = spy[w0:]
        bh = s.pct_change().fillna(0.0)
        print(f"  {wname} Buy&hold SPY (price only)      {stats(bh)}")
        for n in (50, 200):
            for bps in (6, 25):
                print(f"  {wname} SMA{n:<3} rt={bps:>2}bps                {stats(trend_filter(spy, n, bps).loc[s.index[0]:])}")
        print()

    print("=" * 100 + "\n2) Overnight vs intraday returns (gross, close->open vs open->close)\n" + "=" * 100)
    for sym in ("SPY", "QQQ", "IWM"):
        o, c = idx[sym]["Open"].dropna(), idx[sym]["Close"].dropna()
        on, intra = overnight_intraday(o, c)
        for wname, w0 in (("2000->", "2000-01-01"), ("2018->", "2018-01-01"), ("2024->", "2024-01-01")):
            a, b = on[w0:], intra[w0:]
            print(f"  {sym} {wname} overnight mean {a.mean()*1e4:5.1f} bps/day (ann {a.mean()*PPY*100:5.1f}%)   "
                  f"intraday mean {b.mean()*1e4:5.1f} bps/day (ann {b.mean()*PPY*100:5.1f}%)")
    print("  -> an overnight-only strategy pays RT costs every night: at 6bps RT it needs >6bps/day gross; ")
    print("     overnight spreads are 6-10x wider than regular hours (Nocturnal Trading 2026; BlackRock).")

    print("\n" + "=" * 100 + "\n3) Large-cap one-day crash buy (survivor list; enter drop-day close, hold N days)\n" + "=" * 100)
    px = dl(LARGE, start="2005-01-01")
    closes = pd.DataFrame({t: px[t]["Close"] for t in LARGE if t in px.columns.get_level_values(0)}).dropna(how="all")
    spy_a = spy.reindex(closes.index)
    spy_ok = (spy_a > spy_a.rolling(200).mean())
    rows = []
    for t in closes.columns:
        c = closes[t].dropna()
        r1 = c.pct_change()
        last = -1
        for i in np.where(r1.values <= -0.05)[0]:
            if i <= last or i + 5 >= len(c):
                continue
            d = c.index[i]
            for hold in (1, 3, 5):
                rows.append((t, d, hold, c.iloc[i + hold] / c.iloc[i] - 1.0, bool(spy_ok.get(d, False))))
            last = i + 5
    ev = pd.DataFrame(rows, columns=["t", "d", "hold", "ret", "spy_up"])
    for hold in (1, 3, 5):
        e = ev[ev.hold == hold]
        for label, sub in (("all", e), ("SPY>200d", e[e.spy_up]), ("SPY<200d", e[~e.spy_up]), ("2022+", e[e.d >= "2022-01-01"])):
            if len(sub) < 20:
                continue
            nets = {b: (sub.ret - b / 1e4).mean() * 100 for b in COSTS_BPS}
            print(f"  drop<=-5% hold {hold}d {label:<9} n={len(sub):>4} gross {sub.ret.mean()*100:5.2f}% median {sub.ret.median()*100:5.2f}%  "
                  + "  ".join(f"net@{b}bps {v:5.2f}%" for b, v in nets.items()))
        print()
    byday = ev[ev.hold == 3].groupby("d").ret.mean()
    print(f"  (3d events cluster: {len(ev[ev.hold==3])} events on {len(byday)} distinct days; day-avg gross {byday.mean()*100:.2f}%)")
    print("\n  Notes: survivors only (flatters); wholesaler-era 2005+; gap risk after crash not modeled beyond close-to-close.")


if __name__ == "__main__":
    main()
