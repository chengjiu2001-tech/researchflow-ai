import math
from decimal import Decimal
from email.utils import parseaddr
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

from email_validator import EmailNotValidError, validate_email
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "ResearchFlow AI"
    environment: str = "dev"
    database_url: str = "postgresql+asyncpg://researchflow@localhost:5432/researchflow"
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_api_key: SecretStr = SecretStr("")
    deepseek_plan_model: str = "deepseek-v4-pro"
    deepseek_flash_model: str = "deepseek-flash"
    openalex_base_url: str = "https://api.openalex.org"
    openalex_api_key: SecretStr = SecretStr("")
    arxiv_base_url: str = "https://export.arxiv.org/api/query"
    arxiv_user_agent: str = "ResearchFlowAI/0.1 (mailto:research@example.org)"
    export_dir: Path = Path("var/exports")
    request_timeout_s: float = 30.0
    baseline_candidate_cap: int = 300
    delta_candidate_cap: int = 100
    delta_overlap_days: int = 14
    delta_source_lag_days: int = 2
    screening_batch_size: int = 10
    scheduler_enabled: bool = True
    scheduler_interval_seconds: int = 60
    scheduler_grace_seconds: int = 900

    app_base_url: str = "http://127.0.0.1:8000"
    smtp_host: str = ""
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_from: str = ""
    smtp_security: Literal["starttls", "ssl", "none"] = "starttls"
    smtp_timeout_s: float = Field(default=10.0, gt=0)
    plan_generation_reserve_usd: Decimal = Field(default=Decimal("1.00"), gt=0)

    @field_validator("smtp_timeout_s")
    @classmethod
    def _finite_timeout(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("SMTP_TIMEOUT_S must be finite")
        return value

    @field_validator("plan_generation_reserve_usd")
    @classmethod
    def _finite_reserve(cls, value: Decimal) -> Decimal:
        if not value.is_finite() or value <= 0:
            raise ValueError("PLAN_GENERATION_RESERVE_USD must be finite and > 0")
        return value

    @field_validator("app_base_url")
    @classmethod
    def _valid_app_base_url(cls, value: str) -> str:
        parsed = urlsplit(value.strip())
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not parsed.netloc
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or parsed.username
            or parsed.password
        ):
            raise ValueError(
                "APP_BASE_URL must be an absolute http/https origin without "
                "path, query, fragment, or credentials"
            )
        return urlunsplit((parsed.scheme.lower(), parsed.netloc, "", "", ""))

    @field_validator("smtp_from")
    @classmethod
    def _valid_smtp_from(cls, value: str) -> str:
        candidate = value.strip()
        if not candidate:
            return ""
        _, address = parseaddr(candidate)
        if not address:
            raise ValueError("SMTP_FROM must contain a valid email address")
        try:
            validate_email(address, check_deliverability=False)
        except EmailNotValidError as exc:
            raise ValueError(f"SMTP_FROM is invalid: {exc}") from exc
        return candidate


@lru_cache
def get_settings() -> Settings:
    return Settings()
