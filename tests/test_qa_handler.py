import pytest
from unittest.mock import MagicMock, AsyncMock, patch
from app.handlers.qa_handler import handle_qa
from app.services.context_service import UserContext


def _make_mock_client(reply_text: str):
    """Return a mock Gemini client whose chat.send_message returns reply_text."""
    mock_response = MagicMock()
    mock_response.text = reply_text

    mock_chat = MagicMock()
    mock_chat.send_message = AsyncMock(return_value=mock_response)

    mock_client = MagicMock()
    mock_client.aio.chats.create.return_value = mock_chat
    return mock_client, mock_chat


@pytest.mark.asyncio
async def test_handle_qa_returns_short_answer():
    ctx = UserContext(
        user_id="u1",
        protocol_name="Recovery Focus",
        energy_zone="yellow",
        recovery_score=61,
        hrv_rmssd=52,
        primary_goals=["focus"],
    )
    session = {"history": []}

    mock_db = MagicMock()
    mock_db.table.return_value.select.return_value.eq.return_value.execute.return_value.data = []
    mock_db.table.return_value.upsert.return_value.execute.return_value.data = [{}]

    mock_client, _ = _make_mock_client("HRV lags subjective feel by 48-72h. Keep the recovery protocol.")

    with patch("app.handlers.qa_handler.get_client", return_value=mock_client):
        result = await handle_qa(
            user_id="u1",
            text="why is my hrv low",
            user_ctx=ctx,
            session=session,
            db=mock_db,
        )

    assert len(result) > 0
    assert "HRV" in result or "hrv" in result.lower()


@pytest.mark.asyncio
async def test_handle_qa_includes_context_in_prompt():
    ctx = UserContext(
        user_id="u1",
        protocol_name="Peak Performance",
        energy_zone="green",
        recovery_score=85,
        primary_goals=["energy"],
    )
    session = {"history": []}
    mock_db = MagicMock()
    mock_db.table.return_value.select.return_value.eq.return_value.execute.return_value.data = []
    mock_db.table.return_value.upsert.return_value.execute.return_value.data = [{}]

    captured_messages = []
    mock_response = MagicMock()
    mock_response.text = "Great question about energy."

    mock_chat = MagicMock()

    async def capture_send(message):
        captured_messages.append(message)
        return mock_response

    mock_chat.send_message = capture_send
    mock_client = MagicMock()
    mock_client.aio.chats.create.return_value = mock_chat

    with patch("app.handlers.qa_handler.get_client", return_value=mock_client):
        await handle_qa(user_id="u1", text="how do I boost energy?", user_ctx=ctx, session=session, db=mock_db)

    # The user_message sent to chat should include protocol name and recovery score
    all_text = " ".join(captured_messages)
    assert "Peak Performance" in all_text
    assert "85" in all_text
