import pytest
from unittest.mock import MagicMock, patch
from app.handlers.cart_handler import handle_cart_check
from app.services.context_service import UserContext


@pytest.mark.asyncio
async def test_handle_cart_check_returns_per_item_result():
    mock_db = MagicMock()
    mock_db.table.return_value.upsert.return_value.execute.return_value.data = [{}]

    ctx = UserContext(
        user_id="u1",
        protocol_name="Recovery Focus",
        energy_zone="yellow",
        primary_goals=["focus"],
        blockers=[],
    )

    with patch("app.handlers.cart_handler.anthropic.Anthropic") as mock_anthropic:
        mock_msg = MagicMock()
        mock_msg.content = [MagicMock(text='[{"item": "Eggs", "status": "approved", "note": "Great protein"}, {"item": "White bread", "status": "avoid", "note": "High glycemic today"}]')]
        mock_anthropic.return_value.messages.create.return_value = mock_msg

        result = await handle_cart_check(
            user_id="u1",
            text="eggs, white bread",
            user_ctx=ctx,
            db=mock_db,
        )

    assert "✓" in result or "Eggs" in result
    assert "✗" in result or "White bread" in result
    assert "entropy://shopping/saved" in result


@pytest.mark.asyncio
async def test_handle_cart_check_bad_json():
    mock_db = MagicMock()
    ctx = UserContext(user_id="u1", protocol_name="Recovery Focus", energy_zone="yellow", primary_goals=[])

    with patch("app.handlers.cart_handler.anthropic.Anthropic") as mock_anthropic:
        mock_msg = MagicMock()
        mock_msg.content = [MagicMock(text="not json")]
        mock_anthropic.return_value.messages.create.return_value = mock_msg

        result = await handle_cart_check(user_id="u1", text="eggs", user_ctx=ctx, db=mock_db)

    assert "Could not check" in result
