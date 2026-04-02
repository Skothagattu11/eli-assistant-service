# hos-messaging-service Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a FastAPI messaging service that delivers daily protocol reminders via Twilio SMS (→ AMB later), handles user replies (Done/Skip/Swap/Why/meal log/cart check/Q&A), and relays messages to experts via SendBlue.

**Architecture:** Twilio Conversations API handles send/receive. An APScheduler cron reads `daily_plans` from hos-personalization-api and fires task reminders at scheduled times. An intent router (regex → Haiku → Sonnet) routes replies to the correct handler. All state writes go back to Supabase via the personalization API or directly.

**Tech Stack:** FastAPI, Twilio Python SDK, APScheduler, httpx (async), supabase-py, anthropic, pydantic-settings, pytest + pytest-asyncio

---

## File Map

```
hos-messaging-service/
├── app/
│   ├── main.py                      # FastAPI app, lifespan, router mounting
│   ├── api/
│   │   ├── __init__.py
│   │   ├── activation_routes.py     # POST /activate (registers user phone)
│   │   ├── twilio_webhook.py        # POST /webhooks/twilio/inbound
│   │   └── sendblue_webhook.py      # POST /webhooks/sendblue/inbound
│   ├── services/
│   │   ├── __init__.py
│   │   ├── intent_router.py         # Regex → Haiku → intent classification
│   │   ├── reminder_scheduler.py    # APScheduler cron, reads daily_plans
│   │   ├── expert_relay_service.py  # SendBlue forwarding logic
│   │   ├── twilio_client.py         # Twilio Conversations send wrapper
│   │   ├── sendblue_client.py       # SendBlue API send wrapper
│   │   └── context_service.py       # Fetches UserProfile + DailyPlan + Metrics
│   ├── handlers/
│   │   ├── __init__.py
│   │   ├── task_handler.py          # done/skip/swap/why
│   │   ├── meal_handler.py          # meal text → Haiku parse → Supabase
│   │   ├── cart_handler.py          # item list → Sonnet alignment check
│   │   └── qa_handler.py            # open question → Sonnet with health context
│   ├── crud/
│   │   ├── __init__.py
│   │   ├── activations.py           # imessage_activations CRUD
│   │   └── sessions.py              # imessage_sessions CRUD
│   └── core/
│       ├── __init__.py
│       ├── config.py                # pydantic-settings Settings
│       └── database.py              # Supabase client singleton
├── tests/
│   ├── conftest.py                  # fixtures: mock settings, mock supabase, mock twilio
│   ├── test_intent_router.py
│   ├── test_task_handler.py
│   ├── test_meal_handler.py
│   ├── test_cart_handler.py
│   ├── test_qa_handler.py
│   └── test_twilio_webhook.py
├── migrations/
│   └── 001_messaging_tables.sql     # imessage_activations, imessage_sessions, expert_relay_sessions, meal_logs, shopping_lists
├── requirements.txt
├── .env.example
├── render.yaml
└── CLAUDE.md
```

---

### Task 1: Project scaffold — requirements, config, database, main

**Files:**
- Create: `hos-messaging-service/requirements.txt`
- Create: `hos-messaging-service/.env.example`
- Create: `hos-messaging-service/app/core/config.py`
- Create: `hos-messaging-service/app/core/database.py`
- Create: `hos-messaging-service/app/main.py`
- Create: `hos-messaging-service/app/__init__.py`, `app/api/__init__.py`, `app/services/__init__.py`, `app/handlers/__init__.py`, `app/crud/__init__.py`, `app/core/__init__.py`
- Create: `hos-messaging-service/tests/conftest.py`

- [ ] **Step 1: Create requirements.txt**

```
fastapi==0.115.0
uvicorn[standard]==0.32.0
pydantic-settings==2.6.0
supabase==2.10.0
twilio==9.3.7
anthropic==0.40.0
httpx==0.27.0
apscheduler==3.10.4
structlog==24.4.0
python-dotenv==1.0.1
pytest==8.3.0
pytest-asyncio==0.24.0
respx==0.21.1
```

- [ ] **Step 2: Create .env.example**

```bash
# Twilio
TWILIO_ACCOUNT_SID=ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
TWILIO_AUTH_TOKEN=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
TWILIO_CONVERSATIONS_SERVICE_SID=ISxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
TWILIO_MESSAGING_SERVICE_SID=MGxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
TWILIO_FROM_NUMBER=+1xxxxxxxxxx

# SendBlue
SENDBLUE_API_KEY=xxxxxxxx
SENDBLUE_API_SECRET=xxxxxxxx

# Internal services
PERSONALIZATION_API_URL=http://localhost:8002

# Supabase
SUPABASE_URL=https://xxx.supabase.co
SUPABASE_KEY=eyJ...

# Claude
ANTHROPIC_API_KEY=sk-ant-...

# Feature flags
EXPERT_RELAY_ENABLED=true
IMAGE_RELAY_ENABLED=false
```

- [ ] **Step 3: Create app/core/config.py**

```python
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    TWILIO_ACCOUNT_SID: str = ""
    TWILIO_AUTH_TOKEN: str = ""
    TWILIO_CONVERSATIONS_SERVICE_SID: str = ""
    TWILIO_MESSAGING_SERVICE_SID: str = ""
    TWILIO_FROM_NUMBER: str = ""

    SENDBLUE_API_KEY: str = ""
    SENDBLUE_API_SECRET: str = ""

    PERSONALIZATION_API_URL: str = "http://localhost:8002"

    SUPABASE_URL: str = ""
    SUPABASE_KEY: str = ""

    ANTHROPIC_API_KEY: str = ""

    EXPERT_RELAY_ENABLED: bool = True
    IMAGE_RELAY_ENABLED: bool = False

    PORT: int = 8004

    class Config:
        env_file = ".env"
        extra = "ignore"


settings = Settings()
```

- [ ] **Step 4: Create app/core/database.py**

```python
from supabase import create_client, Client
from app.core.config import settings

_client: Client | None = None


def get_supabase() -> Client:
    global _client
    if _client is None:
        _client = create_client(settings.SUPABASE_URL, settings.SUPABASE_KEY)
    return _client
```

- [ ] **Step 5: Create all __init__.py files**

```bash
touch hos-messaging-service/app/__init__.py
touch hos-messaging-service/app/api/__init__.py
touch hos-messaging-service/app/services/__init__.py
touch hos-messaging-service/app/handlers/__init__.py
touch hos-messaging-service/app/crud/__init__.py
touch hos-messaging-service/app/core/__init__.py
```

- [ ] **Step 6: Create app/main.py**

```python
from contextlib import asynccontextmanager
import structlog
from fastapi import FastAPI

from app.api.activation_routes import router as activation_router
from app.api.twilio_webhook import router as twilio_router
from app.api.sendblue_webhook import router as sendblue_router
from app.services.reminder_scheduler import start_scheduler, stop_scheduler

logger = structlog.get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting reminder scheduler")
    start_scheduler()
    yield
    logger.info("Stopping reminder scheduler")
    stop_scheduler()


app = FastAPI(title="HolisticOS Messaging Service", version="1.0.0", lifespan=lifespan)

app.include_router(activation_router)
app.include_router(twilio_router)
app.include_router(sendblue_router)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "hos-messaging-service"}
```

- [ ] **Step 7: Create tests/conftest.py**

```python
import pytest
from unittest.mock import MagicMock, AsyncMock


@pytest.fixture
def mock_supabase(monkeypatch):
    mock = MagicMock()
    mock.table.return_value.select.return_value.eq.return_value.execute.return_value.data = []
    mock.table.return_value.upsert.return_value.execute.return_value.data = [{}]
    mock.table.return_value.update.return_value.eq.return_value.execute.return_value.data = [{}]
    monkeypatch.setattr("app.core.database.get_supabase", lambda: mock)
    return mock


@pytest.fixture
def mock_twilio(monkeypatch):
    mock = MagicMock()
    mock.send_message = AsyncMock(return_value=True)
    monkeypatch.setattr("app.services.twilio_client.TwilioClient.send_message", mock.send_message)
    return mock


@pytest.fixture
def sample_daily_plan():
    return {
        "user_id": "test-user-123",
        "date": "2026-04-02",
        "protocol_name": "Recovery Focus",
        "energy_zone": "yellow",
        "tasks": [
            {
                "task_id": "breathwork_10",
                "name": "Breathwork",
                "category": "mindset",
                "scheduled_time": "07:30",
                "scheduled_time_minutes": 450,
                "duration_minutes": 10,
                "end_time": "07:40",
                "energy_level_needed": "low",
                "reasoning": "HRV down 12% — parasympathetic reset before meetings",
                "health_tag": "optimal",
                "health_reason": "Recovery at 61%, nervous system needs reset",
                "placement_score": 0.9,
                "is_coach_task": False,
                "is_learned_task": False,
                "is_sc_workout": False,
                "alternatives": [
                    {"task_id": "box_breathing_8", "name": "Box breathing", "duration_minutes": 8,
                     "intensity": "LOW", "ideal_time": "MORNING", "category_key": "mindset",
                     "category_name": "Mindset", "match_score": 0.9, "description": "Structured breathing"},
                    {"task_id": "cold_shower_3", "name": "Cold shower", "duration_minutes": 3,
                     "intensity": "LOW", "ideal_time": "MORNING", "category_key": "recovery",
                     "category_name": "Recovery", "match_score": 0.8, "description": "Cold exposure"},
                ],
            }
        ],
        "confidence_score": 0.85,
        "reasoning": "Low HRV, recovery focus day",
        "total_duration_minutes": 10,
        "gaps_analysis": [],
        "calendar_context": "Heavy meeting day",
    }


@pytest.fixture
def sample_session():
    return {
        "user_id": "test-user-123",
        "last_context": {
            "type": "task_reminder",
            "task_id": "breathwork_10",
            "task_name": "Breathwork",
            "scheduled_time": "07:30",
            "duration_minutes": 10,
        },
        "history": [],
        "pending_relay": False,
        "pending_message": None,
    }
```

