"""Off-by-default entry safety switches (Jan 1, 2027).

Two settings, both default OFF so current behavior is preserved exactly
until Andrew turns one on in ``settings.json`` (edit while the app is
closed; the GUI save path preserves unknown keys):

- ``block_extended_hours_entries``: when true, no NEW equity entries
  during EXTENDED (07:00-09:30 / 16:00-20:00 ET) or OVERNIGHT
  (20:00-07:00 ET) sessions. Crypto is exempt -- it has no
  extended-hours session (use ``crypto_overnight_block`` for that).
- ``block_new_entries_after_1600_et``: when true, no NEW entries
  (equity or crypto) at or after 16:00 ET. Entries before 16:00 ET
  (including pre-market) are unaffected by this switch alone.

Entry path only: this module is consulted from ``place_buy_order``.
Sells, exits, protective stops, and dust cleanup never consult it, so
already-held positions stay managed with either switch on.

The brokers do not receive the GUI settings dict, so the two booleans
are read from ``settings.json`` next to this module (the same file
``gui.CONFIG_FILE`` points at), cached by mtime. Only these two keys
are extracted; the rest of the file (which may hold credentials) is
never logged or returned. A missing/corrupt file means both switches
are off -- i.e. exactly the pre-existing behavior.

Fail-closed note: if a switch is ON but the ET clock/session cannot be
determined (e.g. tzdata missing), entries are blocked with a loud
warning instead of silently trading through a safety switch Andrew
explicitly enabled. With both switches off, no clock is read at all.
"""
from __future__ import annotations

import json
import logging
import os

_log = logging.getLogger(__name__)

BLOCK_EXTENDED_HOURS_ENTRIES = "block_extended_hours_entries"
BLOCK_NEW_ENTRIES_AFTER_1600_ET = "block_new_entries_after_1600_et"
SETTING_KEYS = (BLOCK_EXTENDED_HOURS_ENTRIES, BLOCK_NEW_ENTRIES_AFTER_1600_ET)

_EXTENDED_LABELS = frozenset({"EXTENDED", "OVERNIGHT"})
_EXTENDED_MARKET_HOURS = frozenset({"extended_hours", "all_day_hours"})

_cache = {"path": None, "mtime": None, "settings": {}}


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return False


def default_settings_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.json")


def load_entry_safety_settings(path=None) -> dict:
    """Return {key: bool} for the two switches from settings.json.

    Missing file / unreadable / corrupt JSON -> both off ({}), matching
    pre-existing behavior. Cached by (path, mtime) so place_buy_order
    does not re-parse the file on every candidate.
    """
    target = path or default_settings_path()
    try:
        mtime = os.path.getmtime(target)
    except OSError:
        return {}
    if _cache["path"] == target and _cache["mtime"] == mtime:
        return dict(_cache["settings"])
    settings = {}
    try:
        with open(target, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            for key in SETTING_KEYS:
                if key in raw:
                    settings[key] = _truthy(raw.get(key))
    except Exception as e:
        # Never log file contents -- settings.json may hold credentials.
        _log.warning(
            "[entry_safety] could not read entry-safety switches from "
            "settings.json (%s) -- treating both as OFF",
            type(e).__name__,
        )
        settings = {}
    _cache.update(path=target, mtime=mtime, settings=dict(settings))
    return settings


def _now_et(now_et=None):
    if now_et is not None:
        return now_et
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo("America/New_York"))


def _is_extended_session(session_label=None, use_ext_hours=None, market_hours=None,
                         now_et=None) -> bool:
    label = str(session_label or "").strip().upper()
    if label:
        return label in _EXTENDED_LABELS
    if use_ext_hours:
        return True
    if str(market_hours or "").strip().lower() in _EXTENDED_MARKET_HOURS:
        return True
    if use_ext_hours is not None or market_hours:
        # Caller supplied explicit regular-hours flags -- trust them.
        return False
    # No session info from caller: derive from the shared equity clock.
    from market_calendar import equity_session_info

    info = equity_session_info(_now_et(now_et))
    return str(info.get("label") or "").upper() in _EXTENDED_LABELS


def entry_safety_block(settings=None, *, is_crypto=False, session_label=None,
                       use_ext_hours=None, market_hours=None, now_et=None):
    """Return (blocked, reason). Both switches off -> (False, "") always."""
    s = settings or {}
    block_ext = _truthy(s.get(BLOCK_EXTENDED_HOURS_ENTRIES, False))
    block_1600 = _truthy(s.get(BLOCK_NEW_ENTRIES_AFTER_1600_ET, False))
    if not block_ext and not block_1600:
        return False, ""

    if block_ext and not is_crypto:
        try:
            extended = _is_extended_session(
                session_label=session_label,
                use_ext_hours=use_ext_hours,
                market_hours=market_hours,
                now_et=now_et,
            )
        except Exception as e:
            _log.warning(
                "[entry_safety] session check failed (%s) with %s ON -- "
                "blocking entry (install tzdata)",
                e, BLOCK_EXTENDED_HOURS_ENTRIES,
            )
            return True, (
                "extended-hours entry block is ON but the ET session "
                "could not be determined -- entry blocked (install tzdata)"
            )
        if extended:
            label = str(session_label or "").strip().upper()
            where = f" ({label})" if label else ""
            return True, (
                f"extended-hours entries blocked by "
                f"{BLOCK_EXTENDED_HOURS_ENTRIES}{where} -- "
                "new equity entries wait for regular hours"
            )

    if block_1600:
        try:
            now = _now_et(now_et)
            minutes = now.hour * 60 + now.minute + now.second / 60.0
        except Exception as e:
            _log.warning(
                "[entry_safety] ET clock check failed (%s) with %s ON -- "
                "blocking entry (install tzdata)",
                e, BLOCK_NEW_ENTRIES_AFTER_1600_ET,
            )
            return True, (
                "no-new-entries-after-16:00 ET block is ON but the ET "
                "clock could not be determined -- entry blocked (install tzdata)"
            )
        if minutes >= 16 * 60:
            return True, (
                f"no new entries at/after 16:00 ET "
                f"({BLOCK_NEW_ENTRIES_AFTER_1600_ET}, now "
                f"{now.hour:02d}:{now.minute:02d} ET)"
            )

    return False, ""


def check_entry_safety(*, is_crypto=False, session_label=None, use_ext_hours=None,
                       market_hours=None, settings=None, now_et=None):
    """place_buy_order entry point: settings=None reads settings.json."""
    if settings is None:
        settings = load_entry_safety_settings()
    return entry_safety_block(
        settings,
        is_crypto=is_crypto,
        session_label=session_label,
        use_ext_hours=use_ext_hours,
        market_hours=market_hours,
        now_et=now_et,
    )
