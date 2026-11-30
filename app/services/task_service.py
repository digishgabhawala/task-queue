"""task_service.py -- the queue's core: submit/claim/complete/fail.

Deliberately opaque to task_type/payload/result -- this module has no idea
what any given task means, only how to move it through
queued -> claimed -> done|failed safely under concurrent workers.
"""
from __future__ import annotations

import hmac
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.orm import Session

from ..config import settings
from ..models import Task, TaskEvent


class TaskServiceError(Exception):
    """Raised for invalid state transitions or a stale claim_token."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _event(db: Session, task_id: str, task_type: str, event: str, actor,
           worker_id: str | None = None) -> None:
    """Add an activity-log row in the caller's transaction. `actor` is an
    auth.AuthUser (or anything with .id and .owner_user_id), or None for
    internal callers, which are not logged."""
    if actor is None:
        return
    db.add(TaskEvent(task_id=str(task_id), task_type=task_type, event=event, actor=actor.id,
                     actor_user_id=getattr(actor, "owner_user_id", None), worker_id=worker_id))


def submit_task(db: Session, task_type: str, payload: dict,
                lease_minutes: int | None = None,
                retention_hours: int | None = None,
                actor=None, owner_user_id: str | None = None) -> Task:
    resolved_lease_minutes = (
        lease_minutes if lease_minutes is not None else settings.default_lease_minutes
    )
    resolved_retention_hours = (
        retention_hours if retention_hours is not None else settings.default_retention_hours
    )
    if resolved_lease_minutes <= 0:
        raise TaskServiceError("lease_minutes must be greater than zero")
    if resolved_retention_hours <= 0:
        raise TaskServiceError("retention_hours must be greater than zero")

    task = Task(
        id=str(uuid.uuid4()),
        task_type=task_type,
        payload=payload,
        lease_minutes=resolved_lease_minutes,
        status="queued",
        expires_at=_now() + timedelta(hours=resolved_retention_hours),
        submitted_by=actor.id if actor is not None else None,
        owner_user_id=owner_user_id,
    )
    db.add(task)
    db.flush()
    _event(db, task.id, task_type, "submitted", actor)
    db.commit()
    db.refresh(task)
    return task


def get_task(db: Session, task_id: str) -> Task:
    try:
        uuid.UUID(task_id)
    except ValueError:
        # Not a validly-shaped id at all -- same outcome as not found, but
        # without letting a malformed id reach Postgres as a raw ::UUID
        # cast, which raises a DataError instead of just finding no rows.
        raise TaskServiceError(f"task {task_id} not found") from None
    task = db.get(Task, task_id)
    if task is None:
        raise TaskServiceError(f"task {task_id} not found")
    return task


def get_task_for_producer(db: Session, task_id: str, producer_id: str) -> Task:
    """A task the given producer submitted (or a pre-2026-11-30 task with no
    recorded submitter). Another producer's task looks the same as a missing one."""
    task = get_task(db, task_id)
    if task.submitted_by is not None and task.submitted_by != producer_id:
        raise TaskServiceError(f"task {task_id} not found")
    return task


def claim_holder(db: Session, task: Task, claim_token: str) -> TaskEvent | None:
    """The 'claimed' event of the worker that holds `task` right now with
    `claim_token`, or None (wrong token, finished, or lease ran out). A
    producer's gateway uses this to trust a worker for one task only."""
    if task.status != "claimed" or not task.claim_token:
        return None
    if task.lease_expires_at is None or task.lease_expires_at <= _now():
        return None
    if not hmac.compare_digest(task.claim_token.encode(), claim_token.encode()):
        return None
    event = (db.query(TaskEvent)
             .filter(TaskEvent.task_id == task.id, TaskEvent.event == "claimed")
             .order_by(TaskEvent.id.desc()).first())
    if event is None or event.worker_id != task.claimed_by:
        # Claimed before the activity log existed: the claimer is unknown, so
        # the gateway must not trust it.
        return None
    return event


