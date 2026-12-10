-- Phiên mobile thu hồi được (adhoc-20261209-jwt-session-revocation).
-- Mỗi dòng là một phiên `mobile`: access token mang claim `sid` = id; refresh token
-- `<sid>.<secret>` chỉ lưu SHA-256 của secret. Xoay vòng refresh token, phát hiện dùng lại,
-- đăng xuất một/mọi phiên; luồng xóa tài khoản (worker) xóa phiên (QD-35).

CREATE TABLE auth_sessions (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
  device_id uuid,
  refresh_token_hash bytea NOT NULL CHECK (octet_length(refresh_token_hash) = 32),
  previous_refresh_token_hash bytea CHECK (octet_length(previous_refresh_token_hash) = 32),
  rotated_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  last_used_at timestamptz NOT NULL DEFAULT now(),
  refresh_expires_at timestamptz NOT NULL CHECK (refresh_expires_at > created_at),
  revoked_at timestamptz,
  revoked_reason text CHECK (revoked_reason IN ('logout', 'logout_all', 'reuse_detected')),
  CONSTRAINT auth_sessions_revoked_pair CHECK ((revoked_at IS NULL) = (revoked_reason IS NULL)),
  CONSTRAINT auth_sessions_rotation_pair
    CHECK ((previous_refresh_token_hash IS NULL) = (rotated_at IS NULL))
);

-- Đăng xuất mọi phiên của user.
CREATE INDEX auth_sessions_user_active_idx ON auth_sessions (user_id) WHERE revoked_at IS NULL;
-- Dọn phiên cũ khi đăng nhập và xóa phiên khi xóa tài khoản.
CREATE INDEX auth_sessions_user_idx ON auth_sessions (user_id);

ALTER TABLE auth_sessions ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON auth_sessions FROM PUBLIC, anon, authenticated, service_role, worker_role;

GRANT SELECT, INSERT, UPDATE, DELETE ON auth_sessions TO api_role;
CREATE POLICY auth_sessions_api ON auth_sessions
  TO api_role USING (true) WITH CHECK (true);

-- Luồng xóa tài khoản chạy bằng worker_role (QD-35: xóa token).
GRANT SELECT (user_id), DELETE ON auth_sessions TO worker_role;
CREATE POLICY auth_sessions_worker_lookup ON auth_sessions
  FOR SELECT TO worker_role USING (true);
CREATE POLICY auth_sessions_worker_erase ON auth_sessions
  FOR DELETE TO worker_role USING (true);
