import pytest
from unittest.mock import MagicMock, patch
import app.services.twilio_client as tc  # ensure module is in sys.modules before patching


def test_send_message_calls_twilio(monkeypatch):
    mock_client = MagicMock()
    mock_client.conversations.v1.conversations.return_value.messages.create.return_value.sid = "IMxxx"

    tc._twilio_client = None
    with patch("app.services.twilio_client.Client", return_value=mock_client):
        client = tc.TwilioClient()
        result = client.send_message("CHxxx", "Hello!")

    mock_client.conversations.v1.conversations.assert_called_with("CHxxx")
    assert result is True


def test_create_conversation_returns_sid(monkeypatch):
    mock_client = MagicMock()
    mock_conv = MagicMock()
    mock_conv.sid = "CHnewxxx"
    mock_client.conversations.v1.conversations.create.return_value = mock_conv

    mock_participant = MagicMock()
    mock_participant.sid = "MBxxx"
    mock_client.conversations.v1.conversations.return_value.participants.create.return_value = mock_participant

    tc._twilio_client = None
    with patch("app.services.twilio_client.Client", return_value=mock_client):
        client = tc.TwilioClient()
        sid = client.create_conversation_for_user("+15555550100", "test-user-123")

    assert sid == "CHnewxxx"
