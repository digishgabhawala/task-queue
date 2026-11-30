from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Response, UploadFile
from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import routing, storage
from ..auth import (
    AuthUser,
    public_auth_config,
    require_admin,
    require_admin_or_service,
    require_approved_user,
    require_producer,
    require_producer_strict,
    require_worker,
)
from ..config import settings
from ..db import get_db
from ..models import Artifact, Task, Worker, WorkerKey
from ..schemas import (
    ClaimCheckRequest,
    GroupCreateRequest,
    GroupJoinRequest,
    GroupSwitchesRequest,
    TaskCompleteRequest,
    TaskFailRequest,
    TaskSubmitRequest,
    WorkerHeartbeatRequest,
    WorkerKeyCreateRequest,
    WorkerRegisterRequest,
)
from ..services import artifact_service as asvc
from ..services import group_service as gsvc
from ..services import task_service as tsvc
from ..services import worker_key_service as wksvc
from ..services import worker_service as wsvc

router = APIRouter()
logger = logging.getLogger(__name__)


def _serialize_task(task: Task) -> dict:
    return {
        "id": task.id,
        "task_type": task.task_type,
        "payload": task.payload,
        "lease_minutes": task.lease_minutes,
        "status": task.status,
        "result": task.result,
        "error": task.error,
        "claimed_by": task.claimed_by,
        "created_at": task.created_at,
        "claimed_at": task.claimed_at,
        "lease_expires_at": task.lease_expires_at,
        "completed_at": task.completed_at,
        "progress_stage": task.progress_stage,
        "progress_message": task.progress_message,
        "progress_current": task.progress_current,
        "progress_total": task.progress_total,
        "progress_updated_at": task.progress_updated_at,
        "expires_at": task.expires_at,
        "owner_user_id": task.owner_user_id,
    }


def _serialize_artifact(artifact: Artifact) -> dict:
    return {
        "id": artifact.id,
        "content_type": artifact.content_type,
        "size_bytes": artifact.size_bytes,
        "url": storage.public_url(artifact.storage_path),
        "created_at": artifact.created_at,
        "expires_at": artifact.expires_at,
    }


def _serialize_worker(worker: Worker) -> dict:
    return {
        "id": worker.id,
        "name": worker.name,
        "session_id": worker.session_id,
        "capabilities": worker.capabilities,
        "details": worker.details or {},
        "version": worker.version,
        "state": worker.state,
        "current_task_id": worker.current_task_id,
        "registered_at": worker.registered_at,
        "session_started_at": worker.session_started_at,
        "last_heartbeat_at": worker.last_heartbeat_at,
        "online": wsvc.is_online(worker),
        "owner_user_id": worker.owner_user_id,
    }


@router.get("/health")
def health():
    return {"status": "ok"}


@router.get("/auth/config", include_in_schema=False)
def auth_config():
    return public_auth_config()


@router.get("/auth/me", include_in_schema=False)
def auth_me(user: AuthUser = Depends(require_admin)):
    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "avatar_url": user.avatar_url,
    }


@router.post("/workers/register")
def register_worker(
    req: WorkerRegisterRequest,
    db: Session = Depends(get_db),
    caller: AuthUser = Depends(require_worker),
):
    try:
        worker = wsvc.register_worker(
            db,
            worker_id=req.worker_id,
            name=req.name,
            session_id=req.session_id,
            capabilities=req.capabilities,
            version=req.version,
            owner_user_id=caller.owner_user_id,
        )
    except wsvc.WorkerIdTaken as e:
        raise HTTPException(409, str(e))
    return _serialize_worker(worker)


@router.post("/workers/{worker_id}/heartbeat")
def worker_heartbeat(worker_id: str, req: WorkerHeartbeatRequest,
                     db: Session = Depends(get_db),
                     _worker: AuthUser = Depends(require_worker)):
    try:
        worker = wsvc.heartbeat(
            db,
            worker_id=worker_id,
            session_id=req.session_id,
            state=req.state,
            current_task_id=req.current_task_id,
            claim_token=req.claim_token,
            progress_stage=req.progress_stage,
            progress_message=req.progress_message,
            progress_current=req.progress_current,
            progress_total=req.progress_total,
            details=req.details,
        )
        return _serialize_worker(worker)
    except wsvc.WorkerServiceError as e:
        raise HTTPException(409, str(e))


