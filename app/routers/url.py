"""
URL shortener endpoints.

Route ordering matters in FastAPI — routes are matched in registration order.
We register /stats/{short_code} BEFORE /{short_code} so the literal prefix
"stats" is not accidentally consumed by the catch-all redirect route.

Phase 2 additions
-----------------
GET /{short_code} now implements the full cache-aside pattern:
    1. Redis GET        — sub-millisecond on HIT (no MySQL read at all)
    2. MySQL SELECT     — only on cache MISS (indexed short_code lookup)
    3. Redis SETEX      — populate cache for next request (lazy loading)
    4. X-Cache header   — HIT or MISS, visible in Postman / curl / browser devtools

POST /shorten eagerly populates Redis after creation so the first GET is a HIT.
On every redirect, latency is recorded to Redis lists for /metrics/latency.

Phase 3 additions
-----------------
POST /shorten now enforces a per-IP sliding window rate limit via
rate_limit_dependency. Rejected requests receive HTTP 429 with:
    - X-RateLimit-Limit / Remaining / Window / Reset headers
    - Retry-After: {window_seconds}
All /shorten responses (pass AND fail) include X-RateLimit-* headers.

Phase 4 additions
-----------------
GET /{short_code} now publishes a structured click event to RabbitMQ after
serving the redirect. The event is consumed asynchronously by worker/consumer.py
which writes rich analytics (timestamp, user_agent, referrer, ip_hash) to MongoDB.
The publish is fire-and-forget: any RabbitMQ error is logged and swallowed;
the redirect always succeeds even if the analytics pipeline is unavailable.
"""

import logging
import time
from datetime import datetime, timezone
from typing import Optional, Union

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app import cache as url_cache
from app import publisher as click_publisher
from app.config import settings
from app.crud import (
    create_short_url,
    get_url_by_short_code,
    increment_click_count,
    to_naive_utc,
)
from app.database import SessionLocal, get_db
from app.dependencies import rate_limit_dependency
from app.limiter import get_client_ip
from app.schemas import ShortenRequest, ShortenResponse, URLStatsResponse

logger = logging.getLogger(__name__)
router = APIRouter()


def _is_expired(expires_at: Optional[Union[datetime, str]]) -> bool:
    """Return True if expires_at is present and earlier than current UTC time."""
    if expires_at is None:
        return False
    if isinstance(expires_at, str):
        try:
            expires_at = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        except ValueError:
            return False
    expiry_utc = to_naive_utc(expires_at)
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    return expiry_utc is not None and expiry_utc < now_naive


def _cache_url_if_active(
    short_code: str,
    url_id: int,
    long_url: str,
    expires_at: Optional[datetime],
) -> None:
    """Populate Redis cache with a TTL capped to the URL's expiry time."""
    expiry_utc = to_naive_utc(expires_at)
    ttl = settings.redis_ttl_seconds
    if expiry_utc is not None:
        now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
        remaining = int((expiry_utc - now_naive).total_seconds())
        if remaining <= 0:
            url_cache.delete_cached_url(short_code)
            return
        ttl = max(1, min(ttl, remaining))

    url_cache.set_cached_url(
        short_code=short_code,
        url_id=url_id,
        long_url=long_url,
        ttl_seconds=ttl,
        expires_at=expiry_utc,
    )


def _increment_click_count_bg(url_id: int) -> None:
    """Increment SQL click_count in a background task so redirects don't block."""
    db = SessionLocal()
    try:
        increment_click_count(db, url_id)
    except Exception as exc:
        logger.warning("Background click_count increment failed for id=%s: %s", url_id, exc)
    finally:
        db.close()


# ── POST /shorten ──────────────────────────────────────────────────────────────

@router.post(
    "/shorten",
    response_model=ShortenResponse,
    status_code=201,
    summary="Shorten a URL",
    description=(
        "Accepts a long URL and returns a short code. "
        "Idempotent: submitting the same URL twice returns the same short code. "
        "Phase 2: eagerly cached in Redis so the first GET is a HIT. "
        "Phase 3: rate-limited per IP (sliding window). Returns 429 when exceeded."
    ),
)
def shorten_url(
    payload: ShortenRequest,
    db: Session = Depends(get_db),
    _rl: None = Depends(rate_limit_dependency),  # Phase 3: rate limit enforcement
) -> ShortenResponse:
    long_url = str(payload.url)
    url_obj, created = create_short_url(db, long_url, payload.expires_at)

    # Phase 2: Eager cache population (respecting expires_at if set)
    _cache_url_if_active(
        short_code=url_obj.short_code,
        url_id=url_obj.id,
        long_url=url_obj.long_url,
        expires_at=url_obj.expires_at,
    )

    return ShortenResponse(
        short_code=url_obj.short_code,
        short_url=f"{settings.base_url}/{url_obj.short_code}",
        long_url=url_obj.long_url,
        created=created,
    )


