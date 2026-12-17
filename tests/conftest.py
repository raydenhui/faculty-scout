"""Shared pytest fixtures, offline network guard, and repo-root hygiene checks."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, TypeVar

import pytest
import yaml
from pydantic import BaseModel

from fscout.config import AppConfig, load_config
from fscout.models import FetchResult, SearchResult
from fscout.schema import Schema, default_schema_dict
from fscout.store import StateStore

T = TypeVar("T", bound=BaseModel)

_REPO_ROOT = Path(__file__).resolve().parent.parent

_FORBIDDEN_ROOT_GLOBS = (
    "faculty_data.*",
    "universities.xlsx",
    "schema.json",
    "data",
    "logs",
    "*.db",
    "*.db-wal",
    "*.db-shm",
    "*.lock",
)

_LOOPBACK_HOSTS = frozenset({"", "localhost", "127.0.0.1", "::1", "0.0.0.0", "::"})


def _snapshot_runtime_artifacts(root: Path) -> set[str]:
    found: set[str] = set()
    for pattern in _FORBIDDEN_ROOT_GLOBS:
        for path in root.glob(pattern):
            found.add(path.name)
    return found


def _is_loopback_address(address: Any) -> bool:
    if not isinstance(address, tuple) or not address:
        return True
    host = address[0]
    if not isinstance(host, str):
        return True
    cleaned = host.strip().lower()
    if cleaned in _LOOPBACK_HOSTS:
        return True
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_unspecified


@pytest.fixture(autouse=True)
def _guard_repo_root_clean() -> Iterator[None]:
    """Fail immediately if a test writes runtime artifacts into the repository root."""
    before = _snapshot_runtime_artifacts(_REPO_ROOT)
    yield
    after = _snapshot_runtime_artifacts(_REPO_ROOT)
    leaked = sorted(after - before)
    assert not leaked, f"Test leaked runtime file(s) into repo root {_REPO_ROOT}: {leaked}"


@pytest.fixture(autouse=True)
def _guard_offline_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent accidental outbound non-loopback network connections during tests."""
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_sendto = socket.socket.sendto

    def _check_socket_target(sock: socket.socket, address: Any) -> None:
        if sock.family in (socket.AF_INET, socket.AF_INET6) and not _is_loopback_address(address):
            raise RuntimeError(f"Offline test suite blocked real network access to {address!r}")

    def _guarded_connect(self: socket.socket, address: Any) -> None:
        _check_socket_target(self, address)
        orig_connect(self, address)

    def _guarded_connect_ex(self: socket.socket, address: Any) -> int:
        _check_socket_target(self, address)
        return orig_connect_ex(self, address)

    def _guarded_sendto(self: socket.socket, data: Any, *args: Any) -> int:
        if args:
            _check_socket_target(self, args[-1])
        return orig_sendto(self, data, *args)

    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _guarded_connect_ex)
    monkeypatch.setattr(socket.socket, "sendto", _guarded_sendto)


