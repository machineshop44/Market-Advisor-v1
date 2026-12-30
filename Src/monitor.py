"""
Local / remote web monitor for Market Advisor.
Serves a status dashboard + JSON API (default :8791).

- Localhost HTTP is fine for on-PC viewing.
- LAN / port-forward use HTTPS + required Basic Auth so user/pass are TLS-encrypted
  in transit. Failed logins are rate-limited / locked out.
- Optional authenticated POST /api/auto for companion arm/disarm.
- Optional authenticated POST /api/halt for Panic Halt All.
No buy/sell endpoints.
"""
import gzip
import hmac
import ipaddress
import json
import os
import threading
import base64
import secrets
import socket
import ssl
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

try:
    from version import APP_NAME, display_name, __version__ as APP_VERSION
except ImportError:
    APP_NAME = "Market Advisor"
    APP_VERSION = "0.0.0"
    def display_name():
        return f"{APP_NAME} {APP_VERSION}"

try:
    import monitor_tls
except ImportError:
    monitor_tls = None

_lock = threading.RLock()
_status = {
    "updated_at": None,
    "app": display_name(),
    "version": APP_VERSION,
    "mode": "LIVE",
    "market": "Unknown",
    "auto_trader": {"Robinhood": False, "Coinbase": False, "E*TRADE": False},
    "brokers": {},
    "banner": "Offline",
    "balances": {
        "Robinhood": {"equity": 0.0, "cash": 0.0, "day_pnl": 0.0},
        "Coinbase": {"equity": 0.0, "cash": 0.0, "day_pnl": 0.0},
        "E*TRADE": {"equity": 0.0, "cash": 0.0, "day_pnl": 0.0},
        "combined": {"equity": 0.0, "cash": 0.0, "day_pnl": 0.0},
    },
    "queue": [],
    "recent_trades": [],
    "recent_log": [],
    "holdings_count": {"Robinhood": 0, "Coinbase": 0, "E*TRADE": 0},
    "controls_enabled": False,
    "tls": False,
    "cert_fingerprint": "",
}

_auth_user = ""
_auth_pass = ""
_auth_required = False
_allowed_nets: list = []  # empty = no source restriction (legacy); loopback is always allowed
_weak_password = False
_cursor_agent_enabled = False
_cursor_agent_token = ""
_controls_enabled = False
_control_handler = None
_halt_handler = None
_advisor_handler = None
_eod_handler = None
_etrade_oauth_handler = None
_robinhood_login_handler = None
_CONTROL_POST_PATHS = (
    "/api/auto",
    "/api/halt",
    "/api/eod/run",
    "/api/advisor/approve",
    "/api/etrade/oauth/start",
    "/api/etrade/oauth/complete",
    "/api/robinhood/login/start",
)
_server = None
_thread = None
_tls_enabled = False
_cert_fingerprint = ""

# Brute-force guard: client_ip -> {fails, locked_until}
_auth_fail_lock = threading.Lock()
_auth_failures = {}
_AUTH_MAX_FAILS = 5
_AUTH_WINDOW_SEC = 300
_AUTH_LOCK_SEC = 900

VALID_BROKERS = ("Robinhood", "Coinbase", "E*TRADE")


def update_status(payload: dict):
    """Merge a status snapshot from the GUI (thread-safe)."""
    with _lock:
        for k, v in payload.items():
            _status[k] = v
        _status["controls_enabled"] = bool(_controls_enabled)
        _status["tls"] = bool(_tls_enabled)
        _status["cert_fingerprint"] = _cert_fingerprint
        _status["updated_at"] = datetime.now().isoformat(timespec="seconds")


def get_status() -> dict:
    with _lock:
        snap = json.loads(json.dumps(_status))
        snap["controls_enabled"] = bool(_controls_enabled)
        snap["tls"] = bool(_tls_enabled)
        snap["cert_fingerprint"] = _cert_fingerprint
        return snap


_companion_endpoints: dict = {}


def set_companion_endpoints(endpoints: dict | None) -> None:
    """Home/away URLs handed to an authenticated companion so it can switch networks."""
    global _companion_endpoints
    _companion_endpoints = dict(endpoints or {})


def get_cert_fingerprint() -> str:
    return _cert_fingerprint


def set_control_handler(handler):
    """Register GUI callback: handler(broker, armed) -> {"ok": bool, "error"?: str}."""
    global _control_handler
    _control_handler = handler


def set_halt_handler(handler):
    """Register GUI callback for Panic Halt All: handler() -> {"ok": bool, ...}."""
    global _halt_handler
    _halt_handler = handler


def set_advisor_handler(handler):
    """
    Register GUI callback for companion advisor approve/reject.
    handler(proposal_id, action) -> dict
      action: approve | reject | reject_all
    """
    global _advisor_handler
    _advisor_handler = handler


def set_eod_handler(handler):
    """Register GUI callback for companion EOD protective pass: handler() -> dict."""
    global _eod_handler
    _eod_handler = handler


def set_etrade_oauth_handler(handler):
    """
    Register GUI callback for companion E*TRADE OAuth.
    handler(action, verifier=None) -> dict
      action: "start" | "complete"
    """
    global _etrade_oauth_handler
    _etrade_oauth_handler = handler


def set_robinhood_login_handler(handler):
    """Companion asks the desktop to start a Robinhood login (push 2FA stays in the RH app)."""
    global _robinhood_login_handler
    _robinhood_login_handler = handler


def configure_controls(enabled: bool):
    global _controls_enabled
    _controls_enabled = bool(enabled)
    with _lock:
        _status["controls_enabled"] = _controls_enabled


def configure_cursor_agent(enabled: bool, token: str = ""):
    """Read-only Bearer token for /api/agent/* (Cursor MCP bridge)."""
    global _cursor_agent_enabled, _cursor_agent_token
    tok = str(token or "").strip()
    _cursor_agent_token = tok
    _cursor_agent_enabled = bool(enabled) and bool(tok)


def _client_ip(handler) -> str:
    try:
        return handler.client_address[0] if handler.client_address else "unknown"
    except Exception:
        return "unknown"


# --------------------------------------------------------------- source allowlist / password
_LAN_NETS = (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
    "100.64.0.0/10",  # CGNAT / Tailscale-style VPN
    "fc00::/7", "fe80::/10",
)

_COMMON_WEAK = {
    "password", "password1", "password123", "passw0rd", "qwerty123", "letmein123",
    "123456789012", "admin1234567", "changeme1234", "marketadvisor", "iloveyou1234",
}


