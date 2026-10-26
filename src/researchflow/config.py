from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "ResearchFlow AI"
    environment: str = "dev"
    database_url: str = (
        "postgresql+asyncpg://researchflow:researchflow@localhost:5432/researchflow"
    )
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
    screening_batch_size: int = 10


@lru_cache
def get_settings() -> Settings:
    return Settings()
