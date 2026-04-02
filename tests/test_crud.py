import pytest
from unittest.mock import MagicMock
from app.crud.activations import get_activation, save_activation, deactivate_user
from app.crud.sessions import get_session, save_session


def make_supabase(return_data):
    mock = MagicMock()
    mock.table.return_value.select.return_value.eq.return_value.execute.return_value.data = return_data
    mock.table.return_value.upsert.return_value.execute.return_value.data = return_data
    mock.table.return_value.update.return_value.eq.return_value.execute.return_value.data = return_data
    return mock


def test_get_activation_returns_none_when_missing():
    db = make_supabase([])
    result = get_activation("user-1", db)
    assert result is None


def test_get_activation_returns_record():
    record = {"user_id": "user-1", "twilio_identity": "+15555550100",
              "conversation_sid": "CHxxx", "active": True}
    db = make_supabase([record])
    result = get_activation("user-1", db)
    assert result == record


def test_save_activation_upserts():
    db = make_supabase([{"user_id": "user-1"}])
    result = save_activation("user-1", "+15555550100", "CHxxx", db)
    db.table.assert_called_with("imessage_activations")
    assert result is not None


def test_get_session_returns_none_when_missing():
    db = make_supabase([])
    result = get_session("user-1", db)
    assert result is None


def test_save_session_upserts():
    db = make_supabase([{"user_id": "user-1"}])
    context = {"type": "task_reminder", "task_id": "breathwork_10"}
    result = save_session("user-1", last_context=context, db=db)
    assert result is not None
