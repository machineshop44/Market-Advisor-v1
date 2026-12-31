"""
Ollama shadow comparison — a local model judges the same proposals the cloud advisor saw.

Shadow only. Nothing here returns into the live decision path: jobs go to one
background worker that writes a paired JSONL row. Scoring runs later, on demand,
against forward market returns net of broker round-trip fees.

CLI: python Src/ollama_shadow.py [--horizon 4h] [--days 7] [--log PATH]
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import statistics
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

import requests

DEFAULT_URL = "http://localhost:11434"
DEFAULT_MODEL = "llama3.1:8b"
DEFAULT_MODELS = "llama3.1:8b, qwen3.5:4b"
DEFAULT_TIMEOUT_SEC = 240.0
MAX_MODELS = 6
RUN_TAG = "1.46.18"
LOG_NAME = "ollama_shadow.jsonl"
OUTCOMES_NAME = "ollama_shadow_outcomes.json"
REPORT_NAME = "ollama_shadow_report.txt"

VERDICTS = ("approve", "skip", "wait")
HORIZONS = {"1h": 3600, "2h": 7200, "4h": 14400}
DEFAULT_HORIZON = "4h"

VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": list(VERDICTS)},
        "brief": {"type": "string"},
        "detail": {"type": "string"},
        "retry_after_min": {"type": "integer"},
    },
    "required": ["verdict", "brief", "detail", "retry_after_min"],
}

_MAX_QUEUED = 24
_MAX_DROPPED = 500
_queue: "queue.Queue[dict]" = queue.Queue(maxsize=_MAX_QUEUED)
_dropped: list[dict] = []
_state_lock = threading.Lock()
_file_lock = threading.Lock()
_score_lock = threading.Lock()
_worker: threading.Thread | None = None
_pending = 0
_missing: dict[tuple[str, str], float] = {}
_MISSING_RETRY_SEC = 1800.0
_run_checked: set[str] = set()


def _data_dir() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    if getattr(sys, "frozen", False):
        cwd = os.getcwd()
        if os.path.isfile(os.path.join(cwd, "main.py")):
            return cwd
    return here


LOG_FILE = os.path.join(_data_dir(), LOG_NAME)


def _sibling(log_path: str, name: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(log_path)), name)


def enabled(settings: dict | None) -> bool:
    return bool((settings or {}).get("ollama_shadow_enabled", False))


def normalize_url(url: str | None) -> str:
    u = str(url or "").strip() or DEFAULT_URL
    if "://" not in u:
        u = "http://" + u
    u = u.rstrip("/")
    for suffix in ("/v1/chat/completions", "/api/chat", "/v1", "/api"):
        if u.endswith(suffix):
            u = u[: -len(suffix)]
            break
    return u


def parse_models(raw: Any) -> list[str]:
    """Comma-separated Ollama model names, in order, without duplicates."""
    parts = raw if isinstance(raw, (list, tuple)) else str(raw or "").replace(";", ",").replace("\n", ",").split(",")
    out: list[str] = []
    for part in parts:
        name = str(part or "").strip()
        if name and name not in out:
            out.append(name)
    return out[:MAX_MODELS] or [DEFAULT_MODEL]


def config(settings: dict | None) -> dict:
    s = settings or {}
    try:
        timeout = float(s.get("ollama_shadow_timeout_sec") or DEFAULT_TIMEOUT_SEC)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT_SEC
    models = parse_models(s.get("ollama_shadow_model"))
    return {
        "url": normalize_url(s.get("ollama_shadow_url")),
        "model": models[0],
        "models": models,
        "timeout": max(5.0, min(600.0, timeout)),
    }


def installed_models(url: str) -> set[str] | None:
    """Model names Ollama reports at /api/tags, or None if unreachable.

    Added 2026-12-31: the shipped default named models that were not
    installed, so every shadow call failed with "model not found" silently.
    Checking first lets the worker warn/skip instead of burning a call.
    """
    try:
        resp = requests.get(normalize_url(url) + "/api/tags", timeout=5)
        if resp.status_code >= 400:
            return None
        data = resp.json()
        names = {str(m.get("name") or "") for m in (data.get("models") or []) if isinstance(m, dict)}
        return {n for n in names if n}
    except Exception:
        return None


def _num(v: Any) -> float:
    try:
        return float(v or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- Ollama call

def _error_text(resp) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict) and data.get("error"):
            return str(data["error"])[:240]
    except Exception:
        pass
    return f"HTTP {getattr(resp, 'status_code', '?')}"


def ask_ollama(prompt: str, cfg: dict) -> dict:
    """One structured-JSON verdict from Ollama. Never raises."""
    out = {
        "provider": "ollama",
        "model": cfg["model"],
        "verdict": None,
        "brief": "",
        "detail": "",
        "retry_after_min": None,
        "latency_ms": 0,
        "error": "",
    }
    body: dict[str, Any] = {
        "model": cfg["model"],
        "stream": False,
        "format": VERDICT_SCHEMA,
        "think": False,
        "keep_alive": cfg.get("keep_alive", "30m"),
        "options": {"temperature": 0.2, "num_predict": 1024, "num_ctx": 8192},
        "messages": [
            {"role": "system", "content": "Reply with JSON only. No markdown."},
            {"role": "user", "content": prompt},
        ],
    }
    url = cfg["url"] + "/api/chat"
    started = time.monotonic()
    try:
        resp = requests.post(url, json=body, timeout=cfg["timeout"])
        if resp.status_code == 400 and "think" in _error_text(resp).lower():
            body.pop("think", None)
            resp = requests.post(url, json=body, timeout=cfg["timeout"])
        if resp.status_code >= 400:
            out["error"] = _error_text(resp)
            return out
        data = resp.json()
        out["model"] = str(data.get("model") or cfg["model"])
        content = str((data.get("message") or {}).get("content") or "")
        try:
            parsed = json.loads(content)
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            snippet = " ".join(content.split())[:80]
            out["error"] = f"response not JSON ({snippet or 'empty'})"
            return out
        verdict = str(parsed.get("verdict") or "").strip().lower()
        if verdict not in VERDICTS:
            out["error"] = f"invalid verdict ({verdict[:40] or 'missing'})"
            return out
        out["verdict"] = verdict
        out["brief"] = str(parsed.get("brief") or "")[:500]
        out["detail"] = str(parsed.get("detail") or "")[:500]
        out["retry_after_min"] = parsed.get("retry_after_min")
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {str(e)[:200]}"
    finally:
        out["latency_ms"] = int((time.monotonic() - started) * 1000)
    return out


# ---------------------------------------------------------------- Shadow queue

def _cloud_side(cloud_result: dict, calls: list[dict]) -> dict:
    clean = [{k: v for k, v in c.items() if k != "prompt"} for c in calls]
    answered = [c for c in clean if c.get("verdict")]
    errors = [str(c.get("error")) for c in clean if c.get("error")]
    side = {
        "provider": "+".join(str(c.get("provider")) for c in answered) or str(clean[0].get("provider")),
        "model": "+".join(str(c.get("model")) for c in answered) or str(clean[0].get("model")),
        "verdict": None,
        "first_verdict": None,
        "brief": "",
        "detail": "",
        "latency_ms": sum(int(c.get("latency_ms") or 0) for c in clean),
        "first_latency_ms": int(answered[0].get("latency_ms") or 0) if answered else None,
        "error": "",
        "errors": errors,
        "live_research": bool(answered and answered[0].get("live_research")),
        "calls": clean,
    }
    if answered:
        side["verdict"] = str(cloud_result.get("verdict") or answered[0]["verdict"])
        side["first_verdict"] = answered[0]["verdict"]
        side["brief"] = str(cloud_result.get("brief") or "")[:500]
        side["detail"] = str(cloud_result.get("detail") or "")[:500]
    else:
        side["error"] = "; ".join(errors)[:300] or "no cloud verdict"
    return side


def submit(
    *,
    proposal: dict,
    cloud_result: dict,
    calls: list[dict],
    settings: dict | None,
    fallback_prompt: Callable[[], str],
    started_at: float | None = None,
    is_crypto: bool = False,
) -> bool:
    """Queue a shadow judgment. Non-blocking; returns False when off or dropped."""
    global _pending
    if not enabled(settings) or not calls:
        return False
    cfg = config(settings)
    if LOG_FILE not in _run_checked:
        _run_checked.add(LOG_FILE)
        try:
            archive_previous_run(LOG_FILE)
        except OSError:
            pass
    cloud = _cloud_side(cloud_result or {}, calls)
    first = next((c for c in calls if c.get("verdict")), None)
    prompt = str((first or {}).get("prompt") or "")
    same_prompt = bool(prompt) and not cloud["live_research"]
    if not same_prompt:
        # xAI's live-research prompt tells the model to use search tools Ollama lacks.
        prompt = fallback_prompt()
    ts = float(started_at or time.time())
    prop = proposal or {}
    row = {
        "id": uuid.uuid4().hex[:12],
        "ts": ts,
        "at": _iso(ts),
        "proposal_id": str(prop.get("id") or ""),
        "broker": str(prop.get("broker") or ""),
        "ticker": str(prop.get("ticker") or "").upper().replace("-USD", ""),
        "asset_type": str(prop.get("asset_type") or ""),
        "is_crypto": bool(is_crypto),
        "engine": str(prop.get("engine") or ""),
        "reason": str(prop.get("reason") or ""),
        "score": _num(prop.get("score")),
        "price": _num(prop.get("price")),
        "dollars": _num(prop.get("dollars")),
        "same_prompt": same_prompt,
        "cloud": cloud,
        "run": RUN_TAG,
    }
    job = {"row": row, "prompt": prompt, "cfg": cfg, "queued": time.monotonic(), "path": LOG_FILE}
    with _state_lock:
        try:
            _queue.put_nowait(job)
        except queue.Full:
            for model in cfg["models"]:
                if len(_dropped) >= _MAX_DROPPED:
                    break
                lost = _model_row(row, model, cfg)
                lost["ollama"] = {
                    "provider": "ollama", "model": model, "verdict": None,
                    "latency_ms": None, "error": "dropped: shadow queue full",
                }
                _dropped.append({"row": lost, "path": LOG_FILE})
            return False
        _pending += 1
        _ensure_worker()
    return True


def _ensure_worker() -> None:
    global _worker
    if _worker is None or not _worker.is_alive():
        _worker = threading.Thread(target=_run_worker, name="ollama-shadow", daemon=True)
        _worker.start()


def _model_row(row: dict, model: str, cfg: dict) -> dict:
    if len(cfg.get("models") or [model]) <= 1:
        return row
    return {**row, "id": f"{row['id']}-{model}", "group": row["id"]}


def _run_batch(jobs: list[dict]) -> None:
    """Judge a batch one model at a time so Ollama loads each model once."""
    models: list[str] = []
    for job in jobs:
        for m in job["cfg"].get("models") or [job["cfg"]["model"]]:
            if m not in models:
                models.append(m)
    # Warn/skip configured models Ollama does not have installed, instead of
    # failing every call with "model not found" (2026-12-31).
    _installed: dict[str, set[str] | None] = {}
    for job in jobs:
        u = job["cfg"]["url"]
        if u not in _installed:
            _installed[u] = installed_models(u)
    for model in models:
        for job in jobs:
            cfg = job["cfg"]
            wanted = cfg.get("models") or [cfg["model"]]
            if model not in wanted:
                continue
            row = _model_row(job["row"], model, cfg)
            row["ollama_queue_ms"] = int((time.monotonic() - job["queued"]) * 1000)
            key = (cfg["url"], model)
            _inst = _installed.get(cfg["url"])
            if _inst is not None and model not in _inst:
                row["ollama"] = {
                    "provider": "ollama", "model": model, "verdict": None,
                    "latency_ms": None,
                    "error": f"model '{model}' not installed (Ollama has: {', '.join(sorted(_inst)) or 'none'}); fix ollama_shadow_model in settings",
                }
                _missing[key] = time.monotonic() + _MISSING_RETRY_SEC
            elif len(wanted) > 1 and _missing.get(key, 0.0) > time.monotonic():
                row["ollama"] = {
                    "provider": "ollama", "model": model, "verdict": None,
                    "latency_ms": None, "error": f"model '{model}' not found",
                }
            else:
                one = {**cfg, "model": model}
                if len(wanted) > 1:
                    one["keep_alive"] = "2m"
                row["ollama"] = ask_ollama(job["prompt"], one)
                err = str(row["ollama"].get("error") or "").lower()
                if "not found" in err and "model" in err:
                    _missing[key] = time.monotonic() + _MISSING_RETRY_SEC
                if len(wanted) > 1:
                    row["ollama"]["model"] = model
            _append(job["path"], row)


def _run_worker() -> None:
    global _pending
    while True:
        jobs = [_queue.get()]
        while len(jobs) < 8:
            try:
                jobs.append(_queue.get_nowait())
            except queue.Empty:
                break
        try:
            _run_batch(jobs)
            with _state_lock:
                dropped = list(_dropped)
                _dropped.clear()
            for d in dropped:
                _append(d["path"], d["row"])
        except Exception:
            pass
        finally:
            with _state_lock:
                _pending -= len(jobs)
            for _ in jobs:
                _queue.task_done()


def archive_log(path: str | None = None) -> str:
    """Move the current comparison aside so a new run starts empty. Returns the archive path."""
    path = path or LOG_FILE
    with _score_lock, _file_lock:
        if not os.path.isfile(path):
            return ""
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        stem, ext = os.path.splitext(path)
        dest = f"{stem}.archive-{stamp}{ext}"
        os.replace(path, dest)
        for name in (OUTCOMES_NAME, REPORT_NAME):
            side = _sibling(path, name)
            if os.path.isfile(side):
                s, e = os.path.splitext(side)
                os.replace(side, f"{s}.archive-{stamp}{e}")
        return dest


def archive_previous_run(path: str | None = None) -> str:
    """Start fresh once when the log on disk came from an older comparison run."""
    path = path or LOG_FILE
    rows = read_rows(path)
    if rows and all(r.get("run") != RUN_TAG for r in rows):
        return archive_log(path)
    return ""


def wait_idle(timeout: float = 10.0) -> bool:
    """Test helper: wait for queued shadow jobs to finish."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        with _state_lock:
            if _pending <= 0:
                return True
        time.sleep(0.01)
    return False


