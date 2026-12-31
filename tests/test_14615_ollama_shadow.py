"""1.46.15: Ollama shadow comparison logs beside cloud and never touches live orders."""
import json
import os
import threading
import time

import pytest

import advisor_queue as aq
import desk_advisor_ai as dai
import ollama_shadow as osh

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


class _Resp:
    def __init__(self, status=200, data=None):
        self.status_code = status
        self._data = data or {}

    def json(self):
        return self._data


def _ollama_ok(verdict="skip", model="llama3.1:8b"):
    content = json.dumps({"verdict": verdict, "brief": "local view", "detail": "d", "retry_after_min": 10})
    return _Resp(200, {"model": model, "message": {"content": content}})


def _prop(**kw):
    p = {
        "id": "p1", "ticker": "SOL", "broker": "Robinhood", "dollars": 20.0,
        "price": 80.0, "score": 75.0, "engine": "CRYPTO", "asset_type": "cryptocurrency",
    }
    p.update(kw)
    return p


def _settings(**kw):
    s = {
        "advisor_ai_source": "gemini",
        "advisor_ai_api_key_gemini": "g",
        "advisor_ai_failover_enabled": False,
        "advisor_ai_local_when_clear": False,
        "advisor_ai_second_opinion": False,
        "ollama_shadow_enabled": True,
    }
    s.update(kw)
    return s


@pytest.fixture(autouse=True)
def shadow(monkeypatch, tmp_path):
    dai.reset_ai_budgets()
    log = tmp_path / "ollama_shadow.jsonl"
    monkeypatch.setattr(osh, "LOG_FILE", str(log))
    monkeypatch.setattr(dai, "build_research_pack", lambda p, c=None: {"ok": True, "notes": ["pack"]})
    monkeypatch.setattr(dai, "resolve_provider_api_key", lambda p, s=None: (s or {}).get(f"advisor_ai_api_key_{p}", ""))
    monkeypatch.setattr(dai, "resolve_api_key", lambda s=None: "")
    sent = []

    def post(url, json=None, timeout=None, **_k):
        sent.append({"url": url, "body": json, "timeout": timeout})
        return _ollama_ok()

    monkeypatch.setattr(osh.requests, "post", post)
    cloud_prompts = []

    def gemini(key, model, prompt, timeout=45.0):
        cloud_prompts.append(prompt)
        dai._note_model_used("gemini-test")
        return '{"verdict":"approve","brief":"Cloud likes this setup","detail":"c"}'

    monkeypatch.setattr(dai, "_call_gemini", gemini)
    yield {"log": str(log), "sent": sent, "cloud_prompts": cloud_prompts}
    osh.wait_idle()
    dai.reset_ai_budgets()


def test_off_by_default_and_defaults():
    ex = json.load(open(os.path.join(ROOT, "Src", "settings.example.json"), encoding="utf-8"))
    assert ex["ollama_shadow_enabled"] is False
    assert ex["ollama_shadow_url"] == "http://localhost:11434"
    assert ex["ollama_shadow_model"] == osh.DEFAULT_MODELS
    assert not osh.enabled({})
    assert osh.config({})["url"] == "http://localhost:11434"


def test_disabled_sends_nothing(shadow):
    dai.analyze_proposal(_prop(), {"buying_power": 100.0}, _settings(ollama_shadow_enabled=False))
    assert osh.wait_idle()
    assert shadow["sent"] == []
    assert not os.path.exists(shadow["log"])


def test_same_prompt_structured_output_and_paired_log(shadow):
    s = _settings(ollama_shadow_url="192.168.1.5:11434/v1", ollama_shadow_model="qwen3:14b")
    out = dai.analyze_proposal(_prop(), {"buying_power": 100.0}, s)
    assert out["verdict"] == "approve" and out["source"] == "gemini"
    assert osh.wait_idle()
    req = shadow["sent"][0]
    assert req["url"] == "http://192.168.1.5:11434/api/chat"
    body = req["body"]
    assert body["model"] == "qwen3:14b"
    assert body["format"] == osh.VERDICT_SCHEMA
    assert body["stream"] is False
    assert body["messages"][-1]["content"] == shadow["cloud_prompts"][0]
    [row] = osh.read_rows()
    assert row["proposal_id"] == "p1" and row["is_crypto"] and row["same_prompt"]
    assert row["cloud"]["verdict"] == "approve"
    assert row["cloud"]["model"] == "gemini-test"
    assert isinstance(row["cloud"]["latency_ms"], int)
    assert row["ollama"]["verdict"] == "skip"
    assert row["ollama"]["model"] == "llama3.1:8b"
    assert isinstance(row["ollama"]["latency_ms"], int)
    assert "prompt" not in row["cloud"]["calls"][0]


def test_live_result_identical_with_shadow(shadow):
    base = dai.analyze_proposal(_prop(), {"buying_power": 100.0}, _settings(ollama_shadow_enabled=False))
    with_shadow = dai.analyze_proposal(_prop(), {"buying_power": 100.0}, _settings())
    assert base == with_shadow


