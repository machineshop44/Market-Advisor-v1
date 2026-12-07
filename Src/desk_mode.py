"""
Desk mode — Swing/Risk Desk (default) vs opt-in Intraday (equities first).

Hard separation: never blend Intraday entry/exit rules with Swing score soup
in the same cycle. Fee bars / TTP constants / Discord level stay frozen.
"""
from __future__ import annotations

from typing import Any

MODE_SWING = "swing"
MODE_INTRADAY = "intraday"
VALID_MODES = (MODE_SWING, MODE_INTRADAY)

# Honest floor: micro books cannot clear retail RT costs like a day desk.
DEFAULT_INTRADAY_MIN_EQUITY = 2000.0


def normalize_mode(settings: dict | None = None) -> str:
    raw = str((settings or {}).get("desk_mode") or MODE_SWING).strip().lower()
    if raw in ("day", "daytrade", "intraday_eq", "rth"):
        return MODE_INTRADAY
    if raw == MODE_INTRADAY:
        return MODE_INTRADAY
    return MODE_SWING


def is_intraday(settings: dict | None = None) -> bool:
    return normalize_mode(settings) == MODE_INTRADAY


def is_swing(settings: dict | None = None) -> bool:
    return not is_intraday(settings)


def intraday_min_equity(settings: dict | None = None) -> float:
    try:
        v = float((settings or {}).get("intraday_min_equity") or DEFAULT_INTRADAY_MIN_EQUITY)
    except (TypeError, ValueError):
        v = DEFAULT_INTRADAY_MIN_EQUITY
    return max(500.0, v)


def intraday_can_arm_buys(
    *,
    equity: float,
    settings: dict | None = None,
    broker_name: str = "",
) -> tuple[bool, str]:
    """
    Gate Intraday new buys. Sells/PORTFOLIO still run when False.
    """
    if not is_intraday(settings):
        return True, ""
    floor = intraday_min_equity(settings)
    try:
        eq = float(equity or 0.0)
    except (TypeError, ValueError):
        eq = 0.0
    if eq + 1e-9 < floor:
        who = f" on {broker_name}" if broker_name else ""
        return (
            False,
            f"Intraday Mode needs ≥${floor:.0f} single-sleeve equity{who} "
            f"(have ${eq:.0f}) — consolidate or switch to Swing",
        )
    return True, ""


def buy_engines_for_mode(settings: dict | None = None) -> tuple[str, ...]:
    """
    Which buy engines may enqueue. PORTFOLIO (sells) is always separate.
    Intraday: equities-only INTRADAY task — no CRYPTO / CORE / PENNY score soup.
    """
    if is_intraday(settings):
        return ("INTRADAY",)
    return ("CRYPTO", "CORE", "PENNY")


def session_boundary_buy_tasks(
    kind: str,
    *,
    settings: dict | None = None,
    focus_broker: str | None = None,
    focus_mode_on: bool = False,
    broker_name: str = "",
) -> tuple[str, ...]:
    """Boundary wake tasks excluding PORTFOLIO (caller prepends PORTFOLIO)."""
    if is_intraday(settings):
        if kind == "pre_close":
            return ()  # flatten handled separately; no new entries into close
        return ("INTRADAY",)
    try:
        import desk_orchestration as do
        tasks = do.session_boundary_tasks(
            kind,
            broker_name,
            focus_broker=focus_broker,
            focus_mode_on=focus_mode_on,
        )
        # Drop PORTFOLIO — caller owns sell-first ordering
        return tuple(t for t in tasks if t != "PORTFOLIO")
    except Exception:
        return ("CORE", "PENNY")


def mode_label(settings: dict | None = None) -> str:
    if is_intraday(settings):
        return "Intraday (equities)"
    return "Swing / Risk Desk"


def mode_home_line(settings: dict | None = None, *, equity: float = 0.0) -> str:
    """One-liner for Home so Andrew sees which rulebook is live."""
    if is_swing(settings):
        return (
            "Desk: Swing/Risk — fee-aware multi-broker; TTP/PORTFOLIO exits; "
            "not a day-trade flatten routine"
        )
    ok, why = intraday_can_arm_buys(equity=equity, settings=settings)
    if not ok:
        return f"Desk: Intraday — buys parked ({why})"
    return (
        "Desk: Intraday — equities R-ladder / session flatten; "
        "crypto buy engines off; Swing score soup off"
    )


def journal_desk_mode(settings: dict | None = None) -> str:
    return normalize_mode(settings)


def format_open_r(
    *,
    entry: float,
    stop: float,
    last: float,
    qty: float = 1.0,
) -> dict[str, Any]:
    """R-multiple helpers for Intraday blotter (1R = entry − stop)."""
    try:
        e, s, px, q = float(entry), float(stop), float(last), float(qty or 0)
    except (TypeError, ValueError):
        return {"r": None, "risk_dollars": None, "open_pnl_r": None}
    risk = e - s
    if risk <= 1e-9 or e <= 0:
        return {"r": None, "risk_dollars": None, "open_pnl_r": None}
    risk_d = risk * max(q, 0.0)
    open_r = (px - e) / risk
    return {
        "r": round(open_r, 3),
        "risk_dollars": round(risk_d, 4),
        "open_pnl_r": round(open_r, 3),
        "one_r_pct": round(risk / e, 6),
    }
