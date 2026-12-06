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
__version__ = "1.44.2"

# Optional human note (shown in About / logs — keep short)
VERSION_NOTE = (
    "Crypto missing-price cool-down is a 30m TTL (equities stay session-day). "
    "Shadow fill saves only when dirty. RH EXTENDED/OVERNIGHT quote checks fail "
    "closed. Holiday evening opens OVERNIGHT at 20:00 into a session day. Event "
    "calendar loads from JSON; robin_stocks TypeError guarded on 24h limits."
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