def parse_allowlist(value) -> list:
    """Parse 'lan, 100.64.0.0/10, 203.0.113.7' (or a list) into ip_network objects.

    'lan' expands to the private/link-local/VPN ranges. Invalid tokens are ignored (never
    raise: a typo must not take the monitor down). Empty result means 'no restriction'.
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        tokens = [str(v) for v in value]
    else:
        tokens = str(value).replace(";", ",").replace("\n", ",").replace(" ", ",").split(",")
    nets = []
    for tok in tokens:
        tok = tok.strip()
        if not tok:
            continue
        if tok.lower() == "lan":
            for n in _LAN_NETS:
                nets.append(ipaddress.ip_network(n))
            continue
        try:
            nets.append(ipaddress.ip_network(tok, strict=False))
        except ValueError:
            continue
    return nets


def _to_addr(ip: str):
    addr = ipaddress.ip_address(str(ip).split("%", 1)[0])
    mapped = getattr(addr, "ipv4_mapped", None)
    return mapped or addr


def ip_allowed(ip: str, nets=None) -> bool:
    """Loopback always passes; otherwise the address must sit inside an allowed network."""
    nets = _allowed_nets if nets is None else nets
    try:
        addr = _to_addr(ip)
    except Exception:
        return not nets  # unparseable peer: only OK when no allowlist is configured
    if addr.is_loopback:
        return True
    if not nets:
        return True
    return any(addr in n for n in nets if n.version == addr.version)


def is_lan_client(ip: str) -> bool:
    """True when the peer is not a globally routable address (LAN / VPN / loopback)."""
    try:
        return not _to_addr(ip).is_global
    except Exception:
        return False


def password_problem(password: str) -> str:
    """'' when acceptable, else a short reason. Used when a password is SET, not on login,
    so already-configured installs keep working."""
    pw = password or ""
    if len(pw) < 12:
        return "Use at least 12 characters (a long random password; the monitor can be reachable from the internet)."
    if len(set(pw)) < 5:
        return "Too repetitive — use a long random password."
    if pw.lower() in _COMMON_WEAK or pw.lower().strip("0123456789") in _COMMON_WEAK:
        return "That password is on common-password lists."
    return ""


def _auth_is_locked(ip: str) -> bool:
    now = time.time()
    with _auth_fail_lock:
        info = _auth_failures.get(ip) or {}
        locked_until = float(info.get("locked_until") or 0)
        if locked_until > now:
            return True
        # Expire old fail window
        fails = info.get("fails") or []
        fails = [t for t in fails if now - t < _AUTH_WINDOW_SEC]
        if fails:
            _auth_failures[ip] = {"fails": fails, "locked_until": 0}
        elif ip in _auth_failures:
            _auth_failures.pop(ip, None)
        return False


def _auth_lockout_remaining(ip: str) -> int:
    """Seconds remaining on auth lockout for ip (0 if not locked)."""
    now = time.time()
    with _auth_fail_lock:
        info = _auth_failures.get(ip) or {}
        locked_until = float(info.get("locked_until") or 0)
        if locked_until > now:
            return max(1, int(locked_until - now + 0.999))
        return 0


def _auth_header_present(handler) -> bool:
    try:
        return bool((handler.headers.get("Authorization") or "").strip())
    except Exception:
        return False


def _auth_register_failure(ip: str):
    now = time.time()
    with _auth_fail_lock:
        info = _auth_failures.get(ip) or {"fails": [], "locked_until": 0}
        fails = [t for t in (info.get("fails") or []) if now - t < _AUTH_WINDOW_SEC]
        fails.append(now)
        locked_until = float(info.get("locked_until") or 0)
        if len(fails) >= _AUTH_MAX_FAILS:
            locked_until = now + _AUTH_LOCK_SEC
            fails = []
        _auth_failures[ip] = {"fails": fails, "locked_until": locked_until}


def _auth_register_success(ip: str):
    with _auth_fail_lock:
        _auth_failures.pop(ip, None)


def clear_auth_lockouts():
    """Clear all client IP auth failure / lockout state (GUI / local only)."""
    with _auth_fail_lock:
        _auth_failures.clear()


def auth_lockout_snapshot() -> list[dict]:
    """Active lockouts for desk diagnostics (no secrets)."""
    now = time.time()
    out = []
    with _auth_fail_lock:
        for ip, info in list(_auth_failures.items()):
            until = float((info or {}).get("locked_until") or 0)
            if until > now:
                out.append({
                    "ip": str(ip),
                    "seconds_left": int(until - now),
                })
    return out


def is_running() -> bool:
    """True only when the bind socket exists and the serve thread is alive."""
    if _server is None:
        return False
    if _thread is not None and not _thread.is_alive():
        return False
    return True


def monitor_probe_action(miss_at, now, *, healthy, running, confirm_sec=45, forget_sec=600):
    """
    One slow TLS probe is not a dead server. A thread that is up but fails health
    twice, at least confirm_sec apart, is a zombie. A dead thread restarts immediately.
    Returns (action, new_miss_at) with action in ok / wait / restart.
    """
    now = float(now or 0)
    if healthy:
        return "ok", 0.0
    if not running:
        return "restart", 0.0
    miss_at = float(miss_at or 0)
    if miss_at <= 0 or (now - miss_at) > float(forget_sec):
        return "wait", now
    if (now - miss_at) < float(confirm_sec):
        return "wait", miss_at
    return "restart", 0.0


def probe_localhost(timeout_sec: float = 1.5) -> bool:
    """
    True when the local monitor accepts an HTTP(S) request on loopback.
    Detects zombie threads where is_running() is True but the socket is dead.
    Uses /api/health (auth-free, loopback-only).
    """
    if not is_running() or _server is None:
        return False
    try:
        port = int(_server.server_address[1])
    except Exception:
        return False
    scheme = "https" if _tls_enabled else "http"
    url = f"{scheme}://127.0.0.1:{port}/api/health"
    try:
        import urllib.request

        ctx = None
        if _tls_enabled:
            ctx = ssl._create_unverified_context()
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=float(timeout_sec), context=ctx) as resp:
            code = int(getattr(resp, "status", None) or resp.getcode() or 0)
            return 200 <= code < 300
    except Exception:
        return False


def describe_runtime() -> dict:
    """Live monitor process state (not draft Settings widgets)."""
    alive = is_running()
    return {
        "running": alive,
        "tls": bool(_tls_enabled) if alive else False,
        "controls_enabled": bool(_controls_enabled) if alive else False,
        "has_auth": bool(_auth_user),
        "fingerprint": _cert_fingerprint or "",
        "thread_alive": bool(_thread is not None and _thread.is_alive()),
        "auth_lockouts": auth_lockout_snapshot() if alive else [],
    }


def _credentials_ok(handler) -> bool:
    if not _auth_user:
        return not _auth_required
    header = handler.headers.get("Authorization", "")
    if not header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(header.split(" ", 1)[1]).decode("utf-8")
        user, pwd = decoded.split(":", 1)
        # Evaluate both halves (no short-circuit) with constant-time compares.
        user_ok = _safe_eq(user, _auth_user)
        pass_ok = _safe_eq(pwd, _auth_pass)
        return bool(user_ok & pass_ok)
    except Exception:
        return False


def _safe_eq(a: str, b: str) -> bool:
    """Constant-time string compare (utf-8 bytes; never raises)."""
    try:
        return hmac.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))
    except Exception:
        return False


def _bearer_token_ok(handler) -> bool:
    if not _cursor_agent_enabled or not _cursor_agent_token:
        return False
    header = handler.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return False
    return _safe_eq(header[7:].strip(), _cursor_agent_token)


def _check_agent_auth(handler) -> bool:
    """Read-only agent routes: Bearer read token OR monitor Basic auth."""
    ip = _client_ip(handler)
    if _auth_is_locked(ip):
        return False
    if _bearer_token_ok(handler):
        _auth_register_success(ip)
        return True
    if _auth_user and _credentials_ok(handler):
        _auth_register_success(ip)
        return True
    if _cursor_agent_enabled and _cursor_agent_token:
        if (_auth_user or _auth_required) and _auth_header_present(handler):
            _auth_register_failure(ip)
        return False
    if not _auth_user and not _auth_required:
        return True
    if (_auth_user or _auth_required) and _auth_header_present(handler):
        _auth_register_failure(ip)
    return False


def _check_auth(handler) -> bool:
    """Return True if request is allowed. Wrong passwords count toward lockout.

    Missing Authorization (Chrome's first 401 challenge, port scanners, bare GETs)
    must NOT count — otherwise phone+tablet+browser sharing one public IP get
    locked for 15m and only an app restart clears it.
    """
    ip = _client_ip(handler)
    if _auth_is_locked(ip):
        return False
    if not _auth_user:
        return not _auth_required
    if _credentials_ok(handler):
        _auth_register_success(ip)
        return True
    if _auth_header_present(handler):
        _auth_register_failure(ip)
    return False


def _require_auth_for_controls(handler):
    if not _auth_user:
        return False
    return _check_auth(handler)


def compact_holdings(assets, actions=None, limit=16):
    """Short book for the companion. No order entry — ticker, size, cost, desk action."""
    actions = actions or {}
    rows = []
    for raw in assets or []:
        if not isinstance(raw, dict):
            continue
        ticker = str(raw.get("ticker") or "").replace("-USD", "").upper().strip()
        if not ticker:
            continue
        broker = str(raw.get("broker") or "").strip()
        try:
            shares = float(raw.get("shares") or 0)
        except (TypeError, ValueError):
            shares = 0.0
        try:
            cost = float(raw.get("cost") or 0)
        except (TypeError, ValueError):
            cost = 0.0
        action = (
            actions.get((broker, ticker))
            or actions.get(ticker)
            or raw.get("action")
            or ""
        )
        rows.append({
            "broker": broker,
            "ticker": ticker,
            "shares": shares,
            "cost": round(cost, 4) if cost and cost > 0 else 0,
            "action": str(action or "")[:80],
        })
        if len(rows) >= max(1, int(limit)):
            break
    return rows


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover"/>
<title>Market Advisor Monitor</title>
<style>
  :root {
    /* Match desktop dark theme (gui.py UI_ACCENT / theme_colors) */
    --bg: #0f1115; --panel: #1a1d24; --top: #151820; --text: #e8eaed; --muted: #9aa0a6;
    --accent: #1f8a70; --accent-hover: #26a69a; --green: #00e676; --red: #ff5252;
    --amber: #ffb300; --line: #2a2f3a;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: "Segoe UI", system-ui, sans-serif;
    background: radial-gradient(900px 480px at 8% -8%, #16352c 0%, var(--bg) 52%);
    color: var(--text); min-height: 100vh;
    padding: 16px;
    padding-left: max(16px, env(safe-area-inset-left));
    padding-right: max(16px, env(safe-area-inset-right));
    padding-bottom: max(20px, env(safe-area-inset-bottom));
  }
  .brand {
    display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap;
    margin: 0 0 4px;
  }
  h1 { font-size: 1.25rem; margin: 0; font-weight: 650; letter-spacing: 0.02em; color: var(--text); }
  .brand .tag { color: var(--accent); font-size: 0.78rem; font-weight: 700; letter-spacing: 0.04em; }
  .sub { color: var(--muted); font-size: 0.82rem; margin-bottom: 14px; line-height: 1.35; }
  .grid { display: grid; gap: 10px; grid-template-columns: 1fr 1fr; }
  .grid.metrics { grid-template-columns: 1fr; }
  .grid.brokers { grid-template-columns: 1fr; }
  .grid.autos { grid-template-columns: 1fr; }
  .card {
    background: var(--panel); border: 1px solid var(--line); border-radius: 10px; padding: 12px 14px;
  }
  .label { color: var(--muted); font-size: 0.7rem; text-transform: uppercase; letter-spacing: 0.06em; }
  .value { font-size: 1.35rem; font-weight: 650; margin-top: 6px; word-break: break-word; }
  .value.sm { font-size: 1rem; }
  .pos { color: var(--green); } .neg { color: var(--red); } .neu { color: var(--text); }
  .banner {
    margin: 12px 0; padding: 12px 14px; border-radius: 10px; border: 1px solid var(--line);
    background: var(--top); font-weight: 600; font-size: 0.92rem; line-height: 1.35;
  }
  .table-wrap { overflow-x: auto; -webkit-overflow-scrolling: touch; margin-top: 8px; }
  table { width: 100%; min-width: 520px; border-collapse: collapse; font-size: 0.82rem; }
  th, td { text-align: left; padding: 8px 6px; border-bottom: 1px solid var(--line); vertical-align: top; }
  th { color: var(--muted); font-weight: 600; font-size: 0.7rem; text-transform: uppercase; }
  td.status { max-width: 220px; word-break: break-word; }
  .pill {
    display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 0.75rem; font-weight: 700;
  }
  .on { background: #14301f; color: var(--green); }
  .off { background: #22262e; color: var(--muted); }
  .log { font-family: ui-monospace, Consolas, monospace; font-size: 0.72rem; color: var(--muted);
         max-height: 200px; overflow: auto; white-space: pre-wrap; }
  a { color: var(--accent-hover); }
  .cluster-row { margin-top: 10px; }
  .cluster-row:first-child { margin-top: 6px; }
  .cluster-top {
    display: flex; justify-content: space-between; gap: 8px; align-items: baseline;
    font-size: 0.88rem; font-weight: 650;
  }
  .cluster-meta { color: var(--muted); font-size: 0.78rem; font-weight: 600; }
  .cluster-bar {
    height: 8px; background: var(--line); border-radius: 4px; overflow: hidden; margin-top: 5px;
  }
  .cluster-fill { height: 100%; border-radius: 4px; }
  .cluster-fill.ok { background: var(--accent); }
  .cluster-fill.full { background: var(--red); }
  .cluster-held {
    color: var(--muted); font-size: 0.75rem; margin-top: 4px; text-transform: none;
    letter-spacing: 0; font-weight: 500;
  }
  .badge-full {
    display: inline-block; margin-left: 6px; padding: 1px 6px; border-radius: 4px;
    font-size: 0.65rem; font-weight: 700; background: #3a1515; color: var(--red);
  }
  .rowbtns { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 8px; }
  .btn {
    border: 0; border-radius: 6px; padding: 8px 12px; font-weight: 700; cursor: pointer;
    background: var(--accent); color: #fff; font-size: 0.82rem;
  }
  .btn.ghost { background: #22262e; color: var(--text); border: 1px solid var(--line); }
  .btn.danger { background: #B71C1C; color: #fff; }
  .btn:disabled { opacity: 0.45; cursor: default; }
  .mini { font-size: 0.88rem; line-height: 1.45; font-weight: 500; white-space: pre-wrap; }

  @media (min-width: 640px) {
    body { padding: 20px; }
    h1 { font-size: 1.4rem; }
    .sub { font-size: 0.9rem; margin-bottom: 18px; }
    .grid { gap: 14px; grid-template-columns: repeat(4, 1fr); }
    .grid.metrics { grid-template-columns: repeat(3, 1fr); }
    .grid.brokers { grid-template-columns: 1fr 1fr 1fr; }
    .grid.autos { grid-template-columns: repeat(3, 1fr); }
    .card { padding: 14px 16px; }
    .value { font-size: 1.45rem; }
    .value.sm { font-size: 1.05rem; }
    table { min-width: 0; font-size: 0.88rem; }
    .log { font-size: 0.78rem; max-height: 220px; }
  }
</style>
</head>
<body>
  <div class="brand"><h1>Market Advisor</h1><span class="tag">MONITOR</span></div>
  <div class="sub"><span id="appver">—</span> · <span id="modehint">read-only</span> · auto-refreshes · <span id="updated">—</span></div>

  <div class="grid">
    <div class="card"><div class="label">Mode</div><div class="value sm" id="mode">—</div></div>
    <div class="card"><div class="label">Market</div><div class="value sm" id="market">—</div></div>
  </div>
  <div class="grid autos" id="auto_cards" style="margin-top:10px"></div>

  <div class="banner" id="banner">Waiting for app…</div>
  <div class="banner" id="net_warn" style="display:none;border-color:#FFB300;color:#FFB300"></div>
  <div class="banner" id="exit_blocked" style="display:none;border-color:#FF5252;color:#FF5252"></div>
  <div class="banner" id="signal_alert" style="display:none"></div>
  <div style="margin-top:10px;display:flex;gap:10px;align-items:center;flex-wrap:wrap">
    <button id="halt_btn" class="btn danger" type="button">HALT ALL</button>
    <button id="eod_btn" class="btn ghost" type="button" data-act="eod">Run EOD check</button>
    <span id="risk_bits" class="label" style="opacity:.85">—</span>
  </div>

  <div class="card" style="margin-top:14px">
    <div class="label">Overnight</div>
    <div id="overnight" class="mini">—</div>
  </div>

  <div class="card" style="margin-top:14px">
    <div class="label">Holdings</div>
    <div id="holdings" class="mini">—</div>
  </div>

  <div class="card" style="margin-top:14px">
    <div class="label">Radar</div>
    <div id="radar" class="mini">—</div>
  </div>

  <div class="card" style="margin-top:14px">
    <div class="label">Capital · Trader</div>
    <div id="capital" class="mini">—</div>
    <div id="trader" class="cluster-held" style="margin-top:6px;white-space:pre-wrap">—</div>
  </div>

  <div class="card" style="margin-top:14px">
    <div class="label">Advisor</div>
    <div id="advisor" class="mini">—</div>
    <div class="rowbtns">
      <button id="advisor_reject_all" class="btn ghost" type="button" data-act="reject-all">Reject all</button>
    </div>
  </div>

  <div class="card" style="margin-top:14px">
    <div class="label">Cluster Heat</div>
    <div id="clusters"><div class="value sm" style="opacity:.7;font-size:0.9rem">—</div></div>
  </div>

  <div class="card" style="margin-top:14px">
    <div class="label">Risk · Stops · Shadow · Frac</div>
    <div id="risk_panel" class="value sm" style="font-size:0.9rem;line-height:1.45">—</div>
  </div>

  <div class="card" style="margin-top:14px">
    <div class="label">Walk-forward (journal · bar)</div>
    <div id="wf_panel" class="value sm" style="font-size:0.85rem;line-height:1.4;opacity:.9">—</div>
  </div>

  <div class="grid metrics" style="margin-top:14px">
    <div class="card">
      <div class="label">Combined Equity</div>
      <div class="value" id="eq">—</div>
    </div>
    <div class="card">
      <div class="label">Combined Cash</div>
      <div class="value" id="cash">—</div>
    </div>
    <div class="card">
      <div class="label">Combined Day P&amp;L</div>
      <div class="value" id="pnl">—</div>
    </div>
  </div>

  <div class="grid brokers" id="broker_cards" style="margin-top:14px"></div>

  <div class="card" style="margin-top:14px">
    <div class="label">Recent Trades (app fills)</div>
    <div class="table-wrap">
      <table>
        <thead><tr><th>Time</th><th>Broker</th><th>Side</th><th>Ticker</th><th>Status</th></tr></thead>
        <tbody id="trades"></tbody>
      </table>
    </div>
  </div>

  <div class="card" style="margin-top:14px">
    <div class="label">Activity Log</div>
    <div class="log" id="log"></div>
  </div>

<script>
function money(n){
  const x = Number(n||0);
  return (x<0?'-':'') + '$' + Math.abs(x).toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});
}
function pnlClass(n){ const x=Number(n||0); return x>0.001?'pos':(x<-0.001?'neg':'neu'); }
function pill(on){ return on ? '<span class="pill on">ON</span>' : '<span class="pill off">OFF</span>'; }
function esc(s){
  return String(s==null?'':s).replace(/[&<>"']/g, function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];
  });
}
async function postControl(path, body){
  const r = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body||{})});
  let j = {};
  try { j = await r.json(); } catch(e) {}
  if(!r.ok || j.ok===false) throw new Error(j.error || ('HTTP '+r.status));
  return j;
}
function bindDeskClicks(){
  if(document.body.dataset.deskBound) return;
  document.body.dataset.deskBound = '1';
  document.body.addEventListener('click', function(ev){
    var t = ev.target;
    if(!t || !t.getAttribute) return;
    var kind = t.getAttribute('data-act');
    if(!kind || t.disabled) return;
    ev.preventDefault();
    handleAct(t, kind);
  });
}
async function handleAct(t, kind){
  try{
    if(kind==='arm'){
      var broker = t.getAttribute('data-broker') || '';
      var want = t.getAttribute('data-want')==='1';
      if(!confirm((want?'Arm ':'Disarm ')+broker+'?')) return;
      await postControl('/api/auto', {broker: broker, armed: want});
    } else if(kind==='approve'){
      var id = t.getAttribute('data-id') || '';
      var label = t.getAttribute('data-label') || 'this proposal';
      if(!confirm('Ask the advisor to approve '+label+'?')) return;
      await postControl('/api/advisor/approve', {id: id, action: 'approve'});
    } else if(kind==='reject'){
      var rid = t.getAttribute('data-id') || '';
      var rlabel = t.getAttribute('data-label') || 'this proposal';
      if(!rid){ alert('Missing proposal id'); return; }
      if(!confirm('Reject '+rlabel+'?')) return;
      await postControl('/api/advisor/approve', {id: rid, action: 'reject'});
    } else if(kind==='reject-all'){
      if(!confirm('Reject all pending advisor proposals?')) return;
      await postControl('/api/advisor/approve', {id: '', action: 'reject_all'});
    } else if(kind==='eod'){
      if(!confirm('Run the pre-close protective checklist on the desktop?')) return;
      await postControl('/api/eod/run', {});
    }
    refresh();
  }catch(e){ alert(String(e.message||e)); }
}
function brokerNames(d){
  const bal = d.balances || {};
  const names = Object.keys(bal).filter(k => k !== 'combined');
  if(names.length) return names;
  return Object.keys(d.auto_trader || {});
}

async function refresh(){
  try{
    const r = await fetch('/api/status', {cache:'no-store'});
    if(!r.ok) throw new Error(r.status);
    const d = await r.json();
    document.getElementById('appver').textContent = d.app || ('v' + (d.version || ''));
    document.getElementById('updated').textContent = 'Updated ' + (d.updated_at || '—');
    document.getElementById('mode').textContent = d.mode || '—';
    document.getElementById('market').textContent = d.market || '—';
    const bits = [];
    if(d.tls) bits.push('HTTPS');
    bits.push(d.controls_enabled ? 'companion controls on' : 'read-only');
    document.getElementById('modehint').textContent = bits.join(' · ');
    document.getElementById('banner').textContent = d.banner || '—';
    const nw = document.getElementById('net_warn');
    if(nw){
      nw.textContent = d.net_warning || '';
      nw.style.display = d.net_warning ? 'block' : 'none';
    }
    const xb = document.getElementById('exit_blocked');
    if(xb){
      const rows = d.exit_blocked || [];
      if(!rows.length){
        xb.style.display = 'none';
        xb.textContent = '';
      } else {
        xb.style.display = 'block';
        xb.textContent = 'Exit blocked: ' + rows.map(function(x){
          return (x.ticker || '?') + ' — ' + (x.state || 'unsettled hold');
        }).join(' · ');
      }
    }
    const c = (d.balances||{}).combined || {};
    document.getElementById('eq').textContent = money(c.equity);
    document.getElementById('cash').textContent = money(c.cash);
    const p = document.getElementById('pnl');
    p.textContent = money(c.day_pnl);
    p.className = 'value ' + pnlClass(c.day_pnl);

    const controls = !!d.controls_enabled;
    bindDeskClicks();
    const eodBtn = document.getElementById('eod_btn');
    const rejectAllBtn = document.getElementById('advisor_reject_all');
    if(eodBtn) eodBtn.disabled = !controls;
    if(rejectAllBtn) rejectAllBtn.disabled = !controls;
    const sig = document.getElementById('signal_alert');
    if(sig){
      const sa = d.signal_alert || null;
      if(sa && sa.ticker){
        sig.style.display = 'block';
        sig.textContent = 'Signal: '+(sa.ticker||'?')+' · '+(sa.engine||'')+
          ' · score '+(sa.score!=null?sa.score:'—')+
          (sa.reason?(' — '+sa.reason):'');
      } else {
        sig.style.display = 'none';
        sig.textContent = '';
      }
    }
    const oc = d.overnight_scorecard || {};
    const ocHost = document.getElementById('overnight');
    if(ocHost){
      if(oc.grade){
        ocHost.textContent = (oc.grade||'?')+' — '+(oc.label||'Overnight')+
          (oc.tip?('\\n'+oc.tip):'')+
          ((oc.risks&&oc.risks.length)?('\\n'+oc.risks.join(' · ')):'');
      } else ocHost.textContent = '—';
    }
    const holdHost = document.getElementById('holdings');
    if(holdHost){
      const holds = d.holdings || [];
      if(!holds.length){
        holdHost.textContent = 'No holdings published yet';
      } else {
        holdHost.innerHTML = holds.map(function(h){
          var cost = Number(h.cost||0);
          var costTxt = cost>0 ? money(cost) : 'cost ?';
          var act = h.action ? (' · '+esc(h.action)) : '';
          return esc(h.ticker||'?')+' · '+esc(h.broker||'?')+' · '+
            Number(h.shares||0)+' sh · '+costTxt+act;
        }).join('<br>');
      }
    }
    const radarHost = document.getElementById('radar');
    if(radarHost){
      const hits = (d.desk_radar || []).slice(0, 8);
      radarHost.innerHTML = hits.length ? hits.map(function(h){
        return esc(h.ticker||'?')+' · '+esc(h.engine||'')+' · '+
          Number(h.score||0).toFixed(0)+
          (h.broker?(' · '+esc(h.broker)):'')+
          (h.reason?(' — '+esc(h.reason)):'');
      }).join('<br>') : 'Radar empty';
    }
    const capHost = document.getElementById('capital');
    const traderHost = document.getElementById('trader');
    if(capHost){
      const cap = d.capital_planner || {};
      if(cap.ticker){
        var skip = cap.skip_reason ? (' · '+cap.skip_reason) : '';
        capHost.textContent = 'Capital ['+cap.ticker+']: deploy '+money(cap.deployable)+
          ' · aim '+money(cap.aim)+skip;
      } else capHost.textContent = 'Capital: —';
    }
    if(traderHost){
      const digest = ((d.trader||{}).digest) || '';
      traderHost.textContent = String(digest).slice(0, 700) || '—';
    }
    const advHost = document.getElementById('advisor');
    if(advHost){
      const adv = d.advisor || {};
      const pending = adv.pending || [];
      if(!pending.length){
        advHost.textContent = 'No pending proposals';
      } else {
        advHost.innerHTML = pending.map(function(p){
          var label = (p.broker||'?')+' '+(p.ticker||'?');
          var brief = p.ai_brief || p.ai_detail || '';
          var verdict = p.ai_verdict ? ('['+p.ai_verdict+'] ') : '';
          var btns = '';
          if(controls && p.id){
            btns = '<div class="rowbtns">'+
              '<button class="btn" type="button" data-act="approve" data-id="'+esc(p.id)+
              '" data-label="'+esc(label)+'">Approve</button>'+
              '<button class="btn ghost" type="button" data-act="reject" data-id="'+esc(p.id)+
              '" data-label="'+esc(label)+'">Reject</button></div>';
          }
          return '<div style="margin-top:8px"><b>'+esc(label)+'</b> · ~'+
            money(p.dollars)+' · score '+Number(p.score||0).toFixed(0)+
            (p.engine?(' · '+esc(p.engine)):'')+
            (brief?('<div class="cluster-held">'+esc(verdict+brief)+'</div>'):'')+
            btns+'</div>';
        }).join('');
      }
    }

    const names = brokerNames(d);
    const autoHost = document.getElementById('auto_cards');
    autoHost.innerHTML = '';
    names.forEach(n=>{
      const on = !!(d.auto_trader||{})[n];
      const card = document.createElement('div');
      card.className = 'card';
      var arm = '';
      if(controls){
        arm = '<div class="rowbtns"><button class="btn ghost" type="button" data-act="arm" data-broker="'+
          esc(n)+'" data-want="'+(on?'0':'1')+'">'+(on?'Disarm':'Arm')+'</button></div>';
      }
      card.innerHTML = '<div class="label">'+esc(n)+' Auto</div><div class="value sm">'+
        pill(on)+'</div>'+arm;
      autoHost.appendChild(card);
    });
    const bHost = document.getElementById('broker_cards');
    bHost.innerHTML = '';
    names.forEach(n=>{
      const b = (d.balances||{})[n] || {};
      const info = (d.brokers||{})[n] || {};
      const bits = [];
      if(info.reauth_needed) bits.push('REAUTH');
      if(info.dd_pause) bits.push('DD pause');
      if(info.armed) bits.push('armed');
      const lk = ((d.locked_capital||{}).by_broker||{})[n] || {};
      if((lk.value||0) > 0.01) bits.push('locked '+money(lk.value));
      if(n==='E*TRADE'){
        if(info.sandbox_no_bp) bits.push('Sandbox/no BP');
        else if(info.environment) bits.push(String(info.environment));
        bits.push('stops N/A');
      }
      const card = document.createElement('div');
      card.className = 'card';
      card.innerHTML = '<div class="label">'+esc(n)+(bits.length?' · '+esc(bits.join(' · ')):'')+'</div><div class="value sm">'+
        money(b.equity)+' · cash '+money(b.cash)+
        ' · <span class="'+pnlClass(b.day_pnl)+'">'+money(b.day_pnl)+'</span></div>';
      bHost.appendChild(card);
    });

    const risk = document.getElementById('risk_bits');
    if(risk){
      const ph = d.protective_health || {};
      const heat = ((d.portfolio_heat||{}).combined) || {};
      const bits = [];
      bits.push('Stops missing: '+(ph.missing_count||0));
      if(ph.fractional_na_count) bits.push('frac N/A: '+ph.fractional_na_count);
      if(heat.open_risk_pct != null) bits.push('open risk '+Number(heat.open_risk_pct).toFixed(1)+'%');
      if(heat.session_risk_used_pct != null) bits.push('session '+Number(heat.session_risk_used_pct).toFixed(0)+'%');
      if(heat.dd_paused) bits.push('DD pause');
      const locked = d.locked_capital || {};
      if((locked.total||0) > 0.01) bits.push('locked '+money(locked.total));
      if(heat.peak_dd_worst_pct != null && heat.peak_dd_worst_pct < -0.001) {
        bits.push('peak DD '+(Number(heat.peak_dd_worst_pct)*100).toFixed(1)+'%');
      }
      if(d.halted) bits.push('HALTED');
      risk.textContent = bits.join(' · ');
    }
    const riskPanel = document.getElementById('risk_panel');
    if(riskPanel){
      const ph = d.protective_health || {};
      const heat = ((d.portfolio_heat||{}).combined) || {};
      const locked = d.locked_capital || {};
      const sg = d.shadow_guard || {};
      const fp = d.frac_policy || {};
      const et = d.etrade || {};
      const lines = [];
      lines.push('Open risk ≈ $'+Number(heat.open_risk_dollars||0).toFixed(2)+
        ' ('+Number(heat.open_risk_pct||0).toFixed(1)+'% eq) · session '+
        Number(heat.session_risk_used_pct||0).toFixed(0)+'%');
      if((locked.total||0) > 0.01){
        lines.push('Locked capital '+money(locked.total)+' excluded from sizing/deployable BP');
      }
      if(heat.peak_dd_worst_pct != null && heat.peak_dd_worst_pct < -0.001){
        lines.push('Peak drawdown from session high: '+(Number(heat.peak_dd_worst_pct)*100).toFixed(1)+'%');
      }
      lines.push('Stops missing '+(ph.missing_count||0)+
        (ph.fractional_na_count ? (' · fractional N/A '+ph.fractional_na_count) : '')+
        ' · Repair skips E*TRADE (stops N/A)');
      lines.push('Shadow: '+(sg.status||sg.tip||'—')+
        (sg.tighten ? (' · size×'+Number(sg.size_mult||1).toFixed(2)) : ''));
      lines.push('Frac policy: prefer whole='+(fp.prefer_whole_shares?'yes':'no')+
        ' · TTP-only frac='+(fp.allow_ttp_only?'yes':'no'));
      if(et.note) lines.push('E*TRADE: '+et.note+(et.sandbox_no_bp?' (sandbox BP stub)':''));
      lines.push('Mode '+(d.mode||'—')+(d.halted?' · HALTED':''));
      riskPanel.textContent = lines.join('\\n');
      riskPanel.style.whiteSpace = 'pre-wrap';
    }
    const wfPanel = document.getElementById('wf_panel');
    if(wfPanel){
      const wf = d.walk_forward || {};
      const j = wf.journal || {};
      const b = wf.bar || {};
      const jn = j.note || (j.oos_steps!=null ? ('Journal folds: '+j.oos_steps+' OOS · net '+Number(j.oos_net_sum||0).toFixed(2)) : 'Journal folds: —');
      const bn = b.note || (b.n_trades!=null ? ('Bar WF: '+b.n_trades+' trades · OOS '+Number(b.oos_net_sum||0).toFixed(2)) : 'Bar walk-forward: —');
      wfPanel.textContent = jn + '\\n' + bn;
      wfPanel.style.whiteSpace = 'pre-wrap';
    }
    const cHost = document.getElementById('clusters');
    if(cHost){
      const ch = (d.cluster_heat || []).filter(x => x && (x.count > 0 || x.full));
      if(!ch.length){
        cHost.innerHTML = '<div class="value sm" style="opacity:.7;font-size:0.9rem">No holdings in tracked clusters…</div>';
      } else {
        cHost.innerHTML = ch.map(x => {
          const mx = Math.max(1, Number(x.max)||2);
          const n = Math.min(mx, Number(x.count)||0);
          const pct = Math.round(100 * n / mx);
          const full = !!x.full || n >= mx;
          const held = (x.held || []).map(esc).join(', ') || '—';
          return '<div class="cluster-row">' +
            '<div class="cluster-top"><span>'+esc(x.name)+
            (full ? '<span class="badge-full">FULL</span>' : '')+
            '</span><span class="cluster-meta">'+n+'/'+mx+
            (full ? '' : ' · room')+'</span></div>' +
            '<div class="cluster-bar"><div class="cluster-fill '+(full?'full':'ok')+
            '" style="width:'+pct+'%"></div></div>' +
            '<div class="cluster-held">'+held+'</div></div>';
        }).join('');
      }
    }
    const haltBtn = document.getElementById('halt_btn');
    if(haltBtn && !haltBtn._bound){
      haltBtn._bound = true;
      haltBtn.onclick = async ()=>{
        if(!confirm('Panic Halt All brokers?')) return;
        try{
          const r = await fetch('/api/halt', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'});
          const j = await r.json();
          alert(j.ok ? 'Halted' : ('Halt failed: '+(j.error||r.status)));
          refresh();
        }catch(e){ alert('Halt failed: '+e); }
      };
    }

    const tb = document.getElementById('trades');
    tb.innerHTML = '';
    (d.recent_trades||[]).slice().reverse().forEach(t=>{
      const tr = document.createElement('tr');
      const st = String(t.status||'');
      tr.innerHTML = '<td>'+esc(String(t.timestamp||'').slice(11,19))+'</td><td>'+esc(t.broker||'')+
        '</td><td>'+esc(t.side||'')+'</td><td>'+esc(t.ticker||'')+
        '</td><td class="status">'+esc(st.slice(0,80))+(st.length>80?'…':'')+'</td>';
      tb.appendChild(tr);
    });
    document.getElementById('log').textContent = (d.recent_log||[]).slice(-40).join('\\n');
  }catch(e){
    document.getElementById('banner').textContent = 'Monitor offline or app not publishing yet';
  }
}
refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>
"""


def _err_text(exc) -> str:
    """Client-safe error text for unexpected exceptions (no paths / internals)."""
    return f"Internal error ({type(exc).__name__})"


class _Handler(BaseHTTPRequestHandler):
    # Slowloris / drip-feed defense: per-recv timeout + a hard wall-clock deadline per connection.
    timeout = 10
    _HARD_DEADLINE_SEC = 45
    server_version = "MarketAdvisor"
    sys_version = ""
    _CSP_JSON = "default-src 'none'; frame-ancestors 'none'"

    def setup(self):
        super().setup()
        self._cc_sent = False
        self._csp_sent = False
        self._deadline = threading.Timer(self._HARD_DEADLINE_SEC, self._kill_connection)
        self._deadline.daemon = True
        self._deadline.start()

    def _kill_connection(self):
        for fn in (lambda: self.connection.shutdown(socket.SHUT_RDWR), lambda: self.connection.close()):
            try:
                fn()
            except Exception:
                pass

    def finish(self):
        t = getattr(self, "_deadline", None)
        if t is not None:
            t.cancel()
        try:
            super().finish()
        except Exception:
            pass

    def send_response(self, code, message=None):
        self._cc_sent = False
        self._csp_sent = False
        super().send_response(code, message)

    def send_header(self, keyword, value):
        k = str(keyword).lower()
        if k == "cache-control":
            self._cc_sent = True
        elif k == "content-security-policy":
            self._csp_sent = True
        super().send_header(keyword, value)

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if not getattr(self, "_cc_sent", False):
            self.send_header("Cache-Control", "no-store")
        if not getattr(self, "_csp_sent", False):
            self.send_header("Content-Security-Policy", self._CSP_JSON)
        super().end_headers()

    def _cross_site_block(self):
        """(code, message) when a state-changing POST must be refused, else None.

        Browsers attach cached Basic-auth credentials to cross-site form POSTs, so a
        malicious page could otherwise arm / halt / approve. Requiring a JSON
        Content-Type forces a CORS preflight (which we never allow) and Origin /
        Sec-Fetch-Site must be same-origin when a browser sends them.
        """
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs and sfs not in ("same-origin", "none"):
            return 403, "Cross-site request blocked"
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            host = (self.headers.get("Host") or "").strip().lower()
            try:
                onet = urlparse(origin).netloc.strip().lower()
            except Exception:
                onet = ""
            if not onet or onet != host:
                return 403, "Cross-origin request blocked"
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            return 415, "Content-Type must be application/json"
        return None

    def log_message(self, fmt, *args):
        if self.path.startswith("/api") and "404" in str(args):
            return
        return

    def _drain_request_body(self):
        """Read a POST body before answering. Unread bytes reset the TLS socket on Windows."""
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return
        try:
            self.rfile.read(min(length, 65536))
        except Exception:
            pass

    def _unauthorized(self, locked=False):
        remaining = _auth_lockout_remaining(_client_ip(self)) if locked else 0
        if locked:
            msg = {
                "ok": False,
                "error": (
                    f"Too many failed logins — try again in {remaining}s"
                    if remaining > 0
                    else "Too many failed logins — try again later"
                ),
            }
            if remaining > 0:
                msg["lockout_seconds"] = remaining
        else:
            msg = {"ok": False, "error": "Unauthorized"}
        body = json.dumps(msg).encode("utf-8")
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="MarketAdvisor Monitor"')
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if locked and remaining > 0:
            self.send_header("Retry-After", str(remaining))
        self.end_headers()
        self.wfile.write(body)

    def _json_response(self, code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except (TypeError, ValueError):
            return None
        if length <= 0 or length > 65536:
            return None
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return None

    def do_GET(self):
        path = urlparse(self.path).path
        # Loopback-only liveness for desktop watchdog (no auth — never expose remotely).
        if path.startswith("/api/health"):
            ip = (_client_ip(self) or "").strip().lower()
            if ip not in ("127.0.0.1", "::1", "localhost"):
                self.send_response(403)
                self.end_headers()
                return
            self._json_response(200, {"ok": True, "tls": bool(_tls_enabled)})
            return
        # Public: cert fingerprint for companion TOFU / pin check (not a secret)
        if path.startswith("/api/tls"):
            self._json_response(200, {
                "tls": bool(_tls_enabled),
                "fingerprint": _cert_fingerprint,
                "algo": "sha256",
            })
            return

        if path.startswith("/api/agent/digest"):
            if not _check_agent_auth(self):
                self._unauthorized(locked=_auth_is_locked(_client_ip(self)))
                return
            try:
                import cursor_monitor as cm
                payload = cm.build_agent_digest(get_status())
            except Exception as e:
                payload = {"ok": False, "error": _err_text(e)}
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/api/agent/log"):
            if not _check_agent_auth(self):
                self._unauthorized(locked=_auth_is_locked(_client_ip(self)))
                return
            try:
                from urllib.parse import parse_qs
                qs = parse_qs(urlparse(self.path).query)
                limit = int((qs.get("limit") or ["25"])[0])
            except Exception:
                limit = 25
            limit = max(1, min(limit, 80))
            lines = list(get_status().get("recent_log") or [])[-limit:]
            body = json.dumps({"ok": True, "lines": lines}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/api/agent/snags"):
            if not _check_agent_auth(self):
                self._unauthorized(locked=_auth_is_locked(_client_ip(self)))
                return
            try:
                import desk_watchdog as dw
                payload = dw.scan_snags(get_status())
            except Exception as e:
                payload = {"ok": False, "error": _err_text(e), "snags": []}
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/api/agent/crash_log"):
            if not _check_agent_auth(self):
                self._unauthorized(locked=_auth_is_locked(_client_ip(self)))
                return
            try:
                from urllib.parse import parse_qs
                qs = parse_qs(urlparse(self.path).query)
                max_chars = int((qs.get("chars") or qs.get("max_chars") or ["12000"])[0])
                max_lines = int((qs.get("lines") or qs.get("max_lines") or ["120"])[0])
            except Exception:
                max_chars, max_lines = 12000, 120
            try:
                import crash_log as cl
                payload = cl.read_tail(max_chars=max_chars, max_lines=max_lines)
            except Exception as e:
                payload = {"ok": False, "error": _err_text(e), "text": ""}
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        ip = _client_ip(self)
        if _auth_is_locked(ip):
            self._unauthorized(locked=True)
            return
        if not _check_auth(self):
            self._unauthorized(locked=_auth_is_locked(ip))
            return
        if path in ("/", "/index.html"):
            nonce = secrets.token_urlsafe(16)
            body = HTML_PAGE.replace("<script>", f'<script nonce="{nonce}">', 1).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Security-Policy", (
                f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; "
                "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; "
                "frame-ancestors 'none'"
            ))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/api/status"):
            st = dict(get_status())
            warns = []
            if not is_lan_client(ip):
                warns.append(
                    "You are connected over the public internet. Prefer a VPN (e.g. Tailscale/"
                    "WireGuard) and set monitor_allowed_cidrs instead of router port-forwarding."
                )
            if _weak_password:
                warns.append("Monitor password is weak — set a 12+ character random password.")
            st["net_warning"] = " ".join(warns)
            if _companion_endpoints and _auth_user and _tls_enabled:
                st["companion_endpoints"] = _companion_endpoints
            body = json.dumps(st).encode("utf-8")
            # Only the companion opts in, so scripts that advertise gzip keep plain JSON.
            gz = (
                len(body) > 1024
                and (self.headers.get("X-MA-Accept") or "").lower() == "gzip"
            )
            if gz:
                body = gzip.compress(body, compresslevel=5)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            if gz:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        path = urlparse(self.path).path
        if path not in _CONTROL_POST_PATHS:
            self._drain_request_body()
            self.send_response(404)
            self.end_headers()
            return

        blocked = self._cross_site_block()
        if blocked is not None:
            self._drain_request_body()
            self._json_response(blocked[0], {"ok": False, "error": blocked[1]})
            return

        if not _controls_enabled:
            self._drain_request_body()
            self._json_response(403, {
                "ok": False,
                "error": "Remote controls are disabled. Enable Companion Controls in Settings.",
            })
            return

        ip = _client_ip(self)
        if _auth_is_locked(ip):
            self._drain_request_body()
            self._unauthorized(locked=True)
            return
        if not _require_auth_for_controls(self):
            self._drain_request_body()
            self._unauthorized(locked=_auth_is_locked(ip))
            return

        if path == "/api/halt":
            handler = _halt_handler
            if handler is None:
                self._json_response(503, {"ok": False, "error": "App halt handler not ready"})
                return
            try:
                result = handler()
            except Exception as e:
                self._json_response(500, {"ok": False, "error": _err_text(e)})
                return
            if not isinstance(result, dict):
                result = {"ok": bool(result)}
            code = 200 if result.get("ok") else 400
            self._json_response(code, result)
            return

        if path == "/api/eod/run":
            handler = _eod_handler
            if handler is None:
                self._json_response(503, {"ok": False, "error": "EOD handler not ready"})
                return
            try:
                result = handler()
            except Exception as e:
                self._json_response(500, {"ok": False, "error": _err_text(e)})
                return
            if not isinstance(result, dict):
                result = {"ok": bool(result)}
            code = 200 if result.get("ok") else 400
            self._json_response(code, result)
            return

        if path == "/api/advisor/approve":
            handler = _advisor_handler
            if handler is None:
                self._json_response(503, {"ok": False, "error": "Advisor handler not ready"})
                return
            data = self._read_json_body()
            if data is None:
                data = {}
            if not isinstance(data, dict):
                self._json_response(400, {"ok": False, "error": "Expected JSON body"})
                return
            proposal_id = str(data.get("id") or data.get("proposal_id") or "").strip()
            action = str(data.get("action") or "approve").lower().strip()
            if action not in ("approve", "reject", "reject_all"):
                self._json_response(400, {"ok": False, "error": "action must be approve, reject, or reject_all"})
                return
            if action == "reject" and not proposal_id:
                self._json_response(400, {"ok": False, "error": "id required for reject"})
                return
            try:
                result = handler(proposal_id, action)
            except Exception as e:
                self._json_response(500, {"ok": False, "error": _err_text(e)})
                return
            if not isinstance(result, dict):
                result = {"ok": bool(result)}
            code = 200 if result.get("ok") else 400
            self._json_response(code, result)
            return

        if path in ("/api/etrade/oauth/start", "/api/etrade/oauth/complete"):
            handler = _etrade_oauth_handler
            if handler is None:
                self._json_response(503, {"ok": False, "error": "E*TRADE OAuth handler not ready"})
                return
            data = self._read_json_body()
            if data is None:
                data = {}
            if not isinstance(data, dict):
                self._json_response(400, {"ok": False, "error": "Expected JSON body"})
                return
            action = "start" if path.endswith("/start") else "complete"
            verifier = str(data.get("verifier") or "").strip()
            try:
                result = handler(action, verifier)
            except Exception as e:
                self._json_response(500, {"ok": False, "error": _err_text(e)})
                return
            if not isinstance(result, dict):
                result = {"ok": bool(result)}
            code = 200 if result.get("ok") else 400
            self._json_response(code, result)
            return

        if path == "/api/robinhood/login/start":
            handler = _robinhood_login_handler
            if handler is None:
                self._json_response(503, {"ok": False, "error": "Robinhood login handler not ready"})
                return
            try:
                result = handler()
            except Exception as e:
                self._json_response(500, {"ok": False, "error": _err_text(e)})
                return
            if not isinstance(result, dict):
                result = {"ok": bool(result)}
            code = 200 if result.get("ok") else 400
            self._json_response(code, result)
            return

        data = self._read_json_body()
        if not isinstance(data, dict):
            self._json_response(400, {"ok": False, "error": "Expected JSON body"})
            return

        handler = _control_handler
        if handler is None:
            self._json_response(503, {"ok": False, "error": "App control handler not ready"})
            return

        # Batch: {"brokers": {"Robinhood": true, "Coinbase": false}}
        # Single: {"broker": "Robinhood", "armed"|"enabled": true}
        brokers_map = data.get("brokers")
        if isinstance(brokers_map, dict) and brokers_map:
            results = {}
            all_ok = True
            for name, want in brokers_map.items():
                broker = str(name).strip()
                if broker not in VALID_BROKERS:
                    results[broker] = {
                        "ok": False,
                        "error": f"broker must be one of: {', '.join(VALID_BROKERS)}",
                    }
                    all_ok = False
                    continue
                armed = bool(want)
                try:
                    result = handler(broker, armed)
                except Exception as e:
                    result = {"ok": False, "error": _err_text(e)}
                if not isinstance(result, dict):
                    result = {"ok": bool(result)}
                results[broker] = result
                if not result.get("ok"):
                    all_ok = False
            self._json_response(
                200 if all_ok else 400,
                {"ok": all_ok, "results": results},
            )
            return

        broker = str(data.get("broker", "")).strip()
        if broker not in VALID_BROKERS:
            self._json_response(400, {
                "ok": False,
                "error": f"broker must be one of: {', '.join(VALID_BROKERS)}",
            })
            return

        if "armed" in data:
            armed = bool(data.get("armed"))
        elif "enabled" in data:
            armed = bool(data.get("enabled"))
        else:
            self._json_response(
                400,
                {"ok": False, "error": "Missing boolean field 'armed' (or 'enabled')"},
            )
            return

        try:
            result = handler(broker, armed)
        except Exception as e:
            self._json_response(500, {"ok": False, "error": _err_text(e)})
            return

        if not isinstance(result, dict):
            result = {"ok": bool(result)}
        code = 200 if result.get("ok") else 400
        self._json_response(code, result)


class _MonitorServer(ThreadingHTTPServer):
    """Threaded HTTP(S) server hardened against connection-level abuse.

    * TLS handshake happens in the per-connection worker thread, with a timeout.
      (Wrapping the *listening* socket runs the handshake inside accept(), so one
      idle TCP connection froze every other client — including remote HALT.)
    * Global + per-IP concurrent connection caps (loopback exempt for the watchdog).
    * Windows: exclusive bind so another local process cannot share the port.
    """

    daemon_threads = True
    request_queue_size = 64
    allow_reuse_address = os.name != "nt"
    MAX_CONNS = 96
    MAX_PER_IP = 32
    HANDSHAKE_TIMEOUT = 10.0

    def __init__(self, *args, **kwargs):
        self.ssl_context = None
        self._conn_lock = threading.Lock()
        self._conn_total = 0
        self._conn_ip = {}
        super().__init__(*args, **kwargs)

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()

    def process_request(self, request, client_address):
        ip = client_address[0] if client_address else "?"
        loopback = ip in ("127.0.0.1", "::1")
        # Source allowlist: refuse BEFORE any TLS handshake work or thread is spent.
        if not loopback and _allowed_nets and not ip_allowed(ip):
            self.shutdown_request(request)
            return
        with self._conn_lock:
            over = (not loopback) and (
                self._conn_total >= self.MAX_CONNS or self._conn_ip.get(ip, 0) >= self.MAX_PER_IP
            )
            if not over:
                self._conn_total += 1
                self._conn_ip[ip] = self._conn_ip.get(ip, 0) + 1
        if over:
            self.shutdown_request(request)
            return
        threading.Thread(
            target=self._serve_one, args=(request, client_address, ip),
            name="MA-Monitor-conn", daemon=True,
        ).start()

    def _serve_one(self, request, client_address, ip):
        try:
            if self.ssl_context is not None:
                request.settimeout(self.HANDSHAKE_TIMEOUT)
                request = self.ssl_context.wrap_socket(request, server_side=True)
            self.finish_request(request, client_address)
        except Exception:
            pass
        finally:
            try:
                self.shutdown_request(request)
            except Exception:
                pass
            with self._conn_lock:
                self._conn_total = max(0, self._conn_total - 1)
                left = self._conn_ip.get(ip, 1) - 1
                if left <= 0:
                    self._conn_ip.pop(ip, None)
                else:
                    self._conn_ip[ip] = left

    def handle_error(self, request, client_address):
        # Resets / aborts from scanners are expected; don't spray tracebacks to stderr.
        return


def start_monitor(
    host="127.0.0.1",
    port=8791,
    username="",
    password="",
    controls_enabled=False,
    use_tls=False,
    cursor_agent_enabled=False,
    cursor_agent_token="",
    allowed_cidrs="",
):
    """Start the monitor HTTP(S) server in a daemon thread. Returns (ok, message).

    allowed_cidrs: optional source allowlist ('lan', CIDRs, or a list). Empty = unrestricted
    (the existing port-forwarded phone setup keeps working); set it to lock the monitor to
    LAN + a VPN range.
    """
    global _server, _thread, _auth_user, _auth_pass, _controls_enabled
    global _allowed_nets, _weak_password
    _allowed_nets = parse_allowlist(allowed_cidrs)
    configure_cursor_agent(cursor_agent_enabled, cursor_agent_token)
    global _auth_required, _tls_enabled, _cert_fingerprint
    # Stale bind: socket still set but serve thread died — clean up so restart works.
    if _server is not None and _thread is not None and not _thread.is_alive():
        stop_monitor()
    if _server is not None and is_running():
        scheme = "https" if _tls_enabled else "http"
        return True, f"Monitor already running on {scheme}://{host}:{port}"
    if _server is not None:
        stop_monitor()

    host = (host or "127.0.0.1").strip()
    remote_bind = host not in ("127.0.0.1", "localhost", "::1")
    _auth_user = (username or "").strip()
    _auth_pass = password or ""
    # Existing logins keep working; the monitor page just warns when the secret is weak.
    _weak_password = bool(_auth_user) and bool(password_problem(_auth_pass))
    _auth_required = bool(remote_bind) or bool(use_tls)
    if _auth_required and not _auth_user:
        return False, "Remote / HTTPS monitor requires User + Pass (refused to start open)"

    # Force TLS for anything reachable beyond loopback
    want_tls = bool(use_tls) or remote_bind
    _tls_enabled = False
    _cert_fingerprint = ""
    if want_tls:
        if monitor_tls is None:
            return False, "HTTPS requested but monitor_tls module missing"
        try:
            cert_file, key_file, fp = monitor_tls.ensure_tls_material()
            _cert_fingerprint = fp
        except Exception as e:
            return False, f"TLS cert setup failed: {e}"

    _controls_enabled = bool(controls_enabled) and bool(_auth_user)
    with _lock:
        _status["controls_enabled"] = _controls_enabled
        _status["tls"] = False
        _status["cert_fingerprint"] = _cert_fingerprint

    try:
        _server = _MonitorServer((host, int(port)), _Handler)
        _server.daemon_threads = True
        _server.timeout = 2.0
        if want_tls:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
            # Handshake runs per connection in a worker thread (see _MonitorServer).
            _server.ssl_context = ctx
            _tls_enabled = True
    except OSError as e:
        _server = None
        return False, f"Monitor bind failed: {e}"
    except Exception as e:
        try:
            if _server is not None:
                _server.server_close()
        except Exception:
            pass
        _server = None
        return False, f"Monitor TLS wrap failed: {e}"

    with _lock:
        _status["tls"] = _tls_enabled
        _status["cert_fingerprint"] = _cert_fingerprint

    def _run(httpd):
        global _server, _thread, _tls_enabled
        exit_why = "stopped"
        try:
            httpd.serve_forever(poll_interval=0.5)
        except Exception as e:
            exit_why = f"error: {e}"
        finally:
            # Only clear globals if we still own the active server (avoid killing a restart).
            try:
                httpd.server_close()
            except Exception:
                pass
            if _server is httpd:
                _server = None
                _thread = None
                _tls_enabled = False
            try:
                with _lock:
                    _status["monitor_exit"] = exit_why
                    _status["updated_at"] = datetime.now().isoformat(timespec="seconds")
            except Exception:
                pass

    bound = _server
    _thread = threading.Thread(
        target=_run, args=(bound,), name="MA-Monitor", daemon=True
    )
    _thread.start()
    scheme = "https" if _tls_enabled else "http"
    auth_note = " (Basic Auth on)" if _auth_user else ""
    ctrl_note = " · controls on" if _controls_enabled else ""
    tls_note = f" · pin {_cert_fingerprint[:17]}…" if _cert_fingerprint else ""
    return True, f"Monitor at {scheme}://{host}:{port}/{auth_note}{ctrl_note}{tls_note}"


def stop_monitor(timeout_sec: float = 5.0):
    """Shut down the monitor; hard-close if shutdown blocks past timeout_sec."""
    global _server, _thread, _tls_enabled
    srv = _server
    thr = _thread
    if srv is None:
        _thread = None
        _tls_enabled = False
        return
    done = threading.Event()

    def _shutdown():
        try:
            srv.shutdown()
        except Exception:
            pass
        try:
            srv.server_close()
        except Exception:
            pass
        done.set()

    t = threading.Thread(target=_shutdown, name="MA-Monitor-Stop", daemon=True)
    t.start()
    if not done.wait(timeout=float(timeout_sec)):
        try:
            srv.server_close()
        except Exception:
            pass
    if thr is not None and thr.is_alive():
        thr.join(timeout=1.0)
    if _server is srv:
        _server = None
        _thread = None
        _tls_enabled = False
