"""Faculty Scout – AI-driven async university faculty directory extractor."""

from __future__ import annotations

__version__ = "2.0.0"

from .config import AppConfig, load_config, mask_secrets
from .models import (
    ChangeEvent,
    CrawlOutcome,
    FacultyRecord,
    FetchResult,
    PageSnapshot,
    ProgressEvent,
    RunRecord,
    SearchResult,
    Target,
    TargetStatus,
)
from .schema import Schema, load_schema

__all__ = [
    "AppConfig",
    "ChangeEvent",
    "CrawlOutcome",
    "FacultyRecord",
    "FetchResult",
    "PageSnapshot",
    "ProgressEvent",
    "RunRecord",
    "Schema",
    "SearchResult",
    "Target",
    "TargetStatus",
    "__version__",
    "load_config",
    "load_schema",
    "mask_secrets",
]
