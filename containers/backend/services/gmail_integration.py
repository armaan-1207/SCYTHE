"""Bounded Gmail read-only intake through the existing v10 email pipeline."""
import base64
import binascii
import hashlib
import json
import logging
import re
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx
from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from redis import Redis
from redis.exceptions import RedisError

from config import settings
from services import google_oauth as google

MAX_MESSAGE = 25 * 1024 * 1024
MAX_RESPONSE = 36 * 1024 * 1024
MESSAGE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
logger = logging.getLogger(__name__)


@contextmanager
def mailbox_lock(user_id):
    with Redis.from_url(settings.REDIS_SECURITY_URL, socket_connect_timeout=2, socket_timeout=2) as client:
        lock = client.lock(f"gmail-sync:{user_id}", timeout=150, blocking=False)
        try:
            acquired = lock.acquire()
        except RedisError:
            raise HTTPException(503, "Gmail operation coordination is unavailable.") from None
        try:
            yield acquired
        finally:
            if acquired:
                try:
                    lock.release()
                except RedisError:
                    # The lease may have expired, or Redis may have gone away.
                    # Never mask the original result and never delete another lease.
                    logger.warning("Could not release Gmail mailbox lease")


def validate_history_id(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,40}", value):
        raise HTTPException(502, "Gmail returned an invalid history cursor.")
    return value


@contextmanager
def gmail_get(access: str):
    with httpx.Client(timeout=8, trust_env=False, headers={"Authorization": f"Bearer {access}"}) as client:
        def read(path: str, **params) -> dict:
            limit = MAX_RESPONSE if path.startswith("/messages/") else 1024 * 1024
            try:
                with client.stream("GET", google.GMAIL + path, params=params) as response:
                    if path == "/history" and response.status_code == 404:
                        raise HTTPException(409, "Gmail history expired. Use Reconnect Gmail to resume from now.")
                    if path.startswith("/messages/") and response.status_code == 404:
                        raise HTTPException(404, "Gmail message is no longer available.")
                    response.raise_for_status()
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        if len(body) + len(chunk) > limit:
                            raise HTTPException(413, "Gmail message exceeds the collection limit.")
                        body.extend(chunk)
                value = json.loads(body)
                if not isinstance(value, dict):
                    raise ValueError
                return value
            except (httpx.HTTPError, ValueError):
                raise HTTPException(502, "Gmail API request failed.") from None
        yield read


def _refresh_token(encrypted: str) -> str:
    try:
        return google.cipher().decrypt(encrypted.encode("ascii")).decode("utf-8")
    except (ValueError, InvalidToken, UnicodeError):
        raise HTTPException(503, "Gmail token storage is unavailable.") from None


def revoke_gmail(encrypted: str) -> bool:
    try:
        token = _refresh_token(encrypted)
        with httpx.Client(timeout=8, trust_env=False) as client:
            response = client.post("https://oauth2.googleapis.com/revoke", data={"token": token})
        return response.is_success
    except (httpx.HTTPError, HTTPException):
        return False


def collect_email(raw: bytes, user_id: str, email_address: str, source: str) -> str:
    """Publish the complete owner-scoped collection atomically."""
    from email_engine import attachment_handler, parser, url_extraction

    if not raw or len(raw) > MAX_MESSAGE:
        raise HTTPException(413, "Email must be between 1 byte and 25 MiB.")
    digest = hashlib.sha256(f"{user_id}:{source}:".encode() + raw).hexdigest()
    root = Path(settings.EMAIL_SHARED_DIR)
    final = root / "emails" / digest
    final.parent.mkdir(parents=True, exist_ok=True)
    if final.is_dir():
        return digest
    with tempfile.TemporaryDirectory(prefix=".email-stage-", dir=root) as stage:
        parser.parse_and_save(digest, raw, stage, owner_email=email_address, owner_user_id=user_id)
        url_extraction.extract_and_save(email_id=digest, raw_bytes=raw, shared_dir=stage)
        attachment_handler.extract_and_save(email_id=digest, raw_bytes=raw, shared_dir=stage)
        try:
            (Path(stage) / "emails" / digest).rename(final)
        except OSError:
            if not final.is_dir():
                raise
    return digest


