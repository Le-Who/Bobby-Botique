"""The displayed archive count stays consistent with successful writes and readable stats."""

import pytest

from tests.test_miniapp_reader_browser import _run_page

pytestmark = pytest.mark.browser


@pytest.mark.parametrize("scenario", ["unknown", "known", "concurrent", "superseded"])
def test_memory_usage_is_a_valid_snapshot_after_local_deletion(scenario):
    _run_page("miniapp", scenario, probe="miniapp_memory_usage_probe.cjs")