# How long after finishing a task its worker may still prove it held it, so a
# producer's gateway can accept a "task finished, move on" nudge from it.
FINISHED_PROOF_WINDOW = timedelta(minutes=10)


def finished_by_holder(db: Session, task: Task, claim_token: str) -> TaskEvent | None:
    """The 'claimed' event of the worker that finished `task` with
    `claim_token` in the last FINISHED_PROOF_WINDOW, or None."""
    if task.status not in ("done", "failed") or not task.claim_token or task.completed_at is None:
        return None
    if task.completed_at <= _now() - FINISHED_PROOF_WINDOW:
        return None
    if not hmac.compare_digest(task.claim_token.encode(), claim_token.encode()):
        return None
    event = (db.query(TaskEvent)
             .filter(TaskEvent.task_id == task.id, TaskEvent.event == "claimed")
             .order_by(TaskEvent.id.desc()).first())
    if event is None or event.worker_id != task.claimed_by:
        return None
    return event


def list_events(db: Session, task_id: str) -> list[TaskEvent]:
    return list(db.query(TaskEvent).filter(TaskEvent.task_id == task_id)
                .order_by(TaskEvent.id).all())


def list_tasks(db: Session, status: str | None = None, task_type: str | None = None) -> list[Task]:
    q = db.query(Task)
    if status:
        q = q.filter(Task.status == status)
    if task_type:
        q = q.filter(Task.task_type == task_type)
    return q.order_by(Task.created_at.desc()).limit(200).all()


# Found live in the Colab pipeline this queue replaces: a worker can die
# mid-task (OOM, interrupted, crashed) and leave a task claimed forever with
# nobody ever finishing it. Reclaim runs as a lazy sweep right before every
# claim attempt -- no background scheduler needed, matches the same
# "nobody cares until someone else actually wants the work" reasoning as
# image_service.py's existing is_stalled() check.
_RECLAIM_SQL = text("""
    WITH expired AS (
        SELECT id, claimed_by FROM tasks
        WHERE status = 'claimed'
          AND task_type = ANY(:task_types)
          AND lease_expires_at < :now
        FOR UPDATE
    )
    UPDATE tasks AS task
    SET status = 'queued', claimed_by = NULL, claim_token = NULL,
        claimed_at = NULL, lease_expires_at = NULL,
        progress_stage = NULL, progress_message = NULL,
        progress_current = NULL, progress_total = NULL,
        progress_updated_at = NULL
    FROM expired
    WHERE task.id = expired.id
    RETURNING task.id, task.task_type, expired.claimed_by
""")

# FOR UPDATE SKIP LOCKED is the standard Postgres job-queue idiom -- two
# workers polling at the same instant simply cannot claim the same row,
# by construction, no application-level locking needed.
_CLAIM_SQL = text("""
    WITH candidate AS (
        SELECT id, lease_minutes FROM tasks
        WHERE status = 'queued' AND task_type = ANY(:task_types)
          -- Queue controls (group_service): a limited key takes only its
          -- owner's tasks and tasks shared with it through a group.
          AND (CAST(:placement_user AS uuid) IS NULL
               OR tasks.owner_user_id = CAST(:placement_user AS uuid)
               OR EXISTS (
                   SELECT 1 FROM worker_group_members donor
                   JOIN worker_group_members sender ON sender.group_id = donor.group_id
                   WHERE donor.user_id = CAST(:placement_user AS uuid) AND donor.serve_tasks
                     AND sender.user_id = tasks.owner_user_id AND sender.share_tasks))
        ORDER BY created_at
        FOR UPDATE SKIP LOCKED
        LIMIT 1
    )
    UPDATE tasks AS task
    SET status = 'claimed', claimed_by = :worker_id, claim_token = :claim_token,
        claimed_at = :now,
        progress_stage = 'claimed', progress_message = 'Worker claimed task',
        progress_current = NULL, progress_total = NULL,
        progress_updated_at = :now,
        lease_expires_at = :now + make_interval(
            mins => COALESCE(CAST(:lease_minutes AS integer), candidate.lease_minutes)
        )
    FROM candidate
    WHERE task.id = candidate.id
    RETURNING task.id, task.task_type, task.payload, task.lease_minutes,
              task.status, task.result, task.error, task.claimed_by,
              task.claim_token, task.created_at, task.claimed_at,
              task.lease_expires_at, task.completed_at,
              task.progress_stage, task.progress_message,
              task.progress_current, task.progress_total,
              task.progress_updated_at, task.expires_at
""")


