import os
import time
import math
import random
import pickle
import logging
import importlib
import re as _re
from uuid import uuid4
from decimal import Decimal, ROUND_DOWN, ROUND_UP

_log = logging.getLogger(__name__)

try:
    import entry_safety as _entry_safety
except Exception:  # pragma: no cover - older installs without the module
    _entry_safety = None

_SECRET_PATTERNS = (
    # Authorization: Bearer <token> / Bearer <token>
    (_re.compile(r"(?i)(authorization\s*[:=]\s*(?:bearer\s+)?)\S+"), r"\1<redacted>"),
    (_re.compile(r"(?i)(bearer\s+)\S+"), r"\1<redacted>"),
    # key=value style secrets in exception text / URLs
    (_re.compile(
        r"(?i)((?:api[_-]?key|api[_-]?secret|access[_-]?token|refresh[_-]?token|"
        r"oauth[_-]?token|oauth[_-]?secret|password|passwd|secret|token)"
        r"\s*[:=]\s*)[^\s&,;'\"]+"), r"\1<redacted>"),
)


def _safe_exc(e, limit=300):
    """Exception text safe for money-path logs: redact credential-shaped
    substrings (broker SDK exceptions can echo auth headers / signed URLs)
    and bound the length. Order ids / tickers / ref_ids are not secrets
    and stay visible for reconciliation."""
    text = str(e) if str(e).strip() else repr(e)
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text[:limit]

try:
    from crypto_symbols import KNOWN_CRYPTOS, is_known_crypto
except Exception:  # pragma: no cover
    KNOWN_CRYPTOS = frozenset({
        "BTC", "ETH", "SOL", "DOGE", "SHIB", "PEPE", "BONK", "XLM", "AVAX", "LINK", "UNI",
        "FET", "AMP", "ADA", "DOT", "MATIC", "POL", "ATOM", "LTC", "BCH", "XRP", "NEAR", "AAVE",
    })

    def is_known_crypto(ticker):
        return str(ticker or "").upper().replace("-USD", "").strip() in KNOWN_CRYPTOS


# Coinbase Advanced REST: mirror etrade_client gap + retry (no OAuth inventing).
_CB_MIN_REQUEST_GAP_SEC = 0.35
_CB_MAX_RETRIES = 4


def _as_dict(v):
    """API leaves are often strings/None — never call .get on a non-dict."""
    return v if isinstance(v, dict) else {}


def rh_not_on_24h_list(res) -> bool:
    """True when Robinhood rejected the name for the 24 Hour Market."""
    if isinstance(res, dict):
        if res.get("id") and str(res.get("state") or "").lower() in (
            "queued", "confirmed", "filled", "partially_filled", "unconfirmed",
        ):
            return False
        parts = []
        for key in (
            "detail", "error", "message", "msg", "non_field_errors",
            "reason", "reject_reason",
        ):
            val = res.get(key)
            if val:
                parts.append(str(val))
        text = " ".join(parts) if parts else ("" if res.get("id") else str(res))
    else:
        text = str(res or "")
    low = text.lower()
    if any(p in low for p in ("24 hour", "24-hour", "24hour")):
        return True
    if any(p in low for p in ("all day", "all-day", "all_day")) and any(
        w in low for w in ("not ", "n't", "ineligible", "cannot", "can't", "unavailable", "unable")
    ):
        return True
    if "overnight" in low and any(
        w in low for w in ("not ", "n't", "ineligible", "cannot", "can't", "unavailable")
    ):
        return True
    return False


def rh_crypto_collar_price(raw_price, tick, side):
    """RH market-order collar on the pair's price tick: sells round down, buys up."""
    try:
        px = Decimal(str(raw_price))
    except Exception:
        return ""
    if px <= 0:
        return ""
    try:
        t = Decimal(str(tick)) if tick is not None else Decimal("0")
    except Exception:
        t = Decimal("0")
    if t > 0:
        mode = ROUND_DOWN if side == "sell" else ROUND_UP
        px = (px / t).quantize(Decimal("1"), rounding=mode) * t
        if px <= 0:
            px = t
    return format(px.normalize(), "f")


def _as_list(v):
    if v is None or v == "":
        return []
    if isinstance(v, list):
        return v
    if isinstance(v, dict):
        return [v]
    return []


def _money_value(nested, default=0.0):
    """Extract float from Coinbase {value, currency} blobs or raw number/string."""
    if nested is None:
        return float(default)
    if isinstance(nested, dict):
        try:
            return float(nested.get("value", default) or default)
        except (TypeError, ValueError):
            return float(default)
    try:
        return float(nested)
    except (TypeError, ValueError):
        return float(default)


def _cb_response_dict(res):
    """Normalize SDK objects / odd payloads to a plain dict."""
    if res is None:
        return {}
    if hasattr(res, "to_dict"):
        try:
            res = res.to_dict()
        except Exception:
            return {}
    if isinstance(res, dict):
        return res
    if isinstance(res, list):
        return {"accounts": res}
    return {}


class _LazyModule:
    """Import a heavy module on first attribute access (keeps startup fast)."""

    def __init__(self, module_name):
        self._module_name = module_name
        self._mod = None

    def _load(self):
        if self._mod is None:
            self._mod = importlib.import_module(self._module_name)
        return self._mod

    def __getattr__(self, name):
        return getattr(self._load(), name)


r = _LazyModule("robin_stocks.robinhood")
yf = _LazyModule("yfinance")

_RESTClient = None
_coinbase_checked = False
COINBASE_AVAILABLE = False  # updated on first Coinbase login attempt


def _get_rest_client_class():
    global _RESTClient, _coinbase_checked, COINBASE_AVAILABLE
    if not _coinbase_checked:
        _coinbase_checked = True
        try:
            from coinbase.rest import RESTClient as _RC
            _RESTClient = _RC
            COINBASE_AVAILABLE = True
        except ImportError:
            _RESTClient = None
            COINBASE_AVAILABLE = False
    return _RESTClient

class BaseBroker:
    """The master interface that all broker adapters must strictly follow."""
    def __init__(self):
        self.is_connected = False
        self.broker_id = "BASE"
        # Declarative capabilities — GUI scheduler / arming / scanners must honor these.
        self.supports_equities = True
        self.supports_crypto = False
        self.supports_fractional_equities = True
        self.supports_extended_hours = False
        self.supports_options = False
        self.supports_protective_stops = False
        self.requires_daily_reauth = False
        self.min_equity_notional = 1.0

    def _entry_safety_skip(self, *, is_crypto=False, use_ext_hours=None,
                           market_hours=None, session_label=None):
        """Off-by-default entry safety switches (entry_safety.py).

        Returns a skip reason string, or None to proceed. Entry path
        only -- sells/exits/stops must never call this. With both
        switches off (the default) this always returns None.
        """
        if _entry_safety is None:
            return None
        try:
            blocked, why = _entry_safety.check_entry_safety(
                is_crypto=is_crypto,
                session_label=session_label,
                use_ext_hours=use_ext_hours,
                market_hours=market_hours,
            )
        except Exception as e:  # never let the safety check crash a buy
            _log.warning("[entry_safety] check failed (%s) -- proceeding", _safe_exc(e))
            return None
        return why if blocked else None

    def login(self, credentials): raise NotImplementedError
    def logout(self): raise NotImplementedError
    def get_account_balances(self): raise NotImplementedError
    def get_current_holdings(self): raise NotImplementedError
    def get_live_price(self, ticker, allow_yahoo_fallback=True): raise NotImplementedError

    def get_bid_ask(self, ticker, asset_type=""):
        """(bid, ask) from the broker's own book, or None when unavailable."""
        return None
    def place_buy_order(self, ticker, asset_type, price, trade_dollars, offset_pct, use_ext_hours,
                        market_hours="regular_hours", allow_fractional=True): raise NotImplementedError
    def place_sell_order(self, ticker, asset_type, price, shares_val, offset_pct, use_ext_hours,
                         market_hours="regular_hours", allow_fractional=True, sell_all=False):
        raise NotImplementedError
    def confirm_order(self, order_id, is_crypto=False, timeout_sec=10):
        return False, "unsupported"
    def cancel_order(self, order_id, is_crypto=False):
        """Cancel an open order by id. Returns (ok, message)."""
        return False, "unsupported"
    def place_protective_stop(self, ticker, asset_type, quantity, entry_price, stop_pct,
                              trail_pct=None):
        """
        Attach broker-side protective sell after a buy fill.
        Returns (ok: bool, order_id or None, message).
        Paper / unsupported brokers should no-op with a clear message.
        """
        return False, None, "protective stops unsupported"
    def position_is_dust(self, ticker, shares, price, asset_type=""):
        """Return (is_dust, reason). Default: under $1 notional."""
        try:
            notional = float(shares) * float(price)
            if notional < 1.0:
                return True, f"below $1 notional (${notional:.4f})"
        except Exception:
            return True, "invalid size/price"
        return False, ""

# Per-unit cost below this fraction of mark ⇒ dust / bogus RH cost_bases (unknown).
COST_BASIS_DUST_FRAC = 0.01


def cost_basis_is_dust(cost, mark_price, *, min_frac=COST_BASIS_DUST_FRAC):
    """True when cost is missing or absurdly small vs live mark (fake mega-ROI)."""
    try:
        c = float(cost or 0.0)
        px = float(mark_price or 0.0)
    except (TypeError, ValueError):
        return True
    if c <= 0:
        return True
    if px > 0 and c < px * float(min_frac):
        return True
    return False


