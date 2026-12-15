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
    llm_cache_enabled: bool = True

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
    database_url: str = Field(
        default="postgresql://store:store@postgres:5432/store", repr=False
    )
    orders_url: str = "http://orders:8001"
    payment_url: str = "http://payment:8002"
    inventory_url: str = "http://inventory:8003"
    gateway_url: str = "http://localhost:8000"

    # Langfuse
    langfuse_host: str = ""
    langfuse_public_key: str = ""
    langfuse_secret_key: str = Field(default="", repr=False)

    # Observability backends & MCP server
    prometheus_url: str = "http://localhost:9090"
    loki_url: str = "http://localhost:3100"
    jaeger_url: str = "http://localhost:16686"
    deploys_log_path: Path = Path("deploys.jsonl")
    memory_dir: Path = Path("memory")
    chroma_dir: Path = Path(".cache/chroma")
    repo_root: Path = Path(".")
    mcp_host: str = "127.0.0.1"
    mcp_port: int = Field(default=8100, ge=1, le=65535)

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
