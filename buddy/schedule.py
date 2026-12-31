"""When does a schedule run next?

Times are local. Around a daylight-saving change:

- A cron time that the clock skips runs once, at the moment the clock jumps past it.
- A cron time that happens twice runs once, the first time. A schedule with every hour
  selected (for example ``*/15 * * * *``) follows real time and runs in both hours.
- An interval counts real seconds, so the clock change does not affect it.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone, tzinfo

MIN_INTERVAL_SECONDS = 60
MAX_INTERVAL_SECONDS = 10 * 366 * 86400
_SEARCH_DAYS = 366 * 9  # 29 February can be eight years away

_MONTHS = {name: number for number, name in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), start=1)}
_DAYS = {name: number for number, name in enumerate("sun mon tue wed thu fri sat".split())}
_FIELDS = (
    ("minute", 0, 59, {}),
    ("hour", 0, 23, {}),
    ("day of month", 1, 31, {}),
    ("month", 1, 12, _MONTHS),
    ("day of week", 0, 7, _DAYS),
)


class ScheduleError(ValueError):
    """The schedule cannot be understood, or can never run."""


def next_run(kind: str, spec: str, after: float, anchor: float | None = None,
             tz: tzinfo | None = None) -> float | None:
    """The first run later than ``after``, as ``time.time()`` seconds, or None if there is none.

    ``anchor`` keeps an interval in step with its earlier planned time. ``tz`` None means the PC's zone.
    """
    spec = str(spec).strip()
    if kind == "once":
        run_at = _once(spec, tz)
        return run_at if run_at > after else None
    if kind == "interval":
        seconds = _interval(spec)
        if anchor is None:
            return after + seconds
        if anchor > after:
            return anchor
        return anchor + ((after - anchor) // seconds + 1) * seconds
    if kind == "cron":
        return _cron(spec, after, tz)
    raise ScheduleError(f"Unknown schedule kind {kind!r}. Use once, interval or cron.")


def _to_local(moment: float, tz: tzinfo | None) -> datetime:
    if tz is None:
        return datetime.fromtimestamp(moment)
    return datetime.fromtimestamp(moment, tz).replace(tzinfo=None)


def _to_epoch(local: datetime, tz: tzinfo | None) -> float:
    # fold=0: the first of two equal times. A skipped time maps past the jump.
    local = local.replace(fold=0)
    try:
        return local.timestamp() if tz is None else local.replace(tzinfo=tz).astimezone(timezone.utc).timestamp()
    except (OverflowError, OSError) as error:
        raise ScheduleError(f"The time {local} is out of range.") from error


def _once(spec: str, tz: tzinfo | None) -> float:
    try:
        moment = datetime.fromisoformat(spec)
    except ValueError as error:
        raise ScheduleError(f"{spec!r} is not a time like 2031-05-20T14:30.") from error
    return moment.timestamp() if moment.tzinfo is not None else _to_epoch(moment, tz)


def _interval(spec: str) -> int:
    if not re.fullmatch(r"[0-9]{1,12}", spec):
        raise ScheduleError(f"{spec!r} is not a whole number of seconds.")
    seconds = int(spec)
    if not MIN_INTERVAL_SECONDS <= seconds <= MAX_INTERVAL_SECONDS:
        raise ScheduleError(f"An interval is between {MIN_INTERVAL_SECONDS} and {MAX_INTERVAL_SECONDS} seconds.")
    return seconds


def _number(text: str, label: str, low: int, high: int, names: dict[str, int]) -> int:
    if text.lower() in names:
        return names[text.lower()]
    if not re.fullmatch(r"[0-9]{1,4}", text) or not low <= int(text) <= high:
        raise ScheduleError(f"{text!r} is not a valid {label} ({low} to {high}).")
    return int(text)


def _field(text: str, label: str, low: int, high: int, names: dict[str, int]) -> set[int]:
    values: set[int] = set()
    for part in text.split(","):
        body, slash, step_text = part.partition("/")
        step = 1
        if slash:
            if not re.fullmatch(r"[0-9]{1,4}", step_text) or int(step_text) == 0:
                raise ScheduleError(f"{part!r} has a bad step in the {label} field.")
            step = int(step_text)
        if body == "*":
            first, last = low, high
        elif "-" in body:
            left, _, right = body.partition("-")
            first, last = (_number(side, label, low, high, names) for side in (left, right))
            if names is _DAYS and right.lower() == "sun":
                last = 7
            if first > last:
                raise ScheduleError(f"The range {body!r} in the {label} field runs backwards.")
        else:
            first = _number(body, label, low, high, names)
            last = high if slash else first
        values.update(range(first, last + 1, step))
    return values


def _cron(spec: str, after: float, tz: tzinfo | None) -> float:
    parts = spec.split()
    if len(parts) != 5:
        raise ScheduleError("A cron schedule has five fields: minute hour day-of-month month day-of-week.")
    minutes, hours, days, months, weekdays = (
        _field(text, *field) for text, field in zip(parts, _FIELDS))
    weekdays = {day % 7 for day in weekdays}
    any_day, any_weekday = parts[2].startswith("*"), parts[4].startswith("*")

    def day_matches(day: date) -> bool:
        if day.month not in months:
            return False
        in_days, in_weekdays = day.day in days, day.isoweekday() % 7 in weekdays
        # Classic cron: when both fields are restricted, either one is enough.
        return in_days and in_weekdays if any_day or any_weekday else in_days or in_weekdays

    today = _to_local(after, tz).date()
    # Yesterday too: around midnight a clock change can move one of its times to after ``after``.
    for offset in range(-1, _SEARCH_DAYS):
        day = today + timedelta(days=offset)
        if not day_matches(day):
            continue
        midnight = datetime(day.year, day.month, day.day)
        if len(hours) == 24:
            found = _in_real_time(day, midnight, minutes, after, tz)
        else:
            moments = (_to_epoch(midnight.replace(hour=hour, minute=minute), tz)
                       for hour in hours for minute in minutes)
            found = min((moment for moment in moments if moment > after), default=None)
        if found is not None:
            return found
    raise ScheduleError(f"The cron schedule {spec!r} never matches a real date.")


def _in_real_time(day: date, midnight: datetime, minutes: set[int], after: float, tz: tzinfo | None) -> float | None:
    moment = max(_to_epoch(midnight, tz), (after // 60) * 60)
    end = _to_epoch(midnight + timedelta(days=1), tz)
    while moment < end:
        local = _to_local(moment, tz)
        if moment > after and local.date() == day and local.minute in minutes:
            return moment
        moment += 60
    return None
