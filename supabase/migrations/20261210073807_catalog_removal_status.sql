BEGIN;

-- Why a catalog entry is unavailable for new selection. deleted_at stays the removal time
-- (existing queries keep filtering on it); the CHECK keeps the two in lockstep (QD-36).
ALTER TABLE medications
    ADD COLUMN catalog_status catalog_status NOT NULL DEFAULT 'active',
    ADD COLUMN removal_notified_at timestamptz;

-- Rows removed before this migration: the reason is unknown, and patients are not pushed
-- retroactively (they still see the in-app warning).
UPDATE medications
SET catalog_status = CASE WHEN source IS NULL THEN 'admin_go' ELSE 'khong_con_trong_nguon' END::catalog_status,
    removal_notified_at = deleted_at
WHERE deleted_at IS NOT NULL;

ALTER TABLE medications
    ADD CONSTRAINT medications_catalog_status_matches_deleted_at
        CHECK ((catalog_status = 'active') = (deleted_at IS NULL)),
    ADD CONSTRAINT medications_removal_notified_requires_removal
        CHECK (removal_notified_at IS NULL OR deleted_at IS NOT NULL);

CREATE INDEX medications_removal_pending_idx ON medications (id)
    WHERE deleted_at IS NOT NULL AND removal_notified_at IS NULL;
CREATE INDEX medications_removed_idx ON medications (deleted_at DESC, id DESC)
    WHERE deleted_at IS NOT NULL;

-- Patients still taking a catalog medication (removal alerts, admin impact count).
CREATE INDEX user_medications_active_by_catalog_idx ON user_medications (medication_id, user_id)
    WHERE deleted_at IS NULL AND ended_at IS NULL;

-- A sync that would remove too much waits for an admin decision instead of applying it.
ALTER TABLE catalog_sync_runs
    ADD COLUMN pending_removals jsonb,
    ADD COLUMN pending_removal_count integer CHECK (pending_removal_count >= 0),
    ADD COLUMN reviewed_by uuid REFERENCES users (id) ON DELETE SET NULL,
    ADD COLUMN reviewed_at timestamptz,
    ADD COLUMN review_note text
        CHECK (review_note IS NULL OR char_length(review_note) BETWEEN 1 AND 500),
    ADD CONSTRAINT catalog_sync_runs_pending_has_removals
        CHECK (status <> 'cho_duyet' OR pending_removals IS NOT NULL);

-- One open run (running or waiting for review) per source.
DROP INDEX catalog_sync_runs_one_running_idx;
CREATE UNIQUE INDEX catalog_sync_runs_one_open_idx ON catalog_sync_runs (source)
    WHERE status IN ('dang_chay', 'cho_duyet');

-- Admin approve/reject runs as api_role; the FOR ALL policy from schema v11 already applies.
GRANT UPDATE (status, reviewed_by, reviewed_at, review_note) ON catalog_sync_runs TO api_role;

-- Removal alerts carry the medication name but no scheduled dose time.
CREATE OR REPLACE FUNCTION require_notification_event_snapshot() RETURNS trigger
LANGUAGE plpgsql SET search_path = public AS $$
BEGIN
    IF NEW.type = 'nhac_uong_thuoc' THEN
        RETURN NEW;
    END IF;
    IF NEW.medication_name IS NULL OR btrim(NEW.medication_name) = '' THEN
        RAISE EXCEPTION 'notification event snapshot required' USING ERRCODE = '23514';
    END IF;
    IF NEW.type <> 'thuoc_bi_go_khoi_danh_muc' AND NEW.scheduled_at IS NULL THEN
        RAISE EXCEPTION 'notification event snapshot required' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;

COMMIT;
