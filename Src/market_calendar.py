"""
NYSE equity session calendar helpers.

Static holiday set for current/next year — enough for session gates and
walk-forward bar filtering without an external dependency.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """weekday: Mon=0 … Sun=6; n: 1=first, 2=second, …"""
    d = date(year, month, 1)
    while d.weekday() != weekday:
        d += timedelta(days=1)
    return d + timedelta(weeks=n - 1)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    if month == 12:
        d = date(year, 12, 31)
    else:
        d = date(year, month + 1, 1) - timedelta(days=1)
    while d.weekday() != weekday:
        d -= timedelta(days=1)
    return d


def _observed(d: date) -> date:
    """Saturday → Friday, Sunday → Monday (federal observed)."""
    if d.weekday() == 5:  # Sat
        return d - timedelta(days=1)
    if d.weekday() == 6:  # Sun
        return d + timedelta(days=1)
    return d


def nyse_holidays(year: int) -> set[date]:
    """Full-day NYSE holidays for ``year`` (observed dates)."""
    holidays = {
        _observed(date(year, 1, 1)),  # New Year's Day
        _nth_weekday(year, 1, 0, 3),  # MLK Day
        _nth_weekday(year, 2, 0, 3),  # Presidents Day
        # Good Friday — approximate via Easter algorithm
        _good_friday(year),
        _last_weekday(year, 5, 0),  # Memorial Day
        _observed(date(year, 6, 19)),  # Juneteenth
        _observed(date(year, 7, 4)),  # Independence Day
        _nth_weekday(year, 9, 0, 1),  # Labor Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving
        _observed(date(year, 12, 25)),  # Christmas
    }
    return holidays


def _easter_sunday(year: int) -> date:
    """Anonymous Gregorian algorithm."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _good_friday(year: int) -> date:
    return _easter_sunday(year) - timedelta(days=2)


_HOLIDAY_CACHE: dict[int, frozenset[date]] = {}


def is_nyse_holiday(d: date | None = None) -> bool:
    d = d or date.today()
    hols = _HOLIDAY_CACHE.get(d.year)
    if hols is None:
        hols = _HOLIDAY_CACHE[d.year] = frozenset(nyse_holidays(d.year))
    return d in hols


def is_equity_session_day(d: date | None = None) -> bool:
    """True when NYSE is scheduled to open (weekday and not a full holiday)."""
    d = d or date.today()
    if d.weekday() >= 5:
        return False
    return not is_nyse_holiday(d)


EARLY_CLOSE = time(13, 0)


def early_close_time(d: date | None = None) -> time | None:
    """
    13:00 ET NYSE half days: July 3 and Dec 24 when they fall Mon–Thu, and the day after
    Thanksgiving. None on normal days (and on holidays/weekends).
    """
    d = d or date.today()
    if not is_equity_session_day(d):
        return None
    if d == _nth_weekday(d.year, 11, 3, 4) + timedelta(days=1):
        return EARLY_CLOSE
    if (d.month, d.day) in ((7, 3), (12, 24)) and d.weekday() <= 3:
        return EARLY_CLOSE
    return None


def regular_close_hour(d: date | None = None) -> float:
    """RTH close as fractional ET hour (16.0 normal, 13.0 on half days)."""
    ec = early_close_time(d)
    return (ec.hour + ec.minute / 60.0) if ec else 16.0


def _clock_hours(now: datetime) -> float:
    return now.hour + now.minute / 60.0 + now.second / 3600.0


def equity_trade_date(when: datetime) -> date:
    """
    Equity day-trade date. Rolls at 20:00 ET.

    Sunday 20:00 through Monday 20:00 is Monday. A timestamp before 20:00 on
    Sunday stays that Sunday calendar date, which is not a business day.
    """
    d = when.date()
    if when.hour >= 20:
        d = d + timedelta(days=1)
    return d


def _session(
    label: str,
    *,
    market_hours: str,
    use_ext: bool,
    fractional_ok: bool,
    equity_tradeable: bool,
) -> dict:
    return {
        "label": label,
        "market_hours": market_hours,
        "use_ext": use_ext,
        "fractional_ok": fractional_ok,
        "equity_tradeable": equity_tradeable,
    }