def usable_avg_cost(cost, mark_price, *, min_frac=COST_BASIS_DUST_FRAC):
    """Return cost when sane vs mark; else 0.0 (unknown — do not invent ROI)."""
    try:
        c = float(cost or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if cost_basis_is_dust(c, mark_price, min_frac=min_frac):
        return 0.0
    return c

def _get_seeded_cost(broker_id, ticker):
    """Tier 4: Last-known (Seed) fallback for missing crypto cost basis."""
    try:
        import cost_basis as cb_mod
        return float(cb_mod.seed_lookup(broker_id, ticker) or 0.0)
    except Exception:
        return 0.0

def _rh_pos_mark_price(pos):
    """Best-effort mark from a RH crypto position payload (no network)."""
    if not isinstance(pos, dict):
        return 0.0

    def _f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0

    for key in (
        "mark_price", "markPrice",
        "current_price", "currentPrice",
        "last_trade_price", "lastTradePrice",
    ):
        raw = pos.get(key)
        if isinstance(raw, dict):
            v = _f(raw.get("amount") or raw.get("value"))
        else:
            v = _f(raw)
        if v > 0:
            return v
    return 0.0


def _rh_parse_money_total(raw):
    """Parse RH money leaf (string/number/{amount|value}) to float; 0 if missing."""
    if raw is None:
        return 0.0
    if isinstance(raw, dict):
        try:
            return float(raw.get("amount") or raw.get("value") or 0.0)
        except (TypeError, ValueError):
            return 0.0
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def _rh_parse_qty(raw):
    """Parse RH quantity leaf (string/number/{amount|value|quantity}) to float."""
    if raw is None:
        return 0.0
    if isinstance(raw, dict):
        for key in ("amount", "value", "quantity", "qty"):
            if key not in raw:
                continue
            try:
                v = float(raw.get(key) or 0.0)
            except (TypeError, ValueError):
                continue
            if v > 0:
                return v
        return 0.0
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def _exact_qty(raw):
    """Broker quantity as Decimal without float round-tripping where possible."""
    if isinstance(raw, dict):
        for key in ("amount", "value", "quantity", "qty"):
            if raw.get(key) not in (None, ""):
                raw = raw.get(key)
                break
        else:
            return Decimal(0)
    try:
        d = Decimal(str(raw)) if raw not in (None, "") else Decimal(0)
    except Exception:
        return Decimal(0)
    return d if d.is_finite() and d > 0 else Decimal(0)


def _rh_crypto_position_qty(pos):
    """
    Best total qty for a RH crypto position.

    Prefer total quantity, then available, then locked/held-for-sell so Portfolio
    matches equity when RH nests amounts as {amount: "..."} or splits fields.
    """
    if not isinstance(pos, dict):
        return 0.0
    keys = (
        "quantity",
        "quantity_available",
        "quantity_available_for_trading",
        "quantity_held_for_sells",
        "quantity_held_for_buys",
        "quantity_held_for_buy",
        "qty",
    )
    best = 0.0
    for key in keys:
        if key not in pos:
            continue
        q = _rh_parse_qty(pos.get(key))
        if q > best:
            best = q
    # Some payloads nest under "crypto" / "asset"
    for nest_key in ("crypto", "asset", "position"):
        nested = pos.get(nest_key)
        if isinstance(nested, dict):
            q = _rh_crypto_position_qty(nested)
            if q > best:
                best = q
    return best


def _rh_crypto_symbol(pos):
    """Symbol from RH crypto position (currency object or code fields)."""
    if not isinstance(pos, dict):
        return ""
    cur = pos.get("currency")
    if isinstance(cur, dict):
        symbol = cur.get("code") or cur.get("id") or cur.get("name") or ""
    else:
        symbol = str(cur or "")
    if not symbol:
        for key in ("currency_code", "asset_currency", "symbol", "code"):
            raw = pos.get(key)
            if isinstance(raw, dict):
                symbol = raw.get("code") or raw.get("id") or ""
            elif raw:
                symbol = str(raw)
            if symbol:
                break
    return str(symbol or "").replace("-USD", "").strip().upper()


def _rh_account_buying_power(acc):
    """
    Best liquid BP from an RH account profile.

    Stock `buying_power` is often $0 when cash sits in crypto buying power /
    withdrawable cash — painting Home BP $0 while equity still shows ~$100.

    Prefer settled-style fields before portfolio_cash so cash accounts do not
    treat unsettled sale proceeds as immediately spendable for equity buys.
    """
    if not isinstance(acc, dict):
        return 0.0
    best = 0.0
    for key in (
        "buying_power",
        "crypto_buying_power",
        "cash",
        "cash_available_for_withdrawal",
        "portfolio_cash",
        "cash_held_for_options_collateral",  # rarely useful; skipped if 0
    ):
        if key == "cash_held_for_options_collateral":
            continue
        v = _rh_parse_money_total(acc.get(key))
        if v > best:
            best = v
    return best


def _rh_settled_buying_power(acc):
    """Settled / spendable cash for equity buys on cash-like RH books."""
    if not isinstance(acc, dict):
        return 0.0
    for key in (
        "buying_power",
        "cash",
        "cash_available_for_withdrawal",
    ):
        v = _rh_parse_money_total(acc.get(key))
        if v > 0:
            return v
    return _rh_account_buying_power(acc)


def _rh_cost_bases_list_total(cb_list):
    """Sum direct/marked cost totals from cost_bases[] entries."""
    if not isinstance(cb_list, list) or not cb_list:
        return 0.0
    total = 0.0
    found = False
    for entry in cb_list:
        if not isinstance(entry, dict):
            continue
        entry_hit = False
        for key in (
            "direct_cost_basis", "directCostBasis",
            "cost_basis", "costBasis",
            "marked_cost_basis", "markedCostBasis",
            "intraday_cost_basis", "intradayCostBasis",
        ):
            v = _rh_parse_money_total(entry.get(key))
            if v > 0:
                total += v
                found = True
                entry_hit = True
                break
        if entry_hit:
            continue
        for nest_key in ("direct_cost_basis", "cost_basis", "amount"):
            nested = entry.get(nest_key)
            if isinstance(nested, dict):
                v = _rh_parse_money_total(nested)
                if v > 0:
                    total += v
                    found = True
                    break
    return total if found else 0.0


def _rh_crypto_avg_cost(pos, qty, mark_price=None):
    """
    Per-unit avg cost from a Robinhood crypto position payload.

    Prefer cost_bases[].direct_cost_basis (total) / qty, then singular top-level
    cost_basis (robin_stocks documents this key), then per-unit fields.
    Empty cost_bases[] must NOT block singular cost_basis.

    Returns 0.0 when unknown or dust vs mark — never invents a price / mega-ROI basis.
    """
    try:
        qty = float(qty or 0.0)
    except (TypeError, ValueError):
        qty = 0.0
    if qty <= 0 or not isinstance(pos, dict):
        return 0.0

    try:
        mark = float(mark_price) if mark_price is not None else 0.0
    except (TypeError, ValueError):
        mark = 0.0
    if mark <= 0:
        mark = _rh_pos_mark_price(pos)

    def _accept(per_unit):
        return usable_avg_cost(per_unit, mark)

    # 1) cost_bases list (may be empty — fall through)
    list_total = _rh_cost_bases_list_total(pos.get("cost_bases"))
    if list_total > 0:
        accepted = _accept(list_total / qty)
        if accepted > 0:
            return accepted

    # 2) Singular cost_basis (total USD) — RH holdings API / robin_stocks docs
    singular = pos.get("cost_basis")
    if isinstance(singular, list):
        st = _rh_cost_bases_list_total(singular)
        if st > 0:
            accepted = _accept(st / qty)
            if accepted > 0:
                return accepted
    elif isinstance(singular, dict):
        v = 0.0
        for key in (
            "direct_cost_basis", "directCostBasis",
            "cost_basis", "costBasis",
            "amount", "value",
        ):
            v = _rh_parse_money_total(singular.get(key))
            if v > 0:
                break
        if v <= 0:
            v = _rh_parse_money_total(singular)
        if v > 0:
            accepted = _accept(v / qty)
            if accepted > 0:
                return accepted
    elif singular is not None:
        v = _rh_parse_money_total(singular)
        if v > 0:
            accepted = _accept(v / qty)
            if accepted > 0:
                return accepted

    # 3) Explicit per-unit fields (do not invent from mark price)
    for key in (
        "average_cost", "averageCost",
        "average_buy_price", "averageBuyPrice",
        "avg_cost", "avgCost",
        "average_entry_price", "averageEntryPrice",
    ):
        v = _rh_parse_money_total(pos.get(key))
        if v > 0:
            accepted = _accept(v)
            if accepted > 0:
                return accepted

    # 4) Other total cost fields (divide by qty)
    for key in (
        "total_cost_basis", "totalCostBasis",
        "cost_basis_total", "costBasisTotal",
    ):
        v = _rh_parse_money_total(pos.get(key))
        if v > 0:
            accepted = _accept(v / qty)
            if accepted > 0:
                return accepted
    return 0.0


def _cb_position_avg_entry(pos):
    """
    Per-unit avg entry from a Coinbase portfolio spot_positions row.
    Prefers average_entry_price; else cost_basis / qty. Dust-filters vs implied mark.
    Returns (cost, mark) with cost=0 when unknown/dust.
    """
    if not isinstance(pos, dict) or pos.get("is_cash"):
        return 0.0, 0.0
    asset = str(pos.get("asset") or "").replace("-USD", "").upper().strip()
    if not asset or asset in ("USD", "USDC", "USDT", "DAI"):
        return 0.0, 0.0
    try:
        qty = float(pos.get("total_balance_crypto") or 0.0)
    except (TypeError, ValueError):
        qty = 0.0
    if qty <= 0:
        try:
            qty = float(pos.get("available_to_trade_crypto") or 0.0)
        except (TypeError, ValueError):
            qty = 0.0
    entry = _money_value(pos.get("average_entry_price"))
    if entry <= 0 and qty > 0:
        total_basis = _money_value(pos.get("cost_basis"))
        if total_basis > 0:
            entry = total_basis / qty

    mark = 0.0
    try:
        fiat = float(pos.get("total_balance_fiat") or 0.0)
        if fiat > 0 and qty > 0:
            mark = fiat / qty
    except (TypeError, ValueError):
        mark = 0.0

    entry = usable_avg_cost(entry, mark)
    
    # --- 1.30.1 SEED FIX (COINBASE) ---
    if entry <= 0.0:
        seeded = _get_seeded_cost("COINBASE", asset)
        if seeded > 0:
            entry = seeded
            print(f"[Coinbase] Cost basis seeded for {asset}: ${entry}")
    # ----------------------------------
    
    return (entry, mark) if entry > 0 else (0.0, mark)

def robinhood_pickle_path(pickle_name=""):
    """Default robin_stocks session file: ~/.tokens/robinhood.pickle"""
    return os.path.join(os.path.expanduser("~"), ".tokens", f"robinhood{pickle_name}.pickle")


class _PlainDataUnpickler(pickle.Unpickler):
    """Unpickler that refuses to import ANY global.

    robin_stocks stores its session as a pickled dict of plain strings. A tampered file
    could otherwise run arbitrary code at load time (pickle.load -> __reduce__). Plain
    dict/str/bool/None/number data never needs find_class, so refusing it is lossless.
    Replacing the format with JSON is not an option: robin_stocks itself writes/reads
    this pickle on login, so we validate the file instead of changing the format.
    """

    def find_class(self, module, name):  # noqa: D401
        raise pickle.UnpicklingError(f"global {module}.{name} not allowed in session file")


def load_session_pickle_safe(path: str) -> dict:
    """Load a robin_stocks session pickle without executing code. Raises on anything odd."""
    if os.path.getsize(path) > 256 * 1024:  # real files are < 2 KB
        raise ValueError("session file unexpectedly large")
    with open(path, "rb") as f:
        data = _PlainDataUnpickler(f).load()
    if not isinstance(data, dict):
        raise ValueError("session file is not a dict")
    for k, v in data.items():
        if not isinstance(k, str) or not isinstance(v, (str, int, float, bool, type(None))):
            raise ValueError("session file contains non-plain data")
    return data


def quarantine_unsafe_session_file(path: str) -> bool:
    """Before robin_stocks loads the pickle itself, move a non-plain file aside.

    Returns True when a file was quarantined (user just logs in again).
    """
    try:
        if not os.path.isfile(path):
            return False
        load_session_pickle_safe(path)
        return False
    except Exception:
        try:
            os.replace(path, path + ".rejected")
            return True
        except Exception:
            return False


def open_equity_sell_ids(orders, ticker: str) -> list[str]:
    """Open Robinhood equity sell/stop ids for this symbol. Buys are left alone."""
    want = str(ticker or "").replace("-USD", "").upper().strip()
    if not want:
        return []
    out: list[str] = []
    for order in orders or []:
        if not isinstance(order, dict):
            continue
        side = str(order.get("side") or "").lower()
        if side != "sell":
            continue
        sym = str(order.get("symbol") or order.get("chain_symbol") or "").upper().strip()
        inst = order.get("instrument")
        if not sym and isinstance(inst, dict):
            sym = str(inst.get("symbol") or "").upper().strip()
        if sym != want:
            continue
        oid = str(order.get("id") or order.get("order_id") or "").strip()
        if oid and oid not in out:
            out.append(oid)
    return out


class RobinhoodAdapter(BaseBroker):
    """The Robinhood translation layer."""
    def __init__(self):
        super().__init__()
        self.broker_id = "ROBINHOOD"
        self.supports_equities = True
        self.supports_crypto = True
        self.supports_fractional_equities = True
        self.supports_extended_hours = True
        self.supports_protective_stops = True
        self.min_equity_notional = 1.0
        self._crypto_inc_cache = {}

    def login(self, credentials):
        """
        Connect with email/password (may prompt SMS 2FA via patched input), or
        restore-only with empty credentials (loads pickle — never interactive).

        Important: restore must load ~/.tokens/robinhood.pickle into robin_stocks'
        in-memory Authorization header. Calling load_account_profile() alone does
        nothing if no session was loaded this process.
        """
        try:
            email = (credentials.get("email") or "").strip()
            password = credentials.get("password") or ""
            store_session = credentials.get("store_session", True)

            if email and password:
                # robin_stocks unpickles the stored session itself; never let it see a file
                # that holds anything but plain data.
                try:
                    quarantine_unsafe_session_file(robinhood_pickle_path())
                except Exception:
                    pass
                login_data = r.login(
                    username=email,
                    password=password,
                    store_session=store_session,
                )
                if login_data and "access_token" in login_data:
                    self.is_connected = True
                    return True, "Success"
                # Fall through: maybe tokens were set but return shape differed
            else:
                # Restore-only — never call r.login() without creds (it prompts
                # username/password via input/getpass when pickle is missing/expired).
                ok, detail = self._restore_from_pickle()
                if ok:
                    self.is_connected = True
                    return True, detail
                return False, detail

            profile = r.profiles.load_account_profile()
            if profile and "account_number" in profile:
                self.is_connected = True
                return True, "Session Verified"
            return False, "Invalid Credentials"
        except Exception as e:
            self.is_connected = False
            return False, str(e)

    def _restore_from_pickle(self, pickle_name=""):
        """
        Load robin_stocks pickle into the live session and verify with a cheap API call.
        Returns (ok, detail). Never prompts for password or 2FA.
        """
        path = robinhood_pickle_path(pickle_name)
        if not os.path.isfile(path):
            return False, "no saved session"

        try:
            pickle_data = load_session_pickle_safe(path)
            access_token = pickle_data["access_token"]
            token_type = pickle_data["token_type"]
        except Exception as e:
            return False, f"saved session unreadable ({e})"

        try:
            from robin_stocks.robinhood.helper import (
                set_login_state,
                update_session,
                request_get,
            )
            from robin_stocks.robinhood.urls import positions_url

            set_login_state(True)
            update_session("Authorization", f"{token_type} {access_token}")
            # Same validity check robin_stocks.login uses when loading pickle
            res = request_get(
                positions_url(),
                "pagination",
                {"nonzero": "true"},
                jsonify_data=False,
            )
            if res is None:
                raise RuntimeError("session check returned no response")
            res.raise_for_status()

            profile = r.profiles.load_account_profile()
            if not (isinstance(profile, dict) and profile.get("account_number")):
                raise RuntimeError("account profile unavailable")
            return True, "Session Verified"
        except Exception:
            try:
                from robin_stocks.robinhood.helper import set_login_state, update_session
                set_login_state(False)
                update_session("Authorization", None)
            except Exception:
                pass
            return False, "saved session expired"

    def logout(self):
        try: r.logout()
        except Exception: pass
        self.is_connected = False

    def get_account_balances(self):
        if not self.is_connected:
            raise RuntimeError("Robinhood not connected")
        # Do NOT swallow API failures as $0,$0 — that fake-trips day-loss limits upstream.
        acc = r.profiles.load_account_profile()
        if not isinstance(acc, dict):
            raise RuntimeError("Robinhood account profile unavailable")
        portfolio_value = _rh_parse_money_total(acc.get("portfolio_equity"))
        if portfolio_value <= 0.0:
            portfolio_value = _rh_parse_money_total(acc.get("equity"))
        cash = _rh_account_buying_power(acc)

        # Profile equity already includes stocks + crypto on modern RH. Only
        # synthesize when the profile prints $0 (classic empty/glitch path).
        if portfolio_value <= 0.0:
            holdings = r.build_holdings()
            if isinstance(holdings, dict):
                for t, d in holdings.items():
                    if not isinstance(d, dict):
                        continue
                    portfolio_value += float(
                        d.get('equity', 0)
                        or (float(d.get('quantity', 0) or 0) * float(d.get('price', 0) or 0))
                    )
            crypto_positions = r.crypto.get_crypto_positions()
            if crypto_positions:
                for pos in crypto_positions:
                    if not isinstance(pos, dict):
                        continue
                    qty = _rh_crypto_position_qty(pos)
                    if qty <= 0:
                        continue
                    symbol = _rh_crypto_symbol(pos)
                    if not symbol:
                        continue
                    live_price = self.get_live_price(symbol)
                    portfolio_value += (qty * live_price)
            portfolio_value += cash
        return portfolio_value, cash

    def get_current_holdings(self):
        assets = []
        if not self.is_connected:
            return assets
        try:
            holdings = r.build_holdings()
            if isinstance(holdings, dict):
                for ticker, data in holdings.items():
                    if not isinstance(data, dict):
                        continue
                    qty = _rh_parse_qty(data.get("quantity"))
                    if qty > 0:
                        cost = float(data.get('average_buy_price', 0) or 0)
                        assets.append({
                            'ticker': str(ticker).replace("-USD", "").upper(),
                            'shares': qty,
                            'cost': cost,
                            'type': 'Ready (Stock)',
                        })
            elif holdings is not None:
                print(f"Robinhood build_holdings unexpected type: {type(holdings)}")
        except Exception as e:
            print(f"Robinhood build_holdings error: {e}")

        try:
            crypto_positions = r.crypto.get_crypto_positions()
            if crypto_positions:
                for pos in crypto_positions:
                    if not isinstance(pos, dict):
                        continue
                    qty = _rh_crypto_position_qty(pos)
                    if qty > 0:
                        symbol = _rh_crypto_symbol(pos)
                        if not symbol:
                            continue
                        mark = _rh_pos_mark_price(pos)
                        if mark <= 0:
                            try:
                                q = r.crypto.get_crypto_quote(symbol)
                                if isinstance(q, dict):
                                    mp = q.get("mark_price")
                                    if mp is not None and float(mp) > 0:
                                        mark = float(mp)
                            except Exception as e:
                                _log.warning("[Robinhood] crypto mark quote failed for %s: %s", symbol, _safe_exc(e))

                        avg_cost = _rh_crypto_avg_cost(pos, qty, mark_price=mark)
                        
                        # --- 1.30.1 SEED FIX (ROBINHOOD) ---
                        if avg_cost <= 0.0:
                            seeded = _get_seeded_cost("ROBINHOOD", symbol)
                            if seeded > 0:
                                avg_cost = seeded
                                print(f"[Robinhood] Cost basis seeded for {symbol}: ${avg_cost}")
                        # -----------------------------------

                        row = {
                            'ticker': symbol,
                            'shares': qty,
                            'cost': avg_cost,
                            'type': 'Ready (Crypto)',
                        }
                        if mark > 0:
                            row['price'] = mark
                            row['mark'] = mark
                        assets.append(row)
        except Exception as e:
            print(f"Robinhood get_crypto_positions error: {e}")
        return assets

    def get_live_price(self, ticker, allow_yahoo_fallback=True, *, is_crypto=False):
        clean = str(ticker).replace("-USD", "").upper()
        use_crypto = bool(is_crypto) or clean in KNOWN_CRYPTOS or is_known_crypto(clean)
        if use_crypto:
            try:
                q = r.crypto.get_crypto_quote(clean)
                if isinstance(q, dict):
                    mp = q.get('mark_price')
                    if mp is not None and float(mp) > 0:
                        return float(mp)
            except Exception: pass
            if not allow_yahoo_fallback:
                return 0.0
            try:
                df = yf.Ticker(f"{clean}-USD").history(period="1d")
                if not df.empty: return float(df['Close'].iloc[-1])
            except Exception: pass
            return 0.0
        try:
            p = r.stocks.get_latest_price(clean)
            if p and len(p) > 0 and p[0] is not None:
                price = float(p[0])
                if price > 0:
                    return price
        except Exception:
            pass
        return 0.0

    def get_equity_quote_snapshot(self, ticker, asset_type=""):
        """
        One Robinhood get_quotes / crypto quote read — bid/ask plus last-trade fields.
        Used by EXTENDED/OVERNIGHT buy reference ladder (no extra API beyond get_bid_ask).
        """
        clean = str(ticker).replace("-USD", "").upper()
        try:
            if "crypto" in str(asset_type).lower() or is_known_crypto(clean):
                q = r.crypto.get_crypto_quote(clean)
                q = q if isinstance(q, dict) else {}
                bid = float(q.get("bid_price") or q.get("bid") or 0)
                ask = float(q.get("ask_price") or q.get("ask") or 0)
                last = float(q.get("mark_price") or q.get("last_trade_price") or 0)
                return {
                    "bid": bid if bid > 0 else 0.0,
                    "ask": ask if ask > 0 else 0.0,
                    "last_trade_price": last if last > 0 else 0.0,
                    "last_extended_hours_trade_price": 0.0,
                    "last_trade_price_source": str(q.get("last_trade_price_source") or ""),
                    "previous_close": 0.0,
                    "updated_at": str(q.get("updated_at") or q.get("time") or ""),
                    "raw": q,
                }
            qs = r.stocks.get_quotes(clean) or []
            q = qs[0] if qs else None
            q = q if isinstance(q, dict) else {}
            bid = float(q.get("bid_price") or 0)
            ask = float(q.get("ask_price") or 0)
            last = float(q.get("last_trade_price") or 0)
            last_ext = float(q.get("last_extended_hours_trade_price") or 0)
            prev = float(q.get("previous_close") or q.get("adjusted_previous_close") or 0)
            return {
                "bid": bid if bid > 0 else 0.0,
                "ask": ask if ask > 0 else 0.0,
                "last_trade_price": last if last > 0 else 0.0,
                "last_extended_hours_trade_price": last_ext if last_ext > 0 else 0.0,
                "last_trade_price_source": str(q.get("last_trade_price_source") or ""),
                "previous_close": prev if prev > 0 else 0.0,
                "updated_at": str(q.get("updated_at") or ""),
                "raw": q,
            }
        except Exception:
            return None

    def get_bid_ask(self, ticker, asset_type=""):
        snap = self.get_equity_quote_snapshot(ticker, asset_type)
        if not isinstance(snap, dict):
            return None
        bid, ask = float(snap.get("bid") or 0), float(snap.get("ask") or 0)
        return (bid, ask) if bid > 0 and ask > 0 else None

    def _get_crypto_order_limits(self, ticker):
        """Return (qty_increment, min_order_qty) for Robinhood crypto."""
        if not hasattr(self, "_crypto_limits_cache"):
            self._crypto_limits_cache = {}
        now = time.time()
        hit = self._crypto_limits_cache.get(ticker)
        # (ts, inc, min_qty) — 1h TTL; never stick forever on a bad default
        if isinstance(hit, tuple) and len(hit) == 3 and now - float(hit[0] or 0) < 3600.0:
            return float(hit[1]), float(hit[2])
        # Legacy 2-tuple cache from older builds
        if isinstance(hit, tuple) and len(hit) == 2:
            return float(hit[0]), float(hit[1])

        pepe_like = str(ticker).upper() in ("PEPE", "SHIB", "BONK")
        inc = 1.0 if pepe_like else 0.000001
        min_qty = inc
        try:
            raw_info = r.crypto.get_crypto_info(ticker)
            info = raw_info if isinstance(raw_info, dict) else {}
            raw_inc = info.get("min_order_quantity_increment")
            if raw_inc is not None and float(raw_inc) > 0:
                inc = float(raw_inc)
                min_qty = inc
            for key in (
                "min_order_size",
                "crypto_min_order_size",
                "min_order_quantity",
            ):
                raw = info.get(key)
                if raw is None:
                    continue
                val = float(raw)
                if val > 0:
                    min_qty = max(min_qty, val)
            if min_qty < inc:
                min_qty = inc
            self._crypto_limits_cache[ticker] = (now, inc, min_qty)
            self._crypto_inc_cache[ticker] = inc
        except Exception:
            # Short negative TTL so a transient API blip doesn't stick all day
            self._crypto_limits_cache[ticker] = (now - 3500.0, inc, min_qty)
            self._crypto_inc_cache[ticker] = inc
        return inc, min_qty

    def _rh_crypto_market_order(self, side, ticker, qty_str, collar_pct=0.0, ref_id=None):
        """
        Market crypto order with the collar price on the pair's real tick.
        robin_stocks.order_crypto rounds sub-cent prices to 6 decimals (BONK
        ~$0.0000037 → $0.000004, ~8% off bid) and returns None on HTTP errors,
        so RH rejected sells intermittently with no reason logged.
        """
        from robin_stocks.robinhood.crypto import get_crypto_info, load_crypto_profile
        from robin_stocks.robinhood.helper import request_post
        from robin_stocks.robinhood.urls import order_crypto_url
        from uuid import uuid4

        info = get_crypto_info(ticker)
        info = info if isinstance(info, dict) else {}
        pair_id = info.get("id")
        if not pair_id:
            return None
        q = r.crypto.get_crypto_quote(ticker)
        q = q if isinstance(q, dict) else {}
        key = "bid_price" if side == "sell" else "ask_price"
        raw_px = q.get(key) or q.get("mark_price")
        if collar_pct and raw_px:
            bump = Decimal(str(collar_pct))
            raw_px = Decimal(str(raw_px)) * ((1 - bump) if side == "sell" else (1 + bump))
        tick = info.get("min_order_price_increment")
        price_str = rh_crypto_collar_price(raw_px, tick, side)
        if not price_str:
            return None
        payload = {
            "account_id": load_crypto_profile(info="id"),
            "currency_pair_id": pair_id,
            "price": price_str,
            "quantity": qty_str,
            "ref_id": ref_id or str(uuid4()),
            "side": side,
            "time_in_force": "gtc",
            "type": "market",
        }
        res = request_post(order_crypto_url(), payload, json=True, jsonify_data=False)
        if res is None:
            return None
        try:
            body = res.json()
        except Exception:
            body = {"detail": f"HTTP {getattr(res, 'status_code', '?')} (no JSON body)"}
        if isinstance(body, dict) and "id" not in body:
            body.setdefault("http_status", getattr(res, "status_code", None))
        return body

    def _rh_find_crypto_order_by_ref_id(self, ref_id, *, ticker="", side=""):
        """
        Reconcile a Robinhood crypto order by client ref_id before any retry.
        Returns ("found", order_dict), ("not_found", None), or ("error", None).
        """
        if not ref_id:
            return "error", None
        try:
            getter = (
                getattr(r.orders, "get_all_crypto_orders", None)
                or getattr(r.orders, "get_all_open_crypto_orders", None)
            )
            if getter is None:
                _log.warning(
                    "[Robinhood] crypto order reconciliation unavailable (no order-list API) "
                    "for %s %s ref_id=%s",
                    side, ticker, ref_id,
                )
                return "error", None
            orders = getter()
        except Exception as e:
            _log.warning(
                "[Robinhood] crypto order reconciliation failed for %s %s ref_id=%s: %s",
                side, ticker, ref_id, _safe_exc(e),
            )
            return "error", None
        if not isinstance(orders, list):
            _log.warning(
                "[Robinhood] crypto order reconciliation returned non-list (%s) for %s %s ref_id=%s",
                type(orders).__name__, side, ticker, ref_id,
            )
            return "error", None
        target = str(ref_id)
        # Scan the whole returned list: truncating to the first N can miss
        # the just-placed order if the API returns oldest-first or the
        # account has many orders, and a miss here is what allows a retry.
        # A ref_id match counts even without an id yet -- the caller treats
        # that as state-unknown rather than re-firing.
        for o in orders:
            if isinstance(o, dict) and str(o.get("ref_id") or "") == target:
                return "found", o
        return "not_found", None

    def _rh_submit_crypto_market_order_safe(self, side, ticker, qty_str, collar_pct=0.0):
        """
        Idempotent Robinhood crypto market order submission.

        Reuses a single client ref_id across attempts. If the first call returns None
        (e.g. HTTP timeout after Robinhood accepted the order), reconciles recent/open
        crypto orders by ref_id before retrying. If reconciliation fails or the retry
        still returns None with no matching order, fails closed with state_unknown=True
        instead of blind re-firing.

        Returns (res_or_none, state_unknown: bool).
        """
        ref_id = str(uuid4())
        try:
            res = self._rh_crypto_market_order(
                side, ticker, qty_str, collar_pct=collar_pct, ref_id=ref_id
            )
        except Exception as e:
            # A raised timeout can still mean Robinhood accepted the order.
            # Reconcile by ref_id; never retry after an exception, because
            # "not in the list yet" may just be visibility lag.
            _log.warning(
                "[Robinhood] crypto %s %s (qty=%s, ref_id=%s) raised (%s) -- "
                "reconciling before deciding",
                side, ticker, qty_str, ref_id, _safe_exc(e),
            )
            status, match = self._rh_find_crypto_order_by_ref_id(
                ref_id, ticker=ticker, side=side
            )
            if status == "found" and match.get("id"):
                return match, False
            return None, True
        if res is not None:
            return res, False

        # Empty response -- RH may have accepted the order before timing out.
        # Poll the order list a few times before concluding "not placed":
        # a single check 0.45s after submit can miss a just-accepted order.
        status, match = "not_found", None
        for _poll in range(3):
            time.sleep(0.45)
            status, match = self._rh_find_crypto_order_by_ref_id(
                ref_id, ticker=ticker, side=side
            )
            if status != "not_found":
                break
        if status == "found" and match.get("id"):
            _log.warning(
                "[Robinhood] crypto %s %s (qty=%s, ref_id=%s) returned empty response but "
                "reconciled existing order id=%s -- skipping retry",
                side, ticker, qty_str, ref_id, match.get("id"),
            )
            return match, False
        if status != "not_found":
            # "error", or a ref_id match with no id yet: state is unknown.
            _log.warning(
                "[Robinhood] crypto %s %s (qty=%s, ref_id=%s) returned empty response and "
                "order check did not confirm absence -- returning order state unknown (no retry)",
                side, ticker, qty_str, ref_id,
            )
            return None, True

        # Confirmed not present on Robinhood -- one idempotent retry with the SAME ref_id.
        try:
            res = self._rh_crypto_market_order(
                side, ticker, qty_str, collar_pct=collar_pct, ref_id=ref_id
            )
        except Exception as e:
            _log.warning(
                "[Robinhood] crypto %s %s (qty=%s, ref_id=%s) retry raised (%s) -- "
                "returning order state unknown",
                side, ticker, qty_str, ref_id, _safe_exc(e),
            )
            status, match = self._rh_find_crypto_order_by_ref_id(
                ref_id, ticker=ticker, side=side
            )
            if status == "found" and match.get("id"):
                return match, False
            return None, True
        if res is not None:
            return res, False

        status2, match2 = self._rh_find_crypto_order_by_ref_id(ref_id, ticker=ticker, side=side)
        if status2 == "found" and match2.get("id"):
            _log.warning(
                "[Robinhood] crypto %s %s (qty=%s, ref_id=%s) retry returned empty response "
                "but reconciled existing order id=%s",
                side, ticker, qty_str, ref_id, match2.get("id"),
            )
            return match2, False
        _log.warning(
            "[Robinhood] crypto %s %s (qty=%s, ref_id=%s) returned empty response after retry "
            "-- returning order state unknown",
            side, ticker, qty_str, ref_id,
        )
        return None, True

    # --- dust cleanup surface (see dust_cleanup.py) ---
    def dust_balance(self, ticker, is_crypto):
        clean = str(ticker).replace("-USD", "").upper()
        if not is_crypto:
            total, avail = self._rh_equity_qty_pair(clean)
            if total is None:
                return None
            return _exact_qty(total), _exact_qty(avail or 0)
        try:
            positions = r.crypto.get_crypto_positions()
        except Exception as e:
            _log.warning("[Robinhood] dust_balance crypto positions failed for %s: %s", clean, _safe_exc(e))
            return None
        if not isinstance(positions, list):
            return None
        for pos in positions:
            if not isinstance(pos, dict) or _rh_crypto_symbol(pos) != clean:
                continue
            total = _exact_qty(pos.get("quantity"))
            if total <= 0:
                total = _exact_qty(_rh_crypto_position_qty(pos))
            raw_avail = pos.get("quantity_available")
            avail = _exact_qty(raw_avail) if raw_avail is not None else total
            return total, min(avail, total)
        return Decimal(0), Decimal(0)

    def dust_release(self, ticker):
        clean = str(ticker).replace("-USD", "").upper()
        try:
            info = r.crypto.get_crypto_info(clean) or {}
            pair_id = info.get("id")
            for o in r.orders.get_all_open_crypto_orders() or []:
                if (isinstance(o, dict) and o.get("currency_pair_id") == pair_id
                        and str(o.get("side") or "").lower() == "sell"):
                    self.cancel_order(o.get("id"), is_crypto=True)
        except Exception:
            pass

    def dust_limits(self, ticker):
        clean = str(ticker).replace("-USD", "").upper()
        try:
            info = r.crypto.get_crypto_info(clean)
            if not isinstance(info, dict):
                return None
            if str(info.get("tradability") or "tradable") != "tradable":
                return None
            step = _exact_qty(info.get("min_order_quantity_increment"))
            if step <= 0:
                return None
            min_qty = max(step, _exact_qty(info.get("min_order_size")))
            ba = self.get_bid_ask(clean, "crypto")
            if not ba:
                return None
            asset = info.get("asset_currency") if isinstance(info.get("asset_currency"), dict) else {}
            fine = _exact_qty(asset.get("increment"))
            return {
                "step": step, "min_qty": min_qty, "min_notional": Decimal("0.02"),
                "topup": Decimal("1.25"), "topup_fallback": Decimal("5.25"),
                "fine_step": fine if 0 < fine < step else Decimal(0),
                "try_exact": True, "bid": _exact_qty(ba[0]), "ask": _exact_qty(ba[1]),
            }
        except Exception:
            return None

    def dust_order(self, side, ticker, qty, *, exact=False, attempt=0):
        from uuid import uuid4
        import dust_cleanup as dc
        clean = str(ticker).replace("-USD", "").upper()
        qty_s = dc.fmt_qty(Decimal(qty))
        collar = 0.005 if side == "buy" else min(0.03, 0.01 * (attempt + 1))
        ref = str(uuid4())
        try:
            res = self._rh_crypto_market_order(side, clean, qty_s, collar_pct=collar, ref_id=ref)
        except Exception as e:
            res = {"detail": str(e) or repr(e)}
            if side == "buy":
                return dc.order_result(False, f"No confirmation from Robinhood ({res['detail']})",
                                       pending=True)
        if res is None and side == "buy":
            return dc.order_result(False, "No response from Robinhood", pending=True)
        oid = res.get("id") if isinstance(res, dict) else None
        if not oid:
            err = self._format_rh_order_error(res, what=f"crypto {side} {clean}")
            low = err.lower()
            size = any(k in low for k in ("too small", "at least", "minimum", "min ", "422", "400"))
            return dc.order_result(False, err, size_reject=size)
        ok, state = self.confirm_order(oid, is_crypto=True, timeout_sec=20)
        label = "Dust Top-up" if side == "buy" else "Dust Sell-All"
        if ok:
            return dc.order_result(True, f"Crypto {label} Filled ({qty_s})", oid, qty=qty)
        dead = ("cancelled", "canceled", "rejected", "failed")
        if str(state or "").lower() not in dead:
            self.cancel_order(oid, is_crypto=True)
            ok2, state = self.confirm_order(oid, is_crypto=True, timeout_sec=6)
            if ok2:
                return dc.order_result(True, f"Crypto {label} Filled ({qty_s})", oid, qty=qty)
        done = str(state or "").lower() in dead
        part = Decimal(0)
        if side == "buy":
            try:
                part = _exact_qty((r.orders.get_crypto_order_info(oid) or {}).get("cumulative_quantity"))
            except Exception:
                part = Decimal(qty)  # unknown: go check the balance and unwind
        return dc.order_result(
            False, f"Crypto {label} {state if done else 'Pending'} ({state})", oid,
            pending=not done, partial=part > 0, qty=part or qty,
        )

    def dust_sell_equity(self, ticker, qty):
        import dust_cleanup as dc
        sellable, _iid, why = self._rh_equity_sellable(ticker)
        if not sellable:
            return dc.order_result(False, str(why))
        try:
            res = r.order_sell_fractional_by_quantity(
                ticker, float(qty), timeInForce="gfd",
                extendedHours=False, market_hours="regular_hours",
            )
        except Exception as e:
            return dc.order_result(False, str(e) or repr(e))
        if not (isinstance(res, dict) and res.get("id")):
            return dc.order_result(False, self._format_rh_order_error(res, what=f"sell {ticker}"))
        oid = res["id"]
        ok, state = self.confirm_order(oid, is_crypto=False, timeout_sec=20)
        if ok:
            return dc.order_result(True, f"Dust Sell-All Filled ({dc.fmt_qty(qty)})", oid, qty=qty)
        dead = str(state).lower() in ("cancelled", "canceled", "rejected", "failed")
        return dc.order_result(False, f"Dust Sell-All {'Pending' if not dead else state} ({state})",
                               oid, pending=not dead)

    def position_is_dust(self, ticker, shares, price, asset_type=""):
        """True when RH cannot sell this size (crypto min qty or stock <$1 fractional)."""
        try:
            shares = float(shares)
            price = float(price)
        except Exception:
            return True, "invalid size/price"
        if shares <= 0 or price <= 0:
            return True, "invalid size/price"

        is_crypto = "crypto" in str(asset_type).lower() or is_known_crypto(ticker)
        notional = shares * price
        if is_crypto:
            inc, min_qty = self._get_crypto_order_limits(ticker)
            d_inc = Decimal(str(inc))
            valid = (Decimal(str(shares)) / d_inc).quantize(Decimal("1"), rounding=ROUND_DOWN) * d_inc
            if float(valid) <= 0:
                return True, f"below RH qty increment ({inc})"
            if float(valid) + 1e-12 < float(min_qty):
                return True, f"below RH min qty ({min_qty} {ticker})"
            # RH also rejects tiny notionals on some pairs
            if notional < 1.0:
                return True, f"below ~$1 RH crypto floor (${notional:.4f})"
            return False, ""
        # Whole shares are always sell-eligible (penny/OTC bags can be <$1 notional).
        # Only block sub-$1 *fractional* equity (RH rejects those).
        if self._qty_is_whole_shares(shares):
            return False, ""
        if notional < 1.0:
            return True, f"stock fractional under $1 (${notional:.4f})"
        return False, ""

    def _rh_instrument_id_from_positions(self, ticker):
        """
        Resolve instrument UUID from open stock positions when symbol search fails
        (common for OTC / *Q delisted leftovers like GOEVQ).
        """
        clean = str(ticker).replace("-USD", "").upper().strip()
        if not clean:
            return None
        try:
            positions = r.get_open_stock_positions() or []
        except Exception:
            try:
                positions = r.account.get_open_stock_positions() or []
            except Exception:
                return None
        for pos in positions:
            if not isinstance(pos, dict):
                continue
            try:
                qty = float(pos.get("quantity") or pos.get("shares") or 0)
            except (TypeError, ValueError):
                qty = 0.0
            if qty <= 0:
                continue
            inst_url = pos.get("instrument") or pos.get("instrument_url") or ""
            if not inst_url:
                continue
            try:
                from robin_stocks.robinhood.helper import request_get
                inst = request_get(inst_url, "regular")
                if not isinstance(inst, dict):
                    continue
                sym = str(inst.get("symbol") or "").upper().strip()
                if sym == clean:
                    iid = inst.get("id")
                    if iid:
                        return str(iid)
            except Exception:
                continue
        return None

    def _rh_equity_sellable(self, ticker):
        """
        Return (ok, instrument_id_or_none, reason).
        ok=False when RH has no tradeable instrument for this symbol (OTC/delisted).
        Crypto must never use this — RH crypto has no equity instrument id.
        """
        clean = str(ticker).replace("-USD", "").upper().strip()
        if clean in KNOWN_CRYPTOS:
            return True, None, ""
        try:
            from robin_stocks.robinhood.stocks import id_for_stock
            iid = id_for_stock(clean)
            if iid:
                return True, str(iid), ""
        except Exception:
            pass
        iid = self._rh_instrument_id_from_positions(clean)
        if iid:
            return True, iid, ""
        hint = ""
        if len(clean) == 5 and clean.isalpha() and clean.endswith("Q"):
            hint = " (OTC/delisted *Q — often sell-only in Robinhood app, not API)"
        return False, None, (
            f"RH has no tradeable instrument for {clean}{hint}. "
            "Try selling in the Robinhood app; API cannot place the order."
        )

    def _get_crypto_qty_increment(self, ticker):
        if ticker in self._crypto_inc_cache:
            return self._crypto_inc_cache[ticker]
        inc, _min = self._get_crypto_order_limits(ticker)
        return float(inc)

    def _rh_place_fractional_order(self, symbol, quantity, side, use_ext_hours=False, time_in_force="gfd"):
        """
        Place a fractional equity order without robin_stocks' extended-hours bug.

        robin_stocks.orders.order() does int(quantity) whenever market_hours is
        'extended_hours' / 'all_day_hours', which turns e.g. 0.12 META into 0 and
        RH rejects with: quantity: Ensure this value is greater than 0.
        """
        from uuid import uuid4
        from datetime import datetime
        from robin_stocks.robinhood.helper import round_price, request_post
        from robin_stocks.robinhood.urls import orders_url
        from robin_stocks.robinhood.account import load_account_profile
        from robin_stocks.robinhood.stocks import get_instruments_by_symbols, get_latest_price

        symbol = str(symbol).upper().strip()
        side = str(side).lower().strip()
        qty = float(
            Decimal(str(quantity)).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
        )
        if qty <= 0:
            return {"detail": "quantity rounded to 0", "quantity": ["Ensure this value is greater than 0."]}

        use_ext = bool(use_ext_hours)
        price_type = "ask_price" if side == "buy" else "bid_price"

        def _safe_round_quote(raw, fallback=0.0):
            # get_latest_price can yield [None]; round_price(None) → TypeError
            try:
                if raw is None:
                    return float(fallback)
                return float(round_price(raw))
            except (TypeError, ValueError):
                return float(fallback)

        price = _safe_round_quote(
            next(iter(get_latest_price(symbol, price_type, use_ext) or []), None), 0.0
        )
        ask = _safe_round_quote(
            next(iter(get_latest_price(symbol, "ask_price", use_ext) or []), None), 0.0
        )
        bid = _safe_round_quote(
            next(iter(get_latest_price(symbol, "bid_price", use_ext) or []), None), 0.0
        )
        if price <= 0 and ask <= 0:
            return {"detail": f"No usable RH quote for {symbol}"}
        if price <= 0:
            price = ask
        instruments = get_instruments_by_symbols(symbol, info="url") or []
        if not instruments:
            return {"detail": f"No instrument URL for {symbol}"}

        market_hours = "extended_hours" if use_ext else "regular_hours"
        payload = {
            "account": load_account_profile(info="url"),
            "instrument": instruments[0],
            "symbol": symbol,
            "price": price,
            "ask_price": ask,
            "bid_ask_timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f"),
            "bid_price": bid,
            "quantity": qty,  # keep fractional — do NOT int()
            "ref_id": str(uuid4()),
            "type": "limit" if use_ext else "market",
            "time_in_force": time_in_force,
            "trigger": "immediate",
            "side": side,
            "market_hours": market_hours,
            "extended_hours": use_ext,
            "order_form_version": 4,
        }
        if not use_ext and side == "sell" and payload["type"] == "market":
            payload.pop("price", None)
        elif not use_ext and side == "buy":
            # Match robin_stocks regular-hours fractional buy behavior
            payload["preset_percent_limit"] = "0.05"
            payload["type"] = "limit"

        return request_post(orders_url(), payload, jsonify_data=True)

    def _rh_24h_blocked(self):
        blocked = getattr(self, "_rh_24h_blocked_names", None)
        if blocked is None:
            blocked = set()
            self._rh_24h_blocked_names = blocked
        return blocked

    def _rh_remember_24h_reject(self, ticker, res):
        """Cancel a rejected 24 Hour Market ticket and remember the name."""
        if not rh_not_on_24h_list(res):
            return False
        oid = res.get("id") if isinstance(res, dict) else None
        if oid:
            try:
                self.cancel_order(oid, is_crypto=False)
            except Exception:
                pass
        self._rh_24h_blocked().add(str(ticker).upper())
        return True

    def _rh_submit_all_day_limit(self, ticker, side, qty, limit_price):
        """
        Whole-share GFD limit with market_hours=all_day_hours.

        robin_stocks order_buy_limit / order_sell_limit cannot pass market_hours,
        so an overnight ticket would sit as an extended-hours limit until 7:00.
        Returns ('skip', message) or ('order', response).
        """
        sym = str(ticker).upper()
        if sym in self._rh_24h_blocked():
            return "skip", f"Skipped: {sym} is not on the Robinhood 24 Hour Market list"
        try:
            # Guard: robin_stocks round_price(None) / bad limit → TypeError
            if limit_price is None or float(limit_price) <= 0:
                return "skip", f"Skipped: invalid overnight limit for {sym}"
        except (TypeError, ValueError) as e:
            return "skip", f"Skipped: invalid overnight limit for {sym} ({e})"
        try:
            res = r.order(
                symbol=sym,
                quantity=int(qty),
                side=side,
                limitPrice=limit_price,
                stopPrice=None,
                account_number=None,
                timeInForce="gfd",
                extendedHours=True,
                jsonify=True,
                market_hours="all_day_hours",
            )
        except TypeError as e:
            err = str(e) if str(e).strip() else repr(e)
            if "NoneType" in err or "float" in err or "unsupported" in err.lower():
                return "skip", f"Skipped: RH 24h order price unavailable for {sym} ({err})"
            return "skip", f"Skipped: RH 24h order TypeError for {sym} ({err})"
        except Exception as e:
            err = str(e) if str(e).strip() else repr(e)
            return "skip", f"Skipped: RH 24h order failed for {sym} ({err})"
        if self._rh_remember_24h_reject(sym, res):
            return "skip", f"Skipped: {sym} is not on the Robinhood 24 Hour Market list"
        if isinstance(res, dict) and res.get("id"):
            echoed = str(res.get("market_hours") or "").lower()
            if echoed in ("extended_hours", "regular_hours"):
                try:
                    self.cancel_order(res.get("id"), is_crypto=False)
                except Exception:
                    pass
                self._rh_24h_blocked().add(sym)
                return (
                    "skip",
                    f"Skipped: {sym} is not on the Robinhood 24 Hour Market "
                    f"(order was not accepted as all_day_hours)",
                )
        return "order", res

    def place_buy_order(self, ticker, asset_type, price, trade_dollars, offset_pct, use_ext_hours,
                        market_hours="regular_hours", allow_fractional=True):
        is_crypto = "crypto" in asset_type.lower() or is_known_crypto(ticker)
        _skip = self._entry_safety_skip(
            is_crypto=is_crypto, use_ext_hours=use_ext_hours,
            market_hours=market_hours,
        )
        if _skip:
            return f"Skipped: {_skip}", 0.0, None
        if is_crypto:
            inc, min_qty = self._get_crypto_order_limits(ticker)
            d_inc = Decimal(str(inc))
            decimals = abs(d_inc.as_tuple().exponent)
            d_price = Decimal(str(price)) if price and price > 0 else Decimal("0")
            d_trade = Decimal(str(trade_dollars))
            d_qty = (d_trade / d_price) if d_price > 0 else Decimal("0")
            valid_qty_dec = (d_qty / d_inc).quantize(Decimal('1'), rounding=ROUND_DOWN) * d_inc
            if valid_qty_dec <= 0:
                return f"Skipped: Cannot afford 1 increment", 0.0, None
            if float(valid_qty_dec) + 1e-12 < float(min_qty):
                return f"Skipped: Below RH min order ({min_qty} {ticker})", 0.0, None
            # RH often 422s sub-$5 crypto notionals (esp. BTC). Qty ROUND_DOWN from an
            # exact $5 size can land a hair under the floor while display still shows $5.00.
            min_notional = max(
                Decimal("5.00"),
                (Decimal(str(min_qty)) * d_price) if d_price > 0 else Decimal("5.00"),
            )
            actual_spent_dec = valid_qty_dec * d_price
            if actual_spent_dec < min_notional:
                # Only bump when the *intended* size was already at/above the floor —
                # ROUND_DOWN to the qty increment is what dipped us under (shows as $5.00 < $5.00).
                if d_trade + Decimal("0.01") < min_notional:
                    return (
                        f"Skipped: Below RH crypto floor "
                        f"(${float(actual_spent_dec):.2f} < ${float(min_notional):.2f})",
                        0.0,
                        None,
                    )
                need_qty = (min_notional / d_price) if d_price > 0 else Decimal("0")
                bumped = (need_qty / d_inc).to_integral_value(rounding=ROUND_UP) * d_inc
                if bumped < Decimal(str(min_qty)):
                    bumped = (
                        (Decimal(str(min_qty)) / d_inc).to_integral_value(rounding=ROUND_UP) * d_inc
                    )
                bumped_spent = bumped * d_price
                # If still short (price tick / float edge), add one more increment.
                if bumped_spent < min_notional:
                    bumped = bumped + d_inc
                    bumped_spent = bumped * d_price
                max_bump = max(d_trade, min_notional) + (d_inc * d_price) + Decimal("0.02")
                if bumped_spent <= max_bump and bumped_spent >= min_notional:
                    valid_qty_dec = bumped
                    actual_spent_dec = bumped_spent
                else:
                    return (
                        f"Skipped: Below RH crypto floor "
                        f"(${float(actual_spent_dec):.2f} < ${float(min_notional):.2f})",
                        0.0,
                        None,
                    )
            safe_qty_str = format(float(valid_qty_dec), f".{decimals}f")
            actual_spent = float(actual_spent_dec)
            # Preflight quote — robin_stocks round_price(None) raises TypeError (NEAR/AMP spam).
            try:
                q = r.crypto.get_crypto_quote(ticker)
                ask = None
                if isinstance(q, dict):
                    ask = q.get("ask_price") or q.get("mark_price") or q.get("bid_price")
                if ask is None or float(ask) <= 0:
                    return (
                        f"Skipped: No RH crypto quote for {ticker} "
                        "(session soft-dead or API gap)",
                        0.0,
                        None,
                    )
            except (TypeError, ValueError) as e:
                return f"Skipped: RH crypto quote invalid for {ticker} ({e})", 0.0, None
            except Exception as e:
                return f"Skipped: RH crypto quote unavailable for {ticker} ({e})", 0.0, None
            try:
                res, state_unknown = self._rh_submit_crypto_market_order_safe(
                    "buy", ticker, safe_qty_str
                )
                if state_unknown:
                    return (
                        f"Fail: Order state unknown for RH crypto buy {ticker} "
                        "(empty response; verify on Robinhood before retrying)",
                        0.0,
                        None,
                    )
                if isinstance(res, dict) and 'id' in res:
                    oid = res['id']
                    conf, state = self.confirm_order(oid, is_crypto=True, timeout_sec=20, ticker=ticker)
                    if not conf and state and any(
                        x in str(state).lower() for x in ("reject", "fail", "cancel", "unconfirm")
                    ):
                        return f"Skipped: RH rejected ({state})", 0.0, None
                    if oid and not conf:
                        return self._rh_cancel_unfilled(oid, state, is_crypto=True)
                    tag = "Filled" if conf else f"Pending/{state}"
                    return f"Crypto Buy {tag} ({actual_spent:.2f})", actual_spent, oid
                err = self._format_rh_order_error(res, what=f"crypto buy {ticker}")
                if "422" in err or res is None:
                    return f"Skipped: RH rejected small/invalid crypto size ({err})", 0.0, None
                return f"Fail: {err}", 0.0, None
            except TypeError as e:
                # round_price(None) inside robin_stocks when quote vanishes mid-call
                err = str(e) if str(e).strip() else repr(e)
                if "NoneType" in err or "float" in err:
                    return f"Skipped: RH crypto price unavailable ({err})", 0.0, None
                return f"Fail: {err}", 0.0, None
            except Exception as e:
                err = str(e) if str(e).strip() and str(e).strip().lower() != "none" else repr(e)
                if "422" in err:
                    return f"Skipped: RH 422 (size/limits) for {ticker}", 0.0, None
                return f"Fail: {err}", 0.0, None

        # Prefer dollar fractional when RH allows it for this session.
        # Overnight / late extended: fractionals OFF — whole-share limit only.
        if str(market_hours) == "all_day_hours":
            allow_fractional = False
        if allow_fractional:
            # Dec 30 audit #3: only a definitive rejection dict may fall
            # through to the whole-share limit below. None / non-dict /
            # exception can mean the fractional order was accepted before
            # the response was lost -- falling through would double-buy.
            frac_unknown = False
            try:
                want_ext = bool(use_ext_hours or market_hours == "extended_hours")
                if want_ext:
                    # Convert $ → shares ourselves; bypass robin_stocks int(qty) bug
                    ask = float(price) if price and price > 0 else 0.0
                    if ask <= 0:
                        try:
                            from robin_stocks.robinhood.stocks import get_latest_price
                            from robin_stocks.robinhood.helper import round_price
                            ask = float(round_price(next(iter(get_latest_price(ticker, "ask_price", True)), 0.0)))
                        except Exception:
                            ask = 0.0
                    frac_shares = (float(trade_dollars) / ask) if ask > 0 else 0.0
                    res = self._rh_place_fractional_order(
                        ticker, frac_shares, "buy", use_ext_hours=True, time_in_force="gfd"
                    )
                else:
                    res = r.order_buy_fractional_by_price(
                        ticker, trade_dollars, timeInForce="gfd",
                        extendedHours=False, market_hours="regular_hours",
                    )
                if isinstance(res, dict) and ("id" in res or "state" in res):
                    oid = res.get("id")
                    conf, state = self.confirm_order(oid, is_crypto=False, timeout_sec=45) if oid else (False, "unknown")
                    if oid and not conf:
                        return self._rh_cancel_unfilled(oid, state, is_crypto=False)
                    tag = "Filled" if conf else f"Pending/{state}"
                    suffix = " Ext" if want_ext else ""
                    return f"Buy Fractional{suffix} {tag} ({trade_dollars:.2f})", trade_dollars, oid
                frac_err = str(res)
                if not isinstance(res, dict):
                    frac_unknown = True
            except Exception as e:
                frac_err = str(e)
                frac_unknown = True

            if not use_ext_hours and market_hours == "regular_hours":
                return f"Fail: {frac_err}", 0.0, None

            if frac_unknown:
                _log.warning(
                    "[Robinhood] extended-hours fractional buy %s outcome unknown "
                    "(%s) -- not falling through to whole-share limit",
                    ticker, _safe_exc(frac_err),
                )
                return (
                    f"Fail: Order state unknown for RH fractional buy {ticker} "
                    "(empty/error response; verify on Robinhood before retrying)",
                    0.0,
                    None,
                )

            # Extended/overnight fallback: whole-share limit if we can afford 1 share
            qty_to_buy = int(trade_dollars / price) if price > 0 else 0
            if qty_to_buy < 1:
                return (
                    f"Skipped: Fractional unavailable ({frac_err[:80]}); "
                    f"cannot afford 1 whole share.",
                    0.0,
                    None,
                )
            limit_price = round(price * (1.0 + offset_pct), 4 if price < 1.0 else 2)
            res = r.order_buy_limit(
                symbol=ticker,
                quantity=qty_to_buy,
                limitPrice=limit_price,
                timeInForce="gfd",
                extendedHours=True,
            )
            if isinstance(res, dict) and ("id" in res or "state" in res):
                oid = res.get("id")
                conf, state = self.confirm_order(oid, is_crypto=False, timeout_sec=45) if oid else (False, "unknown")
                if oid and not conf:
                    return self._rh_cancel_unfilled(oid, state, is_crypto=False)
                tag = "Filled" if conf else f"Pending/{state}"
                return f"Buy Limit Ext {tag} ({qty_to_buy})", (qty_to_buy * limit_price), oid
            return f"Fail: {res}", 0.0, None

        # Session does not allow fractionals (overnight or late after-hours)
        qty_to_buy = int(trade_dollars / price) if price > 0 else 0
        if qty_to_buy < 1:
            return (
                "Skipped: Overnight/late session — RH blocks fractionals; "
                "need ≥1 whole share (fractionals resume ~7am ET / regular open).",
                0.0,
                None,
            )
        limit_price = round(price * (1.0 + offset_pct), 4 if price < 1.0 else 2)
        if str(market_hours) == "all_day_hours":
            kind, payload = self._rh_submit_all_day_limit(ticker, "buy", qty_to_buy, limit_price)
            if kind == "skip":
                return payload, 0.0, None
            res = payload
        else:
            res = r.order_buy_limit(
                symbol=ticker,
                quantity=qty_to_buy,
                limitPrice=limit_price,
                timeInForce="gfd",
                extendedHours=True,
            )
        if isinstance(res, dict) and ("id" in res or "state" in res):
            oid = res.get("id")
            conf, state = self.confirm_order(oid, is_crypto=False, timeout_sec=45) if oid else (False, "unknown")
            if (
                str(market_hours) == "all_day_hours"
                and oid
                and not conf
                and str(state).lower() in ("rejected", "failed", "cancelled", "canceled")
            ):
                try:
                    self.cancel_order(oid, is_crypto=False)
                except Exception as e:
                    _log.warning("[Robinhood] cancel_order after rejected overnight buy failed (ticker=%s, order_id=%s): %s", ticker, oid, _safe_exc(e))
                return (
                    f"Fail: Robinhood rejected the overnight order ({state})",
                    0.0,
                    None,
                )
            if oid and not conf:
                return self._rh_cancel_unfilled(oid, state, is_crypto=False)
            tag = "Filled" if conf else f"Pending/{state}"
            label = "24h" if str(market_hours) == "all_day_hours" else "Ext"
            return f"Buy Limit {label} {tag} ({qty_to_buy})", (qty_to_buy * limit_price), oid
        if str(market_hours) == "all_day_hours" and self._rh_remember_24h_reject(ticker, res):
            return (
                f"Skipped: {str(ticker).upper()} is not on the Robinhood 24 Hour Market list",
                0.0,
                None,
            )
        return f"Fail: {res}", 0.0, None

    def _rh_cancel_unfilled(self, oid, state, *, is_crypto=False):
        """
        After confirm timeout: crypto still cancels (GTC can lock BP).
        Equity leaves the order working — cancelling EXT 'queued' limits floods
        Robinhood emails and makes Advisor re-fire the same ticket.
        """
        if not is_crypto:
            return (
                f"Buy submitted pending fill ({state}; left working)",
                0.0,
                oid,
            )
        ok_c, c_st = False, "no_id"
        try:
            ok_c, c_st = self.cancel_order(oid, is_crypto=is_crypto)
        except Exception as e:
            ok_c, c_st = False, str(e)[:80]
        if ok_c:
            return f"Skipped: Limit unfilled ({state}) — cancelled", 0.0, None
        return (
            f"Buy submitted pending fill ({state}; left working)",
            0.0,
            oid,
        )

    @staticmethod
    def _format_rh_order_error(res, what="order"):
        """Turn None/opaque RH responses into a journal-usable error string."""
        if res is None:
            return (
                f"RH {what} returned empty response (None) — "
                "auth expired, rate-limit, or API unavailable"
            )
        if isinstance(res, dict):
            for key in ("detail", "error", "message", "msg", "non_field_errors", "reason"):
                val = res.get(key)
                if val:
                    return f"{what}: {val}"
            for key in ("errors", "error_response"):
                val = res.get(key)
                if val:
                    return f"{what}: {val}"
            if not res:
                return f"RH {what} returned empty dict"
            return f"{what}: {res}"
        s = str(res).strip()
        if not s or s.lower() == "none":
            return f"RH {what} returned no detail"
        return s

    def _rh_equity_qty_pair(self, ticker):
        """
        (total, available) for an RH equity lot from open positions.

        build_holdings only exposes total quantity. Dollar-fractional fills near 1 share
        (F Mon 11/9: ~$12.52 → spent/price invented qty=1.0) and shares held for sells
        need available = quantity − held, or sells/stops ask for 1 and RH says not enough.
        """
        clean = str(ticker).replace("-USD", "").upper().strip()
        if not clean:
            return None, None
        try:
            positions = r.get_open_stock_positions() or []
        except Exception:
            try:
                positions = r.account.get_open_stock_positions() or []
            except Exception:
                positions = []
        iid = None
        try:
            from robin_stocks.robinhood.stocks import id_for_stock
            iid = id_for_stock(clean)
        except Exception:
            iid = None
        iid_s = str(iid or "")
        for pos in positions or []:
            if not isinstance(pos, dict):
                continue
            total = _rh_parse_qty(pos.get("quantity") or pos.get("shares"))
            if total <= 0:
                continue
            inst = str(pos.get("instrument") or pos.get("instrument_url") or "")
            match = bool(iid_s) and iid_s in inst
            if not match and not iid_s:
                # Last resort: resolve symbol (rare path when id_for_stock fails).
                try:
                    from robin_stocks.robinhood.helper import request_get
                    info = request_get(inst, "regular") if inst else None
                    sym = str((info or {}).get("symbol") or "").upper().strip()
                    match = sym == clean
                except Exception:
                    match = False
            if not match:
                continue
            held = 0.0
            for key in (
                "shares_held_for_sells",
                "shares_held_for_buys",
                "shares_held_for_options_collateral",
                "shares_pending_from_options_events",
            ):
                held += _rh_parse_qty(pos.get(key))
            avail = max(0.0, float(total) - float(held))
            for key in ("shares_available_for_closes", "quantity_available"):
                a = _rh_parse_qty(pos.get(key))
                if a > 0:
                    avail = min(avail, a) if avail > 0 else a
            return float(total), float(avail)
        # Fallback: build_holdings total only (available unknown).
        try:
            holdings = r.build_holdings()
            if isinstance(holdings, dict):
                data = holdings.get(clean) or holdings.get(ticker)
                if isinstance(data, dict):
                    qty = _rh_parse_qty(data.get("quantity"))
                    if qty > 0:
                        return float(qty), float(qty)
        except Exception as e:
            _log.warning("[Robinhood] equity qty lookup failed for %s: %s", clean, _safe_exc(e))
        return None, None

    def _live_sellable_qty(self, ticker, is_crypto):
        """Fresh broker position qty for full exits (avoids stale UI / truncated sells)."""
        clean = str(ticker).replace("-USD", "").upper()
        try:
            if is_crypto:
                positions = r.crypto.get_crypto_positions() or []
                for pos in positions:
                    if not isinstance(pos, dict):
                        continue
                    if _rh_crypto_symbol(pos) != clean:
                        continue
                    qty = _rh_crypto_position_qty(pos)
                    if qty > 0:
                        return qty
                return None
            _total, avail = self._rh_equity_qty_pair(clean)
            if avail is not None and avail > 0:
                return float(avail)
            if _total is not None and _total > 0:
                return float(_total)
        except Exception as e:
            _log.warning("[Robinhood] live sellable qty lookup failed for %s (is_crypto=%s): %s", clean, is_crypto, _safe_exc(e))
        return None

    @staticmethod
    def _qty_is_whole_shares(shares_val):
        try:
            d = Decimal(str(shares_val))
            return d >= 1 and d == d.to_integral_value()
        except Exception:
            return False

    def place_sell_order(self, ticker, asset_type, price, shares_val, offset_pct, use_ext_hours,
                         market_hours="regular_hours", allow_fractional=True, sell_all=False):
        is_crypto = "crypto" in asset_type.lower() or is_known_crypto(ticker)
        # RH has no native sell-all endpoint — refresh live qty and never int-truncate fractionals.
        if sell_all:
            live_qty = self._live_sellable_qty(ticker, is_crypto)
            if live_qty is not None and live_qty > 0:
                shares_val = live_qty

        all_tag = "Sell-All" if sell_all else "Sell"

        if is_crypto:
            inc, min_qty = self._get_crypto_order_limits(ticker)
            d_inc = Decimal(str(inc))
            decimals = abs(d_inc.as_tuple().exponent)
            d_qty = Decimal(str(shares_val))
            valid_qty_dec = (d_qty / d_inc).quantize(Decimal('1'), rounding=ROUND_DOWN) * d_inc
            if valid_qty_dec <= 0:
                return "Skipped: Quantity too small", None
            if float(valid_qty_dec) + 1e-12 < float(min_qty):
                return f"Skipped: Dust below RH min ({min_qty} {ticker})", None
            safe_qty_str = format(float(valid_qty_dec), f".{decimals}f")
            try:
                res, state_unknown = self._rh_submit_crypto_market_order_safe(
                    "sell", ticker, safe_qty_str
                )
                if state_unknown:
                    return (
                        f"Fail: Order state unknown for RH crypto sell {ticker} "
                        "(empty response; verify on Robinhood before retrying)",
                        None,
                    )
                if isinstance(res, dict) and 'id' in res:
                    oid = res['id']
                    conf, state = self.confirm_order(oid, is_crypto=True, ticker=ticker)
                    tag = "Filled" if conf else f"Pending/{state}"
                    return f"Crypto {all_tag} {tag} ({safe_qty_str})", oid
                # RH sometimes returns validation errors as dict without id (or None)
                err = self._format_rh_order_error(res, what=f"crypto sell {ticker}")
                if "too small" in err.lower() or "at least" in err.lower():
                    return f"Skipped: {err}", None
                return f"Fail: {err}", None
            except Exception as e:
                err = str(e) if str(e).strip() and str(e).strip().lower() != "none" else repr(e)
                if "too small" in err.lower() or "at least" in err.lower():
                    return f"Skipped: {err}", None
                return f"Fail: {err}", None

        if price <= 0:
            return "Skipped: No valid market price (delisted/untradeable)", None

        sellable, _iid, why_blocked = self._rh_equity_sellable(ticker)
        if not sellable:
            return f"Skipped: {why_blocked}", None
        if str(market_hours) == "all_day_hours":
            allow_fractional = False

        def _is_instrument_miss(err):
            e = str(err or "").lower()
            return (
                "list index" in e
                or "not a valid" in e
                or "no instrument" in e
                or "instrument" in e and "none" in e
            )

        # Overnight / late AH: fractionals blocked. Peel whole-share floor so mixed
        # lots (e.g. 2.99 ACHR) still exit risk instead of no-op skip spam every cycle.
        peel_partial = False
        if not allow_fractional and not self._qty_is_whole_shares(shares_val):
            try:
                whole = int(
                    Decimal(str(shares_val)).to_integral_value(rounding=ROUND_DOWN)
                )
            except Exception:
                whole = 0
            if whole >= 1:
                try:
                    peel_partial = float(shares_val) - float(whole) > 1e-6
                except Exception:
                    peel_partial = True
                shares_val = float(whole)
            else:
                return (
                    "Skipped: Overnight/late session — RH blocks fractional equity sells "
                    "(OK again in extended ~7am ET or regular hours; after-hours "
                    "fractionals end ~7:30pm ET).",
                    None,
                )

        def _peel_tag(msg: str) -> str:
            if not peel_partial:
                return msg
            # Mark partial so GUI keeps basis/TTP on the leftover fractional.
            if "Sell-All" in msg:
                return msg.replace("Sell-All", "Sell-All partial peel", 1)
            return f"partial peel {msg}"

        # Whole-share-only path. offset<=0 → market; else limit with cancel→market on timeout.
        if self._qty_is_whole_shares(shares_val):
            qty_to_sell = int(Decimal(str(shares_val)).to_integral_value())

            if str(market_hours) == "all_day_hours":
                slip = max(float(offset_pct or 0), 0.001)
                limit_price = round(price * (1.0 - slip), 4 if price < 1.0 else 2)
                kind, payload = self._rh_submit_all_day_limit(
                    ticker, "sell", qty_to_sell, limit_price,
                )
                if kind == "skip":
                    return payload, None
                res = payload
                if isinstance(res, dict) and ("id" in res or "state" in res):
                    oid = res.get("id")
                    conf, state = (
                        self.confirm_order(oid, is_crypto=False, timeout_sec=45)
                        if oid else (False, "unknown")
                    )
                    if conf:
                        return _peel_tag(f"{all_tag} Filled ({qty_to_sell})"), oid
                    if oid and str(state).lower() in (
                        "rejected", "failed", "cancelled", "canceled",
                    ):
                        try:
                            self.cancel_order(oid, is_crypto=False)
                        except Exception:
                            pass
                        return (
                            f"Fail: Robinhood rejected the overnight sell ({state})",
                            None,
                        )
                    return _peel_tag(
                        f"{all_tag} Limit 24h pending fill ({state}; left working) "
                        f"({qty_to_sell})"
                    ), oid
                if self._rh_remember_24h_reject(ticker, res):
                    return (
                        f"Skipped: {str(ticker).upper()} is not on the Robinhood 24 Hour Market list",
                        None,
                    )
                return f"Fail: {res}", None

            def _rh_market_sell(why_tag=""):
                res_m = r.order_sell_market(
                    symbol=ticker, quantity=qty_to_sell,
                    timeInForce="gfd", extendedHours=use_ext_hours,
                )
                if isinstance(res_m, dict) and ("id" in res_m or "state" in res_m):
                    oid = res_m.get("id")
                    conf, state = self.confirm_order(oid, is_crypto=False) if oid else (False, "unknown")
                    tag = "Filled" if conf else f"Pending/{state}"
                    suffix = f" {why_tag}" if why_tag else ""
                    return _peel_tag(f"{all_tag} market{suffix} {tag} ({qty_to_sell})"), oid
                return None, res_m

            def _not_enough(err) -> bool:
                return "not enough shares" in str(err or "").lower()

            def _retry_fractional_from_live(fail_detail):
                """
                RH often prints quantity as 1.0000 on a dollar-fractional lot (F 11/9–11/11)
                then rejects order_sell_market(1) with not enough shares. Peel under the
                integer (or use a sub-1 live qty) and retry fractional.
                """
                live = self._live_sellable_qty(ticker, False)
                peel = None
                if live is not None and float(live) > 0 and not self._qty_is_whole_shares(live):
                    peel = float(live)
                else:
                    # Live looks whole (or missing) but int sell just failed — haircut 1e-6.
                    raw = None
                    try:
                        _tot, _av = self._rh_equity_qty_pair(ticker)
                        raw = _av if (_av is not None and _av > 0) else _tot
                    except Exception:
                        raw = live
                    if raw is not None and float(raw) > 0:
                        d = Decimal(str(raw)).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
                        if d >= Decimal(str(qty_to_sell)):
                            d = Decimal(str(qty_to_sell)) - Decimal("0.000001")
                        peel = float(d) if d > 0 else None
                    if peel is None or peel <= 0:
                        d = Decimal(str(qty_to_sell)) - Decimal("0.000001")
                        peel = float(d) if d > 0 else None
                if peel is None or peel <= 0:
                    return None
                if not allow_fractional:
                    return (
                        "Skipped: Overnight/late session — RH blocks fractional equity sells "
                        "(OK again in extended ~7am ET or regular hours; after-hours "
                        "fractionals end ~7:30pm ET).",
                        None,
                    )
                return ("__FRAC__", float(peel), fail_detail)

            force_frac = False
            if float(offset_pct or 0) <= 0:
                try:
                    out, raw = _rh_market_sell()
                    if out:
                        return out
                    if _not_enough(raw):
                        retry = _retry_fractional_from_live(raw)
                        if retry and retry[0] == "__FRAC__":
                            shares_val = retry[1]
                            force_frac = True
                        elif retry:
                            return retry
                        else:
                            return f"Fail: {raw}", None
                    else:
                        return f"Fail: {raw}", None
                except Exception as e:
                    if _is_instrument_miss(e):
                        return (
                            f"Skipped: RH cannot trade {str(ticker).upper()} via API "
                            "(OTC/delisted). Sell in the Robinhood app if the position still shows.",
                            None,
                        )
                    if _not_enough(e):
                        retry = _retry_fractional_from_live(e)
                        if retry and retry[0] == "__FRAC__":
                            shares_val = retry[1]
                            force_frac = True
                        elif retry:
                            return retry
                        else:
                            return f"Fail: {e}", None
                    return f"Fail: {e}", None

            if not force_frac:
                limit_price = round(price * (1.0 - float(offset_pct)), 4 if price < 1.0 else 2)
                try:
                    res = r.order_sell_limit(
                        symbol=ticker, quantity=qty_to_sell, limitPrice=limit_price,
                        timeInForce="gfd", extendedHours=use_ext_hours,
                    )
                    if isinstance(res, dict) and ("id" in res or "state" in res):
                        oid = res.get("id")
                        conf, state = self.confirm_order(
                            oid, is_crypto=False, timeout_sec=45,
                        ) if oid else (False, "unknown")
                        if conf:
                            return _peel_tag(f"{all_tag} Filled ({qty_to_sell})"), oid
                        # Unfilled / timed out — cancel and market so disaster/exit rails don't stall
                        if oid:
                            try:
                                self.cancel_order(oid, is_crypto=False)
                            except Exception:
                                pass
                        try:
                            out, raw = _rh_market_sell("after limit timeout")
                            if out:
                                return out
                            if _not_enough(raw):
                                retry = _retry_fractional_from_live(raw)
                                if retry and retry[0] == "__FRAC__":
                                    shares_val = retry[1]
                                    force_frac = True
                                elif retry:
                                    return retry
                                else:
                                    return f"Fail: limit {state}; market {raw}", None
                            return f"Fail: limit {state}; market {raw}", None
                        except Exception as e2:
                            if _is_instrument_miss(e2):
                                return (
                                    f"Skipped: RH cannot trade {str(ticker).upper()} via API "
                                    "(OTC/delisted). Sell in the Robinhood app if the position still shows.",
                                    None,
                                )
                            return f"Fail: limit {state}; market {e2}", None
                    # Limit rejected / empty — try market once (OTC leftovers sometimes need it)
                    if not force_frac:
                        try:
                            out, raw = _rh_market_sell()
                            if out:
                                return out
                            if _not_enough(raw):
                                retry = _retry_fractional_from_live(raw)
                                if retry and retry[0] == "__FRAC__":
                                    shares_val = retry[1]
                                    force_frac = True
                                elif retry:
                                    return retry
                            if not force_frac:
                                return f"Fail: {raw or res}", None
                        except Exception as e2:
                            if _is_instrument_miss(e2):
                                return (
                                    f"Skipped: RH cannot trade {str(ticker).upper()} via API "
                                    "(OTC/delisted). Sell in the Robinhood app if the position still shows.",
                                    None,
                                )
                            return f"Fail: {e2}", None
                except Exception as e:
                    err = str(e)
                    if _is_instrument_miss(err):
                        # Market fallback before giving up
                        try:
                            out, raw = _rh_market_sell()
                            if out:
                                return out
                        except Exception as e2:
                            if _is_instrument_miss(e2) or _is_instrument_miss(err):
                                return (
                                    f"Skipped: RH cannot trade {str(ticker).upper()} via API "
                                    "(OTC/delisted). Sell in the Robinhood app if the position still shows.",
                                    None,
                                )
                            return f"Fail: {e2}", None
                        return (
                            f"Skipped: RH cannot trade {str(ticker).upper()} via API "
                            "(OTC/delisted). Sell in the Robinhood app if the position still shows.",
                            None,
                        )
                    return f"Fail: {e}", None

            if force_frac:
                pass  # fall through to fractional path with corrected shares_val
            elif self._qty_is_whole_shares(shares_val):
                return f"Fail: whole-share sell exhausted", None

        # Fractional remainder / mixed integer+fractional / sub-1 share — sell exact qty
        if (shares_val * price) < 1.00:
            return f"Skipped: Fractional value under $1.00", None

        if not allow_fractional:
            return (
                "Skipped: Overnight/late session — RH blocks fractional equity sells "
                "(OK again in extended ~7am ET or regular hours; after-hours fractionals end ~7:30pm ET).",
                None,
            )

        try:
            want_ext = bool(use_ext_hours or market_hours == "extended_hours")
            if want_ext:
                # Bypass robin_stocks int(qty) bug on extended_hours fractionals
                res = self._rh_place_fractional_order(
                    ticker, shares_val, "sell", use_ext_hours=True, time_in_force="gfd"
                )
            else:
                res = r.order_sell_fractional_by_quantity(
                    ticker, shares_val, timeInForce="gfd",
                    extendedHours=False, market_hours="regular_hours",
                )
            if isinstance(res, dict) and ("id" in res or "state" in res):
                oid = res.get("id")
                conf, state = self.confirm_order(oid, is_crypto=False) if oid else (False, "unknown")
                tag = "Filled" if conf else f"Pending/{state}"
                suffix = " Ext" if want_ext else ""
                qty_lbl = format(float(shares_val), ".6f").rstrip("0").rstrip(".")
                return f"{all_tag}{suffix} {tag} ({qty_lbl})", oid
            err = str(res)
            if want_ext:
                return f"Skipped: Ext. Hours fractional not eligible ({err[:100]})", None
            return f"Fail: {res}", None
        except Exception as e:
            err = str(e)
            if _is_instrument_miss(err):
                return (
                    f"Skipped: RH cannot trade {str(ticker).upper()} via API "
                    "(OTC/delisted). Sell in the Robinhood app if the position still shows.",
                    None,
                )
            if use_ext_hours or market_hours == "extended_hours":
                return f"Skipped: Ext. Hours fractional rejected ({err[:100]})", None
            return f"Fail: {e}", None

    def confirm_order(self, order_id, is_crypto=False, timeout_sec=10, ticker=None):
        """Poll Robinhood until filled/cancelled/rejected or timeout."""
        if not order_id:
            return False, "no_id"
        self._last_fill_fee = None
        deadline = time.time() + timeout_sec
        last_state = "unknown"
        while time.time() < deadline:
            try:
                if is_crypto:
                    info = r.orders.get_crypto_order_info(order_id)
                else:
                    info = r.orders.get_stock_order_info(order_id)
                if isinstance(info, dict):
                    last_state = str(info.get('state') or info.get('status') or "unknown").lower()
                    if last_state in ("filled", "completed"):
                        try:
                            from analytics import extract_fee_dollars_from_order
                            self._last_fill_fee = extract_fee_dollars_from_order(info)
                        except Exception:
                            # RH fees field is common on stock fills
                            try:
                                if info.get("fees") is not None:
                                    self._last_fill_fee = float(info.get("fees"))
                            except (TypeError, ValueError):
                                pass
                        return True, last_state
                    if last_state in ("cancelled", "canceled", "rejected", "failed"):
                        return False, last_state
            except Exception as e:
                _log.warning(
                    "[Robinhood] confirm_order poll failed (ticker=%s, order_id=%s, is_crypto=%s): %s",
                    ticker or "?", order_id, is_crypto, _safe_exc(e),
                )
            time.sleep(1.2)
        return False, last_state

    def cancel_order(self, order_id, is_crypto=False):
        if not order_id:
            return False, "no_id"
        try:
            if is_crypto:
                cancel_fn = getattr(r, "cancel_crypto_order", None) or getattr(r.orders, "cancel_crypto_order", None)
                cancel_fn(order_id)
            else:
                cancel_fn = getattr(r, "cancel_stock_order", None) or getattr(r.orders, "cancel_stock_order", None)
                cancel_fn(order_id)
            return True, "cancelled"
        except Exception as e:
            return False, str(e)

    def cancel_open_equity_sells(self, ticker):
        """
        Cancel live RH equity sells and stops for this symbol before an exit.

        A trailing stop holds the share. Selling 1.0 while it is still live
        returns "Not enough shares," and the name can then be dropped with no fill.
        """
        try:
            orders = r.orders.get_all_open_stock_orders() or []
        except Exception as e:
            return 0, str(e)
        n = 0
        last = "none"
        for oid in open_equity_sell_ids(orders, ticker):
            ok, last = self.cancel_order(oid, is_crypto=False)
            if ok:
                n += 1
        return n, last

    def place_protective_stop(self, ticker, asset_type, quantity, entry_price, stop_pct,
                              trail_pct=None):
        """
        RH equities: prefer trailing stop at hard_stop % (disaster trail), else fixed stop-loss.
        RH crypto: no stop API — caller keeps software TTP.
        Note: RH stop APIs use extendedHours=False (RTH-centric). Overnight coverage is
        software TTP / flatten — do not assume broker stops protect AH/overnight.
        """
        is_crypto = "crypto" in str(asset_type).lower() or is_known_crypto(ticker)
        if is_crypto:
            return False, None, "RH crypto has no stop/trailing API — software TTP only"
        try:
            qty = float(quantity or 0)
            entry = float(entry_price or 0)
            stop_d = abs(float(stop_pct or 0))
            if qty <= 0 or entry <= 0 or stop_d <= 0:
                return False, None, "invalid qty/entry/stop"
            # RH rejects stops on fractional qty — TTP only (do not retry as "missing")
            if not self._qty_is_whole_shares(qty):
                return False, None, "fractional — broker stop N/A, TTP only"
            # RH rejects >8 decimal qty and non-integer trailing_peg percentages.
            qty_dec = Decimal(str(qty)).quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)
            if qty_dec <= 0:
                return False, None, "qty rounded to 0"
            qty_arg = int(qty_dec)  # whole shares only after gate above
            # Integer percent points (ceil so trail is at least as wide as configured)
            trail_pct_points = max(1, int(math.ceil(stop_d * 100.0 - 1e-12)))
            # 1) Trailing stop — rises with price; software TTP still handles tighter trails
            try:
                place_trail = getattr(r, "order_sell_trailing_stop", None) or getattr(r.orders, "order_sell_trailing_stop", None)
                res = place_trail(
                    str(ticker).upper(), qty_arg, trail_pct_points, "percentage",
                    timeInForce="gtc", extendedHours=False,
                )
                if isinstance(res, dict) and res.get("id"):
                    return True, res["id"], f"RH trailing stop {trail_pct_points}% (id={res['id'][:8]}…)"
                trail_err = str(res)
            except Exception as e:
                trail_err = str(e)
            # 2) Fixed stop-loss at hard_stop distance
            stop_price = round(entry * (1.0 - stop_d), 4 if entry < 1.0 else 2)
            try:
                place_stop = getattr(r, "order_sell_stop_loss", None) or getattr(r.orders, "order_sell_stop_loss", None)
                res = place_stop(
                    str(ticker).upper(), qty_arg, stop_price,
                    timeInForce="gtc", extendedHours=False,
                )
                if isinstance(res, dict) and res.get("id"):
                    return True, res["id"], f"RH stop-loss @ {stop_price} (id={res['id'][:8]}…)"
                # 3) Stop-limit fallback (limit a hair below stop)
                limit_price = round(stop_price * 0.995, 4 if entry < 1.0 else 2)
                place_sl = getattr(r, "order_sell_stop_limit", None) or getattr(r.orders, "order_sell_stop_limit", None)
                res2 = place_sl(
                    str(ticker).upper(), qty_arg, limit_price, stop_price,
                    timeInForce="gtc", extendedHours=False,
                )
                if isinstance(res2, dict) and res2.get("id"):
                    return True, res2["id"], f"RH stop-limit @ {stop_price}/{limit_price}"
                return False, None, f"RH stop failed (trail: {trail_err}; stop: {res})"
            except Exception as e:
                return False, None, f"RH stop failed (trail: {trail_err}; stop: {e})"
        except Exception as e:
            return False, None, f"RH protective stop error: {e}"


