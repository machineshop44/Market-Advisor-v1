"""
AI Desk Advisor — plain-English trade briefs + health digests for small-book traders.

Uses API keys on the trading PC. Preferred provider tries first; remaining keys failover
in order; local rules when the chain is exhausted.

Free-tier friendly: Gemini, Groq (console.groq.com), OpenRouter free models.
Paid optional: OpenAI, xAI Grok (console.x.ai). Cursor's bundled Grok chat is separate —
the desk cannot use Cursor's key.

When ask-before-apply is on, the desk auto-applies approve/skip under hard rails
(DD pause, halt, min ticket) so beginners do not babysit every ticket.
"""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Any

import requests

VERDICT_APPROVE = "approve"
VERDICT_SKIP = "skip"
VERDICT_WAIT = "wait"

# Free-first defaults; paid OpenAI/xAI still work when keys are present.
CLOUD_PROVIDERS = ("gemini", "groq", "openrouter", "openai", "xai")
_DEFAULT_FAILOVER_ORDER = "gemini,groq,openrouter,openai,xai"

_DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
_DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
# Free-tier Groq: prefer Instant / GPT-OSS — llama-3.3-70b is often Enterprise-only (404).
_DEFAULT_GROQ_MODEL = "llama-3.1-8b-instant"
_GROQ_MODEL_FALLBACKS = (
    "llama-3.1-8b-instant",
    "openai/gpt-oss-20b",
    "openai/gpt-oss-120b",
)
# OpenRouter :free catalog rotates — keep several current free ids.
_DEFAULT_OPENROUTER_MODEL = "google/gemma-4-26b-a4b-it:free"
_OPENROUTER_MODEL_FALLBACKS = (
    "google/gemma-4-26b-a4b-it:free",
    "google/gemma-4-31b-it:free",
    "z-ai/glm-5.2:free",
    "nvidia/nemotron-3.5-lightning:free",
    "meta-llama/llama-3.3-70b-instruct:free",
    "meta-llama/llama-3.2-3b-instruct:free",
)
# Tool-capable default so Grok can web/X-search on top of our research pack.
_DEFAULT_XAI_MODEL = "grok-4.3"
_XAI_CHAT_URL = "https://api.x.ai/v1/chat/completions"
_XAI_RESPONSES_URL = "https://api.x.ai/v1/responses"
_GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
_OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
# Preference order when auto-picking from ListModels (newer flash first).
_GEMINI_MODEL_PREFER = (
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-3-flash-preview",
    "gemini-3.6-flash",
    "gemini-3-flash",
    "gemini-2.0-flash",
    "gemini-2.0-flash-lite",
)

_models_cache: dict[str, tuple[float, list[str]]] = {}
_MODELS_CACHE_TTL = 300.0
_last_gemini_model_used = ""
_last_compat_model_used = ""
# Per-thread record of cloud calls for the Ollama shadow comparison (None when off).
_shadow_tls = threading.local()

# Models and providers that recently failed, so each proposal doesn't repeat the same wait.
_model_cooldown: dict[tuple[str, str], float] = {}
_provider_cooldown: dict[str, tuple[float, str]] = {}
_recent_verdicts: dict[tuple[str, str], dict] = {}
_REUSE_VERDICT_SEC = 90 * 60.0


def _model_resting(provider: str, model: str) -> bool:
    return _model_cooldown.get((provider, model), 0.0) > time.time()


def _rest_model(provider: str, model: str, seconds: float) -> None:
    _model_cooldown[(provider, model)] = time.time() + seconds


def _rest_provider_on_error(provider: str, err: str) -> None:
    low = str(err or "").lower()
    if "no credits" in low or (
        provider in ("openai", "xai") and ("insufficient_quota" in low or "exceeded your current quota" in low)
    ):
        _provider_cooldown[provider] = (time.time() + 6 * 3600.0, err)
    elif "empty response" in low or "response not json (empty)" in low:
        _provider_cooldown[provider] = (time.time() + 15 * 60.0, err)


def _note_model_used(model: str) -> None:
    _shadow_tls.model_used = model

# Per-provider call budgets (override via settings caps)
_ai_budgets: dict[str, dict[str, Any]] = {}
# Legacy aliases kept for older tests that clear module globals directly
_ai_call_times: list[float] = []
_ai_day_key: str = ""
_ai_day_count: int = 0


def normalize_cloud_provider(provider: str | None) -> str:
    p = str(provider or "").strip().lower()
    if p == "grok":
        return "xai"
    return p if p in CLOUD_PROVIDERS else ""


def budget_defaults_for_source(source: str) -> tuple[int, int]:
    """(per_minute, per_day) sensible caps by provider."""
    src = normalize_cloud_provider(source) or str(source or "").strip().lower()
    if src == "xai":
        # Paid xAI — day trader desk needs many briefs; not free-Gemini 20/day.
        return 20, 400
    if src == "openai":
        return 10, 120
    if src == "groq":
        # Free plan often ~30 RPM / high RPD — stay conservative for JSON briefs.
        return 20, 400
    if src == "openrouter":
        # Free models vary; keep modest to avoid 429 storms.
        return 8, 80
    # Gemini free-tier caution
    return 4, 20


def reset_ai_budgets() -> None:
    """Test helper — clear all provider budget slots."""
    global _ai_call_times, _ai_day_key, _ai_day_count
    _ai_budgets.clear()
    _model_cooldown.clear()
    _provider_cooldown.clear()
    _recent_verdicts.clear()
    _ai_call_times = []
    _ai_day_key = ""
    _ai_day_count = 0


def _budget_slot(provider: str | None) -> dict[str, Any]:
    p = normalize_cloud_provider(provider) or "default"
    slot = _ai_budgets.get(p)
    if slot is None:
        slot = {"times": [], "day_key": "", "day_count": 0}
        _ai_budgets[p] = slot
    return slot


def _sync_legacy_budget_globals(slot: dict[str, Any]) -> None:
    global _ai_call_times, _ai_day_key, _ai_day_count
    _ai_call_times = slot["times"]
    _ai_day_key = slot["day_key"]
    _ai_day_count = int(slot["day_count"] or 0)


def _ai_budget_limits(settings: dict | None, provider: str | None) -> tuple[int, int]:
    """Per-provider soft caps (failover skips exhausted providers). No shared UI knobs."""
    s = settings or {}
    src = normalize_cloud_provider(provider) or resolve_ai_source(s)
    per_min, per_day = budget_defaults_for_source(src)
    p = normalize_cloud_provider(provider)
    if p:
        try:
            if s.get(f"advisor_ai_max_per_minute_{p}") is not None:
                per_min = int(s.get(f"advisor_ai_max_per_minute_{p}"))
        except (TypeError, ValueError):
            pass
        try:
            if s.get(f"advisor_ai_max_per_day_{p}") is not None:
                per_day = int(s.get(f"advisor_ai_max_per_day_{p}"))
        except (TypeError, ValueError):
            pass
    per_min = max(1, min(120, per_min))
    per_day = max(1, min(5000, per_day))
    return per_min, per_day


def _ai_budget_ok(
    settings: dict | None, provider: str | None = None,
) -> tuple[bool, str]:
    """Enforce per-minute / per-day caps (per cloud provider)."""
    # Honor legacy tests that mutate module globals directly
    p = normalize_cloud_provider(provider) or resolve_ai_source(settings)
    slot = _budget_slot(p)
    if provider is None and _ai_call_times is not slot["times"]:
        # Tests may have cleared/replaced the legacy list — prefer it for default slot
        slot["times"] = _ai_call_times
        slot["day_key"] = _ai_day_key
        slot["day_count"] = _ai_day_count
    per_min, per_day = _ai_budget_limits(settings, p)
    now = time.time()
    day = _budget_day()
    if day != slot["day_key"]:
        slot["day_key"] = day
        slot["day_count"] = 0
    if int(slot["day_count"] or 0) >= per_day:
        _sync_legacy_budget_globals(slot)
        return False, f"{p or 'ai'} daily budget ({per_day}/day) exhausted"
    times = slot["times"]
    while times and now - times[0] > 60.0:
        times.pop(0)
    if len(times) >= per_min:
        _sync_legacy_budget_globals(slot)
        return False, f"{p or 'ai'} per-minute budget ({per_min}/min)"
    _sync_legacy_budget_globals(slot)
    return True, ""


def _budget_day() -> str:
    """Budget day in ET — the PC clock may be UTC, which reset the count at 8pm ET."""
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
    except Exception:
        return time.strftime("%Y-%m-%d", time.localtime())


def _background_budget_ok(settings: dict | None, provider: str | None) -> bool:
    """
    Background digests (desk health every 15m) may use at most half a provider's daily
    budget — 10/14 Gemini's 20/day was gone by 00:41 and trade proposals fell to local.
    """
    p = normalize_cloud_provider(provider) or resolve_ai_source(settings)
    _per_min, per_day = _ai_budget_limits(settings, p)
    slot = _budget_slot(p)
    day = _budget_day()
    used = int(slot["day_count"] or 0) if slot["day_key"] == day else 0
    return used < per_day // 2


def _ai_budget_record(provider: str | None = None):
    p = normalize_cloud_provider(provider) or resolve_ai_source(None) or "default"
    slot = _budget_slot(p)
    if provider is None and _ai_call_times is not slot["times"]:
        slot["times"] = _ai_call_times
        slot["day_key"] = _ai_day_key
        slot["day_count"] = _ai_day_count
    slot["times"].append(time.time())
    slot["day_count"] = int(slot["day_count"] or 0) + 1
    _sync_legacy_budget_globals(slot)


