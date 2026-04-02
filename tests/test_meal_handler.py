import pytest
from unittest.mock import MagicMock, patch
from app.handlers.meal_handler import handle_meal_log


@pytest.mark.asyncio
async def test_handle_meal_log_returns_confirmation():
    mock_db = MagicMock()
    mock_db.table.return_value.insert.return_value.execute.return_value.data = [{}]

    with patch("app.handlers.meal_handler.anthropic.Anthropic") as mock_anthropic:
        mock_msg = MagicMock()
        mock_msg.content = [MagicMock(text='{"items": ["oatmeal", "banana"], "estimated_calories": 380, "protein_g": 6}')]
        mock_anthropic.return_value.messages.create.return_value = mock_msg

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

    with patch("app.handlers.meal_handler.anthropic.Anthropic") as mock_anthropic:
        mock_msg = MagicMock()
        mock_msg.content = [MagicMock(text="not valid json at all")]
        mock_anthropic.return_value.messages.create.return_value = mock_msg

        result = await handle_meal_log(user_id="u1", text="had eggs", db=mock_db)

    assert "Logged" in result