def _append(path: str, row: dict) -> None:
    line = json.dumps(row, default=str)
    with _file_lock:
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def read_rows(path: str | None = None) -> list[dict]:
    path = path or LOG_FILE
    rows: list[dict] = []
    if not os.path.isfile(path):
        return rows
    with _file_lock:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    return rows


# ---------------------------------------------------------------- Scoring

def round_trip_fee(row: dict) -> float:
    from scoring import estimate_round_trip_fee_pct

    asset = "cryptocurrency" if row.get("is_crypto") else str(row.get("asset_type") or "stock")
    return float(estimate_round_trip_fee_pct(row.get("broker"), row.get("ticker"), asset))


def fetch_bars(ticker: str, is_crypto: bool, start: float, end: float) -> list[tuple[float, float]]:
    """(bar start ts, close) 5m bars from Yahoo, including extended hours."""
    from scoring import _get_yf, _safe_ticker

    sym = f"{ticker}-USD" if is_crypto else str(_safe_ticker(ticker)).replace(".", "-")
    df = _get_yf().Ticker(sym).history(
        start=datetime.fromtimestamp(start, timezone.utc),
        end=datetime.fromtimestamp(end, timezone.utc),
        interval="5m",
        prepost=not is_crypto,
    )
    if df is None or len(df) == 0:
        return []
    bars = []
    for idx, close in zip(df.index, df["Close"].tolist()):
        close = float(close)
        if close == close and close > 0:
            ts = idx.timestamp() if idx.tzinfo else idx.tz_localize("UTC").timestamp()
            bars.append((float(ts), close))
    return bars


