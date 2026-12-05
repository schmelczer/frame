import re
from datetime import date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def _exif_zone(name: str | None) -> tzinfo | None:
    if not isinstance(name, str) or not name:
        return None
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError):
        # Some EXIF records have a fixed offset such as UTC-4 or +05:30.
        match = re.fullmatch(r"(?:UTC)?([+-])(\d{1,2})(?::?([0-5]\d))?", name)
        if not match:
            return None
        sign, hours, minutes = match.groups()
        if int(hours) >= 24:
            return None
        delta = timedelta(hours=int(hours), minutes=int(minutes or 0))
        return timezone(-delta if sign == "-" else delta)


def capture_date(asset: dict) -> date | None:
    """Return the calendar day at the place of capture."""
    exif = asset.get("exifInfo") or {}
    for key, value in (
        ("localDateTime", asset.get("localDateTime")),
        ("dateTimeOriginal", exif.get("dateTimeOriginal")),
        ("fileCreatedAt", asset.get("fileCreatedAt")),
    ):
        if not isinstance(value, str):
            continue
        try:
            timestamp = datetime.fromisoformat(value)
        except ValueError:
            continue
        # Immich's localDateTime already contains the photographer's wall time,
        # even when the serialized value ends in Z.
        if key == "localDateTime" or timestamp.tzinfo is None:
            return timestamp.date()
        if tz := _exif_zone(exif.get("timeZone")):
            timestamp = timestamp.astimezone(tz)
        return timestamp.date()
    return None


def anniversary_years(captured: date, today: date) -> int | None:
    """Years since capture for an anniversary within three days of today."""
    first_year = (today - timedelta(days=3)).year
    last_year = (today + timedelta(days=3)).year
    for year in range(max(first_year, captured.year + 1), last_year + 1):
        try:
            anniversary = captured.replace(year=year)
        except ValueError:
            # A February 29 photo has a nearby anniversary in non-leap years.
            anniversary = date(year, 2, 28)
        if abs((today - anniversary).days) <= 3:
            return year - captured.year
    return None
