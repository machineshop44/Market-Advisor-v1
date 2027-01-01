"""
E*TRADE BaseBroker adapter — equities/ETFs only (CORE / Breakouts stocks & ETFs).

No crypto trading path: supports_crypto=False; buy/sell reject crypto tickers/asset types;
orders use equity XML via ETradeClient.preview/place_equity_order only.
(Andrew retail schedule lists crypto at 0.50% — unused by this autotrader.)

Live order placement is gated by credentials['live_trading_enabled'] (default False).
Sandbox environment may place against apisb sample responses for integration testing.
"""
from __future__ import annotations

import math
import time
import uuid
from decimal import Decimal, ROUND_DOWN

from broker import BaseBroker
from etrade_client import ETradeClient, ETradeAPIError, midnight_et_epoch

try:
    import keyring
except ImportError:  # pragma: no cover
    keyring = None

try:
    from broker import yf as _yf_lazy
except Exception:  # pragma: no cover
    _yf_lazy = None

KEYRING_SERVICE = "MarketAdvisor.ETrade"
FRACTIONAL_DECIMALS = 3
MIN_EQUITY_NOTIONAL = 5.0

# E*TRADE overnight (EXTO) is still ETF-only as of Dec 2026; stocks planned early 2027.
# Source: etrade.com ETF 24-hour list + Extended Hours Trading Agreement.
ETRADE_OVERNIGHT_ETFS = frozenset({
    "SPY", "QQQ", "DIA", "GLD", "USO", "TLT", "SLV", "UNG", "IWM", "SH",
    "AGG", "DOG", "EFA", "EWA", "EWJ", "IJH", "PSQ", "RWM", "VTI", "XLE",
    "XLF", "XLK",
})


def etrade_symbol(ticker) -> str:
    return str(ticker or "").replace("-USD", "").upper().strip()


def etrade_extended_disclosure_unsigned(err) -> bool:
    """E*TRADE place/preview error 30: Extended Hours Disclosure was not signed."""
    text = str(err or "")
    body = str(getattr(err, "body", "") or "")
    blob = f"{text} {body}".lower()
    if "extended hours disclosure" in blob or "extended-hours disclosure" in blob:
        return True
    if "[30]" in text or "<code>30</code>" in body.lower().replace(" ", ""):
        return "disclosure" in blob
    return False


def etrade_overnight_eligible(ticker) -> bool:
    return etrade_symbol(ticker) in ETRADE_OVERNIGHT_ETFS


def resolve_etrade_market_session(session_label, *, now_et=None, ticker="") -> tuple[str, str]:
    """
    Map the shared equity clock → E*TRADE marketSession.
    Returns (session, skip_reason). Empty skip_reason means placeable.

    REGULAR → REGULAR
    EXTENDED → EXTENDED (pre/post)
    OVERNIGHT → EXTO from 20:00–04:00 ET; EXTENDED from 04:00–07:00 (ET pre-market)
    WEEKEND / HOLIDAY / CLOSED → blocked
    EXTO also requires the overnight ETF allow-list when ticker is set.
    """
    label = str(session_label or "").upper().strip()
    if label == "REGULAR":
        return "REGULAR", ""
    if label == "EXTENDED":
        return "EXTENDED", ""
    if label in ("WEEKEND", "HOLIDAY", "CLOSED"):
        return "", f"Skipped: E*TRADE equities idle in {label or '?'}"
    if label == "OVERNIGHT":
        hour = None
        if now_et is not None:
            try:
                hour = float(getattr(now_et, "hour", 0)) + float(getattr(now_et, "minute", 0)) / 60.0
            except Exception:
                hour = None
        # Shared clock calls 04:00–07:00 OVERNIGHT (RH all-day); E*TRADE pre-market is EXTENDED.
        if hour is not None and 4.0 <= hour < 7.0:
            return "EXTENDED", ""
        if ticker and not etrade_overnight_eligible(ticker):
            return (
                "",
                f"Skipped: {etrade_symbol(ticker)} not on E*TRADE overnight ETF list "
                f"(EXTO ETF-only until stocks open)",
            )
        return "EXTO", ""
    if not label:
        return "", "Skipped: E*TRADE equity session unknown"
    return "", f"Skipped: E*TRADE equities idle in {label}"


def _keyring_set(name, value):
    if keyring is None or not name:
        return False
    try:
        if value:
            keyring.set_password(KEYRING_SERVICE, name, str(value))
        else:
            try:
                keyring.delete_password(KEYRING_SERVICE, name)
            except Exception:
                pass
        return True
    except Exception:
        return False


def _keyring_get(name):
    if keyring is None or not name:
        return ""
    try:
        return keyring.get_password(KEYRING_SERVICE, name) or ""
    except Exception:
        return ""


def store_etrade_secret(kind, environment, value):
    """kind: consumer_secret | access_token | access_token_secret | request_token | request_token_secret"""
    return _keyring_set(f"{environment}:{kind}", value)


def load_etrade_secret(kind, environment):
    return _keyring_get(f"{environment}:{kind}")


def clear_pending_oauth(environment):
    """Drop mid-flow OAuth request token pair (Authorize → Complete)."""
    for kind in ("request_token", "request_token_secret"):
        _keyring_set(f"{environment}:{kind}", "")


def clear_etrade_secrets(environment):
    for kind in (
        "consumer_secret",
        "access_token",
        "access_token_secret",
        "request_token",
        "request_token_secret",
    ):
        _keyring_set(f"{environment}:{kind}", "")


_MISSING_REQUEST_TOKEN_MSG = (
    "OAuth request token missing or expired. "
    "Click Authorize in Browser again, then paste the NEW verification code "
    "(do not reuse an old code; keep the same Environment)."
)


def round_fractional_qty(qty):
    """E*TRADE fractional equities: up to 3 decimal places, round down."""
    d = Decimal(str(qty)).quantize(Decimal("0.001"), rounding=ROUND_DOWN)
    return float(d)


def qty_for_notional(dollars, price, allow_fractional=True):
    dollars = float(dollars)
    price = float(price)
    if price <= 0 or dollars <= 0:
        return 0.0
    raw = dollars / price
    if allow_fractional:
        return round_fractional_qty(raw)
    return float(math.floor(raw))


def etrade_price_str(price) -> str:
    """Equity tick: $0.01 at/above $1, $0.0001 below (sub-penny rejects otherwise)."""
    p = Decimal(str(float(price)))
    step = Decimal("0.01") if p >= 1 else Decimal("0.0001")
    return str(p.quantize(step, rounding=ROUND_DOWN))


