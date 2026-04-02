import pytest
from unittest.mock import MagicMock, patch
from app.handlers.qa_handler import handle_qa
from app.services.context_service import UserContext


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

    with patch("app.handlers.qa_handler.anthropic.Anthropic") as mock_anthropic:
        mock_msg = MagicMock()
        mock_msg.content = [MagicMock(text="HRV lags subjective feel by 48-72h. Keep the recovery protocol.")]
        mock_anthropic.return_value.messages.create.return_value = mock_msg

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

    with patch("app.handlers.qa_handler.anthropic.Anthropic") as mock_anthropic:
        mock_msg = MagicMock()
        mock_msg.content = [MagicMock(text="Great question about energy.")]

        def capture_create(**kwargs):
            captured_messages.extend(kwargs.get("messages", []))
            return mock_msg

        mock_anthropic.return_value.messages.create.side_effect = capture_create

        await handle_qa(user_id="u1", text="how do I boost energy?", user_ctx=ctx, session=session, db=mock_db)

    # Context block should be in the last user message
    last_msg = captured_messages[-1]["content"]
    assert "Peak Performance" in last_msg
    assert "85" in last_msg
