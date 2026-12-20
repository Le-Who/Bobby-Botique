import math
import xml.etree.ElementTree as ET
from itertools import combinations

from app.natal.models import Aspect, ChartData, House, InputQuality, PlanetPosition, TimePrecision
from app.natal.svg_renderer import render_chart_svg


def sample_chart() -> ChartData:
    return ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.UNKNOWN,
            houses_available=False,
            angles_available=False,
        ),
        planets=[
            PlanetPosition(
                key="sun",
                label="Солнце",
                longitude=325.0,
                sign="Водолей",
                degree_in_sign=25.0,
                house=3,
            ),
            PlanetPosition(
                key="moon",
                label="Луна",
                longitude=45.0,
                sign="Телец",
                degree_in_sign=15.0,
                house=6,
            ),
        ],
        aspects=[Aspect(point_a="sun", point_b="moon", aspect="square", orb=2.4)],
        houses=[House(number=1, cusp_longitude=10.0, sign="Овен")],
    )


def test_chart_separates_conjunctions_across_aries_without_moving_aspects():
    chart = sample_chart()
    chart.planets = [
        chart.planets[0].model_copy(update={"key": key, "longitude": longitude})
        for key, longitude in zip(
            ("sun", "moon", "mars", "venus", "mercury", "jupiter", "saturn", "uranus", "neptune", "pluto"),
            (359.8, 0.2, 0.2, 2, 358, 5, 170, 170, 170, 171),
            strict=True,
        )
    ]
    chart.aspects = [Aspect(point_a="sun", point_b="moon", aspect="conjunction", orb=0.4)]
    root = ET.fromstring(render_chart_svg(chart))
    ns = {"s": "http://www.w3.org/2000/svg"}
    discs = root.findall(".//s:a/s:circle", ns)
    assert len(discs) == len(chart.planets)
    for first, second in combinations(discs, 2):
        distance = math.hypot(*(float(first.attrib[key]) - float(second.attrib[key]) for key in ("cx", "cy")))
        assert distance > float(first.attrib["r"]) + float(second.attrib["r"])
    for point in chart.planets:
        marker = root.find(f".//s:g[@data-marker='{point.key}']/s:line[@class='degree-tick']", ns)
        assert marker is not None
        x, y = (float(marker.attrib[name]) - 400 for name in ("x2", "y2"))
        expected = math.radians(180 - point.longitude)
        assert math.dist((x, y), (276 * math.cos(expected), 276 * math.sin(expected))) < 0.1
    aspect = root.find(".//s:line[@data-aspect='conjunction']", ns)
    assert aspect is not None
    assert (
        math.dist(
            [float(aspect.attrib[key]) for key in ("x1", "y1")],
            [float(aspect.attrib[key]) for key in ("x2", "y2")],
        )
        < 2
    )


def test_chart_orients_equal_houses_from_the_ascendant_and_labels_them():
    chart = sample_chart()
    chart.input_quality = InputQuality(time_precision=TimePrecision.EXACT, houses_available=True, angles_available=True)
    chart.angles = {"ascendant": 73.5, "mc": 357}
    chart.houses = [House(number=i + 1, cusp_longitude=(73.5 + i * 30) % 360, sign="") for i in range(12)]
    root = ET.fromstring(render_chart_svg(chart))
    ns = {"s": "http://www.w3.org/2000/svg"}
    cusps = root.findall(".//s:line[@data-house]", ns)
    assert len(cusps) == 12
    assert float(cusps[0].attrib["x2"]) < float(cusps[0].attrib["x1"])
    assert float(cusps[0].attrib["y1"]) == float(cusps[0].attrib["y2"])
    assert float(cusps[3].attrib["y2"]) > float(cusps[3].attrib["y1"])
    labels = {element.text for element in root.findall(".//s:text", ns)}
    assert {str(i) for i in range(1, 13)} <= labels


def test_accessible_label_respects_sign_uncertainty_and_localizes_motion():
    chart = sample_chart()
    chart.input_quality.possible_signs = {"moon": ["Овен", "Телец"]}
    chart.planets[1].retrograde = True
    svg = render_chart_svg(chart)
    assert "Луна · Овен или Телец, ретроградное движение" in svg
    assert "Солнце · Водолей 25°00′" in svg
    assert "дом 3" not in svg


def test_render_svg_contains_accessible_anchors():
    svg = render_chart_svg(sample_chart())

    assert svg.startswith("<svg")
    assert 'href="#section-sun"' in svg
    assert "Солнце" in svg
    assert "Время рождения неизвестно" in svg


def test_render_svg_uses_readable_zodiac_and_no_internal_text_legend():
    svg = render_chart_svg(sample_chart())

    assert "Овен" in svg
    assert "Рыбы" in svg
    assert 'class="chart-legend"' not in svg
    assert '<text x="44"' not in svg
    assert 'data-aspect="square"' in svg
    assert "data-house=" not in svg


def test_render_svg_uses_light_base_and_contrast_safe_chart_lines():
    svg = render_chart_svg(sample_chart())

    assert 'fill="#000' not in svg.lower()
    assert 'fill="black"' not in svg.lower()
    assert 'fill-opacity="0.92"' in svg
    assert 'stroke="var(--chart-rim, #39add4)" stroke-width="3.2"' in svg
    assert 'stroke="var(--chart-ticks, #517f96)" stroke-width="1.4"' in svg
    assert 'stroke-width="1.8" opacity="0.72"' in svg
    assert 'stroke="var(--chart-planet-rim, #39add4)" stroke-width="2.2"' in svg


def test_render_svg_does_not_emit_script_tags():
    svg = render_chart_svg(sample_chart())

    assert "<script" not in svg.lower()
    assert "javascript:" not in svg.lower()


def test_chart_zodiac_uses_text_presentation_and_round_background():
    root = ET.fromstring(render_chart_svg(sample_chart()))
    namespace = {"s": "http://www.w3.org/2000/svg"}
    zodiac = [text for text in root.findall("s:text", namespace) if text.find("s:title", namespace) is not None]

    assert len(zodiac) == 12
    assert all(text.find("s:title", namespace).tail.endswith("︎") for text in zodiac)
    assert all("Segoe UI Symbol" in text.get("font-family") for text in zodiac)
    assert not root.findall("s:rect", namespace)
    assert any(circle.get("fill") == "url(#natal-bg)" for circle in root.findall("s:circle", namespace))
