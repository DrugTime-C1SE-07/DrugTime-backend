-- Cấp quyền tối thiểu cho worker_role để upsert medications qua expression index
-- (public.catalog_search_key -> extensions.unaccent), và bổ sung cột task_id nullable
-- trên catalog_sync_runs phục vụ audit thu hồi run mồ côi (issue #19, adhoc-20261210-catalog-sync-recovery).
BEGIN;

-- 1. Quyền cho worker_role thực thi catalog_search_key (giữ nguyên REVOKE khỏi PUBLIC, anon, authenticated).
GRANT USAGE ON SCHEMA extensions TO worker_role;
GRANT EXECUTE ON FUNCTION extensions.unaccent(regdictionary, text) TO worker_role;
GRANT EXECUTE ON FUNCTION public.catalog_search_key(text) TO worker_role;

-- 2. Cột nullable task_id lưu Celery task ID của từng lượt đồng bộ (an toàn trên bảng có dữ liệu).
ALTER TABLE public.catalog_sync_runs
    ADD COLUMN IF NOT EXISTS task_id text;

COMMIT;
