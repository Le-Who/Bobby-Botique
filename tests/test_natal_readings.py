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
        assert aspect_takeaway(chart.aspects[0]) in by_key["section-aspects"]
        assert aspect_reading(chart.aspects[0]) in by_key["section-aspects"]
        intro = by_key["section-ascendant"]
        assert "Асцендент" in intro and "?" in intro and "°" not in intro
        seen.add(intro.split("\n\n")[0])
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


def test_local_portrait_links_a_habit_to_its_cost_and_separates_care_from_needs():
    from app.natal.local_reading import build_local_sections, reading_digest

    chart = ChartData(
        input_quality=InputQuality(time_precision=TimePrecision.EXACT, houses_available=True, angles_available=True),
        planets=[
            PlanetPosition(key="sun", label="Солнце", sign="Дева", longitude=155, degree_in_sign=5),
            PlanetPosition(key="moon", label="Луна", sign="Рак", longitude=95, degree_in_sign=5),
            PlanetPosition(key="venus", label="Венера", sign="Лев", longitude=125, degree_in_sign=5),
        ],
        aspects=[],
    )
    sections = build_local_sections(chart)
    body = {item.id: item.body_markdown for item in sections}
    summary = body["section-summary"].split("\n\n")
    assert len(summary) == 3 and summary[0].startswith("**") and "устали сами" in summary[0]
    assert "письмо" in summary[1] and "ужин" in summary[1] and "«Я могу" in summary[2]
    assert "хвалит всех" in body["section-love"]
    assert "при других" in body["section-relationships"] and "«Обними меня" in body["section-relationships"]
    digest = {topic: text for _, topic, text in reading_digest(chart, sections)}
    assert digest["Что вас задевает"] in body["section-love"]
    assert all("?" not in text and "°" not in text and len(text) <= 112 for text in digest.values())


def test_short_combined_reading_keeps_a_personal_challenge_even_without_the_love_chapter():
    from app.natal.destiny_matrix import build_destiny_matrix_sections, calculate_destiny_matrix
    from app.natal.local_reading import build_local_sections, reading_digest
    from app.natal.service import _focus_sections

    matrix = calculate_destiny_matrix("2003-06-30")
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.UNKNOWN, houses_available=False, angles_available=False
        ),
        planets=[PlanetPosition(key="sun", label="Солнце", sign="Дева", longitude=155, degree_in_sign=5)],
        aspects=[],
        destiny_matrix=matrix,
    )
    chapters = _focus_sections(build_local_sections(chart) + build_destiny_matrix_sections(matrix), "brief")
    digest = {key: text for key, _, text in reading_digest(chart, chapters)}
    assert "устали сами" in digest["section-summary"]
    assert "section-destiny-money" in digest and "section-love" not in digest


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
