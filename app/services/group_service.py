"""Worker groups: friends who let each other's machines run their tasks
(security Phase B, Option 3, private by default).

Each member has two switches, both off when they join:
- share_tasks: machines of this group may run my tasks.
- serve_tasks: my machines may run this group's tasks.
A task runs on a friend's machine only when the task's owner shares and the
machine's owner serves, in the same group.
"""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from ..config import settings
from ..models import WorkerGroup, WorkerGroupInvite, WorkerGroupMember

MAX_GROUPS_PER_USER = 10
MAX_MEMBERS = 50
INVITE_DAYS = 7
INVITE_PREFIX = "tqg_"


class GroupError(Exception):
    status = 400


class GroupNotFound(GroupError):
    status = 404


class GroupForbidden(GroupError):
    status = 403


class GroupLimit(GroupError):
    status = 409


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def _membership(db: Session, group_id: str, user_id: str) -> WorkerGroupMember:
    member = db.get(WorkerGroupMember, (str(group_id), user_id))
    if member is None:  # another user's group looks unknown
        raise GroupNotFound("Group not found")
    return member


def _group_count(db: Session, user_id: str) -> int:
    return db.scalar(select(func.count()).select_from(WorkerGroupMember)
                     .where(WorkerGroupMember.user_id == user_id)) or 0


def create_group(db: Session, *, user_id: str, name: str) -> WorkerGroup:
    if _group_count(db, user_id) >= MAX_GROUPS_PER_USER:
        raise GroupLimit(f"At most {MAX_GROUPS_PER_USER} groups per person")
    group = WorkerGroup(name=name.strip(), created_by=user_id)
    db.add(group)
    db.flush()
    db.add(WorkerGroupMember(group_id=group.id, user_id=user_id, role="owner"))
    db.commit()
    db.refresh(group)
    return group


_MEMBERS = text("""
    select m.group_id::text as group_id, m.user_id::text as user_id, m.role,
           m.share_tasks, m.serve_tasks, m.joined_at, p.email
    from worker_group_members m
    left join platform.profiles p on p.user_id = m.user_id
    where m.group_id = any(cast(:ids as uuid[]))
    order by m.joined_at
""")


def list_groups(db: Session, *, user_id: str) -> list[dict]:
    """My groups, with members. Members see each other's email, because
    they chose to trust each other by joining."""
    mine = list(db.scalars(select(WorkerGroupMember).where(WorkerGroupMember.user_id == user_id)))
    if not mine:
        return []
    ids = [m.group_id for m in mine]
    groups = {g.id: g for g in db.scalars(select(WorkerGroup).where(WorkerGroup.id.in_(ids)))}
    members: dict[str, list[dict]] = {}
    for row in db.execute(_MEMBERS, {"ids": ids}):
        members.setdefault(row.group_id, []).append({
            "user_id": row.user_id, "email": row.email, "role": row.role,
            "share_tasks": row.share_tasks, "serve_tasks": row.serve_tasks,
            "joined_at": row.joined_at,
        })
    return [{
        "id": groups[m.group_id].id,
        "name": groups[m.group_id].name,
        "created_at": groups[m.group_id].created_at,
        "my_role": m.role,
        "share_tasks": m.share_tasks,
        "serve_tasks": m.serve_tasks,
        "members": members.get(m.group_id, []),
    } for m in sorted(mine, key=lambda m: groups[m.group_id].created_at)]


def set_my_switches(db: Session, *, user_id: str, group_id: str,
                    share_tasks: bool | None, serve_tasks: bool | None) -> WorkerGroupMember:
    member = _membership(db, group_id, user_id)
    if share_tasks is not None:
        member.share_tasks = share_tasks
    if serve_tasks is not None:
        member.serve_tasks = serve_tasks
    db.commit()
    db.refresh(member)
    return member


@dataclass
class CreatedInvite:
    code: str
    expires_at: datetime


def create_invite(db: Session, *, user_id: str, group_id: str) -> CreatedInvite:
    member = _membership(db, group_id, user_id)
    if member.role != "owner":
        raise GroupForbidden("Only the group's owner can invite people")
    code = INVITE_PREFIX + secrets.token_urlsafe(18)
    invite = WorkerGroupInvite(group_id=str(group_id), code_hash=_hash(code), created_by=user_id,
                               expires_at=_now() + timedelta(days=INVITE_DAYS))
    db.add(invite)
    db.commit()
    return CreatedInvite(code=code, expires_at=invite.expires_at)


def join(db: Session, *, user_id: str, code: str) -> WorkerGroup:
    invite = db.scalar(select(WorkerGroupInvite)
                       .where(WorkerGroupInvite.code_hash == _hash(code.strip()))
                       .with_for_update())
    if invite is None or invite.used_at is not None or invite.expires_at <= _now():
        raise GroupNotFound("This invite code is unknown, used or expired")
    if db.get(WorkerGroupMember, (invite.group_id, user_id)) is not None:
        raise GroupLimit("You are already in this group")
    if _group_count(db, user_id) >= MAX_GROUPS_PER_USER:
        raise GroupLimit(f"At most {MAX_GROUPS_PER_USER} groups per person")
    size = db.scalar(select(func.count()).select_from(WorkerGroupMember)
                     .where(WorkerGroupMember.group_id == invite.group_id)) or 0
    if size >= MAX_MEMBERS:
        raise GroupLimit(f"A group holds at most {MAX_MEMBERS} people")
    invite.used_by, invite.used_at = user_id, _now()
    db.add(WorkerGroupMember(group_id=invite.group_id, user_id=user_id, role="member"))
    db.commit()
    return db.get(WorkerGroup, invite.group_id)


def leave(db: Session, *, user_id: str, group_id: str) -> None:
    """Leave a group. When its owner leaves, the group is deleted."""
    member = _membership(db, group_id, user_id)
    if member.role == "owner":
        db.delete(db.get(WorkerGroup, str(group_id)))
    else:
        db.delete(member)
    db.commit()


def remove_member(db: Session, *, user_id: str, group_id: str, member_user_id: str) -> None:
    if _membership(db, group_id, user_id).role != "owner":
        raise GroupForbidden("Only the group's owner can remove people")
    if member_user_id == user_id:
        raise GroupError("Leave the group instead")
    db.delete(_membership(db, group_id, member_user_id))
    db.commit()


def placement_user(caller) -> str | None:
    """Whose sharing rules limit this worker key's claims, or None for no limit.

    Only a user's self-service key is limited, only in "groups" mode, and never
    for the owner's own machines (PLATFORM_WORKER_USERS)."""
    if settings.task_placement != "groups" or caller.owner_user_id is None:
        return None
    if str(caller.owner_user_id).lower() in settings.platform_worker_user_ids:
        return None
    return str(caller.owner_user_id)
