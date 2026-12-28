"""Bounded per-user Gmail collection on the existing default queue."""
import logging

from fastapi import HTTPException
from redis import Redis, RedisError

from celery_worker import celery
from config import settings
from database.database import get_db_session
from database.models import ConnectedMailbox, User
from services import google_oauth
from services.gmail_integration import mailbox_lock, sync_mailbox

logger = logging.getLogger(__name__)
_SCHEDULE_CURSOR = "scythe:gmail:schedule:cursor"
_SCHEDULE_BATCH_SIZE = 25


@celery.task(name="tasks.gmail_sync", soft_time_limit=105, time_limit=120)
def gmail_sync_task(user_id: str):
    if not google_oauth.enabled("gmail"):
        return {"status": "disabled"}
    try:
        with mailbox_lock(user_id) as acquired:
            if not acquired:
                return {"status": "already_running"}
            with get_db_session() as db:
                mailbox = db.get(ConnectedMailbox, user_id)
                user = db.get(User, user_id)
                if mailbox is None or user is None or not user.is_active:
                    return {"status": "unavailable"}
                return sync_mailbox(db, mailbox, user)
    except HTTPException as exc:
        logger.warning("Gmail sync unavailable (HTTP %s)", exc.status_code)
        return {"status": "unavailable", "provider_status": exc.status_code}


@celery.task(name="tasks.gmail_schedule", time_limit=30)
def gmail_schedule_task():
    if not google_oauth.enabled("gmail"):
        return
    try:
        with mailbox_lock("scheduler") as acquired:
            if not acquired:
                return
            with Redis.from_url(settings.REDIS_SECURITY_URL, socket_connect_timeout=2,
                                socket_timeout=2, decode_responses=True) as client:
                cursor = client.get(_SCHEDULE_CURSOR)
                for (user_id,) in _next_mailboxes(cursor):
                    gmail_sync_task.apply_async(args=[user_id], queue="default", expires=115)
                    client.set(_SCHEDULE_CURSOR, user_id)
    except (RedisError, HTTPException):
        logger.warning("Gmail scheduling coordination is unavailable")


def _next_mailboxes(cursor):
    """Rotate through active mailboxes even when individual syncs fail."""
    with get_db_session() as db:
        query = (
            db.query(ConnectedMailbox.user_id)
            .join(User, User.id == ConnectedMailbox.user_id)
            .filter(User.is_active.is_(True))
            .order_by(ConnectedMailbox.user_id)
        )
        if not cursor:
            return query.limit(_SCHEDULE_BATCH_SIZE).all()
        rows = query.filter(ConnectedMailbox.user_id > cursor).limit(_SCHEDULE_BATCH_SIZE).all()
        remaining = _SCHEDULE_BATCH_SIZE - len(rows)
        if remaining:
            rows.extend(query.filter(ConnectedMailbox.user_id <= cursor).limit(remaining).all())
        return rows
