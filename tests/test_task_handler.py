import pytest
from unittest.mock import MagicMock, AsyncMock, patch
from app.handlers.task_handler import handle_task_complete, handle_task_skip, handle_task_swap, handle_task_why


@pytest.mark.asyncio
async def test_handle_complete_returns_confirmation(sample_session, sample_daily_plan):
    mock_db = MagicMock()
    mock_http = AsyncMock()
    mock_http.patch.return_value = AsyncMock(status_code=200)

    with patch("app.handlers.task_handler.httpx.AsyncClient") as mock_client_cls:
        mock_client_cls.return_value.__aenter__.return_value = mock_http
        result = await handle_task_complete(
            user_id="test-user-123",
            session=sample_session,
            plan=sample_daily_plan,
            db=mock_db,
        )

    assert "✓" in result
    assert "Breathwork" in result


@pytest.mark.asyncio
async def test_handle_skip_returns_confirmation(sample_session, sample_daily_plan):
    mock_db = MagicMock()
    mock_http = AsyncMock()
    mock_http.patch.return_value = AsyncMock(status_code=200)

    with patch("app.handlers.task_handler.httpx.AsyncClient") as mock_client_cls:
        mock_client_cls.return_value.__aenter__.return_value = mock_http
        result = await handle_task_skip(
            user_id="test-user-123",
            session=sample_session,
            plan=sample_daily_plan,
            db=mock_db,
        )

    assert "Skipped" in result


@pytest.mark.asyncio
async def test_handle_swap_returns_alternatives(sample_session, sample_daily_plan):
    mock_db = MagicMock()
    # Make get_session return empty so save_session works
    mock_db.table.return_value.select.return_value.eq.return_value.execute.return_value.data = []
    mock_db.table.return_value.upsert.return_value.execute.return_value.data = [{}]
    result = await handle_task_swap(
        user_id="test-user-123",
        session=sample_session,
        plan=sample_daily_plan,
        db=mock_db,
    )
    assert "Box breathing" in result
    assert "1." in result


@pytest.mark.asyncio
async def test_handle_why_returns_reasoning(sample_session, sample_daily_plan):
    mock_db = MagicMock()
    result = await handle_task_why(
        user_id="test-user-123",
        session=sample_session,
        plan=sample_daily_plan,
        db=mock_db,
    )
    assert "HRV" in result or "parasympathetic" in result or "Recovery" in result
