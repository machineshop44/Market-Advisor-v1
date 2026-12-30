"""
Single source of truth for Market Advisor versioning.

Bump rules (semver):
  MAJOR — breaking behavior / incompatible settings
  MINOR — new features, UI overhauls, meaningful trading-logic changes
  PATCH — fixes, polish, small tweaks

Update __version__ here whenever we ship a coherent batch of work.
"""

APP_NAME = "Market Advisor"
APP_NAME_COMPACT = "MarketAdvisor"
APP_TAGLINE = "Multi-Broker Quantitative Platform"

# Current release
__version__ = "1.46.19"

# Optional human note (shown in About / logs — keep short)
VERSION_NOTE = (
    "All-day trader: BTC 200d crypto bear gate, vol-sized crypto tickets, paper dip watch, "
    "optional SPY 200d gate, tighter stock spread cap, maker-fill counters; "
    "HALT clears advisor queue, BP prefilter matches sizing, 200d gate on Home chip; "
    "monitor source allowlist + weak-password rule, safe RH session load, flatten stop re-attach; "
    "ET holds stopped names overnight (loss guard + gap-risk list), stale exit clears round-trip cost + 1%, "
    "rotation never looser than entry, futile crypto scan throttled, slots capped by free BP; "
    "sell errors count as failures, no BIG WIN on a failed sell, E*TRADE error 30 waits for "
    "REGULAR, crypto throttle stays cache-only on the UI thread; "
    "calmer dark and light surfaces, version still shown in the title and Settings; "
    "Home chips and broker rows wrap so Home fits the opening window; "
    "optional Ollama shadow comparison logs local verdicts beside cloud without touching orders; "
    "broker, Yahoo and monitor checks stay off the UI thread; Settings has a sidebar and grouped cards; "
    "Portfolio Clear Dust closes leftover balances by exact quantity; "
    "Advisor holds approvals without a second opinion, retries empty AI replies, and compares several Ollama models; "
    "Android companion switches between home and away addresses and matches the desktop look."
)


def display_name():
    """e.g. 'Market Advisor 1.1.0'"""
    return f"{APP_NAME} {__version__}"


def window_title():
    """Main window title bar (also what Task Manager Apps view tends to show)."""
    return f"{APP_NAME} v{__version__} — {APP_TAGLINE}"


def user_agent():
    """HTTP User-Agent for Discord / monitor."""
    return f"{APP_NAME_COMPACT}/{__version__}"


def splash_subtitle():
    return f"v{__version__}"
