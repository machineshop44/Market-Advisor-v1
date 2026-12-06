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
__version__ = "1.44.0"

# Optional human note (shown in About / logs — keep short)
VERSION_NOTE = (
    "Day-trade count is off after FINRA RN 26-10; cash books still block unsettled "
    "T+1 proceeds. Coinbase US Intro taker fee is 0.90%. Stale equity exits wait out the "
    "first 30 minutes of the regular session. Dec 9 FOMC and Dec 10 CPI equity windows "
    "are gated. Missing quotes cool after three misses. Shadow outcomes log 1h/4h."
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