def test_slow_ollama_does_not_delay_live_decision(shadow, monkeypatch):
    gate = threading.Event()

    def slow(*_a, **_k):
        gate.wait(5)
        return _ollama_ok()

    monkeypatch.setattr(osh.requests, "post", slow)
    t0 = time.monotonic()
    out = dai.analyze_proposal(_prop(), {"buying_power": 100.0}, _settings())
    assert time.monotonic() - t0 < 2
    assert out["verdict"] == "approve"
    gate.set()
    assert osh.wait_idle()


def test_shadow_failure_never_breaks_live_decision(monkeypatch):
    def boom(**_k):
        raise RuntimeError("shadow broke")

    monkeypatch.setattr(osh, "submit", boom)
    out = dai.analyze_proposal(_prop(), {"buying_power": 100.0}, _settings())
    assert out["verdict"] == "approve"


def test_errors_are_logged_on_both_sides(shadow, monkeypatch):
    monkeypatch.setattr(osh.requests, "post", lambda *a, **k: _Resp(404, {"error": "model not found"}))

    def down(*_a, **_k):
        raise RuntimeError("gemini down")

    monkeypatch.setattr(dai, "_call_gemini", down)
    out = dai.analyze_proposal(_prop(), {"buying_power": 100.0}, _settings())
    assert out["source"] == "local_fallback"
    assert osh.wait_idle()
    [row] = osh.read_rows()
    assert row["cloud"]["verdict"] is None
    assert "gemini down" in row["cloud"]["error"]
    assert row["ollama"]["verdict"] is None
    assert row["ollama"]["error"] == "model not found"


def test_failover_and_second_opinion_are_recorded(shadow, monkeypatch):
    def down(*_a, **_k):
        raise RuntimeError("gemini down")

    monkeypatch.setattr(dai, "_call_gemini", down)
    monkeypatch.setattr(dai, "_call_groq", lambda *a, **k: '{"verdict":"approve","brief":"Groq likes it here"}')
    monkeypatch.setattr(dai, "_call_openai", lambda *a, **k: '{"verdict":"skip","brief":"OpenAI passes on it"}')
    s = _settings(
        advisor_ai_failover_enabled=True, advisor_ai_second_opinion=True,
        advisor_ai_api_key_groq="q", advisor_ai_api_key_openai="o",
        advisor_ai_failover_order="gemini,groq,openai",
    )
    out = dai.analyze_proposal(_prop(), {"buying_power": 100.0}, s)
    assert out["verdict"] == "wait"
    assert osh.wait_idle()
    cloud = osh.read_rows()[0]["cloud"]
    assert cloud["verdict"] == "wait" and cloud["first_verdict"] == "approve"
    assert cloud["provider"] == "groq+openai"
    assert cloud["model"] == f"{dai._DEFAULT_GROQ_MODEL}+{dai._DEFAULT_OPENAI_MODEL}"
    assert "gemini down" in cloud["errors"][0]


def test_xai_live_research_uses_same_inputs_without_tools(shadow, monkeypatch):
    monkeypatch.setattr(dai, "_call_xai", lambda *a, **k: '{"verdict":"wait","brief":"Grok wants to wait"}')
    s = _settings(advisor_ai_source="xai", advisor_ai_api_key_xai="x")
    dai.analyze_proposal(_prop(), {"buying_power": 100.0}, s)
    assert osh.wait_idle()
    prompt = shadow["sent"][0]["body"]["messages"][-1]["content"]
    assert "Live browsing is OFF" in prompt and '"pack"' in prompt
    assert osh.read_rows()[0]["same_prompt"] is False


def test_local_rule_decisions_are_not_compared(shadow):
    dai.analyze_proposal(_prop(), {"buying_power": 100.0}, _settings(advisor_ai_source="local"))
    assert osh.wait_idle()
    assert shadow["sent"] == []


def test_invalid_json_and_think_retry(monkeypatch):
    cfg = osh.config({})
    monkeypatch.setattr(osh.requests, "post", lambda *a, **k: _Resp(200, {"message": {"content": "nope"}}))
    assert "not JSON" in osh.ask_ollama("p", cfg)["error"]
    calls = []

    def post(url, json=None, timeout=None):
        calls.append("think" in json)
        return _Resp(400, {"error": "does not support thinking"}) if "think" in json else _ollama_ok("wait")

    monkeypatch.setattr(osh.requests, "post", post)
    assert osh.ask_ollama("p", cfg)["verdict"] == "wait"
    assert calls == [True, False]


