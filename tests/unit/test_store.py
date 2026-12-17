"""Unit tests for SQLite-backed StateStore."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fscout.models import FacultyRecord, PageSnapshot, RunRecord, TargetStatus
from fscout.store import StateStore


def _make_record(
    key: str,
    name: str,
    *,
    email: str = "",
    university: str = "MIT",
    department: str = "CS",
    source_url: str = "https://cs.mit.edu/faculty",
    profile_url: str = "",
) -> FacultyRecord:
    data: dict[str, object] = {"English Full Name": name}
    if email:
        data["Email"] = email
    return FacultyRecord(
        record_key=key,
        university=university,
        department=department,
        data=data,
        source_url=source_url,
        profile_url=profile_url,
    )


def _make_snapshot(
    url: str = "https://cs.mit.edu/faculty",
    html: str = "<html><body><h1>Faculty 張三</h1></body></html>",
    content_hash: str = "abc123",
    subtree_urls: list[str] | None = None,
    schema_fingerprint: str = "fp-1",
) -> PageSnapshot:
    return PageSnapshot(
        url=url,
        final_url=url,
        content_hash=content_hash,
        html=html,
        subtree_urls=subtree_urls or [],
        schema_fingerprint=schema_fingerprint,
        fetched_at="2026-12-16T00:00:00+00:00",
    )


class TestStoreSetupAndLifecycle:
    def test_pragmas_tables_indexes_and_idempotency(self, tmp_path: Path) -> None:
        db_path = tmp_path / "nested" / "fscout.db"
        with StateStore(db_path) as store:
            store.ensure_schema()

            conn = sqlite3.connect(str(db_path))
            try:
                journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                assert str(journal_mode).lower() == "wal"

                tables = {
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                assert {"targets", "runs", "faculty_records", "page_snapshots", "changes"} <= tables

                indexes = {
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='index'"
                    ).fetchall()
                }
                assert {
                    "idx_targets_status",
                    "idx_faculty_records_target_status",
                    "idx_changes_run_id",
                    "idx_changes_target",
                } <= indexes
            finally:
                conn.close()

            busy_timeout = store._conn.execute("PRAGMA busy_timeout").fetchone()[0]
            fk = store._conn.execute("PRAGMA foreign_keys").fetchone()[0]
            assert int(busy_timeout) == 5000
            assert int(fk) == 1

        # Double close must be safe
        store.close()

    def test_thread_safe_concurrent_upserts(self, tmp_path: Path) -> None:
        db_path = tmp_path / "concurrent.db"
        with StateStore(db_path) as store:
            def _worker(idx: int) -> str:
                t = store.upsert_target(f"Univ {idx % 5}", f"Dept {idx}")
                return t.university

            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(_worker, range(30)))

            assert len(results) == 30
            assert len(store.list_targets()) == 30


class TestTargetCRUD:
    def test_upsert_get_unique_empty_department_and_slash_names(self, tmp_path: Path) -> None:
        with StateStore(tmp_path / "store.db") as store:
            with pytest.raises(ValueError, match="blank"):
                store.upsert_target("   ", "CS")

            t1 = store.upsert_target("MIT", "", link="https://mit.edu/depts")
            t2 = store.upsert_target("MIT", "", discovered_url="https://mit.edu/discovered")
            assert t1.id == t2.id
            assert t2.department == ""
            assert t2.link == "https://mit.edu/depts"
            assert t2.discovered_url == "https://mit.edu/discovered"
            assert len(store.list_targets()) == 1

            slash = store.upsert_target("Univ A/B", "Electrical / Computer Engineering")
            fetched = store.get_target("Univ A/B", "Electrical / Computer Engineering")
            assert fetched is not None
            assert fetched.id == slash.id
            assert fetched.university == "Univ A/B"
            assert fetched.department == "Electrical / Computer Engineering"

    def test_list_runnable_remove_clear_and_summary(self, tmp_path: Path) -> None:
        with StateStore(tmp_path / "store.db") as store:
            store.upsert_target("U1", "D1", status=TargetStatus.PENDING)
            store.upsert_target("U1", "D2", status=TargetStatus.URL_FOUND)
            store.upsert_target("U1", "D3", status=TargetStatus.SKIPPED)
            store.upsert_target("U2", "D4", status=TargetStatus.COMPLETED)
            store.upsert_target("U2", "D5", status=TargetStatus.FAILED, status_detail="403")
            store.upsert_target("U2", "D6", status=TargetStatus.RUNNING)

            assert [t.department for t in store.list_targets(university="U1")] == ["D1", "D2", "D3"]
            assert [t.department for t in store.list_targets(status=TargetStatus.FAILED)] == ["D5"]

            runnable_no_retry = [t.department for t in store.list_runnable_targets(retry_failed=False)]
            assert runnable_no_retry == ["D1", "D2", "D3"]

            runnable_retry = [t.department for t in store.list_runnable_targets(retry_failed=True)]
            assert runnable_retry == ["D1", "D2", "D3", "D5"]

            summary = store.status_summary()
            assert summary == {
                "pending": 1,
                "url_found": 1,
                "running": 1,
                "completed": 1,
                "skipped": 1,
                "failed": 1,
                "total": 6,
            }

            updated = store.update_target_status(
                "U1",
                "D1",
                TargetStatus.URL_FOUND,
                discovered_url="https://u1.edu/d1",
                run_id="run-1",
            )
            assert updated is not None
            assert updated.status == TargetStatus.URL_FOUND
            assert updated.discovered_url == "https://u1.edu/d1"
            assert updated.last_run_id == "run-1"
            assert store.update_target_status("Missing", "D1", TargetStatus.FAILED) is None

            reset_count = store.clear_all_statuses()
            assert reset_count == 6
            assert store.clear_all_statuses() == 0
            assert store.get_target("U1", "D1") is not None
            assert store.get_target("U1", "D1").discovered_url == "https://u1.edu/d1"  # type: ignore[union-attr]

            assert store.remove_target("U2", "D6") is True
            assert store.remove_target("U2", "D6") is False

    def test_sync_targets_from_rows_resets_cleared_and_counts(self, tmp_path: Path) -> None:
        with StateStore(tmp_path / "store.db") as store:
            store.upsert_target("MIT", "CS", link="https://old.mit.edu", status=TargetStatus.COMPLETED)
            store.upsert_target(
                "MIT",
                "Math",
                status=TargetStatus.FAILED,
                status_detail="timeout",
            )
            store.upsert_target("MIT", "Physics", status=TargetStatus.URL_FOUND)
            store.upsert_target("MIT", "Bio", status=TargetStatus.PENDING)

            counts = store.sync_targets_from_rows(
                [
                    {"university": "MIT", "department": "CS", "link": "https://new.mit.edu", "status": ""},
                    {"university": "MIT", "department": "Math", "link": "", "status": ""},
                    {"university": "MIT", "department": "Physics", "link": "", "status": ""},
                    {"university": "MIT", "department": "Bio", "link": "", "status": "completed"},
                    {"university": "Stanford", "department": "CS", "link": "https://cs.stanford.edu", "status": ""},
                    {"university": "", "department": "Ignored", "link": "", "status": ""},
                ]
            )
            assert counts == {"inserted": 1, "updated": 2, "reset": 2}

            cs = store.get_target("MIT", "CS")
            assert cs is not None
            assert cs.status == TargetStatus.PENDING
            assert cs.link == "https://new.mit.edu"

            math = store.get_target("MIT", "Math")
            assert math is not None
            assert math.status == TargetStatus.PENDING
            assert math.status_detail == ""

            physics = store.get_target("MIT", "Physics")
            assert physics is not None
            assert physics.status == TargetStatus.URL_FOUND

            bio = store.get_target("MIT", "Bio")
            assert bio is not None
            assert bio.status == TargetStatus.COMPLETED


class TestRunCRUD:
    def test_run_lifecycle_active_and_stale_recovery(self, tmp_path: Path) -> None:
        with StateStore(tmp_path / "store.db") as store:
            assert store.has_active_run() is None

            r1 = store.create_run("run-1", "run", total=5, message="Starting")
            assert r1.status == "running"
            active = store.has_active_run()
            assert active is not None and active.id == "run-1"

            updated = store.update_run(
                "run-1",
                status="completed",
                done=5,
                successful=4,
                failed=1,
                error="1 failed",
                summary={"records": 42},
                finished_at="2026-12-16T01:00:00+00:00",
            )
            assert updated is not None
            assert updated.summary == {"records": 42}
            assert store.has_active_run() is None

            # Explicit error=None clears error while keeping summary
            cleared = store.update_run("run-1", error=None)
            assert cleared is not None
            assert cleared.error is None
            assert cleared.summary == {"records": 42}

            r2 = store.create_run(RunRecord(id="run-2", run_type="discover", status="stopping", total=2))
            assert r2.id == "run-2"
            assert store.update_run("missing", status="failed") is None

            stopped_count = store.mark_stale_runs_stopped()
            assert stopped_count == 1
            r2_after = store.get_run("run-2")
            assert r2_after is not None
            assert r2_after.status == "stopped"
            assert r2_after.finished_at is not None

            runs = store.list_runs(limit=10)
            assert [r.id for r in runs] == ["run-2", "run-1"]


class TestAtomicCommitAndQueries:
    def test_commit_diff_lifecycle_and_snapshots(self, tmp_path: Path) -> None:
        with StateStore(tmp_path / "store.db") as store:
            store.upsert_target("MIT", "CS")
            snap1 = _make_snapshot(
                url="https://cs.mit.edu/faculty",
                html="<html><body>Alice &amp; Bob 中文</body></html>",
                subtree_urls=["https://cs.mit.edu/faculty?page=2"],
            )
            rec_a = _make_record("a@mit.edu", "Alice", email="a@mit.edu", profile_url="https://cs.mit.edu/a")
            rec_b = _make_record("b@mit.edu", "Bob", email="b@mit.edu")
            rec_d = _make_record("d@mit.edu", "Dana", email="d@mit.edu")

            ev1 = store.commit_target_extraction(
                "run-1",
                "MIT",
                "CS",
                [rec_a, rec_b, rec_d],
                [snap1],
                listing_url="https://cs.mit.edu/faculty",
            )
            assert [e.change_type for e in ev1] == ["added", "added", "added"]
            assert ev1[0].display_name == "Alice"
            assert all(e.id is not None for e in ev1)

            target = store.get_target("MIT", "CS")
            assert target is not None
            assert target.status == TargetStatus.COMPLETED
            assert target.discovered_url == "https://cs.mit.edu/faculty"
            assert target.last_run_id == "run-1"

            loaded_snap = store.get_snapshot("https://cs.mit.edu/faculty")
            assert loaded_snap is not None
            assert "中文" in loaded_snap.html
            assert loaded_snap.subtree_urls == ["https://cs.mit.edu/faculty?page=2"]
            assert store.get_snapshot("https://missing.example") is None

            stats = store.cache_stats()
            assert stats["snapshots"] == 1
            assert stats["compressed_bytes"] > 0

            # Run 2: Dana unchanged, Alice updated, Bob removed, Charlie added
            before_map = {r.record_key: r for r in store.query_records("MIT", "CS")}
            alice_before = before_map["a@mit.edu"]
            bob_before = before_map["b@mit.edu"]

            rec_c = _make_record("c@mit.edu", "Charlie", email="c@mit.edu")
            rec_a_mod = _make_record("a@mit.edu", "Alice Smith", email="a@mit.edu", profile_url="https://cs.mit.edu/a")
            rec_d_same = _make_record("d@mit.edu", "Dana", email="d@mit.edu")

            ev2 = store.commit_target_extraction(
                "run-2",
                "MIT",
                "CS",
                [rec_a_mod, rec_c, rec_d_same],
                [snap1],
            )
            types2 = {e.record_key: e.change_type for e in ev2}
            assert types2 == {
                "a@mit.edu": "updated",
                "c@mit.edu": "added",
                "b@mit.edu": "removed",
            }
            alice_ev = next(e for e in ev2 if e.record_key == "a@mit.edu")
            assert alice_ev.details["fields"]["English Full Name"] == {
                "old": "Alice",
                "new": "Alice Smith",
            }

            active = store.query_records("MIT", "CS", include_removed=False)
            assert [r.record_key for r in active] == ["a@mit.edu", "d@mit.edu", "c@mit.edu"]
            all_recs = store.query_records("MIT", "CS", include_removed=True)
            bob_after = next(r for r in all_recs if r.record_key == "b@mit.edu")
            assert bob_after.status == "removed"
            # Removing a record must preserve its historical last_seen timestamp
            assert bob_after.last_seen == bob_before.last_seen

            alice_after = next(r for r in active if r.record_key == "a@mit.edu")
            assert alice_after.first_seen == alice_before.first_seen

            # Run 3: Bob reappears
            ev3 = store.commit_target_extraction(
                "run-3",
                "MIT",
                "CS",
                [rec_a_mod, rec_b, rec_c, rec_d_same],
                [],
            )
            assert [(e.record_key, e.change_type) for e in ev3] == [("b@mit.edu", "reappeared")]

            # Run 4: mark_skipped=True refreshes last_seen on active records and marks SKIPPED
            before_skip = {r.record_key: r.last_seen for r in store.query_records("MIT", "CS")}
            ev4 = store.commit_target_extraction(
                "run-4",
                "MIT",
                "CS",
                [],
                [],
                mark_skipped=True,
                status_detail="unchanged",
            )
            assert ev4 == []
            after_skip = {r.record_key: r.last_seen for r in store.query_records("MIT", "CS")}
            assert after_skip["a@mit.edu"] >= before_skip["a@mit.edu"]
            t_skipped = store.get_target("MIT", "CS")
            assert t_skipped is not None
            assert t_skipped.status == TargetStatus.SKIPPED
            assert t_skipped.last_run_id == "run-4"

            # Query changes filters
            assert len(store.query_changes(run_id="run-2")) == 3
            assert len(store.query_changes(university="MIT", limit=2)) == 2

            assert store.clear_snapshots() == 1
            assert store.cache_stats() == {"snapshots": 0, "compressed_bytes": 0}

    def test_empty_extraction_guard_and_confirmed_empty(self, tmp_path: Path) -> None:
        with StateStore(tmp_path / "store.db") as store:
            store.upsert_target("MIT", "CS")
            store.commit_target_extraction(
                "run-1",
                "MIT",
                "CS",
                [_make_record("a@mit.edu", "Alice")],
                [_make_snapshot(url="https://cs.mit.edu/v1", content_hash="h1")],
            )

            # Empty extraction without confirmed_empty=True must abort and rollback atomically
            with pytest.raises(ValueError, match="confirmed_empty=True"):
                store.commit_target_extraction(
                    "run-2",
                    "MIT",
                    "CS",
                    [],
                    [_make_snapshot(url="https://cs.mit.edu/v2", content_hash="h2")],
                    confirmed_empty=False,
                )

            assert len(store.query_records("MIT", "CS")) == 1
            assert store.get_snapshot("https://cs.mit.edu/v2") is None
            target = store.get_target("MIT", "CS")
            assert target is not None and target.last_run_id == "run-1"

            # With confirmed_empty=True it legitimately removes active records
            events = store.commit_target_extraction(
                "run-3",
                "MIT",
                "CS",
                [],
                [_make_snapshot(url="https://cs.mit.edu/v2", content_hash="h2")],
                confirmed_empty=True,
            )
            assert [(e.record_key, e.change_type) for e in events] == [("a@mit.edu", "removed")]
            assert store.query_records("MIT", "CS", include_removed=False) == []
            assert store.get_snapshot("https://cs.mit.edu/v2") is not None

    def test_transaction_rollback_on_mid_commit_error(self, tmp_path: Path) -> None:
        with StateStore(tmp_path / "store.db") as store:
            store.upsert_target("MIT", "CS")
            bad_snap = _make_snapshot(url="https://cs.mit.edu/bad")
            # Force a failure during snapshot compression inside commit_target_extraction
            bad_snap_dict = bad_snap.model_copy()
            object.__setattr__(bad_snap_dict, "html", None)

            with pytest.raises(AttributeError):
                store.commit_target_extraction(
                    "run-bad",
                    "MIT",
                    "CS",
                    [_make_record("x@mit.edu", "Xavier")],
                    [bad_snap_dict],
                )

            assert store.query_records("MIT", "CS") == []
            assert store.query_changes(run_id="run-bad") == []
            target = store.get_target("MIT", "CS")
            assert target is not None and target.status == TargetStatus.PENDING

    def test_empty_record_key_fallback_and_profile_url_diff(self, tmp_path: Path) -> None:
        with StateStore(tmp_path / "store.db") as store:
            r_no_key_1 = FacultyRecord(
                record_key="",
                university="HKU",
                department="Law",
                data={"CustomField": "Prof One"},
                profile_url="https://law.hku.hk/p1",
            )
            r_no_key_2 = FacultyRecord(
                record_key="",
                university="HKU",
                department="Law",
                data={"CustomField": "Prof Two"},
                profile_url="https://law.hku.hk/p2",
            )
            ev1 = store.commit_target_extraction(
                "run-1",
                "HKU",
                "Law",
                [r_no_key_1, r_no_key_2],
                [],
            )
            assert len(ev1) == 2
            assert all(e.record_key.startswith("auto:") for e in ev1)
            assert ev1[0].display_name == "Prof One"

            # Profile URL change on keyed record creates _profile_url diff
            r_keyed = FacultyRecord(
                record_key="p3",
                university="HKU",
                department="Law",
                data={"Title": 42},
                profile_url="https://law.hku.hk/old",
            )
            ev_add = store.commit_target_extraction("run-2", "HKU", "Law", [r_keyed], [])
            assert ev_add[0].display_name == "p3"

            r_keyed_new_url = r_keyed.model_copy(update={"profile_url": "https://law.hku.hk/new"})
            ev_upd = store.commit_target_extraction("run-3", "HKU", "Law", [r_keyed_new_url], [])
            assert len(ev_upd) == 1
            assert ev_upd[0].change_type == "updated"
            assert ev_upd[0].details["fields"]["_profile_url"] == {
                "old": "https://law.hku.hk/old",
                "new": "https://law.hku.hk/new",
            }

    def test_string_status_parsing_explicit_pending_and_run_object_update(self, tmp_path: Path) -> None:
        with StateStore(tmp_path / "store.db") as store:
            t = store.upsert_target("Oxford", "Math", status="failed: 403")
            assert t.status == TargetStatus.FAILED
            assert t.status_detail == "403"

            counts = store.sync_targets_from_rows(
                [{"university": "Oxford", "department": "Math", "link": "", "status": "pending"}]
            )
            assert counts == {"inserted": 0, "updated": 0, "reset": 1}

            run = store.create_run("r-obj", "url-only", total=3)
            run_updated = run.model_copy(update={"status": "completed", "done": 3, "successful": 3})
            saved = store.update_run(run_updated)
            assert saved is not None
            assert saved.status == "completed"
            assert saved.done == 3

