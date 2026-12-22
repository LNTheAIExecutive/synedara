"""Five-field cron expressions as the system cron (vixie cron) reads them: checked, and their next run times.

Fields: minute 0-59, hour 0-23, day of month 1-31, month 1-12 (or jan-dec), day of week 0-7 (0 and 7 are
Sunday, or sun-sat). Each is `*`, a number or name, a range `a-b`, with an optional step `/n` after `*` or a
range, or a comma-separated list of those. When both day fields are restricted, a day matches either; a field
that starts with `*` is unrestricted (as vixie cron reads `*/2`). The macros @yearly, @annually, @monthly,
@weekly, @daily, @midnight and @hourly are read as cron reads them; @reboot has no run times and is refused.
A schedule that never runs (31 February) is refused.
"""
import time
from datetime import datetime, timedelta

from .util import SynedaraError

MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
DAYS = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"]
FIELDS = (("minute", 0, 59, None), ("hour", 0, 23, None), ("day of month", 1, 31, None),
          ("month", 1, 12, MONTHS), ("day of week", 0, 7, DAYS))
MACROS = {"@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *", "@monthly": "0 0 1 * *", "@weekly": "0 0 * * 0",
          "@daily": "0 0 * * *", "@midnight": "0 0 * * *", "@hourly": "0 * * * *"}
# Feb 29 recurs within eight years, so a schedule with no run in that time never runs.
HORIZON_DAYS = 366 * 8


def number(text):
    """ASCII digits only: cron reads no other digits (`int` would take '٣')."""
    return int(text) if text.isascii() and text.isdigit() else None


def _value(text, low, high, names, field):
    lowered = text.lower()
    if names and lowered in names:
        return names.index(lowered) + (1 if names is MONTHS else 0)
    value = number(text)
    if value is None:
        raise SynedaraError(f"cron {field}: {text!r} is not a number" + (" or a name" if names else ""))
    if not low <= value <= high:
        raise SynedaraError(f"cron {field}: {value} is outside {low}-{high}")
    return value


def _field(text, low, high, names, field):
    values = set()
    for item in text.split(","):
        if not item:
            raise SynedaraError(f"cron {field}: an empty item in {text!r}")
        base, slash, step_text = item.partition("/")
        step = 1
        if slash:
            step = number(step_text)
            if step is None or step < 1:
                raise SynedaraError(f"cron {field}: the step in {item!r} must be a whole number of at least 1")
        if base == "*":
            start, end = low, high
        elif "-" in base:
            first, _, last = base.partition("-")
            start, end = _value(first, low, high, names, field), _value(last, low, high, names, field)
            if start > end:
                raise SynedaraError(f"cron {field}: the range {base!r} runs backwards")
        else:
            if slash:
                raise SynedaraError(f"cron {field}: a step needs `*` or a range, got {item!r}")
            start = end = _value(base, low, high, names, field)
        values.update(range(start, end + 1, step))
    return values


def parse(expr):
    """(minutes, hours, days of month, months, days of week (0-6), dom restricted, dow restricted)."""
    expr = MACROS.get((expr or "").strip().lower(), expr)
    fields = (expr or "").split()
    if len(fields) != 5:
        raise SynedaraError(f"{expr!r}: a cron schedule has 5 fields (minute hour day-of-month month day-of-week)")
    parsed = [_field(text, low, high, names, name) for text, (name, low, high, names) in zip(fields, FIELDS)]
    parsed[4] = {d % 7 for d in parsed[4]}
    parsed = (*parsed, not fields[2].startswith("*"), not fields[4].startswith("*"))
    if not _runs(parsed, after=None, count=1):
        raise SynedaraError(f"{expr!r} never runs (no such day)")
    return parsed


def next_runs(expr, after, count=3):
    """The next `count` run times strictly after `after` (a naive local datetime, as cron reads its crontab)."""
    return _runs(parse(expr), after, count)


def skipped(when):
    """True when the local clock never shows `when` (the spring change): cron runs such a job just after it."""
    shown = time.localtime(time.mktime((*when.timetuple()[:8], -1)))
    return (shown.tm_hour, shown.tm_min) != (when.hour, when.minute)


def _runs(parsed, after, count):
    minutes, hours, doms, months, dows, dom_set, dow_set = parsed
    after = after or datetime(2000, 1, 1)
    found, day = [], after.replace(hour=0, minute=0, second=0, microsecond=0)
    for _ in range(HORIZON_DAYS):
        weekday = (day.weekday() + 1) % 7  # cron counts from Sunday
        if dom_set and dow_set:
            day_ok = day.day in doms or weekday in dows
        else:
            day_ok = day.day in doms and weekday in dows
        if day.month in months and day_ok:
            for hour in sorted(hours):
                for minute in sorted(minutes):
                    when = day.replace(hour=hour, minute=minute)
                    if when > after:
                        found.append(when)
                        if len(found) == count:
                            return found
        day += timedelta(days=1)
    return found
