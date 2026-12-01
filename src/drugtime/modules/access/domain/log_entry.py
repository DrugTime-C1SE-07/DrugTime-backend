"""Domain models and query filter for Admin PDPL access log inspection."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from drugtime.modules.access.domain.rules import ActorRole, Scope

AccessResult = Literal["allowed", "denied"]


@dataclass(frozen=True)
class AccessLogFilter:
    patient_id: UUID | None = None
    actor_id: UUID | None = None
    actor_role: ActorRole | None = None
    data_scope: Scope | None = None
    result: AccessResult | None = None
    from_at: datetime | None = None
    to_at: datetime | None = None
    skip: int = 0
    limit: int = 20


@dataclass(frozen=True)
class AccessLogEntry:
    id: int
    actor_user_id: UUID
    actor_role: ActorRole
    patient_user_id: UUID
    data_scope: Scope
    result: AccessResult
    rejection_reason: str | None
    accessed_at: datetime


@dataclass(frozen=True)
class AccessLogView:
    id: int
    actor_user_id: UUID
    actor_name: str | None
    actor_role: ActorRole
    patient_user_id: UUID
    patient_name: str | None
    data_scope: Scope
    result: AccessResult
    rejection_reason: str | None
    accessed_at: datetime


@dataclass(frozen=True)
class AccessLogPage:
    items: list[AccessLogView]
    total: int
