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
__version__ = "1.43.5"

# Optional human note (shown in About / logs — keep short)
VERSION_NOTE = (
    "Robinhood 24 Hour Market includes Sunday 8:00 p.m. ET, ends Friday 8:00 p.m., "
    "and overnight orders use all_day_hours. The day-trade date rolls at 8:00 p.m. "
    "A minor SPY dip can reopen when ES futures turn up. A crypto bounce inside a "
    "multi-day drop stays blocked until the 4-hour turn is real."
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
