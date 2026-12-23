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


class ProviderPreset(BaseModel):
    """Starter LLM configuration preset for `fscout setup` and `fscout init`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    provider: LLMProvider
    default_model: str
    api_key_env: str
    default_base_url: str = ""
    extra: str = ""


PROVIDER_PRESETS: dict[str, ProviderPreset] = {
    "openai": ProviderPreset(
        id="openai",
        provider="openai",
        default_model="gpt-4o-mini",
        api_key_env="OPENAI_API_KEY",
    ),
    "deepseek": ProviderPreset(
        id="deepseek",
        provider="deepseek",
        default_model="deepseek-chat",
        api_key_env="DEEPSEEK_API_KEY",
        default_base_url="https://api.deepseek.com/v1",
    ),
    "openrouter": ProviderPreset(
        id="openrouter",
        provider="openai_compatible",
        default_model="openai/gpt-4o-mini",
        api_key_env="OPENROUTER_API_KEY",
        default_base_url="https://openrouter.ai/api/v1",
    ),
    "anthropic": ProviderPreset(
        id="anthropic",
        provider="anthropic",
        default_model="claude-3-5-haiku-latest",
        api_key_env="ANTHROPIC_API_KEY",
        extra="anthropic",
    ),
    "google": ProviderPreset(
        id="google",
        provider="google",
        default_model="gemini-2.0-flash",
        api_key_env="GEMINI_API_KEY",
        extra="google",
    ),
    "openai_compatible": ProviderPreset(
        id="openai_compatible",
        provider="openai_compatible",
        default_model="gpt-4o-mini",
        api_key_env="OPENAI_API_KEY",
    ),
}

_ENV_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def get_provider_preset(name: str) -> ProviderPreset:
    """Look up a starter provider preset by name."""
    norm = name.strip().lower()
    preset = PROVIDER_PRESETS.get(norm)
    if preset is None:
        valid = ", ".join(PROVIDER_PRESETS)
        raise ValueError(f"Unknown provider preset {name!r}. Expected one of: {valid}")
    return preset


def _format_env_value(value: str) -> str:
    if "\n" in value or "\r" in value:
        raise ValueError("Environment variable values cannot contain newlines")
    if value == "" or any(ch in value for ch in (" ", "\t", "#", '"', "'", "$")):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def write_env_file(env_path: Path, updates: dict[str, str]) -> Path:
    """Atomically create or update key=value entries in a `.env` file with 0600 permissions."""
    resolved = env_path.resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)

    validated: dict[str, str] = {}
    for key, val in updates.items():
        clean_key = key.strip()
        if not _ENV_KEY_PATTERN.fullmatch(clean_key):
            raise ValueError(f"Invalid environment variable name: {key!r}")
        validated[clean_key] = _format_env_value(val)

    existing_lines = resolved.read_text(encoding="utf-8").splitlines() if resolved.is_file() else []
    remaining = dict(validated)
    output_lines: list[str] = []

    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            raw_key = stripped.split("=", 1)[0].strip()
            if raw_key.startswith("export "):
                raw_key = raw_key[7:].strip()
            if raw_key in remaining:
                output_lines.append(f"{raw_key}={remaining.pop(raw_key)}")
                continue
        output_lines.append(line)

    for key, formatted in remaining.items():
        output_lines.append(f"{key}={formatted}")

    content = "\n".join(output_lines) + ("\n" if output_lines else "")
    tmp_path = resolved.with_name(f".{resolved.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_text(content, encoding="utf-8")
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, resolved)
    finally:
        tmp_path.unlink(missing_ok=True)
    return resolved


def default_config_yaml(
    *,
    provider: str = "openai",
    model: str | None = None,
    base_url: str | None = None,
    api_key_env: str | None = None,
) -> str:
    """Return a clean starter `config.yaml` template for the selected LLM provider."""
    preset = get_provider_preset(provider)
    effective_model = model.strip() if model and model.strip() else preset.default_model
    effective_base_url = base_url.strip() if base_url is not None else preset.default_base_url
    effective_key_env = (api_key_env or preset.api_key_env).strip()
    if not _ENV_KEY_PATTERN.fullmatch(effective_key_env):
        raise ValueError(f"Invalid api_key_env name: {effective_key_env!r}")
    if any(ch in effective_model for ch in ("\n", "\r")) or any(ch in effective_base_url for ch in ("\n", "\r")):
        raise ValueError("Model and base_url values cannot contain newlines")

    model_expr = f"${{LLM_MODEL:-{effective_model}}}"
    base_url_expr = f"${{OPENAI_BASE_URL:-{effective_base_url}}}"
    api_key_expr = f"${{{effective_key_env}:-}}"

    return f"""version: 2

llm:
  provider: {preset.provider}                      # openai, openai_compatible, deepseek, azure, anthropic, google
  model: "{model_expr}"
  temperature: 0.1
  max_tokens: 8192
  request_timeout: 120
  max_retries: 3
  base_url: "{base_url_expr}"        # optional; DeepSeek defaults to https://api.deepseek.com/v1
  api_key: "{api_key_expr}"
  azure_endpoint: ""
  api_version: ""

search:
  provider: duckduckgo                  # duckduckgo, serper, tavily, brave
  api_key: ${{SEARCH_API_KEY:-}}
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

