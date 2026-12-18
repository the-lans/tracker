from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from services.gitlab_test_contract import GitlabChecks, RemoteJob, jobs_result, selected_report
from services.test_identity import check_identity, snapshot_identity


class TestJobResults:
    @pytest.mark.parametrize(
        ("statuses", "expected"),
        [
            (["success", "success"], "passed"),
            (["failed", "success"], "failed"),
            (["running", "success"], None),
            (["pending", "created"], None),
            (["skipped", "success"], "check_error"),
            (["canceled", "success"], "cancelled"),
        ],
    )
    def test_job_results(self, statuses: Any, expected: Any) -> None:
        jobs = [
            RemoteJob(id=i, name=name, status=status)
            for i, (name, status) in enumerate(zip(["unit", "lint"], statuses, strict=True))
        ]
        assert jobs_result(jobs, ["unit", "lint"]) == expected

    def test_missing_jobs_are_not_success(
        self,
    ) -> None:
        assert jobs_result([], ["unit"]) == "check_error"
        assert jobs_result([], []) == "check_error"

    def test_infrastructure_failure(
        self,
    ) -> None:
        assert (
            jobs_result(
                [
                    RemoteJob(
                        id=1, name="unit", status="failed", failure_reason="runner_system_failure"
                    )
                ],
                ["unit"],
            )
            == "ci_error"
        )


class TestJobMapping:
    def test_mapping_allows_combined_unit_and_lint_job(
        self,
    ) -> None:
        assert GitlabChecks(unit=["same"], lint=["same"]).names("unit_lint") == ["same"]

    def test_mapping_rejects_duplicates_inside_group(
        self,
    ) -> None:
        with pytest.raises(ValidationError):
            GitlabChecks(unit=["same", "same"])


class TestIdentity:
    def test_snapshot_tracks_content_and_mode(self, tmp_path: Path) -> None:
        source = tmp_path / "test.py"
        source.write_text("first")
        first = snapshot_identity(tmp_path)
        source.write_text("second")
        assert snapshot_identity(tmp_path) != first
        second = snapshot_identity(tmp_path)
        source.chmod(0o755)
        assert snapshot_identity(tmp_path) != second

    def test_identity_ignores_dictionary_order(
        self,
    ) -> None:
        assert check_identity({"a": 1, "b": 2}) == check_identity({"b": 2, "a": 1})
        assert check_identity("unit") != check_identity("integration")


class TestReports:
    def test_junit_summary_never_counts_other_jobs(
        self,
    ) -> None:
        jobs = [RemoteJob(id=1, name="unit", status="success")]
        summary = {
            "test_suites": [
                {"name": "unit", "build_ids": [1], "total_count": 5, "success_count": 5},
                {"name": "integration", "build_ids": [2], "total_count": 50, "success_count": 50},
                {"name": "mixed", "build_ids": [1, 2], "total_count": 10, "success_count": 10},
            ]
        }
        result = selected_report(summary, jobs)
        assert result is not None and result["success_count"] == 5

    def test_junit_details_are_associated_through_summary(
        self,
    ) -> None:
        summary = {"test_suites": [{"name": "chosen", "build_ids": [1], "failed_count": 1}]}
        details = {
            "test_suites": [
                {
                    "name": "chosen",
                    "test_cases": [
                        {"name": "broken", "status": "failed", "system_output": "assert"}
                    ],
                },
                {"name": "other", "test_cases": [{"name": "not ours", "status": "failed"}]},
            ]
        }
        result = selected_report(summary, [RemoteJob(id=1, name="unit", status="failed")], details)
        assert result is not None
        assert [case["name"] for case in result["failures"]] == ["broken"]
