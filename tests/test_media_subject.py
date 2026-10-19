"""Media routes: a signed-in caller can't name someone else's user_id."""
import os

os.environ.setdefault("SUPABASE_URL", "https://x.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "x")

import pytest
from fastapi import HTTPException

from app.api import media_routes
from app.core import auth


def test_bearer_wins(monkeypatch):
    monkeypatch.setattr(auth, "_user_from_bearer", lambda t: "me")
    assert media_routes._subject("me", "Bearer tok") == "me"


def test_naming_someone_else_is_403(monkeypatch):
    monkeypatch.setattr(auth, "_user_from_bearer", lambda t: "me")
    with pytest.raises(HTTPException) as e:
        media_routes._subject("them", "Bearer tok")
    assert e.value.status_code == 403


def test_no_bearer_keeps_old_behaviour():
    assert media_routes._subject("someone", None) == "someone"
