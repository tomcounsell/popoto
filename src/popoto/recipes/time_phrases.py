"""Time windows named in a query, resolved against "now".

``query_time_window("What did I buy 10 days ago?", now)`` returns the span of
time the question points at, so retrieval can prefer memories whose event
time falls inside it. Deterministic and English-only: a small set of phrase
patterns, stdlib only, no model. A query with no recognisable phrase (or no
``now`` for a relative phrase) returns ``None`` and retrieval is unchanged.

Windows are deliberately generous. People say "two weeks ago" for anything
from ten to eighteen days, and a memory is dated when it was *said*, which can
be a few days after the event, so each window carries a tolerance that grows
with the distance named.
"""

from __future__ import annotations

import calendar
import datetime as _dt
import re
from typing import Any

__all__ = ["query_time_window"]

_NUMBER_WORDS = {
    "a": 1,
    "an": 1,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "a couple of": 2,
    "a few": 3,
    "several": 4,
}
_NUM = r"(\d{1,3}|a couple of|a few|several|an?|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
_UNIT_DAYS = {"day": 1, "week": 7, "month": 30, "year": 365}
_MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
_MONTHS.update({name.lower(): i for i, name in enumerate(calendar.month_abbr) if name})
_MONTHS["sept"] = 9

_AGO = re.compile(rf"\b{_NUM}\s+(day|week|month|year)s?\s+ago\b", re.I)
_PAST_N = re.compile(
    rf"\b(?:in\s+the\s+)?(?:past|last)\s+{_NUM}\s+(day|week|month|year)s?\b", re.I
)
_LAST_UNIT = re.compile(r"\blast\s+(week|weekend|month|year)\b", re.I)
_THIS_UNIT = re.compile(r"\bthis\s+(week|month|year)\b", re.I)
_YESTERDAY = re.compile(r"\byesterday\b", re.I)
_IN_MONTH = re.compile(
    r"\b(?:in|during)\s+("
    + "|".join(sorted(_MONTHS, key=len, reverse=True))
    + r")\.?(?:\s*,?\s*(\d{4}))?\b",
    re.I,
)


def _n(token: str) -> int:
    token = token.lower()
    return int(token) if token.isdigit() else _NUMBER_WORDS[token]


def _month_span(year: int, month: int) -> tuple[_dt.datetime, _dt.datetime]:
    start = _dt.datetime(year, month, 1, tzinfo=_dt.timezone.utc)
    last = calendar.monthrange(year, month)[1]
    end = _dt.datetime(year, month, last, 23, 59, 59, tzinfo=_dt.timezone.utc)
    return start, end


def _aware(now: Any) -> _dt.datetime | None:
    if now is None:
        return None
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return _dt.datetime.fromtimestamp(now, tz=_dt.timezone.utc)
    if isinstance(now, _dt.datetime):
        return now if now.tzinfo else now.replace(tzinfo=_dt.timezone.utc)
    if isinstance(now, _dt.date):
        return _dt.datetime(now.year, now.month, now.day, tzinfo=_dt.timezone.utc)
    return None


def query_time_window(
    text: str | None, now: Any = None
) -> tuple[_dt.datetime, _dt.datetime] | None:
    """Return ``(start, end)`` aware-UTC datetimes the query names, or ``None``.

    Recognised, first match wins in this order:

    * ``N days/weeks/months/years ago`` (digits or number words): centred on
      ``now - N units`` with a tolerance of a day plus a quarter of the
      distance on each side.
    * ``past/last N days/weeks/months`` — ``now - N units`` to ``now``.
    * ``yesterday`` — the day before ``now``, a day either side.
    * ``last week`` / ``last weekend`` — 3 to 14 days before ``now``;
      ``last month`` / ``last year`` — the previous calendar month / year,
      with a week's tolerance.
    * ``this week/month/year`` — the start of the period to ``now``.
    * ``in May`` / ``in May 2023`` — that calendar month; without a year,
      the most recent such month up to ``now`` (needs ``now``).

    Args:
        text: The query text.
        now: The present (aware datetime, date, or epoch seconds). Relative
            phrases need it; only ``in <Month> <year>`` resolves without.
    """
    if not text:
        return None
    now = _aware(now)
    day = _dt.timedelta(days=1)

    if now is not None:
        m = _AGO.search(text)
        if m:
            dist = _dt.timedelta(days=_n(m.group(1)) * _UNIT_DAYS[m.group(2).lower()])
            tol = day + dist / 4
            centre = now - dist
            return centre - tol, min(centre + tol, now)
        m = _PAST_N.search(text)
        if m:
            dist = _dt.timedelta(days=_n(m.group(1)) * _UNIT_DAYS[m.group(2).lower()])
            return now - dist - day, now
        if _YESTERDAY.search(text):
            return now - 2 * day, now
        m = _LAST_UNIT.search(text)
        if m:
            unit = m.group(1).lower()
            if unit in ("week", "weekend"):
                return now - 14 * day, now - 1 * day
            week = 7 * day
            if unit == "month":
                year, month = (
                    (now.year - 1, 12) if now.month == 1 else (now.year, now.month - 1)
                )
                start, end = _month_span(year, month)
                return start - week, min(end + week, now)
            start = _dt.datetime(now.year - 1, 1, 1, tzinfo=_dt.timezone.utc)
            end = _dt.datetime(
                now.year - 1, 12, 31, 23, 59, 59, tzinfo=_dt.timezone.utc
            )
            return start - week, min(end + week, now)
        m = _THIS_UNIT.search(text)
        if m:
            unit = m.group(1).lower()
            if unit == "week":
                start = now - _dt.timedelta(days=now.weekday())
            elif unit == "month":
                start = now.replace(day=1)
            else:
                start = now.replace(month=1, day=1)
            start = start.replace(hour=0, minute=0, second=0, microsecond=0)
            return start - day, now

    m = _IN_MONTH.search(text)
    if m:
        month = _MONTHS[m.group(1).lower()]
        if m.group(2):
            year = int(m.group(2))
        elif now is not None:
            year = now.year if month <= now.month else now.year - 1
        else:
            return None
        start, end = _month_span(year, month)
        return start - day, end + day
    return None
