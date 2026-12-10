-- New enum values cannot be used in the transaction that adds them, so they live in their
-- own migration; 20261210073807_catalog_removal_status uses them.
ALTER TYPE sync_status ADD VALUE IF NOT EXISTS 'cho_duyet';
ALTER TYPE sync_status ADD VALUE IF NOT EXISTS 'bi_tu_choi';
ALTER TYPE notification_type ADD VALUE IF NOT EXISTS 'thuoc_bi_go_khoi_danh_muc';

CREATE TYPE catalog_status AS ENUM ('active', 'rut_so_dang_ky', 'khong_con_trong_nguon', 'admin_go');
