from contextlib import contextmanager, nullcontext
from email.message import EmailMessage
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import httpx
import jwt
from fastapi import HTTPException
from redis.exceptions import LockNotOwnedError

from api import email_routes, google_routes
from services import gmail_integration, google_oauth


def test_google_features_require_credentials(monkeypatch):
    monkeypatch.setattr(google_oauth.settings, "GOOGLE_OAUTH_CLIENT_ID", "")
    assert not google_oauth.enabled("signin")
    assert not google_oauth.enabled("gmail")


def test_google_signin_requests_identity_and_binds_browser(monkeypatch):
    monkeypatch.setattr(google_oauth.settings, "GOOGLE_OAUTH_CLIENT_ID", "fixture-client")
    monkeypatch.setattr(google_oauth.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "fixture-secret")
    callback = "https://localhost:8443/api/auth/google/callback"
    monkeypatch.setattr(google_oauth.settings, "GOOGLE_AUTH_REDIRECT_URI", callback)
    records = []
    monkeypatch.setattr(google_oauth, "put", lambda *args: records.append(args))

    url, binding = google_oauth.begin("signin")
    query = parse_qs(urlsplit(url).query)
    flow, state, saved_binding, session, ttl = records[0]
    assert (flow, saved_binding, ttl) == ("signin", binding, 600)
    assert query["redirect_uri"] == [callback]
    assert query["scope"] == ["openid email"]
    assert query["state"] == [state]
    assert query["nonce"] == [session["nonce"]]
    assert query["code_challenge_method"] == ["S256"]
    assert query["code_challenge"] != [session["verifier"]]


def test_gmail_rejects_invalid_raw_message():
    with pytest.raises(HTTPException) as result:
        gmail_integration._decode_message({"raw": "%%%"})
    assert result.value.status_code == 502


def test_gmail_history_404_reports_reconnect(monkeypatch):
    original = httpx.Client
    monkeypatch.setattr(gmail_integration.httpx, "Client", lambda **options: original(
        **options, transport=httpx.MockTransport(lambda _: httpx.Response(404))))
    with gmail_integration.gmail_get("fixture") as read:
        with pytest.raises(HTTPException, match="Reconnect Gmail") as result:
            read("/history", startHistoryId="10")
    assert result.value.status_code == 409


@pytest.mark.parametrize(("resume", "history", "expected"), [(False, "110", "100"), (True, "110", "110"), (True, "98", "100")])
def test_gmail_reconnect_only_moves_bookmark_forward_with_explicit_recovery(monkeypatch, resume, history, expected):
    mailbox = SimpleNamespace(google_sub="same", last_history_id="100", last_synced_at="previous")
    query = SimpleNamespace(first=lambda: mailbox)
    query.filter_by = lambda **_: query
    query.with_for_update = lambda: query
    db = SimpleNamespace(query=lambda _: query, commit=lambda: None)
    user = SimpleNamespace(id="owner", token_version=2)
    monkeypatch.setattr(google_oauth, "enabled", lambda _: True)
    monkeypatch.setattr(gmail_integration, "mailbox_lock", lambda _: nullcontext(True))
    monkeypatch.setattr(google_routes, "_finish", lambda *_: {
        "user_id": "owner", "tv": 2, "sub": "same", "email": "test@example.test",
        "refresh": "fixture", "history": history, "resume_from_now": resume,
    })
    assert google_routes.gmail_finish(None, None, None, db=db, user=user)["connected"]
    assert mailbox.last_history_id == expected
    assert mailbox.last_synced_at == (None if expected == "110" else "previous")


def test_gmail_reconnect_conflict_does_not_consume_ticket(monkeypatch):
    monkeypatch.setattr(google_oauth, "enabled", lambda _: True)
    monkeypatch.setattr(gmail_integration, "mailbox_lock", lambda _: nullcontext(False))
    monkeypatch.setattr(google_routes, "_finish", lambda *_: pytest.fail("ticket consumed while sync held the lock"))
    with pytest.raises(HTTPException) as result:
        google_routes.gmail_finish(None, None, None, db=None, user=SimpleNamespace(id="owner"))
    assert result.value.status_code == 409


