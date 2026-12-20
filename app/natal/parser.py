from __future__ import annotations

import re
from datetime import date

from app.natal.city_catalog import search_countries
from app.natal.models import BirthInput, TimePrecision


class BirthInputParseError(ValueError):
    pass


class BirthTimeParseError(BirthInputParseError):
    pass


_DATE_RE_DMY = re.compile(r"^\s*(\d{1,2})\.(\d{1,2})\.(\d{4})\s*$")
_DATE_RE_ISO = re.compile(r"^\s*(\d{4})-(\d{1,2})-(\d{1,2})\s*$")
_TIME_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")

_TIME_PRECISION_MAP = {
    "точное": TimePrecision.EXACT,
    "exact": TimePrecision.EXACT,
    "примерное": TimePrecision.APPROXIMATE,
    "approx": TimePrecision.APPROXIMATE,
    "approximate": TimePrecision.APPROXIMATE,
    "диапазон": TimePrecision.RANGE,
    "range": TimePrecision.RANGE,
    "неизвестно": TimePrecision.UNKNOWN,
    "не знаю": TimePrecision.UNKNOWN,
    "unknown": TimePrecision.UNKNOWN,
}

_FOCUS_MAP = {
    "общий": "general",
    "отношения": "relationships",
    "карьера": "career",
    "психология": "psychology",
    "кратко": "brief",
}


def parse_birth_table(text: str) -> BirthInput:
    fields = _parse_key_values(text)

    birth_date = normalize_birth_date(_get_required(fields, "Дата рождения"))
    precision_raw = _get_required(fields, "Время рождения")
    time_precision = _normalize_time_precision(precision_raw)
    birth_place = _get_required(fields, "Место рождения")
    country_code = _normalize_country_code(_get_required(fields, "Страна рождения"))
    focus = normalize_focus(fields.get("фокус разбора", "general"))
    language = fields.get("язык", "ru").strip() or "ru"

    time_value = (
        fields.get("если диапазон", "")
        if time_precision == TimePrecision.RANGE
        else fields.get("если точное или примерное", "")
    )
    birth_time, range_start, range_end = parse_birth_time(time_precision, time_value, fallback=precision_raw)

    return BirthInput(
        birth_date=birth_date,
        time_precision=time_precision,
        birth_time=birth_time,
        birth_time_range_start=range_start,
        birth_time_range_end=range_end,
        birth_place=birth_place,
        birth_place_country_code=country_code,
        language=language,
        focus=focus,
    )


def _parse_key_values(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue
        key, value = line.split(":", 1)
        normalized_key = key.strip().lower()
        fields[normalized_key] = value.strip()
    return fields


def _get_required(fields: dict[str, str], label: str) -> str:
    value = fields.get(label.lower(), "").strip()
    if not value:
        raise BirthInputParseError(f"Поле обязательно: {label}")
    return value


def normalize_birth_date(raw: str, *, iso_only: bool = False) -> str:
    if iso_only and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw):
        raise BirthInputParseError("Дата рождения должна быть в формате YYYY-MM-DD.")
    dmy = _DATE_RE_DMY.match(raw)
    if dmy:
        day, month, year = (int(part) for part in dmy.groups())
    else:
        iso = _DATE_RE_ISO.match(raw)
        if not iso:
            raise BirthInputParseError("Дата рождения должна быть в формате ДД.ММ.ГГГГ или YYYY-MM-DD.")
        year, month, day = (int(part) for part in iso.groups())
    try:
        parsed = date(year, month, day)
    except ValueError as exc:
        raise BirthInputParseError("Дата рождения некорректна.") from exc
    if parsed.year < 1900:
        raise BirthInputParseError("Укажите дату рождения не раньше 1900 года.")
    if parsed > date.today():
        raise BirthInputParseError("Дата рождения не может быть в будущем.")
    return parsed.isoformat()


def parse_birth_time(
    precision: TimePrecision, raw: str, *, fallback: str = ""
) -> tuple[str | None, str | None, str | None]:
    if precision == TimePrecision.UNKNOWN:
        return None, None, None
    if precision == TimePrecision.RANGE:
        times = _TIME_RE.findall(raw)
        if len(times) != 2:
            raise BirthTimeParseError("Диапазон времени должен содержать начало и конец.")
        start, end = (f"{int(hour):02d}:{minute}" for hour, minute in times)
        if end <= start:
            raise BirthTimeParseError("Диапазон времени должен быть в пределах одного дня.")
        return None, start, end
    value = _extract_time(raw) or _extract_time(fallback)
    if not value:
        label = "точное" if precision == TimePrecision.EXACT else "примерное"
        raise BirthTimeParseError(f"Укажите {label} время рождения.")
    return value, None, None


def _normalize_time_precision(raw: str) -> TimePrecision:
    value = raw.strip().lower()
    for needle, precision in _TIME_PRECISION_MAP.items():
        if needle in value:
            return precision
    raise BirthInputParseError("Время рождения должно быть: точное, примерное, диапазон или неизвестно.")


def _extract_time(raw: str) -> str | None:
    match = _TIME_RE.search(raw)
    if not match:
        return None
    hour, minute = match.groups()
    return f"{int(hour):02d}:{minute}"


def normalize_focus(raw: str) -> str:
    value = raw.strip().lower()
    if not value:
        return "general"
    return _FOCUS_MAP.get(value, value)


def _normalize_country_code(raw: str) -> str | None:
    value = raw.strip()
    if not value:
        return None
    matches = search_countries(value, limit=1)
    if not matches:
        raise BirthInputParseError("Страна рождения не найдена.")
    return matches[0].code
