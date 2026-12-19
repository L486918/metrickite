"""Domain-agnostic time grain parsing, hierarchy validation, and period span checks."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import re
from typing import Literal


CALENDAR_GRAINS: tuple[str, ...] = (
    "second",
    "minute",
    "hour",
    "day",
    "week",
    "month",
    "quarter",
    "year",
)
CALENDAR_RANK: dict[str, int] = {grain: idx for idx, grain in enumerate(CALENDAR_GRAINS)}
_CALENDAR_SECONDS: dict[str, int | None] = {
    "second": 1,
    "minute": 60,
    "hour": 3600,
    "day": 86400,
    "week": 604800,
    "month": None,
    "quarter": None,
    "year": None,
}
_ISO_DURATION_RE = re.compile(r"^PT(\d+)([HMS])$", re.IGNORECASE)
_ISO_UNIT_MAP = {"H": ("hour", 3600), "M": ("minute", 60), "S": ("second", 1)}


@dataclass(frozen=True)
class ParsedTimeGrain:
    """Normalized representation of either total, standard calendar, or ISO-8601 interval grain."""

    raw: str
    kind: Literal["total", "calendar", "interval"]
    unit: str | None
    amount: int = 1
    duration_seconds: int | None = None


def parse_time_grain(grain: str) -> ParsedTimeGrain:
    """Parse a generic time grain ('total', calendar unit, or ISO-8601 PT<n><H|M|S>)."""
    if not isinstance(grain, str) or not grain.strip():
        raise ValueError("Time grain must be a non-empty string.")
    cleaned = grain.strip()
    lowered = cleaned.lower()

    if lowered == "total":
        return ParsedTimeGrain(raw="total", kind="total", unit=None, amount=1, duration_seconds=None)

    if lowered in CALENDAR_RANK:
        return ParsedTimeGrain(
            raw=lowered,
            kind="calendar",
            unit=lowered,
            amount=1,
            duration_seconds=_CALENDAR_SECONDS[lowered],
        )

    match = _ISO_DURATION_RE.match(cleaned)
    if match:
        amount = int(match.group(1))
        unit_char = match.group(2).upper()
        if amount <= 0:
            raise ValueError(f"Interval time grain '{grain}' must have positive duration.")
        unit_name, base_sec = _ISO_UNIT_MAP[unit_char]
        return ParsedTimeGrain(
            raw=f"PT{amount}{unit_char}",
            kind="interval",
            unit=unit_name,
            amount=amount,
            duration_seconds=amount * base_sec,
        )

    raise ValueError(
        f"Unsupported time grain '{grain}'. Expected 'total', one of {CALENDAR_GRAINS}, "
        "or an ISO-8601 duration like 'PT15M', 'PT5M', or 'PT4H'."
    )


def is_grain_allowed(
    requested: ParsedTimeGrain,
    *,
    allowed_grains: tuple[str, ...],
    min_grain: str | None,
) -> bool:
    """Check whether `requested` grain is permitted by a dataset's allowlist or min_grain."""
    if requested.kind == "total":
        return True

    if allowed_grains:
        canonical_allowed = {parse_time_grain(g).raw for g in allowed_grains}
        return requested.raw in canonical_allowed

    if min_grain is not None:
        min_parsed = parse_time_grain(min_grain)
        if min_parsed.kind == "total":
            return False

        if requested.kind == "calendar" and min_parsed.kind == "calendar":
            assert requested.unit is not None and min_parsed.unit is not None
            return CALENDAR_RANK[requested.unit] >= CALENDAR_RANK[min_parsed.unit]

        if requested.kind == "interval" and min_parsed.kind == "interval":
            assert requested.duration_seconds is not None and min_parsed.duration_seconds is not None
            return (
                requested.duration_seconds >= min_parsed.duration_seconds
                and requested.duration_seconds % min_parsed.duration_seconds == 0
            )

        if requested.kind == "interval" and min_parsed.kind == "calendar":
            assert requested.duration_seconds is not None
            if min_parsed.duration_seconds is None:
                return False
            return (
                requested.duration_seconds >= min_parsed.duration_seconds
                and requested.duration_seconds % min_parsed.duration_seconds == 0
            )

        # requested.kind == "calendar" and min_parsed.kind == "interval"
        assert requested.unit is not None and min_parsed.duration_seconds is not None
        if CALENDAR_RANK[requested.unit] >= CALENDAR_RANK["day"]:
            return True
        assert requested.duration_seconds is not None
        return (
            requested.duration_seconds >= min_parsed.duration_seconds
            and requested.duration_seconds % min_parsed.duration_seconds == 0
        )

    return False