def test_gmail_expired_lease_preserves_sync_exception(monkeypatch):
    def release():
        raise LockNotOwnedError("fixture lease expired")

    lock = SimpleNamespace(acquire=lambda: True, release=release)
    client = SimpleNamespace(lock=lambda *_a, **_kw: lock)
    monkeypatch.setattr(gmail_integration.Redis, "from_url", lambda *_a, **_kw: nullcontext(client))
    with pytest.raises(ValueError, match="fixture sync failed"):
        with gmail_integration.mailbox_lock("owner") as acquired:
            assert acquired
            raise ValueError("fixture sync failed")


def test_gmail_sync_preserves_page_boundary_and_rejects_cursor_regression(monkeypatch):
    history = [
        {"history": [{"id": "10"}, {"id": "11", "messagesAdded": [{"message": {"id": "one"}}]}],
         "nextPageToken": "second", "historyId": "99"},
        {"history": [{"id": "11", "messagesAdded": [{"message": {"id": "one"}}, {"message": {"id": "two"}}]}],
         "historyId": "12"},
        {"history": [{"id": "13"}], "historyId": "12"},
    ]
    calls = []

    @contextmanager
    def gmail_get(_):
        def read(path, **params):
            calls.append((path, params))
            if path == "/history":
                return history.pop(0)
            if path.endswith("/two"):
                raise HTTPException(404)
            return {"raw": "aGk"}
        yield read

    queued = []
    monkeypatch.setattr(gmail_integration, "gmail_get", gmail_get)
    monkeypatch.setattr(gmail_integration, "_refresh_token", lambda _: "fixture")
    monkeypatch.setattr(google_oauth, "provider_token", lambda _: {"access_token": "fixture"})
    monkeypatch.setattr(gmail_integration, "collect_email", lambda *_: "collected")
    def queue_background(email_id, *_, background):
        assert background is True
        queued.append(email_id)
        return {}

    monkeypatch.setattr(email_routes, "_queue", queue_background)
    db = SimpleNamespace(commit=lambda: None)
    mailbox = SimpleNamespace(last_history_id="10", encrypted_refresh_token="fixture",
                              google_sub="fixture", email_address="test@example.test")
    user = SimpleNamespace(id="owner")
    result = gmail_integration.sync_mailbox(db, mailbox, user)
    assert mailbox.last_history_id == "12"
    assert result == {"status": "synced", "messages": 1, "oversized": 0, "removed": 1, "more_pending": False}
    assert calls[2][1]["pageToken"] == "second"
    assert calls[2][1]["startHistoryId"] == "10"
    assert queued == ["collected"]
    with pytest.raises(HTTPException, match="older history cursor"):
        gmail_integration.sync_mailbox(db, mailbox, user)
    assert mailbox.last_history_id == "12"