def equity_session_info(now: datetime) -> dict:
    """
    Shared Eastern equity clock (Robinhood 24 Hour Market baseline).

    Sunday before 20:00, all Saturday, and Friday from 20:00: WEEKEND.
    Sunday 20:00 through Friday 07:00 overnight blocks: OVERNIGHT / all_day_hours,
    whole shares on RH. Extended stays 07:00–09:30 and 16:00–20:00. Regular is
    09:30 until the regular close. Half days keep close→17:00, then closed
    until 20:00. The NMS 20:00–21:00 pause is not a Robinhood close.

    E*TRADE maps the same labels: REGULAR→REGULAR, EXTENDED→EXTENDED,
    OVERNIGHT→EXTO (20:00–04:00 ETF-only) or EXTENDED (04:00–07:00 pre-market).
    """
    t = _clock_hours(now)
    wd = now.weekday()
    closed = _session(
        "WEEKEND",
        market_hours="regular_hours",
        use_ext=False,
        fractional_ok=False,
        equity_tradeable=False,
    )
    if wd == 5 or (wd == 6 and t < 20.0) or (wd == 4 and t >= 20.0):
        return closed
    if is_nyse_holiday(now.date()):
        # Holiday daytime stays closed. From 20:00 ET, if the *next* day is a
        # session day, RH overnight ATS opens (same as a normal weekday evening).
        if not (t >= 20.0 and is_equity_session_day(now.date() + timedelta(days=1))):
            return _session(
                "HOLIDAY",
                market_hours="regular_hours",
                use_ext=False,
                fractional_ok=False,
                equity_tradeable=False,
            )
        # else: fall through to OVERNIGHT below
    if t >= 20.0 and is_nyse_holiday(now.date() + timedelta(days=1)):
        return _session(
            "HOLIDAY",
            market_hours="regular_hours",
            use_ext=False,
            fractional_ok=False,
            equity_tradeable=False,
        )

    try:
        close_h = regular_close_hour(now.date())
    except Exception:
        close_h = 16.0

    if 9.5 <= t < close_h:
        return _session(
            "REGULAR",
            market_hours="regular_hours",
            use_ext=False,
            fractional_ok=True,
            equity_tradeable=True,
        )
    if 7.0 <= t < 9.5:
        return _session(
            "EXTENDED",
            market_hours="extended_hours",
            use_ext=True,
            fractional_ok=True,
            equity_tradeable=True,
        )
    if close_h < 16.0:
        if close_h <= t < 17.0:
            return _session(
                "EXTENDED",
                market_hours="extended_hours",
                use_ext=True,
                fractional_ok=True,
                equity_tradeable=True,
            )
        if 17.0 <= t < 20.0:
            return _session(
                "CLOSED",
                market_hours="regular_hours",
                use_ext=False,
                fractional_ok=False,
                equity_tradeable=False,
            )
    if 16.0 <= t < 19.5:
        return _session(
            "EXTENDED",
            market_hours="extended_hours",
            use_ext=True,
            fractional_ok=True,
            equity_tradeable=True,
        )
    if 19.5 <= t < 20.0:
        return _session(
            "EXTENDED",
            market_hours="extended_hours",
            use_ext=True,
            fractional_ok=False,
            equity_tradeable=True,
        )
    if t >= 20.0 or t < 7.0:
        return _session(
            "OVERNIGHT",
            market_hours="all_day_hours",
            use_ext=True,
            fractional_ok=False,
            equity_tradeable=True,
        )
    return _session(
        "CLOSED",
        market_hours="regular_hours",
        use_ext=False,
        fractional_ok=False,
        equity_tradeable=False,
    )


# Fallback when event_calendar.json is missing. Prefer the JSON file.
# Gate only FOMC *policy statement* 14:00 ET windows + BLS CPI mornings.
_EQUITY_EVENT_BLOCKS_FALLBACK: tuple[tuple[date, time, time, str], ...] = (
    (date(2026, 12, 9), time(13, 45), time(14, 45), "FOMC policy statement"),
    (date(2026, 12, 10), time(0, 0), time(9, 45), "CPI morning block"),
)
_EVENT_BLOCKS_CACHE: tuple[tuple[date, time, time, str], ...] | None = None


