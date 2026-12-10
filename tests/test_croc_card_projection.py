"""Exercise current and delayed image ownership in the actual administrative editor."""

import base64
from io import BytesIO

import pytest
from PIL import Image

from app.web import quart_app
from tests.test_natal_web_report import _run_browser_regression

pytestmark = pytest.mark.browser


@pytest.mark.parametrize("scenario", ["preserve", "pending", "replaced", "retry"])
async def test_one_croc_edit_preserves_unrelated_images_and_controls(scenario):
    client = quart_app.test_client()
    async with client.session_transaction() as session:
        session["authenticated"] = True
    response = await client.get("/admin_daily")

    def jpeg(color):
        buf = BytesIO()
        Image.new("RGB", (16, 10), color).save(buf, format="JPEG")
        return base64.b64encode(buf.getvalue()).decode("ascii")

    _run_browser_regression(
        {
            "html": await response.get_data(as_text=True),
            "headers": dict(response.headers),
            "pictures": {"red": jpeg("#ed193a"), "blue": jpeg("#224dce")},
            "case": scenario,
        },
        "await require('./croc_card_projection_probe.cjs')({page,payload,assert});",
    )
