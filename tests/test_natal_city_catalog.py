import json

import pytest

from app.natal import city_catalog
from app.natal.city_catalog import (
    CityCatalog,
    CityRecord,
    CountryRecord,
    find_city_by_id,
    load_city_overrides,
    search_cities,
    search_countries,
    warm_city_catalog,
)


def test_search_cities_matches_cyrillic_prefix_and_returns_timezone():
    results = search_cities("Оде", limit=5)

    assert results
    assert results[0].name in {"Odesa", "Odessa"}
    assert results[0].timezone == "Europe/Kyiv"
    assert results[0].latitude
    assert results[0].longitude


def test_search_cities_ranks_larger_exact_prefix_before_smaller_matches():
    catalog = CityCatalog(
        cities=[
            CityRecord(
                geoname_id="small",
                name="Ottawa",
                country_code="US",
                admin1_code="",
                latitude=41.0,
                longitude=-91.0,
                timezone="America/Chicago",
                population=6000,
                alternatenames=("Оттава",),
            ),
            CityRecord(
                geoname_id="large",
                name="Ottawa",
                country_code="CA",
                admin1_code="08",
                latitude=45.4215,
                longitude=-75.6972,
                timezone="America/Toronto",
                population=1000000,
                alternatenames=("Оттава",),
            ),
        ],
        countries=[CountryRecord(code="CA", name="Canada", population=1000000)],
    )

    results = catalog.search("Отт", limit=2)

    assert [city.geoname_id for city in results] == ["large", "small"]


def test_search_cities_uses_prefix_candidate_index_for_autocomplete():
    cities = [
        CityRecord(
            geoname_id=f"beta-{index}",
            name=f"Beta {index}",
            country_code="US",
            admin1_code="",
            latitude=40.0,
            longitude=-75.0,
            timezone="America/New_York",
            population=index,
        )
        for index in range(50)
    ] + [
        CityRecord(
            geoname_id="odesa",
            name="Odesa",
            country_code="UA",
            admin1_code="17",
            latitude=46.48572,
            longitude=30.74383,
            timezone="Europe/Kyiv",
            population=1000000,
            alternatenames=("Одесса",),
        )
    ]
    catalog = CityCatalog(cities=cities)

    candidates = catalog.city_candidate_rows("Оде")
    results = catalog.search("Оде", limit=5)

    assert len(candidates) == 1
    assert len(candidates) < len(catalog._search_rows)
    assert [city.geoname_id for city in results] == ["odesa"]


def test_search_cities_falls_back_to_substring_scan_when_prefix_index_has_too_few_results():
    catalog = CityCatalog(
        cities=[
            CityRecord(
                geoname_id="new-york",
                name="New York",
                country_code="US",
                admin1_code="NY",
                latitude=40.71427,
                longitude=-74.00597,
                timezone="America/New_York",
                population=8000000,
            )
        ]
    )

    results = catalog.search("ork", limit=5)

    assert [city.geoname_id for city in results] == ["new-york"]


