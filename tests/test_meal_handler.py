import pytest
from unittest.mock import MagicMock, AsyncMock, patch
from app.handlers.meal_handler import handle_meal_log


@pytest.mark.asyncio
async def test_handle_meal_log_returns_confirmation():
    mock_db = MagicMock()
    mock_db.table.return_value.insert.return_value.execute.return_value.data = [{}]

    mock_response = MagicMock()
    mock_response.text = '{"items": ["oatmeal", "banana"], "estimated_calories": 380, "protein_g": 6}'

    mock_client = MagicMock()
    mock_client.aio.models.generate_content = AsyncMock(return_value=mock_response)

    with patch("app.handlers.meal_handler.get_client", return_value=mock_client):
        result = await handle_meal_log(
            user_id="u1",
            text="had oatmeal with banana",
            db=mock_db,
        )

    assert "Logged" in result
    assert "oatmeal" in result.lower() or "380" in result
    assert "entropy://log/meal" in result


@pytest.mark.asyncio
async def test_handle_meal_log_handles_bad_json():
    mock_db = MagicMock()
    mock_db.table.return_value.insert.return_value.execute.return_value.data = [{}]

    mock_response = MagicMock()
    mock_response.text = "not valid json at all"

    mock_client = MagicMock()
    mock_client.aio.models.generate_content = AsyncMock(return_value=mock_response)

    with patch("app.handlers.meal_handler.get_client", return_value=mock_client):
        result = await handle_meal_log(user_id="u1", text="had eggs", db=mock_db)

    assert "Logged" in result
