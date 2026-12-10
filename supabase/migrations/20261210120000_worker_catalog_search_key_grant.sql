-- Worker cần ghi bảng medications (đồng bộ danh mục, gỡ thuốc, đánh dấu đã thông báo)
-- (task adhoc-20261210-catalog-withdrawn-warning, QD-36).
--
-- Các index biểu thức trên medications (20261002101033_catalog_search_unaccent.sql) gọi
-- public.catalog_search_key, hàm SECURITY INVOKER này gọi extensions.unaccent. Migration đó
-- chỉ cấp EXECUTE và USAGE cho api_role, nên mọi INSERT/UPDATE medications bằng worker_role
-- lỗi "permission denied for function catalog_search_key" rồi "permission denied for schema
-- extensions", kể cả khi cột được sửa không nằm trong index.
BEGIN;

GRANT USAGE ON SCHEMA extensions TO worker_role;
GRANT EXECUTE ON FUNCTION public.catalog_search_key(text) TO worker_role;

COMMIT;
