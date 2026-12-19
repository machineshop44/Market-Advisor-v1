"""
Bounded activity-log helpers (disk rotate / tail / archive).

Kept out of gui.py so ops regressions can lock the cap without importing Qt.

Active file stays bounded for UI/perf; older lines are archived indefinitely
(never deleted by rotate). Clear Log still wipes the active file only.
"""
from __future__ import annotations

import os
import re
from collections import deque
from datetime import datetime

# UI buffer — Journal → Activity view
ACTIVITY_LOG_UI_MAX_LINES = 2000
# Active on-disk file (current session working set)
ACTIVITY_LOG_DISK_MAX_BYTES = 20 * 1024 * 1024  # ~20 MB before rotate
ACTIVITY_LOG_DISK_MAX_LINES = 200_000
ACTIVITY_LOG_DISK_KEEP_LINES = 80_000  # ~days of dense AUTO cycles
ACTIVITY_LOG_DISK_TAIL_LINES = 5000


def activity_log_archive_dir(path):
    """Sibling folder next to the active log file."""
    parent = os.path.dirname(os.path.abspath(path)) or "."
    return os.path.join(parent, "activity_log_archives")


def tail_activity_log_file(path, max_lines=ACTIVITY_LOG_DISK_TAIL_LINES):
    """Return the last max_lines from the activity log without loading the whole file."""
    try:
        if not os.path.isfile(path) or max_lines <= 0:
            return ""
        size = os.path.getsize(path)
        if size <= 0:
            return ""
        read_size = min(size, max_lines * 120 + 8192)
        with open(path, "rb") as f:
            f.seek(max(0, size - read_size))
            data = f.read().decode("utf-8", errors="replace")
        lines = data.splitlines()
        if size > read_size and lines:
            lines = lines[1:]
        return "\n".join(lines[-max_lines:])
    except Exception:
        return ""


