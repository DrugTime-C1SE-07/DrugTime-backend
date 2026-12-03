"""Application use case for triggering manual catalog synchronization."""

from collections.abc import Callable

from kombu.exceptions import KombuError

from drugtime.modules.catalog.domain.sync_run import CatalogSyncSource
from drugtime.shared.errors import Conflict, ServiceUnavailable
from drugtime.shared.uow import UnitOfWork


def trigger_catalog_sync(
    uow: UnitOfWork,
    source: CatalogSyncSource,
    *,
    is_running: Callable[[UnitOfWork, str], bool],
    enqueue: Callable[..., str],
) -> str:
    """Enqueue a manual catalog sync unless the source already has a running job."""
    if is_running(uow, source.value):
        raise Conflict("sync_already_running")
    try:
        return enqueue(source.value, triggered_by="admin_thu_cong")
    except (KombuError, OSError) as exc:
        raise ServiceUnavailable("sync_queue_unavailable") from exc
