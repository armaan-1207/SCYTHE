"""Bounded admission for the v10 heavy scan entry points."""

import logging
from contextlib import contextmanager
from uuid import uuid4

from fastapi import HTTPException
from redis import Redis, RedisError
from sqlalchemy.exc import SQLAlchemyError

from config import settings
from database.models import Scan

logger = logging.getLogger(__name__)
_ACTIVE_KEY = "scythe:heavy-admission:active"
_USER_ACTIVE_PREFIX = _ACTIVE_KEY + ":user:"
_LEASE_SECONDS = 3600
_QUOTA_SECONDS = 86400
_BIND = """
local expires = redis.call('ZSCORE', KEYS[1], ARGV[1])
if expires then
    redis.call('ZADD', KEYS[1], expires, ARGV[2])
    redis.call('ZADD', KEYS[2], expires, ARGV[2])
end
redis.call('ZREM', KEYS[1], ARGV[1])
redis.call('ZREM', KEYS[2], ARGV[1])
"""

# Redis server time prevents host clock differences from extending leases.
_CLAIM = """
local now = tonumber(redis.call('TIME')[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', now)
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
if redis.call('ZCARD', KEYS[2]) >= tonumber(ARGV[1]) then
    local oldest = redis.call('ZRANGE', KEYS[2], 0, 0, 'WITHSCORES')
    return {429, math.max(1, tonumber(oldest[2]) - now)}
end
if redis.call('ZCARD', KEYS[3]) >= tonumber(ARGV[6]) then
    return {429, 5}
end
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then
    return {503, 5}
end
redis.call('ZADD', KEYS[2], now + tonumber(ARGV[3]), ARGV[5])
redis.call('EXPIRE', KEYS[2], ARGV[3])
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[4]), ARGV[5])
redis.call('ZADD', KEYS[3], now + tonumber(ARGV[4]), ARGV[5])
redis.call('EXPIRE', KEYS[3], ARGV[4])
return {0, 0}
"""


def _remove_completed(client, db):
    # A bound lease uses the persisted scan ID. Unbound space is reserved by
    # requests still validating, capturing, or dispatching their work.
    entries = [member.split(":", 2)[1:] for member in client.zrange(_ACTIVE_KEY, 0, -1)
               if member.startswith("scan:")]
    if not entries:
        return
    from tasks.job_reconciliation import RUNNING_STATUSES

    outstanding = {row.id for row in db.query(Scan.id).filter(
        Scan.id.in_([scan_id for scan_id, _ in entries]), Scan.status.in_(RUNNING_STATUSES)
    ).all()}
    completed = [(f"scan:{scan_id}:{owner_id}", _USER_ACTIVE_PREFIX + owner_id)
                 for scan_id, owner_id in entries if scan_id not in outstanding]
    if completed:
        with client.pipeline() as pipeline:
            for member, owner_key in completed:
                pipeline.zrem(_ACTIVE_KEY, member)
                pipeline.zrem(owner_key, member)
            pipeline.execute()


def _admission_client():
    return Redis.from_url(settings.REDIS_SECURITY_URL, socket_connect_timeout=2, socket_timeout=2,
                          decode_responses=True)


def _release_request(client, key, user_active, quota):
    with client.pipeline() as pipeline:
        pipeline.zrem(_ACTIVE_KEY, key)
        pipeline.zrem(user_active, key)
        pipeline.zrem(quota, key)
        pipeline.execute()


@contextmanager
def admit_heavy_scan(user_id, db, *, background=False, pending_capture=None):
    """Retain a queued scan or wait to release a timed-out capture's reservation."""
    if not settings.is_production:
        yield lambda _scan_id: None
        return

    key = "request:" + uuid4().hex
    operation = "mailbox" if background else "interactive"
    quota = f"scythe:heavy-admission:quota:{operation}:{user_id}"
    user_active = f"{_USER_ACTIVE_PREFIX}{user_id}"
    scan_id = None

    def retain(accepted_scan_id):
        nonlocal scan_id
        scan_id = accepted_scan_id

    def release_after_capture(_future):
        try:
            with _admission_client() as cleanup_client:
                _release_request(cleanup_client, key, user_active, quota)
        except RedisError:
            logger.warning("Could not release a completed capture reservation")

    with _admission_client() as client:
        try:
            _remove_completed(client, db)
            response, retry = client.eval(_CLAIM, 3, _ACTIVE_KEY, quota, user_active,
                                          settings.HEAVY_SCAN_DAILY_PER_USER, settings.HEAVY_SCAN_MAX_OUTSTANDING,
                                          _QUOTA_SECONDS, _LEASE_SECONDS, key,
                                          settings.HEAVY_SCAN_MAX_OUTSTANDING_PER_USER)
        except (RedisError, SQLAlchemyError):
            raise HTTPException(503, "Scan admission is unavailable. Try again shortly.",
                                headers={"Retry-After": "5"}) from None
        if response:
            detail = "Your heavy scan limit has been reached." if response == 429 else "Heavy scan capacity is full."
            raise HTTPException(response, detail, headers={"Retry-After": str(retry)})
        try:
            yield retain
        finally:
            try:
                if scan_id:
                    client.eval(_BIND, 2, _ACTIVE_KEY, user_active, key, f"scan:{scan_id}:{user_id}")
                elif pending_capture:
                    pending_capture[0].add_done_callback(release_after_capture)
                else:
                    _release_request(client, key, user_active, quota)
            except RedisError:
                # The reservation expires if the request or Redis connection is lost.
                logger.warning("Could not settle a heavy scan admission reservation")