@router.get("/workers")
def list_workers(
    db: Session = Depends(get_db),
    _caller: AuthUser = Depends(require_admin_or_service),
):
    return [_serialize_worker(w) for w in wsvc.list_workers(db)]


@router.post("/tasks")
def submit_task(
    req: TaskSubmitRequest,
    db: Session = Depends(get_db),
    producer: AuthUser = Depends(require_producer),
):
    task = tsvc.submit_task(db, req.task_type, req.payload, req.lease_minutes, req.retention_hours,
                            actor=producer,
                            owner_user_id=str(req.owner_user_id) if req.owner_user_id else None)
    return _serialize_task(task)


@router.get("/tasks")
def list_tasks(
    status: str | None = None,
    task_type: str | None = None,
    db: Session = Depends(get_db),
    _admin: AuthUser = Depends(require_admin),
):
    return [_serialize_task(t) for t in tsvc.list_tasks(db, status, task_type)]


@router.get("/tasks/next")
def claim_next(task_types: str = Query(..., description="comma-separated task_type list"),
              worker_id: str | None = None,
              lease_minutes: int | None = Query(None, gt=0),
              db: Session = Depends(get_db),
              caller: AuthUser = Depends(require_worker)):
    if caller.owner_user_id is not None:
        # A user's key claims only as one of that user's registered workers,
        # so work is never attributed to someone else's machine.
        if worker_id is None:
            raise HTTPException(422, "worker_id is required for a user's worker key")
        worker = db.get(Worker, worker_id)
        if worker is None or worker.owner_user_id != caller.owner_user_id:
            raise HTTPException(409, f"worker {worker_id} is not registered with this key's owner")
    requested = [t.strip() for t in task_types.split(",") if t.strip()]
    allowed, refused = routing.split_task_types(
        routing.parse_routes(settings.task_type_routes), routing.caller_identities(caller),
        requested)
    if not allowed:
        raise HTTPException(403, "This worker key may not claim: " + ", ".join(refused))
    claimed = tsvc.claim_next(db, allowed, worker_id or f"worker-{uuid.uuid4().hex[:8]}",
                              lease_minutes, actor=caller,
                              placement_user=gsvc.placement_user(caller))
    if claimed is None:
        return Response(status_code=204)
    return claimed


@router.get("/tasks/{task_id}")
def get_task(
    task_id: str,
    db: Session = Depends(get_db),
    producer: AuthUser = Depends(require_producer),
):
    try:
        return _serialize_task(tsvc.get_task_for_producer(db, task_id, producer.id))
    except tsvc.TaskServiceError as e:
        raise HTTPException(404, str(e))


@router.post("/tasks/{task_id}/claim-check")
def claim_check(
    task_id: str,
    req: ClaimCheckRequest,
    db: Session = Depends(get_db),
    producer: AuthUser = Depends(require_producer_strict),
):
    """Is this task claimed right now with this claim token, and by whom?
    Only the submitting producer may ask; a wrong token reveals nothing."""
    try:
        task = tsvc.get_task_for_producer(db, task_id, producer.id)
    except tsvc.TaskServiceError as e:
        raise HTTPException(404, str(e))
    holder = tsvc.claim_holder(db, task, req.claim_token)
    if holder is not None:
        return {"claimed": True, "worker_id": holder.worker_id, "actor": holder.actor,
                "actor_user_id": holder.actor_user_id, "lease_expires_at": task.lease_expires_at,
                "task_type": task.task_type, "payload": task.payload}
    finisher = tsvc.finished_by_holder(db, task, req.claim_token)
    if finisher is not None:
        # The worker that held this task finished it moments ago. Enough to
        # accept a "move on" nudge; not enough to hand out any file.
        return {"claimed": False, "finished": task.status, "worker_id": finisher.worker_id,
                "task_type": task.task_type, "payload": task.payload}
    return {"claimed": False}


@router.get("/tasks/{task_id}/events")
def get_task_events(
    task_id: str,
    db: Session = Depends(get_db),
    producer: AuthUser = Depends(require_producer),
):
    """Where a task ran: who submitted it, which worker claimed it, how it ended."""
    try:
        tsvc.get_task_for_producer(db, task_id, producer.id)
    except tsvc.TaskServiceError as e:
        raise HTTPException(404, str(e))
    return [{"event": e.event, "actor": e.actor, "actor_user_id": e.actor_user_id,
             "worker_id": e.worker_id, "created_at": e.created_at}
            for e in tsvc.list_events(db, task_id)]


