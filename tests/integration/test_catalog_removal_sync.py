"""QD-36: catalog sync removes medications without touching patients' treatment (AC1–AC5).

Shared helpers for the other `test_catalog_removal_*` modules live here too."""

from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from tests.integration.conftest import ADMIN_URL

from drugtime.modules.adherence import api as adherence
from drugtime.modules.catalog.service import run_sync
from drugtime.modules.medication import api as medication
from drugtime.shared.db import SqlUnitOfWork, unit_of_work

SOURCE = "duoc_thu_qg"
# Filler entries keep the source large enough that removing one or two of a test's own
# entries stays under the 5% mass-removal threshold.
FILLER = [(f"itest-qd36-filler-{i:03d}", f"QD36 filler {i:03d}") for i in range(60)]


class Catalog:
    """Drives real `run_sync` calls for one source, listing every entry that should stay."""

    def __init__(self, engine, admin_engine):
        self.engine = engine
        self.admin_engine = admin_engine

    @contextmanager
    def _uow(self):
        with self.engine.begin() as connection:
            yield SqlUnitOfWork(connection)

    def close_open_runs(self) -> None:
        """Another test (or an aborted run) must not leave the source blocked."""
        with self.admin_engine.begin() as c:
            c.execute(
                text(
                    "UPDATE catalog_sync_runs SET status='that_bai', "
                    "finished_at=greatest(now(), started_at) "
                    "WHERE source=CAST(:s AS catalog_source) AND status='dang_chay'"
                ),
                {"s": SOURCE},
            )
            c.execute(
                text(
                    "UPDATE catalog_sync_runs SET status='bi_tu_choi', "
                    "finished_at=greatest(now(), started_at), "
                    "review_note='itest cleanup' "
                    "WHERE source=CAST(:s AS catalog_source) AND status='cho_duyet'"
                ),
                {"s": SOURCE},
            )

    def active(self) -> dict[str, str]:
        with self.admin_engine.connect() as c:
            rows = c.execute(
                text(
                    "SELECT source_ref, name FROM medications "
                    "WHERE source=CAST(:s AS catalog_source) AND deleted_at IS NULL"
                ),
                {"s": SOURCE},
            ).all()
        return dict(rows)

    def sync(
        self,
        add: dict[str, str] | None = None,
        *,
        drop: set[str] = frozenset(),
        withdrawn: set[str] = frozenset(),
    ) -> int:
        """One sync whose listing is every active entry minus `drop`, plus `add`.

        Entries in `withdrawn` are listed with the withdrawn-registration flag."""
        listing = {**dict(FILLER), **self.active(), **(add or {})}
        rows = [
            {"source_ref": ref, "name": name, "withdrawn": ref in withdrawn}
            for ref, name in listing.items()
            if ref not in drop
        ]
        before = self.latest_run()
        run_sync(
            self._uow, source=SOURCE, fetch=lambda: [b"listing"], parse=lambda _payload: rows
        )
        run_id = self.latest_run()
        assert run_id != before, "sync did not start; another run is open for the source"
        return run_id

    def latest_run(self) -> int:
        with self.admin_engine.connect() as c:
            return c.execute(
                text(
                    "SELECT coalesce(max(id), 0) FROM catalog_sync_runs "
                    "WHERE source=CAST(:s AS catalog_source)"
                ),
                {"s": SOURCE},
            ).scalar_one()

    def run(self, run_id: int) -> dict:
        with self.admin_engine.connect() as c:
            return dict(
                c.execute(
                    text(
                        "SELECT status::text AS status, pending_removal_count, review_note, "
                        "reviewed_by FROM catalog_sync_runs WHERE id=:i"
                    ),
                    {"i": run_id},
                )
                .one()
                ._mapping
            )

    def medication(self, ref: str) -> dict:
        with self.admin_engine.connect() as c:
            return dict(
                c.execute(
                    text(
                        "SELECT id, catalog_status::text AS catalog_status, deleted_at, "
                        "removal_notified_at FROM medications "
                        "WHERE source=CAST(:s AS catalog_source) AND source_ref=:r"
                    ),
                    {"s": SOURCE, "r": ref},
                )
                .one()
                ._mapping
            )

    def new_entries(self, count: int = 1) -> dict[str, str]:
        """Fresh active entries (listed by one sync) for a single test."""
        entries = {f"itest-qd36-{uuid4().hex}": f"QD36 thuốc {i}" for i in range(count)}
        self.sync(entries)
        return entries


@pytest.fixture
def catalog(admin_engine):
    engine = create_engine(ADMIN_URL)
    helper = Catalog(engine, admin_engine)
    helper.close_open_runs()
    yield helper
    helper.close_open_runs()
    engine.dispose()


@pytest.fixture
def worker_uow(role_engines):
    """Unit of work as `worker_role`, the role the job runner uses."""

    @contextmanager
    def factory():
        with role_engines["worker_role"].begin() as connection:
            yield SqlUnitOfWork(connection)

    return factory


