"""Thin Celery wrappers for catalog application services."""

import httpx
from sqlalchemy.exc import OperationalError

from drugtime.modules.catalog.fetchers import fetch_dav_drugbank_pages
from drugtime.modules.catalog.parsers.dav_drugbank import parse
from drugtime.modules.catalog.service import run_sync
from drugtime.shared.celery import celery_app
from drugtime.shared.config import get_settings
from drugtime.shared.db import pinned_session


class TransientCatalogSyncError(RuntimeError):
    """Retryable transport or database failure during catalog synchronization."""


def _is_transient_http_error(exc: httpx.HTTPStatusError) -> bool:
    return exc.response.status_code == 429 or exc.response.status_code >= 500


@celery_app.task(
    bind=True,
    name="catalog.sync",
    acks_late=True,
    reject_on_worker_lost=True,
    autoretry_for=(TransientCatalogSyncError,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def sync_catalog(
    self,
    source: str | None = None,
    triggered_by: str = "scheduler",
) -> None:
    settings = get_settings()
    source = source or "dav_drugbank"
    if source != "dav_drugbank":
        raise ValueError(f"unsupported catalog source: {source}")
    task_id = getattr(getattr(self, "request", None), "id", None)
    try:
        with pinned_session() as session_uow:
            run_sync(
                session_uow,
                source=source,
                fetch=lambda: fetch_dav_drugbank_pages(settings.catalog_dav_drugbank_url),
                parse=parse,
                triggered_by=triggered_by,
                task_id=task_id,
            )
    except httpx.HTTPStatusError as exc:
        if _is_transient_http_error(exc):
            raise TransientCatalogSyncError("catalog source is temporarily unavailable") from exc
        raise
    except (httpx.TransportError, OperationalError) as exc:
        raise TransientCatalogSyncError("catalog dependency is temporarily unavailable") from exc
