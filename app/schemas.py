from __future__ import annotations

import json
import uuid
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class TaskSubmitRequest(BaseModel):
    task_type: str
    payload: dict
    lease_minutes: int | None = Field(default=None, gt=0)
    retention_hours: int | None = Field(default=None, gt=0)
    # The person behind the task; decides group placement (TASK_PLACEMENT=groups).
    owner_user_id: uuid.UUID | None = None


class TaskCompleteRequest(BaseModel):
    claim_token: str
    result: dict


class TaskFailRequest(BaseModel):
    claim_token: str
    error: str


class ClaimCheckRequest(BaseModel):
    claim_token: str = Field(max_length=200)


class WorkerRegisterRequest(BaseModel):
    worker_id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    session_id: str = Field(min_length=1, max_length=200)
    capabilities: dict = Field(default_factory=dict)
    version: str | None = Field(default=None, max_length=100)


class WorkerHeartbeatRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=200)
    state: Literal["idle", "busy"]
    current_task_id: str | None = None
    claim_token: str | None = None
    progress_stage: str | None = Field(default=None, max_length=100)
    progress_message: str | None = Field(default=None, max_length=500)
    progress_current: int | None = Field(default=None, ge=0)
    progress_total: int | None = Field(default=None, gt=0)
    details: dict | None = None

    @field_validator("details")
    @classmethod
    def _details_size(cls, value: dict | None) -> dict | None:
        if value is not None and len(json.dumps(value)) > 4096:
            raise ValueError("details must serialize to at most 4096 bytes")
        return value


class WorkerKeyCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class GroupCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=60)


class GroupSwitchesRequest(BaseModel):
    share_tasks: bool | None = None
    serve_tasks: bool | None = None


class GroupJoinRequest(BaseModel):
    code: str = Field(min_length=8, max_length=100)
