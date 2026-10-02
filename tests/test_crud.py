import pytest
from unittest.mock import MagicMock
from app.crud.activations import get_activation, save_activation, deactivate_user
from app.crud.sessions import get_session, save_session


def make_supabase(return_data):
    """A Supabase double that survives a query builder growing a link.

    The old version stubbed exactly `.select().eq().execute()`. `get_active_session`
    chains `.select().eq().eq().gt().order().limit().execute()`, so the extra
    links returned a bare MagicMock whose `.data` was a truthy Mock rather than
    the empty list the test passed in — and "returns None when missing" asserted
    against a Mock that could never be None.

    Every builder method now returns the same object and only `execute()` is
    terminal, so the double does not care what order or how many filters a query
    uses.
    """
    builder = MagicMock()
    for link in ("select", "insert", "upsert", "update", "delete",
                 "eq", "neq", "gt", "gte", "lt", "lte", "is_", "in_",
                 "order", "limit", "single", "maybe_single", "not_"):
        getattr(builder, link).return_value = builder
    builder.execute.return_value.data = return_data

    mock = MagicMock()
    mock.table.return_value = builder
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
    # chat_id matters: save_session resolves the active session and reads its
    # chat_id, falling back to creating one. The old test double returned a Mock
    # for any key, so a row without chat_id still "worked" — this row is the
    # shape the real query returns.
    db = make_supabase([{"user_id": "user-1", "chat_id": "chat-abc"}])
    context = {"type": "task_reminder", "task_id": "breathwork_10"}
    result = save_session("user-1", last_context=context, db=db)
    assert result is not None
