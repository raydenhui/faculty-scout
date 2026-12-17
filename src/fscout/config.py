"""Configuration loading, validation, path resolution, and secret masking."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

import yaml
from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, field_validator

LLMProvider = Literal["openai", "openai_compatible", "deepseek", "azure", "anthropic", "google"]
SearchProviderName = Literal["duckduckgo", "serper", "tavily", "brave"]
DedupScope = Literal["department", "university", "global"]

_ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}")


def _resolve_env_vars(value: Any, env: dict[str, str]) -> Any:
    """Recursively expand ``${VAR}`` and ``${VAR:-default}`` placeholders."""
    if isinstance(value, str):
        def _replace(match: re.Match[str]) -> str:
            var_name = match.group(1)
            default = match.group(2) if match.group(2) is not None else ""
            resolved = env.get(var_name, "")
            return resolved if resolved != "" else default

        return _ENV_VAR_PATTERN.sub(_replace, value)
    if isinstance(value, dict):
        return {k: _resolve_env_vars(v, env) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_env_vars(v, env) for v in value]
    return value


def _build_env_lookup(config_dir: Path) -> dict[str, str]:
    """Combine `.env` values in `config_dir` (and CWD if different) with `os.environ`."""
    merged: dict[str, str] = {}
    for candidate in (Path.cwd() / ".env", config_dir / ".env"):
        if candidate.is_file():
            for key, val in dotenv_values(candidate).items():
                if key and val is not None:
                    merged[key] = val
    for key, val in os.environ.items():
        merged[key] = val
    return merged


class LLMConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: LLMProvider = "openai"
    model: str = "gpt-4o-mini"
    temperature: float = Field(default=0.1, ge=0.0, le=2.0)
    max_tokens: int = Field(default=8192, ge=256)
    request_timeout: float = Field(default=120.0, gt=0.0)
    max_retries: int = Field(default=3, ge=0, le=10)
    base_url: str = ""
    api_key: str = ""
    azure_endpoint: str = ""
    api_version: str = ""


class SearchConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: SearchProviderName = "duckduckgo"
    api_key: str = ""
    bing_api_key: str = ""
    max_results: int = Field(default=8, ge=1, le=25)


class ScrapingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    headless: bool = True
    browser_timeout: int = Field(default=25, ge=5, le=180)
    max_concurrent_jobs: int = Field(default=3, ge=1, le=20)
    max_detail_concurrency: int = Field(default=5, ge=1, le=20)
    max_retries_per_step: int = Field(default=2, ge=0, le=10)
    request_delay_sec: float = Field(default=0.5, ge=0.0, le=60.0)
    max_pagination_pages: int = Field(default=30, ge=1, le=200)
    max_child_pages: int = Field(default=25, ge=0, le=200)
    max_html_bytes: int = Field(default=5_000_000, ge=10_000)
    skip_children_if_records_ge: int = Field(default=0, ge=0)
    expand_dynamic_pages: bool = True
    max_load_more_clicks: int = Field(default=10, ge=0, le=50)
    dedup_scope: DedupScope = "department"


class FilesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    data_dir: str = "data"
    db_path: str = "data/fscout.db"
    input_excel: str = "universities.xlsx"
    output_excel: str = "faculty_data.xlsx"
    schema_file: str = "schema.json"
    logs_dir: str = "data/logs"
    cache_dir: str = "./cache"
    cache_enabled: bool = True


class DepartmentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    discovery_enabled: bool = True


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = 2
    llm: LLMConfig = Field(default_factory=LLMConfig)
    search: SearchConfig = Field(default_factory=SearchConfig)
    scraping: ScrapingConfig = Field(default_factory=ScrapingConfig)
    files: FilesConfig = Field(default_factory=FilesConfig)
    department: DepartmentConfig = Field(default_factory=DepartmentConfig)
    config_dir: Path = Field(default_factory=Path.cwd, exclude=True)

    @field_validator("version")
    @classmethod
    def _check_version(cls, value: int) -> int:
        if value != 2:
            raise ValueError(f"Unsupported config version: {value}. Expected 2.")
        return value

    def resolve_path(self, raw_path: str | Path) -> Path:
        """Resolve a file path relative to the directory holding `config.yaml`."""
        candidate = Path(raw_path)
        if candidate.is_absolute():
            return candidate
        return (self.config_dir / candidate).resolve()

    @property
    def db_path(self) -> Path:
        return self.resolve_path(self.files.db_path)

    @property
    def data_dir(self) -> Path:
        return self.resolve_path(self.files.data_dir)

    @property
    def input_excel_path(self) -> Path:
        return self.resolve_path(self.files.input_excel)

    @property
    def output_excel_path(self) -> Path:
        return self.resolve_path(self.files.output_excel)

    @property
    def schema_path(self) -> Path:
        return self.resolve_path(self.files.schema_file)

    @property
    def logs_dir_path(self) -> Path:
        return self.resolve_path(self.files.logs_dir)


def load_config(path: str | Path = "config.yaml", *, strict: bool = True) -> AppConfig:
    """Load and validate configuration from YAML, resolving env vars and paths."""
    cfg_path = Path(path).resolve()
    if not cfg_path.is_file():
        if strict:
            raise FileNotFoundError(f"Configuration file not found: {cfg_path}")
        return AppConfig(config_dir=cfg_path.parent)

    raw_text = cfg_path.read_text(encoding="utf-8")
    raw_data = yaml.safe_load(raw_text)
    if raw_data is None:
        raw_data = {}
    if not isinstance(raw_data, dict):
        raise ValueError(f"Configuration root must be a YAML mapping: {cfg_path}")

    env = _build_env_lookup(cfg_path.parent)
    resolved = _resolve_env_vars(raw_data, env)
    config = AppConfig.model_validate(resolved)
    config.config_dir = cfg_path.parent
    return config


def _mask(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 6:
        return "****"
    return f"{value[:2]}{'*' * (len(value) - 4)}{value[-2:]}"


def _mask_url_credentials(url: str) -> str:
    if not url or "@" not in url:
        return url
    parsed = urlsplit(url)
    if not parsed.username and not parsed.password:
        return url
    host = parsed.hostname or ""
    if parsed.port is not None:
        host = f"{host}:{parsed.port}"
    user = parsed.username or ""
    netloc = f"{user}:****@{host}" if parsed.password else f"****@{host}"
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def mask_secrets(config: AppConfig) -> dict[str, Any]:
    """Return a dict copy of `config` with API keys and URL credentials masked."""
    data = config.model_dump()
    if data["llm"].get("api_key"):
        data["llm"]["api_key"] = _mask(str(data["llm"]["api_key"]))
    if data["llm"].get("base_url"):
        data["llm"]["base_url"] = _mask_url_credentials(str(data["llm"]["base_url"]))
    if data["llm"].get("azure_endpoint"):
        data["llm"]["azure_endpoint"] = _mask_url_credentials(str(data["llm"]["azure_endpoint"]))
    if data["search"].get("api_key"):
        data["search"]["api_key"] = _mask(str(data["search"]["api_key"]))
    if data["search"].get("bing_api_key"):
        data["search"]["bing_api_key"] = _mask(str(data["search"]["bing_api_key"]))
    return data


def default_config_yaml() -> str:
    """Return a clean starter `config.yaml` template."""
    return """version: 2

