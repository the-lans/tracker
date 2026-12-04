"""Файлы шаблонов не выходят за корень рабочей директории."""

from pathlib import Path

import pytest

from services.errors import ValidationError
from services.workspace_templates import write_template_files


class TestWorkspaceTemplates:
    def test_parent_symlink_cannot_write_outside_workspace(self, *, tmp_path: Path) -> None:
        workspace, outside = tmp_path / "workspace", tmp_path / "outside"
        workspace.mkdir()
        outside.mkdir()
        (workspace / "linked").symlink_to(outside, target_is_directory=True)
        with pytest.raises(ValidationError):
            write_template_files(workspace, {"linked/access_task.txt": "test-only-placeholder"})
        assert not (outside / "access_task.txt").exists()

    def test_existing_files_win_and_nested_json_is_written(self, *, tmp_path: Path) -> None:
        (tmp_path / "access_task.txt").write_text("первый шаблон")
        written = write_template_files(
            tmp_path,
            {
                "access_task.txt": "второй шаблон",
                ".claude/settings.json": {"example": True},
            },
        )
        assert (tmp_path / "access_task.txt").read_text() == "первый шаблон"
        assert written == [".claude/settings.json"]
        assert '"example": true' in (tmp_path / ".claude/settings.json").read_text()