def resolve_ai_source(settings: dict | None) -> str:
    """Preferred source: local | gemini | groq | openrouter | openai | xai."""
    s = settings or {}
    src = str(s.get("advisor_ai_source") or "").strip().lower()
    if src == "grok":
        return "xai"
    if src == "local" or src in CLOUD_PROVIDERS:
        return src
    if not bool(s.get("advisor_ai_enabled", True)):
        return "local"
    prov = str(s.get("advisor_ai_provider") or "gemini").strip().lower()
    if prov == "grok":
        prov = "xai"
    return prov if prov in CLOUD_PROVIDERS else "gemini"


def ai_enabled(settings: dict | None) -> bool:
    return resolve_ai_source(settings) != "local"


def parse_failover_order(settings: dict | None) -> list[str]:
    """Ordered cloud providers for failover (unique, valid only)."""
    s = settings or {}
    raw = str(s.get("advisor_ai_failover_order") or _DEFAULT_FAILOVER_ORDER)
    out: list[str] = []
    for part in raw.replace(";", ",").split(","):
        p = normalize_cloud_provider(part)
        if p and p not in out:
            out.append(p)
    for p in CLOUD_PROVIDERS:
        if p not in out:
            out.append(p)
    return out


def resolve_api_key(settings: dict | None = None) -> str:
    """Legacy shared key (primary / old single-key installs)."""
    try:
        import credentials as cred

        return cred.resolve_advisor_api_key(settings)
    except Exception:
        return str((settings or {}).get("advisor_ai_api_key") or "").strip()


def resolve_provider_api_key(provider: str | None, settings: dict | None = None) -> str:
    """Per-provider key, then legacy shared key when provider is preferred source."""
    p = normalize_cloud_provider(provider)
    if not p:
        return ""
    s = settings or {}
    try:
        import credentials as cred

        key = cred.resolve_advisor_api_key_for_provider(p, s)
        if key:
            return key
    except Exception:
        pass
    key = str(s.get(f"advisor_ai_api_key_{p}") or "").strip()
    if key:
        return key
    if resolve_ai_source(s) == p:
        return resolve_api_key(s)
    return ""


def cloud_provider_chain(settings: dict | None) -> list[str]:
    """Providers to try, preferred first, only those with a key."""
    s = settings or {}
    if not ai_enabled(s):
        return []
    primary = resolve_ai_source(s)
    order = parse_failover_order(s)
    chain: list[str] = []
    if primary in CLOUD_PROVIDERS:
        chain.append(primary)
    failover_on = bool(s.get("advisor_ai_failover_enabled", True))
    if failover_on:
        for p in order:
            if p not in chain:
                chain.append(p)
    else:
        chain = [primary] if primary in CLOUD_PROVIDERS else []
    return [p for p in chain if resolve_provider_api_key(p, s)]


def ai_configured(settings: dict | None) -> bool:
    s = settings or {}
    if not ai_enabled(s):
        return False
    if cloud_provider_chain(s):
        return True
    # Single legacy key still counts when preferred is cloud
    return resolve_ai_source(s) in CLOUD_PROVIDERS and bool(resolve_api_key(s))


def _provider(settings: dict | None) -> str:
    src = resolve_ai_source(settings)
    if src in CLOUD_PROVIDERS:
        return src
    chain = cloud_provider_chain(settings)
    return chain[0] if chain else "gemini"


def _model(settings: dict | None, provider: str | None = None) -> str:
    """Per-provider default model. Optional advisor_ai_model_<provider> override only."""
    s = settings or {}
    p = normalize_cloud_provider(provider) or _provider(s)
    # Per-provider override only — never reuse a shared Gemini model id on Groq/OpenAI/etc.
    custom = str(s.get(f"advisor_ai_model_{p}") or "").strip()
    if custom:
        return custom
    if p == "openai":
        return _DEFAULT_OPENAI_MODEL
    if p == "xai":
        return _DEFAULT_XAI_MODEL
    if p == "groq":
        return _DEFAULT_GROQ_MODEL
    if p == "openrouter":
        return _DEFAULT_OPENROUTER_MODEL
    return _DEFAULT_GEMINI_MODEL


def _clamp_verdict(v: str) -> str:
    v = str(v or "").strip().lower()
    if v in (VERDICT_APPROVE, VERDICT_SKIP, VERDICT_WAIT):
        return v
    if v in ("buy", "yes", "go"):
        return VERDICT_APPROVE
    if v in ("no", "reject", "pass"):
        return VERDICT_SKIP
    return VERDICT_WAIT


# Re-ask window after skip/wait (minutes). Desk honors this before proposing again.
_RETRY_AFTER_MIN_DEFAULT_SKIP = 20
_RETRY_AFTER_MIN_DEFAULT_WAIT = 12
_RETRY_AFTER_MIN_FLOOR = 5
_RETRY_AFTER_MIN_CAP_SKIP = 180
_RETRY_AFTER_MIN_CAP_WAIT = 60


def clamp_retry_after_min(value, *, verdict: str = "") -> int:
    """Sanitize advisor-provided wait minutes before re-asking the same name."""
    v = str(verdict or "").strip().lower()
    if v == VERDICT_APPROVE:
        return 0
    try:
        mins = int(float(value))
    except (TypeError, ValueError):
        mins = 0
    if mins <= 0:
        mins = (
            _RETRY_AFTER_MIN_DEFAULT_WAIT
            if v == VERDICT_WAIT
            else _RETRY_AFTER_MIN_DEFAULT_SKIP
        )
    cap = _RETRY_AFTER_MIN_CAP_WAIT if v == VERDICT_WAIT else _RETRY_AFTER_MIN_CAP_SKIP
    return max(_RETRY_AFTER_MIN_FLOOR, min(int(mins), int(cap)))


def default_retry_after_min(
    *,
    verdict: str,
    reasons: list | None = None,
    proposal: dict | None = None,
) -> int:
    """Local heuristic when the model did not (or cannot) pick a wait window."""
    v = str(verdict or "").strip().lower()
    if v == VERDICT_APPROVE:
        return 0
    blob = " ".join(str(r) for r in (reasons or [])).lower()
    prop = proposal or {}
    if bool(prop.get("regime_caution")) or "regime" in blob or "downtrend" in blob:
        return 45  # SPY/BTC gates do not flip every pulse
    if "drawdown" in blob or "dd pause" in blob or "dd_pause" in blob:
        return 60
    if "halt" in blob or "offline" in blob or "reauth" in blob:
        return 15
    if "affordable" in blob or "eats almost" in blob or "above affordable" in blob:
        return 60
    if "weak" in blob or "score" in blob:
        return 20
    if v == VERDICT_WAIT:
        return _RETRY_AFTER_MIN_DEFAULT_WAIT
    return _RETRY_AFTER_MIN_DEFAULT_SKIP


def _with_retry_after(out: dict, proposal: dict | None = None, reasons: list | None = None) -> dict:
    """Ensure every analyze result carries retry_after_min for desk cooldowns."""
    if not isinstance(out, dict):
        return out
    verdict = _clamp_verdict(out.get("verdict"))
    raw = out.get("retry_after_min")
    if raw is None or raw == "":
        mins = default_retry_after_min(
            verdict=verdict, reasons=reasons, proposal=proposal,
        )
    else:
        mins = clamp_retry_after_min(raw, verdict=verdict)
        # If model returned junk that collapsed to default, still ok
    if verdict == VERDICT_APPROVE:
        out["retry_after_min"] = 0
    else:
        out["retry_after_min"] = int(mins)
    return out


_research_cache: dict[str, tuple[float, dict]] = {}
_RESEARCH_TTL_SEC = 120.0

# Share of a normal session's stock volume traded by this fraction of the session.
_VOLUME_CURVE = ((0.0, 0.0), (0.08, 0.15), (0.25, 0.33), (0.5, 0.52), (0.75, 0.71), (0.92, 0.88), (1.0, 1.0))


