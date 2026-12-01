"""
Регрессии прав снимков и отличия ошибок CI от провала проверок.
"""

from pathlib import Path

import pytest
from pydantic import ValidationError

from services.test_profile_types import TestProfile
from services.test_runs import failed_run_status, make_snapshot_mount_writable


class TestRunOutcome:
    @pytest.mark.parametrize(
        ("executing", "exit_code", "codes", "expected"),
        [
            (True, 1, [1], "failed"),
            (True, 2, [1, 2], "failed"),
            (True, 1, [], "check_error"),
            (True, 2, [1], "check_error"),
            (False, 1, [1], "ci_error"),
            (True, 143, [1], "ci_error"),
            (True, 127, [1], "ci_error"),
        ],
    )
    def test_run_outcome(
        self, executing: bool, exit_code: int, codes: list[int], expected: str
    ) -> None:
        assert (
            failed_run_status(
                executing=executing,
                exit_code=exit_code,
                failure_exit_codes=codes,
            )
            == expected
        )

    @pytest.mark.parametrize("code", [0, -1, 125, 255])
    def test_profile_rejects_reserved_codes(self, code: int) -> None:
        with pytest.raises(ValidationError):
            TestProfile(failure_exit_codes={"unit": [code]})


class TestSnapshotPermissions:
    def test_keeps_symlink_target(self, tmp_path: Path) -> None:
        snapshot = tmp_path / "snapshot"
        media = snapshot / "mediafiles"
        media.mkdir(parents=True, mode=0o755)
        image = media / "banner.png"
        image.write_bytes(b"image")
        image.chmod(0o644)
        outside = tmp_path / "outside"
        outside.write_bytes(b"private")
        outside.chmod(0o600)
        (media / "link").symlink_to(outside)
        make_snapshot_mount_writable(media, snapshot)
        assert media.stat().st_mode & 0o777 == 0o777
        assert image.stat().st_mode & 0o777 == 0o666
        assert outside.stat().st_mode & 0o777 == 0o600
