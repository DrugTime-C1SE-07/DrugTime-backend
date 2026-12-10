"""SQL persistence for catalog synchronization."""

import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict
from datetime import datetime

from sqlalchemy import exc as sa_exc
from sqlalchemy import text

from drugtime.modules.catalog.domain.ingredient_matching import build_index, match_ingredients
from drugtime.modules.catalog.normalize import NormalizedMedication
from drugtime.shared.uow import UnitOfWork

# Status after a sync row meets an existing entry (QD-36, Q3: the source wins):
# - active stays active here; active -> rut_so_dang_ky goes through the removal plan, which
#   the mass-removal guard may hold for review;
# - a withdrawn row turns any removed entry into rut_so_dang_ky, keeping its removal time;
# - admin_go survives a row that is not withdrawn;
# - rut_so_dang_ky and khong_con_trong_nguon come back to active.
_NEXT_STATUS = (
    "CASE WHEN medications.catalog_status = 'active' THEN 'active'::catalog_status "
    "WHEN EXCLUDED.catalog_status = 'rut_so_dang_ky' THEN 'rut_so_dang_ky'::catalog_status "
    "WHEN medications.catalog_status = 'admin_go' THEN 'admin_go'::catalog_status "
    "ELSE 'active'::catalog_status END"
)
_UPSERT = text(
    "INSERT INTO medications "
    "(name, raw_active_ingredient, strength_text, dosage_form, manufacturer_name, "
    "manufacturer_country, packaging_spec, source, source_ref, catalog_status, deleted_at, "
    "removal_notified_at) VALUES "
    "(:name, :raw_active_ingredient, :strength_text, :dosage_form, :manufacturer_name, "
    ":manufacturer_country, :packaging_spec, :source, :source_ref, "
    "CASE WHEN :withdrawn THEN 'rut_so_dang_ky'::catalog_status "
    "ELSE 'active'::catalog_status END, "
    # A new entry that is already withdrawn has no patients yet, so nobody is notified.
    "CASE WHEN :withdrawn THEN now() END, CASE WHEN :withdrawn THEN now() END) "
    "ON CONFLICT (source, source_ref) DO UPDATE SET "
    "name=EXCLUDED.name, raw_active_ingredient=EXCLUDED.raw_active_ingredient, "
    "strength_text=EXCLUDED.strength_text, dosage_form=EXCLUDED.dosage_form, "
    "manufacturer_name=EXCLUDED.manufacturer_name, "
    "manufacturer_country=EXCLUDED.manufacturer_country, "
    "packaging_spec=EXCLUDED.packaging_spec, "
    f"catalog_status={_NEXT_STATUS}, "
    f"deleted_at=CASE WHEN {_NEXT_STATUS} = 'active' THEN NULL "
    "ELSE medications.deleted_at END, "
    f"removal_notified_at=CASE WHEN {_NEXT_STATUS} = 'active' THEN NULL "
    "ELSE medications.removal_notified_at END"
)


_UNLINK = (
    "DELETE FROM medication_active_ingredients "
    "WHERE (medication_id, active_ingredient_id) IN "
    "(SELECT * FROM unnest(CAST(:meds AS bigint[]), CAST(:ings AS bigint[])))"
)
_LINK = (
    "INSERT INTO medication_active_ingredients (medication_id, active_ingredient_id) "
    "SELECT * FROM unnest(CAST(:meds AS bigint[]), CAST(:ings AS bigint[])) "
    "ON CONFLICT (medication_id, active_ingredient_id) DO NOTHING"
)


def _pairs_statement(uow: UnitOfWork, sql: str, pairs: set[tuple[int, int]]) -> None:
    if pairs:
        meds, ings = zip(*sorted(pairs), strict=True)
        uow.connection.execute(text(sql), {"meds": list(meds), "ings": list(ings)})