- [ ] **Step 8: Install dependencies and verify import**

```bash
cd hos-messaging-service
python -m venv venv-messaging
source venv-messaging/bin/activate   # Windows: venv-messaging\Scripts\activate
pip install -r requirements.txt
python -c "from app.main import app; print('OK')"
```

Expected: `OK`

- [ ] **Step 9: Commit**

```bash
git add .
git commit -m "feat: scaffold hos-messaging-service — config, db, main"
```

---

### Task 2: Supabase CRUD — activations and sessions

**Files:**
- Create: `app/crud/activations.py`
- Create: `app/crud/sessions.py`
- Create: `tests/test_crud.py`

- [ ] **Step 1: Write failing tests for activations CRUD**

```python
# tests/test_crud.py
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
```

- [ ] **Step 2: Run tests — expect FAIL**

```bash
pytest tests/test_crud.py -v
```

Expected: `ModuleNotFoundError: No module named 'app.crud.activations'`

- [ ] **Step 3: Create app/crud/activations.py**

```python
from datetime import datetime, timezone
from typing import Optional
from supabase import Client


def get_activation(user_id: str, db: Client) -> Optional[dict]:
    result = (
        db.table("imessage_activations")
        .select("*")
        .eq("user_id", user_id)
        .execute()
    )
    return result.data[0] if result.data else None


def get_activation_by_conversation(conversation_sid: str, db: Client) -> Optional[dict]:
    result = (
        db.table("imessage_activations")
        .select("*")
        .eq("conversation_sid", conversation_sid)
        .execute()
    )
    return result.data[0] if result.data else None


def get_active_activations(db: Client) -> list[dict]:
    result = (
        db.table("imessage_activations")
        .select("user_id, conversation_sid, twilio_identity")
        .eq("active", True)
        .execute()
    )
    return result.data or []


def save_activation(
    user_id: str,
    phone_number: str,
    conversation_sid: str,
    db: Client,
) -> Optional[dict]:
    now = datetime.now(timezone.utc).isoformat()
    record = {
        "user_id": user_id,
        "twilio_identity": phone_number,
        "phone_number": phone_number,
        "conversation_sid": conversation_sid,
        "active": True,
        "activated_at": now,
        "updated_at": now,
    }
    result = db.table("imessage_activations").upsert(record).execute()
    return result.data[0] if result.data else None


def deactivate_user(user_id: str, db: Client) -> None:
    db.table("imessage_activations").update({"active": False}).eq("user_id", user_id).execute()


def update_last_reminder_sent(user_id: str, db: Client) -> None:
    now = datetime.now(timezone.utc).isoformat()
    db.table("imessage_activations").update({"last_reminder_sent_at": now}).eq("user_id", user_id).execute()
```

- [ ] **Step 4: Create app/crud/sessions.py**

```python
from datetime import datetime, timezone
from typing import Optional
from supabase import Client


def get_session(user_id: str, db: Client) -> Optional[dict]:
    result = (
        db.table("imessage_sessions")
        .select("*")
        .eq("user_id", user_id)
        .execute()
    )
    return result.data[0] if result.data else None


def save_session(
    user_id: str,
    db: Client,
    last_context: Optional[dict] = None,
    history: Optional[list] = None,
    pending_relay: bool = False,
    pending_message: Optional[str] = None,
) -> Optional[dict]:
    now = datetime.now(timezone.utc).isoformat()

    existing = get_session(user_id, db)
    current_history = existing.get("history", []) if existing else []
    current_context = existing.get("last_context") if existing else None

    record = {
        "user_id": user_id,
        "last_context": last_context if last_context is not None else current_context,
        "history": history if history is not None else current_history,
        "pending_relay": pending_relay,
        "pending_message": pending_message,
        "updated_at": now,
    }
    result = db.table("imessage_sessions").upsert(record).execute()
    return result.data[0] if result.data else None


def append_to_history(user_id: str, role: str, content: str, db: Client) -> None:
    existing = get_session(user_id, db)
    history = existing.get("history", []) if existing else []
    history.append({"role": role, "content": content})
    # Keep last 5 exchanges (10 messages)
    if len(history) > 10:
        history = history[-10:]
    save_session(user_id, db=db, history=history)


def clear_pending_relay(user_id: str, db: Client) -> None:
    save_session(user_id, db=db, pending_relay=False, pending_message=None)
```

- [ ] **Step 5: Run tests — expect PASS**

```bash
pytest tests/test_crud.py -v
```

Expected: `5 passed`

- [ ] **Step 6: Commit**

```bash
git add app/crud/ tests/test_crud.py
git commit -m "feat: add imessage_activations and sessions CRUD"
```

---

### Task 3: Twilio client — create conversation + send message

**Files:**
- Create: `app/services/twilio_client.py`
- Create: `tests/test_twilio_client.py`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_twilio_client.py
import pytest
from unittest.mock import MagicMock, patch


def test_send_message_calls_twilio(monkeypatch):
    mock_client = MagicMock()
    mock_client.conversations.v1.conversations.return_value.messages.create.return_value.sid = "IMxxx"
    
    with patch("app.services.twilio_client.Client", return_value=mock_client):
        from app.services.twilio_client import TwilioClient
        client = TwilioClient()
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

    with patch("app.services.twilio_client.Client", return_value=mock_client):
        from app.services.twilio_client import TwilioClient
        client = TwilioClient()
        sid = client.create_conversation_for_user("+15555550100", "test-user-123")
    
    assert sid == "CHnewxxx"
```

- [ ] **Step 2: Run tests — expect FAIL**

```bash
pytest tests/test_twilio_client.py -v
```

- [ ] **Step 3: Create app/services/twilio_client.py**

```python
import structlog
from twilio.rest import Client
from app.core.config import settings

logger = structlog.get_logger(__name__)


class TwilioClient:
    def __init__(self):
        self._client = Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
        self._service_sid = settings.TWILIO_CONVERSATIONS_SERVICE_SID
        self._messaging_service_sid = settings.TWILIO_MESSAGING_SERVICE_SID

    def create_conversation_for_user(self, phone_number: str, user_id: str) -> str:
        """Create a Twilio Conversation and add user's phone as SMS participant.
        Returns conversation_sid."""
        conversation = self._client.conversations.v1.conversations.create(
            friendly_name=f"user-{user_id}",
            messaging_service_sid=self._messaging_service_sid,
        )
        self._client.conversations.v1.conversations(conversation.sid).participants.create(
            messaging_binding_address=phone_number,
            messaging_binding_proxy_address=settings.TWILIO_FROM_NUMBER,
        )
        logger.info("Created conversation", user_id=user_id, conversation_sid=conversation.sid)
        return conversation.sid

    def send_message(self, conversation_sid: str, body: str) -> bool:
        """Send a text message to a conversation. Returns True on success."""
        try:
            self._client.conversations.v1.conversations(conversation_sid).messages.create(
                author="system",
                body=body,
            )
            return True
        except Exception as e:
            logger.error("Twilio send failed", conversation_sid=conversation_sid, error=str(e))
            return False


# Module-level singleton — lazy init so tests can mock before first use
_twilio_client: TwilioClient | None = None


def get_twilio_client() -> TwilioClient:
    global _twilio_client
    if _twilio_client is None:
        _twilio_client = TwilioClient()
    return _twilio_client
```

- [ ] **Step 4: Run tests — expect PASS**

```bash
pytest tests/test_twilio_client.py -v
```

- [ ] **Step 5: Commit**

```bash
git add app/services/twilio_client.py tests/test_twilio_client.py
git commit -m "feat: add Twilio Conversations client"
```

---

### Task 4: Activation endpoint — register user phone + create conversation

**Files:**
- Create: `app/api/activation_routes.py`
- Create: `tests/test_activation_routes.py`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_activation_routes.py
import pytest
from fastapi.testclient import TestClient
from unittest.mock import MagicMock, patch


def make_app():
    from app.api.activation_routes import router
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(router)
    return app


def test_activate_creates_conversation_and_saves(monkeypatch):
    mock_db = MagicMock()
    mock_db.table.return_value.select.return_value.eq.return_value.execute.return_value.data = []
    mock_db.table.return_value.upsert.return_value.execute.return_value.data = [{"user_id": "u1"}]

    mock_twilio = MagicMock()
    mock_twilio.create_conversation_for_user.return_value = "CHnew"
    mock_twilio.send_message.return_value = True

    with patch("app.api.activation_routes.get_supabase", return_value=mock_db), \
         patch("app.api.activation_routes.get_twilio_client", return_value=mock_twilio):
        client = TestClient(make_app())
        resp = client.post("/activate", json={"user_id": "u1", "phone_number": "+15555550100"})

    assert resp.status_code == 200
    assert resp.json()["activated"] is True


def test_activate_skips_if_already_active(monkeypatch):
    mock_db = MagicMock()
    existing = {"user_id": "u1", "conversation_sid": "CHexisting", "active": True}
    mock_db.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [existing]

    mock_twilio = MagicMock()

    with patch("app.api.activation_routes.get_supabase", return_value=mock_db), \
         patch("app.api.activation_routes.get_twilio_client", return_value=mock_twilio):
        client = TestClient(make_app())
        resp = client.post("/activate", json={"user_id": "u1", "phone_number": "+15555550100"})

    assert resp.status_code == 200
    mock_twilio.create_conversation_for_user.assert_not_called()
```

