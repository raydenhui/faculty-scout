"""SQLite-backed state store for targets, runs, faculty records, snapshots, and change diffs."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import zlib
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, cast, overload

from .models import (
    ChangeEvent,
    FacultyRecord,
    PageSnapshot,
    RunRecord,
    Target,
    TargetStatus,
    utc_now_iso,
)

RunType = Literal["run", "clear-and-run", "discover", "url-only"]
RunStatus = Literal["running", "stopping", "stopped", "completed", "failed"]

_UNSET = object()

_NAME_KEYS = (
    "English Full Name",
    "Name",
    "Full Name",
    "Chinese Full Name",
    "Email",
)


def _normalize_text(value: str | None) -> str:
    return (value or "").strip()


def _parse_status_input(status: TargetStatus | str, detail: str = "") -> tuple[TargetStatus, str]:
    if isinstance(status, TargetStatus):
        return status, detail
    raw = status.strip()
    lower = raw.lower()
    for member in TargetStatus:
        if lower == member.value:
            return member, detail
    parsed_status, parsed_detail = TargetStatus.parse(raw)
    return parsed_status, detail if detail else parsed_detail


def _fallback_record_key(rec: FacultyRecord, index: int) -> str:
    payload = {
        "data": rec.data,
        "profile_url": rec.profile_url.strip(),
        "source_url": rec.source_url.strip(),
        "index": index,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return f"auto:{hashlib.sha256(encoded).hexdigest()[:24]}"


def _display_name_from_data(data: dict[str, Any], fallback: str) -> str:
    for key in _NAME_KEYS:
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for val in data.values():
        if isinstance(val, str) and val.strip():
            return val.strip()
    return fallback


def _diff_record_fields(
    old_data: dict[str, Any],
    new_data: dict[str, Any],
    *,
    old_profile_url: str = "",
    new_profile_url: str = "",
) -> dict[str, dict[str, Any]]:
    diffs: dict[str, dict[str, Any]] = {}
    all_keys = sorted(set(old_data.keys()) | set(new_data.keys()))
    for key in all_keys:
        old_val = old_data.get(key)
        new_val = new_data.get(key)
        if old_val != new_val:
            diffs[key] = {"old": old_val, "new": new_val}
    if old_profile_url != new_profile_url:
        diffs["_profile_url"] = {"old": old_profile_url, "new": new_profile_url}
    return diffs


def _row_to_target(row: sqlite3.Row) -> Target:
    return Target(
        id=int(row["id"]),
        university=str(row["university"]),
        department=str(row["department"]),
        link=str(row["link"]),
        discovered_url=str(row["discovered_url"]),
        status=TargetStatus(str(row["status"])),
        status_detail=str(row["status_detail"]),
        last_run_id=str(row["last_run_id"]) if row["last_run_id"] is not None else None,
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
    )


def _row_to_run(row: sqlite3.Row) -> RunRecord:
    summary_raw = row["summary_json"]
    summary: dict[str, Any] | None = json.loads(summary_raw) if summary_raw else None
    return RunRecord(
        id=str(row["id"]),
        run_type=cast(RunType, str(row["run_type"])),
        status=cast(RunStatus, str(row["status"])),
        force=bool(row["force"]),
        total=int(row["total"] or 0),
        done=int(row["done"] or 0),
        successful=int(row["successful"] or 0),
        failed=int(row["failed"] or 0),
        skipped=int(row["skipped"] or 0),
        message=str(row["message"] or ""),
        error=str(row["error"]) if row["error"] is not None else None,
        summary=summary,
        started_at=str(row["started_at"] or ""),
        finished_at=str(row["finished_at"]) if row["finished_at"] is not None else None,
    )


def _row_to_faculty_record(row: sqlite3.Row) -> FacultyRecord:
    raw_status = str(row["status"])
    status: Literal["active", "removed"] = "removed" if raw_status == "removed" else "active"
    return FacultyRecord(
        id=int(row["id"]),
        record_key=str(row["record_key"]),
        university=str(row["university"]),
        department=str(row["department"]),
        data=cast(dict[str, Any], json.loads(str(row["data_json"]))),
        source_url=str(row["source_url"]),
        profile_url=str(row["profile_url"]),
        warnings=cast(list[str], json.loads(str(row["warnings_json"]))),
        status=status,
        first_seen=str(row["first_seen"]),
        last_seen=str(row["last_seen"]),
    )


def _row_to_change_event(row: sqlite3.Row) -> ChangeEvent:
    raw_type = str(row["change_type"])
    change_type = cast(Literal["added", "updated", "removed", "reappeared"], raw_type)
    return ChangeEvent(
        id=int(row["id"]),
        run_id=str(row["run_id"]),
        university=str(row["university"]),
        department=str(row["department"]),
        change_type=change_type,
        record_key=str(row["record_key"]),
        display_name=str(row["display_name"]),
        details=cast(dict[str, Any], json.loads(str(row["details_json"]))),
        changed_at=str(row["changed_at"]),
    )


class StateStore:
    """Thread-safe SQLite state store for Faculty Scout."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._configure_connection()
        self.ensure_schema()

    def _configure_connection(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA foreign_keys=ON")

    def ensure_schema(self) -> None:
        """Create required tables and indexes if they do not exist."""
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS targets (
                    id INTEGER PRIMARY KEY,
                    university TEXT NOT NULL,
                    department TEXT NOT NULL DEFAULT '',
                    link TEXT NOT NULL DEFAULT '',
                    discovered_url TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    status_detail TEXT NOT NULL DEFAULT '',
                    last_run_id TEXT,
                    created_at TEXT,
                    updated_at TEXT,
                    UNIQUE(university, department)
                );

                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY,
                    run_type TEXT,
                    status TEXT,
                    force INTEGER,
                    total INTEGER,
                    done INTEGER,
                    successful INTEGER,
                    failed INTEGER,
                    skipped INTEGER,
                    message TEXT,
                    error TEXT,
                    summary_json TEXT,
                    started_at TEXT,
                    finished_at TEXT
                );

                CREATE TABLE IF NOT EXISTS faculty_records (
                    id INTEGER PRIMARY KEY,
                    university TEXT NOT NULL,
                    department TEXT NOT NULL,
                    record_key TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    source_url TEXT NOT NULL DEFAULT '',
                    profile_url TEXT NOT NULL DEFAULT '',
                    warnings_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'active',
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    UNIQUE(university, department, record_key)
                );

                CREATE TABLE IF NOT EXISTS page_snapshots (
                    url TEXT PRIMARY KEY,
                    final_url TEXT NOT NULL DEFAULT '',
                    content_hash TEXT NOT NULL,
                    html_gz BLOB NOT NULL,
                    subtree_urls_json TEXT NOT NULL DEFAULT '[]',
                    schema_fingerprint TEXT NOT NULL DEFAULT '',
                    fetched_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS changes (
                    id INTEGER PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    university TEXT NOT NULL,
                    department TEXT NOT NULL,
                    change_type TEXT NOT NULL,
                    record_key TEXT NOT NULL,
                    display_name TEXT NOT NULL DEFAULT '',
                    details_json TEXT NOT NULL DEFAULT '{}',
                    changed_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_targets_status
                    ON targets(status);
                CREATE INDEX IF NOT EXISTS idx_faculty_records_target_status
                    ON faculty_records(university, department, status);
                CREATE INDEX IF NOT EXISTS idx_changes_run_id
                    ON changes(run_id);
                CREATE INDEX IF NOT EXISTS idx_changes_target
                    ON changes(university, department);
                """
            )

    def __enter__(self) -> StateStore:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying SQLite connection safely."""
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    # ------------------------------------------------------------------
    # Target CRUD
    # ------------------------------------------------------------------

    def upsert_target(
        self,
        university: str,
        department: str = "",
        *,
        link: str = "",
        discovered_url: str = "",
        status: TargetStatus | str | None = None,
        status_detail: str = "",
    ) -> Target:
        """Insert or update a scrape target keyed by `(university, department)`."""
        uni = _normalize_text(university)
        if not uni:
            raise ValueError("university cannot be blank")
        dept = _normalize_text(department)
        link_clean = _normalize_text(link)
        discovered_clean = _normalize_text(discovered_url)
        now = utc_now_iso()

        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT * FROM targets WHERE university = ? AND department = ?",
                (uni, dept),
            ).fetchone()

            if existing is None:
                parsed_status, parsed_detail = (
                    _parse_status_input(status, status_detail)
                    if status is not None
                    else (TargetStatus.PENDING, status_detail)
                )
                self._conn.execute(
                    """
                    INSERT INTO targets (
                        university, department, link, discovered_url,
                        status, status_detail, last_run_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)
                    """,
                    (uni, dept, link_clean, discovered_clean, parsed_status.value, parsed_detail, now, now),
                )
            else:
                new_link = link_clean if link_clean else str(existing["link"])
                new_discovered = discovered_clean if discovered_clean else str(existing["discovered_url"])
                if status is not None:
                    parsed_status, parsed_detail = _parse_status_input(status, status_detail)
                    new_status = parsed_status.value
                    new_detail = parsed_detail
                else:
                    new_status = str(existing["status"])
                    new_detail = status_detail if status_detail else str(existing["status_detail"])
                self._conn.execute(
                    """
                    UPDATE targets
                    SET link = ?, discovered_url = ?, status = ?, status_detail = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (new_link, new_discovered, new_status, new_detail, now, int(existing["id"])),
                )

            row = self._conn.execute(
                "SELECT * FROM targets WHERE university = ? AND department = ?",
                (uni, dept),
            ).fetchone()
            assert row is not None
            return _row_to_target(row)

    def get_target(self, university: str, department: str = "") -> Target | None:
        """Fetch a single target by `(university, department)`."""
        uni = _normalize_text(university)
        dept = _normalize_text(department)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM targets WHERE university = ? AND department = ?",
                (uni, dept),
            ).fetchone()
            return _row_to_target(row) if row is not None else None

    def list_targets(
        self,
        status: TargetStatus | str | None = None,
        university: str | None = None,
    ) -> list[Target]:
        """List targets optionally filtered by `status` and/or `university`."""
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            parsed_status, _ = _parse_status_input(status)
            clauses.append("status = ?")
            params.append(parsed_status.value)
        if university is not None:
            clauses.append("university = ?")
            params.append(_normalize_text(university))

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM targets {where_sql} ORDER BY id ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [_row_to_target(row) for row in rows]

    def list_runnable_targets(self, *, retry_failed: bool = False) -> list[Target]:
        """Return targets eligible to run (`pending`, `url_found`, `skipped`, and optionally `failed`)."""
        allowed = [
            TargetStatus.PENDING.value,
            TargetStatus.URL_FOUND.value,
            TargetStatus.SKIPPED.value,
        ]
        if retry_failed:
            allowed.append(TargetStatus.FAILED.value)
        placeholders = ", ".join("?" for _ in allowed)
        sql = f"SELECT * FROM targets WHERE status IN ({placeholders}) ORDER BY id ASC"
        with self._lock:
            rows = self._conn.execute(sql, allowed).fetchall()
            return [_row_to_target(row) for row in rows]

    def remove_target(self, university: str, department: str = "") -> bool:
        """Delete a target by `(university, department)`. Returns True if deleted."""
        uni = _normalize_text(university)
        dept = _normalize_text(department)
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM targets WHERE university = ? AND department = ?",
                (uni, dept),
            )
            return cur.rowcount > 0

    def update_target_status(
        self,
        university: str,
        department: str,
        status: TargetStatus | str,
        detail: str = "",
        *,
        discovered_url: str | None = None,
        run_id: str | None = None,
    ) -> Target | None:
        """Update target status, optional detail, discovered_url, and last_run_id."""
        uni = _normalize_text(university)
        dept = _normalize_text(department)
        parsed_status, parsed_detail = _parse_status_input(status, detail)
        now = utc_now_iso()

        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT * FROM targets WHERE university = ? AND department = ?",
                (uni, dept),
            ).fetchone()
            if existing is None:
                return None

            new_discovered = (
                _normalize_text(discovered_url)
                if discovered_url is not None
                else str(existing["discovered_url"])
            )
            new_run_id = run_id if run_id is not None else existing["last_run_id"]
            self._conn.execute(
                """
                UPDATE targets
                SET status = ?, status_detail = ?, discovered_url = ?, last_run_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (parsed_status.value, parsed_detail, new_discovered, new_run_id, now, int(existing["id"])),
            )
            updated = self._conn.execute(
                "SELECT * FROM targets WHERE id = ?",
                (int(existing["id"]),),
            ).fetchone()
            assert updated is not None
            return _row_to_target(updated)

    def clear_all_statuses(self) -> int:
        """Reset all targets back to `pending` and return count of targets reset."""
        now = utc_now_iso()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE targets
                SET status = ?, status_detail = '', updated_at = ?
                WHERE status != ? OR status_detail != ''
                """,
                (TargetStatus.PENDING.value, now, TargetStatus.PENDING.value),
            )
            return int(cur.rowcount)

    def sync_targets_from_rows(self, rows: list[dict[str, str]]) -> dict[str, int]:
        """Synchronize parsed Excel target rows into SQLite.

        - Inserts new `(university, department)` rows.
        - Upserts non-empty `link` updates.
        - Respects cleared Excel status `""` by resetting existing `completed`/`failed` targets to `pending`.
        - Applies explicit non-empty Excel status updates.
        """
        counts = {"inserted": 0, "updated": 0, "reset": 0}
        now = utc_now_iso()

        with self._lock, self._conn:
            for row in rows:
                uni = _normalize_text(row.get("university"))
                if not uni:
                    continue
                dept = _normalize_text(row.get("department"))
                link = _normalize_text(row.get("link"))
                raw_status = _normalize_text(row.get("status"))
                parsed_status, parsed_detail = TargetStatus.parse(raw_status)

                existing = self._conn.execute(
                    "SELECT * FROM targets WHERE university = ? AND department = ?",
                    (uni, dept),
                ).fetchone()

                if existing is None:
                    self._conn.execute(
                        """
                        INSERT INTO targets (
                            university, department, link, discovered_url,
                            status, status_detail, last_run_id, created_at, updated_at
                        ) VALUES (?, ?, ?, '', ?, ?, NULL, ?, ?)
                        """,
                        (uni, dept, link, parsed_status.value, parsed_detail, now, now),
                    )
                    counts["inserted"] += 1
                    continue

                existing_status = TargetStatus(str(existing["status"]))
                existing_detail = str(existing["status_detail"])
                existing_link = str(existing["link"])

                new_link = existing_link
                link_changed = False
                if link and link != existing_link:
                    new_link = link
                    link_changed = True

                new_status = existing_status
                new_detail = existing_detail
                status_reset = False
                status_updated = False

                if raw_status == "":
                    if existing_status in (TargetStatus.COMPLETED, TargetStatus.FAILED):
                        new_status = TargetStatus.PENDING
                        new_detail = ""
                        status_reset = True
                elif parsed_status == TargetStatus.PENDING:
                    if existing_status != TargetStatus.PENDING or existing_detail != parsed_detail:
                        new_status = TargetStatus.PENDING
                        new_detail = parsed_detail
                        status_reset = True
                else:
                    if parsed_status != existing_status or (parsed_detail and parsed_detail != existing_detail):
                        new_status = parsed_status
                        new_detail = parsed_detail
                        status_updated = True

                if link_changed or status_reset or status_updated:
                    self._conn.execute(
                        """
                        UPDATE targets
                        SET link = ?, status = ?, status_detail = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (new_link, new_status.value, new_detail, now, int(existing["id"])),
                    )
                    if status_reset:
                        counts["reset"] += 1
                    if link_changed or status_updated:
                        counts["updated"] += 1

        return counts

    # ------------------------------------------------------------------
    # Run CRUD
    # ------------------------------------------------------------------

    @overload
    def create_run(self, run: RunRecord) -> RunRecord: ...

    @overload
    def create_run(
        self,
        run: str,
        run_type: RunType,
        *,
        status: RunStatus = "running",
        force: bool = False,
        total: int = 0,
        message: str = "",
    ) -> RunRecord: ...

    def create_run(
        self,
        run: RunRecord | str,
        run_type: RunType | None = None,
        *,
        status: RunStatus = "running",
        force: bool = False,
        total: int = 0,
        message: str = "",
    ) -> RunRecord:
        """Persist a new run record."""
        if isinstance(run, RunRecord):
            record = run.model_copy(
                update={"started_at": run.started_at or utc_now_iso()}
            )
        else:
            if run_type is None:
                raise ValueError("run_type is required when creating a run by ID")
            record = RunRecord(
                id=run,
                run_type=run_type,
                status=status,
                force=force,
                total=total,
                message=message,
                started_at=utc_now_iso(),
            )

        summary_json = (
            json.dumps(record.summary, ensure_ascii=False, default=str)
            if record.summary is not None
            else None
        )
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO runs (
                    id, run_type, status, force, total, done, successful, failed, skipped,
                    message, error, summary_json, started_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    record.run_type,
                    record.status,
                    int(record.force),
                    record.total,
                    record.done,
                    record.successful,
                    record.failed,
                    record.skipped,
                    record.message,
                    record.error,
                    summary_json,
                    record.started_at,
                    record.finished_at,
                ),
            )
        return record

    def get_run(self, run_id: str) -> RunRecord | None:
        """Fetch a run record by ID."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            return _row_to_run(row) if row is not None else None

    def list_runs(self, limit: int = 50) -> list[RunRecord]:
        """List recent runs ordered newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM runs ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [_row_to_run(row) for row in rows]

    def has_active_run(self) -> RunRecord | None:
        """Return the latest run currently in `running` or `stopping` state, if any."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM runs
                WHERE status IN ('running', 'stopping')
                ORDER BY started_at DESC, rowid DESC
                LIMIT 1
                """
            ).fetchone()
            return _row_to_run(row) if row is not None else None

    @overload
    def update_run(self, run_or_id: RunRecord) -> RunRecord | None: ...

    @overload
    def update_run(
        self,
        run_or_id: str,
        *,
        status: RunStatus | object = ...,
        total: int | object = ...,
        done: int | object = ...,
        successful: int | object = ...,
        failed: int | object = ...,
        skipped: int | object = ...,
        message: str | object = ...,
        error: str | None | object = ...,
        summary: dict[str, Any] | None | object = ...,
        finished_at: str | None | object = ...,
    ) -> RunRecord | None: ...

    def update_run(
        self,
        run_or_id: RunRecord | str,
        *,
        status: RunStatus | object = _UNSET,
        total: int | object = _UNSET,
        done: int | object = _UNSET,
        successful: int | object = _UNSET,
        failed: int | object = _UNSET,
        skipped: int | object = _UNSET,
        message: str | object = _UNSET,
        error: str | None | object = _UNSET,
        summary: dict[str, Any] | None | object = _UNSET,
        finished_at: str | None | object = _UNSET,
    ) -> RunRecord | None:
        """Update an existing run record by `RunRecord` or `run_id` + keyword fields."""
        if isinstance(run_or_id, RunRecord):
            run_id = run_or_id.id
            updates: dict[str, Any] = {
                "status": run_or_id.status,
                "force": int(run_or_id.force),
                "total": run_or_id.total,
                "done": run_or_id.done,
                "successful": run_or_id.successful,
                "failed": run_or_id.failed,
                "skipped": run_or_id.skipped,
                "message": run_or_id.message,
                "error": run_or_id.error,
                "summary_json": (
                    json.dumps(run_or_id.summary, ensure_ascii=False, default=str)
                    if run_or_id.summary is not None
                    else None
                ),
                "finished_at": run_or_id.finished_at,
            }
        else:
            run_id = run_or_id
            updates = {}
            if status is not _UNSET:
                updates["status"] = status
            if total is not _UNSET:
                updates["total"] = total
            if done is not _UNSET:
                updates["done"] = done
            if successful is not _UNSET:
                updates["successful"] = successful
            if failed is not _UNSET:
                updates["failed"] = failed
            if skipped is not _UNSET:
                updates["skipped"] = skipped
            if message is not _UNSET:
                updates["message"] = message
            if error is not _UNSET:
                updates["error"] = error
            if summary is not _UNSET:
                updates["summary_json"] = (
                    json.dumps(summary, ensure_ascii=False, default=str)
                    if summary is not None
                    else None
                )
            if finished_at is not _UNSET:
                updates["finished_at"] = finished_at

        with self._lock, self._conn:
            existing = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if existing is None:
                return None
            if updates:
                assignments = ", ".join(f"{col} = ?" for col in updates)
                values = [*updates.values(), run_id]
                self._conn.execute(f"UPDATE runs SET {assignments} WHERE id = ?", values)
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            assert row is not None
            return _row_to_run(row)

    def mark_stale_runs_stopped(self) -> int:
        """Mark any leftover `running` or `stopping` runs as `stopped`."""
        now = utc_now_iso()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE runs
                SET status = 'stopped',
                    finished_at = COALESCE(finished_at, ?),
                    message = CASE
                        WHEN COALESCE(message, '') = '' THEN 'Stopped after unexpected shutdown'
                        ELSE message
                    END
                WHERE status IN ('running', 'stopping')
                """,
                (now,),
            )
            return int(cur.rowcount)

    # ------------------------------------------------------------------
    # Atomic target extraction commit
    # ------------------------------------------------------------------

    def commit_target_extraction(
        self,
        run_id: str,
        university: str,
        department: str,
        records: list[FacultyRecord],
        snapshots: list[PageSnapshot],
        *,
        listing_url: str = "",
        confirmed_empty: bool = False,
        mark_skipped: bool = False,
        status_detail: str = "",
    ) -> list[ChangeEvent]:
        """Atomically commit records, change diffs, snapshots, and target status in one transaction."""
        uni = _normalize_text(university)
        if not uni:
            raise ValueError("university cannot be blank")
        dept = _normalize_text(department)
        listing_clean = _normalize_text(listing_url)
        now = utc_now_iso()
        events: list[ChangeEvent] = []

        with self._lock, self._conn:
            # Ensure target row exists before updating status.
            self._conn.execute(
                """
                INSERT INTO targets (
                    university, department, link, discovered_url,
                    status, status_detail, last_run_id, created_at, updated_at
                ) VALUES (?, ?, '', ?, 'pending', '', NULL, ?, ?)
                ON CONFLICT(university, department) DO NOTHING
                """,
                (uni, dept, listing_clean, now, now),
            )

            if mark_skipped:
                self._conn.execute(
                    """
                    UPDATE faculty_records
                    SET last_seen = ?
                    WHERE university = ? AND department = ? AND status = 'active'
                    """,
                    (now, uni, dept),
                )
                self._conn.execute(
                    """
                    UPDATE targets
                    SET status = ?,
                        status_detail = ?,
                        last_run_id = ?,
                        discovered_url = CASE WHEN ? != '' THEN ? ELSE discovered_url END,
                        updated_at = ?
                    WHERE university = ? AND department = ?
                    """,
                    (
                        TargetStatus.SKIPPED.value,
                        status_detail,
                        run_id,
                        listing_clean,
                        listing_clean,
                        now,
                        uni,
                        dept,
                    ),
                )
                return []

            existing_rows = self._conn.execute(
                "SELECT * FROM faculty_records WHERE university = ? AND department = ?",
                (uni, dept),
            ).fetchall()
            existing_by_key: dict[str, sqlite3.Row] = {str(r["record_key"]): r for r in existing_rows}
            active_existing_count = sum(1 for r in existing_rows if str(r["status"]) == "active")

            if not records and active_existing_count > 0 and not confirmed_empty:
                raise ValueError(
                    f"Refusing to wipe {active_existing_count} active record(s) for "
                    f"({uni!r}, {dept!r}) with empty extraction unless confirmed_empty=True"
                )

            deduped_incoming: dict[str, FacultyRecord] = {}
            for idx, rec in enumerate(records):
                rk = rec.record_key.strip() or _fallback_record_key(rec, idx)
                deduped_incoming[rk] = rec

            for rk, rec in deduped_incoming.items():
                data_json = json.dumps(rec.data, sort_keys=True, ensure_ascii=False, default=str)
                warnings_json = json.dumps(rec.warnings, ensure_ascii=False)
                display_name = _display_name_from_data(rec.data, rk)
                source_url = rec.source_url.strip()
                profile_url = rec.profile_url.strip()

                prev = existing_by_key.get(rk)
                if prev is None:
                    first_seen = rec.first_seen or now
                    self._conn.execute(
                        """
                        INSERT INTO faculty_records (
                            university, department, record_key, data_json,
                            source_url, profile_url, warnings_json, status,
                            first_seen, last_seen
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                        """,
                        (uni, dept, rk, data_json, source_url, profile_url, warnings_json, first_seen, now),
                    )
                    events.append(
                        ChangeEvent(
                            run_id=run_id,
                            university=uni,
                            department=dept,
                            change_type="added",
                            record_key=rk,
                            display_name=display_name,
                            details={"after": rec.data},
                            changed_at=now,
                        )
                    )
                else:
                    prev_data = cast(dict[str, Any], json.loads(str(prev["data_json"])))
                    prev_status = str(prev["status"])
                    prev_profile = str(prev["profile_url"])
                    self._conn.execute(
                        """
                        UPDATE faculty_records
                        SET data_json = ?, source_url = ?, profile_url = ?, warnings_json = ?,
                            status = 'active', last_seen = ?
                        WHERE id = ?
                        """,
                        (data_json, source_url, profile_url, warnings_json, now, int(prev["id"])),
                    )
                    field_diffs = _diff_record_fields(
                        prev_data,
                        rec.data,
                        old_profile_url=prev_profile,
                        new_profile_url=profile_url,
                    )
                    if prev_status == "removed":
                        details: dict[str, Any] = {"after": rec.data}
                        if field_diffs:
                            details["fields"] = field_diffs
                        events.append(
                            ChangeEvent(
                                run_id=run_id,
                                university=uni,
                                department=dept,
                                change_type="reappeared",
                                record_key=rk,
                                display_name=display_name,
                                details=details,
                                changed_at=now,
                            )
                        )
                    elif field_diffs:
                        events.append(
                            ChangeEvent(
                                run_id=run_id,
                                university=uni,
                                department=dept,
                                change_type="updated",
                                record_key=rk,
                                display_name=display_name,
                                details={"fields": field_diffs},
                                changed_at=now,
                            )
                        )

            for rk, prev in existing_by_key.items():
                if rk not in deduped_incoming and str(prev["status"]) == "active":
                    prev_data = cast(dict[str, Any], json.loads(str(prev["data_json"])))
                    display_name = _display_name_from_data(prev_data, rk)
                    self._conn.execute(
                        "UPDATE faculty_records SET status = 'removed' WHERE id = ?",
                        (int(prev["id"]),),
                    )
                    events.append(
                        ChangeEvent(
                            run_id=run_id,
                            university=uni,
                            department=dept,
                            change_type="removed",
                            record_key=rk,
                            display_name=display_name,
                            details={"before": prev_data},
                            changed_at=now,
                        )
                    )

            for event in events:
                cur = self._conn.execute(
                    """
                    INSERT INTO changes (
                        run_id, university, department, change_type,
                        record_key, display_name, details_json, changed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event.run_id,
                        event.university,
                        event.department,
                        event.change_type,
                        event.record_key,
                        event.display_name,
                        json.dumps(event.details, ensure_ascii=False, default=str),
                        event.changed_at,
                    ),
                )
                event.id = int(cur.lastrowid) if cur.lastrowid is not None else None

            for snap in snapshots:
                compressed = zlib.compress(snap.html.encode("utf-8"))
                subtree_json = json.dumps(snap.subtree_urls, ensure_ascii=False)
                fetched_at = snap.fetched_at or now
                self._conn.execute(
                    """
                    INSERT INTO page_snapshots (
                        url, final_url, content_hash, html_gz,
                        subtree_urls_json, schema_fingerprint, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(url) DO UPDATE SET
                        final_url = excluded.final_url,
                        content_hash = excluded.content_hash,
                        html_gz = excluded.html_gz,
                        subtree_urls_json = excluded.subtree_urls_json,
                        schema_fingerprint = excluded.schema_fingerprint,
                        fetched_at = excluded.fetched_at
                    """,
                    (
                        snap.url,
                        snap.final_url,
                        snap.content_hash,
                        sqlite3.Binary(compressed),
                        subtree_json,
                        snap.schema_fingerprint,
                        fetched_at,
                    ),
                )

            self._conn.execute(
                """
                UPDATE targets
                SET status = ?,
                    status_detail = ?,
                    last_run_id = ?,
                    discovered_url = CASE WHEN ? != '' THEN ? ELSE discovered_url END,
                    updated_at = ?
                WHERE university = ? AND department = ?
                """,
                (
                    TargetStatus.COMPLETED.value,
                    status_detail,
                    run_id,
                    listing_clean,
                    listing_clean,
                    now,
                    uni,
                    dept,
                ),
            )

        return events

    # ------------------------------------------------------------------
    # Snapshots / cache
    # ------------------------------------------------------------------

    def get_snapshot(self, url: str) -> PageSnapshot | None:
        """Retrieve and decompress a cached page snapshot by URL."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM page_snapshots WHERE url = ?",
                (url,),
            ).fetchone()
            if row is None:
                return None
            html_bytes = zlib.decompress(bytes(row["html_gz"]))
            return PageSnapshot(
                url=str(row["url"]),
                final_url=str(row["final_url"]),
                content_hash=str(row["content_hash"]),
                html=html_bytes.decode("utf-8"),
                subtree_urls=cast(list[str], json.loads(str(row["subtree_urls_json"]))),
                schema_fingerprint=str(row["schema_fingerprint"]),
                fetched_at=str(row["fetched_at"]),
            )

    def clear_snapshots(self) -> int:
        """Delete all cached page snapshots and return number deleted."""
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM page_snapshots")
            return int(cur.rowcount)

    def cache_stats(self) -> dict[str, int]:
        """Return snapshot count and total compressed byte size."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(LENGTH(html_gz)), 0) AS total_bytes FROM page_snapshots"
            ).fetchone()
            assert row is not None
            return {
                "snapshots": int(row["cnt"]),
                "compressed_bytes": int(row["total_bytes"]),
            }

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def query_records(
        self,
        university: str | None = None,
        department: str | None = None,
        include_removed: bool = False,
    ) -> list[FacultyRecord]:
        """Query stored faculty records with optional university/department filters."""
        clauses: list[str] = []
        params: list[Any] = []
        if university is not None:
            clauses.append("university = ?")
            params.append(_normalize_text(university))
        if department is not None:
            clauses.append("department = ?")
            params.append(_normalize_text(department))
        if not include_removed:
            clauses.append("status = 'active'")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM faculty_records {where_sql} ORDER BY university ASC, department ASC, id ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [_row_to_faculty_record(row) for row in rows]

    def query_changes(
        self,
        run_id: str | None = None,
        university: str | None = None,
        limit: int = 500,
    ) -> list[ChangeEvent]:
        """Query change audit events ordered newest first."""
        clauses: list[str] = []
        params: list[Any] = []
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)
        if university is not None:
            clauses.append("university = ?")
            params.append(_normalize_text(university))

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM changes {where_sql} ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [_row_to_change_event(row) for row in rows]

    def status_summary(self) -> dict[str, int]:
        """Return target counts grouped by canonical `TargetStatus` plus `total`."""
        counts: dict[str, int] = {status.value: 0 for status in TargetStatus}
        total = 0
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM targets GROUP BY status"
            ).fetchall()
            for row in rows:
                st = str(row["status"])
                cnt = int(row["cnt"])
                counts[st] = cnt
                total += cnt
        counts["total"] = total
        return counts