def test_full_queue_drops_without_blocking(shadow, monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr(osh.requests, "post", lambda *a, **k: (gate.wait(5), _ollama_ok())[1])
    calls = [{"provider": "gemini", "model": "m", "verdict": "wait", "latency_ms": 5, "error": "", "prompt": "x"}]
    results = [
        osh.submit(proposal=_prop(), cloud_result={"verdict": "wait"}, calls=calls,
                   settings=_settings(), fallback_prompt=lambda: "x")
        for _ in range(osh._MAX_QUEUED + 3)
    ]
    assert False in results
    gate.set()
    assert osh.wait_idle()
    rows = osh.read_rows()
    assert len(rows) == len(results)
    assert any("dropped" in r["ollama"]["error"] for r in rows)


def test_gui_live_path_follows_cloud_only(shadow, monkeypatch, tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    import gui

    monkeypatch.setattr(aq, "QUEUE_FILE", str(tmp_path / "q.json"))
    monkeypatch.setattr(aq, "DECISIONS_FILE", str(tmp_path / "d.jsonl"))
    prop = aq.propose(broker="Robinhood", ticker="SOL", asset_type="cryptocurrency",
                      price=80.0, dollars=20.0, score=75.0, engine="CRYPTO")

    class Host:
        settings = _settings()
        applied = []

        def _session_market_labels(self):
            return ("", "")

        def _advisor_ai_context(self, *_a, **_k):
            return {"buying_power": 100.0}

        def run_thread(self, work, done):
            done(work())

        def _advisor_auto_apply_rails_ok(self, *_a):
            return True, ""

        def _advisor_apply_proposal(self, pid):
            self.applied.append(pid)
            return {"ok": True}

        def __getattr__(self, _name):
            return lambda *a, **k: None

    host = Host()
    gui.MarketAdvisorGUI._schedule_advisor_ai_analysis(host, prop["id"], "Robinhood")
    assert host.applied == [prop["id"]]
    assert osh.wait_idle()
    assert osh.read_rows()[0]["ollama"]["verdict"] == "skip"
    assert aq.get(prop["id"])["ai_verdict"] == "approve"


def _row(i, ts, cloud, ollama, ticker="SOL", crypto=True):
    return {
        "id": f"r{i}", "ts": ts, "broker": "Robinhood", "ticker": ticker, "is_crypto": crypto,
        "dollars": 100.0,
        "cloud": {"provider": "gemini", "verdict": cloud, "first_verdict": cloud,
                  "latency_ms": 1000, "first_latency_ms": 1000, "error": ""},
        "ollama": {"model": "m", "verdict": ollama, "latency_ms": 4000, "error": ""},
    }


def _bars(ts, end_px):
    return [(ts - 300 + k * 300, 100.0 if k <= 1 else end_px) for k in range(60)]


def test_scoring_nets_fees_and_picks_winner(shadow):
    now = 1_800_000_000.0
    ts = now - 6 * 3600
    rows = [
        _row(1, ts, "approve", "skip", "AAA"),   # +1% gross, 1.9% fee → net loss
        _row(2, ts, "skip", "approve", "BBB"),   # +5% gross → net win
        _row(3, now - 600, "approve", "approve", "CCC"),  # too recent
    ]
    for r in rows:
        osh._append(shadow["log"], r)
    fetched = []

    def fetch(ticker, is_crypto, lo, hi):
        fetched.append(ticker)
        return _bars(ts, 101.0 if ticker == "AAA" else 105.0)

    res = osh.score(now=now, fetch=fetch)
    assert res["scored"] == 2 and res["pending"] == 1
    ov = res["overall"]
    fee = osh.round_trip_fee(rows[0])
    assert fee == pytest.approx(0.019)
    assert ov["cloud"]["total_net"] == pytest.approx(0.01 - fee)
    assert ov["ollama"]["total_net"] == pytest.approx(0.05 - fee)
    assert ov["winner"] == "ollama"
    assert ov["ollama"]["accuracy"] == 1.0
    assert res["latency"]["ollama"]["median_ms"] == 4000
    fetched.clear()
    osh.score(now=now, fetch=fetch)
    assert fetched == []
    text = osh.run_report(now=now, fetch=fetch)
    assert "Overall winner: Ollama" in text
    assert os.path.exists(os.path.join(os.path.dirname(shadow["log"]), osh.REPORT_NAME))


def test_forward_returns_need_entry_bar():
    assert osh.forward_returns([(0.0, 1.0)], 10_000.0) is None


def test_cli_reports_empty_log(shadow, capsys):
    assert osh.main(["--log", shadow["log"]]) == 0
    assert "No rows yet" in capsys.readouterr().out


def test_installed_models_check(monkeypatch):
    class R:
        status_code = 200
        def json(self):
            return {"models": [{"name": "llama3.1:8b"}, {"name": "qwen3.5:4b"}]}
    monkeypatch.setattr(osh.requests, "get", lambda url, timeout=None: R())
    assert osh.installed_models("localhost:11434") == {"llama3.1:8b", "qwen3.5:4b"}
    def boom(url, timeout=None):
        raise RuntimeError("down")
    monkeypatch.setattr(osh.requests, "get", boom)
    assert osh.installed_models("localhost:11434") is None
    assert osh.DEFAULT_MODELS == "llama3.1:8b, qwen3.5:4b"
