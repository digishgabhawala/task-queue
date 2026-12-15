"""Machine (service) API keys: apps like linkedin-content-agent read worker
status with a revocable key, never with a human admin's browser session."""
import hashlib
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app import auth
from app.config import DEMO_REEL_PRODUCER_IDENTITY, WAITLESS_PRODUCER_IDENTITY, Settings
from app.main import app

RAW_KEY = "tq_test_linkedin_key_0123456789"
HASH = hashlib.sha256(RAW_KEY.encode()).hexdigest()
DEMO_REEL_RAW_KEY = "tq_test_demo_reel_key_0123456789"
DEMO_REEL_HASH = hashlib.sha256(DEMO_REEL_RAW_KEY.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _clean_tables():
    """Auth checks run before any database access."""
    yield


def _probe_app():
    probe = FastAPI()

    @probe.get("/probe")
    def probe_route(user: auth.AuthUser = Depends(auth.require_admin_or_service)):
        return {"id": user.id, "email": user.email}
    return TestClient(probe)


def _producer_probe_app():
    probe = FastAPI()

    @probe.get("/probe")
    def probe_route(user: auth.AuthUser = Depends(auth.require_producer)):
        return {"id": user.id, "email": user.email}
    return TestClient(probe)


def _enable(monkeypatch, keys=f"linkedin-content-agent:{HASH}"):
    monkeypatch.setattr(auth.settings, "auth_enabled", True)
    monkeypatch.setattr(auth.settings, "supabase_publishable_key", "sb_publishable_test")
    monkeypatch.setattr(auth.settings, "auth_admin_emails", "admin@example.com")
    monkeypatch.setattr(auth.settings, "service_api_keys", keys)
    monkeypatch.setattr(auth.settings, "demo_reel_producer_api_key_hash", "")
    monkeypatch.setattr(auth.settings, "waitless_producer_api_key_hash", "")


def test_valid_service_key_identifies_the_app(monkeypatch):
    _enable(monkeypatch)
    resp = _probe_app().get("/probe", headers={"X-API-Key": RAW_KEY})
    assert resp.status_code == 200
    assert resp.json()["id"] == "producer:linkedin-content-agent"


def test_wrong_service_key_is_rejected(monkeypatch):
    _enable(monkeypatch)
    resp = _probe_app().get("/probe", headers={"X-API-Key": "not-the-key"})
    assert resp.status_code == 401


def test_without_a_key_the_admin_login_still_works(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(auth, "_fetch_supabase_user", AsyncMock(
        return_value={"id": "u1", "email": "admin@example.com"}))
    assert _probe_app().get("/probe").status_code == 401
    resp = _probe_app().get("/probe", headers={"Authorization": "Bearer valid-token"})
    assert resp.status_code == 200 and resp.json()["email"] == "admin@example.com"


def test_revoked_key_no_longer_works(monkeypatch):
    _enable(monkeypatch, keys="")  # key removed from SERVICE_API_KEYS
    assert _probe_app().get("/probe", headers={"X-API-Key": RAW_KEY}).status_code == 401


def test_demo_reel_key_is_absent_by_default(monkeypatch):
    _enable(monkeypatch, keys="")
    resp = _producer_probe_app().get(
        "/probe", headers={"X-API-Key": DEMO_REEL_RAW_KEY}
    )
    assert resp.status_code == 401


def test_demo_reel_key_is_merged_and_authorized_as_fixed_producer(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(
        auth.settings, "demo_reel_producer_api_key_hash", DEMO_REEL_HASH
    )
    resp = _producer_probe_app().get(
        "/probe", headers={"X-API-Key": DEMO_REEL_RAW_KEY}
    )
    assert resp.status_code == 200
    assert resp.json()["id"] == f"producer:{DEMO_REEL_PRODUCER_IDENTITY}"

    # The existing configured producer remains authorized after the merge.
    existing = _producer_probe_app().get("/probe", headers={"X-API-Key": RAW_KEY})
    assert existing.status_code == 200
    assert existing.json()["id"] == "producer:linkedin-content-agent"


def test_auth_disabled_needs_no_key(monkeypatch):
    monkeypatch.setattr(auth.settings, "auth_enabled", False)
    assert _probe_app().get("/probe").status_code == 200


def test_worker_list_route_accepts_service_keys(monkeypatch):
    _enable(monkeypatch)
    resp = TestClient(app).get("/api/workers", headers={"X-API-Key": "wrong"})
    assert resp.status_code == 401  # wired to the service-or-admin check


def test_keys_are_configured_as_name_and_sha256_hash():
    s = Settings(
        _env_file=None,
        service_api_keys=f"linkedin:{HASH}, other:{'b' * 64}",
        worker_api_keys=f"laptop:{'c' * 64}",
    )
    assert s.service_key_hashes == {HASH: "linkedin", "b" * 64: "other"}
    assert s.worker_key_hashes == {"c" * 64: "laptop"}


def test_demo_reel_hash_is_merged_without_service_keys():
    s = Settings(_env_file=None, demo_reel_producer_api_key_hash=DEMO_REEL_HASH.upper())
    assert s.service_key_hashes == {DEMO_REEL_HASH: DEMO_REEL_PRODUCER_IDENTITY}


def test_malformed_demo_reel_hash_fails_at_startup():
    with pytest.raises(ValueError, match="DEMO_REEL_PRODUCER_API_KEY_HASH"):
        Settings(_env_file=None, demo_reel_producer_api_key_hash="not-a-sha256-hash")


@pytest.mark.parametrize(
    "service_api_keys",
    [
        f"another-producer:{DEMO_REEL_HASH}",
        (
            f"another-producer:{DEMO_REEL_HASH},"
            f"{DEMO_REEL_PRODUCER_IDENTITY}:{DEMO_REEL_HASH}"
        ),
        f"{DEMO_REEL_PRODUCER_IDENTITY}:{'d' * 64}",
    ],
)
def test_demo_reel_hash_conflicts_fail_at_startup(service_api_keys):
    with pytest.raises(ValueError, match="conflict"):
        Settings(
            _env_file=None,
            service_api_keys=service_api_keys,
            demo_reel_producer_api_key_hash=DEMO_REEL_HASH,
        )


def test_exact_demo_reel_duplicate_is_safely_deduplicated():
    s = Settings(
        _env_file=None,
        service_api_keys=f"{DEMO_REEL_PRODUCER_IDENTITY}:{DEMO_REEL_HASH}",
        demo_reel_producer_api_key_hash=DEMO_REEL_HASH,
    )
    assert s.service_key_hashes == {DEMO_REEL_HASH: DEMO_REEL_PRODUCER_IDENTITY}


def test_malformed_key_configuration_fails_at_startup():
    with pytest.raises(ValueError, match="SERVICE_API_KEYS"):
        Settings(_env_file=None, service_api_keys="linkedin:plaintext-key")


def test_malformed_worker_key_configuration_fails_at_startup():
    with pytest.raises(ValueError, match="WORKER_API_KEYS"):
        Settings(_env_file=None, worker_api_keys="laptop:plaintext-key")


@pytest.mark.parametrize("missing", ["service_api_keys", "worker_api_keys"])
def test_enforcement_requires_both_key_classes(missing):
    values = {
        "service_api_keys": f"producer:{'a' * 64}",
        "worker_api_keys": f"worker:{'b' * 64}",
    }
    values[missing] = ""
    with pytest.raises(ValueError, match=missing.upper()):
        Settings(_env_file=None, machine_auth_required=True, **values)


WAITLESS_RAW_KEY = "tq_test_waitless_key_0123456789"
WAITLESS_HASH = hashlib.sha256(WAITLESS_RAW_KEY.encode()).hexdigest()


def test_waitless_key_is_merged_next_to_demo_reel():
    s = Settings(_env_file=None, demo_reel_producer_api_key_hash=DEMO_REEL_HASH,
                 waitless_producer_api_key_hash=WAITLESS_HASH.upper())
    assert s.service_key_hashes == {DEMO_REEL_HASH: DEMO_REEL_PRODUCER_IDENTITY,
                                    WAITLESS_HASH: WAITLESS_PRODUCER_IDENTITY}


def test_waitless_key_is_authorized_as_its_own_producer(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(auth.settings, "waitless_producer_api_key_hash", WAITLESS_HASH)
    resp = _producer_probe_app().get("/probe", headers={"X-API-Key": WAITLESS_RAW_KEY})
    assert resp.status_code == 200
    assert resp.json()["id"] == f"producer:{WAITLESS_PRODUCER_IDENTITY}"


def test_malformed_waitless_hash_fails_at_startup():
    with pytest.raises(ValueError, match="WAITLESS_PRODUCER_API_KEY_HASH"):
        Settings(_env_file=None, waitless_producer_api_key_hash="nope")