# ── GET /stats/{short_code} ────────────────────────────────────────────────────
# Registered BEFORE /{short_code} to prevent the catch-all consuming "stats"

@router.get(
    "/stats/{short_code}",
    response_model=URLStatsResponse,
    summary="Get click stats for a short code",
)
def get_stats(
    short_code: str,
    db: Session = Depends(get_db),
) -> URLStatsResponse:
    # Stats always come from MySQL (source of truth), not the cache
    url_obj = get_url_by_short_code(db, short_code)
    if not url_obj:
        raise HTTPException(
            status_code=404,
            detail=f"Short code '{short_code}' not found.",
        )

    return URLStatsResponse(
        short_code=url_obj.short_code,
        long_url=url_obj.long_url,
        click_count=url_obj.click_count,
        created_at=url_obj.created_at,
        expires_at=url_obj.expires_at,
    )


# ── GET /{short_code} — cache-aside redirect ───────────────────────────────────
# MUST be the last route — it is a catch-all single-segment path

@router.get(
    "/{short_code}",
    status_code=307,
    summary="Redirect to original URL",
    responses={
        307: {"description": "Redirect to the original URL"},
        404: {"description": "Short code not found"},
        410: {"description": "Short URL has expired"},
    },
)
def redirect_url(
    short_code: str,
    request: Request,          # Phase 4: needed for User-Agent, Referer, IP
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    # ── Step 1: Redis lookup (cache-aside) ─────────────────────────────────────
    t_redis = time.perf_counter()
    cached = url_cache.get_cached_url(short_code)
    redis_ms = (time.perf_counter() - t_redis) * 1000

    if cached:
        # Enforce expiry even on a cache HIT
        if _is_expired(cached.get("expires_at")):
            url_cache.delete_cached_url(short_code)
            raise HTTPException(
                status_code=410,
                detail="This short URL has expired.",
            )

        # ── CACHE HIT ──────────────────────────────────────────────────────────
        # The cached value contains {"id": int, "url": str} — no MySQL SELECT.
        # Click counter increment runs in BackgroundTasks so redirect stays fast.
        url_cache.record_latency(hit=True, latency_ms=redis_ms)
        background_tasks.add_task(_increment_click_count_bg, cached["id"])

        # Phase 4: publish click event to RabbitMQ for async MongoDB analytics
        click_publisher.publish_click_event(
            short_code=short_code,
            long_url=cached["url"],
            user_agent=request.headers.get("User-Agent", ""),
            referrer=request.headers.get("Referer", ""),
            ip=get_client_ip(request),
        )

        response = RedirectResponse(url=cached["url"], status_code=307)
        response.headers["X-Cache"] = "HIT"
        return response

    # ── Step 2: Cache MISS — query MySQL ──────────────────────────────────────
    t_db = time.perf_counter()
    url_obj = get_url_by_short_code(db, short_code)
    db_ms = (time.perf_counter() - t_db) * 1000
    total_ms = redis_ms + db_ms  # full miss cost = Redis check + MySQL read

    if not url_obj:
        raise HTTPException(
            status_code=404,
            detail=f"Short code '{short_code}' not found.",
        )

    # Expiry check (normalized to UTC)
    if _is_expired(url_obj.expires_at):
        url_cache.delete_cached_url(short_code)  # evict stale entry if present
        raise HTTPException(
            status_code=410,
            detail="This short URL has expired.",
        )

    # ── Step 3: Populate cache for the next request (lazy loading) ─────────────
    _cache_url_if_active(
        short_code=short_code,
        url_id=url_obj.id,
        long_url=url_obj.long_url,
        expires_at=url_obj.expires_at,
    )

    url_cache.record_latency(hit=False, latency_ms=total_ms)
    background_tasks.add_task(_increment_click_count_bg, url_obj.id)

    # Phase 4: publish click event to RabbitMQ for async MongoDB analytics
    click_publisher.publish_click_event(
        short_code=short_code,
        long_url=url_obj.long_url,
        user_agent=request.headers.get("User-Agent", ""),
        referrer=request.headers.get("Referer", ""),
        ip=get_client_ip(request),
    )

    response = RedirectResponse(url=url_obj.long_url, status_code=307)
    response.headers["X-Cache"] = "MISS"
    return response