@router.post("/tasks/{task_id}/complete")
def complete_task(
    task_id: str,
    req: TaskCompleteRequest,
    db: Session = Depends(get_db),
    worker: AuthUser = Depends(require_worker),
):
    try:
        return _serialize_task(tsvc.complete_task(db, task_id, req.claim_token, req.result,
                                                  actor=worker))
    except tsvc.TaskServiceError as e:
        raise HTTPException(409, str(e))


@router.post("/tasks/{task_id}/fail")
def fail_task(
    task_id: str,
    req: TaskFailRequest,
    db: Session = Depends(get_db),
    worker: AuthUser = Depends(require_worker),
):
    try:
        return _serialize_task(tsvc.fail_task(db, task_id, req.claim_token, req.error,
                                              actor=worker))
    except tsvc.TaskServiceError as e:
        raise HTTPException(409, str(e))


@router.post("/artifacts")
async def upload_artifact(
    file: UploadFile,
    db: Session = Depends(get_db),
    _worker: AuthUser = Depends(require_worker),
):
    content = await file.read()
    content_type = file.content_type or "application/octet-stream"
    artifact = asvc.upload_artifact(db, content, content_type)
    return _serialize_artifact(artifact)


@router.get("/artifacts/{artifact_id}")
def get_artifact(
    artifact_id: str,
    db: Session = Depends(get_db),
    _producer: AuthUser = Depends(require_producer),
):
    try:
        return _serialize_artifact(asvc.get_artifact(db, artifact_id))
    except asvc.ArtifactServiceError as e:
        raise HTTPException(404, str(e))


@router.delete("/artifacts/{artifact_id}", status_code=204)
def delete_artifact(
    artifact_id: str,
    db: Session = Depends(get_db),
    producer: AuthUser = Depends(require_producer_strict),
):
    try:
        asvc.delete_artifact_files(db, artifact_id)
    except asvc.ArtifactServiceError as e:
        raise HTTPException(404, str(e))
    logger.info("artifact %s deleted by %s", artifact_id, producer.id)
    return Response(status_code=204)


def _serialize_worker_key(key: WorkerKey) -> dict:
    # Never the hash, never the raw key.
    return {
        "id": key.id,
        "name": key.name,
        "prefix": key.key_prefix,
        "created_at": key.created_at,
        "last_used_at": key.last_used_at,
        "revoked_at": key.revoked_at,
    }


@router.get("/worker-keys")
def list_worker_keys(
    db: Session = Depends(get_db),
    user: AuthUser = Depends(require_approved_user),
):
    return [_serialize_worker_key(k) for k in wksvc.list_keys(db, user_id=user.id)]


@router.post("/worker-keys", status_code=201)
def create_worker_key(
    req: WorkerKeyCreateRequest,
    response: Response,
    db: Session = Depends(get_db),
    user: AuthUser = Depends(require_approved_user),
):
    try:
        created = wksvc.create_key(db, user_id=user.id, name=req.name)
    except wksvc.WorkerKeyLimit as e:
        raise HTTPException(409, str(e))
    body = _serialize_worker_key(created.key)
    del body["last_used_at"], body["revoked_at"]
    response.headers["Cache-Control"] = "no-store"
    return {**body, "key": created.raw_key}  # the only time the raw key leaves the API


@router.delete("/worker-keys/{key_id}")
def revoke_worker_key(
    key_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: AuthUser = Depends(require_approved_user),
):
    try:
        return _serialize_worker_key(wksvc.revoke_key(db, user_id=user.id, key_id=str(key_id)))
    except wksvc.WorkerKeyNotFound as e:
        raise HTTPException(404, str(e))


# --- Donor history: which tasks ran on my machines (security Phase B) ---

_HISTORY = text("""
    select task_id::text as task_id, task_type, event, worker_id, created_at
    from task_events
    where actor_user_id = cast(:u as uuid) and event in ('claimed', 'completed', 'failed')
    order by id desc
    limit 200
""")


