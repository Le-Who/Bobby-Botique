from __future__ import annotations

import html
import math
import re

from app.natal.models import ChartData, PlanetPosition, TimePrecision
from app.natal.placements import planet_details

_ZODIAC_SIGNS: tuple[tuple[str, str], ...] = (
    ("Овен", "♈"),
    ("Телец", "♉"),
    ("Близнецы", "♊"),
    ("Рак", "♋"),
    ("Лев", "♌"),
    ("Дева", "♍"),
    ("Весы", "♎"),
    ("Скорпион", "♏"),
    ("Стрелец", "♐"),
    ("Козерог", "♑"),
    ("Водолей", "♒"),
    ("Рыбы", "♓"),
)

_PLANET_SYMBOLS: dict[str, str] = {
    "sun": "☉",
    "moon": "☽",
    "mercury": "☿",
    "venus": "♀",
    "mars": "♂",
    "jupiter": "♃",
    "saturn": "♄",
    "uranus": "♅",
    "neptune": "♆",
    "pluto": "♇",
}


_PLANET_RADIUS = 224
_ASPECT_RADIUS = 144
_LABEL_SPACING = 17.0


def render_chart_svg(chart: ChartData) -> str:
    known_time = chart.input_quality.time_precision != TimePrecision.UNKNOWN
    show_houses = known_time and chart.input_quality.houses_available and bool(chart.houses)
    ascendant = chart.houses[0].cusp_longitude if show_houses else 0.0
    origin = 180.0 + ascendant
    if show_houses:
        description = "Начало первого дома слева. Цифры обозначают дома, линии в центре — аспекты."
    elif not known_time:
        description = "Время рождения неизвестно. Положения на местный полдень без домов и Асцендента."
    else:
        description = "Планеты и аспекты показаны без домов."
    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="60 60 680 680" role="group" '
        'aria-labelledby="chart-title chart-desc">',
        '<title id="chart-title">Натальная карта</title>',
        f'<desc id="chart-desc">{description} Положение каждой планеты отмечено точкой. Выберите символ, чтобы увидеть отметку на шкале.</desc>',
        '<defs><radialGradient id="natal-bg" cx="50%" cy="50%" r="50%">'
        '<stop offset="0%" stop-color="#fffdf8"/><stop offset="72%" stop-color="#f7eefc"/>'
        '<stop offset="100%" stop-color="#dcecff"/></radialGradient></defs>',
        '<circle cx="400" cy="400" r="330" fill="url(#natal-bg)"/>',
        '<circle cx="400" cy="400" r="328" fill="none" stroke="#8a6ed0" stroke-width="3.2"/>',
        '<circle cx="400" cy="400" r="276" fill="#fffdfc" fill-opacity="0.92" stroke="#9b87c9" stroke-width="1.8"/>',
        '<circle cx="400" cy="400" r="187" fill="none" stroke="#9b87c9" stroke-width="1.6"/>',
        '<circle cx="400" cy="400" r="144" fill="#ffffff" stroke="#9b87c9" stroke-width="1.6"/>',
    ]
    parts.extend(_render_zodiac_ticks(origin))
    if show_houses:
        parts.extend(_render_house_lines(chart, origin))
    parts.extend(_render_aspects(chart, origin))
    parts.extend(_render_planets(chart, origin))
    if show_houses:
        parts.extend(_render_house_numbers(chart, origin))
    parts.append("</svg>")
    return apply_chart_palette("".join(parts))