- [ ] **Step 2: Run tests — expect FAIL**

```bash
pytest tests/test_activation_routes.py -v
```

- [ ] **Step 3: Create app/api/activation_routes.py**

```python
import structlog
from fastapi import APIRouter
from pydantic import BaseModel

from app.core.database import get_supabase
from app.crud.activations import get_activation, save_activation
from app.services.twilio_client import get_twilio_client

logger = structlog.get_logger(__name__)
router = APIRouter()


class ActivateRequest(BaseModel):
    user_id: str
    phone_number: str  # E.164 format: +15555550100


@router.post("/activate")
async def activate_messaging(req: ActivateRequest):
    """Register a user's phone number and create their Twilio Conversation.
    Called by the Flutter app when user taps 'Enable SMS reminders'."""
    db = get_supabase()
    existing = get_activation(req.user_id, db)

    if existing and existing.get("active"):
        logger.info("User already activated", user_id=req.user_id)
        return {"activated": True, "already_existed": True}

    twilio = get_twilio_client()
    conversation_sid = twilio.create_conversation_for_user(req.phone_number, req.user_id)
    save_activation(req.user_id, req.phone_number, conversation_sid, db)

    # Send welcome message
    twilio.send_message(
        conversation_sid,
        f"HolisticOS reminders activated. You'll get your daily protocol each morning and task reminders throughout the day.\n\nReply STOP any time to unsubscribe.",
    )

    logger.info("Activated messaging for user", user_id=req.user_id, conversation_sid=conversation_sid)
    return {"activated": True, "already_existed": False}


@router.delete("/activate/{user_id}")
async def deactivate_messaging(user_id: str):
    """Deactivate messaging for a user (called on STOP or from app settings)."""
    db = get_supabase()
    from app.crud.activations import deactivate_user
    deactivate_user(user_id, db)
    return {"deactivated": True}
```

- [ ] **Step 4: Run tests — expect PASS**

```bash
pytest tests/test_activation_routes.py -v
```

- [ ] **Step 5: Commit**

```bash
git add app/api/activation_routes.py tests/test_activation_routes.py
git commit -m "feat: add activation endpoint — register phone + create Twilio conversation"
```

---

### Task 5: Context service — fetch user data from personalization API

**Files:**
- Create: `app/services/context_service.py`
- Create: `tests/test_context_service.py`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_context_service.py
import pytest
import httpx
import respx
from app.services.context_service import ContextService, UserContext


@pytest.mark.asyncio
@respx.mock
async def test_fetch_user_context_builds_object(monkeypatch):
    monkeypatch.setenv("PERSONALIZATION_API_URL", "http://localhost:8002")

    profile_data = {
        "user_id": "u1",
        "timezone": "America/New_York",
        "onboarding_data": {
            "wake_time": "06:45",
            "sleep_time": "23:00",
            "primary_goals": ["focus"],
            "blockers": ["calendar_explodes"],
            "meeting_load": "6+h",
        },
    }
    plan_data = {
        "user_id": "u1",
        "date": "2026-04-02",
        "protocol_name": "Recovery Focus",
        "energy_zone": "yellow",
        "tasks": [],
        "confidence_score": 0.85,
        "reasoning": "Low HRV",
        "total_duration_minutes": 0,
        "gaps_analysis": [],
        "calendar_context": "Heavy meetings",
    }
    metrics_data = {
        "user_id": "u1",
        "metrics": [{"recovery_score": 61, "hrv_rmssd": 52, "sleep_duration_hours": 6.8, "date": "2026-04-02"}],
    }

    respx.get("http://localhost:8002/api/v1/users/u1/profile").mock(
        return_value=httpx.Response(200, json=profile_data)
    )
    respx.get("http://localhost:8002/api/v1/personalization/daily-plan/u1/2026-04-02").mock(
        return_value=httpx.Response(200, json=plan_data)
    )
    respx.get("http://localhost:8002/api/v1/health/metrics").mock(
        return_value=httpx.Response(200, json=metrics_data)
    )

    svc = ContextService()
    ctx = await svc.fetch("u1", "2026-04-02")

    assert ctx.user_id == "u1"
    assert ctx.protocol_name == "Recovery Focus"
    assert ctx.recovery_score == 61
    assert ctx.wake_time == "06:45"
```

- [ ] **Step 2: Run test — expect FAIL**

```bash
pytest tests/test_context_service.py -v
```

- [ ] **Step 3: Create app/services/context_service.py**

```python
from dataclasses import dataclass, field
from datetime import date
from typing import Optional
import httpx
import structlog

from app.core.config import settings

logger = structlog.get_logger(__name__)


@dataclass
class UserContext:
    user_id: str
    # Profile
    timezone: str = "America/New_York"
    wake_time: str = "07:00"
    sleep_time: str = "23:00"
    primary_goals: list = field(default_factory=list)
    blockers: list = field(default_factory=list)
    meeting_load: str = "2-4h"
    # Plan
    protocol_name: str = ""
    energy_zone: str = "green"
    tasks: list = field(default_factory=list)
    plan_reasoning: str = ""
    calendar_context: str = ""
    todays_brief: str = ""
    # Metrics
    recovery_score: Optional[float] = None
    hrv_rmssd: Optional[float] = None
    hrv_vs_baseline_pct: Optional[float] = None
    sleep_duration_hours: Optional[float] = None
    daily_strain: Optional[float] = None
    recovery_trend: Optional[str] = None
    # Check-in
    tasks_completed: int = 0
    tasks_total: int = 0


class ContextService:
    async def fetch(self, user_id: str, for_date: str) -> UserContext:
        ctx = UserContext(user_id=user_id)
        base = settings.PERSONALIZATION_API_URL

        async with httpx.AsyncClient(timeout=10.0) as client:
            # Profile
            try:
                r = await client.get(f"{base}/api/v1/users/{user_id}/profile")
                if r.status_code == 200:
                    p = r.json()
                    od = p.get("onboarding_data", {})
                    ctx.timezone = p.get("timezone") or "America/New_York"
                    ctx.wake_time = od.get("wake_time", "07:00")
                    ctx.sleep_time = od.get("sleep_time", "23:00")
                    ctx.primary_goals = od.get("primary_goals", [])
                    ctx.blockers = od.get("blockers", [])
                    ctx.meeting_load = od.get("meeting_load", "2-4h")
            except Exception as e:
                logger.warning("Profile fetch failed", user_id=user_id, error=str(e))

            # Daily plan
            try:
                r = await client.get(f"{base}/api/v1/personalization/daily-plan/{user_id}/{for_date}")
                if r.status_code == 200:
                    plan = r.json()
                    ctx.protocol_name = plan.get("protocol_name", "")
                    ctx.energy_zone = plan.get("energy_zone", "green")
                    ctx.tasks = plan.get("tasks", [])
                    ctx.plan_reasoning = plan.get("reasoning", "")
                    ctx.calendar_context = plan.get("calendar_context", "")
                    insights = plan.get("insights") or {}
                    ctx.todays_brief = insights.get("todays_brief", "")
                    ctx.tasks_total = len(ctx.tasks)
            except Exception as e:
                logger.warning("Daily plan fetch failed", user_id=user_id, error=str(e))

            # Health metrics
            try:
                r = await client.get(f"{base}/api/v1/health/metrics", params={"user_id": user_id, "days": 1})
                if r.status_code == 200:
                    data = r.json()
                    metrics = data.get("metrics", [])
                    if metrics:
                        m = metrics[0]
                        ctx.recovery_score = m.get("recovery_score")
                        ctx.hrv_rmssd = m.get("hrv_rmssd")
                        ctx.hrv_vs_baseline_pct = m.get("hrv_vs_baseline_pct")
                        ctx.sleep_duration_hours = m.get("sleep_duration_hours")
                        ctx.daily_strain = m.get("daily_strain")
                        ctx.recovery_trend = m.get("recovery_trend")
            except Exception as e:
                logger.warning("Metrics fetch failed", user_id=user_id, error=str(e))

        return ctx
```

- [ ] **Step 4: Run tests — expect PASS**

```bash
pytest tests/test_context_service.py -v
```

- [ ] **Step 5: Commit**

```bash
git add app/services/context_service.py tests/test_context_service.py
git commit -m "feat: add context service — fetches profile, plan, metrics from personalization API"
```

---

### Task 6: Intent router

**Files:**
- Create: `app/services/intent_router.py`
- Create: `tests/test_intent_router.py`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_intent_router.py
import pytest
from app.services.intent_router import IntentRouter, Intent


@pytest.fixture
def router():
    return IntentRouter()


def test_done_variants(router):
    for text in ["done", "Done", "DONE", "finished", "completed", "✓", "👍"]:
        assert router.classify_regex(text, {}) == Intent.TASK_COMPLETE, f"Failed for: {text}"


def test_skip_variants(router):
    for text in ["skip", "Skip", "not today", "pass", "nope"]:
        assert router.classify_regex(text, {}) == Intent.TASK_SKIP


def test_swap_variants(router):
    for text in ["swap", "alternative", "different one", "another"]:
        assert router.classify_regex(text, {}) == Intent.TASK_SWAP


def test_why_variants(router):
    for text in ["why", "Why", "reason", "explain"]:
        assert router.classify_regex(text, {}) == Intent.TASK_WHY


def test_meal_variants(router):
    for text in ["had oatmeal", "just ate eggs", "eating salad", "breakfast was yogurt"]:
        assert router.classify_regex(text, {}) == Intent.MEAL_LOG


def test_relay_yes_when_pending(router):
    session = {"pending_relay": True}
    for text in ["yes", "yeah", "yep", "sure", "ok"]:
        assert router.classify_regex(text, session) == Intent.RELAY_CONFIRM


def test_relay_no_when_pending(router):
    session = {"pending_relay": True}
    for text in ["no", "nope", "nah"]:
        assert router.classify_regex(text, session) == Intent.RELAY_DENY


def test_swap_number_when_pending(router):
    session = {"pending_swap": True}
    for text in ["1", "2", "3"]:
        assert router.classify_regex(text, session) == Intent.TASK_SWAP_CONFIRM


def test_checkin_rating_when_pending(router):
    session = {"pending_checkin": True}
    for text in ["7", "8", "10"]:
        assert router.classify_regex(text, session) == Intent.CHECKIN_RATING


def test_unknown_returns_none(router):
    assert router.classify_regex("what is the meaning of life", {}) is None


def test_stop_deactivates(router):
    assert router.classify_regex("STOP", {}) == Intent.DEACTIVATE
    assert router.classify_regex("stop", {}) == Intent.DEACTIVATE
```

