"""Application configuration and IST timezone utilities."""

from __future__ import annotations

from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

IST = ZoneInfo("Asia/Kolkata")


class Settings(BaseSettings):
    """Typed environment settings loaded from `.env` and environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: str = "development"
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    app_base_url: str = "http://localhost:8000"
    app_timezone: str = "Asia/Kolkata"
    db_path: Path = Path("./data/taza_khabari.db")
    backup_dir: Path = Path("./backups")
    user_agent: str = "TazaKhabariBot/1.0 (+https://github.com/taza-khabari; news-monitor)"

    # Security
    app_secret: str = "dev-only-change-me-in-production-secret-key"
    admin_username: str = "admin"
    admin_password: str = "admin12345"
    admin_password_hash: str = ""

    # Telegram
    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    # WhatsApp (Official Meta Cloud API only)
    whatsapp_enabled: bool = False
    whatsapp_api_version: str = "v27.0"
    whatsapp_access_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_business_account_id: str = ""
    whatsapp_app_secret: str = ""
    whatsapp_verify_token: str = "taza-khabari-verify"
    whatsapp_recipient_phone: str = ""
    whatsapp_utility_template_name: str = "taza_khabari_alert_prompt"
    whatsapp_utility_template_lang: str = "en"

    # Web Push
    vapid_public_key: str = ""
    vapid_private_key: str = ""
    vapid_subject: str = "mailto:admin@example.com"

    # Email
    email_enabled: bool = False
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_to: str = ""

    # Optional AI
    ai_enabled: bool = False
    ai_provider: str = "gemini"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "llama3.2:3b"

    # Backup & Cloud Persistence (for ephemeral free servers like Render)
    backup_passphrase: str = ""
    backup_retention_days: int = 14
    backup_webhook_url: str = ""
    github_sync_token: str = ""
    github_sync_gist_id: str = ""

    # Runtime scheduler controls (useful for disabling loops during unit tests or low-RAM PaaS)
    enable_background_workers: bool = Field(default=True)
    lite_mode: bool = Field(default=False)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()


def now_utc() -> datetime:
    """Return current UTC datetime."""
    return datetime.now(UTC)


def now_utc_iso() -> str:
    """Return ISO-8601 UTC timestamp string."""
    return now_utc().isoformat()


def parse_iso(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp into timezone-aware UTC datetime."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


def to_tz_str(value: str | datetime | None, tz_name: str = "Asia/Kolkata", fmt: str = "%H:%M") -> str:
    """Format a UTC datetime or ISO string in the configured timezone."""
    if value is None:
        return "N/A"
    dt = parse_iso(value) if isinstance(value, str) else value
    if dt is None:
        return "N/A"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    tz = ZoneInfo(tz_name)
    return dt.astimezone(tz).strftime(fmt)