def build_equity_order_xml(
    *,
    client_order_id,
    symbol,
    order_action,
    quantity,
    price_type="MARKET",
    limit_price=None,
    order_term="GOOD_FOR_DAY",
    market_session="REGULAR",
    preview_id=None,
    stop_price=None,
    quantity_type="QUANTITY",
):
    """Build PreviewOrderRequest / PlaceOrderRequest XML body."""
    symbol = str(symbol).upper().replace("-USD", "")
    qty = f"{float(quantity):.3f}".rstrip("0").rstrip(".") if float(quantity) % 1 else str(int(float(quantity)))
    limit_xml = f"<limitPrice>{float(limit_price):.2f}</limitPrice>" if limit_price is not None else "<limitPrice></limitPrice>"
    stop_xml = (
        f"<stopPrice>{etrade_price_str(stop_price)}</stopPrice>"
        if stop_price is not None else "<stopPrice></stopPrice>"
    )
    preview_xml = ""
    if preview_id is not None:
        preview_xml = f"<PreviewIds><previewId>{int(preview_id)}</previewId></PreviewIds>"
    root = "PlaceOrderRequest" if preview_id is not None else "PreviewOrderRequest"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<{root}>"
        "<orderType>EQ</orderType>"
        f"<clientOrderId>{client_order_id}</clientOrderId>"
        f"{preview_xml}"
        "<Order>"
        "<allOrNone>false</allOrNone>"
        f"<priceType>{price_type}</priceType>"
        f"<orderTerm>{order_term}</orderTerm>"
        f"<marketSession>{market_session}</marketSession>"
        f"{stop_xml}"
        f"{limit_xml}"
        "<Instrument>"
        "<Product>"
        "<securityType>EQ</securityType>"
        f"<symbol>{symbol}</symbol>"
        "</Product>"
        f"<orderAction>{order_action}</orderAction>"
        f"<quantityType>{quantity_type}</quantityType>"
        f"<quantity>{qty}</quantity>"
        "</Instrument>"
        "</Order>"
        f"</{root}>"
    )


def _is_ira_account(acc: dict) -> bool:
    blob = " ".join(
        str(acc.get(k) or "")
        for k in ("accountType", "accountMode", "accountDesc", "accountName", "institutionType")
    ).upper()
    return any(x in blob for x in ("IRA", "ROTH", "SEP", "SIMPLE_IRA", "BENF"))


def label_account(acc: dict) -> str:
    name = acc.get("accountName") or acc.get("accountDesc") or acc.get("accountId") or "Account"
    aid = acc.get("accountId") or ""
    kind = "IRA/Retirement" if _is_ira_account(acc) else "Brokerage"
    mode = acc.get("accountMode") or ""
    bits = [str(name), kind]
    if aid:
        bits.append(f"#{aid}")
    if mode:
        bits.append(str(mode))
    return " · ".join(bits)


def prefer_taxable_account(accounts):
    if not accounts:
        return None
    taxable = [a for a in accounts if not _is_ira_account(a)]
    pool = taxable or accounts
    return pool[0]


STALE_ACCOUNT_NOTE = "saved account not on this login — pick account"


def _is_invalid_account_error(err) -> bool:
    text = str(err or "")
    low = text.lower()
    return "7001" in text or "invalid account" in low


def account_id_keys(accounts) -> list[str]:
    """Ordered unique accountIdKey values from a list_accounts() payload."""
    out: list[str] = []
    seen: set[str] = set()
    for acc in accounts or []:
        if not isinstance(acc, dict):
            continue
        key = str(acc.get("accountIdKey") or "").strip()
        if key and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def resolve_account_id_key(accounts, selected=None) -> tuple[str, bool, str]:
    """Pick a key that is actually on this login.

    Returns (key, discarded_stale, note). A saved key missing from
    list_accounts() is cleared; fallback is prefer_taxable_account().
    Never returns a key that is not in the returned set.
    """
    members = set(account_id_keys(accounts))
    selected = str(selected or "").strip()
    if selected and selected in members:
        return selected, False, ""
    pref = prefer_taxable_account(accounts)
    fallback = str((pref or {}).get("accountIdKey") or "").strip()
    discarded = bool(selected)
    if not fallback or fallback not in members:
        note = STALE_ACCOUNT_NOTE if discarded else "No brokerage account found on this E*TRADE login"
        return "", discarded, note
    if discarded:
        return fallback, True, STALE_ACCOUNT_NOTE
    return fallback, False, ""


def combo_account_rows(choices, saved="") -> tuple[list[tuple[str, str]], int, bool]:
    """Account picker rows. Do not keep a dangling Saved·key after a live list loads.

    choices: (accountIdKey, label, is_ira).
    Returns (rows of (label, key), selected index, dropped_stale_saved).
    """
    saved = str(saved or "").strip()
    rows: list[tuple[str, str]] = []
    live: set[str] = set()
    for key, label, _is_ira in choices or []:
        k = str(key or "").strip()
        rows.append((str(label or k or "Account"), k))
        if k:
            live.add(k)
    dropped = False
    if not rows and saved:
        rows.append((f"Saved · {saved}", saved))
    elif rows and saved and saved not in live:
        dropped = True
        saved = ""
    sel = 0
    if saved:
        for i, (_label, k) in enumerate(rows):
            if k == saved:
                sel = i
                break
    return rows, sel, dropped


