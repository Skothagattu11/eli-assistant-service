"""FatSecret Platform API client.

Lives server-side, not in the app, for two reasons FatSecret states outright:

  1. IP allowlisting. FatSecret rejects any request whose source IP is not
     registered (error code 21). A mobile device's IP changes constantly, so
     the app can never satisfy this. Only a fixed-egress server can.

  2. Credentials. FatSecret's own guidance is to avoid shipping client
     credentials in mobile source. Anything in a Flutter bundle is extractable.

The app therefore calls /api/food/fatsecret/* here, and this module holds the
only copy of the secret.

DEPLOY REQUIREMENT: this service's outbound IP must be registered under
"Manage API Keys -> IP Restrictions" in the FatSecret console. On Cloud Run
that means a VPC connector with Cloud NAT and a reserved static address —
default Cloud Run egress is dynamic and will fail intermittently, which looks
like a flaky API rather than a config problem.
"""
import base64
import time
from typing import Any, Optional

import httpx
import structlog

from app.core.config import settings

logger = structlog.get_logger(__name__)

TOKEN_URL = "https://oauth.fatsecret.com/connect/token"
API_URL = "https://platform.fatsecret.com/rest/server.api"
BARCODE_URL = "https://platform.fatsecret.com/rest/food/barcode/find-by-id/v2"

# Barcode lookup is a PREMIER EXCLUSIVE endpoint requiring the "barcode" scope.
# Requesting that scope on the current account returns invalid_scope, verified
# against the live token endpoint — i.e. this account cannot call it at all
# until the plan is upgraded. "basic" is what the account actually holds.
SCOPE_BASIC = "basic"
SCOPE_BARCODE = "barcode"

# ── STORABLE DATA POLICY ────────────────────────────────────────────────────
# FatSecret permits indefinite storage of identifiers ONLY:
#   food_id, serving_id, food_category_id, food_entry_id, recipe_id, ...
# Everything else — nutrition values, food names, brands — "may not be cached
# for more than 24 hours".
#
# This is why FatSecret can never feed public.foods the way Open Food Facts
# does. OFF data is ODbL and ours to keep; FatSecret data is rented. Any code
# that writes FatSecret nutrition into our own tables is a licence violation,
# not merely a design choice.
MAX_CACHE_SECONDS = 24 * 60 * 60

_token: Optional[str] = None
_token_expiry: float = 0.0


class FatSecretUnavailable(Exception):
    """Reachable but refused — bad key, quota, or an unregistered IP.

    Distinct from "product not found" so callers can fall through to the next
    source without treating a config problem as an empty result.
    """


def is_configured() -> bool:
    return bool(
        getattr(settings, "FATSECRET_CLIENT_ID", None)
        and getattr(settings, "FATSECRET_CLIENT_SECRET", None)
    )


async def _access_token(client: httpx.AsyncClient, scope: str = SCOPE_BASIC) -> str:
    global _token, _token_expiry
    if _token and time.time() < _token_expiry:
        return _token

    if not is_configured():
        raise FatSecretUnavailable("FatSecret credentials not configured")

    basic = base64.b64encode(
        f"{settings.FATSECRET_CLIENT_ID}:{settings.FATSECRET_CLIENT_SECRET}".encode()
    ).decode()

    resp = await client.post(
        TOKEN_URL,
        headers={"Authorization": f"Basic {basic}"},
        data={"grant_type": "client_credentials", "scope": scope},
        timeout=10.0,
    )
    payload = resp.json()
    token = payload.get("access_token")
    if not token:
        raise FatSecretUnavailable(f"token request failed: {payload}")

    _token = token
    # Renew a minute early so an in-flight request never races expiry.
    _token_expiry = time.time() + int(payload.get("expires_in", 86400)) - 60
    return token


def _to_gtin13(barcode: str) -> str:
    """FatSecret indexes on GTIN-13.

    US products carry 12-digit UPC-A, which is the same code with a leading
    zero. Passing it unpadded makes every American barcode miss — a failure
    that looks like poor coverage rather than a formatting bug.
    """
    digits = "".join(c for c in barcode if c.isdigit())
    return digits if len(digits) >= 13 else digits.rjust(13, "0")


def _raise_on_api_error(payload: dict[str, Any]) -> None:
    err = payload.get("error")
    if not err:
        return
    code = err.get("code")
    message = err.get("message", "")
    if code == 21:
        raise FatSecretUnavailable(
            f"IP not registered with FatSecret ({message}). "
            "Add this service's egress IP under Manage API Keys."
        )
    raise FatSecretUnavailable(f"FatSecret error {code}: {message}")


async def lookup_barcode(barcode: str) -> Optional[dict[str, Any]]:
    """Return the raw FatSecret `food` object, or None if not found."""
    async with httpx.AsyncClient() as client:
        # Requires the "barcode" scope, which is Premier-only. On a basic
        # account this raises FatSecretUnavailable at the token step rather
        # than silently returning no results.
        token = await _access_token(client, scope=SCOPE_BARCODE)
        resp = await client.get(
            BARCODE_URL,
            params={"barcode": _to_gtin13(barcode), "format": "json"},
            headers={"Authorization": f"Bearer {token}"},
            timeout=8.0,
        )
        payload = resp.json()

    _raise_on_api_error(payload)
    food = payload.get("food")
    return food if isinstance(food, dict) else None


async def recognize_image(image_b64: str) -> Optional[dict[str, Any]]:
    """Identify a product from a photo. Premier add-on; may be unavailable."""
    async with httpx.AsyncClient() as client:
        token = await _access_token(client)
        resp = await client.post(
            API_URL,
            params={"method": "image.recognition", "format": "json"},
            json={"image_b64": image_b64, "include_food_data": True},
            headers={"Authorization": f"Bearer {token}"},
            timeout=20.0,
        )
        payload = resp.json()

    _raise_on_api_error(payload)
    results = payload.get("food_response")
    if not isinstance(results, list) or not results:
        return None
    first = results[0]
    food = first.get("food") if isinstance(first, dict) else None
    return food if isinstance(food, dict) else first
