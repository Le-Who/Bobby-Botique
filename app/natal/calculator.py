from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import ephem

from app.astro import ecliptic_longitude
from app.natal.astronomy import (
    angular_distance,
    calculate_ascendant,
    calculate_mc,
    normalize_longitude,
)
from app.natal.geocoding import local_day_utc, range_utc
from app.natal.models import (
    Aspect,
    ChartData,
    House,
    InputQuality,
    PlanetPosition,
    ResolvedBirthData,
    TimePrecision,
)

_PLANETS = [
    ("sun", "Солнце", ephem.Sun),
    ("moon", "Луна", ephem.Moon),
    ("mercury", "Меркурий", ephem.Mercury),
    ("venus", "Венера", ephem.Venus),
    ("mars", "Марс", ephem.Mars),
    ("jupiter", "Юпитер", ephem.Jupiter),
    ("saturn", "Сатурн", ephem.Saturn),
    ("uranus", "Уран", ephem.Uranus),
    ("neptune", "Нептун", ephem.Neptune),
    ("pluto", "Плутон", ephem.Pluto),
]

_SIGNS = [
    "Овен",
    "Телец",
    "Близнецы",
    "Рак",
    "Лев",
    "Дева",
    "Весы",
    "Скорпион",
    "Стрелец",
    "Козерог",
    "Водолей",
    "Рыбы",
]

ASPECT_ANGLES = {
    "conjunction": 0,
    "sextile": 60,
    "square": 90,
    "trine": 120,
    "opposition": 180,
}


async def calculate_chart(resolved: ResolvedBirthData) -> ChartData:
    precision = resolved.birth_input.time_precision
    houses_available = precision != TimePrecision.UNKNOWN
    utc_dt = datetime.fromisoformat(resolved.utc_datetime.replace("Z", "+00:00"))
    utc_dt = utc_dt.replace(tzinfo=UTC) if utc_dt.tzinfo is None else utc_dt.astimezone(UTC)
    ephem_date = ephem.Date(utc_dt.replace(tzinfo=None))
    planets = [_planet_position(key, label, body_factory, ephem_date) for key, label, body_factory in _PLANETS]
    aspects = _calculate_aspects(planets)
    angles: dict[str, float] = {}
    houses: list[House] = []
    warnings: list[str] = []

    if houses_available:
        ascendant = calculate_ascendant(utc_dt, resolved.latitude, resolved.longitude)
        mc = calculate_mc(utc_dt, resolved.longitude)
        angles = {"ascendant": ascendant, "mc": mc}
        for number in range(1, 13):
            cusp = normalize_longitude(ascendant + (number - 1) * 30.0)
            houses.append(House(number=number, cusp_longitude=cusp, sign=zodiac_sign(cusp)))
        _assign_houses(planets, ascendant)
        warnings.append("Использована equal-house система домов от рассчитанного Асцендента.")
        if precision == TimePrecision.APPROXIMATE:
            warnings.append("Время рождения примерное: дома и углы показаны с ограниченной точностью.")
        elif precision == TimePrecision.RANGE:
            warnings.append("Использована середина интервала. Дома и углы приблизительны.")
    else:
        warnings.append("Время рождения неизвестно: дома, Асцендент и MC не рассчитываются как достоверные.")
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=precision,
            houses_available=houses_available,
            angles_available=houses_available,
            warnings=warnings,
        ),
        planets=planets,
        aspects=aspects,
        houses=houses,
        angles=angles,
    )
    if precision in {TimePrecision.UNKNOWN, TimePrecision.RANGE}:
        _record_variations(chart, resolved, utc_dt)
    return chart


def _planet_position(
    key: str,
    label: str,
    body_factory,
    ephem_date: ephem.Date,
    *,
    include_retrograde: bool = True,
) -> PlanetPosition:
    longitude = _body_longitude(body_factory, ephem_date)
    return PlanetPosition(
        key=key,
        label=label,
        longitude=longitude,
        sign=zodiac_sign(longitude),
        degree_in_sign=longitude % 30.0,
        retrograde=include_retrograde and _is_retrograde(body_factory, ephem_date),
    )


def _is_retrograde(body_factory, ephem_date: ephem.Date) -> bool:
    before = _body_longitude(body_factory, ephem.Date(ephem_date.datetime() - timedelta(hours=12)))
    after = _body_longitude(body_factory, ephem.Date(ephem_date.datetime() + timedelta(hours=12)))
    movement = (after - before + 180.0) % 360.0 - 180.0
    return movement < 0.0


