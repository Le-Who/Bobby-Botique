from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.repos import conversations as conv_repo


@pytest.mark.parametrize(
    "text", ["a" * 70, "A" * 6 + "? end.", "a" + " " * 60 + "b", "🎨" * 60, "aaaaa!", "Привет! Далее."]
)
def test_bounded_title_seed_preserves_the_first_eligible_question(text):
    from app.repos.analytics import generate_auto_title

    assert conv_repo._snapshot_title(None, text.strip()[:61]) == generate_auto_title(
        [{"role": "user", "content": text}]
    )


def test_database_title_trimming_and_explicit_lengths_match_python():
    assert conv_repo._TITLE_WHITESPACE == "".join(chr(i) for i in range(0x110000) if chr(i).isspace())
    assert conv_repo._snapshot_title("t" * 100, None) == "t" * 100
    assert conv_repo._snapshot_title("t" * 101, None) == "t" * 97 + "..."


@pytest.mark.asyncio
async def test_export_user_conversations_is_complete_and_tenant_scoped():
    conn = AsyncMock()
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=None)
    transaction.__aexit__ = AsyncMock(return_value=False)
    conn.transaction = MagicMock(return_value=transaction)
    acquire = MagicMock()
    acquire.__aenter__ = AsyncMock(return_value=conn)
    acquire.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    pool.acquire.return_value = acquire

    rows = [
        {
            "id": 71,
            "title": "Saved",
            "messages": '[{"role":"user","content":"hello"}]',
        }
    ]
    with (
        patch.object(
            conv_repo,
            "db_manager",
            SimpleNamespace(pool=pool, is_connected=True),
        ),
        patch.object(conv_repo, "set_user_context", new_callable=AsyncMock) as set_context,
        patch.object(conv_repo, "clear_user_context", new_callable=AsyncMock),
        patch.object(conv_repo, "db_query", new_callable=AsyncMock, return_value=rows) as query,
    ):
        result = await conv_repo.export_user_conversations(42)

    assert result[0]["messages"] == [{"role": "user", "content": "hello"}]
    set_context.assert_awaited_once_with(42, False, conn=conn)
    sql = query.await_args.args[0]
    assert "conversation.user_id = $1" in sql
    assert "message.owner_user_id = conversation.user_id" in sql
    assert query.await_args.kwargs["conn"] is conn
