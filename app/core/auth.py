"""
Who is calling: a member, or one of our own services.

THE PROBLEM THIS SOLVES

Most of this service's HTTP surface took a `user_id` as a path or body parameter
and acted on it. No token, no key, nothing — and Cloud Run grants `allUsers` the
invoker role, so `POST /api/chat` with somebody else's user id logged meals to
their account, read their day back, and returned a *working* vitals link for
them in the JSON response.

The Sendblue webhook never had this problem: it resolves `from_number` against
`imessage_activations` and so derives identity from the channel. These endpoints
have no channel to derive from, so they have to be told.

TWO CREDENTIALS, BECAUSE THERE ARE TWO KINDS OF CALLER

  A MEMBER presents a Supabase bearer. `member_or_service` returns their user_id
  and the route MUST use that in place of whatever the request body said. A gate
  that still trusts a body `user_id` only narrows who can forge one.

  A SERVICE presents `x-service-key`. It gets None, meaning "trusted, and the
  user_id it names is the one to act on". That is what `scripts/assistant_e2e.py`
  and the tests use, and what the personalization API's vitals proxy uses.

Modelled on `hos-personalization-api/app/core/auth.py:require_user_or_service`,
deliberately: two services with the same job should not have two shapes. The one
difference is how a bearer is checked — see below.

WHY THE TOKEN IS VERIFIED REMOTELY

The personalization API decodes the JWT locally with `SUPABASE_JWT_SECRET`. This
service has neither PyJWT nor that secret, and adding both to verify a token on
a handful of low-traffic endpoints is a worse trade than one round trip to
Supabase, which is also the authority on whether the session has since been
revoked. If these endpoints ever become hot, swap the implementation of
`_user_from_bearer` and nothing else changes.

NO "AUTH DISABLED" BRANCH

The personalization API has one, it was left on in production, and it made 91
endpoints anonymous — see the hardening spec, §3.0. There is deliberately no
equivalent here. An unset service key refuses every service call rather than
allowing them.
"""
from __future__ import annotations

import os
import secrets
from typing import Optional

import structlog
from fastapi import Header, HTTPException, Request

from app.core.config import settings

logger = structlog.get_logger(__name__)


def _service_keys() -> list[str]:
    """PERSONALIZATION_SERVICE_KEY, which may hold a COMMA-SEPARATED LIST.

    One value is the normal case; two exist only during a rotation. Four services
    share this secret, so comparing against a single value makes rotating it a
    flag day — whichever side moves first refuses the other. With a list it is
    boring: add the new key alongside the old, roll each caller, drop the old.
    """
    raw = getattr(settings, "PERSONALIZATION_SERVICE_KEY", "") or ""
    return [k for k in (part.strip() for part in raw.split(",")) if k]


def primary_service_key() -> str:
    """The key to SEND. First entry, or "" if unset — never the raw string, which
    during a rotation would send both values as one bogus key."""
    keys = _service_keys()
    return keys[0] if keys else ""


def _service_key_matches(provided: Optional[str]) -> bool:
    """Constant-time compare against every configured key.

    An unset key matches nothing. This endpoint class performs writes on behalf
    of a member from an otherwise unauthenticated request, so failing open would
    be worse than failing closed.
    """
    if not provided:
        return False
    keys = _service_keys()
    if not keys:
        logger.error("auth.service_key_not_configured")
        return False
    # Every key is compared rather than short-circuiting, so the time taken does
    # not reveal which entry matched during a rotation.
    return any([secrets.compare_digest(provided, k) for k in keys])


def _user_from_bearer(token: str) -> Optional[str]:
    """The user_id this access token belongs to, or None.

    Uses a throwaway client for the same reason `new_auth_client` exists: the
    shared client swaps its own PostgREST Authorization header on a successful
    auth call, which would quietly run every later query in the process as this
    member.
    """
    if not token.strip():
        return None
    try:
        from app.core.database import new_auth_client  # noqa: PLC0415

        res = new_auth_client().auth.get_user(token)
        user = getattr(res, "user", None)
        uid = getattr(user, "id", None) if user else None
        return str(uid) if uid else None
    except Exception as exc:  # noqa: BLE001
        logger.info("auth.bearer_rejected", error=str(exc)[:160])
        return None