- [ ] **Step 2: Run tests — expect FAIL**

```bash
pytest tests/test_intent_router.py -v
```

- [ ] **Step 3: Create app/services/intent_router.py**

```python
import re
from enum import Enum
from typing import Optional
import structlog

logger = structlog.get_logger(__name__)


class Intent(str, Enum):
    TASK_COMPLETE = "task_complete"
    TASK_SKIP = "task_skip"
    TASK_SWAP = "task_swap"
    TASK_SWAP_CONFIRM = "task_swap_confirm"
    TASK_WHY = "task_why"
    MEAL_LOG = "meal_log"
    RELAY_CONFIRM = "relay_confirm"
    RELAY_DENY = "relay_deny"
    CHECKIN_RATING = "checkin_rating"
    DEACTIVATE = "deactivate"
    QUESTION = "question"
    CART_CHECK = "cart_check"
    CHITCHAT = "chitchat"


# Regex patterns — order matters, first match wins
_PATTERNS: list[tuple[re.Pattern, Intent, dict | None]] = [
    (re.compile(r"^stop$", re.I), Intent.DEACTIVATE, None),
    (re.compile(r"^(done|finished|completed|✓|👍)$", re.I), Intent.TASK_COMPLETE, None),
    (re.compile(r"^(skip|not today|pass|nope)$", re.I), Intent.TASK_SKIP, None),
    (re.compile(r"^(swap|alternative|different|another)", re.I), Intent.TASK_SWAP, None),
    (re.compile(r"^(why|reason|explain)", re.I), Intent.TASK_WHY, None),
    (re.compile(r"\b(had|ate|just had|eating|breakfast|lunch|dinner|snack)\b", re.I), Intent.MEAL_LOG, None),
    # Session-dependent patterns checked separately
]

_RELAY_YES = re.compile(r"^(yes|yeah|yep|sure|ok|okay)$", re.I)
_RELAY_NO = re.compile(r"^(no|nope|nah)$", re.I)
_SWAP_NUM = re.compile(r"^[123]$")
_CHECKIN_RATING = re.compile(r"^\d+$")


class IntentRouter:
    def classify_regex(self, text: str, session: dict) -> Optional[Intent]:
        text = text.strip()

        # Session-dependent first
        if session.get("pending_relay"):
            if _RELAY_YES.match(text):
                return Intent.RELAY_CONFIRM
            if _RELAY_NO.match(text):
                return Intent.RELAY_DENY

        if session.get("pending_swap") and _SWAP_NUM.match(text):
            return Intent.TASK_SWAP_CONFIRM

        if session.get("pending_checkin") and _CHECKIN_RATING.match(text):
            val = int(text)
            if 1 <= val <= 10:
                return Intent.CHECKIN_RATING

        # Static patterns
        for pattern, intent, _ in _PATTERNS:
            if pattern.search(text):
                return intent

        return None

    async def classify_with_llm(self, text: str) -> Intent:
        """Haiku classification for messages that don't match regex.
        Returns QUESTION, CART_CHECK, MEAL_LOG, or CHITCHAT."""
        import anthropic
        from app.core.config import settings

        client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY)
        prompt = f"""Classify this message from a health app user into exactly one category.

Message: "{text}"

Categories:
- CART_CHECK: User is listing grocery or store items to check (e.g. "almond butter, eggs, white bread")
- MEAL_LOG: User is describing something they ate (e.g. "just had oatmeal")
- QUESTION: User is asking a health/wellness question
- CHITCHAT: Greeting, acknowledgement, or off-topic

Reply with ONLY the category name."""

        response = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=20,
            messages=[{"role": "user", "content": prompt}],
        )
        label = response.content[0].text.strip().upper()
        intent_map = {
            "CART_CHECK": Intent.CART_CHECK,
            "MEAL_LOG": Intent.MEAL_LOG,
            "QUESTION": Intent.QUESTION,
            "CHITCHAT": Intent.CHITCHAT,
        }
        return intent_map.get(label, Intent.QUESTION)
```

- [ ] **Step 4: Run tests — expect PASS**

```bash
pytest tests/test_intent_router.py -v
```

- [ ] **Step 5: Commit**

```bash
git add app/services/intent_router.py tests/test_intent_router.py
git commit -m "feat: add intent router — regex layer with session-aware patterns"
```

---

### Task 7: Task handler — Done / Skip / Swap / Why

**Files:**
- Create: `app/handlers/task_handler.py`
- Create: `tests/test_task_handler.py`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_task_handler.py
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
    assert "HRV" in result or "parasympathetic" in result
```

- [ ] **Step 2: Run tests — expect FAIL**

```bash
pytest tests/test_task_handler.py -v
```

- [ ] **Step 3: Create app/handlers/task_handler.py**

```python
from typing import Optional
import httpx
import structlog

from app.core.config import settings
from app.crud.sessions import save_session

logger = structlog.get_logger(__name__)

DEEP_LINKS = {
    "plan": "entropy://plan/today",
    "meal": "entropy://log/meal",
    "checkin": "entropy://checkin/today",
}


def _get_task_from_session(session: dict, plan: dict) -> Optional[dict]:
    ctx = session.get("last_context") or {}
    task_id = ctx.get("task_id")
    if not task_id:
        return None
    tasks = plan.get("tasks", [])
    return next((t for t in tasks if t["task_id"] == task_id), None)


def _next_incomplete_task(plan: dict, completed_ids: set) -> Optional[dict]:
    tasks = sorted(plan.get("tasks", []), key=lambda t: t.get("scheduled_time_minutes", 0))
    return next((t for t in tasks if t["task_id"] not in completed_ids), None)


async def _patch_checkin(user_id: str, date: str, payload: dict) -> None:
    base = settings.PERSONALIZATION_API_URL
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.patch(
                f"{base}/api/v1/checkins/{user_id}/{date}",
                json=payload,
            )
    except Exception as e:
        logger.warning("Checkin patch failed", user_id=user_id, error=str(e))


async def handle_task_complete(user_id: str, session: dict, plan: dict, db) -> str:
    task = _get_task_from_session(session, plan)
    task_name = task["name"] if task else "Task"
    task_id = task["task_id"] if task else None

    if task_id:
        await _patch_checkin(user_id, plan["date"], {
            "task_id": task_id,
            "completed": True,
        })

    # Count completed tasks (rough — we don't track per-task state here, API does)
    total = len(plan.get("tasks", []))

    # Find next task
    completed_ids = {task_id} if task_id else set()
    next_task = _next_incomplete_task(plan, completed_ids)

    msg = f"{task_name} done ✓\n\n"
    if next_task:
        deep_link = f"entropy://session/{next_task['task_id']}"
        msg += f"Next: {next_task['name']} · {next_task.get('duration_minutes', '?')} min\n{deep_link}"
    else:
        msg += f"All tasks complete for today.\n{DEEP_LINKS['checkin']}"

    save_session(user_id, db=db)
    return msg


async def handle_task_skip(user_id: str, session: dict, plan: dict, db) -> str:
    task = _get_task_from_session(session, plan)
    task_name = task["name"] if task else "Task"
    task_id = task["task_id"] if task else None

    if task_id:
        await _patch_checkin(user_id, plan["date"], {
            "task_id": task_id,
            "skipped": True,
        })

    completed_ids = {task_id} if task_id else set()
    next_task = _next_incomplete_task(plan, completed_ids)

    msg = f"Skipped {task_name}.\n\n"
    if next_task:
        deep_link = f"entropy://session/{next_task['task_id']}"
        msg += f"Next: {next_task['name']} · {next_task.get('duration_minutes', '?')} min\n{deep_link}"
    return msg


async def handle_task_swap(user_id: str, session: dict, plan: dict, db) -> str:
    task = _get_task_from_session(session, plan)
    if not task or not task.get("alternatives"):
        return "No alternatives available for this task.\n\nView your full plan:\nentropy://plan/today"

    alts = task["alternatives"][:3]
    lines = [f"Alternatives for {task['name']}:\n"]
    for i, alt in enumerate(alts, 1):
        lines.append(f"{i}. {alt['name']} · {alt['duration_minutes']} min")
    lines.append("\nReply 1, 2, or 3.")

    # Mark session as pending swap
    ctx = session.get("last_context", {})
    ctx["pending_swap"] = True
    ctx["swap_alternatives"] = alts
    save_session(user_id, db=db, last_context=ctx)

    return "\n".join(lines)


async def handle_task_swap_confirm(
    user_id: str, choice: str, session: dict, plan: dict, db
) -> str:
    ctx = session.get("last_context", {})
    alts = ctx.get("swap_alternatives", [])
    idx = int(choice) - 1

    if idx >= len(alts):
        return "Invalid choice. Reply 1, 2, or 3."

    chosen = alts[idx]
    deep_link = f"entropy://session/{chosen['task_id']}"
    ctx["task_id"] = chosen["task_id"]
    ctx["task_name"] = chosen["name"]
    ctx.pop("pending_swap", None)
    save_session(user_id, db=db, last_context=ctx)

    return f"Swapped to {chosen['name']} · {chosen['duration_minutes']} min\n{deep_link}"


