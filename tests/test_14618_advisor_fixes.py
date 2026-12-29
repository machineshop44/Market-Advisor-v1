"""1.46.18: sturdier cloud advisor calls and a multi-model Ollama comparison."""
import json
import os
import threading
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

import advisor_queue as aq
import desk_advisor_ai as dai
import ollama_shadow as osh


class _Resp:
    def __init__(self, data, status=200):
        self._data = data
        self.status_code = status

    def json(self):
        return self._data

    def raise_for_status(self):
        return None


def _chat(content):
    return _Resp({"choices": [{"message": {"content": content}}]})


def _prop(**kw):
    p = {"id": "p1", "ticker": "INTC", "broker": "E*TRADE", "dollars": 50.0, "price": 50.0,
         "score": 80.0, "engine": "PENNY", "asset_type": "Tape Mover", "reason": "entry"}
    p.update(kw)
    return p


def _settings(**kw):
    s = {"advisor_ai_source": "groq", "advisor_ai_api_key_groq": "q",
         "advisor_ai_failover_enabled": False, "advisor_ai_local_when_clear": False}
    s.update(kw)
    return s


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    dai.reset_ai_budgets()
    osh._missing.clear()
    monkeypatch.setattr(osh, "LOG_FILE", str(tmp_path / "ollama_shadow.jsonl"))
    monkeypatch.setattr(dai, "build_research_pack", lambda p, c=None: {"ok": True, "notes": []})
    monkeypatch.setattr(dai, "resolve_provider_api_key",
                        lambda p, s=None: (s or {}).get(f"advisor_ai_api_key_{p}", ""))
    monkeypatch.setattr(dai, "resolve_api_key", lambda s=None: "")
    yield
    osh.wait_idle()
    dai.reset_ai_budgets()


def test_empty_groq_reply_moves_to_next_model(monkeypatch):
    seen = []

    def post(url, headers=None, json=None, timeout=None):
        seen.append(json)
        if json["model"] == "openai/gpt-oss-20b":
            return _chat("")
        return _chat('{"verdict":"wait","brief":"wait for now"}')

    monkeypatch.setattr(dai.requests, "post", post)
    out = dai._call_groq("k", "openai/gpt-oss-20b", "p")
    assert "wait" in out
    assert seen[0]["reasoning_effort"] == "low"
    assert len(seen) == 2
    seen.clear()
    dai._call_groq("k", "openai/gpt-oss-20b", "p")
    assert seen[0]["model"] != "openai/gpt-oss-20b"


def test_openrouter_limits_reasoning_and_retries_plain(monkeypatch):
    seen = []

    def post(url, headers=None, json=None, timeout=None):
        seen.append(json)
        return _Resp({}, 400) if "reasoning" in json else _chat("{}")

    monkeypatch.setattr(dai.requests, "post", post)
    assert dai._call_openai("k", "m:free", "p", provider="openrouter") == "{}"
    assert seen[0]["reasoning"]["effort"] == "low" and "reasoning" not in seen[1]


def test_gemini3_gets_room_for_thinking(monkeypatch):
    seen = []
    monkeypatch.setattr(dai, "list_gemini_models", lambda k: ["gemini-3-flash-preview"])

    def post(url, headers=None, json=None, timeout=None):
        seen.append(json["generationConfig"])
        return _Resp({"candidates": [{"content": {"parts": [
            {"text": "hmm", "thought": True}, {"text": '{"a":'}, {"text": "1}"}]}}]})

    monkeypatch.setattr(dai.requests, "post", post)
    assert dai._call_gemini("k", "gemini-3-flash-preview", "p") == '{"a":1}'
    assert seen[0]["thinkingConfig"] == {"thinkingLevel": "low"}
    assert seen[0]["maxOutputTokens"] >= 4096


def test_truncated_reply_keeps_brief():
    out = dai._extract_json_object('{"verdict":"wait","brief":"Volume is light","detail":"cut')
    assert out["brief"] == "Volume is light"


def test_no_credit_provider_is_paused(monkeypatch):
    calls = []

    def broke(*a, **k):
        calls.append(1)
        raise RuntimeError("You have no credits remaining.")

    monkeypatch.setattr(dai, "_call_openai", broke)
    s = {"advisor_ai_api_key_openai": "o"}
    dai._cloud_ask("openai", s, _prop(), {}, {})
    _, err = dai._cloud_ask("openai", s, _prop(), {}, {})
    assert len(calls) == 1 and "paused" in err


def test_single_provider_approval_still_stands(monkeypatch):
    monkeypatch.setattr(dai, "_call_groq", lambda *a, **k: '{"verdict":"approve","brief":"Groq likes it"}')
    out = dai.analyze_proposal(_prop(), {"buying_power": 200.0}, _settings())
    assert out["verdict"] == "approve"


def test_midday_volume_is_paced():
    et = ZoneInfo("America/New_York")
    day = date(2026, 12, 29)
    noon = dai._session_volume_share(day, datetime(2026, 12, 29, 12, 45, tzinfo=et))
    assert 0.45 < noon < 0.6
    assert dai._session_volume_share(day, datetime(2026, 12, 29, 16, 5, tzinfo=et)) == 1.0
    assert dai._session_volume_share(date(2026, 12, 28), datetime(2026, 12, 29, 12, 0, tzinfo=et)) == 1.0