class ETradeAdapter(BaseBroker):
    """Equities/ETFs via E*TRADE Developer Platform."""

    def __init__(self):
        super().__init__()
        self.broker_id = "ETRADE"
        self.supports_equities = True
        self.supports_crypto = False
        # The API can't sell <1 share, so fractional buys leave unsellable dust (PLUG 0.001).
        self.supports_fractional_equities = False
        # EXTENDED + EXTO (overnight ETF list). See resolve_etrade_market_session.
        self.supports_extended_hours = True
        # Set when the API returns error 30 (Extended Hours Disclosure not signed).
        # Cleared on the next successful login so a newly signed agreement is picked up.
        self._ext_disclosure_unsigned = False
        self._ext_disclosure_logged = False
        self.supports_options = False
        # GTC sell-stop on whole shares; fractional remainder stays on software TTP.
        self.supports_protective_stops = True
        self.requires_daily_reauth = True
        self.min_equity_notional = MIN_EQUITY_NOTIONAL
        self.client = None
        self.environment = "sandbox"
        self.account_id_key = None
        self.accounts = []
        self.account_discarded_stale = False
        self.account_pick_note = ""
        self.token_expires_at = None
        self.live_trading_enabled = False
        self.consumer_key = ""
        self._last_order_meta = {}
        self._quote_cache = {}  # symbol -> (ts, price)
        # Survives dialog close + login() recreating ETradeClient between Authorize and Complete.
        self._pending_request_token = None
        self._pending_request_token_secret = None

    def _save_pending_oauth(self, env, token, token_secret):
        self._pending_request_token = token
        self._pending_request_token_secret = token_secret
        store_etrade_secret("request_token", env, token or "")
        store_etrade_secret("request_token_secret", env, token_secret or "")

    def _clear_pending_oauth(self, env=None):
        self._pending_request_token = None
        self._pending_request_token_secret = None
        clear_pending_oauth(env or self.environment)

    def _resolve_pending_oauth(self, env, credentials=None):
        """Request token pair from in-memory client/adapter, then Credential Manager."""
        credentials = credentials or {}
        client = self.client
        token = (
            (client.request_token if client else None)
            or self._pending_request_token
            or credentials.get("request_token")
            or load_etrade_secret("request_token", env)
            or ""
        )
        secret = (
            (client.request_token_secret if client else None)
            or self._pending_request_token_secret
            or credentials.get("request_token_secret")
            or load_etrade_secret("request_token_secret", env)
            or ""
        )
        return (str(token).strip() or None), (str(secret).strip() or None)

    # --------------------------------------------------------------- auth
    def login(self, credentials):
        """
        credentials keys:
          environment, consumer_key, consumer_secret,
          verifier (complete OAuth), access_token/secret (restore),
          account_id_key, live_trading_enabled,
          start_oauth (bool) — only fetch request token + auth URL
        """
        # Stay disconnected until a full login succeeds (OAuth URL step is not a session).
        self.is_connected = False
        try:
            env = "live" if str(credentials.get("environment", "sandbox")).lower() == "live" else "sandbox"
            # Capture pending OAuth before env/client swap (Authorize → Complete).
            prior_rt, prior_rts = self._resolve_pending_oauth(self.environment, credentials)
            if env != self.environment:
                # Env switch invalidates the in-flight authorize session for the old env.
                self._clear_pending_oauth(self.environment)
                prior_rt, prior_rts = self._resolve_pending_oauth(env, credentials)
            self.environment = env
            self.live_trading_enabled = bool(credentials.get("live_trading_enabled", False))
            key = (credentials.get("consumer_key") or "").strip()
            secret = (credentials.get("consumer_secret") or "").strip()
            if not secret:
                secret = load_etrade_secret("consumer_secret", env)
            if not key or not secret:
                return False, "Missing E*TRADE consumer key/secret"

            self.consumer_key = key
            store_etrade_secret("consumer_secret", env, secret)
            # Always rebuild client (fresh signing material) but restore pending request tokens.
            self.client = ETradeClient(key, secret, environment=env)
            if prior_rt and prior_rts and not credentials.get("start_oauth"):
                self.client.request_token = prior_rt
                self.client.request_token_secret = prior_rts

            if credentials.get("start_oauth"):
                token, req_secret = self.client.get_request_token()
                self._save_pending_oauth(env, token, req_secret)
                url = self.client.authorization_url(token)
                return True, f"AUTH_URL::{url}"

            verifier = (credentials.get("verifier") or "").strip()
            if verifier:
                rt, rts = self._resolve_pending_oauth(env, credentials)
                if not rt or not rts:
                    return False, _MISSING_REQUEST_TOKEN_MSG
                try:
                    self.client.get_access_token(verifier, request_token=rt, request_token_secret=rts)
                except ETradeAPIError as e:
                    if "Missing request token" in str(e):
                        return False, _MISSING_REQUEST_TOKEN_MSG
                    raise
                self._clear_pending_oauth(env)
                store_etrade_secret("access_token", env, self.client.access_token)
                store_etrade_secret("access_token_secret", env, self.client.access_token_secret)
                self.token_expires_at = midnight_et_epoch()
            else:
                at = credentials.get("access_token") or load_etrade_secret("access_token", env)
                ats = credentials.get("access_token_secret") or load_etrade_secret("access_token_secret", env)
                if not at or not ats:
                    return False, "No access token — authorize in browser and enter verification code"
                self.client.set_access_token(at, ats)
                # Probe / renew
                try:
                    self.accounts = self.client.list_accounts()
                except ETradeAPIError as e:
                    if e.status_code in (401, 403) or "inactive" in str(e).lower():
                        try:
                            self.client.renew_access_token()
                            store_etrade_secret("access_token", env, self.client.access_token)
                            store_etrade_secret("access_token_secret", env, self.client.access_token_secret)
                            self.accounts = self.client.list_accounts()
                        except Exception as renew_err:
                            return False, f"Reauthorization required ({renew_err})"
                    else:
                        return False, str(e)
                self.token_expires_at = float(credentials.get("token_expires_at") or midnight_et_epoch())

            if not self.accounts:
                self.accounts = self.client.list_accounts()

            key, discarded, note = resolve_account_id_key(
                self.accounts, credentials.get("account_id_key"),
            )
            self.account_discarded_stale = bool(discarded)
            self.account_pick_note = note if discarded else ""
            if not key:
                self.account_id_key = None
                return False, note or "No brokerage account found on this E*TRADE login"
            self.account_id_key = key

            # Probe only a key that list_accounts() just returned.
            self.client.get_balance(self.account_id_key)
            self.is_connected = True
            self._ext_disclosure_unsigned = False
            self._ext_disclosure_logged = False
            store_etrade_secret("access_token", env, self.client.access_token)
            store_etrade_secret("access_token_secret", env, self.client.access_token_secret)
            return True, "Success"
        except Exception as e:
            self.is_connected = False
            return False, str(e)

    def logout(self):
        try:
            if self.client:
                self.client.revoke_access_token()
        except Exception:
            pass
        self._clear_pending_oauth(self.environment)
        clear_etrade_secrets(self.environment)
        self.client = None
        self.is_connected = False
        self.account_id_key = None
        self.accounts = []
        self._ext_disclosure_unsigned = False
        self._ext_disclosure_logged = False

    def ensure_session(self):
        """
        Keep the OAuth session alive.

        Same calendar day: ``renew_access_token`` reactivates idle tokens (~2h).
        After midnight ET the access token is dead — renew cannot extend it;
        full browser OAuth + verifier is required.
        """
        if not self.client or not self.client.access_token:
            return False, "Not connected"
        env = self.environment

        def _probe_balance():
            ready, note = self._ensure_member_account()
            if not ready:
                raise ETradeAPIError(note or STALE_ACCOUNT_NOTE)
            self.client.get_balance(self.account_id_key)

        def _renew_and_probe():
            self.client.renew_access_token()
            store_etrade_secret("access_token", env, self.client.access_token)
            store_etrade_secret("access_token_secret", env, self.client.access_token_secret)
            self.token_expires_at = midnight_et_epoch()
            _probe_balance()
            return True, "renewed"

        expired = bool(self.token_expires_at and time.time() > float(self.token_expires_at))
        if expired:
            try:
                return _renew_and_probe()
            except Exception:
                self.is_connected = False
                return False, "Access token expired at midnight ET — reauthorize"
        try:
            _probe_balance()
            return True, "ok"
        except ETradeAPIError as probe_err:
            if _is_invalid_account_error(probe_err):
                self.is_connected = True
                return False, STALE_ACCOUNT_NOTE
            try:
                return _renew_and_probe()
            except ETradeAPIError as e:
                code = getattr(e, "status_code", None)
                if code is not None and code not in (401, 403):
                    # 10/14 16:29: fresh token + /balance 404 twice → false REAUTH + disarm;
                    # session was fine at 16:36. Only 401/403 mean the token is dead.
                    return False, f"E*TRADE API error ({code}) — session kept, will retry"
                self.is_connected = False
                return False, f"Reauthorization required ({e})"
            except Exception as e:
                self.is_connected = False
                return False, f"Reauthorization required ({e})"

    def _ensure_member_account(self) -> tuple[bool, str]:
        """True when account_id_key is on the current login. Never invents a stale key.

        Membership unknown (no cached list and no list_accounts) stays allowed so
        session probes can still run. A known list that excludes the key is rebound
        to prefer_taxable_account() before any balance call.
        """
        key = str(self.account_id_key or "").strip()
        members = set(account_id_keys(getattr(self, "accounts", None)))
        if key and members and key in members:
            return True, ""
        client = self.client
        if client is None or not hasattr(client, "list_accounts"):
            if members and key not in members:
                self.account_id_key = None
                self.account_discarded_stale = True
                self.account_pick_note = STALE_ACCOUNT_NOTE
                return False, STALE_ACCOUNT_NOTE
            return True, ""
        try:
            listed = client.list_accounts() or []
        except Exception as e:
            if members and key not in members:
                self.account_id_key = None
            self.account_discarded_stale = True
            self.account_pick_note = STALE_ACCOUNT_NOTE
            return False, f"{STALE_ACCOUNT_NOTE} ({e})"
        self.accounts = listed
        new_key, discarded, note = resolve_account_id_key(listed, key)
        if discarded:
            self.account_discarded_stale = True
            self.account_pick_note = note or STALE_ACCOUNT_NOTE
        if not new_key:
            self.account_id_key = None
            return False, note or STALE_ACCOUNT_NOTE
        self.account_id_key = new_key
        return True, note

    def list_account_choices(self):
        return [(a.get("accountIdKey"), label_account(a), _is_ira_account(a)) for a in (self.accounts or [])]

    # ----------------------------------------------------------- account
    def get_account_balances(self):
        if not self.is_connected or not self.client or not self.account_id_key:
            return 0.0, 0.0
        ok, msg = self.ensure_session()
        if not ok:
            raise ETradeAPIError(msg or "E*TRADE session expired")
        try:
            data = self.client.get_balance(self.account_id_key)
            return parse_etrade_balances(data)
        except Exception:
            # Propagate so GUI keeps last-good equity (do not invent $0).
            raise

    def get_current_holdings(self):
        """Return list of holding dicts (same shape as Robinhood/Coinbase adapters)."""
        if not self.is_connected or not self.client or not self.account_id_key:
            return []
        try:
            data = self.client.get_portfolio(self.account_id_key)
            return normalize_etrade_holdings(data)
        except Exception as e:
            # Do not pretend flat — empty list looks like a wipe to day-loss / EOD paths
            raise RuntimeError(f"E*TRADE holdings unavailable: {e}") from e

    def prefetch_quotes(self, tickers):
        """Batch quote fetch — one API round-trip for many symbols."""
        syms = []
        for t in tickers or []:
            clean = str(t).upper().replace("-USD", "")
            if clean and clean not in syms:
                syms.append(clean)
        if not syms or not self.is_connected or not self.client:
            return
        try:
            data = self.client.get_quotes(syms[:25])
            now = time.time()
            for sym in syms:
                px = parse_etrade_quote_price(data, sym)
                if px > 0:
                    self._quote_cache[sym] = (now, float(px))
        except Exception:
            pass

    def _cached_quote(self, ticker, max_age_sec=30.0):
        clean = str(ticker).upper().replace("-USD", "")
        row = self._quote_cache.get(clean)
        if row and (time.time() - float(row[0])) <= float(max_age_sec):
            return float(row[1])
        return 0.0

    def get_live_price(self, ticker, allow_yahoo_fallback=True, *, is_crypto=False):
        # is_crypto ignored — E*TRADE is equities-only
        clean = str(ticker).upper().replace("-USD", "")
        cached = self._cached_quote(clean)
        if cached > 0:
            return cached
        if self.is_connected and self.client:
            try:
                data = self.client.get_quotes(clean)
                px = parse_etrade_quote_price(data, clean)
                if px > 0:
                    self._quote_cache[clean] = (time.time(), float(px))
                    return px
            except Exception:
                pass
        if allow_yahoo_fallback:
            try:
                import yfinance as yf
                t = yf.Ticker(clean)
                px = t.fast_info.last_price if hasattr(t, "fast_info") else None
                if px and float(px) > 0:
                    return float(px)
                hist = t.history(period="1d")
                if hist is not None and len(hist):
                    return float(hist["Close"].iloc[-1])
            except Exception:
                pass
        return 0.0

    def get_bid_ask(self, ticker, asset_type=""):
        if not (self.is_connected and self.client):
            return None
        clean = str(ticker).upper().replace("-USD", "")
        try:
            return parse_etrade_bid_ask(self.client.get_quotes(clean), clean)
        except Exception:
            return None

    # ------------------------------------------------------------- orders
    def _orders_allowed(self):
        if self.environment == "sandbox":
            return True, ""
        if self.live_trading_enabled:
            return True, ""
        return False, (
            "E*TRADE live trading is disabled. Arm Auto-Trader on a live E*TRADE "
            "session (or enable Live orders in Settings)."
        )

    def _reject_crypto(self, ticker, asset_type):
        at = str(asset_type or "").upper()
        if "CRYPTO" in at:
            return True
        # Known crypto tickers should never route here from scheduler, but belt+suspenders
        from scoring import CRYPTO_TICKERS
        clean = str(ticker).upper().replace("-USD", "")
        return clean in CRYPTO_TICKERS

    def _resolve_order_session(self, session_label, use_ext_hours, market_hours, ticker=""):
        """
        Pick marketSession for this place. Extended/overnight need the shared
        clock label; legacy callers that only set use_ext still map to EXTENDED.
        """
        if not self.supports_extended_hours:
            mh = str(market_hours or "").strip().lower()
            if mh and mh not in ("regular_hours", "regular", ""):
                return (
                    "",
                    f"Skipped: E*TRADE REGULAR-only (clock {market_hours}; "
                    f"avoids Extended hours / market hours mismatch)",
                )
            if bool(use_ext_hours):
                return (
                    "",
                    "Skipped: E*TRADE REGULAR-only (extended flag set; "
                    "avoids Extended hours / market hours mismatch)",
                )
            label = str(session_label or "").upper()
            if label and label != "REGULAR":
                return (
                    "",
                    f"Skipped: E*TRADE equities idle in {label} "
                    f"(API REGULAR-only; avoids hours mismatch)",
                )
            return "REGULAR", ""

        label = str(session_label or "").upper().strip()
        now_et = None
        try:
            from datetime import datetime
            try:
                from zoneinfo import ZoneInfo
                now_et = datetime.now(ZoneInfo("America/New_York"))
            except Exception as e:
                import logging
                logging.getLogger(__name__).warning(
                    "[etrade_broker] ZoneInfo('America/New_York') failed (%s) — falling back to local system clock (install tzdata)",
                    e,
                )
                now_et = datetime.now()
        except Exception:
            now_et = None

        if label:
            sess, why = resolve_etrade_market_session(label, now_et=now_et, ticker=ticker)
        else:
            # No label — fall back to flags from the caller.
            mh = str(market_hours or "").strip().lower()
            if mh in ("all_day_hours", "overnight", "exto"):
                sess, why = resolve_etrade_market_session("OVERNIGHT", now_et=now_et, ticker=ticker)
            elif bool(use_ext_hours) or mh in ("extended_hours", "extended"):
                sess, why = "EXTENDED", ""
            else:
                sess, why = "REGULAR", ""
        return self._defer_unsigned_extended(sess, why)

    def _defer_unsigned_extended(self, sess, why):
        """After error 30, EXTENDED/EXTO orders wait for REGULAR instead of retrying."""
        if why or not sess:
            return sess, why
        if str(sess).upper() in ("EXTENDED", "EXTO") and getattr(self, "_ext_disclosure_unsigned", False):
            return (
                "",
                "Skipped: E*TRADE extended-hours disclosure unsigned (error 30) — "
                "defer until REGULAR; sign the Extended Hours agreement to trade pre/post",
            )
        return sess, why

    def note_extended_disclosure_unsigned(self, err) -> bool:
        """Latch error 30. Returns True the first time so the caller can log one line."""
        if not etrade_extended_disclosure_unsigned(err):
            return False
        self._ext_disclosure_unsigned = True
        first = not bool(getattr(self, "_ext_disclosure_logged", False))
        self._ext_disclosure_logged = True
        return first

    def place_buy_order(self, ticker, asset_type, price, trade_dollars, offset_pct, use_ext_hours,
                        market_hours="regular_hours", allow_fractional=True, session_label=None):
        if self._reject_crypto(ticker, asset_type):
            return "E*TRADE does not support crypto via API", 0.0, None
        _skip = self._entry_safety_skip(
            is_crypto=False, use_ext_hours=use_ext_hours,
            market_hours=market_hours, session_label=session_label,
        )
        if _skip:
            return f"Skipped: {_skip}", 0.0, None
        ok, reason = self._orders_allowed()
        if not ok:
            return reason, 0.0, None
        if not self.is_connected or not self.client or not self.account_id_key:
            return "E*TRADE not connected", 0.0, None
        market_session, sess_why = self._resolve_order_session(
            session_label, use_ext_hours, market_hours, ticker=ticker,
        )
        if not market_session:
            return sess_why or "Skipped: E*TRADE session blocked", 0.0, None

        price = float(price or 0) or self.get_live_price(ticker)
        dollars = float(trade_dollars or 0)
        if price <= 0 or dollars <= 0:
            return "Invalid price/size", 0.0, None
        if dollars + 1e-9 < self.min_equity_notional:
            return f"Below E*TRADE ${self.min_equity_notional:.0f} minimum", 0.0, None

        frac = bool(allow_fractional and self.supports_fractional_equities)
        qty = qty_for_notional(dollars, price, allow_fractional=frac)
        if qty <= 0:
            if price > dollars + 1e-9:
                return (
                    f"Cannot afford 1 share @ ${price:.2f} (sized ${dollars:.2f})",
                    0.0,
                    None,
                )
            return "Quantity rounds to zero", 0.0, None
        if qty < 1.0 and not frac:
            return "Fractional shares required for this size", 0.0, None

        # API rejects fractional equity qty; never send MARKET into EXTENDED/EXTO.
        if qty < 1.0:
            if market_session != "REGULAR":
                return (
                    f"Skipped: E*TRADE fractional buys need REGULAR (session {market_session})",
                    0.0,
                    None,
                )
            price_type = "MARKET"
            limit_price = None
        else:
            off = float(offset_pct or 0)
            if market_session in ("EXTENDED", "EXTO"):
                # Extended Hours Agreement: limit + day only.
                price_type = "LIMIT"
                if off <= 0:
                    off = 0.001
                limit_price = round(price * (1.0 + off), 2)
            elif off > 0:
                price_type = "LIMIT"
                limit_price = round(price * (1.0 + off), 2)
            else:
                price_type = "MARKET"
                limit_price = None

        client_order_id = uuid.uuid4().hex[:18]
        try:
            preview_xml = build_equity_order_xml(
                client_order_id=client_order_id,
                symbol=ticker,
                order_action="BUY",
                quantity=qty,
                price_type=price_type,
                limit_price=limit_price,
                market_session=market_session,
            )
            preview = self.client.preview_equity_order(self.account_id_key, preview_xml)
            preview_id = _extract_preview_id(preview)
            if preview_id is None:
                if self.note_extended_disclosure_unsigned(preview) or (
                    getattr(self, "_ext_disclosure_unsigned", False)
                    and etrade_extended_disclosure_unsigned(preview)
                ):
                    return (
                        "Skipped: E*TRADE extended-hours disclosure unsigned (error 30) — "
                        "defer until REGULAR; sign the Extended Hours agreement to trade pre/post",
                        0.0,
                        None,
                    )
                return f"Preview failed: {preview}", 0.0, None
            place_xml = build_equity_order_xml(
                client_order_id=client_order_id,
                symbol=ticker,
                order_action="BUY",
                quantity=qty,
                price_type=price_type,
                limit_price=limit_price,
                market_session=market_session,
                preview_id=preview_id,
            )
            placed = self.client.place_equity_order(self.account_id_key, place_xml)
            order_id = _extract_order_id(placed)
            spent = round(qty * price, 4)
            self._last_order_meta[str(order_id)] = {"side": "BUY", "qty": qty, "symbol": str(ticker).upper()}
            sym = str(ticker).upper()
            # Confirm briefly so "submitted" ≠ treated as filled (LIMIT often rests).
            # MARKET gets a slightly longer window; LIMIT cancels on timeout (RH parity)
            # so resting buys do not lock buying power overnight.
            # Align closer to RH confirm windows; LIMIT still cancels on timeout.
            confirm_sec = 20 if str(price_type).upper() == "MARKET" else 25
            filled, state = False, "unknown"
            if order_id:
                try:
                    filled, state = self.confirm_order(order_id, timeout_sec=confirm_sec)
                except Exception as e:
                    filled, state = False, str(e)[:80]
            if filled:
                return (
                    f"E*TRADE Buy Filled ({price_type} {qty} {sym})",
                    spent,
                    order_id,
                )
            if order_id and str(price_type).upper() == "LIMIT":
                cancel_ok, cancel_st = False, "no_id"
                try:
                    cancel_ok, cancel_st = self.cancel_order(order_id)
                except Exception as e:
                    cancel_ok, cancel_st = False, str(e)[:80]
                if cancel_ok:
                    return (
                        f"Skipped: Limit unfilled ({state}) — cancelled",
                        0.0,
                        order_id,
                    )
                # E*TRADE often 400s cancel while still PENDING — leave as working,
                # do not look like a hard fail (BP stays reserved via working_orders).
                return (
                    f"E*TRADE Buy submitted pending fill "
                    f"({price_type} {qty} {sym}; {state}; left working)",
                    0.0,
                    order_id,
                )
            # MARKET not confirmed — do not book spent/BP as filled (working-order honesty).
            return (
                f"E*TRADE Buy submitted pending fill "
                f"({price_type} {qty} {sym}; {state})",
                0.0,
                order_id,
            )
        except Exception as e:
            if self.note_extended_disclosure_unsigned(e):
                return (
                    "Skipped: E*TRADE extended-hours disclosure unsigned (error 30) — "
                    "defer until REGULAR; sign the Extended Hours agreement to trade pre/post",
                    0.0,
                    None,
                )
            if getattr(self, "_ext_disclosure_unsigned", False) and etrade_extended_disclosure_unsigned(e):
                return (
                    "Skipped: E*TRADE extended-hours disclosure unsigned (error 30) — "
                    "defer until REGULAR",
                    0.0,
                    None,
                )
            return f"E*TRADE buy error: {e}", 0.0, None

    def place_sell_order(self, ticker, asset_type, price, shares_val, offset_pct, use_ext_hours,
                         market_hours="regular_hours", allow_fractional=True, sell_all=False,
                         session_label=None):
        if self._reject_crypto(ticker, asset_type):
            return "E*TRADE does not support crypto via API", None
        ok, reason = self._orders_allowed()
        if not ok:
            return reason, None
        if not self.is_connected or not self.client or not self.account_id_key:
            return "E*TRADE not connected", None
        market_session, sess_why = self._resolve_order_session(
            session_label, use_ext_hours, market_hours, ticker=ticker,
        )
        if not market_session:
            return sess_why or "Skipped: E*TRADE session blocked", None

        # No native sell-all / close-position in E*TRADE equity XML — refresh live qty on full exit.
        if sell_all:
            try:
                sym = str(ticker).replace("-USD", "").upper()
                for h in self.get_current_holdings() or []:
                    if str(h.get("ticker") or "").upper() == sym:
                        live = float(h.get("shares") or 0)
                        if live > 0:
                            shares_val = live
                        break
            except Exception:
                pass

        qty = round_fractional_qty(shares_val) if allow_fractional else float(math.floor(float(shares_val)))
        if qty <= 0:
            return "Nothing to sell", None
        if qty < 1.0:
            # orders/preview rejects fractional quantities (400) — whole shares only.
            return (
                f"Skipped: Dust below E*TRADE API min ({qty:g} sh <1 whole share — "
                f"close in the E*TRADE app)",
                None,
            )
        if qty != math.floor(qty):
            qty = float(math.floor(qty))
        price = float(price or 0) or self.get_live_price(ticker)

        off = float(offset_pct or 0)
        if market_session in ("EXTENDED", "EXTO"):
            price_type = "LIMIT"
            if off <= 0:
                off = 0.001
            limit_price = math.floor(price * (1.0 - off) * 100.0) / 100.0
            if limit_price > round(price - 0.01, 2):
                limit_price = round(price - 0.01, 2)
            limit_price = max(0.01, limit_price)
        elif off > 0:
            price_type = "LIMIT"
            # Floor to the cent and sit ≥1¢ under the quote: round() put AMC 10/5
            # exits at/above the bid → "Limit unfilled" loops on every TTP exit.
            limit_price = math.floor(price * (1.0 - off) * 100.0) / 100.0
            if limit_price > round(price - 0.01, 2):
                limit_price = round(price - 0.01, 2)
            limit_price = max(0.01, limit_price)
        else:
            price_type = "MARKET"
            limit_price = None

        client_order_id = uuid.uuid4().hex[:18]
        try:
            preview_xml = build_equity_order_xml(
                client_order_id=client_order_id,
                symbol=ticker,
                order_action="SELL",
                quantity=qty,
                price_type=price_type,
                limit_price=limit_price,
                market_session=market_session,
            )
            preview = self.client.preview_equity_order(self.account_id_key, preview_xml)
            preview_id = _extract_preview_id(preview)
            if preview_id is None and "1037" in str(preview):
                # Shares still reserved by the stop we just cancelled (AMC 10/5 12:27).
                time.sleep(3.0)
                preview = self.client.preview_equity_order(self.account_id_key, preview_xml)
                preview_id = _extract_preview_id(preview)
            if preview_id is None and sell_all:
                # EOD flatten: stale share count often causes preview 400 — refresh live qty once.
                try:
                    sym = str(ticker).replace("-USD", "").upper()
                    for h in self.get_current_holdings() or []:
                        if str(h.get("ticker") or "").upper() == sym:
                            live = float(h.get("shares") or 0)
                            if live > 0 and abs(live - qty) > 1e-6:
                                qty = round_fractional_qty(live) if allow_fractional else float(
                                    math.floor(live)
                                )
                                if qty < 1.0:
                                    return (
                                        f"Skipped: Dust below E*TRADE API min ({qty:g} sh <1 whole share — "
                                        f"close in the E*TRADE app)",
                                        None,
                                    )
                                preview_xml = build_equity_order_xml(
                                    client_order_id=client_order_id,
                                    symbol=ticker,
                                    order_action="SELL",
                                    quantity=qty,
                                    price_type=price_type,
                                    limit_price=limit_price,
                                    market_session=market_session,
                                )
                                preview = self.client.preview_equity_order(
                                    self.account_id_key, preview_xml
                                )
                                preview_id = _extract_preview_id(preview)
                            break
                except Exception:
                    pass
            if preview_id is None:
                if self.note_extended_disclosure_unsigned(preview) or (
                    getattr(self, "_ext_disclosure_unsigned", False)
                    and etrade_extended_disclosure_unsigned(preview)
                ):
                    return (
                        "Skipped: E*TRADE extended-hours disclosure unsigned (error 30) — "
                        "defer until REGULAR; sign the Extended Hours agreement to trade pre/post",
                        None,
                    )
                return f"Preview failed: {preview}", None
            place_xml = build_equity_order_xml(
                client_order_id=client_order_id,
                symbol=ticker,
                order_action="SELL",
                quantity=qty,
                price_type=price_type,
                limit_price=limit_price,
                market_session=market_session,
                preview_id=preview_id,
            )
            placed = self.client.place_equity_order(self.account_id_key, place_xml)
            order_id = _extract_order_id(placed)
            self._last_order_meta[str(order_id)] = {"side": "SELL", "qty": qty, "symbol": str(ticker).upper()}
            label = "Sell-All" if sell_all else "Sell"
            sym = str(ticker).upper()
            confirm_sec = 15 if str(price_type).upper() == "MARKET" else 8
            filled, state = False, "unknown"
            if order_id:
                try:
                    filled, state = self.confirm_order(order_id, timeout_sec=confirm_sec)
                except Exception as e:
                    filled, state = False, str(e)[:80]
            if filled:
                return f"E*TRADE {label} Filled ({price_type} {qty} {sym})", order_id
            if order_id and str(price_type).upper() == "LIMIT":
                cancel_ok, cancel_st = False, "no_id"
                try:
                    cancel_ok, cancel_st = self.cancel_order(order_id)
                except Exception as e:
                    cancel_ok, cancel_st = False, str(e)[:80]
                if cancel_ok:
                    return (
                        f"Skipped: Limit unfilled ({state}) — cancelled",
                        order_id,
                    )
                return (
                    f"E*TRADE {label} submitted pending fill "
                    f"({price_type} {qty} {sym}; {state}; left working)",
                    order_id,
                )
            return (
                f"E*TRADE {label} submitted pending fill "
                f"({price_type} {qty} {sym}; {state})",
                order_id,
            )
        except Exception as e:
            if self.note_extended_disclosure_unsigned(e) or (
                getattr(self, "_ext_disclosure_unsigned", False)
                and etrade_extended_disclosure_unsigned(e)
            ):
                return (
                    "Skipped: E*TRADE extended-hours disclosure unsigned (error 30) — "
                    "defer until REGULAR; sign the Extended Hours agreement to trade pre/post",
                    None,
                )
            return f"E*TRADE sell error: {e}", None

    def place_protective_stop(self, ticker, asset_type, quantity, entry_price, stop_pct,
                              trail_pct=None):
        """GTC sell-stop at entry × (1 − stop_pct). Triggers in the regular session only."""
        if self._reject_crypto(ticker, asset_type):
            return False, None, "E*TRADE crypto unsupported — software TTP only"
        ok, reason = self._orders_allowed()
        if not ok:
            return False, None, reason
        if not self.is_connected or not self.client or not self.account_id_key:
            return False, None, "E*TRADE not connected"
        try:
            qty = float(math.floor(float(quantity or 0)))
            entry = float(entry_price or 0)
            stop_d = abs(float(stop_pct or 0))
        except (TypeError, ValueError):
            return False, None, "invalid qty/entry/stop"
        if qty < 1.0:
            return False, None, "fractional — broker stop N/A, TTP only"
        if entry <= 0 or stop_d <= 0:
            return False, None, "invalid qty/entry/stop"
        stop_px = float(etrade_price_str(entry * (1.0 - stop_d)))
        if stop_px <= 0:
            return False, None, "stop price rounded to 0"
        client_order_id = uuid.uuid4().hex[:18]
        common = dict(
            client_order_id=client_order_id,
            symbol=ticker,
            order_action="SELL",
            quantity=qty,
            price_type="STOP",
            order_term="GOOD_UNTIL_CANCEL",
            market_session="REGULAR",
            stop_price=stop_px,
        )
        try:
            preview = self.client.preview_equity_order(
                self.account_id_key, build_equity_order_xml(**common)
            )
            preview_id = _extract_preview_id(preview)
            if preview_id is None:
                return False, None, f"E*TRADE stop preview failed: {preview}"
            placed = self.client.place_equity_order(
                self.account_id_key, build_equity_order_xml(preview_id=preview_id, **common)
            )
            order_id = _extract_order_id(placed)
            if not order_id:
                return False, None, f"E*TRADE stop place failed: {placed}"
            self._last_order_meta[str(order_id)] = {
                "side": "SELL", "qty": qty, "symbol": str(ticker).upper(), "kind": "stop",
            }
            return True, str(order_id), f"E*TRADE GTC stop {int(qty)} sh @ {stop_px:g} (id={order_id})"
        except Exception as e:
            return False, None, f"E*TRADE stop error: {e}"

    def confirm_order(self, order_id, is_crypto=False, timeout_sec=10):
        if is_crypto:
            return False, "crypto unsupported"
        if not self.client or not self.account_id_key:
            return False, "not connected"
        self._last_fill_fee = None
        deadline = time.time() + max(3, int(timeout_sec))
        while time.time() < deadline:
            try:
                data = self.client.list_orders(self.account_id_key, status=None)
                # Search OPEN + recent — sandbox shapes vary
                if _order_filled(data, order_id):
                    try:
                        from analytics import extract_fee_dollars_from_order
                        fee = _extract_etrade_order_fee(data, order_id)
                        if fee is None:
                            fee = extract_fee_dollars_from_order(data)
                        self._last_fill_fee = fee
                    except Exception:
                        self._last_fill_fee = _extract_etrade_order_fee(data, order_id)
                    return True, "FILLED"
                if _order_terminal_reject(data, order_id):
                    return False, "REJECTED"
            except Exception as e:
                return False, str(e)
            # 2s after first miss — list_orders every 1s was ~20–25 calls per ticket.
            time.sleep(2.0)
        return False, "PENDING"

    def cancel_order(self, order_id, is_crypto=False):
        if is_crypto:
            return False, "crypto unsupported"
        if not self.client or not self.account_id_key:
            return False, "not connected"
        oid = str(order_id or "").strip()
        if not oid:
            return False, "no order id"
        st = self._order_status_from_list(oid)
        if st and _order_status_not_cancellable(st):
            return True, f"already {st.lower()}"
        try:
            self.client.cancel_order(self.account_id_key, order_id)
            return True, "cancelled"
        except Exception as e:
            st2 = self._order_status_from_list(oid)
            if st2 and _order_status_not_cancellable(st2):
                return True, f"already {st2.lower()}"
            return False, str(e)

    def _order_status_from_list(self, order_id):
        if not self.client or not self.account_id_key:
            return ""
        try:
            data = self.client.list_orders(self.account_id_key, status=None)
            return _order_status(data, order_id) or ""
        except Exception:
            return ""

    # --- dust cleanup surface (see dust_cleanup.py) ---
    def dust_balance(self, ticker, is_crypto=False):
        import dust_cleanup as dc
        try:
            rows = self.get_current_holdings()
        except Exception:
            return None
        if rows is None:
            return None
        if isinstance(rows, dict):
            rows = [dict(v, ticker=k) for k, v in rows.items() if isinstance(v, dict)]
        sym = str(ticker).replace("-USD", "").upper()
        for h in rows:
            if isinstance(h, dict) and str(h.get("ticker") or "").upper() == sym:
                q = dc.dec(h.get("shares"))
                return q, q
        return Decimal(0), Decimal(0)

    def dust_sell_equity(self, ticker, qty):
        """Preview-gated fractional close: only place what E*TRADE previewed unchanged."""
        import dust_cleanup as dc
        ok, reason = self._orders_allowed()
        if not ok:
            return dc.order_result(False, reason)
        if not self.is_connected or not self.client or not self.account_id_key:
            return dc.order_result(False, "E*TRADE not connected")
        qty_d = dc.floor_to(dc.dec(qty), Decimal("0.001"))
        if qty_d <= 0 or qty_d >= 1:
            return dc.order_result(False, "Not a fractional leftover.")
        err = ""
        for qtype in ("ALL_I_OWN", "QUANTITY"):
            common = dict(
                client_order_id=uuid.uuid4().hex[:18], symbol=ticker, order_action="SELL",
                quantity=float(qty_d), price_type="MARKET", market_session="REGULAR",
                quantity_type=qtype,
            )
            try:
                preview = self.client.preview_equity_order(
                    self.account_id_key, build_equity_order_xml(**common)
                )
            except Exception as e:
                err = str(e)
                continue
            preview_id = _extract_preview_id(preview)
            seen = _preview_quantities(preview)
            if preview_id is None or "rounded down" in str(preview).lower():
                err = str(preview)[:240]
                continue
            if not seen or any(abs(dc.dec(s) - qty_d) > Decimal("0.0005") for s in seen):
                err = "E*TRADE preview did not match the fractional amount."
                continue
            try:
                placed = self.client.place_equity_order(
                    self.account_id_key, build_equity_order_xml(**common, preview_id=preview_id)
                )
            except Exception as e:
                return dc.order_result(False, f"E*TRADE sell error: {e}")
            oid = _extract_order_id(placed)
            if not oid:
                return dc.order_result(False, f"E*TRADE sell error: {placed}")
            self._last_order_meta[str(oid)] = {
                "side": "SELL", "qty": float(qty_d), "symbol": str(ticker).upper(),
            }
            filled, state = self.confirm_order(oid, timeout_sec=15)
            if filled:
                return dc.order_result(True, f"E*TRADE Dust Sell-All Filled ({dc.fmt_qty(qty_d)})",
                                       oid, qty=qty_d)
            return dc.order_result(False, f"E*TRADE Dust Sell-All Pending ({state})", oid, pending=True)
        return dc.order_result(False, f"E*TRADE's API would not take this fractional sale. {err}".strip())

    def position_is_dust(self, ticker, shares, price, asset_type=""):
        try:
            notional = float(shares) * float(price)
            if notional < 1.0:
                return True, f"below $1 notional (${notional:.4f})"
        except Exception:
            return True, "invalid size/price"
        return False, ""


