"""Published personal care ruleset: read the latest snapshot, publish a new one.

The snapshot itself is built in SQL by public.publish_pc_ruleset() so that a
reviewer in the Supabase editor and the nightly job produce byte-identical
output (and so the checksum means something). This module only reads it back
and triggers publishes.

The latest snapshot is cached in-process for CACHE_TTL_S. Every app launch asks
for it, almost always to be told 304, so the cache turns that into a dict
compare instead of a database round trip. A publish through this service drops
the cache immediately; a publish from the SQL editor shows up within the TTL.
"""
from __future__ import annotations

import time
from typing import Optional

import structlog

from app.core import database

logger = structlog.get_logger(__name__)

CACHE_TTL_S = 60.0

_cache: Optional[tuple[float, dict]] = None


def _now() -> float:
    return time.monotonic()


def invalidate() -> None:
    global _cache
    _cache = None


def latest() -> Optional[dict]:
    """The newest published snapshot, or None if nothing was ever published.

    Synchronous (supabase-py is); call through asyncio.to_thread from routes.
    """
    global _cache
    if _cache and _now() - _cache[0] < CACHE_TTL_S:
        return _cache[1]

    res = (
        database.get_supabase()
        .table("pc_ruleset_versions")
        .select("version,checksum,snapshot")
        .order("version", desc=True)
        .limit(1)
        .execute()
    )
    rows = res.data or []
    if not rows:
        return None
    snapshot = rows[0]["snapshot"]
    _cache = (_now(), snapshot)
    return snapshot


def publish(notes: Optional[str] = None) -> dict:
    """Publish if anything changed. Returns {version, checksum, rule_count, published}."""
    res = database.get_supabase().rpc("publish_pc_ruleset", {"p_notes": notes}).execute()
    row = (res.data or [{}])[0]
    if row.get("published"):
        invalidate()
        logger.info("pc_ruleset.published", version=row.get("version"), rules=row.get("rule_count"))
    return row