def test_prompt_states_fee_and_fractional_truth():
    prop = _prop(ticker="AVGO", broker="Robinhood", price=400.0, dollars=16.0,
                 allow_fractional=False, ai_brief="old verdict")
    ctx = {"buying_power": 70.0, "max_affordable_share_price": 62.0, "fractional_equity_ok": True}
    prompt = dai._proposal_prompt(prop, ctx)
    data = json.loads(prompt.split("Data:\n", 1)[1])
    assert data["proposal"]["allow_fractional"] is True
    assert data["book"]["max_affordable_share_price"] is None
    assert data["costs"]["round_trip_fee_pct"] == pytest.approx(0.2)
    assert "old verdict" not in prompt
    assert "SPY/equity regime" in prompt
    assert dai.local_analyze_proposal(prop, ctx)["verdict"] == "approve"


def test_unfundable_whole_share_skips_cloud(monkeypatch):
    monkeypatch.setattr(dai, "_call_groq", lambda *a, **k: pytest.fail("cloud called"))
    ctx = {"buying_power": 70.0, "fractional_equity_ok": False}
    out = dai.analyze_proposal(_prop(price=400.0), ctx, _settings())
    assert out["verdict"] == "skip" and "unaffordable" in out["detail"]


def test_unchanged_setup_reuses_recent_wait(monkeypatch):
    calls = []

    def groq(*a, **k):
        calls.append(1)
        return '{"verdict":"wait","brief":"Wait for confirmation"}'

    monkeypatch.setattr(dai, "_call_groq", groq)
    ctx = {"buying_power": 200.0}
    dai.analyze_proposal(_prop(), ctx, _settings())
    again = dai.analyze_proposal(_prop(id="p2", price=50.1), ctx, _settings())
    assert len(calls) == 1 and again["verdict"] == "wait" and "Unchanged" in again["detail"]
    dai.analyze_proposal(_prop(id="p3", price=51.0), ctx, _settings())
    assert len(calls) == 2


def test_same_proposal_is_reviewed_once(monkeypatch, tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    import gui

    monkeypatch.setattr(aq, "QUEUE_FILE", str(tmp_path / "q.json"))
    prop = aq.propose(broker="E*TRADE", ticker="INTC", price=50.0, dollars=50.0, score=80.0)

    class Host:
        settings = _settings()
        started = []

        def _session_market_labels(self):
            return ("", "")

        def _advisor_ai_context(self, *a, **k):
            return {"buying_power": 200.0}

        def run_thread(self, work, done):
            self.started.append(work)

    monkeypatch.setattr(dai, "_call_groq", lambda *a, **k: '{"verdict":"wait","brief":"Wait for now"}')
    host = Host()
    for _ in range(2):
        gui.MarketAdvisorGUI._schedule_advisor_ai_analysis(host, prop["id"], "E*TRADE")
    assert len(host.started) == 1
    host.started[0]()
    assert not host._advisor_ai_inflight


def _ollama(model, verdict="skip"):
    content = json.dumps({"verdict": verdict, "brief": "b", "detail": "d", "retry_after_min": 5})
    return _Resp({"model": model, "message": {"content": content}})


def test_multiple_ollama_models_are_batched_and_scored(monkeypatch):
    order = []
    gate = threading.Event()

    def post(url, json=None, timeout=None):
        gate.wait(5)
        order.append(json["model"])
        if json["model"] == "gone:1b":
            return _Resp({"error": "model 'gone:1b' not found"}, 404)
        return _ollama(json["model"], "approve" if json["model"] == "b:14b" else "skip")

    monkeypatch.setattr(osh.requests, "post", post)
    s = {"ollama_shadow_enabled": True, "ollama_shadow_model": "a:8b, b:14b, gone:1b, a:8b"}
    calls = [{"provider": "groq", "model": "m", "verdict": "wait", "latency_ms": 5, "error": "", "prompt": "x"}]
    ts = 1_800_000_000.0
    for i in range(3):
        osh.submit(proposal=_prop(id=f"p{i}"), cloud_result={"verdict": "wait"}, calls=calls,
                   settings=s, fallback_prompt=lambda: "x", started_at=ts)
    gate.set()
    assert osh.wait_idle()
    rows = osh.read_rows()
    assert len(rows) == 9 and len({r["id"] for r in rows}) == 9
    assert order.count("gone:1b") == 1
    assert order.count("a:8b") == 3 and order.count("b:14b") == 3

    bars = [(ts - 300 + k * 300, 100.0 if k <= 1 else 98.0) for k in range(60)]
    res = osh.score(now=ts + 6 * 3600, fetch=lambda *a: bars)
    assert res["models"]["a:8b"]["compare"]["winner"] == "tie"
    assert res["models"]["b:14b"]["compare"]["winner"] == "cloud"
    assert res["models"]["gone:1b"]["failures"] == 3
    text = osh.format_report(res)
    assert "a:8b" in text and "b:14b" in text and "Overall winner" in text


def test_old_comparison_is_archived_once():
    osh._append(osh.LOG_FILE, {"id": "old", "ts": 1})
    dest = osh.archive_previous_run()
    assert os.path.isfile(dest) and not os.path.exists(osh.LOG_FILE)
    osh._append(osh.LOG_FILE, {"id": "new", "ts": 2, "run": osh.RUN_TAG})
    assert osh.archive_previous_run() == ""
