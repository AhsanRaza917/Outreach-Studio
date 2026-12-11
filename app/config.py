from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


_PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(str(_PROJECT_ROOT / ".env"), ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Sender Persona ---
    sender_name: str = Field(default="Ahsan Raza", alias="SENDER_NAME")
    sender_phone: str = Field(default="6290344071", alias="SENDER_PHONE")
    sender_email: str = Field(default="raza.ahsan91748@gmail.com", alias="SENDER_EMAIL")
    sender_reply_to: str = Field(default="raza.ahsan91748@gmail.com", alias="SENDER_REPLY_TO")

    my_profile_url: str | None = Field(default=None, alias="MY_PROFILE_URL")
    my_resume_url: str | None = Field(default=None, alias="MY_RESUME_URL")
    my_booking_url: str | None = Field(default=None, alias="MY_BOOKING_URL")
    my_mailing_address: str = Field(
        default="Kolkata, West Bengal, India",
        alias="MY_MAILING_ADDRESS",
    )

    # --- Database & Web Server ---
    database_path: str = Field(default="./data/outreach.db", alias="DATABASE_PATH")
    app_host: str = Field(default="127.0.0.1", alias="APP_HOST")
    app_port: int = Field(default=8000, alias="APP_PORT")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    # --- Business Discovery Scanners ---
    scanner_provider: Literal["auto", "google_places", "geoapify", "overpass", "mock"] = Field(
        default="auto",
        alias="SCANNER_PROVIDER",
    )
    google_places_api_key: str | None = Field(default=None, alias="GOOGLE_PLACES_API_KEY")
    geoapify_api_key: str | None = Field(default=None, alias="GEOAPIFY_API_KEY")
    osm_overpass_url: str = Field(
        default="https://overpass-api.de/api/interpreter",
        alias="OSM_OVERPASS_URL",
    )
    osm_nominatim_url: str = Field(
        default="https://nominatim.openstreetmap.org/search",
        alias="OSM_NOMINATIM_URL",
    )
    osm_user_agent: str = Field(
        default="OutreachStudio/1.0 (contact: raza.ahsan91748@gmail.com)",
        alias="OSM_USER_AGENT",
    )
    scan_max_results_per_query: int = Field(default=60, alias="SCAN_MAX_RESULTS_PER_QUERY")

    # --- Auditor & Email Extractor ---
    audit_timeout_seconds: float = Field(default=12.0, alias="AUDIT_TIMEOUT_SECONDS")
    slow_load_threshold_ms: int = Field(default=3500, alias="SLOW_LOAD_THRESHOLD_MS")
    per_domain_delay_seconds: float = Field(default=1.5, alias="PER_DOMAIN_DELAY_SECONDS")
    respect_robots_txt: bool = Field(default=True, alias="RESPECT_ROBOTS_TXT")
    require_mx_validation: bool = Field(default=True, alias="REQUIRE_MX_VALIDATION")
    user_agent: str = Field(
        default="OutreachStudioAuditor/1.0 (+mailto:raza.ahsan91748@gmail.com)",
        alias="USER_AGENT",
    )

    # --- LLM Personalization ---
    llm_provider: Literal["gemini", "openai", "template"] = Field(
        default="gemini",
        alias="LLM_PROVIDER",
    )
    gemini_api_key: str | None = Field(default=None, alias="GEMINI_API_KEY")
    gemini_model: str = Field(default="gemini-4-hydrogen", alias="GEMINI_MODEL")
    openai_api_key: str | None = Field(default=None, alias="OPENAI_API_KEY")
    openai_base_url: str = Field(default="https://api.openai.com/v1", alias="OPENAI_BASE_URL")
    openai_model: str = Field(default="gpt-4o-mini", alias="OPENAI_MODEL")

    # --- Delivery & Safety Modes ---
    auto_send: bool = Field(default=False, alias="AUTO_SEND")
    dry_run: bool = Field(default=True, alias="DRY_RUN")
    mail_provider: Literal["smtp", "resend", "mock_smtp"] = Field(
        default="smtp",
        alias="MAIL_PROVIDER",
    )
    smtp_host: str = Field(default="smtp.gmail.com", alias="SMTP_HOST")
    smtp_port: int = Field(default=587, alias="SMTP_PORT")
    smtp_username: str | None = Field(default=None, alias="SMTP_USERNAME")
    smtp_password: str | None = Field(default=None, alias="SMTP_PASSWORD")
    smtp_use_tls: bool = Field(default=True, alias="SMTP_USE_TLS")
    smtp_use_ssl: bool = Field(default=False, alias="SMTP_USE_SSL")

    mock_smtp_host: str = Field(default="127.0.0.1", alias="MOCK_SMTP_HOST")
    mock_smtp_port: int = Field(default=1025, alias="MOCK_SMTP_PORT")
    mock_outbox_dir: str = Field(default="./data/mock_outbox", alias="MOCK_OUTBOX_DIR")

    resend_api_key: str | None = Field(default=None, alias="RESEND_API_KEY")

    # --- Guardrails & Follow-ups ---
    daily_send_cap: int = Field(default=40, alias="DAILY_SEND_CAP")
    hourly_send_cap: int = Field(default=10, alias="HOURLY_SEND_CAP")
    min_send_delay_seconds: float = Field(default=25.0, alias="MIN_SEND_DELAY_SECONDS")
    max_send_delay_seconds: float = Field(default=65.0, alias="MAX_SEND_DELAY_SECONDS")
    follow_up_enabled: bool = Field(default=True, alias="FOLLOW_UP_ENABLED")
    follow_up_days: int = Field(default=4, alias="FOLLOW_UP_DAYS")

    @field_validator(
        "my_profile_url",
        "my_resume_url",
        "my_booking_url",
        "google_places_api_key",
        "geoapify_api_key",
        "gemini_api_key",
        "openai_api_key",
        "smtp_username",
        "smtp_password",
        "resend_api_key",
        mode="before",
    )
    @classmethod
    def _empty_str_to_none(cls, v: object) -> object:
        if isinstance(v, str):
            stripped = v.strip()
            return stripped if stripped else None
        return v

    @property
    def db_file(self) -> Path:
        return Path(self.database_path)

    @property
    def niches_file(self) -> Path:
        return Path(__file__).resolve().parent.parent / "niches.yaml"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reload_settings() -> Settings:
    get_settings.cache_clear()
    return get_settings()
