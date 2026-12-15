"""Exact-anniversary check: was this photo taken on today's month and day in an earlier year?"""
from datetime import datetime
import calendar


def is_anniversary(photo, today: datetime) -> bool:
    """True if `photo['date_taken']` falls on today's month/day in an earlier year.

    A Feb 29 photo counts on Feb 28 in non-leap years. Tolerates None, non-datetimes,
    tz-aware dates and anything odd (returns False)."""
    try:
        d = photo.get('date_taken') if isinstance(photo, dict) else None
        if not isinstance(d, datetime):
            return False
        if d.tzinfo is not None:
            d = d.astimezone().replace(tzinfo=None)
        if today.tzinfo is not None:
            today = today.astimezone().replace(tzinfo=None)
        if d.year >= today.year:
            return False
        if (d.month, d.day) == (today.month, today.day):
            return True
        return (d.month, d.day) == (2, 29) and (today.month, today.day) == (2, 28) \
            and not calendar.isleap(today.year)
    except (OverflowError, OSError, ValueError, TypeError, AttributeError):
        return False
