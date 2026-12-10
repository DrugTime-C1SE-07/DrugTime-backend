from functools import lru_cache
from threading import BoundedSemaphore

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

EMAIL_SEND_SLOTS = BoundedSemaphore(5)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://api_role:postgres@127.0.0.1:54322/postgres"
    redis_url: str = Field(default="redis://127.0.0.1:6379/0", repr=False)
    celery_broker_url: str = "amqp://guest:guest@127.0.0.1:5672//"
    catalog_dav_drugbank_url: str = (
        "https://dichvucong.dav.gov.vn/api/services/app/soDangKy/GetAllPublicServerPaging"
    )

    supabase_url: str = "http://127.0.0.1:54321"
    supabase_anon_key: str = ""
    supabase_service_key: str = ""
    supabase_jwks_url: str = ""
    supabase_jwt_secret: str = ""

    notification_channel: str = "mock"
    fcm_project_id: str = ""
    # Đường dẫn file JSON service account (Render Secret File); không đặt nội dung vào biến.
    fcm_credentials_file: str = ""

    deletion_otp_hmac_key: str = ""
    email_change_otp_hmac_key: str = ""
    deletion_smtp_host: str = ""
    deletion_smtp_port: int = 465
    deletion_smtp_sender: str = ""
    deletion_smtp_username: str = ""
    deletion_smtp_password: str = ""

    # Gợi ý bữa ăn bằng Claude (task 4.26). Rỗng URL = endpoint mặc định của Anthropic.
    # Key là SecretStr để repr(Settings) và log không lộ giá trị.
    llm_api_url: str = ""
    llm_api_key: SecretStr = SecretStr("")
    llm_model: str = "claude-sonnet-5-5"
    llm_timeout_seconds: float = 8.0
    # Tắt mặc định: chỉ bật bằng env ở môi trường đã được phép gửi dữ liệu ra LLM (QD-41).
    ai_meal_llm_enabled: bool = False
    # Ảnh minh họa món (task 5.11, adhoc-20261120-pixabay-meal-images): Worker tìm trên Pixabay,
    # lưu Supabase Storage (bucket riêng). Tắt mặc định; key là SecretStr như key LLM.
    ai_meal_image_enabled: bool = False
    pixabay_api_key: SecretStr = SecretStr("")
    pixabay_timeout_seconds: float = 10.0
    ai_meal_image_bucket: str = "meal-images"
    # Số lần "Gợi ý khác" tối đa mỗi tài khoản mỗi ngày (giờ Asia/Ho_Chi_Minh).
    ai_meal_refresh_daily_limit: int = 2
    # Redis (Upstash) cache-aside cho gợi ý bữa ăn (tasks 6.01, 6.02, CD10, QD-41).
    ai_meal_cache_enabled: bool = True
    # Task 5.09: mỗi ô giữ tối đa 7 ngày; `slots` bộ món xoay vòng theo ngày VN.
    ai_meal_cache_ttl_seconds: int = 604800
    ai_meal_cache_slots: int = 5
    ai_meal_cache_timeout_seconds: float = 0.5

    session_jwt_secret: str = ""
    # Phiên mobile: access token ngắn, refresh token xoay vòng trượt theo lần dùng, có trần.
    mobile_access_token_minutes: int = 15
    mobile_refresh_idle_days: int = 14
    mobile_session_max_days: int = 90
    refresh_reuse_grace_seconds: int = 30
    admin_session_idle_minutes: int = 20

    # Origin trình duyệt được gọi API (ví dụ Flutter web khi dev), cách nhau bởi dấu phẩy.
    # Rỗng = không bật CORS. Admin Web gọi qua route handler phía server nên không cần.
    cors_allowed_origins: str = ""

    # Gửi yêu cầu liên kết (task 3.13): khóa tài khoản nhập sai mã (QD-34 (c)),
    # giới hạn ngày (QD-34 (e)), chặn sau nhiều lần bị từ chối (BS-04).
    link_fail_window_minutes: int = 15
    link_fail_account_limit: int = 5
    link_lock_minutes: int = 15
    link_daily_request_limit: int = 10
    link_reject_streak_limit: int = 5
    link_reject_cooldown_hours: int = 24

    # Khớp văn bản OCR với danh mục (task 4.13, B4/B5/B7). Đổi cần khởi động lại;
    # giá trị sẽ được hiệu chỉnh ở 4.17. Kiểm tra ràng buộc ở catalog MatchPolicy.
    ocr_match_threshold: float = 0.7
    ocr_match_low_threshold: float = 0.4
    ocr_match_margin: float = 0.05
    ocr_match_default_limit: int = 5
    ocr_match_weight_name: float = 0.5
    ocr_match_weight_strength: float = 0.3
    ocr_match_weight_ingredient: float = 0.15
    ocr_match_weight_vote: float = 0.05
    ocr_match_fuzzy_similarity: float = 0.3
    ocr_match_fuzzy_limit: int = 50
    # R2 (03-plan §1): an OCR line this similar to a candidate's active ingredient text is an
    # ingredient line, not a brand line.
    ocr_match_ingredient_line_similarity: float = 0.6

    timezone: str = "Asia/Ho_Chi_Minh"
    tick_interval_seconds: int = 900
    missed_dose_grace_minutes: int = 120
    missed_dose_overlap_minutes: int = 30
    heartbeat_max_age_seconds: int = 180


@lru_cache
def get_settings() -> Settings:
    return Settings()