def _f(v):
    try:
        if v is None or v == "":
            return 0.0
        return float(v)
    except Exception:
        return 0.0


def _as_dict(v):
    """XML/JSON leaves are often strings — never call .get on a non-dict."""
    return v if isinstance(v, dict) else {}


def _as_list(v):
    if v is None or v == "":
        return []
    if isinstance(v, list):
        return v
    if isinstance(v, dict):
        return [v]
    # Scalar / string from malformed XML — not iterable as records
    return []


def normalize_etrade_holdings(data):
    """
    Parse portfolio payload into RH/CB-shaped list:
      [{'ticker', 'shares', 'price', 'cost', 'type', 'equity'}, ...]
    """
    holdings = []
    if not isinstance(data, dict):
        return holdings
    root = _as_dict(data.get("PortfolioResponse") or data.get("portfolioResponse") or data)
    accounts = _as_list(root.get("AccountPortfolio") or root.get("accountPortfolio"))
    for acct in accounts:
        if not isinstance(acct, dict):
            continue
        positions = _as_list(acct.get("Position") or acct.get("position"))
        for pos in positions:
            if not isinstance(pos, dict):
                continue
            product_raw = pos.get("Product") or pos.get("product")
            if isinstance(product_raw, str) and product_raw.strip():
                # XML leaf: <Product>AAPL</Product> (no nested symbol)
                sym = product_raw.strip().upper()
                product = {}
            else:
                product = _as_dict(product_raw)
                sym = str(product.get("symbol") or pos.get("symbol") or "").upper()
            if not sym:
                continue
            qty = _f(pos.get("quantity") or pos.get("qty") or 0)
            if qty <= 0:
                continue
            quick = _as_dict(pos.get("Quick") or pos.get("quick"))
            price = (
                _f(quick.get("lastTrade"))
                or _f(pos.get("price"))
                or _f(pos.get("marketValue", 0) / qty if qty else 0)
            )
            cost = _f(pos.get("costPerShare") or pos.get("pricePaid") or price)
            holdings.append({
                "ticker": sym,
                "shares": qty,
                "price": price,
                "cost": cost,
                "type": "stock",
                "equity": _f(pos.get("marketValue")) or (qty * price),
            })
    return holdings