class _System:
    id = "system:lease-expired"
    owner_user_id = None


def claim_next(db: Session, task_types: list[str], worker_id: str,
               lease_minutes: int | None = None, actor=None,
               placement_user: str | None = None) -> dict | None:
    """Returns a dict (not an ORM Task -- this is a raw claimed snapshot,
    including claim_token which the worker must present to complete/fail)
    or None if nothing queued matches task_types."""
    if lease_minutes is not None and lease_minutes <= 0:
        raise TaskServiceError("lease_minutes must be greater than zero")

    now = _now()
    for expired in db.execute(_RECLAIM_SQL, {"task_types": task_types, "now": now}).all():
        # The worker that held it may still have seen the data; keep that visible.
        _event(db, expired.id, expired.task_type, "reclaimed", _System,
               worker_id=expired.claimed_by)

    claim_token = str(uuid.uuid4())
    row = db.execute(_CLAIM_SQL, {
        "worker_id": worker_id,
        "claim_token": claim_token,
        "now": now,
        "lease_minutes": lease_minutes,
        "task_types": task_types,
        "placement_user": placement_user,
    }).mappings().first()
    if row is not None:
        _event(db, row["id"], row["task_type"], "claimed", actor, worker_id=worker_id)
    db.commit()
    if row is None:
        return None
    # Raw SQL (unlike ORM access) doesn't go through Task.id's as_uuid=False
    # coercion -- psycopg hands back a real uuid.UUID here. Normalize to str
    # so every caller (JSON serialization, string comparisons against
    # ORM-loaded Task.id) sees the same type regardless of which path
    # produced the id.
    result = dict(row)
    result["id"] = str(result["id"])
    return result


def complete_task(db: Session, task_id: str, claim_token: str, result: dict,
                  actor=None) -> Task:
    task = get_task(db, task_id)
    if task.status != "claimed":
        raise TaskServiceError(f"task {task_id} is not claimed (status={task.status})")
    if task.claim_token != claim_token:
        raise TaskServiceError(f"task {task_id} claim_token mismatch -- stale claim, "
                               "this task was reclaimed by someone else")
    task.status = "done"
    task.result = result
    task.completed_at = _now()
    task.progress_stage = "complete"
    task.progress_message = "Task completed"
    task.progress_updated_at = task.completed_at
    _event(db, task.id, task.task_type, "completed", actor, worker_id=task.claimed_by)
    db.commit()
    db.refresh(task)
    return task


def fail_task(db: Session, task_id: str, claim_token: str, error: str, actor=None) -> Task:
    task = get_task(db, task_id)
    if task.status != "claimed":
        raise TaskServiceError(f"task {task_id} is not claimed (status={task.status})")
    if task.claim_token != claim_token:
        raise TaskServiceError(f"task {task_id} claim_token mismatch -- stale claim, "
                               "this task was reclaimed by someone else")
    task.status = "failed"
    task.error = error
    task.completed_at = _now()
    task.progress_stage = "failed"
    task.progress_message = error[:500]
    task.progress_updated_at = task.completed_at
    _event(db, task.id, task.task_type, "failed", actor, worker_id=task.claimed_by)
    db.commit()
    db.refresh(task)
    return task