async def handle_task_why(user_id: str, session: dict, plan: dict, db) -> str:
    task = _get_task_from_session(session, plan)
    if not task:
        return f"Here's today's full plan:\nentropy://plan/today"

    health_reason = task.get("health_reason", "")
    reasoning = task.get("reasoning", "")

    # Build 2-sentence answer from existing plan data — no LLM needed
    answer = health_reason or reasoning
    if len(answer) > 200:
        # Trim to first 2 sentences
        sentences = answer.split(".")
        answer = ". ".join(sentences[:2]).strip() + "."

    deep_link = f"entropy://session/{task['task_id']}/why"
    return f"{answer}\n\n[Learn more]\n{deep_link}"
```

- [ ] **Step 4: Run tests — expect PASS**

```bash
pytest tests/test_task_handler.py -v
```

- [ ] **Step 5: Commit**

```bash
git add app/handlers/task_handler.py tests/test_task_handler.py
git commit -m "feat: add task handler — done/skip/swap/why with deep links"
```

---

### Task 8: Meal handler and Cart handler

**Files:**
- Create: `app/handlers/meal_handler.py`
- Create: `app/handlers/cart_handler.py`
- Create: `tests/test_meal_handler.py`
- Create: `tests/test_cart_handler.py`

- [ ] **Step 1: Write failing tests for meal handler**

```python
# tests/test_meal_handler.py
import pytest
from unittest.mock import MagicMock, patch
from app.handlers.meal_handler import handle_meal_log


@pytest.mark.asyncio
async def test_handle_meal_log_returns_confirmation(mock_supabase):
    with patch("app.handlers.meal_handler.anthropic.Anthropic") as mock_anthropic:
        mock_msg = MagicMock()
        mock_msg.content = [MagicMock(text='{"items": ["oatmeal", "banana"], "estimated_calories": 380, "protein_g": 6}')]
        mock_anthropic.return_value.messages.create.return_value = mock_msg

        result = await handle_meal_log(
            user_id="u1",
            text="had oatmeal with banana",
            db=mock_supabase,
        )

    assert "Logged" in result
    assert "oatmeal" in result.lower() or "380" in result
```

- [ ] **Step 2: Write failing tests for cart handler**

```python
# tests/test_cart_handler.py
import pytest
from unittest.mock import MagicMock, patch
from app.handlers.cart_handler import handle_cart_check
from app.services.context_service import UserContext


@pytest.mark.asyncio
async def test_handle_cart_check_returns_per_item_result(mock_supabase):
    ctx = UserContext(
        user_id="u1",
        protocol_name="Recovery Focus",
        energy_zone="yellow",
        primary_goals=["focus"],
        blockers=[],
    )

    with patch("app.handlers.cart_handler.anthropic.Anthropic") as mock_anthropic:
        mock_msg = MagicMock()
        mock_msg.content = [MagicMock(text='[{"item": "Eggs", "status": "approved", "note": "Great protein"}, {"item": "White bread", "status": "avoid", "note": "High glycemic today"}]')]
        mock_anthropic.return_value.messages.create.return_value = mock_msg

        result = await handle_cart_check(
            user_id="u1",
            text="eggs, white bread",
            user_ctx=ctx,
            db=mock_supabase,
        )

    assert "Eggs" in result or "✓" in result
    assert "White bread" in result or "✗" in result
```

- [ ] **Step 3: Run tests — expect FAIL**

```bash
pytest tests/test_meal_handler.py tests/test_cart_handler.py -v
```

- [ ] **Step 4: Create app/handlers/meal_handler.py**

```python
import json
import anthropic
import structlog
from supabase import Client
from datetime import datetime, timezone

from app.core.config import settings

logger = structlog.get_logger(__name__)


async def handle_meal_log(user_id: str, text: str, db: Client) -> str:
    client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY)

    response = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=200,
        messages=[{
            "role": "user",
            "content": f"""Parse this meal description into structured data. Return ONLY valid JSON.

Message: "{text}"

Return: {{"items": ["item1", "item2"], "estimated_calories": int, "protein_g": int}}"""
        }],
    )

    raw = response.content[0].text.strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = {"items": [text], "estimated_calories": 0, "protein_g": 0}

    # Write to Supabase
    now = datetime.now(timezone.utc).isoformat()
    db.table("meal_logs").insert({
        "user_id": user_id,
        "logged_at": now,
        "raw_text": text,
        "items": parsed.get("items", []),
        "estimated_calories": parsed.get("estimated_calories", 0),
        "protein_g": parsed.get("protein_g", 0),
        "date": now[:10],
    }).execute()

    items_str = ", ".join(parsed.get("items", [text]))
    cal = parsed.get("estimated_calories", 0)
    protein = parsed.get("protein_g", 0)

    msg = f"Logged ✓ — {items_str}"
    if cal:
        msg += f" · ~{cal} cal"
    if protein:
        msg += f" · {protein}g protein"

    msg += "\n\nentropy://log/meal"
    return msg
```

- [ ] **Step 5: Create app/handlers/cart_handler.py**

```python
import json
import anthropic
import structlog
from supabase import Client
from datetime import datetime, timezone

from app.core.config import settings
from app.services.context_service import UserContext

logger = structlog.get_logger(__name__)


async def handle_cart_check(user_id: str, text: str, user_ctx: UserContext, db: Client) -> str:
    client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY)

    prompt = f"""You are a health alignment checker. Evaluate each grocery item against the user's protocol.

User protocol: {user_ctx.protocol_name}
Energy zone: {user_ctx.energy_zone}
Goals: {", ".join(user_ctx.primary_goals)}

Items: "{text}"

Return a JSON array with one object per item:
[{{"item": "name", "status": "approved|caution|avoid", "note": "one-line reason"}}]

Return ONLY valid JSON."""

    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=500,
        messages=[{"role": "user", "content": prompt}],
    )

    raw = response.content[0].text.strip()
    try:
        items = json.loads(raw)
    except json.JSONDecodeError:
        return "Could not check items. Try listing them one per line."

    approved = [i for i in items if i.get("status") == "approved"]
    caution = [i for i in items if i.get("status") == "caution"]
    avoid = [i for i in items if i.get("status") == "avoid"]

    # Save approved items to shopping_lists
    if approved:
        now = datetime.now(timezone.utc).isoformat()
        db.table("shopping_lists").upsert({
            "user_id": user_id,
            "items": [i["item"] for i in approved],
            "checked_at": now,
            "protocol": user_ctx.protocol_name,
        }).execute()

    lines = [f"Checking against {user_ctx.protocol_name}:\n"]
    for item in approved:
        lines.append(f"✓ {item['item']}")
    for item in caution:
        lines.append(f"⚠ {item['item']} — {item.get('note', '')}")
    for item in avoid:
        lines.append(f"✗ {item['item']} — {item.get('note', '')}")

    if approved:
        lines.append(f"\nSaved {len(approved)} approved items.")
        lines.append("entropy://shopping/saved")

    return "\n".join(lines)
```

- [ ] **Step 6: Run tests — expect PASS**

```bash
pytest tests/test_meal_handler.py tests/test_cart_handler.py -v
```

- [ ] **Step 7: Commit**

```bash
git add app/handlers/meal_handler.py app/handlers/cart_handler.py tests/
git commit -m "feat: add meal log and cart check handlers"
```

---

### Task 9: Q&A handler

**Files:**
- Create: `app/handlers/qa_handler.py`
- Create: `tests/test_qa_handler.py`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_qa_handler.py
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

    with patch("app.handlers.qa_handler.anthropic.Anthropic") as mock_anthropic:
        mock_msg = MagicMock()
        mock_msg.content = [MagicMock(text="HRV lags subjective feel by 48-72h.")]
        mock_anthropic.return_value.messages.create.return_value = mock_msg

        result = await handle_qa(
            user_id="u1",
            text="why is my hrv low",
            user_ctx=ctx,
            session=session,
            db=MagicMock(),
        )

    assert "HRV" in result or "hrv" in result.lower()
```

- [ ] **Step 2: Run test — expect FAIL**

```bash
pytest tests/test_qa_handler.py -v
```

- [ ] **Step 3: Create app/handlers/qa_handler.py**

