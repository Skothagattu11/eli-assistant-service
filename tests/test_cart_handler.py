import pytest
from unittest.mock import MagicMock, AsyncMock, patch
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

    mock_response = MagicMock()
    mock_response.text = '[{"item": "Eggs", "status": "approved", "note": "Great protein"}, {"item": "White bread", "status": "avoid", "note": "High glycemic today"}]'

    mock_client = MagicMock()
    mock_client.aio.models.generate_content = AsyncMock(return_value=mock_response)

    with patch("app.handlers.cart_handler.get_client", return_value=mock_client):
        result = await handle_cart_check(
            user_id="u1",
            text="eggs, white bread",
            user_ctx=ctx,
            db=mock_db,
        )

    assert "Eggs" in result or "✓" in result
    assert "White bread" in result or "✗" in result
    assert "entropy://shopping/saved" in result


@pytest.mark.asyncio
async def test_handle_cart_check_bad_json():
    mock_db = MagicMock()
    ctx = UserContext(user_id="u1", protocol_name="Recovery Focus", energy_zone="yellow", primary_goals=[])

    mock_response = MagicMock()
    mock_response.text = "not json"

    mock_client = MagicMock()
    mock_client.aio.models.generate_content = AsyncMock(return_value=mock_response)

    with patch("app.handlers.cart_handler.get_client", return_value=mock_client):
        result = await handle_cart_check(user_id="u1", text="eggs", user_ctx=ctx, db=mock_db)

    assert "Could not check" in result
