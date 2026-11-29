"""Server-enforced task routing: a worker may claim only the task types its
key is allowed to claim (TASK_TYPE_ROUTES), never just what it asks for."""
import hashlib

import pytest
from fastapi.testclient import TestClient

from app import auth, routing
from app.auth import AuthUser
from app.config import Settings
from app.db import SessionLocal
from app.main import app
from app.services import task_service as tsvc
from app.services import worker_key_service as wks

ENV_KEY = "tq_env_worker_routing_0123456789"
PRODUCER_KEY = "tq_env_producer_routing_0123456789"
client = TestClient(app)


# --- the rule itself -------------------------------------------------------

def test_default_rule_keeps_showrun_for_operator_keys_only():
    routes = routing.parse_routes(None)
    operator = routing.caller_identities(AuthUser(id="worker:mac", email="mac@worker"))
    stranger = routing.caller_identities(
        AuthUser(id="worker-key:k1", email="k1@worker-key", owner_user_id="u-1"))
    assert routing.split_task_types(routes, operator, ["showrun_render"]) == (["showrun_render"], [])
    assert routing.split_task_types(routes, stranger, ["showrun_render"]) == ([], ["showrun_render"])


def test_unlisted_task_types_stay_open_to_every_worker():
    routes = routing.parse_routes("showrun_*=worker:*")
    stranger = routing.caller_identities(
        AuthUser(id="worker-key:k1", email="k1@worker-key", owner_user_id="u-1"))
    assert routing.split_task_types(routes, stranger, ["text_generation"]) == (["text_generation"], [])


def test_a_users_rule_covers_every_key_that_user_owns():
    routes = routing.parse_routes("showrun_*=user:11111111-1111-4111-8111-111111111111")
    mine = routing.caller_identities(AuthUser(
        id="worker-key:k2", email="k2@worker-key",
        owner_user_id="11111111-1111-4111-8111-111111111111"))
    other = routing.caller_identities(AuthUser(
        id="worker-key:k3", email="k3@worker-key",
        owner_user_id="22222222-2222-4222-8222-222222222222"))
    assert routing.split_task_types(routes, mine, ["showrun_narrate"])[0] == ["showrun_narrate"]
    assert routing.split_task_types(routes, other, ["showrun_narrate"])[1] == ["showrun_narrate"]


def test_an_exact_rule_beats_a_prefix_rule():
    routes = routing.parse_routes("showrun_*=worker:mac; showrun_analyze_script=*")
    stranger = routing.caller_identities(
        AuthUser(id="worker-key:k1", email="k1@worker-key", owner_user_id="u-1"))
    allowed, refused = routing.split_task_types(
        routes, stranger, ["showrun_analyze_script", "showrun_render"])
    assert allowed == ["showrun_analyze_script"] and refused == ["showrun_render"]


def test_the_rollout_anonymous_caller_never_gets_restricted_types():
    routes = routing.parse_routes("showrun_*=worker:*")
    anonymous = routing.caller_identities(
        AuthUser(id="worker:rollout-anonymous", email="rollout-anonymous@worker"))
    assert routing.split_task_types(routes, anonymous, ["showrun_render"])[1] == ["showrun_render"]


@pytest.mark.parametrize("spec", [
    "showrun_*",                     # no identities
    "showrun_*=someone",             # unknown identity kind
    "Show Run=*",                    # bad pattern
    "showrun_*=user:not-a-uuid",     # user ids are uuids
    "*=worker:*",                    # a rule for everything is a typo, not a policy
])
def test_bad_rules_stop_the_app_from_starting(spec):
    with pytest.raises(ValueError):
        Settings(task_type_routes=spec)


# --- the claim endpoint ----------------------------------------------------

@pytest.fixture(autouse=True)
def _strict(monkeypatch, _platform_profiles):
    monkeypatch.setattr(auth.settings, "worker_api_keys",
                        f"mac:{hashlib.sha256(ENV_KEY.encode()).hexdigest()}")
    monkeypatch.setattr(auth.settings, "service_api_keys",
                        f"showrun:{hashlib.sha256(PRODUCER_KEY.encode()).hexdigest()}")
    monkeypatch.setattr(auth.settings, "machine_auth_required", True)
    monkeypatch.setattr(auth.settings, "task_type_routes", None)
    auth.clear_worker_key_cache()
    yield
    auth.clear_worker_key_cache()


def _user_key(make_profile):
    uid = make_profile("approved")
    with SessionLocal() as db:
        created = wks.create_key(db, user_id=uid, name="Laptop")
    resp = client.post("/api/queue/workers/register", headers={"X-API-Key": created.raw_key},
                       json={"worker_id": "w-user", "name": "Laptop", "session_id": "s",
                             "capabilities": {"task_types": ["showrun_render"]}})
    assert resp.status_code == 200
    return uid, created.raw_key


def _queue(task_type="showrun_render"):
    with SessionLocal() as db:
        return tsvc.submit_task(db, task_type, {"render_id": "r"}).id


def _claim(key, task_types, worker_id="w-user"):
    params = {"task_types": task_types}
    if worker_id:
        params["worker_id"] = worker_id
    return client.get("/api/queue/tasks/next", headers={"X-API-Key": key}, params=params)


def test_a_strangers_key_cannot_claim_a_showrun_task(make_profile):
    _, key = _user_key(make_profile)
    task_id = _queue()
    resp = _claim(key, "showrun_render")
    assert resp.status_code == 403
    assert "showrun_render" in resp.json()["detail"]
    with SessionLocal() as db:
        assert tsvc.get_task(db, task_id).status == "queued"


def test_a_strangers_key_still_claims_open_types_and_skips_restricted_ones(make_profile):
    _, key = _user_key(make_profile)
    _queue("showrun_render")
    open_id = _queue("text_generation")
    resp = _claim(key, "showrun_render,text_generation")
    assert resp.status_code == 200 and resp.json()["id"] == open_id


def test_an_operator_key_claims_showrun_tasks():
    task_id = _queue()
    resp = _claim(ENV_KEY, "showrun_render", worker_id="mac-1")
    assert resp.status_code == 200 and resp.json()["id"] == task_id


def test_the_owner_rule_lets_the_owners_own_key_claim(make_profile, monkeypatch):
    uid, key = _user_key(make_profile)
    monkeypatch.setattr(auth.settings, "task_type_routes", f"showrun_*=user:{uid}")
    task_id = _queue()
    resp = _claim(key, "showrun_render")
    assert resp.status_code == 200 and resp.json()["id"] == task_id


def test_a_users_key_must_name_its_worker(make_profile):
    _, key = _user_key(make_profile)
    _queue("text_generation")
    resp = _claim(key, "text_generation", worker_id=None)
    assert resp.status_code == 422
    assert "worker_id" in resp.json()["detail"]