```python
import anthropic
import structlog
from supabase import Client

from app.core.config import settings
from app.crud.sessions import append_to_history
from app.services.context_service import UserContext

logger = structlog.get_logger(__name__)

SYSTEM_PROMPT = """You are a concise health coach assistant for HolisticOS.
Answer in 2-3 sentences max. Be direct and personal — you know this user's data.
If the question needs depth, end with a deep link suggestion on its own line.
Deep link format: entropy://insights/{topic}
Never include emoji. No bullet points. Just sentences."""


def _build_context_block(ctx: UserContext) -> str:
    parts = [f"Protocol: {ctx.protocol_name}", f"Energy zone: {ctx.energy_zone}"]
    if ctx.recovery_score is not None:
        parts.append(f"Recovery: {ctx.recovery_score:.0f}%")
    if ctx.hrv_rmssd is not None:
        trend = ""
        if ctx.hrv_vs_baseline_pct is not None:
            direction = "↑" if ctx.hrv_vs_baseline_pct > 0 else "↓"
            trend = f" ({direction}{abs(ctx.hrv_vs_baseline_pct * 100):.0f}% vs baseline)"
        parts.append(f"HRV: {ctx.hrv_rmssd:.0f}ms{trend}")
    if ctx.sleep_duration_hours is not None:
        parts.append(f"Sleep: {ctx.sleep_duration_hours:.1f}h")
    if ctx.primary_goals:
        parts.append(f"Goals: {', '.join(ctx.primary_goals)}")
    if ctx.tasks:
        task_names = [t["name"] for t in ctx.tasks[:5]]
        parts.append(f"Today's tasks: {', '.join(task_names)}")
    return "\n".join(parts)


async def handle_qa(
    user_id: str,
    text: str,
    user_ctx: UserContext,
    session: dict,
    db: Client,
) -> str:
    history = session.get("history", [])

    messages = []
    for entry in history[-6:]:  # Last 3 exchanges
        messages.append({"role": entry["role"], "content": entry["content"]})

    context_block = _build_context_block(user_ctx)
    user_message = f"User context:\n{context_block}\n\nQuestion: {text}"
    messages.append({"role": "user", "content": user_message})

    client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY)
    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=300,
        system=SYSTEM_PROMPT,
        messages=messages,
    )

    answer = response.content[0].text.strip()

    # Update conversation history
    append_to_history(user_id, "user", text, db)
    append_to_history(user_id, "assistant", answer, db)

    return answer
```

- [ ] **Step 4: Run tests — expect PASS**

```bash
pytest tests/test_qa_handler.py -v
```

- [ ] **Step 5: Commit**

```bash
git add app/handlers/qa_handler.py tests/test_qa_handler.py
git commit -m "feat: add Q&A handler — Sonnet with health context, 2-3 sentence responses"
```

---

### Task 10: Twilio inbound webhook — the main dispatch loop

**Files:**
- Create: `app/api/twilio_webhook.py`
- Create: `tests/test_twilio_webhook.py`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_twilio_webhook.py
import pytest
from fastapi.testclient import TestClient
from unittest.mock import MagicMock, AsyncMock, patch
from fastapi import FastAPI
from app.api.twilio_webhook import router


def make_app():
    app = FastAPI()
    app.include_router(router)
    return app


def twilio_form(conversation_sid, body, author="+15555550100"):
    return {
        "ConversationSid": conversation_sid,
        "Body": body,
        "Author": author,
        "MessageSid": "IMtest",
    }


def test_done_routes_to_task_complete(monkeypatch):
    mock_db = MagicMock()
    activation = {"user_id": "u1", "conversation_sid": "CHxxx", "active": True}
    mock_db.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [activation]

    session_data = {
        "user_id": "u1",
        "last_context": {"type": "task_reminder", "task_id": "breathwork_10", "task_name": "Breathwork"},
        "history": [],
        "pending_relay": False,
    }

    plan_data = {
        "user_id": "u1", "date": "2026-04-02", "protocol_name": "Recovery Focus",
        "energy_zone": "yellow", "tasks": [], "confidence_score": 0.85,
        "reasoning": "", "total_duration_minutes": 0, "gaps_analysis": [],
        "calendar_context": "",
    }

    with patch("app.api.twilio_webhook.get_supabase", return_value=mock_db), \
         patch("app.api.twilio_webhook.get_activation_by_conversation", return_value=activation), \
         patch("app.api.twilio_webhook.get_session", return_value=session_data), \
         patch("app.api.twilio_webhook._fetch_plan", new_callable=AsyncMock, return_value=plan_data), \
         patch("app.api.twilio_webhook.handle_task_complete", new_callable=AsyncMock, return_value="Breathwork done ✓"), \
         patch("app.api.twilio_webhook.get_twilio_client") as mock_twilio_cls:

        mock_twilio = MagicMock()
        mock_twilio.send_message.return_value = True
        mock_twilio_cls.return_value = mock_twilio

        client = TestClient(make_app())
        resp = client.post("/webhooks/twilio/inbound", data=twilio_form("CHxxx", "done"))

    assert resp.status_code == 200
    mock_twilio.send_message.assert_called_once()
    call_args = mock_twilio.send_message.call_args
    assert "Breathwork done ✓" in call_args[0][1]


def test_unknown_conversation_returns_200():
    with patch("app.api.twilio_webhook.get_supabase", return_value=MagicMock()), \
         patch("app.api.twilio_webhook.get_activation_by_conversation", return_value=None):
        client = TestClient(make_app())
        resp = client.post("/webhooks/twilio/inbound", data=twilio_form("CHunknown", "hello"))
    assert resp.status_code == 200
```

- [ ] **Step 2: Run tests — expect FAIL**

```bash
pytest tests/test_twilio_webhook.py -v
```

- [ ] **Step 3: Create app/api/twilio_webhook.py**

```python
from datetime import date
from typing import Optional
import httpx
import structlog
from fastapi import APIRouter, Form, Request

from app.core.config import settings
from app.core.database import get_supabase
from app.crud.activations import get_activation_by_conversation, deactivate_user
from app.crud.sessions import get_session, save_session
from app.handlers.task_handler import (
    handle_task_complete, handle_task_skip, handle_task_swap,
    handle_task_swap_confirm, handle_task_why,
)
from app.handlers.meal_handler import handle_meal_log
from app.handlers.cart_handler import handle_cart_check
from app.handlers.qa_handler import handle_qa
from app.services.context_service import ContextService
from app.services.intent_router import IntentRouter, Intent
from app.services.twilio_client import get_twilio_client

logger = structlog.get_logger(__name__)
router = APIRouter()
_intent_router = IntentRouter()
_context_service = ContextService()


async def _fetch_plan(user_id: str, for_date: str) -> Optional[dict]:
    base = settings.PERSONALIZATION_API_URL
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.get(f"{base}/api/v1/personalization/daily-plan/{user_id}/{for_date}")
            return r.json() if r.status_code == 200 else None
    except Exception as e:
        logger.warning("Plan fetch failed", user_id=user_id, error=str(e))
        return None


@router.post("/webhooks/twilio/inbound")
async def twilio_inbound(
    ConversationSid: str = Form(...),
    Body: str = Form(""),
    Author: str = Form(""),
    MessageSid: str = Form(""),
):
    db = get_supabase()
    twilio = get_twilio_client()
    text = Body.strip()
    today = date.today().isoformat()

    # Look up user from conversation
    activation = get_activation_by_conversation(ConversationSid, db)
    if not activation:
        logger.warning("Unknown conversation", conversation_sid=ConversationSid)
        return {"status": "ignored"}

    user_id = activation["user_id"]
    session = get_session(user_id, db) or {}

    # Classify intent
    intent = _intent_router.classify_regex(text, session)

    # Handle STOP immediately
    if intent == Intent.DEACTIVATE:
        deactivate_user(user_id, db)
        twilio.send_message(ConversationSid, "You've been unsubscribed from HolisticOS reminders.")
        return {"status": "deactivated"}

    # For most intents we need the daily plan
    plan = await _fetch_plan(user_id, today)
    if plan is None:
        plan = {"user_id": user_id, "date": today, "protocol_name": "", "tasks": [],
                "energy_zone": "green", "reasoning": "", "total_duration_minutes": 0,
                "gaps_analysis": [], "calendar_context": "", "confidence_score": 0.0}

    reply: Optional[str] = None

    if intent == Intent.TASK_COMPLETE:
        reply = await handle_task_complete(user_id, session, plan, db)
    elif intent == Intent.TASK_SKIP:
        reply = await handle_task_skip(user_id, session, plan, db)
    elif intent == Intent.TASK_SWAP:
        reply = await handle_task_swap(user_id, session, plan, db)
    elif intent == Intent.TASK_SWAP_CONFIRM:
        reply = await handle_task_swap_confirm(user_id, text, session, plan, db)
    elif intent == Intent.TASK_WHY:
        reply = await handle_task_why(user_id, session, plan, db)
    elif intent == Intent.MEAL_LOG:
        reply = await handle_meal_log(user_id, text, db)
    elif intent == Intent.RELAY_CONFIRM:
        if settings.EXPERT_RELAY_ENABLED:
            from app.services.expert_relay_service import relay_to_expert
            reply = await relay_to_expert(user_id, session.get("pending_message", text), db)
        save_session(user_id, db=db, pending_relay=False, pending_message=None)
    elif intent == Intent.RELAY_DENY:
        save_session(user_id, db=db, pending_relay=False, pending_message=None)
        # Fall through to Q&A with original message
        pending = session.get("pending_message", text)
        user_ctx = await _context_service.fetch(user_id, today)
        reply = await handle_qa(user_id, pending, user_ctx, session, db)
    elif intent == Intent.CHECKIN_RATING:
        await _patch_checkin_rating(user_id, today, int(text))
        save_session(user_id, db=db, last_context={"type": "evening_checkin", "pending_followup": True})
        reply = "Noted. Anything worth logging — wins or challenges?\n(Reply 'skip' to finish)"
    else:
        # LLM classification
        llm_intent = await _intent_router.classify_with_llm(text)
        user_ctx = await _context_service.fetch(user_id, today)

        # Offer relay if expert associated and message seems substantive
        if settings.EXPERT_RELAY_ENABLED and len(text) > 20:
            from app.crud.sessions import save_session as _save
            expert_relay = db.table("expert_relay_sessions").select("id").eq("user_id", user_id).eq("active", True).execute()
            if expert_relay.data:
                _save(user_id, db=db, pending_relay=True, pending_message=text)
                expert_name = "your coach"
                twilio.send_message(ConversationSid, f"Send this to {expert_name}?\n\nReply: Yes · No")
                # Also answer with AI while they decide
                if llm_intent in (Intent.QUESTION, Intent.CART_CHECK):
                    if llm_intent == Intent.CART_CHECK:
                        ai_reply = await handle_cart_check(user_id, text, user_ctx, db)
                    else:
                        ai_reply = await handle_qa(user_id, text, user_ctx, session, db)
                    twilio.send_message(ConversationSid, f"AI: {ai_reply}")
                return {"status": "relay_prompted"}

        if llm_intent == Intent.CART_CHECK:
            reply = await handle_cart_check(user_id, text, user_ctx, db)
        elif llm_intent == Intent.MEAL_LOG:
            reply = await handle_meal_log(user_id, text, db)
        elif llm_intent == Intent.CHITCHAT:
            reply = "Got it."
        else:
            reply = await handle_qa(user_id, text, user_ctx, session, db)

    if reply:
        twilio.send_message(ConversationSid, reply)

    return {"status": "ok"}


