"""Shapes that Scout's automation APIs actually return.

``m_list_automations`` reports ``schedule`` as a natural-language string, but
``m_get_automation`` returns it as an object::

    {"kind": "single", "naturalLanguage": "every weekday at 7:00am",
     "days": [1,2,3,4,5], "time": {"hour": 7, "minute": 0}, "hour": 7, "minute": 0}

A detector that assumes the string form stringifies the dict and then reports a
perfectly valid schedule as unrecognized. Normalizing here keeps both engines
honest about the evidence they were actually given.
"""

from __future__ import annotations

import re
from typing import Any

__all__ = ["describe_schedule"]

_DAY_NAMES = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")


def _from_parts(schedule: dict[str, Any]) -> str | None:
    """Reconstruct a cadence phrase when ``naturalLanguage`` is absent."""
    hour, minute = schedule.get("hour"), schedule.get("minute")
    time = schedule.get("time")
    if hour is None and isinstance(time, dict):
        hour, minute = time.get("hour"), time.get("minute")
    if hour is None:
        return None
    clock = f"{int(hour):02d}:{int(minute or 0):02d}"

    days = schedule.get("days")
    if isinstance(days, list) and days:
        indexes = [d for d in days if isinstance(d, int) and 0 <= d < 7]
        if len(indexes) == 7:
            return f"every day at {clock}"
        if sorted(indexes) == [1, 2, 3, 4, 5]:
            return f"every weekday at {clock}"
        if indexes:
            named = ", ".join(_DAY_NAMES[i] for i in sorted(indexes))
            return f"every {named} at {clock}"
    return f"every day at {clock}"


def describe_schedule(schedule: Any) -> str | None:
    """Return a human cadence phrase for either schedule shape, or None if absent.

    Accepts the plain string form, the object form, or nothing at all.
    """
    if schedule is None:
        return None
    if isinstance(schedule, str):
        return schedule.strip() or None
    if isinstance(schedule, dict):
        natural = schedule.get("naturalLanguage")
        if isinstance(natural, str) and natural.strip():
            return natural.strip()
        return _from_parts(schedule)
    return None


# --- cadence ---------------------------------------------------------------

_CADENCE_RULES: tuple[tuple[str, float], ...] = (
    (r"every\s+(\d+)\s*minutes?", 1.0 / 1440),
    (r"every\s+(\d+)\s*hours?", 1.0 / 24),
    (r"every\s+(?:other\s+)?hour", 1.0 / 24),
    (r"every\s+(\d+)\s*days?", 1.0),
    (r"every\s+(\d+)\s*weeks?", 7.0),
    (r"every\s+(\d+)\s*months?", 30.0),
)
_WEEKDAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def cadence_days(phrase: Any) -> float | None:
    """Expected interval between occurrences, in days, or None if unreadable.

    Accepts either schedule shape. Named-day phrases are counted: "every Tuesday and
    Thursday" is roughly every 3.5 days, not weekly, and treating it as weekly would
    hide three days of drift.
    """
    text = describe_schedule(phrase)
    if not text:
        return None
    lowered = text.lower()

    for pattern, unit in _CADENCE_RULES:
        match = re.search(pattern, lowered)
        if match:
            count = float(match.group(1)) if match.groups() else 1.0
            return unit * max(count, 1.0)

    named = sum(1 for day in _WEEKDAY_NAMES if re.search(rf"\b{day}s?\b", lowered))
    if named:
        return 7.0 / named
    if re.search(r"\bevery\s+weekday\b|\bweekdays?\b", lowered):
        return 7.0 / 5
    if re.search(r"\bevery\s+day\b|\bdaily\b", lowered):
        # "every day at 8am and 8pm" fires twice.
        times = len(re.findall(r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b", lowered)) or 1
        return 1.0 / times
    if re.search(r"\bevery\s+week\b|\bweekly\b", lowered):
        return 7.0
    if re.search(r"\bevery\s+month\b|\bmonthly\b", lowered):
        return 30.0
    if re.search(r"\bquarterly\b", lowered):
        return 91.0
    return None


def overdue_after(expected_days: float) -> float:
    """How long past the expected interval before an occurrence counts as drift.

    Two intervals, with a one-day floor. A daily routine is late after two days; a
    weekly one after a fortnight. Anything tighter reports noise from a single skip.
    """
    return max(expected_days * 2.0, 1.0)
