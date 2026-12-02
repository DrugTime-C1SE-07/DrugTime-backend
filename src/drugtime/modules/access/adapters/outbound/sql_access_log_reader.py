"""Read-only SQL adapter for listing access_logs with filters and pagination."""

from sqlalchemy import text

from drugtime.modules.access.domain.log_entry import AccessLogEntry, AccessLogFilter
from drugtime.modules.access.domain.rules import ActorRole, Scope
from drugtime.shared.uow import UnitOfWork

_MAX_PG_BIGINT = (1 << 63) - 1

_WHERE = """
WHERE (CAST(:patient_id AS uuid) IS NULL OR patient_user_id = CAST(:patient_id AS uuid))
  AND (CAST(:actor_id AS uuid) IS NULL OR actor_user_id = CAST(:actor_id AS uuid))
  AND (
        CAST(:actor_role AS access_actor_role) IS NULL
        OR actor_role = CAST(:actor_role AS access_actor_role)
      )
  AND (
        CAST(:data_scope AS access_data_scope) IS NULL
        OR data_scope = CAST(:data_scope AS access_data_scope)
      )
  AND (CAST(:result AS access_result) IS NULL OR result = CAST(:result AS access_result))
  AND (CAST(:from_at AS timestamptz) IS NULL OR accessed_at >= CAST(:from_at AS timestamptz))
  AND (CAST(:to_at AS timestamptz) IS NULL OR accessed_at <= CAST(:to_at AS timestamptz))
"""

_SELECT_SQL = text(
    "SELECT id, actor_user_id, actor_role::text AS actor_role, "
    "patient_user_id, data_scope::text AS data_scope, result::text AS result, "
    "rejection_reason, accessed_at, count(*) OVER() AS total "
    f"FROM access_logs {_WHERE} "
    "ORDER BY accessed_at DESC, id DESC LIMIT :limit OFFSET :offset"
)

_COUNT_SQL = text(f"SELECT count(*) FROM access_logs {_WHERE}")


class SqlAccessLogReader:
    """Read-only query adapter over append-only access_logs."""

    def list_logs(
        self, uow: UnitOfWork, flt: AccessLogFilter
    ) -> tuple[list[AccessLogEntry], int]:
        filter_params = {
            "patient_id": flt.patient_id,
            "actor_id": flt.actor_id,
            "actor_role": None if flt.actor_role is None else flt.actor_role.value,
            "data_scope": None if flt.data_scope is None else flt.data_scope.value,
            "result": flt.result,
            "from_at": flt.from_at,
            "to_at": flt.to_at,
        }
        if flt.skip > _MAX_PG_BIGINT:
            total = int(uow.connection.execute(_COUNT_SQL, filter_params).scalar_one())
            return [], total

        rows = uow.connection.execute(
            _SELECT_SQL,
            {**filter_params, "limit": flt.limit, "offset": flt.skip},
        ).all()
        if rows:
            total = int(rows[0].total)
        else:
            total = int(uow.connection.execute(_COUNT_SQL, filter_params).scalar_one())

        entries = [
            AccessLogEntry(
                id=int(row.id),
                actor_user_id=row.actor_user_id,
                actor_role=ActorRole(row.actor_role),
                patient_user_id=row.patient_user_id,
                data_scope=Scope(row.data_scope),
                result=row.result,
                rejection_reason=row.rejection_reason,
                accessed_at=row.accessed_at,
            )
            for row in rows
        ]
        return entries, total
