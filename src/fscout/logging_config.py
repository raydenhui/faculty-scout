"""Centralized logging configuration and structured failure recording for fscout."""

from __future__ import annotations

import json
import logging
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_MAX_LOG_FILES = 10
_verbose: bool = False
_debug: bool = False

LOG_FORMAT = "%(asctime)s [%(levelname)-7s] %(name)-25s %(message)s"
LOG_FORMAT_VERBOSE = "%(asctime)s [%(levelname)-7s] %(name)-25s %(funcName)s:%(lineno)d  %(message)s"


def _reset_handlers(logger: logging.Logger) -> None:
    for handler in list(logger.handlers):
        try:
            handler.close()
        finally:
            logger.removeHandler(handler)


def _clean_old_logs(directory: Path, pattern: str) -> None:
    files = sorted(directory.glob(pattern), key=lambda p: p.stat().st_mtime)
    while len(files) > _MAX_LOG_FILES:
        files.pop(0).unlink(missing_ok=True)


def configure(
    verbose: bool = False,
    debug: bool = False,
    *,
    logs_dir: Path | None = None,
    json_mode: bool = False,
) -> None:
    """Configure stderr logging and optional debug/LLM trace files."""
    global _verbose, _debug
    _verbose = verbose
    _debug = debug

    if debug:
        level = logging.DEBUG
    elif verbose:
        level = logging.INFO
    elif json_mode:
        level = logging.ERROR
    else:
        level = logging.WARNING

    fmt = LOG_FORMAT_VERBOSE if debug else LOG_FORMAT

    root = logging.getLogger("fscout")
    root.setLevel(level)
    _reset_handlers(root)
    root.propagate = False

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(logging.Formatter(fmt, datefmt="%H:%M:%S"))
    stderr_handler.setLevel(level)
    root.addHandler(stderr_handler)

    llm_log = logging.getLogger("fscout.llm_conversation")
    _reset_handlers(llm_log)
    llm_log.propagate = False

    if not debug:
        llm_log.setLevel(logging.CRITICAL + 1)
        llm_log.addHandler(logging.NullHandler())
        return

    target_dir = logs_dir if logs_dir is not None else Path("data/logs")
    target_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime("%Y-%m-%d_%H-%M-%S_%f")

    debug_path = target_dir / f"debug_{timestamp}.log"
    fh = logging.FileHandler(debug_path, mode="a", encoding="utf-8")
    fh.setFormatter(logging.Formatter(LOG_FORMAT_VERBOSE, datefmt="%Y-%m-%d %H:%M:%S"))
    fh.setLevel(logging.DEBUG)
    root.addHandler(fh)

    llm_path = target_dir / f"llm_{timestamp}.log"
    llm_log.setLevel(logging.DEBUG)
    fh_llm = logging.FileHandler(llm_path, mode="a", encoding="utf-8")
    fh_llm.setFormatter(logging.Formatter("%(message)s"))
    llm_log.addHandler(fh_llm)

    _clean_old_logs(target_dir, "debug_*.log")
    _clean_old_logs(target_dir, "llm_*.log")


def get_llm_logger() -> logging.Logger:
    """Return logger dedicated to LLM prompts and responses."""
    return logging.getLogger("fscout.llm_conversation")


def get_logger(name: str) -> logging.Logger:
    """Return a logger under the ``fscout`` namespace."""
    return logging.getLogger(f"fscout.{name}")


def is_verbose() -> bool:
    return _verbose


def is_debug() -> bool:
    return _debug


class FailureRecorder:
    """Thread-safe structured JSONL recorder for extraction/crawl failures."""

    def __init__(self, logs_dir: Path, run_id: str) -> None:
        self.logs_dir = logs_dir
        self.run_id = run_id
        self.path = logs_dir / f"failures-{run_id}.jsonl"
        self._lock = threading.Lock()
        self._count = 0

    def record(
        self,
        *,
        stage: str,
        reason: str,
        university: str = "",
        department: str = "",
        url: str = "",
        detail: str = "",
        extra: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "run_id": self.run_id,
            "stage": stage,
            "reason": reason,
            "university": university,
            "department": department,
            "url": url,
            "detail": detail,
        }
        if extra:
            payload["extra"] = extra
        line = json.dumps(payload, ensure_ascii=False)
        with self._lock:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            self._count += 1

    @property
    def count(self) -> int:
        with self._lock:
            return self._count