def _session_volume_share(bar_day, now=None) -> float:
    """Fraction of the day's stock volume expected by now; 1.0 once that session is over."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    now = now or datetime.now(ZoneInfo("America/New_York"))
    if bar_day != now.date():
        return 1.0
    try:
        from market_calendar import regular_close_hour
        close = float(regular_close_hour(bar_day))
    except Exception:
        close = 16.0
    hour = now.hour + now.minute / 60.0
    if hour >= close:
        return 1.0
    frac = max(0.0, (hour - 9.5) / max(1.0, close - 9.5))
    for (x0, y0), (x1, y1) in zip(_VOLUME_CURVE, _VOLUME_CURVE[1:]):
        if frac <= x1:
            return y0 + (y1 - y0) * (frac - x0) / (x1 - x0)
    return 1.0


def build_research_pack(proposal: dict, context: dict | None = None) -> dict:
    """
    Fresh facts for Gemini — not model web search. We gather; the model judges.
    Cached ~2 min per ticker so auto-apply bursts stay snappy.
    """
    tick = str(proposal.get("ticker") or "").replace("-USD", "").upper().strip()
    if not tick:
        return {"ok": False, "notes": ["no ticker"]}
    now = time.time()
    hit = _research_cache.get(tick)
    if hit and now - float(hit[0] or 0.0) < _RESEARCH_TTL_SEC:
        return dict(hit[1])

    ctx = context or {}
    is_crypto = "crypto" in str(proposal.get("asset_type") or "").lower() or bool(
        proposal.get("is_crypto")
    )
    if not is_crypto:
        try:
            from crypto_symbols import KNOWN_CRYPTOS
            if tick in KNOWN_CRYPTOS:
                is_crypto = True
        except Exception:
            pass
    yahoo = f"{tick}-USD" if is_crypto else tick
    pack: dict[str, Any] = {
        "ticker": tick,
        "yahoo_symbol": yahoo,
        "ok": True,
        "price_action": {},
        "book_history": {},
        "regime": ctx.get("regime"),
        "notes": [],
    }

    # Price / volume — short history only (worker thread; still keep it light)
    try:
        import yfinance as yf

        df = yf.Ticker(yahoo).history(period="5d", interval="1d")
        if df is not None and len(df) >= 2:
            closes = [float(x) for x in df["Close"].tolist() if x == x]
            vols = []
            if "Volume" in df.columns:
                vols = [float(x) for x in df["Volume"].tolist() if x == x]
            if len(closes) >= 2 and closes[-2] > 0:
                chg = (closes[-1] / closes[-2] - 1.0) * 100.0
                pack["price_action"]["last_close"] = round(closes[-1], 6)
                pack["price_action"]["day_chg_pct"] = round(chg, 2)
                pack["notes"].append(f"1d change {chg:+.1f}%")
            if len(closes) >= 3 and closes[0] > 0:
                chg5 = (closes[-1] / closes[0] - 1.0) * 100.0
                pack["price_action"]["chg_5d_pct"] = round(chg5, 2)
                pack["notes"].append(f"~5d change {chg5:+.1f}%")
            share = 1.0
            if not is_crypto and len(vols) >= 2:
                try:
                    share = _session_volume_share(df.index[-1].date())
                except Exception:
                    share = 1.0
            if len(vols) >= 2 and vols[-2] > 0 and share < 0.15:
                pack["notes"].append("volume not judged yet (session just opened)")
            elif len(vols) >= 2 and vols[-2] > 0:
                vratio = vols[-1] / (vols[-2] * share)
                basis = "pace vs prior day" if share < 1.0 else "vs prior day"
                pack["price_action"]["vol_vs_prior"] = round(vratio, 2)
                if share < 1.0:
                    pack["price_action"]["vol_basis"] = "pace for this time of day"
                if vratio >= 1.5:
                    pack["notes"].append(f"volume elevated {basis}")
                elif vratio <= 0.6:
                    pack["notes"].append(f"volume light {basis}")
        else:
            pack["notes"].append("no recent daily bars")
    except Exception as e:
        pack["notes"].append(f"price fetch limited: {str(e)[:80]}")

    # Our own fills for this name — cheap "did we already get burned?" signal
    try:
        import journal as journal_mod

        rows = journal_mod.read_since_days(days=14, limit=1500)
        buys = sells = 0
        pnlish = 0.0
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            t = str(r.get("ticker") or "").replace("-USD", "").upper()
            if t != tick:
                continue
            side = str(r.get("side") or r.get("action") or "").upper()
            if side.startswith("BUY") or side == "BUY":
                buys += 1
            elif side.startswith("SELL") or side == "SELL":
                sells += 1
            try:
                pnlish += float(r.get("pnl") or r.get("realized_pnl") or 0.0)
            except (TypeError, ValueError):
                pass
        pack["book_history"] = {
            "buys_14d": buys,
            "sells_14d": sells,
            "realized_pnl_hint": round(pnlish, 2),
        }
        if buys or sells:
            pack["notes"].append(
                f"desk traded {tick} {buys} buys / {sells} sells in 14d"
                + (f" · pnl hint ${pnlish:+.2f}" if abs(pnlish) > 0.01 else "")
            )
        else:
            pack["notes"].append(f"no desk fills on {tick} in 14d")
    except Exception:
        pack["notes"].append("journal history unavailable")

    # Proposal / scanner crumbs already computed locally
    try:
        score = float(proposal.get("score") or 0)
        pack["scanner_score"] = round(score, 1)
    except (TypeError, ValueError):
        pass
    if proposal.get("regime_caution"):
        pack["notes"].append("local regime caution on this name")
    try:
        from scoring import tape_context_note

        tape = tape_context_note()
        if tape:
            pack["notes"].append(tape)
            pack["tape"] = tape
    except Exception:
        pass

    _research_cache[tick] = (now, pack)
    return dict(pack)


def _fractional_ticket(proposal: dict, context: dict | None) -> bool | None:
    """Whether this stock ticket can be bought as a fraction. None when unknown."""
    flag = (context or {}).get("fractional_equity_ok")
    if flag is not None:
        return bool(flag)
    if proposal.get("allow_fractional") or proposal.get("news_catalyst"):
        return True
    return None


def _unfundable_reason(proposal: dict, context: dict | None) -> str:
    """A whole-share-only ticket whose single share costs more than the buying power."""
    if _is_crypto_proposal(proposal) or _fractional_ticket(proposal, context) is not False:
        return ""
    if proposal.get("rotate_from"):
        return ""
    try:
        price = float(proposal.get("price") or 0)
        bp = float((context or {}).get("buying_power") or 0)
    except (TypeError, ValueError):
        return ""
    if price > 0 and bp > 0 and price > bp:
        return f"1 share ~${price:.2f} is above ${bp:.2f} buying power and fractional buys are off"
    return ""


def local_analyze_proposal(proposal: dict, context: dict | None = None) -> dict:
    """Rule-based brief when no API key — still useful for beginners."""
    ctx = context or {}
    tick = str(proposal.get("ticker") or "?").upper()
    broker = str(proposal.get("broker") or "?")
    dollars = float(proposal.get("dollars") or 0)
    price = float(proposal.get("price") or 0)
    score = float(proposal.get("score") or 0)
    engine = str(proposal.get("engine") or "")
    bp = float(ctx.get("buying_power") or 0)
    equity = float(ctx.get("equity") or 0)
    posture = str(ctx.get("posture") or "balanced")
    dd_pause = bool(ctx.get("dd_paused"))
    session = str(ctx.get("session") or "")
    max_sh = float(ctx.get("max_affordable_share_price") or 0)
    deploy = float(ctx.get("deployable_bp") or bp)

    reasons_skip = []
    reasons_ok = []
    regime_caution = bool(proposal.get("regime_caution"))
    allow_regime = bool(ctx.get("allow_buys_when_regime_blocked"))
    asset_l = str(proposal.get("asset_type") or "").lower()
    engine_l = str(proposal.get("engine") or "").lower()
    try:
        from crypto_symbols import KNOWN_CRYPTOS as _KNOWN_CRYPTOS
    except Exception:
        _KNOWN_CRYPTOS = frozenset(
            {"BTC", "ETH", "SOL", "DOGE", "XRP", "ADA", "DOT", "AVAX", "LINK"}
        )
    is_crypto_prop = (
        "crypto" in asset_l
        or engine_l == "crypto"
        or tick in _KNOWN_CRYPTOS
    )

    if regime_caution and not allow_regime:
        reasons_skip.append("Regime: SPY/BTC gate blocked (override off)")

    desk_mode = str(ctx.get("desk_mode") or "swing").lower()
    if desk_mode == "intraday":
        reasons_ok.append("Desk mode: Intraday (equities R-ladder; Swing soup off)")
        if ctx.get("intraday_buys_ok") is False:
            reasons_skip.append(
                str(ctx.get("intraday_gate") or "Intraday sleeve under min book")
            )
        if is_crypto_prop:
            reasons_skip.append("Intraday Mode — crypto buys off (hard separation)")
    else:
        reasons_ok.append("Desk mode: Swing / Risk Desk")

    for blk in ctx.get("blockers") or []:
        code = str(blk.get("code") or "")
        msg = str(blk.get("message") or code)
        if code in ("halt", "offline", "reauth", "dd_pause", "low_bp"):
            reasons_skip.append(msg)
        elif code == "regime_equity":
            # SPY gate applies to equities only — don't skip crypto on SPY disagree
            if is_crypto_prop:
                continue
            if regime_caution and allow_regime:
                reasons_ok.append(
                    f"SPY gate blocked scan — manual/AI override only ({msg})"
                )
            else:
                reasons_skip.append(msg)
        elif code == "regime_crypto":
            # BTC gate applies to crypto only
            if not is_crypto_prop:
                continue
            if regime_caution and allow_regime:
                reasons_ok.append(
                    f"BTC gate blocked scan — manual/AI override only ({msg})"
                )
            else:
                reasons_skip.append(msg)

    if dd_pause and not any("drawdown" in r.lower() or "dd" in r.lower() for r in reasons_skip):
        reasons_skip.append(f"drawdown pause active ({ctx.get('dd_reason') or 'peak/day DD'})")
    fractional = bool(_fractional_ticket(proposal, ctx)) and 0 < dollars < price
    whole_only = not is_crypto_prop and not fractional
    if whole_only and price > 0 and max_sh > 0 and price > max_sh:
        reasons_skip.append(f"${price:.2f}/share above affordable max ~${max_sh:.0f} on {broker}")
    if whole_only and price > 0 and bp > 0 and price > bp * 0.95:
        reasons_skip.append(f"1 share ~${price:.0f} eats almost all ${bp:.0f} BP on {broker}")
    overnight = proposal.get("overnight") if isinstance(proposal.get("overnight"), dict) else None
    if overnight is not None:
        if not overnight.get("ok"):
            reasons_skip.append(str(overnight.get("summary") or "late-day: not an overnight hold"))
        else:
            reasons_ok.append(
                f"late-day overnight hold — {overnight.get('summary') or 'history checks pass'}"
            )
    if score < 50:
        reasons_skip.append(f"score {score:.0f} is weak for this book")
    elif score >= 70:
        reasons_ok.append(f"strong scanner score ({score:.0f})")
    if equity > 0 and equity < 500:
        reasons_ok.append("small-book mode — prefer fewer, larger tickets")
    if session and session not in ("REGULAR", "EXTENDED", "OVERNIGHT"):
        reasons_ok.append(f"session {session}")

    if reasons_skip:
        brief = (
            f"Skip {tick}: " + "; ".join(reasons_skip[:2])
            + (f". {engine} signal on {broker}." if engine else ".")
        )
        retry = default_retry_after_min(
            verdict=VERDICT_SKIP, reasons=reasons_skip, proposal=proposal,
        )
        return _with_retry_after(
            {
                "verdict": VERDICT_SKIP,
                "brief": brief[:420],
                "detail": "; ".join(reasons_skip),
                "source": "local",
                "ok": True,
                "retry_after_min": retry,
            },
            proposal=proposal,
            reasons=reasons_skip,
        )

    brief_parts = [f"{broker} {engine or 'scan'} wants ~${dollars:.0f} of {tick}"]
    if reasons_ok:
        brief_parts.append(reasons_ok[0])
    # Desk mode is reasons_ok[0]. A passing overnight check is later in the list
    # and was dropped from the brief the desk actually reads.
    for line in reasons_ok or []:
        if "overnight" in str(line).lower() and line not in brief_parts:
            brief_parts.append(line)
    brief_parts.append(f"Posture {posture}. Desk will auto-apply if safety rails OK.")
    # B3 — three desk bullets: fee go/no-go, leftover BP, sleeve alts
    bullets = []
    try:
        import auto_cycle as _ac
        fee_ok = None
        fee_why = ""
        if dollars > 0 and score > 0:
            fee_ok = score >= 55
            fee_why = "" if fee_ok else f"score {score:.0f} thin vs fee bar"
        leftover = max(0.0, float(bp or 0) - float(dollars or 0))
        alts = []
        for a in (ctx.get("sleeve_alts") or [])[:2]:
            alts.append(a)
        bullets = _ac.advisor_packet_bullets(
            fee_ok=fee_ok,
            fee_why=fee_why,
            leftover_bp=leftover,
            top_ticket=dollars,
            alts=alts,
        )
        if bullets:
            brief_parts.append(" | ".join(bullets))
    except Exception:
        bullets = []
    # Autopilot bar: ≥70 clear approve; 55–69 wait for cloud/human (was ≥55).
    if score >= 70:
        verdict = VERDICT_APPROVE
    elif score >= 55:
        verdict = VERDICT_WAIT
    else:
        verdict = VERDICT_WAIT
    detail_bits = list(reasons_ok) if reasons_ok else []
    if bullets:
        detail_bits.extend(bullets)
    if not detail_bits:
        detail_bits.append(
            f"Score {score:.0f} needs ≥70 for local auto-approve"
            if score < 70
            else "No hard blockers from local rules."
        )
    return _with_retry_after(
        {
            "verdict": verdict,
            "brief": " ".join(brief_parts)[:420],
            "detail": "; ".join(detail_bits),
            "packet_bullets": list(bullets),
            "source": "local",
            "ok": True,
            "retry_after_min": default_retry_after_min(
                verdict=verdict, reasons=reasons_ok, proposal=proposal,
            ),
        },
        proposal=proposal,
        reasons=reasons_ok,
    )


def _json_dict(s: str) -> dict | None:
    for cand in (s, re.sub(r",\s*([}\]])", r"\1", s)):
        try:
            obj = json.loads(cand)
        except Exception:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _extract_json_object(text: str) -> dict | None:
    """
    Verdict JSON from a model reply. Groq/OpenRouter free models wrap it in fences, add a
    second {...}, leave trailing commas, or hit max_tokens mid-object (10/14 'not JSON').
    """
    if not text:
        return None
    text = re.sub(r"<think>[\s\S]*?</think>", "", text.strip(), flags=re.I)
    text = re.sub(r"```(?:json)?", "", text, flags=re.I).strip()
    obj = _json_dict(text)
    if obj is not None:
        return obj
    # Balanced-brace candidates, first that parses wins (greedy match spans two objects).
    starts = [i for i, ch in enumerate(text) if ch == "{"]
    for st in starts:
        depth = 0
        for j in range(st, len(text)):
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
                if depth == 0:
                    obj = _json_dict(text[st:j + 1])
                    if obj is not None:
                        return obj
                    break
    # Truncated reply: keep the verdict if it made it out.
    m = re.search(r'"verdict"\s*:\s*"([A-Za-z_]+)"', text)
    if m:
        d = re.search(r'"detail"\s*:\s*"((?:[^"\\]|\\.)*)', text)
        b = re.search(r'"brief"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
        out = {"verdict": m.group(1), "detail": (d.group(1) if d else "")[:500]}
        if b:
            out["brief"] = b.group(1)[:500]
        return out
    return None


def _proposal_prompt(
    proposal: dict,
    context: dict | None,
    research: dict | None = None,
    *,
    live_research: bool = False,
) -> str:
    ctx = context or {}
    tick = str(proposal.get("ticker") or "?").upper()
    is_crypto = _is_crypto_proposal(proposal)
    shown = {
        k: v for k, v in proposal.items()
        if not str(k).startswith(("ai_", "_")) and k not in ("created_at", "updated_at", "expires_at")
    }
    fractional = _fractional_ticket(proposal, ctx)
    if fractional is not None and not is_crypto:
        shown["allow_fractional"] = fractional
    max_share = ctx.get("max_affordable_share_price")
    if fractional and not is_crypto:
        max_share = None
    fee_pct = None
    try:
        from scoring import estimate_round_trip_fee_pct

        asset = "cryptocurrency" if is_crypto else str(proposal.get("asset_type") or "stock")
        fee_pct = round(float(estimate_round_trip_fee_pct(proposal.get("broker"), tick, asset)) * 100.0, 2)
    except Exception:
        fee_pct = None
    payload = {
        "costs": {
            "round_trip_fee_pct": fee_pct,
            "note": "Estimated round-trip cost as a percent of this ticket. Use this number for fees.",
        },
        "proposal": shown,
        "book": {
            "buying_power": ctx.get("buying_power"),
            "deployable_bp": ctx.get("deployable_bp"),
            "equity": ctx.get("equity"),
            "posture": ctx.get("posture"),
            "dd_paused": ctx.get("dd_paused"),
            "dd_reason": ctx.get("dd_reason"),
            "session": ctx.get("session"),
            "equity_session_label": ctx.get("equity_session_label") or ctx.get("session"),
            "desk_mode": ctx.get("desk_mode") or "swing",
            "desk_mode_label": ctx.get("desk_mode_label"),
            "intraday_buys_ok": ctx.get("intraday_buys_ok"),
            "intraday_gate": ctx.get("intraday_gate"),
            "desk_home_line": ctx.get("desk_home_line"),
            "open_positions": ctx.get("open_positions"),
            "max_affordable_share_price": max_share,
            "small_book": ctx.get("small_book"),
            "engines": ctx.get("engines"),
            "regime": ctx.get("regime"),
            "blockers": ctx.get("blockers"),
            "can_place_new_buy": ctx.get("can_place_new_buy"),
            "auto_ready": ctx.get("auto_ready"),
            "summary": ctx.get("summary"),
        },
        "app_research_pack": research or {},
        "trader_note": (
            "Beginner auto-pilot desk. Small account. Explain simply. "
            "Desk mode is identity (Swing vs Intraday) — never blend rules. "
            "Your verdict may auto-execute under hard rails (DD/halt/min ticket). "
            "Be conservative: prefer skip/wait when unsure. Never override DD or halt. "
            "Prefer fundable ticket sizes for the book. "
            + (
                "You have live web_search and x_search tools — USE them for fresh news, "
                f"catalysts, tape, and sentiment on {tick} in addition to app_research_pack. "
                "Do not invent facts; cite one app fact and one live-search fact when possible. "
                if live_research
                else
                "Use app_research_pack (price action + desk fill history) — do not invent "
                "headlines or numbers that are not in the data. Cite one research fact in detail. "
            )
            + (
                "OVERNIGHT HOLD: this BUY is in the last hour before the 15:50 E*TRADE "
                "flatten and would be held overnight on a GTC stop. proposal.overnight has "
                "the desk's history check (gap drift, gap-down tail vs stop, trend, strength "
                "into close, earnings). Judge whether it is a sound close-to-next-open hold "
                "(news/catalyst risk tonight, sector tone); skip if unsure. "
                if isinstance(proposal.get("overnight"), dict)
                else ""
            )
            + "CRITICAL: when verdict is skip or wait, set retry_after_min to how many minutes "
            f"the desk must wait before asking again about THIS exact BUY of {tick} "
            "(same ticker on this broker). Guidelines: regime/downtrend 30-60; weak score 15-25; "
            "temporary wait 8-15; structural unaffordable/halt 45-90; bad catalyst/news 45-120. "
            "approve → retry_after_min 0. Integer minutes only."
        ),
    }
    note = payload.pop("trader_note")
    regime_line = (
        "This is a crypto trade: judge it against the BTC/crypto regime. "
        if is_crypto
        else "This is a stock trade: judge it against the SPY/equity regime. The BTC/crypto "
        "regime only matters for crypto-linked companies. "
    )
    if fractional and not is_crypto:
        regime_line += "Fractional shares are allowed on this ticket, so a high share price is fundable. "
    fee_line = (
        f"Round-trip cost here is about {fee_pct:.2f}% of the ticket. " if fee_pct is not None else ""
    )
    research_line = (
        "You may call web_search / x_search before deciding. "
        if live_research
        else "Live browsing is OFF for this call — use only the provided pack. "
    )
    return (
        "You are Desk Advisor for a beginner retail all-day trader (auto-pilot): the desk "
        "trades around the clock across regular, extended and overnight sessions plus 24/7 "
        "crypto, and holds positions through the night rather than flattening daily. Costs "
        "decide most outcomes — prefer skip/wait unless the edge clearly beats round-trip "
        "fees, and treat overnight-session entries and bear-regime crypto as high-cost. "
        + fee_line
        + regime_line
        + "Scanner score is a raw number, not a percent: 70+ is strong and 55-69 is marginal. "
        + research_line
        + "Judge the trade using proposal + book + app_research_pack"
        + (" + your live search" if live_research else "")
        + ". "
        "Reply with ONLY JSON (no markdown): "
        '{"verdict":"approve|skip|wait","brief":"short plain-English reason",'
        '"detail":"one line why (cite app + live fact if searched)",'
        '"retry_after_min":0}'
        " — brief must be your decision text (never echo schema instructions). "
        "retry_after_min REQUIRED on skip/wait (minutes before re-asking this ticker); 0 on approve."
        f"\n\n{note}"
        f"\n\nData:\n{json.dumps(payload, default=str)[:7500]}"
    )


def _gemini_headers(api_key: str) -> dict[str, str]:
    return {"Content-Type": "application/json", "x-goog-api-key": api_key}


def list_gemini_models(api_key: str, timeout: float = 20.0) -> list[str]:
    """Models this API key can call for generateContent."""
    key = str(api_key or "").strip()
    if not key:
        return []
    cached = _models_cache.get(key)
    now = time.time()
    if cached and now - cached[0] < _MODELS_CACHE_TTL:
        return list(cached[1])

    headers = _gemini_headers(key)
    out: list[str] = []
    page_token = ""
    for _ in range(6):
        params: dict[str, Any] = {"pageSize": 100}
        if page_token:
            params["pageToken"] = page_token
        r = requests.get(
            "https://generativelanguage.googleapis.com/v1beta/models",
            headers=headers,
            params=params,
            timeout=timeout,
        )
        r.raise_for_status()
        data = r.json()
        for item in data.get("models") or []:
            methods = item.get("supportedGenerationMethods") or []
            if "generateContent" not in methods:
                continue
            name = str(item.get("name") or "")
            short = name.rsplit("/", 1)[-1]
            if short and short not in out:
                out.append(short)
        page_token = str(data.get("nextPageToken") or "")
        if not page_token:
            break
    _models_cache[key] = (now, out)
    return out


def _pick_gemini_models(api_key: str, requested: str) -> list[str]:
    """Build try-order: explicit model (if any), then account-available flash models."""
    req = str(requested or "").strip()
    available: list[str] = []
    try:
        available = list_gemini_models(api_key)
    except Exception:
        available = []

    order: list[str] = []
    if req:
        order.append(req)
    if available:
        for m in _GEMINI_MODEL_PREFER:
            if m in available and m not in order:
                order.append(m)
        for m in available:
            if "flash" in m.lower() and m not in order:
                order.append(m)
        for m in available:
            if m not in order:
                order.append(m)
    else:
        for m in _GEMINI_MODEL_PREFER:
            if m not in order:
                order.append(m)
        if _DEFAULT_GEMINI_MODEL not in order:
            order.insert(0, _DEFAULT_GEMINI_MODEL)
    return order


def _gemini_http_error_detail(err: requests.HTTPError) -> str:
    try:
        body = err.response.json()
        msg = body.get("error", {}).get("message")
        if msg:
            return str(msg)[:200]
    except Exception:
        pass
    return str(err)[:200]


def _call_gemini(api_key: str, model: str, prompt: str, timeout: float = 45.0) -> str:
    global _last_gemini_model_used
    headers = _gemini_headers(api_key)
    last_err: Exception | None = None
    tried: list[str] = []
    order = _pick_gemini_models(api_key, model)
    live = [m for m in order if not _model_resting("gemini", m)] or order
    for m in live:
        tried.append(m)
        gen = {"temperature": 0.2, "maxOutputTokens": 1024}
        low_m = m.lower()
        if "2.5-flash" in low_m:
            # 2.5-flash thinking tokens count against maxOutputTokens and cut the JSON off.
            gen["thinkingConfig"] = {"thinkingBudget": 0}
        elif re.search(r"gemini-[3-9]", low_m):
            # Gemini 3+ cannot turn thinking off; keep it short and leave room for the JSON.
            gen["thinkingConfig"] = {"thinkingLevel": "low"}
            gen["maxOutputTokens"] = 4096
        body = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": gen}
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{m}:generateContent"
        )
        try:
            r = requests.post(url, headers=headers, json=body, timeout=timeout)
            if getattr(r, "status_code", 200) == 400 and "thinkingLevel" in gen.get("thinkingConfig", {}):
                gen.pop("thinkingConfig")
                r = requests.post(url, headers=headers, json=body, timeout=timeout)
            r.raise_for_status()
            data = r.json()
            parts = (
                data.get("candidates") or [{}]
            )[0].get("content", {}).get("parts") or []
            _last_gemini_model_used = m
            _note_model_used(m)
            return "".join(str(p.get("text") or "") for p in parts if not p.get("thought"))
        except requests.HTTPError as e:
            last_err = e
            code = getattr(e.response, "status_code", None)
            if code in (404, 400):
                _rest_model("gemini", m, 6 * 3600.0)
                continue
            raise RuntimeError(_gemini_http_error_detail(e)) from e
        except Exception as e:
            last_err = e
            raise
    hint = ""
    try:
        avail = list_gemini_models(api_key)[:6]
        if avail:
            hint = f" Models on your key: {', '.join(avail)}."
    except Exception:
        pass
    tried_txt = ", ".join(tried[:5])
    if last_err and isinstance(last_err, requests.HTTPError):
        raise RuntimeError(
            f"Gemini could not use any model (tried {tried_txt}). "
            f"{_gemini_http_error_detail(last_err)}.{hint}"
        ) from last_err
    if last_err:
        raise last_err
    raise RuntimeError(f"Gemini returned no response (tried {tried_txt}).{hint}")


def _http_error_detail(err: Exception, *, provider: str = "") -> str:
    """Prefer API JSON error text over bare status lines."""
    resp = getattr(err, "response", None)
    status = getattr(resp, "status_code", None) if resp is not None else None
    body = ""
    if resp is not None:
        try:
            data = resp.json()
            if isinstance(data, dict):
                err_obj = data.get("error")
                if isinstance(err_obj, dict):
                    body = str(
                        err_obj.get("message")
                        or err_obj.get("metadata", {}).get("raw")
                        or err_obj.get("code")
                        or ""
                    )
                elif err_obj:
                    body = str(err_obj)
                if not body:
                    body = str(data.get("message") or "")[:240]
        except Exception:
            try:
                body = str(resp.text or "")[:240]
            except Exception:
                body = ""
    base = body.strip() or str(err)[:240]
    p = str(provider or "").strip().lower()
    low = base.lower()
    # Avoid false positives from substring "rate" inside unrelated words.
    soft_limit = (
        status == 429
        or "rate limit" in low
        or "quota" in low
        or "too many requests" in low
        or "no credits" in low
    )
    if soft_limit:
        return f"{base} · wait / use next failover key"
    if status == 404 and p in ("groq", "openrouter", "openai", "xai"):
        return f"{base} · model unavailable on this key — trying fallbacks"
    if p == "openrouter" and (
        "provider returned error" in low or "no endpoints" in low
    ):
        return f"{base} · free model busy/offline — trying another"
    return base


def list_openrouter_free_models(api_key: str = "", timeout: float = 20.0) -> list[str]:
    """Live :free model ids from OpenRouter (catalog rotates often)."""
    cache_key = "openrouter_free"
    now = time.time()
    hit = _models_cache.get(cache_key)
    if hit and now - hit[0] < _MODELS_CACHE_TTL:
        return list(hit[1])
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        r = requests.get(
            "https://openrouter.ai/api/v1/models", headers=headers, timeout=timeout,
        )
        r.raise_for_status()
        data = r.json()
    except Exception:
        return list(_OPENROUTER_MODEL_FALLBACKS)
    ids: list[str] = []
    for m in data.get("data") or []:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "").strip()
        if mid.endswith(":free"):
            ids.append(mid)
    # Prefer compact instruction-ish free models first
    prefer_bits = ("gemma", "glm", "nemotron", "llama", "qwen", "deepseek", "mistral")
    ranked = sorted(
        ids,
        key=lambda x: (
            1 if re.search(r"-vl|vision|coder|embed|ocr", x.lower()) else 0,
            0 if any(b in x.lower() for b in prefer_bits) else 1,
            len(x),
            x,
        ),
    )
    out = ranked[:12] or list(_OPENROUTER_MODEL_FALLBACKS)
    _models_cache[cache_key] = (now, out)
    return out


def _openai_compatible_model_chain(
    provider: str, preferred: str | None = None, api_key: str = "",
) -> list[str]:
    p = normalize_cloud_provider(provider)
    if p == "groq":
        pool = list(_GROQ_MODEL_FALLBACKS)
    elif p == "openrouter":
        live = list_openrouter_free_models(api_key)
        pool = live + [m for m in _OPENROUTER_MODEL_FALLBACKS if m not in live]
    else:
        pool = []
    out: list[str] = []
    pref = str(preferred or "").strip()
    if pref:
        out.append(pref)
    for m in pool:
        if m and m not in out:
            out.append(m)
    return out or ([pref] if pref else [])


def _call_openai(
    api_key: str,
    model: str,
    prompt: str,
    timeout: float = 45.0,
    *,
    base_url: str = "https://api.openai.com/v1/chat/completions",
    extra_headers: dict | None = None,
    provider: str = "",
) -> str:
    url = str(base_url or "https://api.openai.com/v1/chat/completions")
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    if extra_headers:
        for k, v in extra_headers.items():
            if v:
                headers[str(k)] = str(v)
    body = {
        "model": model,
        "temperature": 0.2,
        # 512 truncated reasoning-style free models before the closing brace.
        "max_tokens": 1024,
        "messages": [
            {"role": "system", "content": "Reply with JSON only. No markdown."},
            {"role": "user", "content": prompt},
        ],
    }
    # Reasoning models spend max_tokens thinking and then return empty content.
    extra: dict[str, Any] = {}
    if provider == "groq" and "gpt-oss" in str(model).lower():
        extra = {"reasoning_effort": "low"}
        body["max_tokens"] = 2048
    elif provider == "openrouter":
        extra = {"reasoning": {"effort": "low", "exclude": True}}
        body["max_tokens"] = 2048
    r = requests.post(url, headers=headers, json={**body, **extra}, timeout=timeout)
    if extra and getattr(r, "status_code", 200) == 400:
        r = requests.post(url, headers=headers, json=body, timeout=timeout)
    try:
        r.raise_for_status()
    except requests.HTTPError as e:
        raise RuntimeError(_http_error_detail(e, provider=provider)) from e
    data = r.json()
    choices = data.get("choices") or []
    if not choices:
        return ""
    return str(choices[0].get("message", {}).get("content") or "")


def _call_openai_compatible_with_fallbacks(
    api_key: str,
    model: str,
    prompt: str,
    *,
    provider: str,
    base_url: str,
    timeout: float = 45.0,
    extra_headers: dict | None = None,
) -> str:
    """Try preferred model then provider fallbacks on 404 / busy free models."""
    global _last_compat_model_used
    last_err: Exception | None = None
    tried: list[str] = []
    chain = _openai_compatible_model_chain(provider, model, api_key=api_key)
    chain = [m for m in chain if not _model_resting(provider, m)] or chain
    # Cap attempts so Test chain stays snappy
    max_try = 6 if provider == "openrouter" else 4
    empties = 0
    for mid in chain[:max_try]:
        tried.append(mid)
        try:
            text = _call_openai(
                api_key,
                mid,
                prompt,
                timeout=timeout,
                base_url=base_url,
                extra_headers=extra_headers,
                provider=provider,
            )
            _last_compat_model_used = mid
            _note_model_used(mid)
            if not str(text or "").strip():
                empties += 1
                _rest_model(provider, mid, 20 * 60.0)
                last_err = RuntimeError(f"empty response from {mid}")
                if empties >= 2:
                    break
                continue
            return text
        except Exception as e:
            last_err = e
            msg = str(e).lower()
            if any(x in msg for x in ("404", "does not exist", "model_not_found", "decommissioned", "not found")):
                _rest_model(provider, mid, 6 * 3600.0)
            elif any(x in msg for x in ("429", "rate limit", "too many")):
                _rest_model(provider, mid, 60.0)
            if any(x in msg for x in ("401", "403", "invalid api", "incorrect api", "unauthorized")):
                raise
            # OpenAI account empty credits — don't spam models
            if provider == "openai" and ("no credits" in msg or "billing" in msg):
                raise
            # Gemini soft quota — failover handles next provider
            if provider == "gemini" and any(
                x in msg for x in ("429", "quota", "rate limit", "too many")
            ):
                raise
            # Groq/OpenRouter: try next model on per-model rate limits / busy free endpoints
            if provider not in ("groq", "openrouter") and any(
                x in msg for x in ("429", "quota", "rate limit", "too many")
            ):
                raise
            retryable = any(
                x in msg
                for x in (
                    "404",
                    "not found",
                    "does not exist",
                    "no such model",
                    "model_not_found",
                    "decommissioned",
                    "no endpoints",
                    "unavailable",
                    "provider returned error",
                    "temporarily",
                    "capacity",
                    "timed out",
                    "502",
                    "503",
                    "429",
                    "rate limit",
                )
            )
            if not retryable:
                raise
            continue
    hint = f" Tried models: {', '.join(tried[:6])}."
    if last_err:
        raise RuntimeError(
            f"{_http_error_detail(last_err, provider=provider)}.{hint}"
        ) from last_err
    raise RuntimeError(f"No model worked for {provider}.{hint}")


def _call_groq(api_key: str, model: str, prompt: str, timeout: float = 45.0) -> str:
    return _call_openai_compatible_with_fallbacks(
        api_key,
        model,
        prompt,
        provider="groq",
        base_url=_GROQ_CHAT_URL,
        timeout=timeout,
    )


def _call_openrouter(api_key: str, model: str, prompt: str, timeout: float = 45.0) -> str:
    return _call_openai_compatible_with_fallbacks(
        api_key,
        model,
        prompt,
        provider="openrouter",
        base_url=_OPENROUTER_CHAT_URL,
        timeout=timeout,
        extra_headers={
            "HTTP-Referer": "https://github.com/market-advisor",
            "X-Title": "Market Advisor",
        },
    )


def _extract_responses_text(data: dict | None) -> str:
    """Pull assistant text from xAI / OpenAI Responses API payload."""
    if not isinstance(data, dict):
        return ""
    ot = data.get("output_text")
    if isinstance(ot, str) and ot.strip():
        return ot.strip()
    parts: list[str] = []
    for item in data.get("output") or []:
        if not isinstance(item, dict):
            continue
        itype = str(item.get("type") or "")
        if itype == "message":
            for c in item.get("content") or []:
                if not isinstance(c, dict):
                    continue
                if str(c.get("type") or "") in ("output_text", "text"):
                    t = str(c.get("text") or "").strip()
                    if t:
                        parts.append(t)
        elif itype in ("output_text", "text"):
            t = str(item.get("text") or "").strip()
            if t:
                parts.append(t)
    return "\n".join(parts).strip()


def _call_xai(
    api_key: str,
    model: str,
    prompt: str,
    timeout: float = 90.0,
    *,
    live_research: bool = True,
) -> str:
    """
    Desk Advisor via xAI Grok.
    When live_research=True (default): Responses API + web_search + x_search so Grok
    can research the ticker beyond the app pack. Falls back to Chat Completions if
    Responses fails.
    """
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    if live_research:
        body = {
            "model": model,
            "input": [
                {
                    "role": "system",
                    "content": (
                        "You are Desk Advisor. Use web_search and/or x_search when helpful "
                        "for fresh catalyst/tape/news on the ticker. Then reply with JSON only "
                        "(no markdown fences): "
                        '{"verdict":"approve|skip|wait","brief":"...","detail":"...",'
                        '"retry_after_min":0}. On skip/wait, retry_after_min is required.'
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            "tools": [
                {"type": "web_search"},
                {"type": "x_search"},
            ],
            "temperature": 0.2,
            "max_output_tokens": 900,
        }
        try:
            r = requests.post(
                _XAI_RESPONSES_URL, headers=headers, json=body, timeout=timeout,
            )
            r.raise_for_status()
            text = _extract_responses_text(r.json())
            if text.strip():
                return text
        except Exception:
            # Fall through to chat completions (no live tools)
            pass
    return _call_openai(
        api_key, model, prompt, timeout=min(timeout, 45.0), base_url=_XAI_CHAT_URL,
    )


def _call_provider(
    provider: str,
    api_key: str,
    model: str,
    prompt: str,
    timeout: float = 45.0,
    *,
    live_research: bool = False,
) -> str:
    p = normalize_cloud_provider(provider) or str(provider or "").strip().lower()
    if p == "openai":
        return _call_openai(api_key, model, prompt, timeout=timeout)
    if p == "groq":
        return _call_groq(api_key, model, prompt, timeout=timeout)
    if p == "openrouter":
        return _call_openrouter(api_key, model, prompt, timeout=timeout)
    if p == "xai":
        return _call_xai(
            api_key, model, prompt,
            timeout=max(timeout, 90.0) if live_research else timeout,
            live_research=live_research,
        )
    return _call_gemini(api_key, model, prompt, timeout=timeout)


def _sanitize_ai_brief(brief: str, *, detail: str = "", verdict: str = "") -> str:
    """Drop schema-echo placeholders models sometimes return as the brief."""
    text = str(brief or "").strip()
    low = text.lower()
    junk = (
        "<=2 sentences",
        "≤2 sentences",
        "2 sentences plain",
        "plain english",
        "short plain-english reason",
        "one line why",
    )
    if (not text) or any(j in low for j in junk) or len(text) < 8:
        alt = str(detail or "").strip()
        if alt and not any(j in alt.lower() for j in junk):
            return alt[:420]
        v = str(verdict or "wait").strip().lower() or "wait"
        return f"Desk {v} — see detail."
    return text[:500]


def _is_crypto_proposal(proposal: dict) -> bool:
    asset_l = str(proposal.get("asset_type") or "").lower()
    engine_l = str(proposal.get("engine") or "").lower()
    tick = str(proposal.get("ticker") or "").upper().replace("-USD", "")
    try:
        from crypto_symbols import KNOWN_CRYPTOS as _known
    except Exception:
        _known = frozenset({"BTC", "ETH", "SOL", "DOGE", "XRP", "ADA", "DOT", "AVAX", "LINK"})
    return "crypto" in asset_l or engine_l == "crypto" or tick in _known


FALLBACK_MIN_APPROVE_SCORE = 90.0


def _local_fallback_guard(out: dict, proposal: dict) -> dict:
    """Budget/cloud fallback must not auto-approve marginal regime overrides or weak scores."""
    if out.get("source") != "local_fallback":
        return _with_retry_after(out, proposal=proposal)
    tick = str(proposal.get("ticker") or "?").upper()
    try:
        score = float(proposal.get("score") or 0)
    except (TypeError, ValueError):
        score = 0.0
    if out.get("verdict") == VERDICT_APPROVE and score < FALLBACK_MIN_APPROVE_SCORE:
        # 35 fallback approves under 90 (9/30–10/14) averaged −1.0% (crypto, 4h) / −0.6% (stocks, 24h).
        out["verdict"] = VERDICT_SKIP
        out["brief"] = (
            f"Skip {tick}: score {score:.0f} < {FALLBACK_MIN_APPROVE_SCORE:.0f} and cloud AI "
            f"unavailable — local rules alone don't approve marginal setups."
        )[:420]
        out["retry_after_min"] = default_retry_after_min(
            verdict=VERDICT_SKIP, proposal=proposal,
            reasons=["budget fallback", "score below fallback bar"],
        )
        return _with_retry_after(out, proposal=proposal)
    if bool(proposal.get("regime_caution")) and out.get("verdict") == VERDICT_APPROVE:
        out["verdict"] = VERDICT_WAIT
        out["brief"] = (
            f"Wait {tick}: regime caution — AI budget exhausted; "
            f"approve manually if you want to override SPY/BTC gate."
        )[:420]
        out["retry_after_min"] = default_retry_after_min(
            verdict=VERDICT_WAIT, proposal=proposal,
            reasons=["regime caution", "budget fallback"],
        )
    return _with_retry_after(out, proposal=proposal)


def _cloud_ask(provider, settings, proposal, context, research):
    """One provider call. (result, "") or (None, error). Empty error means no key."""
    trace = getattr(_shadow_tls, "trace", None)
    if trace is None:
        return _cloud_ask_once(provider, settings, proposal, context, research)
    _shadow_tls.model_used = ""
    _shadow_tls.prompt = ""
    started = time.monotonic()
    result, err = _cloud_ask_once(provider, settings, proposal, context, research)
    if result is not None or err:
        try:
            trace.append({
                "provider": provider,
                "model": _shadow_tls.model_used or _model(settings, provider=provider),
                "verdict": (result or {}).get("verdict"),
                "brief": (result or {}).get("brief") or "",
                "latency_ms": int((time.monotonic() - started) * 1000),
                "error": err or "",
                "live_research": bool((result or {}).get("live_research")),
                "prompt": _shadow_tls.prompt,
            })
        except Exception:
            pass
    return result, err


def _cloud_ask_once(provider, settings, proposal, context, research):
    ok_budget, budget_why = _ai_budget_ok(settings, provider=provider)
    if not ok_budget:
        return None, budget_why
    key = resolve_provider_api_key(provider, settings)
    if not key:
        return None, ""
    rest = _provider_cooldown.get(provider)
    if rest and rest[0] > time.time():
        return None, f"{provider}: paused after earlier failure ({rest[1][:100]})"
    model = _model(settings, provider=provider)
    live_research = provider == "xai" and bool(
        (settings or {}).get("advisor_ai_xai_live_research", True)
    )
    prompt = _proposal_prompt(
        proposal, context, research=research, live_research=live_research,
    )
    if getattr(_shadow_tls, "trace", None) is not None:
        _shadow_tls.prompt = prompt
    try:
        raw = _call_provider(
            provider, key, model, prompt, live_research=live_research,
        )
    except Exception as e:
        _rest_provider_on_error(provider, str(e))
        return None, f"{provider}: {str(e)[:120]}"
    _ai_budget_record(provider)
    parsed = _extract_json_object(raw)
    if not parsed:
        snippet = " ".join(str(raw or "").split())[:80]
        err = f"{provider}: response not JSON ({snippet or 'empty'})"
        _rest_provider_on_error(provider, err)
        return None, err
    verdict = _clamp_verdict(parsed.get("verdict"))
    detail = str(parsed.get("detail") or "")[:500]
    brief = _sanitize_ai_brief(
        parsed.get("brief") or "", detail=detail, verdict=verdict,
    )
    return {
        "verdict": verdict,
        "brief": brief,
        "detail": detail,
        "retry_after_min": parsed.get("retry_after_min"),
        "provider": provider,
        "live_research": bool(live_research),
    }, ""


def _apply_second_opinion(first, chain, settings, proposal, context, research, *, skip=()):
    """
    A cloud approve needs a different provider to agree. Skips and waits stay one call.
    If every other key is down, the approve is held. A one-key setup keeps its approve.
    """
    if first.get("verdict") != VERDICT_APPROVE:
        return first
    if not bool((settings or {}).get("advisor_ai_second_opinion", True)):
        return first
    asked = str(first.get("provider") or "")
    already = {asked, *[str(p) for p in (skip or ())]}
    second = None
    notes: list[str] = []
    for provider in chain:
        if provider in already:
            continue
        result, err = _cloud_ask(provider, settings, proposal, context, research)
        if result:
            second = result
            break
        if err:
            notes.append(err)
    detail = str(first.get("detail") or "")
    if second is None:
        note = "2nd opinion unavailable"
        if notes:
            note = f"{note} ({'; '.join(notes)[:120]})"
        first["detail"] = (f"{detail} · {note}" if detail else note)[:500]
        # 12/29: Gemini overruled 7 of 8 Groq approves and all 7 lost after fees.
        if len(chain) > 1:
            first["verdict"] = VERDICT_WAIT
            first["brief"] = f"Held: {asked} approved, but no second opinion was available."
            first["retry_after_min"] = 30
        return first
    other = str(second.get("provider") or "")
    sv = str(second.get("verdict") or VERDICT_WAIT)
    if sv == VERDICT_APPROVE:
        first["detail"] = (f"{detail} · 2nd:{other} agree" if detail else f"2nd:{other} agree")[:500]
        first["provider"] = f"{asked}+{other}"
        return first
    first["verdict"] = VERDICT_WAIT
    first["brief"] = f"Held: {asked} approved, {other} said {sv}."[:420]
    first["detail"] = (f"{detail} · 2nd:{other} {sv}" if detail else f"2nd:{other} {sv}")[:500]
    if second.get("retry_after_min") is not None:
        first["retry_after_min"] = second.get("retry_after_min")
    first["provider"] = f"{asked}+{other}"
    return first


def _verdict_inputs(proposal: dict, context: dict | None) -> dict:
    ctx = context or {}

    def num(v):
        try:
            return float(v or 0)
        except (TypeError, ValueError):
            return 0.0

    return {
        "price": num(proposal.get("price")),
        "score": num(proposal.get("score")),
        "state": (
            str(ctx.get("equity_session_label") or ctx.get("session") or ""),
            bool(proposal.get("regime_caution")),
            str(proposal.get("reason") or ""),
            bool(proposal.get("overnight")),
            tuple((ctx.get("regime") or {}).get(k) for k in ("equity_ok", "crypto_ok"))
            if isinstance(ctx.get("regime"), dict) else (),
        ),
    }


def _reuse_recent_verdict(key, proposal: dict, context: dict | None) -> dict | None:
    """Repeat a recent cloud skip/wait when the setup has barely moved."""
    prev = _recent_verdicts.get(key)
    if not prev:
        return None
    age = time.time() - prev["at"]
    cur = _verdict_inputs(proposal, context)
    if (
        age >= _REUSE_VERDICT_SEC
        or cur["state"] != prev["state"]
        or prev["price"] <= 0
        or abs(cur["price"] / prev["price"] - 1.0) > 0.005
        or abs(cur["score"] - prev["score"]) > 5.0
    ):
        _recent_verdicts.pop(key, None)
        return None
    out = dict(prev["out"])
    out["detail"] = (f"Unchanged since {int(age // 60)}m ago · " + str(out.get("detail") or ""))[:500]
    left = int((_REUSE_VERDICT_SEC - age) // 60)
    out["retry_after_min"] = max(int(out.get("retry_after_min") or 0), min(30, left))
    return _with_retry_after(out, proposal=proposal)


def analyze_proposal(
    proposal: dict,
    context: dict | None = None,
    settings: dict | None = None,
) -> dict:
    """Return {verdict, brief, detail, source, ok, retry_after_min, error?}."""
    if not (settings or {}).get("ollama_shadow_enabled", False):
        return _analyze_proposal_live(proposal, context, settings)
    trace: list[dict] = []
    _shadow_tls.trace = trace
    started = time.time()
    try:
        out = _analyze_proposal_live(proposal, context, settings)
    finally:
        _shadow_tls.trace = None
    if trace:
        # Shadow only: hands a copy to a background worker and never alters `out`.
        try:
            import ollama_shadow

            research = out.get("research") if isinstance(out, dict) else None
            ollama_shadow.submit(
                proposal=proposal,
                cloud_result=out,
                calls=trace,
                settings=settings,
                fallback_prompt=lambda: _proposal_prompt(
                    proposal, context, research=research or {}, live_research=False,
                ),
                started_at=started,
                is_crypto=_is_crypto_proposal(proposal),
            )
        except Exception:
            pass
    return out


def _analyze_proposal_live(
    proposal: dict,
    context: dict | None = None,
    settings: dict | None = None,
) -> dict:
    if not ai_configured(settings):
        return local_analyze_proposal(proposal, context)

    local = local_analyze_proposal(proposal, context)
    score = float(proposal.get("score") or 0)
    allow_regime = bool(
        (context or {}).get("allow_buys_when_regime_blocked")
        or (settings or {}).get("allow_buys_when_regime_blocked")
    )
    detail_blob = (
        str(local.get("detail") or "") + " " + str(local.get("brief") or "")
    ).lower()
    regime_local_skip = local.get("verdict") == VERDICT_SKIP and (
        (bool(proposal.get("regime_caution")) and not allow_regime)
        or "regime" in detail_blob
        or "downtrend" in detail_blob
    )
    # Always skip cloud for clear regime skips — independent of local_when_clear
    if regime_local_skip:
        local["detail"] = (
            str(local.get("detail") or "")
            + " · cloud skipped (regime local skip)"
        ).strip(" ·")[:500]
        return local

    # News-catalyst mega lane always needs cloud + live research (NVDA-class dumps).
    news_cat = bool(proposal.get("news_catalyst")) or str(
        proposal.get("engine") or ""
    ).upper() == "NEWS_CATALYST" or str(proposal.get("reason") or "") == "news_catalyst"

    # Clear local cases skip the cloud call (saves free-tier quota)
    if bool((settings or {}).get("advisor_ai_local_when_clear", True)) and not news_cat:
        if local.get("verdict") == VERDICT_SKIP and score < 55:
            local["detail"] = (
                str(local.get("detail") or "") + " · cloud skipped (clear local skip)"
            ).strip(" ·")[:500]
            return local
        # Crypto never takes the shortcut: 65 local crypto approves (9/30–10/14) averaged
        # −0.01% at 4h with a ~1.1% best high — under RT fees. Let the cloud judge them.
        # Small books (<$500) also skip the shortcut: Oct–Nov local ≥90 equity
        # (AMC/OKLO/SOUN, ACHR) scratched after fees. Cloud + second opinion holds weaker ones.
        if (
            local.get("verdict") == VERDICT_APPROVE
            and score >= 90
            and not bool(proposal.get("regime_caution"))
            and not _is_crypto_proposal(proposal)
        ):
            small = bool((context or {}).get("small_book"))
            if not small:
                try:
                    from scoring import is_small_book

                    small = is_small_book((context or {}).get("equity"))
                except Exception:
                    small = False
            if not small:
                local["detail"] = (
                    str(local.get("detail") or "")
                    + " · cloud skipped (clear local approve)"
                ).strip(" ·")[:500]
                return local
            local["detail"] = (
                str(local.get("detail") or "")
                + " · small book — cloud will judge ≥90 equity"
            ).strip(" ·")[:500]

    unfundable = _unfundable_reason(proposal, context)
    if unfundable:
        tick = str(proposal.get("ticker") or "?").upper()
        return _with_retry_after(
            {
                "verdict": VERDICT_SKIP,
                "brief": f"Skip {tick}: {unfundable}."[:420],
                "detail": f"{unfundable} · cloud skipped (unaffordable)",
                "source": "local",
                "ok": True,
                "retry_after_min": 60,
            },
            proposal=proposal,
        )

    reuse_key = (str(proposal.get("broker") or ""), str(proposal.get("ticker") or "").upper())
    reuse_on = bool(proposal.get("id")) and not news_cat
    if reuse_on:
        reused = _reuse_recent_verdict(reuse_key, proposal, context)
        if reused is not None:
            return reused

    research = build_research_pack(proposal, context)
    chain = cloud_provider_chain(settings)
    if not chain:
        out = local_analyze_proposal(proposal, context)
        out["source"] = "local_fallback"
        out["error"] = "no cloud API keys configured"
        return _local_fallback_guard(out, proposal)

    errors: list[str] = []
    tried: list[str] = []
    for provider in chain:
        tried.append(provider)
        result, err = _cloud_ask(provider, settings, proposal, context, research)
        if result is None:
            if err:
                errors.append(err)
            continue
        if len(chain) > 1 and provider != chain[0]:
            detail = str(result.get("detail") or "")
            result["detail"] = (
                f"{detail} · failover:{provider}" if detail else f"failover:{provider}"
            )[:500]
        result = _apply_second_opinion(
            result, chain, settings, proposal, context, research, skip=tried,
        )
        out = _with_retry_after(
            {
                "verdict": result["verdict"],
                "brief": result["brief"],
                "detail": result.get("detail") or "",
                "retry_after_min": result.get("retry_after_min"),
                "source": result["provider"],
                "ok": True,
                "packet_bullets": list(local.get("packet_bullets") or []),
                "research": research,
                "live_research": bool(result.get("live_research")),
                "failover_chain": list(chain),
            },
            proposal=proposal,
        )
        if reuse_on:
            if out["verdict"] == VERDICT_APPROVE or "2nd opinion unavailable" in out["detail"]:
                _recent_verdicts.pop(reuse_key, None)
            else:
                _recent_verdicts[reuse_key] = {
                    "at": time.time(), "out": dict(out), **_verdict_inputs(proposal, context),
                }
        return out

    out = local_analyze_proposal(proposal, context)
    out["source"] = "local_fallback"
    err = "; ".join(errors)[:200] if errors else "all cloud providers failed"
    out["error"] = err
    detail = str(out.get("detail") or "").strip()
    out["detail"] = (
        f"{detail} · cloud fail: {err}" if detail else f"cloud fail: {err}"
    )[:500]
    out["research"] = research
    out["failover_chain"] = list(chain)
    return _local_fallback_guard(out, proposal)


def analyze_desk_health(
    log_lines: list | None,
    snapshot: dict | None,
    settings: dict | None = None,
) -> dict:
    """Short desk health line for monitor API / optional AI digest."""
    lines = [str(x) for x in (log_lines or []) if x][-25:]
    snap = snapshot or {}
    issues = []
    for ln in reversed(lines):
        low = ln.lower()
        if "buy batch error" in low or "ui build error" in low:
            issues.append(ln[-160:])
            break
        if "[dd]" in low and "pausing new buys" in low:
            issues.append("Drawdown pause blocking new buys")
            break
        if "unaffordable" in low or "0 actionable" in low:
            issues.append("Signals exist but book cannot fund them")
            break
    if snap.get("halted"):
        issues.append("Panic halt is ON")
    if not issues:
        return {
            "status": "ok",
            "brief": "Desk running — no critical issues in recent log.",
            "source": "local",
            "ok": True,
            "at": time.time(),
        }

    brief = issues[0]
    if ai_configured(settings):
        for provider in cloud_provider_chain(settings):
            ok_budget, _why = _ai_budget_ok(settings, provider=provider)
            if not ok_budget or not _background_budget_ok(settings, provider):
                continue
            try:
                key = resolve_provider_api_key(provider, settings)
                if not key:
                    continue
                model = _model(settings, provider=provider)
                prompt = (
                    "Summarize this trading app issue for a beginner in ONE sentence. "
                    f"Issue context: {brief}. Recent log tail:\n" + "\n".join(lines[-8:])
                )
                raw = _call_provider(provider, key, model, prompt)
                _ai_budget_record(provider)
                if raw.strip():
                    return {
                        "status": "warn",
                        "brief": raw.strip()[:400],
                        "source": provider,
                        "ok": True,
                        "at": time.time(),
                    }
            except Exception:
                continue

    return {
        "status": "warn",
        "brief": brief[:400],
        "source": "local",
        "ok": True,
        "at": time.time(),
    }


def test_connection(settings: dict | None) -> dict:
    """Settings → Test chain — ping every provider that has a key."""
    if not ai_configured(settings):
        return {
            "ok": False,
            "error": "Enable AI and enter at least one API key (Gemini/Groq/OpenRouter/OpenAI/xAI).",
        }
    chain = cloud_provider_chain(settings)
    if not chain:
        return {"ok": False, "error": "No cloud API keys found for the failover chain."}
    _provider_cooldown.clear()
    _model_cooldown.clear()
    prompt = 'Reply JSON only: {"verdict":"wait","brief":"AI connection OK","detail":"test"}'
    results: list[dict] = []
    for provider in chain:
        key = resolve_provider_api_key(provider, settings)
        if not key:
            continue
        model = _model(settings, provider=provider)
        entry: dict = {"provider": provider, "model": model, "ok": False}
        try:
            raw = _call_provider(provider, key, model, prompt, timeout=30.0)
            if provider == "gemini":
                used_model = _last_gemini_model_used or model
            elif provider in ("groq", "openrouter"):
                used_model = _last_compat_model_used or model
            else:
                used_model = model
            entry["model"] = used_model
            parsed = _extract_json_object(raw)
            entry["ok"] = True
            entry["message"] = (
                str(parsed.get("brief"))
                if parsed and parsed.get("brief")
                else "Connected (response received)."
            )
        except Exception as e:
            msg = str(e)[:320]
            low = msg.lower()
            if "quota" in low or "429" in low or "rate" in low:
                msg += " · temporary — wait a bit or rely on other keys"
            elif provider == "groq":
                msg += " · free key: console.groq.com"
            elif provider == "openrouter":
                msg += " · free catalog rotates at openrouter.ai/models"
            elif provider == "xai":
                msg += " · console.x.ai (Cursor Grok is separate)"
            entry["error"] = msg[:400]
        results.append(entry)

    if not results:
        return {"ok": False, "error": "No cloud API keys found for the failover chain."}

    ok_n = sum(1 for r in results if r.get("ok"))
    lines: list[str] = []
    for r in results:
        tag = "OK" if r.get("ok") else "FAIL"
        mid = str(r.get("model") or "default")
        if r.get("ok"):
            lines.append(f"[{tag}] {r['provider']} / {mid}: {r.get('message') or 'OK'}")
        else:
            lines.append(f"[{tag}] {r['provider']} / {mid}: {r.get('error') or 'failed'}")

    first_ok = next((r for r in results if r.get("ok")), None)
    summary = (
        f"{ok_n}/{len(results)} providers OK\n\n" + "\n".join(lines)
    )[:1200]
    return {
        "ok": ok_n > 0,
        "all_ok": ok_n == len(results),
        "message": summary,
        "provider": (first_ok or {}).get("provider") or results[0]["provider"],
        "model": (first_ok or {}).get("model") or results[0].get("model") or "",
        "failover_chain": list(chain),
        "results": results,
        "error": None if ok_n > 0 else summary,
    }
