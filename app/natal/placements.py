from __future__ import annotations

from app.natal.models import Aspect, ChartData, PlanetPosition, TimePrecision
from app.natal.planet_scenes import PLANET_SCENES

POINT_MEANINGS = {
    "sun": "Ядро личности",
    "moon": "Эмоции и потребности",
    "mercury": "Мышление и речь",
    "venus": "Любовь и ценности",
    "mars": "Энергия и действие",
    "jupiter": "Рост и возможности",
    "saturn": "Границы и ответственность",
    "uranus": "Свобода и перемены",
    "neptune": "Интуиция и мечты",
    "pluto": "Глубина и трансформация",
}

HOUSE_TOPICS = {
    1: "Самовыражение и первое впечатление",
    2: "Собственные ресурсы и ценности",
    3: "Общение и повседневное обучение",
    4: "Дом, семья и корни",
    5: "Творчество, игра и увлечения",
    6: "Повседневные дела и привычки",
    7: "Партнёрство и договорённости",
    8: "Доверие и общие обязательства",
    9: "Мировоззрение, обучение и путешествия",
    10: "Призвание и общественная роль",
    11: "Друзья и совместные проекты",
    12: "Уединение и внутренняя жизнь",
}

_ASPECTS = {
    "conjunction": "соединение",
    "sextile": "секстиль",
    "square": "квадрат",
    "trine": "трин",
    "opposition": "оппозиция",
}


def sign_label(chart: ChartData, planet: PlanetPosition) -> str:
    alternatives = chart.input_quality.possible_signs.get(planet.key)
    return " или ".join(alternatives) if alternatives else planet.sign


def planet_reading(chart: ChartData, planet: PlanetPosition) -> str:
    if planet.key in chart.input_quality.possible_signs:
        span = "в указанном интервале" if chart.input_quality.time_precision == TimePrecision.RANGE else "в течение дня"
        return f"Знак меняется {span}. Без уточнения времени рождения подходят оба варианта."
    return PLANET_SCENES.get(planet.key, {}).get(planet.sign, "")


def degree_text(longitude: float) -> str:
    minutes = int((longitude % 30) * 60)
    return f"{minutes // 60}°{minutes % 60:02d}′"


def planet_details(chart: ChartData, planet: PlanetPosition) -> str:
    quality = chart.input_quality
    sign = sign_label(chart, planet)
    parts = [sign] if planet.key in quality.possible_signs else [f"{sign} {degree_text(planet.degree_in_sign)}"]
    if quality.houses_available and quality.time_precision != TimePrecision.UNKNOWN and planet.house:
        suffix = " на середину интервала" if planet.key in quality.changing_houses else ""
        parts.append(f"дом {planet.house}{suffix}")
    if planet.retrograde:
        parts.append("ретроградное движение")
    return ", ".join(parts)


def aspect_description(aspect: Aspect, labels: dict[str, str]) -> tuple[str, str, str]:
    first = labels.get(aspect.point_a, aspect.point_a)
    second = labels.get(aspect.point_b, aspect.point_b)
    name = _ASPECTS.get(aspect.aspect, aspect.aspect)
    orb = f"{aspect.orb:.2f}".rstrip("0").rstrip(".").replace(".", ",")
    return f"{first} и {second}", name, f"{orb}°"