class CoinbaseAdapter(BaseBroker):
    """The Coinbase Advanced Trade translation layer."""
    def __init__(self):
        super().__init__()
        self.broker_id = "COINBASE"
        self.supports_equities = False
        self.supports_crypto = True
        self.supports_fractional_equities = False
        self.supports_extended_hours = False
        # Stop-limit GTC sell is implemented; overnight risk uses broker stop + TTP.
        self.supports_protective_stops = True
        self.min_equity_notional = 1.0
        self.client = None
        # Kill switch (default True — CB has no sandbox; uncheck to block live orders).
        self.live_trading_enabled = True
        self._last_request_ts = 0.0

    def login(self, credentials):
        RESTClient = _get_rest_client_class()
        if not RESTClient or not COINBASE_AVAILABLE:
            return False, "coinbase-advanced-py not installed"

        api_key = credentials.get('api_key')
        api_secret = credentials.get('api_secret')

        if not api_key or not api_secret:
            return False, "Missing CDP API Key or Secret"

        try:
            self.live_trading_enabled = bool(credentials.get("live_trading_enabled", True))
            self.client = RESTClient(api_key=api_key, api_secret=api_secret)
            data = self._cb_payload(self._cb_call(self.client.get_accounts, limit=1))

            if data and ("accounts" in data or _as_list(data.get("accounts"))):
                self.is_connected = True
                return True, "Success"
            return False, "Authentication Failed"
        except Exception as e:
            return False, str(e)

    def logout(self):
        self.client = None
        self.is_connected = False

    def _orders_allowed(self):
        if self.live_trading_enabled:
            return True, ""
        return False, (
            "Coinbase live trading is disabled. "
            "Enable coinbase_live_trading in Settings / Coinbase login to place orders."
        )

    def _cb_throttle(self):
        gap = _CB_MIN_REQUEST_GAP_SEC - (time.time() - self._last_request_ts)
        if gap > 0:
            time.sleep(gap)

    def _cb_retryable(self, exc):
        msg = str(exc or "").lower()
        status = getattr(exc, "status_code", None)
        if status in (429, 500, 502, 503, 504):
            return True
        return any(
            tok in msg
            for tok in (
                "429", "500", "502", "503", "504",
                "rate limit", "too many", "timeout", "temporar", "unavailable",
            )
        )

    def _cb_call(self, fn, *args, **kwargs):
        """Gap + exponential backoff on 429/5xx / transient SDK errors (ET-style)."""
        last_err = None
        for attempt in range(_CB_MAX_RETRIES):
            self._cb_throttle()
            try:
                return fn(*args, **kwargs)
            except Exception as e:
                last_err = e
                if attempt >= _CB_MAX_RETRIES - 1 or not self._cb_retryable(e):
                    raise
                time.sleep(min(8.0, (0.6 * (2 ** attempt)) + random.random() * 0.3))
            finally:
                self._last_request_ts = time.time()
        if last_err:
            raise last_err
        raise RuntimeError("Coinbase request failed after retries")

    def _cb_payload(self, res):
        return _cb_response_dict(res)

    def _fetch_all_accounts(self):
        """Helper to bypass Coinbase's 49-item default pagination limit."""
        all_accounts = []
        cursor = ""
        try:
            while True:
                if cursor:
                    res = self._cb_call(self.client.get_accounts, limit=250, cursor=cursor)
                else:
                    res = self._cb_call(self.client.get_accounts, limit=250)
                data = self._cb_payload(res)
                for acc in _as_list(data.get("accounts")):
                    if isinstance(acc, dict):
                        all_accounts.append(acc)

                cursor = data.get("cursor", "") or ""
                has_next = bool(data.get("has_next", False))
                if not has_next or not cursor:
                    break
        except Exception as e:
            print(f"Coinbase pagination error: {e}")
        return all_accounts

    def get_account_balances(self):
        if not self.is_connected:
            raise RuntimeError("Coinbase not connected")
        try:
            total_value = 0.0
            buying_power = 0.0
            accounts = self._fetch_all_accounts()

            for acc in accounts:
                if not isinstance(acc, dict):
                    continue
                # Nested {value,currency} can be string/None — never .get-chain on non-dicts
                avail = _money_value(acc.get("available_balance"))
                hold = _money_value(acc.get("hold"))
                total_qty = avail + hold
                currency = acc.get("currency")

                if total_qty > 0:
                    if currency == "USD" or currency == "USDC":
                        buying_power += avail
                        total_value += total_qty
                    else:
                        price = self.get_live_price(currency)
                        total_value += (total_qty * price)

            return total_value, buying_power
        except Exception as e:
            print(f"Coinbase get_account_balances error: {e}")
            raise

    def _cb_spot_avg_costs(self):
        """
        Map asset symbol → {"cost": per-unit avg, "mark": optional mark}.
        Prefers average_entry_price; else cost_basis total / crypto qty.
        Returns {} when portfolios API unavailable / unauthorized.
        """
        out = {}
        if not self.is_connected or not self.client:
            return out
        try:
            plist = self._cb_payload(self._cb_call(self.client.get_portfolios))
        except Exception:
            return out
        portfolios = _as_list(plist.get("portfolios"))
        if not portfolios:
            return out

        def _ptype(p):
            return str((p or {}).get("type") or "").upper()

        ordered = sorted(
            [p for p in portfolios if isinstance(p, dict)],
            key=lambda p: (0 if _ptype(p) == "DEFAULT" else 1, str(p.get("name") or "")),
        )
        for port in ordered:
            uuid = str(port.get("uuid") or "").strip()
            if not uuid:
                continue
            try:
                br = self._cb_payload(
                    self._cb_call(
                        self.client.get_portfolio_breakdown,
                        portfolio_uuid=uuid,
                        currency="USD",
                    )
                )
            except Exception:
                try:
                    br = self._cb_payload(
                        self._cb_call(self.client.get_portfolio_breakdown, portfolio_uuid=uuid)
                    )
                except Exception:
                    continue
            breakdown = br.get("breakdown") if isinstance(br.get("breakdown"), dict) else br
            spots = _as_list(
                (breakdown or {}).get("spot_positions")
                if isinstance(breakdown, dict)
                else None
            )
            for pos in spots:
                entry, mark = _cb_position_avg_entry(pos)
                if entry <= 0:
                    continue
                asset = str(pos.get("asset") or "").replace("-USD", "").upper().strip()
                if not asset:
                    continue
                prev = out.get(asset)
                if not prev or float(prev.get("cost") or 0) <= 0:
                    out[asset] = {"cost": entry, "mark": mark}
        return out

    def get_current_holdings(self):
        """
        Spot crypto with sellable size. Tiny leftovers Coinbase's app hides
        (sub-$1 / below product mins) are filtered so they don't show as phantoms.
        """
        assets = []
        if not self.is_connected:
            return assets
        # Match CB app hide-dust behavior (~$1) and our sell dust gate
        min_display_notional = 1.0
        _com = False
        try:
            import pythoncom
            pythoncom.CoInitialize()
            _com = True
        except Exception:
            pass
        try:
            accounts = self._fetch_all_accounts()
            avg_by_asset = {}
            try:
                avg_by_asset = self._cb_spot_avg_costs() or {}
            except Exception:
                avg_by_asset = {}

            for acc in accounts:
                if not isinstance(acc, dict):
                    continue
                avail = _money_value(acc.get("available_balance"))
                hold = _money_value(acc.get("hold"))
                total_qty = avail + hold
                currency = str(acc.get("currency") or "").replace("-USD", "").upper().strip()

                if total_qty > 0 and currency not in ["USD", "USDC", "USDT", "DAI"]:
                    meta = avg_by_asset.get(currency) or {}
                    try:
                        broker_cost = float(meta.get("cost") or 0.0)
                    except (TypeError, ValueError):
                        broker_cost = 0.0
                    try:
                        mark = float(meta.get("mark") or 0.0)
                    except (TypeError, ValueError):
                        mark = 0.0
                    if mark <= 0:
                        try:
                            mark = float(
                                self.get_live_price(currency, allow_yahoo_fallback=True) or 0.0
                            )
                        except Exception:
                            mark = 0.0
                    if mark > 0:
                        notional = float(total_qty) * mark
                        if notional + 1e-9 < min_display_notional:
                            continue
                        dust, _why = self.position_is_dust(
                            currency, total_qty, mark, "crypto"
                        )
                        if dust:
                            continue
                    row = {
                        "ticker": currency,
                        "shares": total_qty,
                        "cost": float(broker_cost or 0.0),
                        "type": "Ready (Crypto)",
                    }
                    if mark > 0:
                        row["price"] = mark
                        row["mark"] = mark
                    assets.append(row)
        except Exception as e:
            msg = str(e)
            if "0x8001010d" not in msg and "RPC_E_WRONG_THREAD" not in msg:
                print(f"Coinbase get_current_holdings error: {e}")
        finally:
            if _com:
                try:
                    import pythoncom
                    pythoncom.CoUninitialize()
                except Exception:
                    pass
        return assets

    def get_live_price(self, ticker, allow_yahoo_fallback=True, *, is_crypto=False):
        clean = str(ticker).replace("-USD", "").upper()
        # Hard block equity/ETF symbols — Coinbase has no SPY-USD etc (stops 404 spam)
        equity_block = {
            "SPY", "QQQ", "TQQQ", "SOXL", "NVDA", "AAPL", "TSLA", "AMD", "MSFT", "META",
            "AMZN", "VOO", "VTI", "IWM", "DIA", "PLTR", "SOUN", "SNDL", "PLUG", "GOEVQ",
            "SPCX", "NFLX", "GOOG", "GOOGL", "INTC", "BAC", "F", "GE", "DIS",
            "AMC", "SMCI", "GME", "MULN", "FFIE", "NIO", "RIVN", "LCID", "SOFI",
        }
        # is_crypto=True bypasses equity block for shared ticker codes traded as crypto
        if not is_crypto and (
            clean in equity_block
            or (len(clean) == 5 and clean.isalpha() and clean.endswith("Q"))
        ):
            return 0.0

        if self.is_connected and self.client:
            try:
                product_id = f"{clean}-USD"
                data = self._cb_payload(self._cb_call(self.client.get_product, product_id=product_id))
                if data.get("price"):
                    price = float(data["price"])
                    if price > 0:
                        return price
            except Exception:
                pass
        if not allow_yahoo_fallback:
            return 0.0
        try:
            df = yf.Ticker(f"{clean}-USD").history(period="1d")
            if not df.empty:
                return float(df["Close"].iloc[-1])
        except Exception:
            pass
        return 0.0

    def get_bid_ask(self, ticker, asset_type=""):
        if not getattr(self, "client", None):
            return None
        pid = f"{str(ticker).replace('-USD', '').upper()}-USD"
        try:
            data = self._cb_payload(
                self._cb_call(self.client.get_best_bid_ask, product_ids=[pid])
            )
            books = data.get("pricebooks") or []
            book = books[0] if books and isinstance(books[0], dict) else {}
            bids, asks = book.get("bids") or [], book.get("asks") or []
            bid = float((bids[0] or {}).get("price") or 0) if bids else 0.0
            ask = float((asks[0] or {}).get("price") or 0) if asks else 0.0
            return (bid, ask) if bid > 0 and ask > 0 else None
        except Exception:
            return None

    def _get_product_limits(self, ticker):
        """
        Return dict with base_increment, base_min_size, quote_min_size for a CB product.
        Cached per ticker with a short TTL so quote_increment cannot stick forever.
        """
        clean = str(ticker).replace("-USD", "").upper()
        if not hasattr(self, "_product_limits_cache"):
            self._product_limits_cache = {}
        hit = self._product_limits_cache.get(clean)
        if isinstance(hit, tuple) and len(hit) == 2:
            cached_at, cached_limits = hit
            try:
                age = time.time() - float(cached_at or 0)
            except (TypeError, ValueError):
                age = 1e9
            if age < 900.0 and isinstance(cached_limits, dict):
                return dict(cached_limits)
        elif isinstance(hit, dict):
            # Legacy untimed cache entry — refresh below
            pass

        limits = {
            "base_increment": 0.00000001,
            "base_min_size": 0.0,
            "quote_min_size": 1.0,
            "quote_increment": 0.01,
        }
        fetched = False
        if self.is_connected and self.client:
            try:
                data = self._cb_payload(
                    self._cb_call(self.client.get_product, product_id=f"{clean}-USD")
                )
                for key in (
                    "base_increment",
                    "base_min_size",
                    "quote_min_size",
                    "quote_increment",
                    "min_market_funds",
                ):
                    raw = data.get(key)
                    if raw is None:
                        continue
                    try:
                        val = float(raw)
                    except Exception:
                        continue
                    if key == "min_market_funds" and val > 0:
                        limits["quote_min_size"] = max(limits["quote_min_size"], val)
                        fetched = True
                    elif val > 0:
                        limits[key] = val
                        fetched = True
            except Exception:
                fetched = False
        if limits["base_min_size"] <= 0:
            limits["base_min_size"] = limits["base_increment"]
        # Only cache successful product fetches — never pin defaults forever.
        if fetched:
            self._product_limits_cache[clean] = (time.time(), dict(limits))
        return limits

    # --- dust cleanup surface (see dust_cleanup.py) ---
    def dust_holdings(self):
        """Coin balances including the sub-$1 leftovers hidden from Portfolio."""
        out = []
        if not self.is_connected:
            return out
        skip = {"USD", "USDC", "USDT", "DAI", "PYUSD", "EUR", "GBP", "EURC", "GUSD"}
        for acc in self._fetch_all_accounts() or []:
            if not isinstance(acc, dict):
                continue
            cur = str(acc.get("currency") or "").upper().strip()
            if str(acc.get("type") or "") in ("ACCOUNT_TYPE_STAKED_FUNDS", "ACCOUNT_TYPE_VAULT"):
                continue
            qty = _exact_qty(acc.get("available_balance")) + _exact_qty(acc.get("hold"))
            if qty <= 0 or not cur or cur in skip:
                continue
            data = self._dust_product(cur)
            if not data:
                continue
            px = float(_exact_qty(data.get("price")))
            if px > 0 and float(qty) * px < 5.0:
                out.append({"ticker": cur, "shares": qty, "cost": 0.0,
                            "type": "Ready (Crypto)", "price": px, "mark": px})
        return out

    def _dust_product(self, ticker):
        try:
            data = self._cb_payload(self._cb_call(self.client.get_product, product_id=f"{ticker}-USD"))
        except Exception:
            return {}
        if not isinstance(data, dict) or data.get("trading_disabled") or data.get("is_disabled") \
                or data.get("cancel_only") or data.get("view_only"):
            return {}
        return data

    def dust_balance(self, ticker, is_crypto=True):
        clean = str(ticker).replace("-USD", "").upper()
        accounts = self._fetch_all_accounts() or []
        if not accounts:
            return None
        for acc in accounts:
            if isinstance(acc, dict) and str(acc.get("currency") or "").upper() == clean:
                avail = _exact_qty(acc.get("available_balance"))
                return avail + _exact_qty(acc.get("hold")), avail
        return Decimal(0), Decimal(0)

    def dust_release(self, ticker):
        try:
            self.cancel_open_sells(ticker)
        except Exception:
            pass

    def dust_limits(self, ticker):
        clean = str(ticker).replace("-USD", "").upper()
        data = self._dust_product(clean)
        if not data:
            return None
        step = _exact_qty(data.get("base_increment"))
        if step <= 0:
            return None
        min_n = max(Decimal("1.00"), _exact_qty(data.get("quote_min_size")))
        ba = self.get_bid_ask(clean, "crypto")
        px = _exact_qty(data.get("price"))
        bid, ask = (_exact_qty(ba[0]), _exact_qty(ba[1])) if ba else (px, px)
        return {
            "step": step, "min_qty": max(step, _exact_qty(data.get("base_min_size"))),
            "min_notional": min_n * Decimal("1.05"), "topup": min_n * Decimal("1.25"),
            "fine_step": Decimal(0), "try_exact": False, "bid": bid, "ask": ask,
            "tick": _exact_qty(data.get("price_increment") or data.get("quote_increment")),
        }

    def dust_order(self, side, ticker, qty, *, exact=False, attempt=0):
        from uuid import uuid4
        import dust_cleanup as dc
        ok, reason = self._orders_allowed()
        if not ok:
            return dc.order_result(False, reason)
        clean = str(ticker).replace("-USD", "").upper()
        product = f"{clean}-USD"
        qty_s = dc.fmt_qty(Decimal(qty))
        cid = str(uuid4())
        label = "Dust Top-up" if side == "buy" else "Dust Sell-All"
        try:
            if side == "buy":
                lim = self.dust_limits(clean)
                if not lim or lim["tick"] <= 0:
                    return dc.order_result(False, f"No Coinbase book for {clean}")
                # Fixed base size keeps the combined balance on a whole step.
                px = dc.ceil_to(lim["ask"] * Decimal("1.01"), lim["tick"])
                res = self._cb_call(self.client.limit_order_ioc_buy, client_order_id=cid,
                                    product_id=product, base_size=qty_s, limit_price=dc.fmt_qty(px))
            else:
                res = self._cb_call(self.client.market_order_sell, client_order_id=cid,
                                    product_id=product, base_size=qty_s)
            data = self._cb_payload(res)
        except Exception as e:
            return dc.order_result(False, str(e), pending=side == "buy")
        if not data.get("success"):
            return dc.order_result(False, str(data.get("error_response") or "rejected"))
        oid = self._extract_order_id(data)
        if not oid:
            return dc.order_result(False, "Coinbase gave no order id", pending=True)
        filled, state = self.confirm_order(oid, is_crypto=True, timeout_sec=15)
        if filled:
            return dc.order_result(True, f"Coinbase {label} Filled ({qty_s})", oid, qty=qty)
        dead = str(state or "").lower() in ("cancelled", "canceled", "expired", "failed", "rejected")
        if not dead:
            self.cancel_order(oid, is_crypto=True)
            filled, state = self.confirm_order(oid, is_crypto=True, timeout_sec=6)
            if filled:
                return dc.order_result(True, f"Coinbase {label} Filled ({qty_s})", oid, qty=qty)
            dead = str(state or "").lower() in ("cancelled", "canceled", "expired", "failed", "rejected")
        part = _exact_qty(self._order_filled_value(oid)[0]) if side == "buy" else Decimal(0)
        return dc.order_result(False, f"Coinbase {label} {state if dead else 'Pending'} ({state})",
                               oid, pending=not dead, partial=part > 0, qty=part or qty)

    def position_is_dust(self, ticker, shares, price, asset_type=""):
        """True when Coinbase cannot market-sell this size (base/quote mins)."""
        try:
            shares = float(shares)
            price = float(price)
        except Exception:
            return True, "invalid size/price"
        if shares <= 0 or price <= 0:
            return True, "invalid size/price"

        limits = self._get_product_limits(ticker)
        inc = limits["base_increment"]
        min_base = limits["base_min_size"]
        min_quote = limits["quote_min_size"]
        d_inc = Decimal(str(inc))
        valid = (Decimal(str(shares)) / d_inc).quantize(Decimal("1"), rounding=ROUND_DOWN) * d_inc
        if float(valid) <= 0:
            return True, f"below CB base increment ({inc})"
        if float(valid) + 1e-12 < float(min_base):
            return True, f"below CB min size ({min_base} {str(ticker).upper()})"
        notional = float(valid) * price
        if min_quote > 0 and notional + 1e-9 < float(min_quote):
            return True, f"below CB min notional (${min_quote:.2f}, have ${notional:.4f})"
        return False, ""

    def _extract_order_id(self, data):
        data = _as_dict(data)
        sr = _as_dict(data.get("success_response"))
        if sr.get("order_id"):
            return sr.get("order_id")
        return data.get("order_id") or data.get("id")

    def place_buy_order(self, ticker, asset_type, price, trade_dollars, offset_pct, use_ext_hours,
                        market_hours="regular_hours", allow_fractional=True):
        _skip = self._entry_safety_skip(
            is_crypto=True, use_ext_hours=use_ext_hours,
            market_hours=market_hours,
        )
        if _skip:
            return f"Skipped: {_skip}", 0.0, None
        if not self.is_connected:
            return "Fail: Not connected", 0.0, None
        ok, reason = self._orders_allowed()
        if not ok:
            return f"Fail: {reason}", 0.0, None
        clean = str(ticker).replace("-USD", "").upper()
        product_id = f"{clean}-USD"

        if getattr(self, "maker_entries", False):
            maker = self._maker_buy(clean, float(trade_dollars or 0))
            if maker is not None:
                return maker

        try:
            client_order_id = str(int(time.time() * 1000))
            off = float(offset_pct or 0)
            use_limit = off > 0 and float(price or 0) > 0
            if use_limit:
                limits = self._get_product_limits(clean)
                base_inc = float(limits.get("base_increment", 0.00000001) or 0.00000001)
                quote_inc = float(limits.get("quote_increment", 0.01) or 0.01)
                limit_px = float(price) * (1.0 + off)
                # Round limit to quote increment
                d_q = Decimal(str(quote_inc))
                limit_dec = (Decimal(str(limit_px)) / d_q).to_integral_value(
                    rounding=ROUND_UP
                ) * d_q
                d_inc = Decimal(str(base_inc))
                d_qty = Decimal(str(trade_dollars)) / limit_dec if limit_dec > 0 else Decimal("0")
                base_qty = (d_qty / d_inc).quantize(Decimal("1"), rounding=ROUND_DOWN) * d_inc
                if base_qty <= 0:
                    return "Fail: Quantity too small for limit buy", 0.0, None
                res = self._cb_call(
                    self.client.limit_order_gtc_buy,
                    client_order_id=client_order_id,
                    product_id=product_id,
                    base_size=format(base_qty, "f"),
                    limit_price=format(limit_dec, "f"),
                    post_only=False,
                )
            else:
                res = self._cb_call(
                    self.client.market_order_buy,
                    client_order_id=client_order_id,
                    product_id=product_id,
                    quote_size=str(round(trade_dollars, 2)),
                )
            data = self._cb_payload(res)

            if data.get("success"):
                oid = self._extract_order_id(data)
                conf_sec = 20 if use_limit else 12
                conf, state = (
                    self.confirm_order(oid, is_crypto=True, timeout_sec=conf_sec)
                    if oid
                    else (False, "no_id")
                )
                kind = "limit" if use_limit else "market"
                if conf:
                    return (
                        f"Coinbase Buy Filled ({kind} {trade_dollars:.2f})",
                        trade_dollars,
                        oid,
                    )
                # GTC limits can rest forever — cancel so BP is not locked as "spent".
                if oid and use_limit:
                    cancel_ok, cancel_st = False, "no_id"
                    try:
                        cancel_ok, cancel_st = self.cancel_order(oid, is_crypto=True)
                    except Exception as e:
                        cancel_ok, cancel_st = False, str(e)[:80]
                    if cancel_ok:
                        return (
                            f"Skipped: Limit unfilled ({state}) — cancelled",
                            0.0,
                            None,
                        )
                    return (
                        f"Coinbase Buy submitted pending fill "
                        f"({kind} {trade_dollars:.2f}; {state}; left working)",
                        0.0,
                        oid,
                    )
                return (
                    f"Coinbase Buy submitted pending fill "
                    f"({kind} {trade_dollars:.2f}; {state})",
                    0.0,
                    oid,
                )
            return f"Fail: {data.get('error_response', 'Unknown Error')}", 0.0, None
        except Exception as e:
            return f"Fail: {e}", 0.0, None

    def _order_filled_value(self, order_id):
        """(filled_base, filled_quote_value) for an order; (0, 0) if unknown."""
        try:
            data = self._cb_payload(self._cb_call(self.client.get_order, order_id))
            order = _as_dict(data.get("order")) or data or {}
            size = float(order.get("filled_size") or 0)
            value = float(order.get("filled_value") or 0)
            if value <= 0 and size > 0:
                value = size * float(order.get("average_filled_price") or 0)
            return size, value
        except Exception as e:
            _log.warning("[Coinbase] _order_filled_value failed (order_id=%s): %s", order_id, _safe_exc(e))
            return 0.0, 0.0

    def _maker_count(self, key):
        st = getattr(self, "maker_stats", None)
        if not isinstance(st, dict):
            st = {"attempts": 0, "filled": 0, "partial": 0, "unfilled": 0}
            self.maker_stats = st
        st[key] = int(st.get(key, 0)) + 1

    def maker_fill_stats(self):
        """Live maker-entry fill rate. Research: a maker entry needs a high fill rate (and
        adverse selection erodes the fee saving), so measure it before trusting 1.0% RT."""
        st = dict(getattr(self, "maker_stats", None) or {})
        a = int(st.get("attempts", 0))
        got = int(st.get("filled", 0)) + int(st.get("partial", 0))
        return {
            "attempts": a,
            "filled": int(st.get("filled", 0)),
            "partial": int(st.get("partial", 0)),
            "unfilled": int(st.get("unfilled", 0)),
            "fill_rate": (got / a) if a else None,
        }

    def _maker_buy(self, clean, trade_dollars):
        """
        Post-only limit at the best bid (maker fee tier). Waits maker_timeout_sec, then cancels.
        Returns an order tuple, or None to fall back to the normal taker path
        (no book / post-only rejected because it would cross).
        """
        if trade_dollars <= 0:
            return None
        ba = self.get_bid_ask(clean, "crypto")
        if not ba:
            return None
        bid, ask = ba
        limits = self._get_product_limits(clean)
        d_q = Decimal(str(float(limits.get("quote_increment", 0.01) or 0.01)))
        d_inc = Decimal(str(float(limits.get("base_increment", 0.00000001) or 0.00000001)))
        limit_dec = (Decimal(str(bid)) / d_q).to_integral_value(rounding=ROUND_DOWN) * d_q
        if limit_dec >= Decimal(str(ask)):
            limit_dec -= d_q
        if limit_dec <= 0:
            return None
        base_qty = (Decimal(str(trade_dollars)) / limit_dec / d_inc).quantize(
            Decimal("1"), rounding=ROUND_DOWN
        ) * d_inc
        if base_qty <= 0:
            return None
        timeout = max(10, int(getattr(self, "maker_timeout_sec", 45) or 45))
        try:
            res = self._cb_call(
                self.client.limit_order_gtc_buy,
                client_order_id=f"mk-{int(time.time() * 1000)}",
                product_id=f"{clean}-USD",
                base_size=format(base_qty, "f"),
                limit_price=format(limit_dec, "f"),
                post_only=True,
            )
            data = self._cb_payload(res)
        except Exception:
            return None
        if not data.get("success"):
            return None
        oid = self._extract_order_id(data)
        if not oid:
            return None
        self._maker_count("attempts")
        filled, state = self.confirm_order(oid, is_crypto=True, timeout_sec=timeout)
        if filled:
            self._maker_count("filled")
            _, value = self._order_filled_value(oid)
            spent = value if value > 0 else float(base_qty * limit_dec)
            return f"Coinbase Buy Filled (maker @ {format(limit_dec, 'f')} {spent:.2f})", spent, oid
        cancel_ok, cancel_st = self.cancel_order(oid, is_crypto=True)
        _, value = self._order_filled_value(oid)
        self._maker_count("partial" if value > 0 else "unfilled")
        if value > 0:
            # Partial maker fill before cancel — position is real, report what filled.
            return f"Coinbase Buy Filled (maker partial {value:.2f} of {trade_dollars:.2f})", value, oid
        if not cancel_ok:
            return (
                f"Coinbase Buy submitted pending fill (maker {trade_dollars:.2f}; {state}; "
                f"cancel failed: {cancel_st}; left working)",
                0.0,
                oid,
            )
        return f"Skipped: Maker bid unfilled in {timeout}s ({state}) — cancelled", 0.0, None

    def _available_base_qty(self, ticker):
        """Sellable (available, not hold) base size for a currency."""
        clean = str(ticker).replace("-USD", "").upper()
        try:
            for acc in self._fetch_all_accounts():
                if not isinstance(acc, dict):
                    continue
                if str(acc.get("currency") or "").upper() != clean:
                    continue
                return _money_value(acc.get("available_balance"))
        except Exception:
            pass
        return 0.0

    def _mark_exit_blocked(self, ticker, message):
        blocked = getattr(self, "exit_blocked", None)
        if not isinstance(blocked, dict):
            blocked = {}
            self.exit_blocked = blocked
        key = str(ticker or "").replace("-USD", "").upper()
        if message:
            blocked[key] = str(message)
        else:
            blocked.pop(key, None)

    def release_base_for_exit(
        self,
        ticker,
        want,
        *,
        sleep_fn=None,
        clock=None,
        wait_sec=15.0,
        sweep_wait_sec=12.0,
    ):
        """Poll available vs held, then cancel orphan sells once and poll again.

        Returns (available, swept_count, released). Does not place a sell.
        A just-filled buy or protective stop can keep coins on hold (AERO 10/4).
        """
        sleep_fn = sleep_fn or time.sleep
        clock = clock or time.monotonic
        clean = str(ticker).replace("-USD", "").upper()
        try:
            need = float(want or 0.0)
        except (TypeError, ValueError):
            need = 0.0

        def _released(avail):
            if need <= 0:
                return True
            try:
                return float(avail) >= need * 0.95
            except (TypeError, ValueError):
                return False

        avail = self._available_base_qty(clean)
        if _released(avail):
            return avail, 0, True
        deadline = clock() + float(wait_sec)
        delay = 0.8
        while not _released(avail) and clock() < deadline:
            sleep_fn(delay)
            avail = max(float(avail or 0.0), float(self._available_base_qty(clean) or 0.0))
            delay = min(2.0, delay * 1.4)
        swept = 0
        if not _released(avail):
            try:
                swept = int(self.cancel_open_sells(clean) or 0)
            except Exception:
                swept = 0
            deadline = clock() + float(sweep_wait_sec)
            while not _released(avail) and clock() < deadline:
                sleep_fn(1.5)
                avail = max(float(avail or 0.0), float(self._available_base_qty(clean) or 0.0))
        return avail, swept, _released(avail)

    def place_sell_order(self, ticker, asset_type, price, shares_val, offset_pct, use_ext_hours,
                         market_hours="regular_hours", allow_fractional=True, sell_all=False):
        if not self.is_connected:
            return "Fail: Not connected", None
        ok, reason = self._orders_allowed()
        if not ok:
            return f"Fail: {reason}", None
        clean = str(ticker).replace("-USD", "").upper()
        product_id = f"{clean}-USD"

        try:
            # Full exit: use available balance (not hold) and prefer native close_position.
            if sell_all:
                try:
                    want = float(shares_val or 0.0)
                except (TypeError, ValueError):
                    want = 0.0
                # Protective stop / fresh fill keeps coins on hold. Poll, cancel the
                # holding sell once, poll again, then sell whatever is available.
                # Short poll on the auto-cycle thread. The 20s retry covers a hold
                # that does not clear in this call (was ~15s + ~12s per name).
                avail, swept, released = self.release_base_for_exit(
                    clean, want, wait_sec=1.5, sweep_wait_sec=1.5,
                )
                if swept:
                    print(f"Coinbase: cancelled {swept} orphan open sell(s) on {clean}")
                if want > 0 and not released:
                    avail_dust, _ = self.position_is_dust(clean, avail, price, asset_type)
                    want_dust, _ = self.position_is_dust(clean, want, price, asset_type)
                    if avail <= 0 or (avail_dust and not want_dust):
                        self._mark_exit_blocked(clean, "exit blocked: unsettled hold")
                        return (
                            f"Fail: exit blocked: unsettled hold "
                            f"(available {avail:g} < position {want:g}) — retry shortly",
                            None,
                        )
                    # Partial peel: sell the free size, keep the hold visible
                    # so the leftover stays on the exit queue.
                    self._mark_exit_blocked(clean, "exit blocked: unsettled hold")
                    shares_val = avail
                elif released:
                    self._mark_exit_blocked(clean, "")
                    if avail > 0:
                        shares_val = avail

            dust, reason = self.position_is_dust(clean, shares_val, price, asset_type)
            if dust:
                return f"Skipped: Dust ({reason})", None

            limits = self._get_product_limits(clean)
            base_increment = float(limits.get("base_increment", 0.00000001))

            d_inc = Decimal(str(base_increment))
            decimals = abs(d_inc.as_tuple().exponent)
            d_qty = Decimal(str(shares_val))
            valid_qty_dec = (d_qty / d_inc).quantize(Decimal("1"), rounding=ROUND_DOWN) * d_inc

            if valid_qty_dec <= 0:
                return "Skipped: Quantity too small", None
            safe_qty_str = format(float(valid_qty_dec), f".{decimals}f")

            client_order_id = str(int(time.time() * 1000))

            if sell_all and hasattr(self.client, "close_position"):
                try:
                    # Native close — size optional in API; pass available base to close the bag.
                    res = self._cb_call(
                        self.client.close_position,
                        client_order_id=client_order_id,
                        product_id=product_id,
                        size=safe_qty_str,
                    )
                    data = self._cb_payload(res)
                    if data.get("success"):
                        oid = self._extract_order_id(data)
                        conf, state = self.confirm_order(oid, is_crypto=True) if oid else (False, "no_id")
                        tag = "Filled" if conf else f"Pending/{state}"
                        return f"Coinbase Sell-All {tag} ({safe_qty_str})", oid
                    # Fall through to market sell if close_position rejects (e.g. spot-only quirks)
                except Exception as e:
                    _log.warning(
                        "[Coinbase] close_position failed for %s (client_order_id=%s), falling back to market_order_sell: %s",
                        product_id, client_order_id, _safe_exc(e),
                    )
                client_order_id = str(int(time.time() * 1000))

            res = self._cb_call(
                self.client.market_order_sell,
                client_order_id=client_order_id,
                product_id=product_id,
                base_size=safe_qty_str,
            )
            data = self._cb_payload(res)

            if data.get("success"):
                oid = self._extract_order_id(data)
                conf, state = self.confirm_order(oid, is_crypto=True) if oid else (False, "no_id")
                tag = "Filled" if conf else f"Pending/{state}"
                label = "Coinbase Sell-All" if sell_all else "Coinbase Sell"
                return f"{label} {tag} ({safe_qty_str})", oid
            return f"Fail: {data.get('error_response', 'Unknown Error')}", None
        except Exception as e:
            return f"Fail: {e}", None

    def confirm_order(self, order_id, is_crypto=False, timeout_sec=10, ticker=None):
        """Poll Coinbase until FILLED/CANCELLED/FAILED or timeout."""
        if not order_id or not self.client:
            return False, "no_id"
        self._last_fill_fee = None
        deadline = time.time() + timeout_sec
        last_state = "unknown"
        while time.time() < deadline:
            try:
                data = self._cb_payload(self._cb_call(self.client.get_order, order_id))
                order = _as_dict(data.get("order"))
                blob = order or data or {}
                if order:
                    last_state = str(order.get("status") or "unknown").upper()
                elif data:
                    last_state = str(data.get("status") or "unknown").upper()
                if last_state in ("FILLED", "COMPLETED"):
                    try:
                        from analytics import extract_fee_dollars_from_order
                        self._last_fill_fee = extract_fee_dollars_from_order(blob)
                    except Exception:
                        for k in ("total_fees", "total_fees_value", "commission"):
                            if blob.get(k) is None:
                                continue
                            try:
                                self._last_fill_fee = float(blob.get(k))
                                break
                            except (TypeError, ValueError):
                                pass
                    return True, last_state.lower()
                if last_state in ("CANCELLED", "CANCELED", "EXPIRED", "FAILED", "REJECTED"):
                    return False, last_state.lower()
            except Exception as e:
                _log.warning(
                    "[Coinbase] confirm_order poll failed (ticker=%s, order_id=%s): %s",
                    ticker or "?", order_id, _safe_exc(e),
                )
            time.sleep(1.2)
        return False, last_state.lower() if last_state else "unknown"

    def cancel_order(self, order_id, is_crypto=False):
        if not order_id or not self.client:
            return False, "no_id"
        try:
            data = self._cb_payload(self._cb_call(self.client.cancel_orders, [str(order_id)]))
            return True, f"cancelled ({data})"
        except Exception as e:
            return False, str(e)

    def cancel_open_sells(self, ticker):
        """Cancel every OPEN sell order on this product (orphaned stops hold the coins)."""
        if not self.client:
            return 0
        clean = str(ticker).replace("-USD", "").upper()
        orders = []
        for kwargs in (
            {"product_ids": [f"{clean}-USD"], "order_status": ["OPEN"]},
            {"product_ids": [f"{clean}-USD"]},
        ):
            try:
                data = self._cb_payload(self._cb_call(self.client.list_orders, **kwargs))
                orders = _as_list(data.get("orders"))
            except Exception:
                orders = []
            if orders:
                break
        ids = []
        for o in orders:
            if not isinstance(o, dict):
                continue
            if str(o.get("status") or "OPEN").upper() not in ("OPEN", "PENDING", "QUEUED"):
                continue
            if str(o.get("side") or "").upper() != "SELL":
                continue
            if str(o.get("product_id") or "").upper() != f"{clean}-USD":
                continue
            oid = o.get("order_id")
            if oid:
                ids.append(str(oid))
        if not ids:
            return 0
        try:
            self._cb_call(self.client.cancel_orders, ids)
        except Exception:
            return 0
        return len(ids)

    def place_protective_stop(self, ticker, asset_type, quantity, entry_price, stop_pct,
                              trail_pct=None):
        """
        Coinbase Advanced: stop-limit GTC sell (no native trailing).
        Limit sits slightly below stop for slippage buffer.
        """
        if not self.is_connected or not self.client:
            return False, None, "not connected"
        ok, reason = self._orders_allowed()
        if not ok:
            return False, None, reason
        try:
            clean = str(ticker).replace("-USD", "").upper()
            qty = float(quantity or 0)
            entry = float(entry_price or 0)
            stop_d = abs(float(stop_pct or 0))
            if qty <= 0 or entry <= 0 or stop_d <= 0:
                return False, None, "invalid qty/entry/stop"
            limits = self._get_product_limits(clean)
            inc = float(limits.get("base_increment", 0.00000001))
            quote_inc = float(limits.get("quote_increment", 0.01) or 0.01)
            d_inc = Decimal(str(inc))
            d_q = Decimal(str(quote_inc))
            if d_q <= 0:
                d_q = Decimal("0.01")
            decimals = abs(d_inc.as_tuple().exponent)
            valid = (Decimal(str(qty)) / d_inc).quantize(Decimal("1"), rounding=ROUND_DOWN) * d_inc
            if float(valid) <= 0:
                return False, None, "qty below CB increment"
            # Snap stop/limit to quote_increment — raw float round caused
            # PREVIEW_INVALID_STOP_PRICE_PRECISION on sub-$1 alts (FET etc.).
            stop_raw = Decimal(str(entry)) * (Decimal("1") - Decimal(str(stop_d)))
            limit_raw = stop_raw * Decimal("0.995")
            stop_dec = (stop_raw / d_q).to_integral_value(rounding=ROUND_DOWN) * d_q
            limit_dec = (limit_raw / d_q).to_integral_value(rounding=ROUND_DOWN) * d_q
            if stop_dec <= 0:
                return False, None, "stop price rounded to 0"
            if limit_dec <= 0 or limit_dec >= stop_dec:
                limit_dec = stop_dec - d_q
            if limit_dec <= 0:
                return False, None, "limit price rounded to 0"
            stop_s = format(stop_dec, "f")
            limit_s = format(limit_dec, "f")
            size_s = format(float(valid), f".{decimals}f")
            client_order_id = f"prot-{int(time.time() * 1000)}"
            res = self._cb_call(
                self.client.stop_limit_order_gtc_sell,
                client_order_id=client_order_id,
                product_id=f"{clean}-USD",
                base_size=size_s,
                limit_price=limit_s,
                stop_price=stop_s,
                stop_direction="STOP_DIRECTION_STOP_DOWN",
            )
            data = self._cb_payload(res)
            if data.get("success"):
                oid = self._extract_order_id(data)
                return True, oid, f"CB stop-limit @ {stop_s}/{limit_s}"
            err = data.get("error_response") if data else data
            return False, None, f"CB stop-limit rejected: {err}"
        except Exception as e:
            return False, None, f"CB protective stop error: {e}"