def parse_etrade_balances(data):
    """Return (equity, buying_power) from a balance payload; safe on odd XML shapes.

    Sandbox payloads often omit CashBuyingPower or nest BP under alternate keys
    (marginBuyingPower, settledCash, cashBalance). Live accounts usually have
    Computed.CashBuyingPower. When every BP field is missing/zero, callers should
    surface Sandbox / no BP UX rather than treating $0 as real buying power.
    """
    if not isinstance(data, dict):
        return 0.0, 0.0
    bal = _as_dict(data.get("BalanceResponse") or data.get("balanceResponse") or data)
    computed = _as_dict(bal.get("Computed") or bal.get("computed"))
    rt = _as_dict(bal.get("RealTimeValues") or bal.get("realTimeValues"))
    if not rt:
        rt = _as_dict(computed.get("RealTimeValues") or computed.get("realTimeValues"))
    bp_details = _as_dict(
        computed.get("BuyingPowerDetails")
        or computed.get("buyingPowerDetails")
        or bal.get("BuyingPowerDetails")
        or bal.get("buyingPowerDetails")
    )
    cash = _as_dict(bal.get("Cash") or bal.get("cash") or computed.get("Cash") or computed.get("cash"))

    equity = (
        _f(rt.get("totalAccountValue") or rt.get("TotalAccountValue"))
        or _f(bal.get("accountBalance") or bal.get("AccountBalance"))
        or _f(computed.get("accountBalance"))
        or 0.0
    )
    # Prefer cash/settled BP; fall back through common sandbox + margin aliases
    bp_candidates = [
        computed.get("CashBuyingPower"), computed.get("cashBuyingPower"),
        computed.get("MarginBuyingPower"), computed.get("marginBuyingPower"),
        computed.get("BuyingPower"), computed.get("buyingPower"),
        bp_details.get("cashBuyingPower"), bp_details.get("CashBuyingPower"),
        bp_details.get("marginBuyingPower"), bp_details.get("MarginBuyingPower"),
        bp_details.get("buyingPower"), bp_details.get("BuyingPower"),
        bal.get("cashBuyingPower"), bal.get("CashBuyingPower"),
        bal.get("buyingPower"), bal.get("BuyingPower"),
        cash.get("fundsForTrading"), cash.get("settledCash"), cash.get("cashAvailableForInvestment"),
        cash.get("moneyMktBalance"), computed.get("settledCash"), computed.get("SettledCash"),
        computed.get("cashBalance"), computed.get("CashBalance"),
        rt.get("totalCash"), rt.get("netMv"),
    ]
    bp = 0.0
    for c in bp_candidates:
        v = _f(c)
        if v > 0:
            bp = v
            break
    if equity <= 0:
        equity = (
            _f(computed.get("CashBuyingPower") or computed.get("cashBuyingPower"))
            or bp
            or 0.0
        )
    if equity <= 0 and bp > 0:
        equity = bp
    return float(equity), float(bp)


