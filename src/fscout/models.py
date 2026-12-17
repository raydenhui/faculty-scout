"""Domain models for Faculty Scout v2."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(UTC).isoformat()


class TargetStatus(StrEnum):
    """Canonical lifecycle states for a scrape target."""

    PENDING = "pending"
    URL_FOUND = "url_found"
    RUNNING = "running"
    COMPLETED = "completed"
    SKIPPED = "skipped"
    FAILED = "failed"

    @classmethod
    def parse(cls, raw: str | None) -> tuple[TargetStatus, str]:
        """Parse a status string (e.g. from Excel) into (status, detail)."""
        text = (raw or "").strip()
        lower = text.lower()
        if lower in ("", "none", "null", "nan", "pending"):
            return cls.PENDING, ""
        if lower in ("url-found", "url_found"):
            return cls.URL_FOUND, ""
        if lower == "running":
            return cls.RUNNING, ""
        if lower == "completed":
            return cls.COMPLETED, ""
        if lower == "skipped":
            return cls.SKIPPED, ""
        if lower == "failed":
            return cls.FAILED, ""
        if lower.startswith("failed:"):
            return cls.FAILED, text[7:].strip()
        return cls.PENDING, text

    def is_runnable(self, *, retry_failed: bool = False) -> bool:
        """Return True if this target should be processed on a pipeline run."""
        if self in (TargetStatus.PENDING, TargetStatus.URL_FOUND, TargetStatus.SKIPPED):
            return True
        return bool(retry_failed and self == TargetStatus.FAILED)

    def to_excel_value(self, detail: str = "") -> str:
        """Format status for human-readable Excel status column."""
        if self == TargetStatus.PENDING:
            return ""
        if self == TargetStatus.URL_FOUND:
            return "url-found"
        if self == TargetStatus.SKIPPED:
            return "Skipped"
        if self == TargetStatus.FAILED:
            return f"failed: {detail}" if detail else "failed"
        return self.value


class Target(BaseModel):
    """A university or university+department scrape target."""

    model_config = ConfigDict(extra="forbid")

    id: int | None = None
    university: str
    department: str = ""
    link: str = ""
    discovered_url: str = ""
    status: TargetStatus = TargetStatus.PENDING
    status_detail: str = ""
    last_run_id: str | None = None
    created_at: str = ""
    updated_at: str = ""

    @property
    def effective_url(self) -> str:
        """Return the explicit link or auto-discovered listing URL."""
        return self.link.strip() or self.discovered_url.strip()

    @property
    def is_university_only(self) -> bool:
        """Return True when no specific department is attached."""
        return self.department.strip() == ""


class FacultyRecord(BaseModel):
    """A normalized, validated faculty member record."""

    model_config = ConfigDict(extra="forbid")

    id: int | None = None
    record_key: str = ""
    university: str
    department: str
    data: dict[str, Any] = Field(default_factory=dict)
    source_url: str = ""
    profile_url: str = ""
    warnings: list[str] = Field(default_factory=list)
    status: Literal["active", "removed"] = "active"
    first_seen: str = ""
    last_seen: str = ""


class ChangeEvent(BaseModel):
    """Audit event recording a faculty addition, update, removal, or reappearance."""

    model_config = ConfigDict(extra="forbid")

    id: int | None = None
    run_id: str
    university: str
    department: str
    change_type: Literal["added", "updated", "removed", "reappeared"]
    record_key: str
    display_name: str = ""
    details: dict[str, Any] = Field(default_factory=dict)
    changed_at: str = ""


class PageSnapshot(BaseModel):
    """Cached semantic snapshot and HTML content for a crawled URL."""

    model_config = ConfigDict(extra="forbid")

    url: str
    final_url: str = ""
    content_hash: str
    html: str = ""
    subtree_urls: list[str] = Field(default_factory=list)
    schema_fingerprint: str = ""
    fetched_at: str = ""


class RunRecord(BaseModel):
    """Persisted metadata and progress for a pipeline execution job."""

    model_config = ConfigDict(extra="forbid")

    id: str
    run_type: Literal["run", "clear-and-run", "discover", "url-only"]
    status: Literal["running", "stopping", "stopped", "completed", "failed"] = "running"
    force: bool = False
    total: int = 0
    done: int = 0
    successful: int = 0
    failed: int = 0
    skipped: int = 0
    message: str = ""
    error: str | None = None
    summary: dict[str, Any] | None = None
    started_at: str = ""
    finished_at: str | None = None


class ProgressEvent(BaseModel):
    """Structured progress update emitted by the pipeline (never prints directly)."""

    model_config = ConfigDict(extra="forbid")

    run_id: str = ""
    stage: Literal["sync", "discover", "url", "scrape", "detail", "export", "done"]
    done: int = 0
    total: int = 0
    university: str = ""
    department: str = ""
    message: str = ""


class FetchResult(BaseModel):
    """Result of fetching a web page via HTTP or Playwright."""

    model_config = ConfigDict(extra="forbid")

    url: str
    final_url: str
    status_code: int
    html: str = ""
    content_type: str = ""
    used_browser: bool = False
    blocked: bool = False
    block_reason: str = ""
    error: str | None = None


class SearchResult(BaseModel):
    """Single web search hit returned by a search provider."""

    model_config = ConfigDict(extra="forbid")

    title: str
    url: str
    snippet: str = ""


class CrawlOutcome(BaseModel):
    """Outcome of crawling and extracting a single university+department target."""

    model_config = ConfigDict(extra="forbid")

    university: str
    department: str
    listing_url: str = ""
    records: list[FacultyRecord] = Field(default_factory=list)
    snapshots: list[PageSnapshot] = Field(default_factory=list)
    skipped: bool = False
    confirmed_empty: bool = False
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None
    pages_crawled: int = 0
    detail_pages_visited: int = 0
