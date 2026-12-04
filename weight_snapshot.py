"""Build and atomically persist the privacy-bounded weight snapshot."""
from __future__ import annotations

import json
import math
import os
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

SCHEMA_VERSION = 1
SNAPSHOT_DAYS = 28
TIMEZONE = "Asia/Shanghai"
BEIJING = ZoneInfo(TIMEZONE)

_OPTIONAL_FIELDS = (
    "bmi",
    "body_fat_rate",
    "fat_mass",
    "muscle_mass",
    "skeletal_muscle_mass",
    "moisture_rate",
    "bone_mass",
    "visceral_fat",
    "basal_metabolism",
    "body_age",
)


def _number(value: Any) -> int | float | None:
    """Normalize JSON numbers, treating non-positive/non-finite values as unmeasured."""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return int(parsed) if parsed.is_integer() else parsed


def _timestamp(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        timestamp = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    # Do not accept lossy values such as 123.5 or an out-of-range datetime.
    try:
        if float(value) != timestamp or timestamp < 0:
            return None
        datetime.fromtimestamp(timestamp, BEIJING)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return timestamp


def _end_date(value: str | date) -> date:
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise ValueError("end_date must be an ISO date")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("end_date must be an ISO date")
    return parsed


def build_snapshot(
    rows: Iterable[dict[str, Any]],
    end_date: str | date,
    *,
    fetched_at: datetime | None = None,
) -> dict[str, Any]:
    """Return a sorted, daily-deduplicated snapshot containing only public fields.

    Invalid measurements are ignored. For duplicate Beijing dates, the row with
    the latest timestamp wins; stable sorting makes the later row win ties.
    """
    parsed_end_date = _end_date(end_date)
    if fetched_at is None:
        fetched_at = datetime.now(BEIJING)
    elif fetched_at.tzinfo is None or fetched_at.utcoffset() is None:
        raise ValueError("fetched_at must be timezone-aware")
    fetched_text = fetched_at.astimezone(BEIJING).isoformat()

    sortable: list[tuple[int, dict[str, Any]]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        timestamp = _timestamp(row.get("time"))
        weight = _number(row.get("weight"))
        if timestamp is None or weight is None or weight <= 0:
            continue
        sortable.append((timestamp, row))

    latest_by_day: dict[date, tuple[int, dict[str, Any]]] = {}
    for timestamp, row in sorted(sortable, key=lambda item: item[0]):
        day = datetime.fromtimestamp(timestamp, BEIJING).date()
        latest_by_day[day] = (timestamp, row)

    daily: list[dict[str, Any]] = []
    for day in sorted(latest_by_day):
        timestamp, row = latest_by_day[day]
        weight = _number(row.get("weight"))
        # The row was validated above; this assertion also narrows its type.
        assert weight is not None
        item: dict[str, Any] = {
            "date": day.isoformat(),
            "time": timestamp,
            "weight": weight,
        }
        for field in _OPTIONAL_FIELDS:
            value = _number(row.get(field))
            if value is not None:
                item[field] = value
        daily.append(item)

    return {
        "schema_version": SCHEMA_VERSION,
        "fetched_at": fetched_text,
        "end_date": parsed_end_date.isoformat(),
        "days": SNAPSHOT_DAYS,
        "timezone": TIMEZONE,
        "daily": daily,
    }


def write_snapshot_atomic(snapshot: dict[str, Any], path: str | os.PathLike[str]) -> None:
    """Write a snapshot using same-directory temp, fsync, 0600, and replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Serialize before touching the destination so JSON failures preserve it.
    payload = (json.dumps(snapshot, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode(
        "utf-8"
    )
    descriptor, temporary_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        temporary.unlink(missing_ok=True)
        raise