def apply_chart_palette(svg: str) -> str:
    """Theme drawing colors without changing stored coordinates or link targets.

    Fallback colors keep an exported standalone diagram readable. The hosted
    report supplies the dark Observatory or light Prism palette through CSS.
    The old renderer colors are also recognized for already stored diagrams.
    """
    colors = {
        "#fffdf8": ("glow", "#f7fdff"),
        "#f7eefc": ("glow-middle", "#e4f6fc"),
        "#dcecff": ("glow-edge", "#d6f2fa"),
        "#ffffff": ("surface", "#ffffff"),
        "#fffdfc": ("disk", "#effaff"),
        "#8a6ed0": ("rim", "#39add4"),
        "#9b87c9": ("ring", "#77b9cd"),
        "#d79aae": ("ring-soft", "#9bcddb"),
        "#7d68a8": ("ticks", "#517f96"),
        "#4d3a75": ("glyph", "#1d4156"),
        "#d4c6e2": ("houses", "#87b9ca"),
        "#7da7d9": ("harmonious", "#328bca"),
        "#d58cab": ("tense", "#d77985"),
        "#6e5597": ("planet-rim", "#39add4"),
        "#3f2e5c": ("planet", "#1d4156"),
        "#b45309": ("notice", "#765321"),
    }
    for color, (token, fallback) in colors.items():
        svg = svg.replace(f'="{color}"', f'="var(--chart-{token}, {fallback})"')
    return re.sub(r"([♈♉♊♋♌♍♎♏♐♑♒♓])(?![︎️])", r"\1︎", svg)


def _point(radius: int, angle: float) -> tuple[float, float]:
    radians = math.radians(angle)
    return 400 + math.cos(radians) * radius, 400 + math.sin(radians) * radius


def _spoke(angle: float, start: int, end: int, stroke: str, width: float, attributes: str = "") -> str:
    x1, y1 = _point(start, angle)
    x2, y2 = _point(end, angle)
    return (
        f'<line {attributes}x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
        f'stroke="{stroke}" stroke-width="{width:.1f}"/>'
    )


