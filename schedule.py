"""Night-time sleep window for the slideshow ("SCHEDULE_*" settings).

A window such as 23:00-07:00 spans midnight; 09:00-17:00 does not. Equal start and end, or
an unparseable time, means "never asleep" (a bad setting must not blank the frame).
"""
import re
from datetime import datetime, time as dtime
from typing import Optional

_HHMM = re.compile(r"^\s*([01]?\d|2[0-3]):([0-5]\d)\s*$")


def parse_hhmm(value) -> Optional[dtime]:
    m = _HHMM.match(value) if isinstance(value, str) else None
    return dtime(int(m.group(1)), int(m.group(2))) if m else None


def is_valid_hhmm(value) -> bool:
    return parse_hhmm(value) is not None


class SleepWindow:
    def __init__(self, start, end, enabled: bool = True):
        self.start = parse_hhmm(start)
        self.end = parse_hhmm(end)
        self.enabled = bool(enabled) and self.start is not None and self.end is not None \
            and self.start != self.end

    def is_asleep(self, now: Optional[datetime] = None) -> bool:
        if not self.enabled:
            return False
        t = (now or datetime.now()).time().replace(second=0, microsecond=0)
        if self.start < self.end:                  # same-day window, e.g. 09:00-17:00
            return self.start <= t < self.end
        return t >= self.start or t < self.end     # spans midnight, e.g. 23:00-07:00

    @classmethod
    def from_config(cls, config) -> "SleepWindow":
        return cls(config.get("SCHEDULE_SLEEP_START", "23:00"),
                   config.get("SCHEDULE_SLEEP_END", "07:00"),
                   config.get("SCHEDULE_ENABLED", False))