def parse_etrade_quote_price(data, symbol=None):
    """Extract last trade from a quote payload; 0.0 if shape is wrong."""
    if not isinstance(data, dict):
        return 0.0
    qroot = _as_dict(data.get("QuoteResponse") or data.get("quoteResponse") or data)
    quotes = _as_list(qroot.get("QuoteData") or qroot.get("quoteData"))
    want = str(symbol or "").upper()
    for q in quotes:
        if not isinstance(q, dict):
            continue
        product = _as_dict(q.get("Product") or q.get("product"))
        sym = str(product.get("symbol") or q.get("symbol") or "").upper()
        if want and sym and sym != want:
            continue
        all_q = _as_dict(q.get("All") or q.get("all"))
        intraday = _as_dict(q.get("Intraday") or q.get("intraday"))
        px = (
            _f(all_q.get("lastTrade"))
            or _f(all_q.get("lastTradePrice"))
            or _f(q.get("lastTrade"))
            or _f(intraday.get("lastTrade"))
        )
        if px > 0:
            return px
    return 0.0


def parse_etrade_bid_ask(data, symbol=None):
    """(bid, ask) from a quote payload's All block, or None."""
    if not isinstance(data, dict):
        return None
    qroot = _as_dict(data.get("QuoteResponse") or data.get("quoteResponse") or data)
    want = str(symbol or "").upper()
    for q in _as_list(qroot.get("QuoteData") or qroot.get("quoteData")):
        if not isinstance(q, dict):
            continue
        product = _as_dict(q.get("Product") or q.get("product"))
        sym = str(product.get("symbol") or q.get("symbol") or "").upper()
        if want and sym and sym != want:
            continue
        all_q = _as_dict(q.get("All") or q.get("all"))
        bid, ask = _f(all_q.get("bid")), _f(all_q.get("ask"))
        if bid > 0 and ask > 0:
            return bid, ask
    return None