llm:
  provider: openai                      # openai, openai_compatible, deepseek, azure, anthropic, google
  model: ${LLM_MODEL:-gpt-4o-mini}
  temperature: 0.1
  max_tokens: 8192
  request_timeout: 120
  max_retries: 3
  base_url: ${OPENAI_BASE_URL:-}        # optional; DeepSeek defaults to https://api.deepseek.com/v1
  api_key: ${OPENAI_API_KEY:-}
  azure_endpoint: ""
  api_version: ""

search:
  provider: duckduckgo                  # duckduckgo, serper, tavily, brave
  api_key: ${SEARCH_API_KEY:-}
  max_results: 8

scraping:
  headless: true
  browser_timeout: 25
  max_concurrent_jobs: 3
  max_detail_concurrency: 5
  max_retries_per_step: 2
  request_delay_sec: 0.5
  max_pagination_pages: 30
  max_child_pages: 25
  skip_children_if_records_ge: 0
  expand_dynamic_pages: true
  max_load_more_clicks: 10
  dedup_scope: department               # department, university, global

files:
  data_dir: "data"
  db_path: "data/fscout.db"
  input_excel: "universities.xlsx"
  output_excel: "faculty_data.xlsx"
  schema_file: "schema.json"
  logs_dir: "data/logs"
  cache_enabled: true

department:
  discovery_enabled: true
"""
