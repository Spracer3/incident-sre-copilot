"""Application settings loaded once from environment variables and .env."""

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed configuration matching CONTRACTS.md section 12."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # LLM
    gemini_api_key: str = Field(default="", repr=False)
    llm_model: str = "gemini-4-hydrogen"
    llm_fallback_models: str = ""
    llm_rpm: int = Field(default=5, ge=1)
    llm_rpd: int = Field(default=500, ge=1)
    llm_cache_dir: Path = Path(".cache/llm")

    # Agent budgets
    agent_max_tool_calls: int = Field(default=12, ge=1)
    agent_max_seconds: int = Field(default=120, ge=1)
    agent_max_tokens: int = Field(default=100_000, ge=1)

    # GitHub output
    github_token: str = Field(default="", repr=False)
    github_repo: str = "owner/incident-rca-copilot"

    # App & load
    db_pool_size: int = Field(default=10, ge=1)
    load_rps: float = Field(default=5.0, gt=0.0)

    # Langfuse
    langfuse_host: str = ""
    langfuse_public_key: str = ""
    langfuse_secret_key: str = Field(default="", repr=False)

    @property
    def fallback_models(self) -> list[str]:
        """Parse comma-separated fallback model IDs into a clean list."""
        return [m.strip() for m in self.llm_fallback_models.split(",") if m.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the cached Settings singleton."""
    return Settings()


def clear_settings_cache() -> None:
    """Clear cached settings (for tests that override env vars)."""
    get_settings.cache_clear()
