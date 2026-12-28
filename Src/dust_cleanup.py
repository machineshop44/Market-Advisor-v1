"""
Plan and run leftover-"dust" cleanup on a broker.

Nothing here spends money on its own. A top-up (buy a little, then sell the whole
balance) only runs when the caller passes allow_topup=True for that row.
All quantities are handled as Decimal so rounding never leaves a new crumb.
"""
from __future__ import annotations

import time
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation, localcontext

DUST_NOTIONAL = Decimal("1.00")
# Crypto leftovers under the broker's buy minimum with no known basis are crumbs too.
UNKNOWN_BASIS_CRYPTO_MAX = Decimal("5.00")
MAX_TOPUP_DOLLARS = Decimal("10.00")

SELL = "sell"
TOPUP = "topup"
ALIGN = "align"
BLOCKED = "blocked"


def dec(value, default="0") -> Decimal:
    try:
        if value is None or value == "":
            return Decimal(default)
        d = Decimal(str(value))
        return d if d.is_finite() else Decimal(default)
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(default)


def floor_to(qty: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        return qty
    with localcontext() as ctx:
        ctx.prec = 60
        return (qty / step).to_integral_value(rounding=ROUND_FLOOR) * step


def ceil_to(qty: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        return qty
    with localcontext() as ctx:
        ctx.prec = 60
        return (qty / step).to_integral_value(rounding=ROUND_CEILING) * step


def remainder_of(qty: Decimal, step: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 60
        return qty - floor_to(qty, step)


def fmt_qty(qty: Decimal) -> str:
    s = format(qty.normalize(), "f")
    return s if s else "0"


def is_dust_candidate(broker: str, qty, price, *, is_crypto: bool, cost=0.0) -> bool:
    q, px, c = dec(qty), dec(price), dec(cost)
    if q <= 0 or px <= 0:
        return False
    value = q * px
    if broker == "E*TRADE" and q < 1:
        return True
    if not is_crypto and q >= 1:
        return False
    if value < DUST_NOTIONAL:
        return True
    return bool(is_crypto and c <= px * Decimal("0.01") and value < UNKNOWN_BASIS_CRYPTO_MAX)


def plan_crypto(
    broker: str,
    ticker: str,
    qty,
    *,
    bid,
    ask,
    step,
    min_qty,
    min_notional,
    topup_dollars,
    topup_fallback_dollars=0,
    fine_step=0,
    fee_rate=0.01,
) -> dict:
    """Decide how one crypto leftover can be closed."""
    q, bid_d, ask_d = dec(qty), dec(bid), dec(ask)
    step_d, min_q, min_n = dec(step), dec(min_qty), dec(min_notional)
    plan = {
        "broker": broker, "ticker": ticker, "asset_type": "cryptocurrency",
        "is_crypto": True, "qty": q, "price": bid_d, "value": q * bid_d,
        "action": BLOCKED, "note": "", "topup_qty": Decimal(0),
        "topup_cost": Decimal(0), "topup_max": Decimal(0),
        "fallback_qty": Decimal(0), "fee_est": Decimal(0),
    }
    if q <= 0 or bid_d <= 0 or ask_d <= 0 or step_d <= 0:
        plan["note"] = "No usable quote or order limits."
        return plan

    sellable = floor_to(q, step_d)
    crumb = remainder_of(q, step_d)
    rate = dec(fee_rate)
    if sellable > 0 and sellable >= min_q and sellable * bid_d >= min_n:
        plan["action"] = SELL
        plan["fee_est"] = sellable * bid_d * rate
        plan["note"] = f"Sell the exact {fmt_qty(q)} {ticker}."
        if crumb > 0:
            plan["note"] += f" {fmt_qty(crumb)} may remain if the broker only takes whole steps."
        return plan

    def _buy_qty(target_dollars: Decimal) -> Decimal:
        need = max(target_dollars, min_n * Decimal("1.10"), min_q * ask_d * Decimal("1.02"))
        return ceil_to(need / ask_d, step_d)

    first = _buy_qty(dec(topup_dollars))
    # Combined balance must clear the sell minimum with some room for slippage.
    combined_need = ceil_to(
        max(min_q * Decimal("1.2"), min_n * Decimal("1.25") / bid_d), step_d
    )
    if first + sellable < combined_need:
        first = ceil_to(combined_need - sellable, step_d)
    first_cost = first * ask_d
    fallback = Decimal(0)
    fb_dollars = dec(topup_fallback_dollars)
    if fb_dollars > first_cost:
        fallback = _buy_qty(fb_dollars)
    max_cost = max(first_cost, fallback * ask_d)
    if max_cost > MAX_TOPUP_DOLLARS:
        plan["note"] = (
            f"Clearing this would need a ${max_cost:.2f} buy, above the "
            f"${MAX_TOPUP_DOLLARS:.0f} cleanup limit."
        )
        return plan

    if crumb > 0:
        fine = dec(fine_step)
        if fine > 0 and remainder_of(q, fine) == 0:
            align_qty = first - crumb
            plan.update(
                action=ALIGN, topup_qty=align_qty, topup_cost=align_qty * ask_d,
                topup_max=max_cost, fallback_qty=(fallback - crumb) if fallback else Decimal(0),
                fee_est=max_cost * rate * 2,
                note=(
                    f"{fmt_qty(crumb)} {ticker} is smaller than one order step. "
                    f"Try an off-step buy of up to ${max_cost:.2f} and sell it all back. "
                    "If the broker refuses, nothing is bought."
                ),
            )
            return plan
        plan["note"] = (
            f"{fmt_qty(crumb)} {ticker} is smaller than one order step, so buying and "
            f"selling again would leave it behind. Ask {broker} support to clear it."
        )
        return plan

    plan.update(
        action=TOPUP, topup_qty=first, topup_cost=first_cost, topup_max=max_cost,
        fallback_qty=fallback, fee_est=max_cost * rate * 2,
        note=(
            f"Too small to sell alone. Buy up to ${max_cost:.2f} more, then sell the "
            f"whole balance right away (about ${max_cost * rate * 2:.2f} in trading costs)."
        ),
    )
    return plan


def plan_equity(broker: str, ticker: str, qty, price, *, regular_session: bool) -> dict:
    q, px = dec(qty), dec(price)
    plan = {
        "broker": broker, "ticker": ticker, "asset_type": "stock", "is_crypto": False,
        "qty": q, "price": px, "value": q * px, "action": SELL, "note": "",
        "topup_qty": Decimal(0), "topup_cost": Decimal(0), "topup_max": Decimal(0),
        "fallback_qty": Decimal(0), "fee_est": Decimal(0),
    }
    if not regular_session:
        plan["action"] = BLOCKED
        plan["note"] = "Fractional stock leftovers can only be sold during regular hours (9:30–4 ET)."
    elif broker == "E*TRADE":
        plan["note"] = (
            "Ask E*TRADE to preview an all-I-own market sell. It is only placed if "
            "E*TRADE accepts the exact fractional amount."
        )
    else:
        plan["note"] = f"Sell the whole {fmt_qty(q)} share(s) at market."
    return plan


def block(plan: dict, note: str) -> dict:
    plan["action"] = BLOCKED
    plan["note"] = note
    return plan


def _wait_for_balance(adapter, ticker, changed, *, tries=6, sleep=time.sleep):
    bal = adapter.dust_balance(ticker, True)
    for _ in range(tries):
        if bal is not None and changed(bal[1]):
            return bal
        sleep(1.0)
        bal = adapter.dust_balance(ticker, True)
    return bal


def run_plan(adapter, plan: dict, *, allow_topup=False, cash=None, journal=None,
             sleep=time.sleep) -> dict:
    """
    Execute one confirmed cleanup plan on a broker adapter.

    Adapter surface (crypto):
      dust_balance(ticker, is_crypto) -> (total, available) Decimal | None
      dust_order(side, ticker, qty, *, exact=False) -> {filled, order_id, status, pending}
      dust_limits(ticker) -> {step, min_qty, min_notional}
    Equity uses adapter.dust_sell_equity(ticker).
    """
    ticker = plan["ticker"]
    fills = []

    def _book(side, qty, res):
        rec = {
            "side": side, "ticker": ticker, "qty": qty, "status": res.get("status", ""),
            "order_id": res.get("order_id"), "filled": bool(res.get("filled")),
            "pending": bool(res.get("pending")), "price": plan["price"],
        }
        fills.append(rec)
        if journal:
            try:
                journal(rec)
            except Exception:
                pass

    def _done(ok, message, leftover=None, stranded=False):
        return {"ok": ok, "message": message, "fills": fills, "leftover": leftover,
                "stranded": stranded, "plan": plan}

    action = plan.get("action")
    if action == BLOCKED:
        return _done(False, plan.get("note") or "blocked")

    if not plan.get("is_crypto"):
        bal = adapter.dust_balance(ticker, False)
        if bal is None:
            return _done(False, "Could not read the live position.")
        total, avail = bal
        if total <= 0:
            return _done(True, "Already gone.", Decimal(0))
        if total >= 1 or total * plan["price"] > _recheck_cap(plan):
            return _done(False, "Position changed since the scan; left alone.")
        res = adapter.dust_sell_equity(ticker, avail or total)
        _book("SELL", avail or total, res)
        if not res.get("filled"):
            return _done(False, res.get("status") or "Sell did not fill.")
        after = adapter.dust_balance(ticker, False)
        left = after[0] if after else Decimal(0)
        return _done(left <= 0, "Cleared." if left <= 0 else f"{fmt_qty(left)} left.", left)

    bal = adapter.dust_balance(ticker, True)
    if bal is None:
        return _done(False, "Could not read the live balance.")
    total, avail = bal
    if total <= 0:
        return _done(True, "Already gone.", Decimal(0))
    if total * plan["price"] > _recheck_cap(plan):
        return _done(False, "Balance changed since the scan; left alone.")
    if avail < total:
        adapter.dust_release(ticker)
        sleep(1.0)
        bal = adapter.dust_balance(ticker, True)
        if bal is None:
            return _done(False, "Could not read the live balance.")
        total, avail = bal
        if total <= 0:
            return _done(True, "Already gone.", Decimal(0))
        if avail < total:
            return _done(False, "Part of this balance is held by another order; left alone.")

    lim = adapter.dust_limits(ticker)
    step = lim["step"]

    def _sell_all(qty):
        last = {}
        for attempt in range(3):
            crumb = remainder_of(qty, step)
            if crumb > 0 and lim.get("try_exact") and attempt == 0:
                res = adapter.dust_order("sell", ticker, qty, exact=True)
                if res.get("order_id"):
                    last = res
                    _book("SELL", qty, res)
                    if res.get("filled") or res.get("pending"):
                        return res
            sell_q = floor_to(qty, step)
            if sell_q <= 0:
                return {"filled": False, "status": "Balance is below one order step."}
            res = adapter.dust_order("sell", ticker, sell_q, attempt=attempt)
            last = res
            if res.get("order_id") or res.get("filled"):
                _book("SELL", sell_q, res)
            if res.get("filled") or res.get("pending"):
                return res
            sleep(1.5)
            fresh = adapter.dust_balance(ticker, True)
            if fresh is not None:
                if fresh[0] <= 0 or fresh[1] < step:
                    return {"filled": True, "status": "Balance closed."}
                qty = fresh[1]
        return last

    if action == SELL:
        res = _sell_all(avail)
        if not res.get("filled"):
            return _done(False, res.get("status") or "Sell did not fill.")
        after = _wait_for_balance(adapter, ticker, lambda b: b < avail, tries=3, sleep=sleep)
        left = after[0] if after else Decimal(0)
        return _done(left <= 0, "Cleared." if left <= 0 else f"{fmt_qty(left)} {ticker} left.", left)

    if not allow_topup:
        return _done(False, "Top-up was not approved.")
    if total != plan["qty"]:
        return _done(False, "Balance changed since the scan; scan again.")
    if cash is not None and dec(cash) < plan["topup_cost"] * Decimal("1.03"):
        return _done(False, f"Not enough buying power for a ${plan['topup_cost']:.2f} top-up.")

    exact = action == ALIGN
    buy_q = plan["topup_qty"]
    res = adapter.dust_order("buy", ticker, buy_q, exact=exact)
    fb = plan.get("fallback_qty") or Decimal(0)
    if (
        not res.get("order_id") and not res.get("filled") and res.get("size_reject")
        and fb > buy_q and (cash is None or dec(cash) >= plan["topup_max"] * Decimal("1.03"))
    ):
        buy_q = fb
        res = adapter.dust_order("buy", ticker, buy_q, exact=exact)
    if res.get("order_id") or res.get("filled"):
        _book("BUY", res.get("qty") or buy_q, res)
    if res.get("pending"):
        return _done(False, "The top-up buy may still be open. Check the broker before retrying.",
                     stranded=True)
    if not res.get("filled") and not res.get("partial"):
        return _done(False, f"Top-up buy was not filled ({res.get('status') or 'rejected'}). Nothing changed.")

    after_buy = _wait_for_balance(adapter, ticker, lambda b: b > avail, sleep=sleep)
    if after_buy is None or after_buy[1] <= avail:
        return _done(False, "Top-up filled but the new balance is not visible yet. Sell it from the broker.",
                     stranded=True)

    sell_res = _sell_all(after_buy[1])
    if sell_res.get("pending"):
        return _done(False, "The closing sell is still pending at the broker.", stranded=True)
    if not sell_res.get("filled"):
        return _done(False, f"Bought the top-up but could not sell it back ({sell_res.get('status')}).",
                     stranded=True)
    final = _wait_for_balance(adapter, ticker, lambda b: b < after_buy[1], tries=3, sleep=sleep)
    left = final[0] if final else Decimal(0)
    if left <= 0:
        return _done(True, "Cleared.", left)
    return _done(False, f"{fmt_qty(left)} {ticker} is still left. Ask {plan['broker']} support to remove it.", left)


def _recheck_cap(plan: dict) -> Decimal:
    cap = DUST_NOTIONAL if not plan.get("is_crypto") else UNKNOWN_BASIS_CRYPTO_MAX
    return max(cap, plan["value"]) * Decimal("1.5")


def scan_broker(broker: str, adapter, holdings, *, regular_session: bool, fee_rate=0.01,
                cost_for=None, is_known_crypto=lambda t: False) -> list[dict]:
    """Build cleanup plans for one broker from its holdings list."""
    plans = []
    for h in holdings or []:
        if not isinstance(h, dict) or h.get("stale"):
            continue
        t = str(h.get("ticker") or "").upper().replace("-USD", "")
        if not t:
            continue
        kind = str(h.get("type") or h.get("asset_type") or "")
        crypto = broker == "Coinbase" or "crypto" in kind.lower() or is_known_crypto(t)
        qty = dec(h.get("shares"))
        px = dec(h.get("mark") or h.get("price") or h.get("live_price"))
        if qty <= 0:
            continue
        if not crypto and qty >= 1:
            continue
        if px <= 0:
            try:
                px = dec(adapter.get_live_price(t))
            except Exception:
                px = Decimal(0)
        cost = dec(h.get("cost"))
        if cost_for is not None and cost <= 0:
            cost = dec(cost_for(broker, t))
        if not is_dust_candidate(broker, qty, px, is_crypto=crypto, cost=cost):
            continue
        if crypto:
            bal = adapter.dust_balance(t, True)
            lim = adapter.dust_limits(t)
            if bal is None or not lim:
                continue
            bid, ask = lim.get("bid") or px, lim.get("ask") or px
            plan = plan_crypto(
                broker, t, bal[0], bid=bid, ask=ask, step=lim["step"],
                min_qty=lim["min_qty"], min_notional=lim["min_notional"],
                topup_dollars=lim["topup"], topup_fallback_dollars=lim.get("topup_fallback", 0),
                fine_step=lim.get("fine_step", 0), fee_rate=fee_rate,
            )
        else:
            plan = plan_equity(broker, t, qty, px, regular_session=regular_session)
        plans.append(plan)
    return plans


def order_result(filled, status, order_id=None, *, pending=False, size_reject=False,
                 partial=False, qty=None):
    return {"filled": filled, "status": status, "order_id": order_id, "pending": pending,
            "size_reject": size_reject, "partial": partial, "qty": qty}