def effective_allowed_calendar_grains(
    allowed_grains: tuple[str, ...], min_grain: str | None
) -> tuple[str, ...]:
    """Return canonical allowed grain labels exposed to users and agents."""
    if allowed_grains:
        return tuple(parse_time_grain(g).raw for g in allowed_grains)
    if min_grain is None:
        return ()

    min_parsed = parse_time_grain(min_grain)
    if min_parsed.kind == "calendar" and min_parsed.unit is not None:
        min_rank = CALENDAR_RANK[min_parsed.unit]
        return tuple(g for g in CALENDAR_GRAINS if CALENDAR_RANK[g] >= min_rank)
    if min_parsed.kind == "interval":
        assert min_parsed.duration_seconds is not None
        compatible_subday = [
            g
            for g in ("second", "minute", "hour")
            if (_CALENDAR_SECONDS[g] or 0) >= min_parsed.duration_seconds
            and (_CALENDAR_SECONDS[g] or 0) % min_parsed.duration_seconds == 0
        ]
        higher = [g for g in CALENDAR_GRAINS if CALENDAR_RANK[g] >= CALENDAR_RANK["day"]]
        return tuple(dict.fromkeys([min_parsed.raw, *compatible_subday, *higher]))
    return ()


def finest_grain_rank(
    allowed_grains: tuple[str, ...], min_grain: str | None
) -> int:
    """Return an integer coarseness rank (smaller = finer) for comparing datasets."""
    if min_grain is not None:
        parsed = parse_time_grain(min_grain)
        if parsed.kind == "calendar" and parsed.unit is not None:
            return CALENDAR_RANK[parsed.unit] * 10
        if parsed.kind == "interval":
            return 5  # finer than day, slightly coarser than 1s
    if allowed_grains:
        ranks: list[int] = []
        for g in allowed_grains:
            p = parse_time_grain(g)
            if p.kind == "calendar" and p.unit is not None:
                ranks.append(CALENDAR_RANK[p.unit] * 10)
            elif p.kind == "interval":
                ranks.append(5)
        if ranks:
            return min(ranks)
    return 999


def spans_multiple_periods(
    start: date | datetime,
    end: date | datetime,
    *,
    allowed_grains: tuple[str, ...],
    min_grain: str | None,
) -> bool:
    """Return True if half-open [start, end) spans more than one finest native period."""
    finest = _finest_grain(allowed_grains, min_grain)
    if finest is None:
        return (end - start).total_seconds() > 86400

    start_dt = _as_datetime(start)
    end_dt = _as_datetime(end)
    last_inclusive_dt = end_dt - timedelta(microseconds=1)

    if finest.kind == "interval" and finest.duration_seconds is not None:
        return (end_dt - start_dt).total_seconds() > finest.duration_seconds

    unit = finest.unit
    if unit in ("second", "minute", "hour", "day"):
        sec = _CALENDAR_SECONDS[unit]
        assert sec is not None
        return (end_dt - start_dt).total_seconds() > sec

    last_date = (end - timedelta(days=1)) if not isinstance(end, datetime) else last_inclusive_dt.date()
    start_date = start.date() if isinstance(start, datetime) else start

    if unit == "week":
        return start_date.isocalendar()[:2] != last_date.isocalendar()[:2]
    if unit == "month":
        return (start_date.year, start_date.month) != (last_date.year, last_date.month)
    if unit == "quarter":
        return (start_date.year, (start_date.month - 1) // 3) != (
            last_date.year,
            (last_date.month - 1) // 3,
        )
    if unit == "year":
        return start_date.year != last_date.year

    return (end_dt - start_dt).total_seconds() > 86400


def _finest_grain(
    allowed_grains: tuple[str, ...], min_grain: str | None
) -> ParsedTimeGrain | None:
    if min_grain is not None:
        return parse_time_grain(min_grain)
    if not allowed_grains:
        return None
    parsed = [parse_time_grain(g) for g in allowed_grains]
    calendar_items = [p for p in parsed if p.kind == "calendar" and p.unit is not None]
    interval_items = [p for p in parsed if p.kind == "interval" and p.duration_seconds is not None]
    if interval_items:
        finest_interval = min(interval_items, key=lambda p: p.duration_seconds or 0)
        if not calendar_items:
            return finest_interval
        finest_cal = min(calendar_items, key=lambda p: CALENDAR_RANK[p.unit or "year"])
        if finest_cal.duration_seconds is not None and finest_cal.duration_seconds < (finest_interval.duration_seconds or 0):
            return finest_cal
        return finest_interval
    if calendar_items:
        return min(calendar_items, key=lambda p: CALENDAR_RANK[p.unit or "year"])
    return None


def _as_datetime(val: date | datetime) -> datetime:
    if isinstance(val, datetime):
        return val
    return datetime(val.year, val.month, val.day)
