"""Tests for updated web_miniapp Long Read endpoints.

Covers:
- SSR reader_page() with Redis hit (renders HTML + TOC)
- SSR reader_page() with Redis miss + Telegraph cold-storage proxy
- SSR reader_page() with missing UID (error state)
- api_reader_content() backward-compat XHR path
- _fetch_telegraph_content() network layer isolation
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.mark.asyncio
async def test_reader_highlight_downloads_follow_real_fences(monkeypatch):
    import re

    from app.web import quart_app

    article = ""
    monkeypatch.setattr("app.cache.get_long_message", AsyncMock(side_effect=lambda _: article))
    client = quart_app.test_client()
    for article, needed in [
        ("Only `inline`.", False),
        ('Example <div class="code-block" data-lang="py">.', False),
        ("```py\nunclosed", False),
        ("  ```py\n  x\n  ```", False),
        ("~~~py\nx\n~~~", False),
        ("```\n```", True),
        ("# Notes\n\n```py\nx\n```", True),
    ]:
        response = await client.get("/webapp/reader?id=aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
        assert response.status_code == 200
        head, body = (await response.get_data(as_text=True)).split("</head>", 1)
        assert ('<div class="code-block" data-lang="' in body) == needed
        resources = re.findall(r'(?:href|src)="[^"]*/highlight\.js/[^"]+"', head)
        assert len(resources) == (3 if needed else 0), article
        assert 'id="hljs-theme-light"' in head and 'id="hljs-theme-dark"' in head


@pytest.mark.asyncio
async def test_reader_all_shell_controls_and_article_headings_keep_distinct_targets(monkeypatch):
    import json
    import re
    from html.parser import HTMLParser

    from app.web import quart_app

    class Elements(HTMLParser):
        def __init__(self):
            super().__init__()
            self.identified = []

        def handle_starttag(self, tag, attrs):
            anchor = dict(attrs).get("id")
            if anchor:
                self.identified.append((tag, anchor))

    markdown = "Обычный текст."
    fetch = AsyncMock(side_effect=lambda _: markdown)
    monkeypatch.setattr("app.cache.get_long_message", fetch)
    client = quart_app.test_client()

    async def read():
        response = await client.get("/webapp/reader?id=aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
        assert response.status_code == 200
        body = await response.get_data(as_text=True)
        elements = Elements()
        elements.feed(body)
        return elements.identified, body

    shell, _ = await read()
    names = [anchor for _, anchor in shell]
    assert "content" in names and "toc-fab" in names
    literal_ids = " ".join(f'id="{name}"' for name in names)
    markdown = f"# First\n\n```text\nexample\n``` {literal_ids}\n## Second"
    visible, body = await read()
    assert literal_ids in body
    assert [(tag, anchor) for tag, anchor in visible if tag not in {"h1", "h2"}] == shell

    markdown = "\n\n".join(f"## {name}" for name in [*names, *names])
    identified, body = await read()
    actual = [anchor for _, anchor in identified]
    assert len(actual) == len(set(actual))
    heading_ids = [anchor for tag, anchor in identified if tag == "h2"]
    toc = json.loads(re.search(r"const TOC_DATA\s*=\s*(.*);", body)[1])
    assert [entry["anchor"] for entry in toc] == heading_ids
    assert heading_ids[len(names) :] == [name + "~2" for name in names]
    assert ("div", "content") in identified and ("h2", "toc-fab") in identified


@pytest.mark.asyncio
async def test_fetch_telegraph_content_extracts_article():
    """_fetch_telegraph_content() extracts text from the <article> tag.

    The function uses a local ``import httpx`` inside the coroutine body,
    so we patch ``httpx.AsyncClient`` at the httpx module level.
    """

    from app.web_miniapp import _fetch_telegraph_content

    fake_html = "<html><body><article><h3>My Title</h3><p>Some content here.</p></article></body></html>"
    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock(return_value=None)
    mock_resp.text = fake_html

    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=mock_resp)

    with patch("httpx.AsyncClient") as cls_mock:
        cls_mock.return_value.__aenter__ = AsyncMock(return_value=mock_client)
        cls_mock.return_value.__aexit__ = AsyncMock(return_value=False)

        result = await _fetch_telegraph_content("https://telegra.ph/Test-01")

    assert isinstance(result, str)
    assert "My Title" in result
    assert "Some content here." in result


@pytest.mark.asyncio
async def test_fetch_telegraph_content_returns_none_on_network_error():
    """_fetch_telegraph_content() returns None on network failure, never raises."""
    import httpx

    from app.web_miniapp import _fetch_telegraph_content

    with patch("httpx.AsyncClient") as cls_mock:
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=httpx.ConnectError("refused"))
        cls_mock.return_value.__aenter__ = AsyncMock(return_value=mock_client)
        cls_mock.return_value.__aexit__ = AsyncMock(return_value=False)

        result = await _fetch_telegraph_content("https://telegra.ph/Test-01")

    assert result is None


@pytest.mark.asyncio
async def test_fetch_telegraph_content_rejects_non_telegraph_host_before_network():
    from app.web_miniapp import _fetch_telegraph_content

    with patch("httpx.AsyncClient") as cls_mock:
        result = await _fetch_telegraph_content("https://169.254.169.254/latest/meta-data")

    assert result is None
    cls_mock.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_telegraph_content_returns_none_when_no_article_tag():
    """_fetch_telegraph_content() returns None if no <article> found in page HTML."""

    from app.web_miniapp import _fetch_telegraph_content

    fake_html = "<html><body><div>No article here</div></body></html>"
    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock(return_value=None)
    mock_resp.text = fake_html

    with patch("httpx.AsyncClient") as cls_mock:
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)
        cls_mock.return_value.__aenter__ = AsyncMock(return_value=mock_client)
        cls_mock.return_value.__aexit__ = AsyncMock(return_value=False)

        result = await _fetch_telegraph_content("https://telegra.ph/Test-01")

    assert result is None


@pytest.mark.asyncio
async def test_api_reader_content_returns_markdown_on_redis_hit():
    """/api/reader/<uid> returns {\"markdown\":...} when Redis has the key."""
    from app.web_miniapp import api_reader_content

    mock_md = "# My Article\n\nContent here."
    with (
        patch("app.cache.get_long_message", AsyncMock(return_value=mock_md)),
        patch("app.cache.get_telegraph_url", AsyncMock(return_value=None)),
    ):
        from quart import Quart

        app = Quart(__name__)
        async with app.test_request_context("/api/reader/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"):
            resp = await api_reader_content("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
            if isinstance(resp, tuple):
                data = await resp[0].get_json()
            else:
                data = await resp.get_json()

    assert data["markdown"] == mock_md


@pytest.mark.asyncio
async def test_api_reader_content_returns_telegraph_url_on_redis_miss():
    """/api/reader/<uid> returns {\"telegraph_url\":...} when Redis expired."""
    from app.web_miniapp import api_reader_content

    test_url = "https://telegra.ph/Test-Page-01"
    with (
        patch("app.cache.get_long_message", AsyncMock(return_value=None)),
        patch("app.cache.get_telegraph_url", AsyncMock(return_value=test_url)),
    ):
        from quart import Quart

        app = Quart(__name__)
        async with app.test_request_context("/api/reader/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"):
            resp = await api_reader_content("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
            if isinstance(resp, tuple):
                data = await resp[0].get_json()
            else:
                data = await resp.get_json()

    assert data["telegraph_url"] == test_url


@pytest.mark.asyncio
async def test_api_reader_content_returns_404_when_nothing_found():
    """/api/reader/<uid> returns 404 when both Redis and Telegraph return nothing."""
    from app.web_miniapp import api_reader_content

    with (
        patch("app.cache.get_long_message", AsyncMock(return_value=None)),
        patch("app.cache.get_telegraph_url", AsyncMock(return_value=None)),
    ):
        from quart import Quart

        app = Quart(__name__)
        async with app.test_request_context("/api/reader/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"):
            resp = await api_reader_content("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
            assert isinstance(resp, tuple)
            _body, status = resp
            assert status == 404


@pytest.mark.asyncio
async def test_api_reader_content_rejects_invalid_uid():
    """/api/reader/<uid> returns 400 for non-UUID input (injection guard)."""
    from quart import Quart

    from app.web_miniapp import api_reader_content

    app = Quart(__name__)
    async with app.test_request_context("/api/reader/../../etc/passwd"):
        resp = await api_reader_content("../../etc/passwd")
        assert isinstance(resp, tuple)
        _body, status = resp
        assert status == 400