def _render_zodiac_ticks(origin: float) -> list[str]:
    parts: list[str] = []
    for degree in range(0, 360, 5):
        angle = origin - degree
        if degree % 30:
            length = 11 if degree % 10 == 0 else 5
            parts.append(_spoke(angle, 276 - length, 276, "#7d68a8", 1.4))
            continue
        parts.append(_spoke(angle, 260, 328, "#9b87c9", 1.8))
        x, y = _point(302, angle - 15)
        sign_name, symbol = _ZODIAC_SIGNS[degree // 30]
        parts.append(
            f'<text x="{x:.1f}" y="{y:.1f}" text-anchor="middle" dominant-baseline="central" '
            'font-family="Segoe UI Symbol, Apple Symbols, Noto Sans Symbols 2, sans-serif" font-size="35" fill="#4d3a75">'
            f"<title>{sign_name}</title>{symbol}</text>"
        )
    return parts


def _render_house_lines(chart: ChartData, origin: float) -> list[str]:
    parts: list[str] = []
    for house in chart.houses:
        angle = origin - house.cusp_longitude
        is_axis = house.number in {1, 7}
        parts.append(
            _spoke(
                angle,
                _ASPECT_RADIUS,
                260,
                "#8a6ed0" if is_axis else "#d4c6e2",
                3.2 if is_axis else 1.3,
                f'data-house="{house.number}" ',
            )
        )
    parts.append('<path d="M139 400l13 -8v16Z" fill="#8a6ed0"><title>Асцендент</title></path>')
    return parts


def _render_house_numbers(chart: ChartData, origin: float) -> list[str]:
    parts = []
    for house in chart.houses:
        x, y = _point(165, origin - house.cusp_longitude - 15)
        parts.append(
            f'<text class="house-number" x="{x:.1f}" y="{y:.1f}" text-anchor="middle" dominant-baseline="central" '
            f'font-family="Segoe UI, sans-serif" font-size="24" fill="#4d3a75">{house.number}</text>'
        )
    return parts


def _render_aspects(chart: ChartData, origin: float) -> list[str]:
    by_key = {planet.key: planet for planet in chart.planets}
    parts: list[str] = []
    for aspect in chart.aspects:
        first = by_key.get(aspect.point_a)
        second = by_key.get(aspect.point_b)
        if not first or not second:
            continue
        x1, y1 = _point(_ASPECT_RADIUS, origin - first.longitude)
        x2, y2 = _point(_ASPECT_RADIUS, origin - second.longitude)
        if aspect.aspect == "conjunction":
            color = "#8a6ed0"
        else:
            color = "#7da7d9" if aspect.aspect in {"trine", "sextile"} else "#d58cab"
        points = html.escape(f"{first.key} {second.key}", quote=True)
        parts.append(
            f'<line data-aspect="{html.escape(aspect.aspect, quote=True)}" data-points="{points}" '
            f'x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
            f'stroke="{color}" stroke-width="1.8" opacity="0.72"/>'
        )
    return parts


def _label_longitudes(planets: list[PlanetPosition]) -> dict[str, float]:
    """Separate glyphs with minimum squared displacement, cutting the circle at a free gap."""
    ordered = sorted(planets, key=lambda planet: planet.longitude)
    count = len(ordered)
    if count < 2:
        return {planet.key: planet.longitude for planet in planets}
    spacing = min(_LABEL_SPACING, 360 / count)
    gaps = [(planet.longitude - ordered[i - 1].longitude) % 360 for i, planet in enumerate(ordered)]
    for start in sorted(range(count), key=gaps.__getitem__, reverse=True):
        rotated = ordered[start:] + ordered[:start]
        blocks: list[tuple[float, int]] = []
        for i, planet in enumerate(rotated):
            value = planet.longitude + (360 if start + i >= count else 0) - i * spacing
            size = 1
            while blocks and blocks[-1][0] > value:
                previous, weight = blocks.pop()
                value = (previous * weight + value * size) / (size + weight)
                size += weight
            blocks.append((value, size))
        if blocks[-1][0] - blocks[0][0] <= 360 - count * spacing:
            offsets = (value for value, size in blocks for _ in range(size))
            return {
                planet.key: offset + i * spacing
                for i, (planet, offset) in enumerate(zip(rotated, offsets, strict=True))
            }
    return {planet.key: i * spacing for i, planet in enumerate(ordered)}


def _leader_path(angle: float, label_angle: float) -> str:
    """Interpolate in polar coordinates so displaced glyphs stay in zodiac order."""
    delta = (label_angle - angle + 180) % 360 - 180
    points = []
    for i in range(9):
        t = i / 8
        x, y = _point(_ASPECT_RADIUS + int(52 * t), angle + delta * t)
        points.append(f"{x:.1f} {y:.1f}")
    return "M" + " L".join(points)


def _render_planets(chart: ChartData, origin: float) -> list[str]:
    longitudes = _label_longitudes(chart.planets)
    markers: list[str] = []
    labels: list[str] = []
    for planet in chart.planets:
        angle = origin - planet.longitude
        label_angle = origin - longitudes[planet.key]
        x, y = _point(_PLANET_RADIUS, label_angle)
        mx, my = _point(_ASPECT_RADIUS, angle)
        key = html.escape(planet.key, quote=True)
        tick = _spoke(angle, 256, 276, "#6e5597", 7, 'class="degree-tick" opacity="0" ')
        sign_start = origin - 30 * math.floor(planet.longitude / 30)
        sx, sy = _point(328, sign_start - 0.6)
        ex, ey = _point(328, sign_start - 29.4)
        markers.append(
            f'<g data-marker="{key}"><circle cx="{mx:.1f}" cy="{my:.1f}" r="4.5" fill="#6e5597"/>'
            f'<path class="aspect-leader" d="{_leader_path(angle, label_angle)}" fill="none" stroke="#7d68a8" stroke-width="1.8"/>{tick}'
            f'<path class="sign-segment" d="M{sx:.1f} {sy:.1f} A328 328 0 0 0 {ex:.1f} {ey:.1f}" '
            'fill="none" stroke="#6e5597" stroke-width="9" opacity="0"/></g>'
        )
        title = html.escape(f"{planet.label} · {planet_details(chart, planet)}")
        symbol = html.escape(_PLANET_SYMBOLS.get(planet.key, planet.key[:2].upper()) + "︎")
        labels.append(
            f'<a href="#section-{key}" data-planet="{key}" aria-label="{title}"><title>{title}</title>'
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="29" fill="#ffffff" stroke="#6e5597" stroke-width="2.2"/>'
            f'<text x="{x:.1f}" y="{y:.1f}" text-anchor="middle" dominant-baseline="central" '
            f'font-family="Segoe UI Symbol, Apple Symbols, Noto Sans Symbols 2, sans-serif" font-size="36" fill="#3f2e5c">{symbol}</text></a>'
        )
    return markers + labels
