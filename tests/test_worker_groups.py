"""Queue controls (security Phase B Option 3): worker groups, group placement
on claims, the donor's task history and an admin's single-key revoke."""
import hashlib
import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import auth
from app.db import SessionLocal, engine
from app.main import app
from app.services import worker_key_service as wks

ENV_WORKER = "tq_env_worker_groups_0123456789"
PRODUCER = "tq_env_producer_groups_0123456789"
API = "/api/queue"
BEARER = {"Authorization": "Bearer t"}
client = TestClient(app)


def _h(key):
    return hashlib.sha256(key.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _keys(monkeypatch, _platform_profiles):
    monkeypatch.setattr(auth.settings, "worker_api_keys", f"mac:{_h(ENV_WORKER)}")
    monkeypatch.setattr(auth.settings, "service_api_keys", f"showrun:{_h(PRODUCER)}")
    monkeypatch.setattr(auth.settings, "machine_auth_required", True)
    monkeypatch.setattr(auth.settings, "task_type_routes", "showrun_*=worker:*")
    monkeypatch.setattr(auth.settings, "task_placement", "groups")
    monkeypatch.setattr(auth.settings, "platform_worker_users", "")
    auth.clear_worker_key_cache()
    yield
    auth.clear_worker_key_cache()


@pytest.fixture()
def people(monkeypatch, make_profile):
    """Make approved users; `people.act_as(uid)` signs the browser session in as one."""
    monkeypatch.setattr(auth.settings, "auth_enabled", True)
    monkeypatch.setattr(auth.settings, "supabase_publishable_key", "pk")
    monkeypatch.setattr(auth.settings, "auth_admin_emails", "admin@example.com")

    class People:
        def new(self):
            return make_profile("approved")

        def act_as(self, uid, email="u@x"):
            monkeypatch.setattr(auth, "_fetch_supabase_user", AsyncMock(
                return_value={"id": uid, "email": email, "user_metadata": {}}))
    return People()


def _key_for(uid, worker_id):
    with SessionLocal() as db:
        raw = wks.create_key(db, user_id=uid, name=worker_id).raw_key
    assert client.post(f"{API}/workers/register", headers={"X-API-Key": raw}, json={
        "worker_id": worker_id, "name": worker_id, "session_id": "s",
        "capabilities": {"task_types": ["probe"]}}).status_code == 200
    return raw


def _submit(owner=None):
    body = {"task_type": "probe", "payload": {"n": 1}}
    if owner:
        body["owner_user_id"] = owner
    resp = client.post(f"{API}/tasks", headers={"X-API-Key": PRODUCER}, json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()["id"]


def _claim(key, worker_id=None):
    params = {"task_types": "probe"}
    if worker_id:
        params["worker_id"] = worker_id
    return client.get(f"{API}/tasks/next", headers={"X-API-Key": key}, params=params)


def _group(owner_uid, name="Friends"):
    group_id = client.post(f"{API}/worker-groups", headers=BEARER, json={"name": name}).json()["id"]
    code = client.post(f"{API}/worker-groups/{group_id}/invites", headers=BEARER).json()["code"]
    return group_id, code


def _switch(group_id, **switches):
    resp = client.patch(f"{API}/worker-groups/{group_id}/me", headers=BEARER, json=switches)
    assert resp.status_code == 200, resp.text


# --- groups ---

def test_a_group_starts_private_and_an_invite_is_single_use(people):
    asha, ravi, mira = people.new(), people.new(), people.new()
    people.act_as(asha)
    group_id, code = _group(asha)
    assert code.startswith("tqg_")
    mine = client.get(f"{API}/worker-groups", headers=BEARER).json()
    assert mine["placement"] == "groups"
    assert [(g["name"], g["my_role"], g["share_tasks"], g["serve_tasks"]) for g in mine["groups"]] == [
        ("Friends", "owner", False, False)]

    people.act_as(ravi)
    assert client.post(f"{API}/worker-groups/join", headers=BEARER, json={"code": code}).status_code == 200
    joined = client.get(f"{API}/worker-groups", headers=BEARER).json()["groups"][0]
    assert (joined["my_role"], joined["share_tasks"], joined["serve_tasks"]) == ("member", False, False)
    assert {m["role"] for m in joined["members"]} == {"owner", "member"}
    # A member cannot invite; the used code does not work twice.
    assert client.post(f"{API}/worker-groups/{group_id}/invites", headers=BEARER).status_code == 403
    people.act_as(mira)
    assert client.post(f"{API}/worker-groups/join", headers=BEARER, json={"code": code}).status_code == 404
    # Someone outside the group cannot see or change it.
    assert client.get(f"{API}/worker-groups", headers=BEARER).json()["groups"] == []
    assert client.patch(f"{API}/worker-groups/{group_id}/me", headers=BEARER,
                        json={"serve_tasks": True}).status_code == 404


def test_expired_codes_fail_and_only_hashes_are_stored(people):
    asha, ravi = people.new(), people.new()
    people.act_as(asha)
    _, code = _group(asha)
    with engine.begin() as conn:
        stored = conn.execute(text("select code_hash from worker_group_invites")).scalar_one()
        conn.execute(text("update worker_group_invites set expires_at = now() - interval '1 minute'"))
    assert stored == hashlib.sha256(code.encode()).hexdigest() and code not in stored
    people.act_as(ravi)
    assert client.post(f"{API}/worker-groups/join", headers=BEARER, json={"code": code}).status_code == 404


def test_leaving_removing_and_the_owner_leaving_deletes_the_group(people):
    asha, ravi, mira = people.new(), people.new(), people.new()
    people.act_as(asha)
    group_id, code = _group(asha)
    second = client.post(f"{API}/worker-groups/{group_id}/invites", headers=BEARER).json()["code"]
    for uid, invite in ((ravi, code), (mira, second)):
        people.act_as(uid)
        client.post(f"{API}/worker-groups/join", headers=BEARER, json={"code": invite})
    people.act_as(ravi)
    assert client.delete(f"{API}/worker-groups/{group_id}/members/{mira}", headers=BEARER).status_code == 403
    assert client.delete(f"{API}/worker-groups/{group_id}/me", headers=BEARER).status_code == 204
    people.act_as(asha)
    assert client.delete(f"{API}/worker-groups/{group_id}/members/{mira}", headers=BEARER).status_code == 204
    assert [len(g["members"]) for g in client.get(f"{API}/worker-groups", headers=BEARER).json()["groups"]] == [1]
    assert client.delete(f"{API}/worker-groups/{group_id}/me", headers=BEARER).status_code == 204
    with engine.begin() as conn:
        assert conn.execute(text("select count(*) from worker_groups")).scalar_one() == 0
        assert conn.execute(text("select count(*) from worker_group_members")).scalar_one() == 0


# --- placement on claims ---

def test_a_users_key_takes_its_own_tasks_but_not_a_strangers(people):
    asha, ravi = people.new(), people.new()
    ravi_key = _key_for(ravi, "ravi-pc")
    _submit(owner=asha)
    _submit()  # no owner named: only the owner's own machines take it
    assert _claim(ravi_key, "ravi-pc").status_code == 204
    own = _submit(owner=ravi)
    claimed = _claim(ravi_key, "ravi-pc")
    assert claimed.status_code == 200 and claimed.json()["id"] == own


def test_a_friend_takes_a_task_only_when_the_owner_shares_and_the_friend_serves(people):
    asha, ravi = people.new(), people.new()
    ravi_key = _key_for(ravi, "ravi-pc")
    people.act_as(asha)
    group_id, code = _group(asha)
    people.act_as(ravi)
    client.post(f"{API}/worker-groups/join", headers=BEARER, json={"code": code})
    task_id = _submit(owner=asha)

    _switch(group_id, serve_tasks=True)  # Ravi serves, Asha has not shared yet
    assert _claim(ravi_key, "ravi-pc").status_code == 204
    people.act_as(asha)
    _switch(group_id, share_tasks=True)
    claimed = _claim(ravi_key, "ravi-pc")
    assert claimed.status_code == 200 and claimed.json()["id"] == task_id

    # Turning serving off stops the next claim at once.
    _submit(owner=asha)
    people.act_as(ravi)
    _switch(group_id, serve_tasks=False)
    assert _claim(ravi_key, "ravi-pc").status_code == 204


def test_sharing_in_one_group_does_not_leak_into_another(people):
    asha, ravi, mira = people.new(), people.new(), people.new()
    mira_key = _key_for(mira, "mira-pc")
    people.act_as(asha)
    friends, code = _group(asha, "Friends")
    _switch(friends, share_tasks=True)
    people.act_as(ravi)
    client.post(f"{API}/worker-groups/join", headers=BEARER, json={"code": code})
    work, work_code = _group(ravi, "Work")
    people.act_as(mira)
    client.post(f"{API}/worker-groups/join", headers=BEARER, json={"code": work_code})
    _switch(work, serve_tasks=True)
    _submit(owner=asha)  # Asha shares with Friends; Mira serves only Work
    assert _claim(mira_key, "mira-pc").status_code == 204


def test_operator_and_platform_keys_still_serve_every_task(people, monkeypatch):
    asha, owner = people.new(), people.new()
    first, second = _submit(owner=asha), _submit()
    assert _claim(ENV_WORKER).json()["id"] == first
    monkeypatch.setattr(auth.settings, "platform_worker_users", owner.upper())
    owner_key = _key_for(owner, "owner-mac")
    assert _claim(owner_key, "owner-mac").json()["id"] == second


def test_open_placement_keeps_todays_behaviour(people, monkeypatch):
    monkeypatch.setattr(auth.settings, "task_placement", "open")
    asha, ravi = people.new(), people.new()
    ravi_key = _key_for(ravi, "ravi-pc")
    task_id = _submit(owner=asha)
    assert _claim(ravi_key, "ravi-pc").json()["id"] == task_id


def test_owner_user_id_must_be_a_uuid():
    resp = client.post(f"{API}/tasks", headers={"X-API-Key": PRODUCER},
                       json={"task_type": "probe", "payload": {}, "owner_user_id": "asha"})
    assert resp.status_code == 422


# --- donor history ---

def test_a_donor_sees_which_tasks_ran_on_their_machines_but_not_the_data(people):
    ravi, asha = people.new(), people.new()
    ravi_key = _key_for(ravi, "ravi-pc")
    task_id = _submit(owner=ravi)
    token = _claim(ravi_key, "ravi-pc").json()["claim_token"]
    client.post(f"{API}/tasks/{task_id}/complete", headers={"X-API-Key": ravi_key},
                json={"claim_token": token, "result": {"secret": "x"}})
    people.act_as(ravi)
    history = client.get(f"{API}/worker-keys/history", headers=BEARER).json()
    assert [(h["task_id"], h["event"], h["worker_id"]) for h in history] == [
        (task_id, "completed", "ravi-pc"), (task_id, "claimed", "ravi-pc")]
    assert set(history[0]) == {"task_id", "task_type", "event", "worker_id", "created_at"}
    people.act_as(asha)
    assert client.get(f"{API}/worker-keys/history", headers=BEARER).json() == []


# --- admin revoke ---

def test_an_admin_revokes_one_machines_key_without_touching_the_owner(people):
    ravi = people.new()
    with SessionLocal() as db:
        laptop = wks.create_key(db, user_id=ravi, name="Laptop")
        desktop = wks.create_key(db, user_id=ravi, name="Desktop")
        laptop_id, desktop_id = laptop.key.id, desktop.key.id
    people.act_as(ravi)
    assert client.get(f"{API}/admin/worker-keys", headers=BEARER).status_code == 403
    assert client.delete(f"{API}/admin/worker-keys/{laptop_id}", headers=BEARER).status_code == 403

    people.act_as(str(uuid.uuid4()), email="admin@example.com")
    listed = client.get(f"{API}/admin/worker-keys", headers=BEARER).json()
    assert {k["id"] for k in listed} == {laptop_id, desktop_id}
    assert "key_hash" not in listed[0]
    revoked = client.delete(f"{API}/admin/worker-keys/{laptop_id}", headers=BEARER)
    assert revoked.status_code == 200
    assert revoked.json()["revoked_by"] == "admin@example.com" and revoked.json()["revoked_at"]
    assert client.delete(f"{API}/admin/worker-keys/{uuid.uuid4()}", headers=BEARER).status_code == 404
    with engine.begin() as conn:
        states = dict(conn.execute(text(
            "select name, revoked_at is not null from worker_keys")).all())
        profile = conn.execute(text("select status from platform.profiles where user_id = cast(:u as uuid)"),
                               {"u": ravi}).scalar_one()
    assert states == {"Laptop": True, "Desktop": False} and profile == "approved"