def test_google_jwks_does_not_use_environment_proxy(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://invalid.example:1")
    original = httpx.Client

    def client(**options):
        assert options == {"timeout": 5, "trust_env": False}

        def respond(request):
            assert str(request.url) == google_oauth.JWKS_URI
            return httpx.Response(200, json={"keys": [{"kty": "oct", "kid": "fixture", "k": "ZmFrZQ"}]})

        return original(**options, transport=httpx.MockTransport(respond))

    monkeypatch.setattr(google_oauth.httpx, "Client", client)
    assert isinstance(google_oauth.GoogleJWKClient(google_oauth.JWKS_URI, timeout=5).fetch_data(), jwt.PyJWKSet)


def test_gmail_sync_checkpoints_only_completed_history_ids(monkeypatch):
    clock = [0]
    paths = []

    @contextmanager
    def gmail_get(_):
        def read(path, **params):
            paths.append(path)
            if path == "/history":
                return {"history": [
                    {"id": "11"},
                    {"id": "12", "messagesAdded": [{"message": {"id": "one"}}, {"message": {"id": "two"}}]},
                ], "historyId": "25"}
            clock[0] = 71
            return {"raw": "aGk"}
        yield read

    monkeypatch.setattr(gmail_integration.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(gmail_integration, "gmail_get", gmail_get)
    monkeypatch.setattr(gmail_integration, "_refresh_token", lambda _: "fixture")
    monkeypatch.setattr(google_oauth, "provider_token", lambda _: {"access_token": "fixture"})
    monkeypatch.setattr(gmail_integration, "collect_email", lambda *_: "collected")
    monkeypatch.setattr(email_routes, "_queue", lambda *_, **_options: {})
    db = SimpleNamespace(commit=lambda: None)
    mailbox = SimpleNamespace(last_history_id="10", encrypted_refresh_token="fixture",
                              google_sub="fixture", email_address="test@example.test")
    result = gmail_integration.sync_mailbox(db, mailbox, SimpleNamespace(id="owner"))
    assert paths == ["/history", "/messages/one"]
    assert mailbox.last_history_id == "11"
    assert result["more_pending"] is True


@pytest.mark.asyncio
async def test_email_upload_checks_type_and_size_before_collection(monkeypatch):
    monkeypatch.setattr(gmail_integration, "MAX_MESSAGE", 3)

    async def chunks():
        yield b"12"
        yield b"34"

    user = SimpleNamespace(id="owner", email="owner@example.test")
    request = SimpleNamespace(headers={"content-type": "text/plain"}, stream=chunks)
    with pytest.raises(HTTPException) as result:
        await email_routes.upload_email(request, db=None, current_user=user)
    assert result.value.status_code == 415
    request.headers["content-type"] = "message/rfc822"
    with pytest.raises(HTTPException) as result:
        await email_routes.upload_email(request, db=None, current_user=user)
    assert result.value.status_code == 413


@pytest.mark.asyncio
async def test_email_upload_queues_scoped_collection(monkeypatch):
    async def chunks():
        yield b"Subject: fixture\r\n\r\nhello"

    user = SimpleNamespace(id="owner", email="owner@example.test")
    request = SimpleNamespace(headers={"content-type": "message/rfc822"}, stream=chunks)
    db = object()

    def collect(raw, user_id, email, source):
        assert (raw, user_id, email, source) == (b"Subject: fixture\r\n\r\nhello", user.id, user.email, "upload")
        return "fixture"

    def queue(email_id, owner, session, *, reservation):
        assert (email_id, owner, session) == ("fixture", user, db)
        assert callable(reservation)
        return {"email_id": email_id}

    monkeypatch.setattr(gmail_integration, "collect_email", collect)
    monkeypatch.setattr(email_routes, "_queue", queue)
    assert await email_routes.upload_email(request, db=db, current_user=user) == {"email_id": "fixture"}


def test_gmail_collection_parses_multipart_message_and_attachment(monkeypatch, tmp_path):
    monkeypatch.setattr(gmail_integration.settings, "EMAIL_SHARED_DIR", str(tmp_path))
    message = EmailMessage()
    message["From"] = "sender@example.test"
    message["To"] = "owner@example.test"
    message["Subject"] = "Local attachment fixture"
    message.set_content("Harmless attachment fixture.")
    message.add_attachment(b"harmless", maintype="application", subtype="octet-stream", filename="fixture.txt")
    raw = message.as_bytes()
    email_id = gmail_integration.collect_email(raw, "owner", "owner@example.test", "gmail:fixture")
    folder = tmp_path / "emails" / email_id
    assert (folder / "parsed.json").is_file()
    assert (folder / "attachments" / "fixture.txt").read_bytes() == b"harmless"
    assert gmail_integration.collect_email(raw, "owner", "owner@example.test", "gmail:fixture") == email_id
def test_gmail_scheduler_rotates_past_unsynced_mailboxes(monkeypatch):
    from contextlib import nullcontext

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from database.models import Base, ConnectedMailbox, User
    from tasks import gmail_sync

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        for index in range(50):
            user_id = f"user-{index:02d}"
            db.add(User(id=user_id, email=f"{user_id}@example.test", hashed_password="fixture",
                        is_active=index != 24))
            db.add(ConnectedMailbox(user_id=user_id, google_sub=user_id, email_address=f"{user_id}@example.test",
                                    encrypted_refresh_token="fixture", last_history_id="1"))
        db.commit()
        monkeypatch.setattr(gmail_sync, "get_db_session", lambda: nullcontext(db))
        first = gmail_sync._next_mailboxes(None)
        second = gmail_sync._next_mailboxes(first[-1][0])
        assert len(first) == len(second) == 25
        assert second[-1] == first[0]
        assert len(set(first + second)) == 49
        assert ("user-24",) not in first + second
