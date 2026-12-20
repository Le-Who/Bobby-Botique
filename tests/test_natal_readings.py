from itertools import combinations

from app.natal.aspect_readings import aspect_meaning, aspect_reading, aspect_takeaway
from app.natal.calculator import _PLANETS, _SIGNS, ASPECT_ANGLES
from app.natal.models import Aspect, ChartData, InputQuality, PlanetPosition, TimePrecision
from app.natal.placements import planet_reading


def test_chapter_links_use_actual_pairs_and_a_stable_ascendant():
    from app.natal.local_reading import complete_chart_reading
    from app.natal.models import ReportSection

    chart = ChartData(
        input_quality=InputQuality(time_precision=TimePrecision.EXACT, houses_available=True, angles_available=True),
        planets=[
            PlanetPosition(key="sun", label="Солнце", longitude=45, sign="Телец", degree_in_sign=15),
            PlanetPosition(key="moon", label="Луна", longitude=135, sign="Лев", degree_in_sign=15),
        ],
        aspects=[Aspect(point_a="sun", point_b="moon", aspect="square", orb=0)],
        angles={"ascendant": 0.0},
    )
    provider = ReportSection(id="section-identity", title="Своё дело", body_markdown="Разговор о работе.")
    incorrect = ReportSection(id="section-aspects", title="Пара", body_markdown="**Солнце и Луна — трин.** Это ошибка.")
    seen = set()
    for i in range(len(_SIGNS)):
        chart.angles = {"ascendant": i * 30.0}
        sections = complete_chart_reading(chart, [provider, incorrect])
        assert provider in sections
        assert sections == complete_chart_reading(chart, sections)
        by_key = {s.id: s.body_markdown for s in sections}
        assert "Солнце и Луна — квадрат." in by_key["section-aspects"]
        intro = by_key["section-ascendant"]
        assert "Асцендент" in intro and "?" in intro and "°" not in intro
        seen.add(intro.split("\n\n")[1])
    assert len(seen) == len(_SIGNS)
    assert "section-aspects" in {s.id for s in complete_chart_reading(chart, [provider])}
    valid = incorrect.model_copy(update={"body_markdown": "**Солнце и Луна — квадрат.** Особенный рассказ."})
    assert valid in complete_chart_reading(chart, [provider, valid])
    chart.aspects = []
    chart.input_quality.time_precision = TimePrecision.UNKNOWN
    assert complete_chart_reading(chart, [provider, incorrect]) == [provider]


def test_brief_digest_keeps_both_readings_when_sun_and_moon_change_signs():
    from app.natal.local_reading import build_local_sections, reading_digest
    from app.natal.service import _focus_sections

    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.UNKNOWN,
            houses_available=False,
            angles_available=False,
            possible_signs={"sun": ["Рыбы", "Овен"], "moon": ["Лев", "Дева"]},
            moon_uncertainty=True,
        ),
        planets=[
            PlanetPosition(key="sun", label="Солнце", sign="Овен", longitude=0, degree_in_sign=0),
            PlanetPosition(key="moon", label="Луна", sign="Дева", longitude=150, degree_in_sign=0),
        ],
        aspects=[],
    )
    for changing_moon in [True, False]:
        if not changing_moon:
            del chart.input_quality.possible_signs["moon"]
        chapters = _focus_sections(build_local_sections(chart), "brief")
        digest = {key: text for key, _, text in reading_digest(chart, chapters)}
        assert set(digest) == {"section-identity", "section-emotions"}
        assert "Рыбы или Овен" in digest["section-identity"]
        assert ("Лев или Дева" in digest["section-emotions"]) == changing_moon
        assert not any("°" in value for value in digest.values())


def test_each_planet_pair_has_its_own_example_and_responds_to_the_actual_aspect():
    pairs = list(combinations([key for key, *_ in _PLANETS], 2))
    by_pair = {pair: set() for pair in pairs}
    takeaways = {pair: set() for pair in pairs}
    for name in ASPECT_ANGLES:
        stories = set()
        for a, b in pairs:
            aspect = Aspect(point_a=a, point_b=b, aspect=name, orb=1)
            story = aspect_reading(aspect)
            assert story == aspect_reading(aspect.model_copy(update={"point_a": b, "point_b": a}))
            assert 65 < len(story) <= 325
            assert "Сопоставьте" not in story and "могут быть важны" not in story
            assert aspect_meaning(aspect)
            headline = aspect_takeaway(aspect)
            assert 12 < len(headline) <= 80
            assert headline == aspect_takeaway(aspect.model_copy(update={"point_a": b, "point_b": a}))
            assert "°" not in headline and "орб" not in headline.lower()
            takeaways[a, b].add(headline)
            stories.add(story)
            by_pair[a, b].add(story)
        assert len(stories) == len(pairs)
    assert all(len(stories) >= 3 for stories in by_pair.values())
    assert all(len(headlines) == 3 for headlines in takeaways.values())
    assert len(set.union(*takeaways.values())) == 3 * len(pairs)


def test_placements_have_distinct_everyday_examples_in_all_signs():
    chart = ChartData(
        input_quality=InputQuality(time_precision=TimePrecision.EXACT, houses_available=True, angles_available=True),
        planets=[],
        aspects=[],
    )
    scenes = []
    for key, label, _ in _PLANETS:
        for index, sign in enumerate(_SIGNS):
            planet = PlanetPosition(key=key, label=label, sign=sign, longitude=index * 30, degree_in_sign=0)
            scene = planet_reading(chart, planet)
            assert 65 <= len(scene) <= 260, (key, sign, len(scene))
            assert "вам может быть важно" not in scene
            scenes.append(scene)
    assert len(set(scenes)) == len(_PLANETS) * len(_SIGNS)
