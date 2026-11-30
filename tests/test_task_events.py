"""Activity log (task_events) and per-producer task visibility."""
import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import auth
from app.db import SessionLocal, engine
from app.main import app
from app.services import task_service as tsvc
from app.services import worker_key_service as wks

WORKER_KEY = "tq_env_worker_events_0123456789"
SHOWRUN_KEY = "tq_env_producer_showrun_0123456789"
LINKEDIN_KEY = "tq_env_producer_linkedin_0123456789"
client = TestClient(app)


def _h(key):
    return hashlib.sha256(key.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _strict(monkeypatch, _platform_profiles):
    monkeypatch.setattr(auth.settings, "worker_api_keys", f"mac:{_h(WORKER_KEY)}")
    monkeypatch.setattr(auth.settings, "service_api_keys",
                        f"showrun:{_h(SHOWRUN_KEY)},linkedin:{_h(LINKEDIN_KEY)}")
    monkeypatch.setattr(auth.settings, "machine_auth_required", True)
    monkeypatch.setattr(auth.settings, "task_type_routes", "showrun_*=worker:*")
    auth.clear_worker_key_cache()
    yield
    auth.clear_worker_key_cache()


def _events(task_id):
    with engine.begin() as conn:
        return [dict(r._mapping) for r in conn.execute(text(
            "select event, actor, actor_user_id::text as actor_user_id, worker_id "
            "from task_events where task_id = cast(:t as uuid) order by id"), {"t": task_id})]


def _submit(key=SHOWRUN_KEY, task_type="probe"):
    resp = client.post("/api/queue/tasks", headers={"X-API-Key": key},
                       json={"task_type": task_type, "payload": {"secret_prompt": "do not log"}})
    assert resp.status_code == 200
    return resp.json()["id"]


def test_the_log_shows_who_submitted_and_which_worker_claimed_and_finished():
    task_id = _submit()
    claimed = client.get("/api/queue/tasks/next", headers={"X-API-Key": WORKER_KEY},
                         params={"task_types": "probe", "worker_id": "mac-1"}).json()
    done = client.post(f"/api/queue/tasks/{task_id}/complete", headers={"X-API-Key": WORKER_KEY},
                       json={"claim_token": claimed["claim_token"], "result": {"ok": True}})
    assert done.status_code == 200
    assert _events(task_id) == [
        {"event": "submitted", "actor": "producer:showrun", "actor_user_id": None,
         "worker_id": None},
        {"event": "claimed", "actor": "worker:mac", "actor_user_id": None, "worker_id": "mac-1"},
        {"event": "completed", "actor": "worker:mac", "actor_user_id": None, "worker_id": "mac-1"},
    ]


def test_the_log_records_the_human_behind_a_self_service_key(make_profile):
    uid = make_profile("approved")
    with SessionLocal() as db:
        created = wks.create_key(db, user_id=uid, name="Laptop")
    key = created.raw_key
    client.post("/api/queue/workers/register", headers={"X-API-Key": key},
                json={"worker_id": "w-u", "name": "Laptop", "session_id": "s",
                      "capabilities": {"task_types": ["probe"]}})
    task_id = _submit()
    claimed = client.get("/api/queue/tasks/next", headers={"X-API-Key": key},
                         params={"task_types": "probe", "worker_id": "w-u"}).json()
    client.post(f"/api/queue/tasks/{task_id}/fail", headers={"X-API-Key": key},
                json={"claim_token": claimed["claim_token"], "error": "boom"})
    events = _events(task_id)
    assert [e["event"] for e in events] == ["submitted", "claimed", "failed"]
    assert events[1]["actor_user_id"] == uid and events[1]["actor"].startswith("worker-key:")


def test_the_log_never_holds_payloads_or_results():
    task_id = _submit()
    with engine.begin() as conn:
        columns = {r[0] for r in conn.execute(text(
            "select column_name from information_schema.columns where table_name = 'task_events'"))}
        dump = str(conn.execute(text("select * from task_events where task_id = cast(:t as uuid)"),
                                {"t": task_id}).all())
    assert not columns & {"payload", "result", "error"}
    assert "do not log" not in dump


def test_an_expired_lease_is_logged_as_reclaimed_before_the_next_claim():
    with SessionLocal() as db:
        task_id = tsvc.submit_task(db, "probe", {}).id
        tsvc.claim_next(db, ["probe"], "w-old")
        db.execute(text("update tasks set lease_expires_at = :t where id = cast(:i as uuid)"),
                   {"t": datetime.now(timezone.utc) - timedelta(minutes=1), "i": task_id})
        db.commit()
        tsvc.claim_next(db, ["probe"], "w-new")
    # Internal callers pass no actor, so only the system's own lease sweep is logged here.
    assert _events(task_id) == [{"event": "reclaimed", "actor": "system:lease-expired",
                                 "actor_user_id": None, "worker_id": "w-old"}]


def test_a_producer_cannot_read_another_producers_task():
    task_id = _submit(SHOWRUN_KEY)
    assert client.get(f"/api/queue/tasks/{task_id}",
                      headers={"X-API-Key": SHOWRUN_KEY}).status_code == 200
    assert client.get(f"/api/queue/tasks/{task_id}",
                      headers={"X-API-Key": LINKEDIN_KEY}).status_code == 404


def test_tasks_from_before_the_change_stay_readable_by_any_producer():
    with SessionLocal() as db:
        legacy_id = tsvc.submit_task(db, "probe", {}).id  # no submitted_by
    assert client.get(f"/api/queue/tasks/{legacy_id}",
                      headers={"X-API-Key": LINKEDIN_KEY}).status_code == 200


def test_the_submitting_producer_reads_where_its_task_ran():
    task_id = _submit()
    client.get("/api/queue/tasks/next", headers={"X-API-Key": WORKER_KEY},
               params={"task_types": "probe", "worker_id": "mac-1"})
    mine = client.get(f"/api/queue/tasks/{task_id}/events", headers={"X-API-Key": SHOWRUN_KEY})
    assert mine.status_code == 200
    assert [(e["event"], e["actor"]) for e in mine.json()] == [
        ("submitted", "producer:showrun"), ("claimed", "worker:mac")]
    assert set(mine.json()[1]) == {"event", "actor", "actor_user_id", "worker_id", "created_at"}
    assert client.get(f"/api/queue/tasks/{task_id}/events",
                      headers={"X-API-Key": LINKEDIN_KEY}).status_code == 404


# --- claim-check: how a producer's gateway trusts the worker holding a task ---

def _claimed(task_id_key=SHOWRUN_KEY):
    task_id = _submit(task_id_key)
    claimed = client.get("/api/queue/tasks/next", headers={"X-API-Key": WORKER_KEY},
                         params={"task_types": "probe", "worker_id": "mac-1"}).json()
    return task_id, claimed["claim_token"]


def _check(task_id, token, key=SHOWRUN_KEY):
    return client.post(f"/api/queue/tasks/{task_id}/claim-check", headers={"X-API-Key": key},
                       json={"claim_token": token})


def test_claim_check_names_the_worker_holding_the_task():
    task_id, token = _claimed()
    resp = _check(task_id, token)
    assert resp.status_code == 200
    body = resp.json()
    assert body["claimed"] is True
    assert (body["worker_id"], body["actor"], body["actor_user_id"]) == ("mac-1", "worker:mac", None)
    assert body["lease_expires_at"]
    assert (body["task_type"], body["payload"]) == ("probe", {"secret_prompt": "do not log"})
    assert "claim_token" not in body


def test_claim_check_refuses_a_wrong_token_without_saying_who_holds_it():
    task_id, _ = _claimed()
    resp = _check(task_id, "00000000-0000-4000-8000-000000000000")
    assert resp.status_code == 200 and resp.json() == {"claimed": False}


def test_claim_check_says_the_holder_just_finished_the_task():
    task_id, token = _claimed()
    client.post(f"/api/queue/tasks/{task_id}/complete", headers={"X-API-Key": WORKER_KEY},
                json={"claim_token": token, "result": {}})
    assert _check(task_id, token).json() == {
        "claimed": False, "finished": "done", "worker_id": "mac-1",
        "task_type": "probe", "payload": {"secret_prompt": "do not log"}}


def test_claim_check_says_the_holder_just_failed_the_task():
    task_id, token = _claimed()
    client.post(f"/api/queue/tasks/{task_id}/fail", headers={"X-API-Key": WORKER_KEY},
                json={"claim_token": token, "error": "boom"})
    assert _check(task_id, token).json()["finished"] == "failed"


def test_claim_check_forgets_a_finished_task_after_ten_minutes():
    task_id, token = _claimed()
    client.post(f"/api/queue/tasks/{task_id}/complete", headers={"X-API-Key": WORKER_KEY},
                json={"claim_token": token, "result": {}})
    with engine.begin() as conn:
        conn.execute(text("update tasks set completed_at = now() - interval '11 minutes' "
                          "where id = cast(:i as uuid)"), {"i": task_id})
    assert _check(task_id, token).json() == {"claimed": False}


def test_claim_check_reveals_nothing_about_a_finished_task_for_a_wrong_token():
    task_id, token = _claimed()
    client.post(f"/api/queue/tasks/{task_id}/complete", headers={"X-API-Key": WORKER_KEY},
                json={"claim_token": token, "result": {}})
    assert _check(task_id, "00000000-0000-4000-8000-000000000000").json() == {"claimed": False}


def test_claim_check_is_false_after_the_lease_runs_out():
    task_id, token = _claimed()
    with engine.begin() as conn:
        conn.execute(text("update tasks set lease_expires_at = now() - interval '1 minute' "
                          "where id = cast(:i as uuid)"), {"i": task_id})
    assert _check(task_id, token).json() == {"claimed": False}


def test_claim_check_is_only_for_the_producer_that_submitted_the_task():
    task_id, token = _claimed()
    assert _check(task_id, token, key=LINKEDIN_KEY).status_code == 404
    assert client.post(f"/api/queue/tasks/{task_id}/claim-check", headers={"X-API-Key": WORKER_KEY},
                       json={"claim_token": token}).status_code == 401
