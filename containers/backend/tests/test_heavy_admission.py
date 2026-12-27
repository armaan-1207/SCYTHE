"""Admission contract checks for the v10 heavy request paths."""

from concurrent.futures import Future
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from redis import RedisError

from services import heavy_admission


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(heavy_admission.settings, "ENVIRONMENT", "staging")
    client = MagicMock()
    client.__enter__.return_value = client
    client.zrange.return_value = []
    client.eval.return_value = (0, 0)
    monkeypatch.setattr(heavy_admission.Redis, "from_url", lambda *args, **kwargs: client)
    return client


@pytest.mark.parametrize(("status", "seconds"), [(429, 11), (503, 5)])
def test_admission_rejection_includes_retry_after(client, status, seconds):
    client.eval.return_value = (status, seconds)
    with pytest.raises(HTTPException) as caught:
        with heavy_admission.admit_heavy_scan("owner", None):
            pytest.fail("rejected requests cannot enqueue")
    assert caught.value.status_code == status
    assert caught.value.headers["Retry-After"] == str(seconds)


def test_admission_fails_closed_on_store_failure(client):
    client.eval.side_effect = RedisError("offline")
    with pytest.raises(HTTPException) as caught:
        with heavy_admission.admit_heavy_scan("owner", None):
            pytest.fail("failed capacity checks cannot enqueue")
    assert caught.value.status_code == 503


def test_admission_holds_job_slot_after_response(client):
    with heavy_admission.admit_heavy_scan("owner", None) as retain:
        retain("scan-id")
    assert client.eval.call_args.args[-1] == "scan:scan-id:owner"
    assert client.eval.call_args.args[0] == heavy_admission._BIND


def test_admission_frees_failed_request_slot(client):
    with pytest.raises(ValueError):
        with heavy_admission.admit_heavy_scan("owner", None):
            raise ValueError("invalid payload")
    pipeline = client.pipeline.return_value.__enter__.return_value
    pipeline.execute.assert_called_once()
    assert pipeline.zrem.call_count == 3
    assert pipeline.zrem.call_args.args[0] == "scythe:heavy-admission:quota:interactive:owner"


def test_mailbox_daily_quota_is_separate_but_shares_outstanding_limits(client):
    with heavy_admission.admit_heavy_scan("owner", None, background=True):
        claim = client.eval.call_args.args
        assert claim[2:5] == (
            heavy_admission._ACTIVE_KEY,
            "scythe:heavy-admission:quota:mailbox:owner",
            heavy_admission._USER_ACTIVE_PREFIX + "owner",
        )


def test_timed_out_running_capture_holds_admission_until_finished(client):
    pending = []
    capture = Future()
    assert capture.set_running_or_notify_cancel()
    with pytest.raises(TimeoutError):
        with heavy_admission.admit_heavy_scan("owner", None, pending_capture=pending):
            pending.append(capture)
            raise TimeoutError
    client.pipeline.assert_not_called()
    capture.set_result(None)
    pipeline = client.pipeline.return_value.__enter__.return_value
    assert pipeline.zrem.call_count == 3
    pipeline.execute.assert_called_once()