def _preview_quantities(data):
    """Share quantities echoed back by an order preview."""
    out, stack = [], [data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for k, v in node.items():
                if str(k).lower() in ("quantity", "orderedquantity") and not isinstance(v, (dict, list)):
                    if _f(v) > 0:
                        out.append(v)
                elif isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(node, list):
            stack.extend(node)
    return out


def _extract_preview_id(data):
    if not data:
        return None
    # Walk common shapes
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for k, v in node.items():
                if str(k).lower() in ("previewid", "preview_id") and v not in (None, ""):
                    try:
                        return int(v)
                    except Exception:
                        pass
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(node, list):
            stack.extend(node)
    return None


def _extract_order_id(data):
    if not data:
        return None
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for k, v in node.items():
                if str(k).lower() in ("orderid", "order_id") and v not in (None, ""):
                    return str(v)
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(node, list):
            stack.extend(node)
    return f"et-{uuid.uuid4().hex[:10]}"


def _extract_etrade_order_fee(data, order_id):
    """Pull estimatedCommission / estimatedFees from a matching ET order node."""
    oid = str(order_id)
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if str(node.get("orderId") or node.get("order_id") or "") == oid:
                for key in (
                    "estimatedCommission",
                    "estimatedFees",
                    "commission",
                    "Commission",
                    "fees",
                    "fee",
                ):
                    if node.get(key) is None:
                        continue
                    try:
                        val = float(node.get(key))
                        if val >= 0:
                            return val
                    except (TypeError, ValueError):
                        continue
            stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
        elif isinstance(node, list):
            stack.extend(node)
    return None


def _order_status_not_cancellable(status: str) -> bool:
    st = str(status or "").upper()
    if not st:
        return False
    if "FILL" in st or st in ("EXECUTED", "DONE_TRADE_EXECUTED"):
        return True
    return any(x in st for x in ("CANCEL", "REJECT", "EXPIRED"))


def _order_status(data, order_id):
    oid = str(order_id)
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if str(node.get("orderId") or node.get("order_id") or "") == oid:
                return str(node.get("orderStatus") or node.get("status") or "").upper()
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return ""


def _order_filled(data, order_id):
    oid = str(order_id)
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if str(node.get("orderId") or node.get("order_id") or "") == oid:
                st = str(node.get("orderStatus") or node.get("status") or "").upper()
                if "FILL" in st or st in ("EXECUTED", "DONE_TRADE_EXECUTED"):
                    return True
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return False


def _order_terminal_reject(data, order_id):
    oid = str(order_id)
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if str(node.get("orderId") or node.get("order_id") or "") == oid:
                st = str(node.get("orderStatus") or node.get("status") or "").upper()
                if any(x in st for x in ("REJECT", "CANCEL", "EXPIRED")):
                    return True
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return False