class CatalogSyncRepository:
    def latest_success_at(self, uow: UnitOfWork, source: str) -> datetime | None:
        return uow.connection.execute(
            text(
                "SELECT max(finished_at) FROM catalog_sync_runs "
                "WHERE source=:source AND status='thanh_cong'"
            ),
            {"source": source},
        ).scalar_one()

    def is_running(self, uow: UnitOfWork, source: str) -> bool:
        return bool(
            uow.connection.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM catalog_sync_runs "
                    "WHERE source=:source AND status='dang_chay')"
                ),
                {"source": source},
            ).scalar_one()
        )

    def is_pending_review(self, uow: UnitOfWork, source: str) -> bool:
        return bool(
            uow.connection.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM catalog_sync_runs "
                    "WHERE source=:source AND status='cho_duyet')"
                ),
                {"source": source},
            ).scalar_one()
        )

    def start_run(self, uow: UnitOfWork, source: str, triggered_by: str) -> int | None:
        row = uow.connection.execute(
            text(
                "INSERT INTO catalog_sync_runs (source, triggered_by) "
                "VALUES (:source, :triggered_by) "
                "ON CONFLICT DO NOTHING RETURNING id"
            ),
            {"source": source, "triggered_by": triggered_by},
        ).one_or_none()
        return None if row is None else int(row.id)

    def upsert_medications(
        self, uow: UnitOfWork, source: str, medications: Iterable[NormalizedMedication]
    ) -> tuple[int, int, list[str]]:
        rows_by_ref = {
            item.source_ref: {**asdict(item), "source": source} for item in medications
        }
        rows = list(rows_by_ref.values())
        if not rows:
            return 0, 0, []

        existing = {
            row.source_ref
            for row in uow.connection.execute(
                text("SELECT source_ref FROM medications WHERE source=:source"),
                {"source": source},
            )
        }
        try:
            with uow.connection.begin_nested():
                uow.connection.execute(_UPSERT, rows)
        except (sa_exc.IntegrityError, sa_exc.DataError):
            inserted = updated = 0
            failed_refs: list[str] = []
            for row in rows:
                try:
                    with uow.connection.begin_nested():
                        uow.connection.execute(_UPSERT, row)
                except (sa_exc.IntegrityError, sa_exc.DataError):
                    failed_refs.append(str(row["source_ref"]))
                    continue
                if row["source_ref"] in existing:
                    updated += 1
                else:
                    inserted += 1
                    existing.add(row["source_ref"])
            return inserted, updated, failed_refs

        updated = 0
        for row in rows:
            if row["source_ref"] in existing:
                updated += 1
            else:
                existing.add(row["source_ref"])
        return len(rows) - updated, updated, []

    def active_refs(self, uow: UnitOfWork, source: str) -> set[str]:
        return set(
            uow.connection.execute(
                text(
                    "SELECT source_ref FROM medications "
                    "WHERE source=:source AND catalog_status='active'"
                ),
                {"source": source},
            ).scalars()
        )

    def apply_removals(
        self, uow: UnitOfWork, source: str, removals: Mapping[str, str]
    ) -> int:
        """Remove the planned entries that are still active; returns how many changed."""
        if not removals:
            return 0
        return uow.connection.execute(
            text(
                "UPDATE medications m SET catalog_status = CAST(p.status AS catalog_status), "
                "deleted_at = now() "
                "FROM jsonb_each_text(CAST(:plan AS jsonb)) AS p(ref, status) "
                "WHERE m.source = :source AND m.source_ref = p.ref "
                "AND m.catalog_status = 'active'"
            ),
            {"source": source, "plan": json.dumps(dict(removals))},
        ).rowcount

    def map_ingredients(self, uow: UnitOfWork, source: str) -> tuple[int, int]:
        """Link this source's medications to active_ingredients from `raw_active_ingredient`.

        Idempotent: re-running brings the links in line with the current text. Returns
        (medications linked, medications left without a link)."""
        index = build_index(
            uow.connection.execute(
                text(
                    "SELECT id, standard_name FROM active_ingredients "
                    "UNION ALL SELECT active_ingredient_id, alias_text FROM ingredient_aliases"
                )
            ).tuples()
        )
        medications = uow.connection.execute(
            text("SELECT id, raw_active_ingredient FROM medications WHERE source=:source"),
            {"source": source},
        ).all()
        desired: set[tuple[int, int]] = set()
        linked = 0
        for med in medications:
            ids = match_ingredients(med.raw_active_ingredient, index)
            if ids:
                linked += 1
                desired.update((med.id, i) for i in ids)
        current = set(
            uow.connection.execute(
                text(
                    "SELECT mai.medication_id, mai.active_ingredient_id "
                    "FROM medication_active_ingredients mai "
                    "JOIN medications m ON m.id = mai.medication_id WHERE m.source=:source"
                ),
                {"source": source},
            ).tuples()
        )
        _pairs_statement(uow, _UNLINK, current - desired)
        _pairs_statement(uow, _LINK, desired - current)
        return linked, len(medications) - linked

    def finish_run(
        self,
        uow: UnitOfWork,
        run_id: int,
        *,
        inserted: int,
        updated: int,
        failed: int,
        error_details: dict | None = None,
    ) -> None:
        uow.connection.execute(
            text(
                "UPDATE catalog_sync_runs SET status='thanh_cong', finished_at=now(), "
                "records_inserted=:inserted, records_updated=:updated, records_failed=:failed, "
                "error_details=CAST(:error_details AS jsonb) "
                "WHERE id=:id"
            ),
            {
                "id": run_id,
                "inserted": inserted,
                "updated": updated,
                "failed": failed,
                "error_details": None if error_details is None else json.dumps(error_details),
            },
        )

    def finish_run_pending(
        self,
        uow: UnitOfWork,
        run_id: int,
        *,
        removals: Mapping[str, str],
        inserted: int,
        updated: int,
        failed: int,
        error_details: dict | None = None,
    ) -> None:
        """Close the run without removing anything; an admin approves or rejects it."""
        uow.connection.execute(
            text(
                "UPDATE catalog_sync_runs SET status='cho_duyet', finished_at=now(), "
                "records_inserted=:inserted, records_updated=:updated, records_failed=:failed, "
                "error_details=CAST(:error_details AS jsonb), "
                "pending_removals=CAST(:removals AS jsonb), pending_removal_count=:count "
                "WHERE id=:id"
            ),
            {
                "id": run_id,
                "inserted": inserted,
                "updated": updated,
                "failed": failed,
                "error_details": None if error_details is None else json.dumps(error_details),
                "removals": json.dumps(dict(removals)),
                "count": len(removals),
            },
        )

    def fail_run(
        self,
        uow: UnitOfWork,
        run_id: int,
        error_details: dict,
        *,
        failed: int = 0,
    ) -> None:
        uow.connection.execute(
            text(
                "UPDATE catalog_sync_runs SET status='that_bai', finished_at=now(), "
                "records_inserted=0, records_updated=0, records_failed=:failed, "
                "error_details=CAST(:error_details AS jsonb) WHERE id=:id"
            ),
            {"id": run_id, "failed": failed, "error_details": json.dumps(error_details)},
        )