async def _patch_checkin_rating(user_id: str, date_str: str, rating: int) -> None:
    base = settings.PERSONALIZATION_API_URL
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.patch(
                f"{base}/api/v1/checkins/{user_id}/{date_str}",
                json={"energy_rating": rating},
            )
    except Exception as e:
        logger.warning("Checkin rating patch failed", user_id=user_id, error=str(e))
```

- [ ] **Step 4: Run tests — expect PASS**

```bash
pytest tests/test_twilio_webhook.py -v
```

- [ ] **Step 5: Run all tests**

```bash
pytest tests/ -v
```

Expected: all pass

- [ ] **Step 6: Commit**

```bash
git add app/api/twilio_webhook.py tests/test_twilio_webhook.py
git commit -m "feat: add Twilio inbound webhook — full intent dispatch loop"
```

---

### Task 11: Reminder scheduler — cron fires at task scheduled_time

**Files:**
- Create: `app/services/reminder_scheduler.py`
- Create: `tests/test_reminder_scheduler.py`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_reminder_scheduler.py
import pytest
from unittest.mock import MagicMock, AsyncMock, patch
from datetime import datetime, timezone


def test_format_morning_brief():
    from app.services.reminder_scheduler import _format_morning_brief
    msg = _format_morning_brief(
        protocol_name="Recovery Focus",
        energy_zone="yellow",
        recovery_score=61,
        hrv_rmssd=52,
        sleep_hours=6.8,
        task_count=5,
        total_minutes=45,
    )
    assert "Recovery Focus" in msg
    assert "61" in msg
    assert "entropy://plan/today" in msg


def test_format_task_reminder():
    from app.services.reminder_scheduler import _format_task_reminder
    task = {
        "task_id": "breathwork_10",
        "name": "Breathwork",
        "duration_minutes": 10,
        "scheduled_time": "07:30",
    }
    msg = _format_task_reminder(task)
    assert "Breathwork" in msg
    assert "10 min" in msg
    assert "entropy://session/breathwork_10" in msg
    assert "Done" in msg


def test_format_evening_checkin():
    from app.services.reminder_scheduler import _format_evening_checkin
    msg = _format_evening_checkin(tasks_completed=4, tasks_total=5)
    assert "4/5" in msg
    assert "1–10" in msg or "1-10" in msg
```

- [ ] **Step 2: Run tests — expect FAIL**

```bash
pytest tests/test_reminder_scheduler.py -v
```

- [ ] **Step 3: Create app/services/reminder_scheduler.py**

```python
from datetime import datetime, date, timezone
from typing import Optional
import httpx
import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.core.config import settings
from app.core.database import get_supabase
from app.crud.activations import get_active_activations, update_last_reminder_sent
from app.crud.sessions import save_session
from app.services.context_service import ContextService
from app.services.twilio_client import get_twilio_client

logger = structlog.get_logger(__name__)
_scheduler = AsyncIOScheduler()
_context_service = ContextService()


def _format_morning_brief(
    protocol_name: str,
    energy_zone: str,
    recovery_score: Optional[float],
    hrv_rmssd: Optional[float],
    sleep_hours: Optional[float],
    task_count: int,
    total_minutes: int,
) -> str:
    metrics = []
    if recovery_score is not None:
        metrics.append(f"Recovery {recovery_score:.0f}%")
    if hrv_rmssd is not None:
        metrics.append(f"HRV {hrv_rmssd:.0f}ms")
    if sleep_hours is not None:
        metrics.append(f"Sleep {sleep_hours:.1f}h")

    lines = ["Good morning."]
    if metrics:
        lines.append(" · ".join(metrics))
    lines.append(f"\n{protocol_name} · {task_count} tasks · {total_minutes} min")
    lines.append("entropy://plan/today")
    lines.append('\nReply "What\'s first?" to start.')
    return "\n".join(lines)


def _format_task_reminder(task: dict) -> str:
    name = task["name"]
    duration = task.get("duration_minutes", "?")
    task_id = task["task_id"]
    deep_link = f"entropy://session/{task_id}"
    return f"{task.get('scheduled_time', '')} · {name} · {duration} min\n{deep_link}\n\nReply: Done · Skip · Swap · Why"


def _format_evening_checkin(tasks_completed: int, tasks_total: int) -> str:
    return (
        f"End of day · {tasks_completed}/{tasks_total} tasks complete.\n\n"
        f"How was your energy today? (1–10)"
    )


def _minutes_since_midnight(dt: datetime) -> int:
    return dt.hour * 60 + dt.minute


async def _run_reminders():
    """Called every 5 minutes. Sends due task reminders and morning briefs."""
    db = get_supabase()
    twilio = get_twilio_client()
    now = datetime.now(timezone.utc)
    today = date.today().isoformat()
    now_minutes = _minutes_since_midnight(now)
    window_start = now_minutes
    window_end = now_minutes + 5

    activations = get_active_activations(db)
    if not activations:
        return

    logger.info("Reminder check", active_users=len(activations), now_minutes=now_minutes)

    for act in activations:
        user_id = act["user_id"]
        conversation_sid = act.get("conversation_sid")
        if not conversation_sid:
            continue

        try:
            ctx = await _context_service.fetch(user_id, today)

            # Morning brief — fires at wake_time
            if ctx.wake_time:
                wake_h, wake_m = map(int, ctx.wake_time.split(":"))
                wake_minutes = wake_h * 60 + wake_m
                if window_start <= wake_minutes < window_end:
                    msg = _format_morning_brief(
                        protocol_name=ctx.protocol_name,
                        energy_zone=ctx.energy_zone,
                        recovery_score=ctx.recovery_score,
                        hrv_rmssd=ctx.hrv_rmssd,
                        sleep_hours=ctx.sleep_duration_hours,
                        task_count=len(ctx.tasks),
                        total_minutes=sum(t.get("duration_minutes", 0) for t in ctx.tasks),
                    )
                    twilio.send_message(conversation_sid, msg)
                    save_session(user_id, db=db, last_context={"type": "morning_brief", "date": today})
                    update_last_reminder_sent(user_id, db)
                    logger.info("Sent morning brief", user_id=user_id)
                    continue

            # Evening check-in — 30 min before sleep_time
            if ctx.sleep_time:
                sleep_h, sleep_m = map(int, ctx.sleep_time.split(":"))
                checkin_minutes = sleep_h * 60 + sleep_m - 30
                if window_start <= checkin_minutes < window_end:
                    tasks_completed = ctx.tasks_completed
                    tasks_total = ctx.tasks_total
                    msg = _format_evening_checkin(tasks_completed, tasks_total)
                    twilio.send_message(conversation_sid, msg)
                    save_session(user_id, db=db, last_context={
                        "type": "evening_checkin",
                        "pending_checkin": True,
                        "date": today,
                    })
                    update_last_reminder_sent(user_id, db)
                    logger.info("Sent evening check-in", user_id=user_id)
                    continue

            # Task reminders
            for task in ctx.tasks:
                task_minutes = task.get("scheduled_time_minutes")
                if task_minutes is None:
                    continue
                if window_start <= task_minutes < window_end:
                    msg = _format_task_reminder(task)
                    twilio.send_message(conversation_sid, msg)
                    save_session(user_id, db=db, last_context={
                        "type": "task_reminder",
                        "task_id": task["task_id"],
                        "task_name": task["name"],
                        "scheduled_time": task.get("scheduled_time"),
                        "duration_minutes": task.get("duration_minutes"),
                    })
                    update_last_reminder_sent(user_id, db)
                    logger.info("Sent task reminder", user_id=user_id, task=task["name"])
                    break  # One reminder per 5-min window per user

        except Exception as e:
            logger.error("Reminder failed for user", user_id=user_id, error=str(e))


def start_scheduler():
    _scheduler.add_job(_run_reminders, IntervalTrigger(minutes=5), id="reminders", replace_existing=True)
    _scheduler.start()
    logger.info("Reminder scheduler started")


def stop_scheduler():
    _scheduler.shutdown(wait=False)
    logger.info("Reminder scheduler stopped")
```

- [ ] **Step 4: Run tests — expect PASS**

```bash
pytest tests/test_reminder_scheduler.py -v
```

- [ ] **Step 5: Commit**

```bash
git add app/services/reminder_scheduler.py tests/test_reminder_scheduler.py
git commit -m "feat: add reminder scheduler — morning brief, task reminders, evening check-in"
```

---

### Task 12: Expert relay (SendBlue) + inbound webhook

**Files:**
- Create: `app/services/sendblue_client.py`
- Create: `app/services/expert_relay_service.py`
- Create: `app/api/sendblue_webhook.py`

- [ ] **Step 1: Create app/services/sendblue_client.py**