@pytest.fixture
def run_alert_job(worker_uow):
    """run_alert_job() -> pushes sent by one run of the catalog removal alert job."""

    def run() -> list:
        sent: list = []
        adherence.notify_catalog_removals(worker_uow, notifier=SimpleNamespace(send=sent.extend))
        return sent

    return run


def take(client, auth, user, medication_id, body) -> dict:
    response = client.post("/medications", json=body(medication_id), headers=auth(user))
    assert response.status_code == 201, response.text
    return response.json()


def add_token(db, user) -> str:
    token = f"itest-token-{uuid4().hex}"
    db.execute(
        text(
            "INSERT INTO device_tokens (user_id, fcm_token, platform) "
            "VALUES (:u, :t, 'android')"
        ),
        {"u": user, "t": token},
    )
    return token


def test_withdrawn_keeps_schedule_and_reminders__AC1_AC2(
    catalog, client, make, auth, scheduled_body
):
    ref, _name = next(iter(catalog.new_entries().items()))
    med_id = catalog.medication(ref)["id"]
    patient = make.user()
    created = take(client, auth, patient, med_id, scheduled_body)
    um_id = created["id"]
    schedules_before = make.schedules(um_id)
    row_before = make.medication_row(um_id)

    catalog.sync(withdrawn={ref})

    assert catalog.medication(ref)["catalog_status"] == "rut_so_dang_ky"
    assert make.schedules(um_id) == schedules_before
    assert make.medication_row(um_id) == row_before
    with unit_of_work() as uow:
        for schedule in schedules_before:
            context = medication.reminder_context(uow, schedule["id"])
            # Worker sinh nhắc khi lịch còn hiệu lực và thuốc chưa ngừng/xoá.
            assert context.unavailable is False
            assert context.ended_at is None

    response = client.get(f"/medications/{um_id}", headers=auth(patient))
    assert response.status_code == 200
    drug = response.json()["medication"]
    assert drug["catalog_status"] == "rut_so_dang_ky"
    assert drug["catalog_removed_at"] is not None


def test_status_by_reason__AC2(catalog, client, admin_auth):
    entries = catalog.new_entries(2)
    missing, deleted = entries
    _admin, headers = admin_auth
    deleted_id = catalog.medication(deleted)["id"]
    assert client.delete(f"/admin/medications/{deleted_id}", headers=headers).status_code == 204

    catalog.sync(drop={missing})

    assert catalog.medication(missing)["catalog_status"] == "khong_con_trong_nguon"
    assert catalog.medication(deleted)["catalog_status"] == "admin_go"
    for ref in entries:
        assert catalog.medication(ref)["deleted_at"] is not None


def test_removed_medication_cannot_be_added__AC3(catalog, client, make, auth, scheduled_body):
    ref = next(iter(catalog.new_entries()))
    med_id = catalog.medication(ref)["id"]
    patient = make.user()
    original = scheduled_body(med_id)
    first = client.post("/medications", json=original, headers=auth(patient))
    assert first.status_code == 201

    catalog.sync(withdrawn={ref})

    fresh = client.post("/medications", json=scheduled_body(med_id), headers=auth(patient))
    # OpenAPI: thuốc danh mục không tồn tại là 422 (404 chỉ dành cho replay thuốc đã xoá).
    assert fresh.status_code == 422
    assert fresh.json() == {"detail": "catalog_medication_not_found"}
    replay = client.post("/medications", json=original, headers=auth(patient))
    assert replay.status_code in (200, 201)
    assert replay.json()["id"] == first.json()["id"]


def test_repeat_sync_keeps_removed_at_and_no_new_alert__AC4(
    catalog, client, make, auth, scheduled_body, run_alert_job, db
):
    ref = next(iter(catalog.new_entries()))
    med_id = catalog.medication(ref)["id"]
    patient = make.user()
    take(client, auth, patient, med_id, scheduled_body)
    token = add_token(db, patient)

    catalog.sync(withdrawn={ref})
    removed_at = catalog.medication(ref)["deleted_at"]
    first = [a for a in run_alert_job() if a.device_token == token]
    assert len(first) == 1

    catalog.sync(add={ref: "QD36 thuốc 0"}, withdrawn={ref})
    again = catalog.medication(ref)
    assert again["deleted_at"] == removed_at
    assert again["catalog_status"] == "rut_so_dang_ky"
    assert [a for a in run_alert_job() if a.device_token == token] == []


def test_admin_removed_not_restored_by_sync__AC5(catalog, client, admin_auth):
    ref, name = next(iter(catalog.new_entries().items()))
    med_id = catalog.medication(ref)["id"]
    _admin, headers = admin_auth
    assert client.delete(f"/admin/medications/{med_id}", headers=headers).status_code == 204
    removed_at = catalog.medication(ref)["deleted_at"]

    catalog.sync(add={ref: name})

    after = catalog.medication(ref)
    assert after["catalog_status"] == "admin_go"
    assert after["deleted_at"] == removed_at
