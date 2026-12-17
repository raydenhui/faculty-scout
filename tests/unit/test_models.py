"""Unit tests for Faculty Scout domain models."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from fscout.models import (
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
    utc_now_iso,
)


class TestTargetStatus:
    @pytest.mark.parametrize(
        ("raw", "expected_status", "expected_detail"),
        [
            (None, TargetStatus.PENDING, ""),
            ("", TargetStatus.PENDING, ""),
            ("   ", TargetStatus.PENDING, ""),
            ("none", TargetStatus.PENDING, ""),
            ("NULL", TargetStatus.PENDING, ""),
            ("nan", TargetStatus.PENDING, ""),
            ("Pending", TargetStatus.PENDING, ""),
            ("url-found", TargetStatus.URL_FOUND, ""),
            ("url_found", TargetStatus.URL_FOUND, ""),
            ("URL-FOUND", TargetStatus.URL_FOUND, ""),
            ("running", TargetStatus.RUNNING, ""),
            ("Skipped", TargetStatus.SKIPPED, ""),
            ("skipped", TargetStatus.SKIPPED, ""),
            ("completed", TargetStatus.COMPLETED, ""),
            ("COMPLETED", TargetStatus.COMPLETED, ""),
            ("failed", TargetStatus.FAILED, ""),
            ("failed: timeout", TargetStatus.FAILED, "timeout"),
            ("FAILED:   HTTP 403 Forbidden  ", TargetStatus.FAILED, "HTTP 403 Forbidden"),
            ("custom-note", TargetStatus.PENDING, "custom-note"),
        ],
    )
    def test_parse(
        self,
        raw: str | None,
        expected_status: TargetStatus,
        expected_detail: str,
    ) -> None:
        status, detail = TargetStatus.parse(raw)
        assert status == expected_status
        assert detail == expected_detail

    def test_is_runnable_with_and_without_retry_failed(self) -> None:
        assert TargetStatus.PENDING.is_runnable(retry_failed=False) is True
        assert TargetStatus.URL_FOUND.is_runnable(retry_failed=False) is True
        assert TargetStatus.SKIPPED.is_runnable(retry_failed=False) is True
        assert TargetStatus.RUNNING.is_runnable(retry_failed=False) is False
        assert TargetStatus.COMPLETED.is_runnable(retry_failed=False) is False
        assert TargetStatus.FAILED.is_runnable(retry_failed=False) is False

        assert TargetStatus.FAILED.is_runnable(retry_failed=True) is True
        assert TargetStatus.COMPLETED.is_runnable(retry_failed=True) is False
        assert TargetStatus.RUNNING.is_runnable(retry_failed=True) is False

    def test_to_excel_value(self) -> None:
        assert TargetStatus.PENDING.to_excel_value() == ""
        assert TargetStatus.PENDING.to_excel_value("ignored") == ""
        assert TargetStatus.URL_FOUND.to_excel_value() == "url-found"
        assert TargetStatus.SKIPPED.to_excel_value() == "Skipped"
        assert TargetStatus.COMPLETED.to_excel_value() == "completed"
        assert TargetStatus.RUNNING.to_excel_value() == "running"
        assert TargetStatus.FAILED.to_excel_value() == "failed"
        assert TargetStatus.FAILED.to_excel_value("timeout") == "failed: timeout"


class TestTarget:
    def test_effective_url_and_university_only(self) -> None:
        t_explicit = Target(
            university="Metro University",
            department="Computer Science",
            link="  https://cs.metro.edu/faculty  ",
            discovered_url="https://cs.metro.edu/fallback",
        )
        assert t_explicit.effective_url == "https://cs.metro.edu/faculty"
        assert t_explicit.is_university_only is False

        t_discovered = Target(
            university="Metro University",
            department="Electrical / Computer Engineering",
            link="   ",
            discovered_url="  https://ece.metro.edu/people  ",
        )
        assert t_discovered.effective_url == "https://ece.metro.edu/people"
        assert t_discovered.is_university_only is False

        t_uni_only = Target(university="Metro University", department="   ")
        assert t_uni_only.effective_url == ""
        assert t_uni_only.is_university_only is True

    def test_forbids_extra_fields(self) -> None:
        with pytest.raises(ValidationError):
            Target(university="MIT", unexpected_field="x")  # type: ignore[call-arg]


class TestDomainRecords:
    def test_faculty_record_defaults_and_validation(self) -> None:
        rec = FacultyRecord(
            record_key="k:123",
            university="Metro University",
            department="Computer Science",
            data={"English Full Name": "Prof. Alice Johnson", "Email": "alice@metro.edu"},
            source_url="https://cs.metro.edu/faculty",
            profile_url="https://cs.metro.edu/people/alice",
        )
        assert rec.status == "active"
        assert rec.warnings == []
        assert rec.data["Email"] == "alice@metro.edu"

        removed = FacultyRecord(
            university="Metro University",
            department="Computer Science",
            status="removed",
        )
        assert removed.status == "removed"
        assert removed.data is not rec.data

        with pytest.raises(ValidationError):
            FacultyRecord(university="MIT", department="CS", status="archived")  # type: ignore[arg-type]

        with pytest.raises(ValidationError):
            FacultyRecord(university="MIT", department="CS", extra_key=1)  # type: ignore[call-arg]

    def test_change_event_valid_and_invalid_types(self) -> None:
        for change_type in ("added", "updated", "removed", "reappeared"):
            ev = ChangeEvent(
                run_id="run-1",
                university="Metro University",
                department="Computer Science",
                change_type=change_type,
                record_key="k:1",
                display_name="Prof. Alice Johnson",
                details={"fields": {"Position": {"old": "Lecturer", "new": "Professor"}}},
            )
            assert ev.change_type == change_type
            assert ev.details["fields"]["Position"]["new"] == "Professor"

        with pytest.raises(ValidationError):
            ChangeEvent(
                run_id="run-1",
                university="MIT",
                department="CS",
                change_type="modified",  # type: ignore[arg-type]
                record_key="k:1",
            )

        with pytest.raises(ValidationError):
            ChangeEvent(
                run_id="run-1",
                university="MIT",
                department="CS",
                change_type="added",
                record_key="k:1",
                unknown=True,  # type: ignore[call-arg]
            )

    def test_crawl_outcome_and_supporting_models(self) -> None:
        outcome = CrawlOutcome(university="Metro University", department="Computer Science")
        assert outcome.listing_url == ""
        assert outcome.records == []
        assert outcome.snapshots == []
        assert outcome.skipped is False
        assert outcome.confirmed_empty is False
        assert outcome.warnings == []
        assert outcome.error is None
        assert outcome.pages_crawled == 0
        assert outcome.detail_pages_visited == 0

        with pytest.raises(ValidationError):
            CrawlOutcome(university="MIT", department="CS", extra=1)  # type: ignore[call-arg]

        snap = PageSnapshot(url="https://cs.metro.edu/faculty", content_hash="abc")
        assert snap.subtree_urls == []

        run = RunRecord(id="r1", run_type="run")
        assert run.status == "running"
        assert run.force is False

        prog = ProgressEvent(stage="scrape", done=1, total=3)
        assert prog.stage == "scrape"

        fetch_res = FetchResult(
            url="https://cs.metro.edu/faculty",
            final_url="https://cs.metro.edu/faculty",
            status_code=200,
        )
        assert fetch_res.blocked is False

        hit = SearchResult(title="CS", url="https://cs.metro.edu/faculty")
        assert hit.snippet == ""
        assert "T" in utc_now_iso()