def member_or_service(
    authorization: Optional[str] = Header(None),
    x_service_key: Optional[str] = Header(None, alias="x-service-key"),
) -> Optional[str]:
    """A verified member's user_id, or None for a trusted service call.

    Raises 401 with neither. Callers resolve the subject as:

        user_id = caller if caller else body.user_id

    so a member bearer always wins over the body, and only a service may name
    someone else.
    """
    if x_service_key is not None:
        if _service_key_matches(x_service_key):
            return None
        # Deliberately falls through rather than 401-ing here: a caller may send
        # a stale key alongside a perfectly good bearer, and the bearer is the
        # stronger claim.
        logger.warning("auth.service_key_mismatch")

    if authorization and authorization.startswith("Bearer "):
        uid = _user_from_bearer(authorization[7:])
        if uid:
            return uid

    logger.warning("auth.no_credentials")
    raise HTTPException(status_code=401, detail="Sign in, or present a service key")


def assert_own(caller: Optional[str], user_id: str) -> None:
    """A member may act only on themselves; a service may act on anyone.

    `caller is None` is the service case and passes — that is the whole point of
    a service key. A member whose token names someone else gets 403, not 404:
    the request was understood and refused, and saying so lets a UI offer "sign
    in as someone else" rather than looking broken.
    """
    if caller and str(caller) != str(user_id):
        logger.warning("auth.wrong_user")
        raise HTTPException(status_code=403, detail="That is not your account")


def service_only(
    x_service_key: Optional[str] = Header(None, alias="x-service-key"),
) -> None:
    """Service-to-service only — no member may call this, however authenticated.

    For operations that are not any one member's to perform: unlinking a
    handset, binding an activation to an arbitrary user_id.
    """
    if not _service_key_matches(x_service_key):
        raise HTTPException(status_code=401, detail="Service key required")


# ── routes the shipped app still calls without a token ───────────────────────
#
# Label photos (extract-label, estimate-item), scan analytics and one glucose
# call go out from current app builds with no Authorization header. Refusing
# them today would break label scanning for everyone on those builds. So they
# take a bearer or service key when one is sent — and then it decides, exactly
# as member_or_service — and without one they still work, logged as
# `auth.legacy_unauthenticated` with the route, until REQUIRE_MEMBER_AUTH=1.
#
# Flip that once the logs show those calls have stopped (the app update that
# sends the token has been adopted). It is a switch that only ever tightens:
# there is still no setting that turns auth off.

#: Returned for an unauthenticated legacy call: falsy, so `subject_for` falls
#: back to the body, but distinct from None (a trusted service).
LEGACY = ""


def require_member_auth() -> bool:
    return os.getenv("REQUIRE_MEMBER_AUTH", "") == "1"


def member_service_or_legacy(
    request: Request,
    authorization: Optional[str] = Header(None),
    x_service_key: Optional[str] = Header(None, alias="x-service-key"),
) -> Optional[str]:
    """member_or_service, plus a logged, temporary path for no credentials.

    A bearer that is sent but invalid is refused (401): only the absence of
    one is tolerated, never a bad one standing in for a good one.
    """
    if x_service_key is not None and _service_key_matches(x_service_key):
        return None
    if authorization and authorization.startswith("Bearer "):
        uid = _user_from_bearer(authorization[7:])
        if uid:
            return uid
        raise HTTPException(status_code=401, detail="Your session has expired - sign in again")
    if require_member_auth():
        raise HTTPException(status_code=401, detail="Sign in, or present a service key")
    logger.warning("auth.legacy_unauthenticated", route=request.url.path)
    return LEGACY


def subject_for(caller: Optional[str], body_user_id: Optional[str]) -> str:
    """Whose data a request is about.

    A member's token decides, and a body naming anyone else is refused (403)
    rather than quietly overridden — a client sending the wrong id is a bug
    worth seeing. A service (None) or a legacy call ("") names the member in
    the body.
    """
    if caller:
        if body_user_id and str(body_user_id) != str(caller):
            logger.warning("auth.subject_mismatch")
            raise HTTPException(status_code=403, detail="That is not your account")
        return str(caller)
    return str(body_user_id or "")
