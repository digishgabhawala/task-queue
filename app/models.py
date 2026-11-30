import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from .db import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Task(Base):
    """A generic unit of work. task_type/payload/result are deliberately
    opaque to this table -- the queue doesn't know or care what they mean,
    only the producer and worker that agree on a given task_type's shape
    need to. See TESTING.md / README.md for the claim/lease/retry model."""
    __tablename__ = "tasks"

    id = Column(UUID(as_uuid=False), primary_key=True, default=lambda: str(uuid.uuid4()))
    task_type = Column(String, nullable=False, index=True)
    payload = Column(JSONB, nullable=False)
    # Producer-selected claim duration. Workers normally honor this value;
    # claim_next() retains an explicit override for worker-specific cases.
    lease_minutes = Column(Integer, nullable=False)

    # queued -> claimed -> done | failed
    status = Column(String, nullable=False, default="queued", index=True)

    result = Column(JSONB, nullable=True)
    error = Column(Text, nullable=True)

    claimed_by = Column(String, nullable=True)
    claim_token = Column(String, nullable=True)

    created_at = Column(DateTime(timezone=True), default=_now, nullable=False)
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    progress_stage = Column(String, nullable=True)
    progress_message = Column(Text, nullable=True)
    progress_current = Column(Integer, nullable=True)
    progress_total = Column(Integer, nullable=True)
    progress_updated_at = Column(DateTime(timezone=True), nullable=True)
    # Row is eligible for deletion by the pg_cron cleanup job once past this
    # (see supabase/migrations) -- set at submission time so even a task
    # that's never claimed still gets swept eventually.
    expires_at = Column(DateTime(timezone=True), nullable=False)
    # The producer identity that submitted the task (e.g. "producer:showrun").
    # Null for tasks from before 2026-11-30; those stay readable by any producer.
    submitted_by = Column(String, nullable=True)
    # The person behind the task, named by the producer; decides group placement.
    owner_user_id = Column(UUID(as_uuid=False), nullable=True)


class TaskEvent(Base):
    """Activity log: who submitted, claimed, completed or failed a task.
    Identities and times only -- never payloads, results or errors."""
    __tablename__ = "task_events"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    task_id = Column(UUID(as_uuid=False), nullable=False, index=True)
    task_type = Column(String, nullable=False)
    event = Column(String, nullable=False)
    actor = Column(String, nullable=False)
    actor_user_id = Column(UUID(as_uuid=False), nullable=True)
    worker_id = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), default=_now, nullable=False)


class Worker(Base):
    """A registered worker installation and its most recent live session.

    Online/offline is derived from last_heartbeat_at at read time. Keeping the
    row when a worker disappears gives the admin UI useful history without a
    scheduler that continually flips stored status flags.
    """
    __tablename__ = "workers"

    id = Column(String, primary_key=True)
    name = Column(String, nullable=False)
    session_id = Column(String, nullable=False)
    capabilities = Column(JSONB, nullable=False, default=dict)
    # Worker-reported machine status (memory, managed services). Opaque to the
    # queue, same as capabilities -- the producer/worker pair owns its shape.
    details = Column(JSONB, nullable=False, default=dict)
    version = Column(String, nullable=True)
    state = Column(String, nullable=False, default="idle")
    current_task_id = Column(
        UUID(as_uuid=False), ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True)
    registered_at = Column(DateTime(timezone=True), default=_now, nullable=False)
    session_started_at = Column(DateTime(timezone=True), default=_now, nullable=False)
    last_heartbeat_at = Column(DateTime(timezone=True), default=_now, nullable=False, index=True)
    # Owner of the self-service worker key used at registration; null for
    # environment (WORKER_API_KEYS) keys.
    owner_user_id = Column(UUID(as_uuid=False), nullable=True)


class Artifact(Base):
    """Binary result storage (images, eventually other media) -- metadata
    here, bytes live in Supabase Storage under storage_path. Referenced from
    a Task's `result` JSON by id (e.g. {"image_artifact_id": "..."}), never
    embedded directly -- keeps Task rows small and the queue's result shape
    uniform (always JSON) regardless of task type."""
    __tablename__ = "artifacts"

    id = Column(UUID(as_uuid=False), primary_key=True, default=lambda: str(uuid.uuid4()))
    content_type = Column(String, nullable=False)
    size_bytes = Column(BigInteger, nullable=False)
    storage_path = Column(String, nullable=False)
    created_at = Column(DateTime(timezone=True), default=_now, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)


class WorkerKey(Base):
    """A user's self-service worker key. Only the sha256 hex of the key and
    its first 8 characters (for display) are stored; the raw key is shown to
    the user once at creation and never persisted."""
    __tablename__ = "worker_keys"

    id = Column(UUID(as_uuid=False), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(UUID(as_uuid=False), nullable=False)
    name = Column(String, nullable=False)
    key_hash = Column(String, nullable=False, unique=True)
    key_prefix = Column(String, nullable=False)
    created_at = Column(DateTime(timezone=True), default=_now, nullable=False)
    last_used_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    revoked_by = Column(String, nullable=True)  # an admin's email, when not the key's user


class WorkerGroup(Base):
    """Friends who trust each other's machines (security Phase B, Option 3)."""
    __tablename__ = "worker_groups"

    id = Column(UUID(as_uuid=False), primary_key=True, default=lambda: str(uuid.uuid4()))
    name = Column(String, nullable=False)
    created_by = Column(UUID(as_uuid=False), nullable=False)
    created_at = Column(DateTime(timezone=True), default=_now, nullable=False)


class WorkerGroupMember(Base):
    __tablename__ = "worker_group_members"

    group_id = Column(UUID(as_uuid=False), ForeignKey("worker_groups.id", ondelete="CASCADE"),
                      primary_key=True)
    user_id = Column(UUID(as_uuid=False), primary_key=True)
    role = Column(String, nullable=False)  # owner | member
    share_tasks = Column(Boolean, nullable=False, default=False)  # group machines may run my tasks
    serve_tasks = Column(Boolean, nullable=False, default=False)  # my machines may run group tasks
    joined_at = Column(DateTime(timezone=True), default=_now, nullable=False)


class WorkerGroupInvite(Base):
    """A single-use invite code. Only its sha256 is stored."""
    __tablename__ = "worker_group_invites"

    id = Column(UUID(as_uuid=False), primary_key=True, default=lambda: str(uuid.uuid4()))
    group_id = Column(UUID(as_uuid=False), ForeignKey("worker_groups.id", ondelete="CASCADE"),
                      nullable=False)
    code_hash = Column(String, nullable=False, unique=True)
    created_by = Column(UUID(as_uuid=False), nullable=False)
    created_at = Column(DateTime(timezone=True), default=_now, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    used_by = Column(UUID(as_uuid=False), nullable=True)
    used_at = Column(DateTime(timezone=True), nullable=True)
