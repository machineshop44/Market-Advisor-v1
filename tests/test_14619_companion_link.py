"""1.46.19: companion learns home and away addresses and gets compressed status."""
import base64
import gzip
import http.client
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Src"))

import companion_qr  # noqa: E402
import monitor  # noqa: E402

ANDROID = ROOT / "android/app/src/main"
KT = ANDROID / "java/com/marketadvisor/companion"
AUTH = "Basic " + base64.b64encode(b"u:long-test-password-123").decode()


@pytest.fixture()
def port():
    monitor.clear_auth_lockouts()
    ok, msg = monitor.start_monitor("127.0.0.1", 0, "u", "long-test-password-123")
    assert ok, msg
    monitor.update_status({"banner": "x" * 4000})
    yield monitor._server.server_address[1]
    monitor.set_companion_endpoints(None)
    monitor.stop_monitor()
    monitor.clear_auth_lockouts()


def _get(port, headers):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=6)
    c.request("GET", "/api/status", headers=headers)
    r = c.getresponse()
    out = r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
    c.close()
    return out


def test_endpoints_cover_home_and_away():
    eps = companion_qr.companion_endpoints(
        "0.0.0.0", 8791, public_host="desk.example.com", detected_public="203.0.113.10",
        lan_ips=["192.168.1.20", "100.80.1.2"],
    )
    assert eps["home"] == ["https://192.168.1.20:8791/"]
    assert eps["away"] == [
        "https://desk.example.com:8791/", "https://100.80.1.2:8791/", "https://203.0.113.10:8791/",
    ]


def test_endpoints_respect_bind_and_allowlist():
    assert companion_qr.companion_endpoints("127.0.0.1", 8791, detected_public="203.0.113.10") == {
        "home": [], "away": [],
    }
    eps = companion_qr.companion_endpoints(
        "0.0.0.0", 8791, detected_public="203.0.113.10", lan_ips=["10.0.0.5"], restricted=True,
    )
    assert eps["away"] == []


def test_qr_carries_backup_address_and_stays_v1():
    raw = companion_qr.encode_setup_payload(
        "https://203.0.113.10:8791/", "u", "p", "AA:BB", alt_url="https://192.168.1.20:8791/",
    )
    assert parse_qs(urlparse(raw).query)["alt"] == ["https://192.168.1.20:8791/"]
    assert companion_qr.decode_setup_payload(raw)["url"] == "https://203.0.113.10:8791/"


def test_status_gzip_only_for_companion(port):
    st, h, body = _get(port, {"Authorization": AUTH, "X-MA-Accept": "gzip"})
    assert st == 200 and h["content-encoding"] == "gzip"
    assert json.loads(gzip.decompress(body))["banner"] == "x" * 4000
    st, h, body = _get(port, {"Authorization": AUTH, "Accept-Encoding": "gzip"})
    assert st == 200 and "content-encoding" not in h and json.loads(body)


def test_endpoints_only_over_authenticated_tls(port, monkeypatch):
    eps = {"home": ["https://192.168.1.20:8791/"], "away": ["https://203.0.113.10:8791/"]}
    monitor.set_companion_endpoints(eps)
    _, _, body = _get(port, {"Authorization": AUTH})
    assert "companion_endpoints" not in json.loads(body)
    monkeypatch.setattr(monitor, "_tls_enabled", True)
    _, _, body = _get(port, {"Authorization": AUTH})
    assert json.loads(body)["companion_endpoints"] == eps
    st, _, body = _get(port, {})
    assert st == 401 and b"companion_endpoints" not in body


def test_android_controls_use_working_address():
    main = (KT / "MainActivity.kt").read_text(encoding="utf-8")
    assert "Prefs.baseUrl(this@MainActivity)" not in main
    assert main.count("val url = Prefs.activeUrl(this@MainActivity)") == 8
    assert "catch (e: CancellationException)" in main
    assert "LinkRouter.fetchStatus" in (KT / "ReauthPollWorker.kt").read_text(encoding="utf-8")
    router = (KT / "LinkRouter.kt").read_text(encoding="utf-8")
    assert "if (pinned)" in router and "KIND_HTTP) throw e" in router


def test_android_layouts_parse_and_match_desktop_palette():
    for f in (ANDROID / "res").rglob("*.xml"):
        ET.parse(f)
    colors = (ANDROID / "res/values/colors.xml").read_text(encoding="utf-8")
    for c in ("#1C1C1E", "#2C2C2E", "#3A3A3C", "#F5F5F7", "#1F8A70"):
        assert c in colors