def _parse_hhmm(s: str) -> time:
    parts = str(s or "0:0").strip().split(":")
    h = int(parts[0] or 0)
    m = int(parts[1] or 0) if len(parts) > 1 else 0
    sec = int(parts[2] or 0) if len(parts) > 2 else 0
    return time(h, m, sec)


def load_equity_event_blocks(*, force_reload: bool = False) -> tuple[tuple[date, time, time, str], ...]:
    """Load named equity no-new-entry windows from Src/event_calendar.json."""
    global _EVENT_BLOCKS_CACHE
    if _EVENT_BLOCKS_CACHE is not None and not force_reload:
        return _EVENT_BLOCKS_CACHE
    import json
    import os

    import sys

    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(here, "event_calendar.json"),
        os.path.join(os.getcwd(), "event_calendar.json"),
    ]
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "") or ""
        if meipass:
            candidates.insert(0, os.path.join(meipass, "event_calendar.json"))
        candidates.append(
            os.path.join(os.path.dirname(sys.executable), "Src", "event_calendar.json")
        )
    rows: list[tuple[date, time, time, str]] = []
    raw = None
    for path in candidates:
        try:
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                break
        except Exception:
            raw = None
    try:
        for item in ((raw or {}).get("equity_entry_blocks") or []):
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind") or "").lower()
            # Only policy-statement FOMC + CPI (ignore minutes/speeches if added later)
            if kind and kind not in ("fomc_statement", "cpi", "fomc"):
                continue
            if kind == "fomc" and "statement" not in str(item.get("label") or "").lower():
                continue
            d = date.fromisoformat(str(item.get("date") or ""))
            start = _parse_hhmm(item.get("start") or "00:00")
            end = _parse_hhmm(item.get("end") or "00:00")
            label = str(item.get("label") or kind or "macro event").strip()
            rows.append((d, start, end, label))
    except Exception:
        rows = []
    _EVENT_BLOCKS_CACHE = tuple(rows) if rows else _EQUITY_EVENT_BLOCKS_FALLBACK
    return _EVENT_BLOCKS_CACHE


def equity_event_entry_block(now: datetime | None = None) -> tuple[bool, str]:
    """
    True when NEW equity entries should wait for a named macro window.
    Does not block crypto, hard stops, or TTP exits.
    """
    if now is None:
        try:
            from zoneinfo import ZoneInfo
            now = datetime.now(ZoneInfo("America/New_York"))
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(
                "[market_calendar] ZoneInfo('America/New_York') failed (%s) — event block check skipped (install tzdata)",
                e,
            )
            return False, ""
    d = now.date()
    t = time(now.hour, now.minute, now.second)
    for day, start, end, label in load_equity_event_blocks():
        if d != day:
            continue
        if start <= t < end:
            return True, f"{label} — no new equity entries until {end.strftime('%H:%M')} ET"
    return False, ""


def equity_boundary_window(now: datetime) -> str | None:
    """
    Session-boundary name if ``now`` falls in a one-shot wake window.

    Sunday 20:00 starts the Robinhood overnight week. 09:30 and the regular
    close stay on NYSE session days. Saturday and Friday from 20:00 do not wake.
    """
    sod = now.hour * 3600 + now.minute * 60 + now.second
    if now.weekday() == 6:
        info = equity_session_info(now)
        if info.get("label") != "OVERNIGHT":
            return None
        if 20 * 3600 <= sod < 20 * 3600 + 45:
            return "overnight"
        return None
    if now.weekday() >= 5 or not is_equity_session_day(now.date()):
        return None
    open_s = 9 * 3600 + 30 * 60
    close_s = int(regular_close_hour(now.date()) * 3600)
    if (open_s - 60) <= sod < (open_s - 15):
        return "pre_open"
    if open_s <= sod < (open_s + 30):
        return "open"
    if (close_s - 600) <= sod < (close_s - 555):
        return "pre_close"
    return None