```python
import httpx
import structlog
from app.core.config import settings

logger = structlog.get_logger(__name__)

SENDBLUE_BASE = "https://api.sendblue.co/api"


class SendBlueClient:
    def __init__(self):
        self._api_key = settings.SENDBLUE_API_KEY
        self._api_secret = settings.SENDBLUE_API_SECRET

    async def send_message(self, to_number: str, content: str) -> bool:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.post(
                    f"{SENDBLUE_BASE}/send-message",
                    json={"number": to_number, "content": content},
                    headers={
                        "sb-api-key-id": self._api_key,
                        "sb-api-secret-key": self._api_secret,
                    },
                )
                if r.status_code == 200:
                    return True
                logger.error("SendBlue send failed", status=r.status_code, body=r.text)
                return False
        except Exception as e:
            logger.error("SendBlue exception", error=str(e))
            return False


_sendblue_client: SendBlueClient | None = None


def get_sendblue_client() -> SendBlueClient:
    global _sendblue_client
    if _sendblue_client is None:
        _sendblue_client = SendBlueClient()
    return _sendblue_client
```

- [ ] **Step 2: Create app/services/expert_relay_service.py**

```python
import structlog
from supabase import Client

from app.services.context_service import ContextService
from app.services.sendblue_client import get_sendblue_client

logger = structlog.get_logger(__name__)
_context_service = ContextService()


async def relay_to_expert(user_id: str, message: str, db: Client) -> str:
    """Forward a user's message to their associated expert via SendBlue."""
    relay = (
        db.table("expert_relay_sessions")
        .select("*")
        .eq("user_id", user_id)
        .eq("active", True)
        .execute()
    )
    if not relay.data:
        return "No coach associated with your account."

    session_data = relay.data[0]
    expert_number = session_data["sendblue_number"]
    expert_name = session_data.get("expert_name", "Your coach")

    # Fetch snapshot context for expert
    from datetime import date
    ctx = await _context_service.fetch(user_id, date.today().isoformat())
    user_name = session_data.get("user_name", user_id[:8])

    context_block = f"[{user_name}"
    if ctx.recovery_score is not None:
        context_block += f" | Recovery {ctx.recovery_score:.0f}%"
    if ctx.protocol_name:
        context_block += f" | {ctx.protocol_name}"
    context_block += "]"

    expert_message = f"{context_block}\n\nUser: {message}\n\nReply here to respond to {user_name} in their chat."

    sendblue = get_sendblue_client()
    sent = await sendblue.send_message(expert_number, expert_message)

    if sent:
        logger.info("Relayed message to expert", user_id=user_id, expert_number=expert_number)
        return f"Sent to {expert_name} ✓ — they'll reply when available."
    else:
        return f"Could not reach {expert_name} right now. Your question has been saved."
```

- [ ] **Step 3: Create app/api/sendblue_webhook.py**

```python
import structlog
from fastapi import APIRouter, Request

from app.core.database import get_supabase
from app.services.twilio_client import get_twilio_client

logger = structlog.get_logger(__name__)
router = APIRouter()


@router.post("/webhooks/sendblue/inbound")
async def sendblue_inbound(request: Request):
    """Receives replies from experts (via SendBlue) and forwards to users (via Twilio)."""
    db = get_supabase()
    twilio = get_twilio_client()

    body = await request.json()
    from_number = body.get("from_number", "")
    content = body.get("content", "")

    if not content:
        return {"status": "ignored"}

    # Look up which user this expert is associated with
    relay = (
        db.table("expert_relay_sessions")
        .select("*")
        .eq("sendblue_number", from_number)
        .eq("active", True)
        .execute()
    )
    if not relay.data:
        logger.warning("Unknown SendBlue sender", from_number=from_number)
        return {"status": "ignored"}

    session_data = relay.data[0]
    conversation_sid = session_data["conversation_sid"]
    expert_name = session_data.get("expert_name", "Coach")

    # Forward to user via Twilio
    user_message = f"{expert_name}:\n{content}"
    twilio.send_message(conversation_sid, user_message)

    logger.info("Forwarded expert reply to user", conversation_sid=conversation_sid)
    return {"status": "forwarded"}
```

- [ ] **Step 4: Commit**

```bash
git add app/services/sendblue_client.py app/services/expert_relay_service.py app/api/sendblue_webhook.py
git commit -m "feat: add SendBlue client, expert relay service, and SendBlue inbound webhook"
```

---

### Task 13: Database migration

**Files:**
- Create: `migrations/001_messaging_tables.sql`

- [ ] **Step 1: Create migrations/001_messaging_tables.sql**

```sql
-- Run in Supabase SQL editor

CREATE TABLE IF NOT EXISTS imessage_activations (
    user_id               TEXT PRIMARY KEY REFERENCES user_profiles(user_id),
    twilio_identity       TEXT NOT NULL,
    phone_number          TEXT,
    conversation_sid      TEXT UNIQUE,
    amb_opaque_id         TEXT,
    active                BOOLEAN DEFAULT true,
    last_reminder_sent_at TIMESTAMPTZ,
    activated_at          TIMESTAMPTZ DEFAULT now(),
    updated_at            TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS imessage_sessions (
    user_id         TEXT PRIMARY KEY REFERENCES user_profiles(user_id),
    last_context    JSONB,
    history         JSONB DEFAULT '[]'::jsonb,
    pending_relay   BOOLEAN DEFAULT false,
    pending_message TEXT,
    updated_at      TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS expert_relay_sessions (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id           TEXT REFERENCES user_profiles(user_id),
    expert_id         TEXT,
    expert_name       TEXT,
    user_name         TEXT,
    conversation_sid  TEXT,
    sendblue_number   TEXT,
    sendblue_thread_id TEXT,
    active            BOOLEAN DEFAULT true,
    created_at        TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS meal_logs (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id           TEXT REFERENCES user_profiles(user_id),
    date              DATE NOT NULL,
    logged_at         TIMESTAMPTZ DEFAULT now(),
    raw_text          TEXT,
    items             JSONB,
    estimated_calories INTEGER DEFAULT 0,
    protein_g         INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS shopping_lists (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     TEXT REFERENCES user_profiles(user_id),
    items       JSONB,
    protocol    TEXT,
    checked_at  TIMESTAMPTZ DEFAULT now()
);

-- Indexes for common lookups
CREATE INDEX IF NOT EXISTS idx_imessage_activations_active ON imessage_activations(active) WHERE active = true;
CREATE INDEX IF NOT EXISTS idx_imessage_activations_conversation ON imessage_activations(conversation_sid);
CREATE INDEX IF NOT EXISTS idx_expert_relay_sendblue ON expert_relay_sessions(sendblue_number) WHERE active = true;
CREATE INDEX IF NOT EXISTS idx_meal_logs_user_date ON meal_logs(user_id, date);
```

- [ ] **Step 2: Run migration in Supabase SQL editor**

Go to Supabase Dashboard → SQL Editor → paste contents of `migrations/001_messaging_tables.sql` → Run.

Expected: no errors, 5 tables created.

- [ ] **Step 3: Commit**

```bash
git add migrations/001_messaging_tables.sql
git commit -m "feat: add Supabase migration for messaging tables"
```

---

### Task 14: render.yaml + .env.example + final smoke test

**Files:**
- Create: `render.yaml`
- Verify: full service starts and /health responds

- [ ] **Step 1: Create render.yaml**

```yaml
services:
  - type: web
    name: hos-messaging-service
    runtime: python
    buildCommand: pip install -r requirements.txt
    startCommand: uvicorn app.main:app --host 0.0.0.0 --port $PORT
    envVars:
      - key: TWILIO_ACCOUNT_SID
        sync: false
      - key: TWILIO_AUTH_TOKEN
        sync: false
      - key: TWILIO_CONVERSATIONS_SERVICE_SID
        sync: false
      - key: TWILIO_MESSAGING_SERVICE_SID
        sync: false
      - key: TWILIO_FROM_NUMBER
        sync: false
      - key: SENDBLUE_API_KEY
        sync: false
      - key: SENDBLUE_API_SECRET
        sync: false
      - key: PERSONALIZATION_API_URL
        sync: false
      - key: SUPABASE_URL
        sync: false
      - key: SUPABASE_KEY
        sync: false
      - key: ANTHROPIC_API_KEY
        sync: false
```

- [ ] **Step 2: Run all tests**

```bash
pytest tests/ -v --tb=short
```

Expected: all tests pass.

- [ ] **Step 3: Start the service locally**

```bash
# Requires .env filled in with real Twilio sandbox + Supabase creds
uvicorn app.main:app --reload --port 8004
```

Expected output:
```
INFO:     Started server process
INFO:     Waiting for application startup.
INFO:     Starting reminder scheduler
INFO:     Application startup complete.
INFO:     Uvicorn running on http://127.0.0.1:8004
```

- [ ] **Step 4: Verify health endpoint**

```bash
curl http://localhost:8004/health
```

Expected: `{"status":"ok","service":"hos-messaging-service"}`

- [ ] **Step 5: Final commit**

```bash
git add render.yaml
git commit -m "feat: add render.yaml and complete hos-messaging-service implementation"
```

---

## Self-Review Checklist

- [x] **Spec coverage:** All intents covered (Done/Skip/Swap/Why/Meal/Cart/Q&A/Relay). Morning brief, task reminders, evening check-in all in scheduler. Expert relay via SendBlue. Activation endpoint. DB migration.
- [x] **Deep links:** All messages use `entropy://` scheme (matches existing app config — NOT `holisticos://`).
- [x] **No placeholders:** All code blocks are complete.
- [x] **Type consistency:** `conversation_sid` used throughout (not `ConversationSid`). `get_activation_by_conversation` defined in Task 2 and used in Task 10. `_format_*` functions defined in Task 11 and referenced nowhere else.
- [x] **YAGNI:** No features beyond the spec. No retry logic, no caching layer, no metrics endpoints beyond /health.
- [x] **TDD:** Every handler has a failing test written before implementation.
