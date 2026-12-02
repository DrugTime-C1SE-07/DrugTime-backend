"""Pydantic schemas for GET /admin/access-logs."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from drugtime.modules.access.domain.log_entry import AccessLogPage, AccessLogView
from drugtime.modules.access.domain.rules import ActorRole, Scope

AccessResultLiteral = Literal["allowed", "denied"]


class ErrorDetail(BaseModel):
    detail: str


class AccessLogItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    actor_user_id: UUID
    actor_name: str | None
    actor_role: ActorRole
    patient_user_id: UUID
    patient_name: str | None
    data_scope: Scope
    result: AccessResultLiteral
    rejection_reason: str | None
    accessed_at: datetime

    @classmethod
    def from_view(cls, view: AccessLogView) -> "AccessLogItem":
        return cls(
            id=view.id,
            actor_user_id=view.actor_user_id,
            actor_name=view.actor_name,
            actor_role=view.actor_role,
            patient_user_id=view.patient_user_id,
            patient_name=view.patient_name,
            data_scope=view.data_scope,
            result=view.result,
            rejection_reason=view.rejection_reason,
            accessed_at=view.accessed_at,
        )


class AccessLogPageOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[AccessLogItem]
    total: int

    @classmethod
    def from_page(cls, page: AccessLogPage) -> "AccessLogPageOut":
        return cls(
            items=[AccessLogItem.from_view(item) for item in page.items],
            total=page.total,
        )