@pytest.mark.parametrize("country", [None, "ua", "CA"])
def test_city_search_top_k_substrings_is_independent_of_candidate_bucket_and_limit(country):
    """Only Norway rows have the O-initial alias; equal-population city names and IDs still break ties."""
    rows = [
        CityRecord(
            geoname_id=str(i),
            name=("York" if i % 2 else "Norway") + str(i // 3),
            country_code="UA" if i % 3 else "CA",
            admin1_code="",
            latitude=50,
            longitude=30,
            timezone="UTC",
            population=(i // 4) * 10,
            alternatenames=() if i % 2 else ("Ohio",),
        )
        for i in range(60)
    ]
    rows.extend(CityRecord(str(i), "Orwell", cc, "", 50, 30, "UTC", 1) for i, cc in [(60, "CA"), (61, "UA")])
    catalog = CityCatalog(rows)
    eligible = [row for row in rows if country is None or row.country_code == country.upper()]
    expected = sorted(
        eligible, key=lambda row: (not row.name.startswith("Or"), -row.population, row.name, row.geoname_id)
    )
    for limit in (0, 1, 8, 16, 100):
        assert catalog.search("or", limit, country_code=country) == expected[: max(1, limit)]


def test_city_indexes_reuse_one_normalized_row_per_city():
    cities = [
        CityRecord("a", "Norway", "DE", "", 1, 2, "UTC", 5, alternatenames=("Norwegen", "Morwegia", "York")),
        CityRecord("b", "Helsinki", "FI", "", 1, 2, "UTC", 5),
    ]
    catalog = CityCatalog(cities)
    canonical_rows = {id(row) for row in catalog._search_rows}
    assert {id(row) for group in catalog._city_prefix_index.values() for row in group} == canonical_rows
    assert {id(row) for group in catalog._city_country_rows.values() for row in group} == canonical_rows
    assert {cc: [row[0] for row in group] for cc, group in catalog._city_country_rows.items()} == {
        "DE": cities[:1],
        "FI": cities[1:],
    }


def test_search_uses_the_same_canonical_duplicate_as_find_by_id(tmp_path):
    path = tmp_path / "duplicate-overrides.json"
    location = {"country_code": "DE", "latitude": 1, "longitude": 2, "timezone": "Europe/Berlin"}
    rows = [
        {**location, "name": "Norse", "geoname_id": "distinct", "population": 5, "alternatenames": ["Oslo"]},
        {**location, "name": "York", "geoname_id": "duplicate", "population": 10, "alternatenames": ["Priorborough"]},
        {**location, "name": "York", "geoname_id": "duplicate", "population": 10, "latitude": 2},
    ]
    path.write_text(json.dumps({"cities": rows}), encoding="utf-8")
    catalog = CityCatalog(load_city_overrides(path))

    canonical = catalog.find_by_id("duplicate")
    assert canonical is not None and canonical.latitude == 2
    assert catalog.search("or", 1, "DE") == [canonical]
    assert catalog.search("or", 8, "DE") == [canonical, catalog.find_by_id("distinct")]
    assert not catalog.search("Priorborough", country_code="DE")


def test_find_city_by_id_returns_packaged_record():
    city = find_city_by_id(search_cities("Оттава", limit=1)[0].geoname_id)

    assert city is not None
    assert city.timezone.startswith("America/")


def test_city_display_name_includes_region_when_known():
    city = CityRecord(
        geoname_id="reading-pa",
        name="Reading",
        country_code="US",
        admin1_code="PA",
        latitude=40.3356,
        longitude=-75.9269,
        timezone="America/New_York",
        population=95112,
        admin1_name="Pennsylvania",
    )

    assert city.display_name == "Reading, Pennsylvania, United States"


def test_packaged_us_city_display_name_includes_state_for_disambiguation():
    results = search_cities("Reading", limit=10, country_code="US")
    reading_pa = next(city for city in results if city.name == "Reading" and city.admin1_code == "PA")

    assert reading_pa.display_name == "Reading, Pennsylvania, United States"


def test_search_cities_prefers_exact_city_name_over_similar_substring():
    results = search_cities("Reading", limit=5, country_code="US")

    assert results[0].name == "Reading"


def test_search_cities_uses_admin_region_to_disambiguate_same_name_city():
    results = search_cities("Reading, Massachusetts", limit=5, country_code="US")

    assert results
    assert results[0].name == "Reading"
    assert results[0].admin1_code == "MA"


def test_search_countries_matches_cyrillic_prefix():
    results = search_countries("У", limit=5)

    assert results
    assert results[0].code == "UA"


@pytest.mark.parametrize(
    ("query", "country_code"),
    [
        ("Франция", "FR"),
        ("Испания", "ES"),
        ("Италия", "IT"),
        ("Грузия", "GE"),
        ("Армения", "AM"),
        ("Молдова", "MD"),
        ("Нидерланды", "NL"),
        ("Чехия", "CZ"),
        ("Сербия", "RS"),
        ("Латвия", "LV"),
    ],
)
def test_search_countries_matches_common_russian_country_names(query: str, country_code: str):
    results = search_countries(query, limit=5)

    assert results
    assert results[0].code == country_code


@pytest.mark.parametrize(
    ("country_code", "expected_name"),
    [
        ("UA", "Odesa"),
        ("RU", "Orenburg"),
        ("CA", "Ottawa"),
    ],
)
def test_search_cities_suggests_popular_city_from_one_letter_inside_country(country_code: str, expected_name: str):
    results = search_cities("О", limit=8, country_code=country_code)
    names = {city.name for city in results}

    assert expected_name in names
    assert search_cities(" ", limit=5) == []


def test_search_cities_narrows_results_when_user_adds_letters():
    broad_results = search_cities("О", limit=30, country_code="UA")
    narrow_results = search_cities("Оде", limit=5, country_code="UA")

    assert len(narrow_results) < len(broad_results)
    assert narrow_results[0].name in {"Odesa", "Odessa"}


def test_warm_city_catalog_returns_city_count():
    assert warm_city_catalog() > 10000


def test_load_city_overrides_returns_searchable_local_records(tmp_path):
    path = tmp_path / "natal-city-overrides.json"
    path.write_text(
        """
        {
          "cities": [
            {
              "geoname_id": "manual-odesa-suburb",
              "name": "Таирово",
              "country_code": "UA",
              "admin1_name": "Odesa Oblast",
              "latitude": 46.3900,
              "longitude": 30.7050,
              "timezone": "Europe/Kyiv",
              "population": 10000,
              "alternatenames": ["Tairove", "Таїрове"]
            }
          ]
        }
        """,
        encoding="utf-8",
    )

    records = load_city_overrides(path)
    catalog = CityCatalog(
        cities=records,
        countries=[CountryRecord(code="UA", name="Ukraine", population=1, alternatenames=("Украина",))],
    )
    results = catalog.search("Таи", limit=5, country_code="UA")

    assert results[0].geoname_id == "manual-odesa-suburb"
    assert results[0].latitude == 46.39
    assert results[0].timezone == "Europe/Kyiv"


@pytest.mark.parametrize("path", [None, "", " ", "."])
def test_load_city_overrides_treats_empty_path_as_disabled(path):
    assert load_city_overrides(path) == []


def test_global_city_catalog_includes_env_override(monkeypatch, tmp_path):
    path = tmp_path / "natal-city-overrides.json"
    path.write_text(
        """
        {
          "cities": [
            {
              "geoname_id": "manual-test-city",
              "name": "Codexgrad",
              "country_code": "UA",
              "latitude": 46.1000,
              "longitude": 30.2000,
              "timezone": "Europe/Kyiv"
            }
          ]
        }
        """,
        encoding="utf-8",
    )
    monkeypatch.setenv("NATAL_CITY_OVERRIDES_PATH", str(path))
    city_catalog._catalog.cache_clear()

    try:
        results = search_cities("Codex", limit=5, country_code="UA")
    finally:
        monkeypatch.delenv("NATAL_CITY_OVERRIDES_PATH")
        city_catalog._catalog.cache_clear()

    assert results
    assert results[0].geoname_id == "manual-test-city"


def test_load_city_overrides_rejects_invalid_coordinates_or_timezone(tmp_path):
    path = tmp_path / "bad-city-overrides.json"
    path.write_text(
        """
        {
          "cities": [
            {
              "geoname_id": "bad-city",
              "name": "Bad City",
              "country_code": "UA",
              "latitude": 146.0,
              "longitude": 30.0,
              "timezone": "Definitely/Missing"
            }
          ]
        }
        """,
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="bad-city"):
        load_city_overrides(path)


@pytest.mark.parametrize(
    ("query", "timezone_prefix"),
    [
        ("Odesa", "Europe/"),
        ("Kyiv", "Europe/"),
        ("Moscow", "Europe/"),
        ("London", "Europe/"),
        ("New York", "America/"),
        ("Ottawa", "America/"),
        ("Orenburg", "Asia/"),
        ("Berlin", "Europe/"),
        ("Warsaw", "Europe/"),
        ("Istanbul", "Europe/"),
    ],
)
def test_search_cities_covers_release_smoke_set(query: str, timezone_prefix: str):
    results = search_cities(query, limit=5)

    assert results, query
    assert results[0].timezone.startswith(timezone_prefix)


def _timezone_city(index, latitude, longitude):
    return CityRecord(str(index), str(index), "", "", latitude, longitude, f"zone-{index}", 1)


def _exhaustive_zone(cities, latitude, longitude):
    nearest = min(
        cities,
        key=lambda city: city_catalog._distance_key(latitude, longitude, city.latitude, city.longitude),
        default=None,
    )
    return nearest.timezone if nearest is not None else None


@pytest.mark.parametrize(
    ("points", "query"),
    [
        ([], (0, 0)),
        ([(60, 4), (-1, 7), (1, 7)], (0, 7)),
        ([(60, 4), (1, 7), (-1, 7)], (0, 7)),
        ([(38, 5), (0, 0), (0, 0)], (0, 0)),
        ([(89.99, -179.99), (89.99, 179.99), (89.8, -12)], (90, -180)),
        ([(-89, -180), (-89, 0), (-89, 180)], (-90, 180)),
        ([(0, -179), (0, 170)], (0, 179.99)),
        ([(1, 2), (3, 4)], (float("nan"), 2)),
        ([(1, 2), (3, 4)], (2, float("inf"))),
        ([(float("nan"), 1), (2, 2), (2, 3)], (2, 2)),
        ([(1, 1), (2, float("nan")), (2, 3)], (2, 2)),
    ],
)
def test_nearest_timezone_preserves_metric_order_and_legacy_fallback(points, query):
    cities = [_timezone_city(index, *point) for index, point in enumerate(points)]
    assert CityCatalog(cities).nearest_timezone(*query) == _exhaustive_zone(cities, *query)


def test_nearest_timezone_matches_exhaustive_lookup_on_seeded_catalog():
    import random

    rng = random.Random(19315)
    cities = [_timezone_city(index, rng.uniform(-90, 90), rng.uniform(-180, 180)) for index in range(240)]
    catalog = CityCatalog(cities)
    for _ in range(250):
        point = rng.uniform(-90, 90), rng.uniform(-180, 180)
        assert catalog.nearest_timezone(*point) == _exhaustive_zone(cities, *point)


def test_nearest_timezone_skips_cities_outside_the_winning_latitude_band(monkeypatch):
    cities = [_timezone_city(index, index - 90, 0) for index in range(181)]
    catalog = CityCatalog(cities)
    calls = 0
    actual = city_catalog._distance_key

    def count(*args):
        nonlocal calls
        calls += 1
        return actual(*args)

    monkeypatch.setattr(city_catalog, "_distance_key", count)
    assert catalog.nearest_timezone(0.11, 0) == "zone-90"
    assert calls < 10