def _archive_head_lines(path, head_lines):
    """
    Persist lines that are about to fall off the active file.
    Returns archive path or None. Never deletes prior archives.
    """
    if not head_lines:
        return None
    try:
        arch_dir = activity_log_archive_dir(path)
        os.makedirs(arch_dir, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        base = os.path.splitext(os.path.basename(path))[0] or "activity_log"
        dest = os.path.join(arch_dir, f"{base}-{stamp}.txt")
        # Avoid clobber if two rotates in the same second
        if os.path.exists(dest):
            dest = os.path.join(arch_dir, f"{base}-{stamp}-{os.getpid()}.txt")
        with open(dest, "w", encoding="utf-8") as f:
            f.writelines(head_lines)
        return dest
    except Exception:
        return None


def rotate_activity_log_if_needed(
    path,
    *,
    force=False,
    max_bytes=ACTIVITY_LOG_DISK_MAX_BYTES,
    max_lines=ACTIVITY_LOG_DISK_MAX_LINES,
    keep_lines=ACTIVITY_LOG_DISK_KEEP_LINES,
    archive=True,
):
    """
    Rewrite path keeping only the last keep_lines when over size/line limits.
    Older lines are written to activity_log_archives/ (indefinite retention).
    Returns True if a rewrite happened.
    """
    try:
        if not os.path.isfile(path):
            return False
        size = os.path.getsize(path)
        if not force and size < max_bytes and size < max_lines * 40:
            return False
        keep = deque(maxlen=keep_lines)
        head = []
        total = 0
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                normalized = line if line.endswith("\n") else line + "\n"
                total += 1
                if len(keep) == keep.maxlen:
                    # Line about to drop from the ring — archive candidate
                    dropped = keep[0]
                    head.append(dropped)
                keep.append(normalized)
        if not force and total <= max_lines and size < max_bytes:
            return False
        if total <= keep_lines:
            return False
        if archive and head:
            _archive_head_lines(path, head)
        with open(path, "w", encoding="utf-8") as f:
            f.writelines(keep)
        return True
    except Exception:
        return False


def explain_no_buys_after_rank(
    notes,
    execute_skips,
    *,
    buys_done,
    orig_n,
    ranked_n,
    broker_name,
    advisor_tickers=None,
):
    """
    Append a trail line when ranked candidates produced zero buys and notes
    lack an outcome bit. Returns the explanation string or None if not needed.
    """
    if buys_done != 0 or orig_n <= 0:
        return None
    adv = [str(t).upper() for t in (advisor_tickers or []) if t]
    if adv and not execute_skips:
        line = (
            f"[{broker_name}] No direct buys after rank ({ranked_n}/{orig_n} candidate(s)) — "
            f"sent to advisor: {', '.join(adv[:3])}"
        )
        notes.append(line)
        return line
    outcome_bits = (
        "Regime blocked", "Skipping buys", "SCALE-IN skipped", "Max open",
        "Skipped [", "Deferring buy", "Buy cap", "Frac policy",
        "No buys executed", "Sandbox/no BP", "buy engines idle",
        "concentration", "trade-locked", "[ROTATE]",
    )
    has_outcome = any(
        any(bit in str(n) for bit in outcome_bits) for n in (notes or [])
    )
    if has_outcome:
        return None
    uniq = []
    for r in execute_skips or []:
        if r and r not in uniq:
            uniq.append(r)
    why = "; ".join(uniq[:3]) if uniq else "policy / size / empty after filter"
    line = (
        f"[{broker_name}] No buys executed after rank "
        f"({ranked_n}/{orig_n} candidate(s)) — {why}"
    )
    notes.append(line)
    return line


_NOISY_NOTE_BITS = (
    "Wide spread", "Session size [", "already holds this coin",
    "already holds this name",
    "No buys executed after rank", "PDT entry guard", "Micro crypto park",
    "trade lock active", "Equity buy engines wait for", "Frac policy [",
    "Hold bias skip [", "Regime blocked buy [", "working buy already open",
    "profit lock —",
)


def noisy_note_key(note) -> str | None:
    """
    Shape key for repetitive buy-batch notes (digits stripped, ticker kept) — None if the
    note should always log. 10/2–10/5: 'Wide spread' 3.5k and 'Session size' 3.3k lines.
    """
    s = str(note or "")
    if not any(b in s for b in _NOISY_NOTE_BITS):
        return None
    return re.sub(r"\d+(?:\.\d+)?", "#", s)[:160]


def sell_fail_ttl_for_status(status, *, default_ttl=1800) -> int:
    """Backoff length by fail class — session-stale should not park a sell for 30m."""
    low = str(status or "").lower()
    # Unsettled Coinbase hold: retry on the next short pulse, do not park the exit.
    if "hold not released" in low or "unsettled hold" in low or "exit blocked" in low:
        return 20
    # A working sell already reserved the shares (AMC 10/28: pending, then
    # "not enough shares" every minute for ~21h).
    if "not enough shares" in low:
        return max(int(default_ttl or 1800), 2 * 3600)
    if "pending/" in low or "left working" in low or "pending fill" in low:
        return max(int(default_ttl or 1800), 20 * 60)
    if "empty response" in low or "returned empty" in low:
        # Exits must retry: BONK 9/27 slid −4%→−7% across 2h empty-response parks.
        return 15 * 60
    # Ghost / sync lag positions: hammering every 30m burns log + API.
    if "insufficient_fund" in low or "insufficient balance" in low:
        return max(int(default_ttl or 1800), 6 * 3600)  # ≥6h
    # Overnight ETF-only: next ET window is 4:00 pre-market EXTENDED, not 9:30.
    if "overnight etf" in low or "exto etf" in low:
        return max(20 * 60, _seconds_until_et(4, 0))
    # Closed E*TRADE session before the generic "overnight" word. The session
    # label OVERNIGHT contains that word, and it was taking the 2h park
    # instead of waiting until 9:30 ET.
    if "regular-only" in low or "equities idle" in low:
        return max(30 * 60, _seconds_until_et(9, 30))
    # Overnight / no-quote / soft-dead — wait for a real session/API recovery.
    if any(
        k in low
        for k in (
            "overnight",
            "late session",
            "fractional equity sell",
            "blocks fractional",
            "no rh crypto quote",
            "soft-dead",
            "api gap",
            "pdt",
        )
    ):
        return max(int(default_ttl or 1800), 2 * 3600)  # ≥2h
    # Premarket→RTH flag race: was 90s and still thrashed every portfolio pulse.
    if "hours mismatch" in low or "market hours mismatch" in low:
        return max(int(default_ttl or 1800), 30 * 60)  # ≥30m
    if "24 hour market" in low:
        return _seconds_until_et(7, 0)
    return int(default_ttl or 1800)


def _seconds_until_et(hour: int, minute: int = 0) -> int:
    """Seconds until the next HH:MM America/New_York. At least one minute."""
    from datetime import datetime, timedelta
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        return 6 * 3600
    target = now.replace(hour=int(hour), minute=int(minute), second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return max(60, int((target - now).total_seconds()))


JUST_SOLD_HIDE_SEC = 300.0


def drop_just_sold_rows(rows, broker, recent_exits, now, *, hide_sec=JUST_SOLD_HIDE_SEC):
    """
    Hide holdings rows for a ticker sold-all within hide_sec. Coinbase still listed DOGE
    (balance on hold) 40s after a filled Sell-All 10/14, which re-seeded basis from an
    old journal VWAP and fired a phantom −8.97% hard stop.
    """
    if not recent_exits:
        return rows
    out = []
    for r in rows or []:
        tu = str((r or {}).get("ticker") or "").upper().replace("-USD", "")
        ts = recent_exits.get((str(broker), tu))
        if ts is not None and now - float(ts) < hide_sec:
            continue
        out.append(r)
    return out


def sell_is_ghost_insufficient(status) -> bool:
    """True when broker says we cannot sell what the book thinks we hold."""
    low = str(status or "").lower()
    return "insufficient_fund" in low or "insufficient balance" in low


def advisor_miss_park_spec(why: str) -> tuple[float, str] | None:
    """
    Hard execute-miss classes that must not bounce pending→re-apply.
    Returns (cooldown_sec, reason_tag) or None to restore pending.
    """
    low = str(why or "").lower()
    if not low:
        return None
    if "consecutive-loss" in low:
        return (45.0 * 60.0, "consecutive_loss")
    if "empty response" in low or "returned empty" in low:
        return (2.0 * 3600.0, "empty_response")
    if "insufficient_fund" in low or "insufficient balance" in low or "insufficient fund" in low:
        return (2.0 * 3600.0, "insufficient_fund")
    if "hours mismatch" in low or "market hours mismatch" in low:
        # Align with buy_fail_ttl (≥30m) so Advisor doesn't re-propose into backoff.
        return (30.0 * 60.0, "hours_mismatch")
    if "stuck overnight" in low or "would be stuck overnight" in low or "session exit risk" in low:
        # RH fractional overnight — park until REGULAR / fractional_ok.
        return (3.0 * 3600.0, "overnight_frac")
    if "limit unfilled" in low or (
        "cancelled" in low and ("unfilled" in low or "queued" in low)
    ):
        # Place→cancel→re-approve thrash (RH EXT queued) — stop email spam.
        return (20.0 * 60.0, "limit_unfilled")
    if "invalid product_id" in low or "product_id" in low:
        # Advisor buy routed to wrong broker mid-cycle.
        return (30.0 * 60.0, "broker_route")
    if "left working" in low or "pending fill" in low:
        # Working order already reserved BP — do not re-fire.
        return (15.0 * 60.0, "left_working")
    if any(
        bit in low
        for bit in (
            "below rh crypto",
            "below cb min",
            "dust",
            "too small",
            "rejected small",
            "invalid crypto size",
            "ticket size too small",
        )
    ):
        return (60.0 * 60.0, "size_floor")
    if "buying power" in low or "insufficient sandbox" in low or "insufficient cash" in low:
        return (30.0 * 60.0, "no_bp")
    if "daily rotate cap" in low or "rotate cap" in low:
        return (30.0 * 60.0, "rotate_cap")
    if (
        "no rh crypto quote" in low
        or "crypto quote invalid" in low
        or "no quote" in low
        or "not tradable" in low
        or "not tradeable" in low
    ):
        return (60.0 * 60.0, "no_quote")
    if "pdt entry guard" in low or "pdt entry skip" in low:
        # Slots only free when a day trade rolls off — SMCI 10/8 re-fired 3× in 20s.
        return (60.0 * 60.0, "pdt_guard")
    if "policy / size / empty after filter" in low:
        return (15.0 * 60.0, "policy_filtered")
    return None


def advisor_repeat_miss_spec(
    miss_times: list,
    now: float,
    *,
    window_sec: float = 600.0,
    threshold: int = 3,
    cooldown_sec: float = 20.0 * 60.0,
) -> tuple[list, tuple[float, str] | None]:
    """
    Record one execute-miss at ``now``; park after ``threshold`` misses in ``window_sec``.
    Returns (pruned_times, park_spec_or_None).
    """
    times = [float(t) for t in (miss_times or []) if now - float(t) < window_sec]
    times.append(float(now))
    if len(times) >= max(1, int(threshold)):
        return [], (float(cooldown_sec), "repeat_miss")
    return times, None


_ADVISOR_INFO_NOTE_BITS = (
    "advisor dollars cap",
    "session size",
    "cost basis seeded",
    "frac policy",
    "fractional qty",
)


def advisor_miss_reason(notes, fills=None, execute_skips=None) -> str:
    """
    Pick the note that explains why an approved advisor buy did not fill.
    Informational sizing notes (dollars cap, session size) are never the reason.
    execute_skips is the fallback: throttled/once-per-session notes left SMCI 10/8
    showing only 'buy did not fill' three times in 30s.
    """
    for fill in fills or []:
        st = str((fill or {}).get("status") or "")
        low = st.lower()
        if st and ("consecutive-loss" in low or "fail" in low or "skipped" in low):
            return st
    reasons = []
    for n in notes or []:
        s = str(n or "")
        low = s.lower()
        if not s or any(bit in low for bit in _ADVISOR_INFO_NOTE_BITS):
            continue
        reasons.append(s)
    for s in reasons:
        if advisor_miss_park_spec(s):
            return s
    if reasons:
        return reasons[0]
    skips = [str(s) for s in (execute_skips or []) if str(s or "").strip()]
    if skips:
        return f"buy skipped — {'; '.join(skips[:3])}"
    return "buy did not fill — proposal restored to pending"


def sell_fail_should_skip(store, broker, ticker, *, now=None, ttl_sec=1800):
    """True when this ticker already failed loudly and reason unchanged within TTL."""
    import time
    store = store if isinstance(store, dict) else {}
    key = (str(broker), str(ticker).upper())
    entry = store.get(key)
    if not entry:
        return False
    ts_now = float(now if now is not None else time.time())
    age = ts_now - float(entry.get("ts") or 0)
    entry_ttl = float(entry.get("ttl_sec") or ttl_sec or 1800)
    if age >= entry_ttl:
        store.pop(key, None)
        return False
    return True


def record_sell_fail_backoff(store, broker, ticker, status, *, now=None, ttl_sec=1800):
    """
    First failure for (broker,ticker,reason) → record + return (False, note).
    Duplicate within TTL → return (True, None) meaning caller should skip logging.
    """
    import time
    if not isinstance(store, dict):
        raise TypeError("store must be a dict")
    key = (str(broker), str(ticker).upper())
    reason = str(status or "Fail")[:180]
    use_ttl = sell_fail_ttl_for_status(reason, default_ttl=ttl_sec)
    prev = store.get(key)
    if prev and prev.get("reason") != reason:
        store.pop(key, None)
        prev = None
    if prev and prev.get("reason") == reason:
        prev["hits"] = int(prev.get("hits") or 1) + 1
        return True, None
    ts_now = float(now if now is not None else time.time())
    store[key] = {"reason": reason, "ts": ts_now, "ttl_sec": int(use_ttl), "hits": 1}
    if int(use_ttl) < 60:
        window = f"~{int(use_ttl)}s"
    else:
        window = f"~{int(use_ttl) // 60}m"
    note = (
        f"[{broker}] Sell FAIL [{ticker}]: {reason} — backing off retries "
        f"({window} TTL or until reason changes)"
    )
    return False, note


def buy_fail_ttl_for_status(status, *, default_ttl=900) -> int:
    low = str(status or "").lower()
    if "hours mismatch" in low or "market hours mismatch" in low:
        return max(int(default_ttl or 900), 30 * 60)
    if "empty response" in low or "returned empty" in low:
        return max(int(default_ttl or 900), 2 * 3600)
    if "no rh crypto quote" in low:
        # Per-coin gap (AMP 10/9 re-ranked hourly 03:06–08:00 while other coins quoted).
        return max(int(default_ttl or 900), 3 * 3600)
    if "only purchase" in low or "can only purchase" in low:
        return max(int(default_ttl or 900), 6 * 3600)
    if "24 hour market" in low:
        return _seconds_until_et(7, 0)
    return int(default_ttl or 900)


def buy_fail_should_skip(store, broker, ticker, *, now=None, ttl_sec=900):
    """True when this buy ticker already hit a transient API error within TTL."""
    import time
    store = store if isinstance(store, dict) else {}
    key = (str(broker), str(ticker).upper())
    entry = store.get(key)
    if not entry:
        return False
    ts_now = float(now if now is not None else time.time())
    age = ts_now - float(entry.get("ts") or 0)
    entry_ttl = float(entry.get("ttl_sec") or ttl_sec or 900)
    if age >= entry_ttl:
        store.pop(key, None)
        return False
    return True


def missing_price_session_key(
    broker, ticker, *, session_day: str = "", is_crypto: bool = False,
) -> tuple:
    # Crypto: time-bucket key (30m). Equity: trade-date session key.
    if is_crypto:
        return (str(broker), str(ticker).upper(), "crypto")
    return (str(broker), str(ticker).upper(), str(session_day or ""))


def note_missing_price_miss(
    store,
    broker,
    ticker,
    *,
    session_day: str = "",
    miss_limit: int = 3,
    now=None,
    is_crypto: bool = False,
    crypto_ttl_sec: float = 1800.0,
) -> tuple[bool, int]:
    """
    Count missing/stale live-price misses. After miss_limit, cool the name.
    Equities: cool for the equity trade date. Crypto: cool for crypto_ttl_sec (default 30m).
    Returns (cooled, miss_count).
    """
    import time
    if not isinstance(store, dict):
        raise TypeError("store must be a dict")
    key = missing_price_session_key(
        broker, ticker, session_day=session_day, is_crypto=is_crypto,
    )
    ts_now = float(now if now is not None else time.time())
    entry = store.get(key) or {}
    if entry.get("cooled"):
        if is_crypto:
            age = ts_now - float(entry.get("cooled_at") or entry.get("ts") or 0)
            if age >= float(crypto_ttl_sec or 1800.0):
                store.pop(key, None)
                entry = {}
            else:
                return True, int(entry.get("misses") or miss_limit)
        else:
            return True, int(entry.get("misses") or miss_limit)
    misses = int(entry.get("misses") or 0) + 1
    cooled = misses >= max(1, int(miss_limit or 3))
    store[key] = {
        "misses": misses,
        "cooled": cooled,
        "ts": ts_now,
        "cooled_at": ts_now if cooled else entry.get("cooled_at"),
        "is_crypto": bool(is_crypto),
    }
    return cooled, misses


def missing_price_cooled(
    store, broker, ticker, *, session_day: str = "", is_crypto: bool = False,
    now=None, crypto_ttl_sec: float = 1800.0,
) -> bool:
    if not isinstance(store, dict):
        return False
    import time
    key = missing_price_session_key(
        broker, ticker, session_day=session_day, is_crypto=is_crypto,
    )
    entry = store.get(key) or {}
    if not entry.get("cooled"):
        return False
    if is_crypto:
        ts_now = float(now if now is not None else time.time())
        age = ts_now - float(entry.get("cooled_at") or entry.get("ts") or 0)
        if age >= float(crypto_ttl_sec or 1800.0):
            store.pop(key, None)
            return False
    return True


def record_buy_fail_backoff(store, broker, ticker, status, *, now=None, ttl_sec=900):
    """Record a transient buy failure; return (already_recorded, note_or_none)."""
    import time
    if not isinstance(store, dict):
        raise TypeError("store must be a dict")
    key = (str(broker), str(ticker).upper())
    reason = str(status or "Fail")[:180]
    use_ttl = buy_fail_ttl_for_status(reason, default_ttl=ttl_sec)
    prev = store.get(key)
    if prev and prev.get("reason") != reason:
        store.pop(key, None)
        prev = None
    if prev and prev.get("reason") == reason:
        return True, None
    ts_now = float(now if now is not None else time.time())
    store[key] = {"reason": reason, "ts": ts_now, "ttl_sec": int(use_ttl)}
    note = (
        f"[{broker}] Buy FAIL [{ticker}]: {reason} — backing off retries "
        f"(~{int(use_ttl) // 60}m TTL or until reason changes)"
    )
    return False, note


_DISCORD_BROKER_NAMES = ("Robinhood", "Coinbase", "E*TRADE")


DISCORD_CONTENT_LIMIT = 2000


MAJOR_PLAYS_LEVEL = "Major Plays + Daily Snapshot"


def discord_level_is_major_plays(level) -> bool:
    return "Major Plays" in str(level or "")


def discord_alert_allowed(level, *, is_trade=False, urgent=False, prefix=None, message="") -> bool:
    """Which Discord posts a notification level keeps.

    Major Plays + Daily Snapshot keeps a big-win sell, the 4pm/weekly
    scoreboard, a reauth, and a day-limit halt. Hourly heartbeats, advisor
    chatter, arm/disarm, and routine fills stay in the log.
    """
    lvl = str(level or "")
    if "Disabled Completely" in lvl:
        return False
    if discord_level_is_major_plays(lvl):
        pfx = str(prefix or "").upper()
        msg = str(message or "").upper()
        if "HEARTBEAT" in pfx:
            return False
        if "REPORTS" in pfx:
            return True
        if "REAUTH" in pfx:
            return True
        if "BIG WIN" in msg:
            return True
        if "RISK" in pfx and any(
            k in msg for k in ("LOSS LIMIT", "PROFIT TARGET", "DISARM")
        ):
            return True
        return False
    if is_trade and not urgent and "Important Only" in lvl:
        return False
    return True


def discord_safe_content(text, limit=DISCORD_CONTENT_LIMIT):
    """Strip HTML error pages and cap to Discord's 2000-char content limit (else HTTP 400)."""
    s = str(text or "")
    if "<" in s and ">" in s:
        s = re.sub(r"<(style|script)[^>]*>.*?</\1>", " ", s, flags=re.I | re.S)
        s = re.sub(r"</?[A-Za-z!][^<>]*>", " ", s)
        s = re.sub(r"[ \t]{2,}", " ", s)
    if len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def resolve_discord_broker_tag(
    broker=None,
    message: str = "",
    *,
    cycle_broker=None,
    in_cycle: bool = False,
) -> str:
    """
    Pick the Discord [tag] for an alert.

    Prefer explicit broker=. Else infer from [Robinhood]/[Coinbase]/[E*TRADE]
    in the message body. Else use the active cycle broker when mid-cycle.
    Else "App" — never invent Coinbase from a stale cycle when broker was omitted.
    """
    b = str(broker or "").strip()
    if b:
        return b
    text = str(message or "")
    for name in _DISCORD_BROKER_NAMES:
        needle = f"[{name}]"
        if needle in text:
            return name
    if in_cycle:
        cb = str(cycle_broker or "").strip()
        if cb in _DISCORD_BROKER_NAMES:
            return cb
    return "App"


def discord_broker_from_fills(fills, *, default: str = "App") -> str:
    """Single broker if all fills agree; else default (usually App)."""
    names: list[str] = []
    for f in fills or []:
        if not isinstance(f, dict):
            continue
        b = str(f.get("broker") or "").strip()
        if b and b not in names:
            names.append(b)
    if len(names) == 1:
        return names[0]
    return default


def eod_flatten_discord_label(fills) -> tuple[str, str]:
    """
    Return (broker_tag, message_prefix) for EOD flatten Discord.
    Mixed RH+ET batches must not be tagged E*TRADE only.
    """
    names: list[str] = []
    for f in fills or []:
        if not isinstance(f, dict):
            continue
        b = str(f.get("broker") or "").strip()
        if b and b not in names:
            names.append(b)
    if not names:
        return "App", "EOD flatten"
    if len(names) == 1:
        short = {"Robinhood": "RH", "E*TRADE": "ET", "Coinbase": "CB"}.get(
            names[0], names[0]
        )
        return names[0], f"EOD {short} flatten"
    return "App", "EOD multi-broker flatten"