def _decode_message(result: dict) -> bytes:
    value = result.get("raw")
    if not isinstance(value, str):
        raise HTTPException(502, "Gmail did not return message data.")
    if len(value) > ((MAX_MESSAGE + 2) // 3) * 4:
        raise HTTPException(413, "Gmail message exceeds the collection limit.")
    try:
        raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        raise HTTPException(502, "Gmail returned invalid message data.") from None
    if len(raw) > MAX_MESSAGE:
        raise HTTPException(413, "Gmail message exceeds the collection limit.")
    return raw


def sync_mailbox(db, mailbox, user) -> dict:
    from api.email_routes import _queue

    deadline = time.monotonic() + 70
    token = google.provider_token({"grant_type": "refresh_token",
                                  "refresh_token": _refresh_token(mailbox.encrypted_refresh_token)})
    access = token.get("access_token")
    if not isinstance(access, str) or not access:
        raise HTTPException(502, "Gmail returned no access token.")
    start = cursor = last_id = mailbox.last_history_id
    count = oversized = removed = 0
    seen = set()
    seen_tokens = set()
    page_token = None
    more_pending = True
    with gmail_get(access) as read:
        for _ in range(4):
            if time.monotonic() >= deadline:
                break
            params = {"pageToken": page_token} if page_token else {}
            result = read("/history", startHistoryId=start, historyTypes="messageAdded",
                          maxResults=50, labelId="INBOX", **params)
            entries = result.get("history", [])
            if not isinstance(entries, list):
                raise HTTPException(502, "Gmail returned invalid history data.")
            for entry in entries:
                entry_id = validate_history_id(entry.get("id") if isinstance(entry, dict) else None)
                if int(entry_id) < int(last_id):
                    raise HTTPException(502, "Gmail returned an out-of-order history cursor.")
                if int(entry_id) == int(start):
                    continue  # An inclusive replay of the stored bookmark.
                if int(entry_id) > int(last_id):
                    cursor, last_id = last_id, entry_id
                if time.monotonic() >= deadline:
                    break
                items = entry.get("messagesAdded", [])
                if not isinstance(items, list):
                    raise HTTPException(502, "Gmail returned invalid history data.")
                for item in items:
                    message = item.get("message") if isinstance(item, dict) else None
                    message_id = message.get("id") if isinstance(message, dict) else None
                    if not isinstance(message_id, str) or not MESSAGE_ID.fullmatch(message_id):
                        raise HTTPException(502, "Gmail returned an invalid message identifier.")
                    if message_id in seen:
                        continue
                    if time.monotonic() >= deadline:
                        break
                    try:
                        raw = _decode_message(read(f"/messages/{message_id}", format="raw"))
                    except HTTPException as exc:
                        if exc.status_code == 413:
                            oversized += 1
                        elif exc.status_code == 404:
                            removed += 1
                        else:
                            raise
                    else:
                        email_id = collect_email(raw, user.id, mailbox.email_address, f"gmail:{mailbox.google_sub}")
                        if not _queue(email_id, user, db, background=True).get("duplicate"):
                            count += 1
                    seen.add(message_id)
                else:
                    continue
                break
            else:
                next_token = result.get("nextPageToken")
                if next_token is None:
                    high_water = validate_history_id(result.get("historyId"))
                    if int(high_water) < int(last_id):
                        raise HTTPException(502, "Gmail returned an older history cursor.")
                    cursor = high_water
                    more_pending = False
                    break
                if not isinstance(next_token, str) or not 1 <= len(next_token) <= 2048 or next_token in seen_tokens:
                    raise HTTPException(502, "Gmail returned an invalid history page token.")
                seen_tokens.add(next_token)
                page_token = next_token
                continue
            break
        # A truncated response replays the last ID, including any boundary duplicates.
        mailbox.last_history_id = cursor
        mailbox.last_synced_at = datetime.now(timezone.utc)
        db.commit()
    return {"status": "synced", "messages": count, "oversized": oversized,
            "removed": removed, "more_pending": more_pending}