@router.get("/worker-keys/history")
def worker_key_history(
    db: Session = Depends(get_db),
    user: AuthUser = Depends(require_approved_user),
):
    """Tasks my worker keys took in the last 90 days: type, worker and time,
    never the task's data."""
    return [dict(row._mapping) for row in db.execute(_HISTORY, {"u": user.id})]


# --- Worker groups (queue controls, security Phase B Option 3) ---

def _group_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except gsvc.GroupError as e:
        raise HTTPException(e.status, str(e))


@router.get("/worker-groups")
def list_worker_groups(db: Session = Depends(get_db),
                       user: AuthUser = Depends(require_approved_user)):
    return {"placement": settings.task_placement, "groups": gsvc.list_groups(db, user_id=user.id)}


@router.post("/worker-groups", status_code=201)
def create_worker_group(req: GroupCreateRequest, db: Session = Depends(get_db),
                        user: AuthUser = Depends(require_approved_user)):
    group = _group_call(gsvc.create_group, db, user_id=user.id, name=req.name)
    return {"id": group.id, "name": group.name}


@router.patch("/worker-groups/{group_id}/me")
def set_worker_group_switches(group_id: uuid.UUID, req: GroupSwitchesRequest,
                              db: Session = Depends(get_db),
                              user: AuthUser = Depends(require_approved_user)):
    member = _group_call(gsvc.set_my_switches, db, user_id=user.id, group_id=str(group_id),
                         share_tasks=req.share_tasks, serve_tasks=req.serve_tasks)
    return {"share_tasks": member.share_tasks, "serve_tasks": member.serve_tasks}


@router.post("/worker-groups/{group_id}/invites", status_code=201)
def create_worker_group_invite(group_id: uuid.UUID, response: Response,
                               db: Session = Depends(get_db),
                               user: AuthUser = Depends(require_approved_user)):
    invite = _group_call(gsvc.create_invite, db, user_id=user.id, group_id=str(group_id))
    response.headers["Cache-Control"] = "no-store"
    return {"code": invite.code, "expires_at": invite.expires_at}  # shown once


@router.post("/worker-groups/join")
def join_worker_group(req: GroupJoinRequest, db: Session = Depends(get_db),
                      user: AuthUser = Depends(require_approved_user)):
    group = _group_call(gsvc.join, db, user_id=user.id, code=req.code)
    return {"id": group.id, "name": group.name}


@router.delete("/worker-groups/{group_id}/me", status_code=204)
def leave_worker_group(group_id: uuid.UUID, db: Session = Depends(get_db),
                       user: AuthUser = Depends(require_approved_user)):
    _group_call(gsvc.leave, db, user_id=user.id, group_id=str(group_id))
    return Response(status_code=204)


@router.delete("/worker-groups/{group_id}/members/{member_user_id}", status_code=204)
def remove_worker_group_member(group_id: uuid.UUID, member_user_id: uuid.UUID,
                               db: Session = Depends(get_db),
                               user: AuthUser = Depends(require_approved_user)):
    _group_call(gsvc.remove_member, db, user_id=user.id, group_id=str(group_id),
                member_user_id=str(member_user_id))
    return Response(status_code=204)


# --- Admin: revoke one machine's key without suspending its owner ---

_ADMIN_KEYS = text("""
    select k.id::text as id, k.name, k.key_prefix as prefix, k.user_id::text as user_id,
           p.email, k.created_at, k.last_used_at, k.revoked_at, k.revoked_by
    from worker_keys k left join platform.profiles p on p.user_id = k.user_id
    order by k.created_at desc
    limit 500
""")


@router.get("/admin/worker-keys")
def admin_list_worker_keys(db: Session = Depends(get_db),
                           _admin: AuthUser = Depends(require_admin)):
    return [dict(row._mapping) for row in db.execute(_ADMIN_KEYS)]


@router.delete("/admin/worker-keys/{key_id}")
def admin_revoke_worker_key(key_id: uuid.UUID, db: Session = Depends(get_db),
                            admin: AuthUser = Depends(require_admin)):
    key = db.get(WorkerKey, str(key_id))
    if key is None:
        raise HTTPException(404, "Worker key not found")
    if key.revoked_at is None:
        key.revoked_at = datetime.now(timezone.utc)
        key.revoked_by = admin.email
        db.commit()
        db.refresh(key)
        logger.info("worker key %s revoked by an admin", key.id)
    return {**_serialize_worker_key(key), "revoked_by": key.revoked_by}