def forward_returns(bars: list[tuple[float, float]], ts: float) -> dict | None:
    """Gross returns from the bar at `ts` to each horizon. None without a nearby entry bar."""
    entry = None
    for bts, close in bars:
        if bts <= ts:
            entry = (bts, close)
        else:
            break
    if entry is None or ts - entry[0] > 1800:
        return None
    out: dict[str, float] = {"entry": entry[1]}
    for name, sec in HORIZONS.items():
        last = None
        for bts, close in bars:
            if bts <= entry[0]:
                continue
            if bts + 300 > ts + sec:
                break
            last = close
        if last is None:
            return None
        out[name] = round(last / entry[1] - 1.0, 6)
    return out


def _load_outcomes(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_outcomes(path: str, data: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _paired(row: dict) -> bool:
    return (
        (row.get("cloud") or {}).get("verdict") in VERDICTS
        and (row.get("ollama") or {}).get("verdict") in VERDICTS
    )


def fill_outcomes(
    rows: list[dict],
    *,
    path: str,
    now: float,
    fetch: Callable | None = None,
    fee_fn: Callable | None = None,
) -> dict:
    fetch = fetch or fetch_bars
    fee_fn = fee_fn or round_trip_fee
    outcomes = _load_outcomes(path)
    due: dict[tuple[str, bool], list[dict]] = {}
    for row in rows:
        rid = str(row.get("id") or "")
        if not rid or rid in outcomes or not _paired(row):
            continue
        ts = _num(row.get("ts"))
        if now - ts < HORIZONS["4h"] + 600:
            continue
        due.setdefault((str(row.get("ticker")), bool(row.get("is_crypto"))), []).append(row)
    changed = False
    for (ticker, is_crypto), group in due.items():
        group.sort(key=lambda r: _num(r.get("ts")))
        # Yahoo serves 5m bars for roughly the last 60 days.
        fresh = []
        for row in group:
            if now - _num(row.get("ts")) > 58 * 86400:
                outcomes[str(row["id"])] = {"unscorable": True}
                changed = True
            else:
                fresh.append(row)
        if not fresh:
            continue
        group = fresh
        lo = _num(group[0].get("ts")) - 3600
        hi = _num(group[-1].get("ts")) + HORIZONS["4h"] + 600
        try:
            bars = fetch(ticker, is_crypto, lo, hi)
        except Exception:
            continue
        if not bars:
            continue
        for row in group:
            fwd = forward_returns(bars, _num(row.get("ts")))
            if fwd is None:
                outcomes[str(row["id"])] = {"unscorable": True}
            else:
                outcomes[str(row["id"])] = {**fwd, "fee": round(float(fee_fn(row)), 6)}
            changed = True
    if changed:
        _save_outcomes(path, outcomes)
    return outcomes


def _policy(verdict: str, net: float) -> float:
    return net if verdict == "approve" else 0.0


def _side_stats(pairs: list[tuple[str, float, float]]) -> dict:
    n = len(pairs)
    approvals = [(net, dollars) for v, net, dollars in pairs if v == "approve"]
    total = sum(_policy(v, net) for v, net, _ in pairs)
    correct = sum(1 for v, net, _ in pairs if (v == "approve") == (net > 0))
    return {
        "n": n,
        "approvals": len(approvals),
        "approval_wins": sum(1 for net, _ in approvals if net > 0),
        "avg_approval_net": (sum(net for net, _ in approvals) / len(approvals)) if approvals else None,
        "total_net": total,
        "avg_net_per_proposal": (total / n) if n else 0.0,
        "net_dollars": sum(net * dollars for net, dollars in approvals),
        "accuracy": (correct / n) if n else 0.0,
    }


def _compare(items: list[tuple[dict, dict]], horizon: str, cloud_key: str = "verdict") -> dict:
    sides: dict[str, list] = {"cloud": [], "ollama": []}
    for row, oc in items:
        net = float(oc[horizon]) - float(oc.get("fee") or 0.0)
        dollars = _num(row.get("dollars"))
        sides["cloud"].append((row["cloud"].get(cloud_key) or row["cloud"]["verdict"], net, dollars))
        sides["ollama"].append((row["ollama"]["verdict"], net, dollars))
    cloud, ollama = _side_stats(sides["cloud"]), _side_stats(sides["ollama"])
    diff = ollama["total_net"] - cloud["total_net"]
    if not items:
        winner = "none"
    elif abs(diff) < 1e-9:
        winner = "tie"
    else:
        winner = "ollama" if diff > 0 else "cloud"
    return {"cloud": cloud, "ollama": ollama, "winner": winner, "diff": diff}


def _latency(values: list) -> dict:
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return {"median_ms": None, "p90_ms": None}
    return {
        "median_ms": statistics.median(vals),
        "p90_ms": vals[min(len(vals) - 1, int(len(vals) * 0.9))],
    }


def score(
    path: str | None = None,
    *,
    horizon: str = DEFAULT_HORIZON,
    days: float | None = None,
    now: float | None = None,
    fetch: Callable | None = None,
    fee_fn: Callable | None = None,
) -> dict:
    path = path or LOG_FILE
    horizon = horizon if horizon in HORIZONS else DEFAULT_HORIZON
    now = float(now if now is not None else time.time())
    rows = read_rows(path)
    if days:
        rows = [r for r in rows if _num(r.get("ts")) >= now - float(days) * 86400]
    with _score_lock:
        outcomes = fill_outcomes(
            rows, path=_sibling(path, OUTCOMES_NAME), now=now, fetch=fetch, fee_fn=fee_fn,
        )
    paired = [r for r in rows if _paired(r)]
    items, pending, unscorable = [], 0, 0
    for r in paired:
        oc = outcomes.get(str(r.get("id")))
        if oc is None:
            pending += 1
        elif oc.get("unscorable"):
            unscorable += 1
        else:
            items.append((r, oc))

    def errors(side: str) -> dict:
        counts: dict[str, int] = {}
        seen: set[str] = set()
        for r in rows:
            if side == "cloud" and r.get("group"):
                if r["group"] in seen:
                    continue
                seen.add(r["group"])
            err = str((r.get(side) or {}).get("error") or "")
            if err:
                key = err[:80]
                counts[key] = counts.get(key, 0) + 1
        return dict(sorted(counts.items(), key=lambda kv: -kv[1]))

    def group(key_fn) -> dict:
        buckets: dict[str, list] = {}
        for r, oc in items:
            buckets.setdefault(key_fn(r), []).append((r, oc))
        return {k: _compare(v, horizon) for k, v in sorted(buckets.items())}

    models: dict[str, dict] = {}
    for r in rows:
        m = str((r.get("ollama") or {}).get("model") or "?")
        models.setdefault(m, {"rows": [], "items": []})["rows"].append(r)
    for r, oc in items:
        models[str(r["ollama"].get("model") or "?")]["items"].append((r, oc))
    per_model = {}
    for m, d in models.items():
        mp = [r for r in d["rows"] if _paired(r)]
        answered = [r for r in d["rows"] if (r.get("ollama") or {}).get("verdict") in VERDICTS]
        per_model[m] = {
            "rows": len(d["rows"]),
            "paired": len(mp),
            "failures": len(d["rows"]) - len(answered),
            "approve_rate": (
                sum(1 for r in answered if r["ollama"]["verdict"] == "approve") / len(answered)
            ) if answered else None,
            "agreement": (
                sum(1 for r in mp if r["cloud"]["verdict"] == r["ollama"]["verdict"]) / len(mp)
            ) if mp else None,
            "latency": _latency([r["ollama"].get("latency_ms") for r in answered]),
            "compare": _compare(d["items"], horizon),
        }

    agree = sum(1 for r in paired if r["cloud"]["verdict"] == r["ollama"]["verdict"])
    disagree = [(r, oc) for r, oc in items if (r["cloud"]["verdict"] == "approve") != (r["ollama"]["verdict"] == "approve")]
    return {
        "log": path,
        "horizon": horizon,
        "rows": len(rows),
        "paired": len(paired),
        "scored": len(items),
        "pending": pending,
        "unscorable": unscorable,
        "agreement": (agree / len(paired)) if paired else None,
        "overall": _compare(items, horizon),
        "by_horizon": {h: _compare(items, h) for h in HORIZONS},
        "first_cloud_only": _compare(items, horizon, cloud_key="first_verdict"),
        "disagreements": _compare(disagree, horizon),
        "by_broker": group(lambda r: f"{r.get('broker')} {'crypto' if r.get('is_crypto') else 'stock'}"),
        "by_cloud_provider": group(lambda r: str(r["cloud"].get("provider"))),
        "by_ollama_model": group(lambda r: str(r["ollama"].get("model"))),
        "models": per_model,
        "latency": {
            "cloud": _latency([r["cloud"].get("latency_ms") for r in paired]),
            "cloud_first": _latency([r["cloud"].get("first_latency_ms") for r in paired]),
            "ollama": _latency([r["ollama"].get("latency_ms") for r in paired]),
        },
        "errors": {"cloud": errors("cloud"), "ollama": errors("ollama")},
        "cloud_failover_errors": sum(
            len(c.get("errors") or [])
            for c in {str(r.get("group") or r.get("id")): r.get("cloud") or {} for r in rows}.values()
            if c.get("verdict")
        ),
    }


def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v * 100:+.2f}%"


def _ms(v: float | None) -> str:
    return "n/a" if v is None else f"{v / 1000:.1f}s"


def format_report(res: dict) -> str:
    lines = [f"Ollama vs cloud shadow comparison ({res['horizon']} forward return, net of broker fees)"]
    if not res["rows"]:
        lines.append(f"No rows yet in {res['log']}.")
        return "\n".join(lines)
    models = res.get("models") or {}
    if len(models) > 1:
        return _format_models_report(res, lines)
    ov = res["overall"]
    winner = {"cloud": "Cloud", "ollama": "Ollama", "tie": "Tie", "none": "Not enough data"}[ov["winner"]]
    lines.append(f"Overall winner: {winner}")
    lines.append(
        f"Rows {res['rows']} · both answered {res['paired']} · scored {res['scored']} · "
        f"waiting for market data {res['pending']} · unscorable {res['unscorable']}"
    )
    if res["agreement"] is not None:
        lines.append(f"Verdict agreement: {res['agreement'] * 100:.0f}%")
    if res["scored"]:
        lines.append("")
        lines.append(f"{'':8}{'approvals':>10}{'win rate':>10}{'avg approve':>13}{'total net':>11}{'net $':>10}{'accuracy':>10}")
        for name in ("cloud", "ollama"):
            s = ov[name]
            win = f"{s['approval_wins'] / s['approvals'] * 100:.0f}%" if s["approvals"] else "n/a"
            lines.append(
                f"{name:8}{s['approvals']:>10}{win:>10}{_pct(s['avg_approval_net']):>13}"
                f"{_pct(s['total_net']):>11}{s['net_dollars']:>+10.2f}{s['accuracy'] * 100:>9.0f}%"
            )
        lines.append("")
        lines.append("Total net by horizon (cloud / ollama):")
        for h, c in res["by_horizon"].items():
            lines.append(f"  {h}: {_pct(c['cloud']['total_net'])} / {_pct(c['ollama']['total_net'])} → {c['winner']}")
        fc = res["first_cloud_only"]
        lines.append(
            f"First cloud provider alone: {_pct(fc['cloud']['total_net'])} / "
            f"{_pct(fc['ollama']['total_net'])} → {fc['winner']}"
        )
        dg = res["disagreements"]
        lines.append(
            f"Where only one approved ({dg['cloud']['n']}): {_pct(dg['cloud']['total_net'])} / "
            f"{_pct(dg['ollama']['total_net'])} → {dg['winner']}"
        )
        for title, key in (
            ("By broker", "by_broker"),
            ("By cloud provider", "by_cloud_provider"),
            ("By Ollama model", "by_ollama_model"),
        ):
            lines.append(f"{title}:")
            for k, c in res[key].items():
                lines.append(
                    f"  {k} ({c['cloud']['n']}): {_pct(c['cloud']['total_net'])} / "
                    f"{_pct(c['ollama']['total_net'])} → {c['winner']}"
                )
    lines.append("")
    lat = res["latency"]
    lines.append(
        f"Latency median/p90: cloud {_ms(lat['cloud']['median_ms'])}/{_ms(lat['cloud']['p90_ms'])} "
        f"(first call {_ms(lat['cloud_first']['median_ms'])}) · "
        f"ollama {_ms(lat['ollama']['median_ms'])}/{_ms(lat['ollama']['p90_ms'])}"
    )
    for side in ("cloud", "ollama"):
        errs = res["errors"][side]
        lines.append(f"{side} failures: {sum(errs.values())}")
        for msg, n in list(errs.items())[:5]:
            lines.append(f"  {n}× {msg}")
    if res["cloud_failover_errors"]:
        lines.append(f"Cloud call errors recovered by failover: {res['cloud_failover_errors']}")
    lines.append("")
    lines.append(
        "Approve earns the forward return minus round-trip fees; skip and wait earn 0. "
        "Total net sums that across scored proposals. Accuracy counts an approve when net > 0 "
        "and a skip/wait otherwise."
    )
    lines.append(f"Log: {res['log']}")
    return "\n".join(lines)


def _format_models_report(res: dict, lines: list[str]) -> str:
    models = res["models"]
    scored = {m: d for m, d in models.items() if d["compare"]["cloud"]["n"]}
    if scored:
        best = max(scored, key=lambda m: scored[m]["compare"]["diff"])
        bc = scored[best]["compare"]
        if bc["winner"] == "ollama":
            lines.append(f"Overall winner: {best}")
        elif bc["winner"] == "tie":
            lines.append(f"Overall winner: Tie between Cloud and {best}")
        else:
            lines.append(f"Overall winner: Cloud (closest Ollama model: {best})")
    else:
        lines.append("Overall winner: Not enough data")
    lines.append(
        f"Rows {res['rows']} · scored {res['scored']} · "
        f"waiting for market data {res['pending']} · unscorable {res['unscorable']}"
    )
    lines.append("")
    width = max(12, *(len(m) for m in models)) + 2

    def share(v):
        return "n/a" if v is None else f"{v * 100:.0f}%"

    lines.append(
        f"{'model':{width}}{'scored':>7}{'approves':>9}{'agree':>7}{'ollama net':>12}"
        f"{'cloud net':>11}{'accuracy':>10}{'median':>8}{'failed':>8}"
    )
    for m, d in sorted(models.items(), key=lambda kv: -kv[1]["compare"]["diff"]):
        c = d["compare"]
        n = c["cloud"]["n"]
        lines.append(
            f"{m:{width}}{n:>7}{share(d['approve_rate']):>9}{share(d['agreement']):>7}"
            f"{_pct(c['ollama']['total_net'] if n else None):>12}"
            f"{_pct(c['cloud']['total_net'] if n else None):>11}"
            f"{share(c['ollama']['accuracy'] if n else None):>10}"
            f"{_ms(d['latency']['median_ms']):>8}{d['failures']:>8}"
        )
    lat = res["latency"]
    lines.append("")
    lines.append(
        f"Cloud latency median/p90: {_ms(lat['cloud']['median_ms'])}/{_ms(lat['cloud']['p90_ms'])} "
        f"(first call {_ms(lat['cloud_first']['median_ms'])})"
    )
    for side in ("cloud", "ollama"):
        errs = res["errors"][side]
        lines.append(f"{side} failures: {sum(errs.values())}")
        for msg, n in list(errs.items())[:6]:
            lines.append(f"  {n}× {msg}")
    if res["cloud_failover_errors"]:
        lines.append(f"Cloud call errors recovered by failover: {res['cloud_failover_errors']}")
    lines.append("")
    lines.append(
        "Each model is compared with cloud on the proposals that model answered. "
        "Approve earns the forward return minus round-trip fees; skip and wait earn 0."
    )
    lines.append(f"Log: {res['log']}")
    return "\n".join(lines)


def run_report(path: str | None = None, **kw) -> str:
    path = path or LOG_FILE
    text = format_report(score(path, **kw))
    try:
        with open(_sibling(path, REPORT_NAME), "w", encoding="utf-8") as f:
            f.write(text + "\n")
    except OSError:
        pass
    return text


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Score the Ollama vs cloud shadow comparison.")
    ap.add_argument("--log", default=None, help="Path to ollama_shadow.jsonl")
    ap.add_argument("--horizon", choices=sorted(HORIZONS), default=DEFAULT_HORIZON)
    ap.add_argument("--days", type=float, default=None, help="Only the last N days")
    ap.add_argument("--json", action="store_true", help="Print the raw scores as JSON")
    args = ap.parse_args(argv)
    if args.json:
        print(json.dumps(score(args.log, horizon=args.horizon, days=args.days), indent=2))
    else:
        print(run_report(args.log, horizon=args.horizon, days=args.days))
    return 0


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    raise SystemExit(main())
