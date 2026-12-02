"""Giao diện công khai của consent."""

from collections.abc import Callable, Sequence
from uuid import UUID

from drugtime.modules.consent.adapters.inbound.deletion_http import router as deletion_router
from drugtime.modules.consent.adapters.inbound.http import router, set_consent_withdrawn_hook
from drugtime.modules.consent.adapters.outbound.sql_consent import (
    SqlConsents,
    SqlDeletionRequests,
)
from drugtime.modules.consent.adapters.outbound.sql_deletion_creation import SqlDeletionCreation
from drugtime.modules.consent.application import execute_erasure as _erasure
from drugtime.modules.consent.application.ports import AccountRemover, UserDataEraser
from drugtime.modules.consent.domain.consent import check_document_version
from drugtime.modules.consent.domain.purpose import Purpose
from drugtime.shared.uow import UnitOfWork

__all__ = [
    "check_document_version",
    "configure",
    "lock_active_consent",
    "AccountRemover",
    "Purpose",
    "UserDataEraser",
    "execute_erasure",
    "eraser",
    "has_active_consent",
    "is_pending_deletion",
    "pending_erasure_ids",
    "router",
]

router.include_router(deletion_router)


class _Eraser:
    name = "consent"

    def erase_user(self, uow: UnitOfWork, user_id: UUID) -> None:
        SqlDeletionCreation().erase_otp(uow, user_id)


eraser = _Eraser()


def is_pending_deletion(uow: UnitOfWork, user_id: UUID) -> bool:
    pending = SqlDeletionCreation().pending(uow, user_id)
    return pending is not None and pending.scheduled_deletion_at is not None


def has_active_consent(uow: UnitOfWork, user_id: UUID, purpose: Purpose | str) -> bool:
    return SqlConsents().has_active(uow, user_id, str(purpose))


def execute_erasure(
    request_id: int,
    *,
    erasers: Sequence[UserDataEraser],
    account_remover: AccountRemover,
    uow_factory,
) -> None:
    _erasure.execute_erasure(
        request_id,
        requests=SqlDeletionRequests(),
        erasers=erasers,
        account_remover=account_remover,
        uow_factory=uow_factory,
    )


def pending_erasure_ids(uow_factory) -> list[int]:
    return _erasure.pending_request_ids(SqlDeletionRequests(), uow_factory)


def lock_active_consent(uow: UnitOfWork, user_id: UUID, purpose: Purpose | str) -> bool:
    """Hold a SHARE lock on effective consent until the caller's transaction ends."""
    return SqlConsents().lock_active(uow, user_id, str(purpose))


def configure(*, on_consent_withdrawn: Callable[[UUID, str], None] | None = None) -> None:
    """Composition root nối callback hậu kiểm khi rút consent (task 6.01)."""
    set_consent_withdrawn_hook(on_consent_withdrawn)