def workspace_dir(
    root: Path,
    *,
    config_overrides: dict[str, Any] | None = None,
    schema_dict: dict[str, Any] | None = None,
) -> Path:
    """Create an isolated v2 workspace directory with `config.yaml`, `schema.json`, and `data/`."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "data" / "logs").mkdir(parents=True, exist_ok=True)

    cfg_data: dict[str, Any] = {
        "version": 2,
        "llm": {
            "provider": "openai",
            "model": "gpt-4o-mini",
            "api_key": "sk-offline-test-key",
        },
        "search": {
            "provider": "duckduckgo",
            "max_results": 8,
        },
        "scraping": {
            "headless": True,
            "request_delay_sec": 0.0,
            "max_concurrent_jobs": 2,
            "max_detail_concurrency": 2,
            "max_retries_per_step": 0,
        },
        "files": {
            "data_dir": "data",
            "db_path": "data/fscout.db",
            "input_excel": "universities.xlsx",
            "output_excel": "faculty_data.xlsx",
            "schema_file": "schema.json",
            "logs_dir": "data/logs",
            "cache_enabled": True,
        },
        "department": {"discovery_enabled": True},
    }
    if config_overrides:
        for key, val in config_overrides.items():
            if isinstance(val, dict) and isinstance(cfg_data.get(key), dict):
                cfg_data[key].update(val)
            else:
                cfg_data[key] = val

    (root / "config.yaml").write_text(yaml.safe_dump(cfg_data, sort_keys=False), encoding="utf-8")
    schema_payload = schema_dict if schema_dict is not None else default_schema_dict()
    (root / "schema.json").write_text(
        json.dumps(schema_payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return root


class FakeFetcher:
    """In-memory deterministic replacement for `fscout.fetcher.Fetcher`."""

    def __init__(
        self,
        pages: Mapping[str, FetchResult | str | Callable[[], FetchResult] | Exception] | None = None,
    ) -> None:
        self.pages: dict[str, FetchResult | str | Callable[[], FetchResult] | Exception] = dict(pages or {})
        self.calls: list[tuple[str, bool, bool]] = []
        self.closed = False

    def set_page(self, url: str, page: FetchResult | str | Callable[[], FetchResult] | Exception) -> None:
        self.pages[url] = page

    async def fetch(
        self,
        url: str,
        *,
        use_browser: bool = False,
        expand_dynamic: bool = False,
    ) -> FetchResult:
        self.calls.append((url, use_browser, expand_dynamic))
        await asyncio.sleep(0)
        entry = self.pages.get(url)
        if entry is None:
            return FetchResult(url=url, final_url=url, status_code=404, error="Not mocked")
        if isinstance(entry, Exception):
            raise entry
        if callable(entry):
            return entry()
        if isinstance(entry, str):
            return FetchResult(
                url=url,
                final_url=url,
                status_code=200,
                html=entry,
                content_type="text/html; charset=utf-8",
            )
        return entry

    async def close(self) -> None:
        self.closed = True


class FakeLLMClient:
    """Deterministic offline replacement for `fscout.llm.LLMClient`."""

    def __init__(
        self,
        json_handler: Callable[[str, type[BaseModel]], Any] | None = None,
        text_handler: Callable[[str], str] | None = None,
    ) -> None:
        self._json_handler = json_handler
        self._text_handler = text_handler
        self.calls: list[tuple[str, str]] = []
        self.text_calls: list[str] = []

    @property
    def token_usage(self) -> dict[str, int]:
        total = len(self.calls) + len(self.text_calls)
        return {"prompt_tokens": 0, "completion_tokens": 0, "requests": total}

    async def complete_text(self, prompt: str, *, system: str = "") -> str:
        _ = system
        self.text_calls.append(prompt)
        await asyncio.sleep(0)
        if self._text_handler is not None:
            return self._text_handler(prompt)
        return ""

    async def complete_json(self, prompt: str, response_model: type[T], *, system: str = "") -> T:
        _ = system
        self.calls.append((response_model.__name__, prompt))
        await asyncio.sleep(0)
        if self._json_handler is None:
            return response_model.model_validate({})
        result = self._json_handler(prompt, response_model)
        if isinstance(result, response_model):
            return result
        if isinstance(result, BaseModel):
            return response_model.model_validate(result.model_dump(by_alias=True))
        return response_model.model_validate(result)


class FakeSearchProvider:
    """Deterministic offline replacement for `fscout.search.SearchProvider`."""

    def __init__(
        self,
        hits: Mapping[str, list[SearchResult]] | list[SearchResult] | None = None,
    ) -> None:
        self._hits = hits if hits is not None else []
        self.queries: list[str] = []

    async def search(self, query: str, max_results: int = 8) -> list[SearchResult]:
        self.queries.append(query)
        await asyncio.sleep(0)
        if isinstance(self._hits, list):
            return list(self._hits)[:max_results]
        if query in self._hits:
            return list(self._hits[query])[:max_results]
        lowered = query.lower()
        for needle, entries in self._hits.items():
            if needle.lower() in lowered:
                return list(entries)[:max_results]
        return []


@pytest.fixture
def tmp_workspace(tmp_path: Path) -> Path:
    """Provision an isolated v2 workspace directory under `tmp_path`."""
    return workspace_dir(tmp_path / "workspace")


@pytest.fixture
def sample_schema_dict() -> dict[str, Any]:
    return {
        "columns": [
            {"name": "English Full Name", "type": "extracted", "hint": "Full name", "required": True},
            {
                "name": "Last Name",
                "type": "formula",
                "formula": '=TEXTAFTER([@[English Full Name]]," ")',
            },
            {
                "name": "Email",
                "type": "extracted",
                "hint": "Email address",
                "required": True,
                "validation": {"email": True},
            },
            {"name": "Institution", "type": "static", "value_from": "university_name"},
        ],
        "dedup_keys": ["Email"],
    }


@pytest.fixture
def sample_schema() -> Schema:
    """Return a validated default `Schema` instance."""
    return Schema.model_validate(default_schema_dict())


@pytest.fixture
def sample_schema_file(tmp_path: Path, sample_schema_dict: dict[str, Any]) -> Path:
    p = tmp_path / "schema.json"
    p.write_text(json.dumps(sample_schema_dict), encoding="utf-8")
    return p


@pytest.fixture
def sample_config_dict() -> dict[str, Any]:
    return {
        "version": 2,
        "llm": {
            "provider": "deepseek",
            "model": "deepseek-chat",
            "base_url": "https://api.deepseek.com/v1",
            "api_key": "${DEEPSEEK_API_KEY}",
        },
        "scraping": {"headless": False, "max_concurrent_jobs": 5, "request_delay_sec": 0.0},
    }


@pytest.fixture
def sample_config(tmp_workspace: Path) -> AppConfig:
    """Return an `AppConfig` loaded from an isolated `tmp_workspace`."""
    return load_config(tmp_workspace / "config.yaml", strict=True)


@pytest.fixture
def sample_config_file(tmp_path: Path, sample_config_dict: dict[str, Any]) -> Path:
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(sample_config_dict), encoding="utf-8")
    return p


@pytest.fixture
def state_store(tmp_workspace: Path) -> Iterator[StateStore]:
    """Yield an initialized SQLite `StateStore` inside `tmp_workspace`."""
    with StateStore(tmp_workspace / "data" / "fscout.db") as store:
        yield store