def _body_longitude(body_factory, ephem_date: ephem.Date) -> float:
    return ecliptic_longitude(body_factory, ephem_date)


def _record_variations(chart: ChartData, resolved: ResolvedBirthData, reference: datetime) -> None:
    quality = chart.input_quality
    limited = quality.time_precision == TimePrecision.RANGE
    if limited:
        start, end = range_utc(resolved.birth_input, ZoneInfo(resolved.timezone))
    else:
        start, end = local_day_utc(date.fromisoformat(resolved.birth_input.birth_date), resolved.timezone)
    signs: dict[str, list[str]] = {p.key: [] for p in chart.planets}
    moon_aspects = _moon_aspects(chart.aspects)
    reference_houses = {p.key: p.house for p in chart.planets}
    changing_houses: set[str] = set()
    for instant in sorted({start, start + (end - start) / 4, reference, end - (end - start) / 4, end}):
        if instant == reference:
            sample = chart.planets
        else:
            ephem_date = ephem.Date(instant.replace(tzinfo=None))
            sample = [
                _planet_position(key, label, body, ephem_date, include_retrograde=False)
                for key, label, body in _PLANETS
            ]
            if not quality.moon_uncertainty:
                quality.moon_uncertainty = _moon_aspects(_calculate_aspects(sample)) != moon_aspects
            if limited:
                ascendant = calculate_ascendant(instant, resolved.latitude, resolved.longitude)
                if zodiac_sign(ascendant) != zodiac_sign(chart.angles["ascendant"]):
                    quality.ascendant_changes_sign = True
                _assign_houses(sample, ascendant)
                changing_houses.update(p.key for p in sample if p.house != reference_houses[p.key])
        for planet in sample:
            if planet.sign not in signs[planet.key]:
                signs[planet.key].append(planet.sign)
    quality.possible_signs = {key: values for key, values in signs.items() if len(values) > 1}
    quality.moon_uncertainty |= "moon" in quality.possible_signs
    quality.changing_houses = sorted(changing_houses)
    span = "в указанном интервале" if limited else "в течение дня"
    if quality.moon_uncertainty:
        quality.warnings.append(f"Знак или аспекты Луны могут отличаться {span}.")
    if quality.ascendant_changes_sign:
        quality.warnings.append(
            "Асцендент меняет знак в указанном интервале. Избегай однозначных выводов по углам и домам."
        )
    for planet in chart.planets:
        if alternatives := quality.possible_signs.get(planet.key):
            quality.warnings.append(
                f"{planet.label} меняет знак {span}. Учти оба варианта — {' и '.join(alternatives)}."
            )


def _moon_aspects(aspects: list[Aspect]) -> set[tuple[str, str, str]]:
    return {
        (aspect.point_a, aspect.point_b, aspect.aspect)
        for aspect in aspects
        if aspect.point_a == "moon" or aspect.point_b == "moon"
    }


def _calculate_aspects(planets: list[PlanetPosition]) -> list[Aspect]:
    aspects: list[Aspect] = []
    for index, first in enumerate(planets):
        for second in planets[index + 1 :]:
            distance = angular_distance(first.longitude, second.longitude)
            for aspect_name, aspect_angle in ASPECT_ANGLES.items():
                orb = abs(distance - aspect_angle)
                allowed = _allowed_orb(first.key, second.key, aspect_name)
                if orb <= allowed:
                    aspects.append(
                        Aspect(
                            point_a=first.key,
                            point_b=second.key,
                            aspect=aspect_name,
                            orb=round(orb, 2),
                        )
                    )
                    break
    return aspects


def _allowed_orb(first: str, second: str, aspect_name: str) -> float:
    if aspect_name == "sextile":
        return 4.0
    if first in {"sun", "moon"} or second in {"sun", "moon"}:
        return 8.0
    return 6.0


def _assign_houses(planets: list[PlanetPosition], asc: float) -> None:
    for planet in planets:
        offset = normalize_longitude(planet.longitude - asc)
        planet.house = int(offset // 30.0) + 1


def zodiac_sign(longitude: float) -> str:
    return _SIGNS[int(normalize_longitude(longitude) // 30.0)]
