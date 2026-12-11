"""Only the actual pytest integration marker means database opt-in."""

import pytest

from tests.integration import conftest as fixtures

pytest_plugins = ("pytester",)


@pytest.mark.parametrize("enabled", [False, True])
def test_database_skip_respects_markers_not_names(pytester, monkeypatch, enabled):
    pytester.makeini(
        "[pytest]\nasyncio_default_fixture_loop_scope = function\nmarkers = integration: requires database opt-in"
    )
    items = pytester.getitems(
        """
        import pytest

        @pytest.mark.parametrize("value", [0, 1], ids=["integration", "plain"])
        def test_offline(value):
            pass

        @pytest.mark.integration
        class TestContracts:
            def test_plain_name(self):
                pass
        """
    )
    monkeypatch.setattr(fixtures, "TEST_DATABASE_URL", "synthetic-opt-in" if enabled else None)
    fixtures.pytest_collection_modifyitems(None, items)
    assert [(item.name, item.get_closest_marker("skip") is not None) for item in items] == [
        ("test_offline[integration]", False),
        ("test_offline[plain]", False),
        ("test_plain_name", not enabled),
    ]
