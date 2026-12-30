# SPDX-FileCopyrightText: © Jens Bergmann and contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-ArtifactOfProjectHomePage: https://github.com/Second-Hand-Friends/kleinanzeigen-bot/
import importlib
from unittest.mock import MagicMock, patch

import pytest

import version

_ERROR = "set GIT_COMMIT_HASH and GIT_COMMIT_DATE or build from a valid git checkout"
_GIT_COMMAND = ["/usr/bin/git", "log", "-1", "--format=%ct+%h"]


class TestVersion:
    @pytest.fixture(autouse = True)
    def _no_build_metadata(self, monkeypatch:pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("GIT_COMMIT_HASH", raising = False)
        monkeypatch.delenv("GIT_COMMIT_DATE", raising = False)

    def test_get_version_prefers_build_metadata(self, monkeypatch:pytest.MonkeyPatch) -> None:
        """Use explicit build metadata when present."""
        monkeypatch.setenv("GIT_COMMIT_HASH", "abc1234")
        monkeypatch.setenv("GIT_COMMIT_DATE", "2026.12.30.0822")

        with patch("version.shutil.which") as which_mock, patch("version.subprocess.run") as run_mock:
            assert version.get_version() == "2026.12.30.0822+abc1234"

        which_mock.assert_not_called()
        run_mock.assert_not_called()

    @pytest.mark.parametrize("incomplete", [{}, {"GIT_COMMIT_HASH": "abc1234"}, {"GIT_COMMIT_DATE": "2026.12.30.0822"}])
    def test_get_version_falls_back_to_git(self, monkeypatch:pytest.MonkeyPatch, incomplete:dict[str, str]) -> None:
        """Take the commit date (UTC) and hash from git when the build metadata is missing or incomplete."""
        for name, value in incomplete.items():
            monkeypatch.setenv(name, value)
        result = MagicMock(stdout = "1767601320+deadbee\n")

        with patch("version.shutil.which", return_value = "/usr/bin/git") as which_mock, patch("version.subprocess.run", return_value = result) as run_mock:
            assert version.get_version() == "2026.01.05.0822+deadbee"

        which_mock.assert_called_once_with("git")
        run_mock.assert_called_once_with(_GIT_COMMAND, check = True, capture_output = True, text = True)

    def test_get_version_raises_when_git_is_missing(self) -> None:
        """Fail clearly when no build metadata and no git executable are available."""
        with patch("version.shutil.which", return_value = None), pytest.raises(RuntimeError, match = _ERROR):
            version.get_version()

    def test_get_version_raises_when_git_head_is_unavailable(self) -> None:
        """Fail clearly when git exists but repository metadata is unavailable."""
        called_process_error = getattr(importlib.import_module("subprocess"), "CalledProcessError")

        with patch("version.shutil.which", return_value = "/usr/bin/git"), patch(
            "version.subprocess.run",
            side_effect = called_process_error(128, _GIT_COMMAND),
        ), pytest.raises(RuntimeError, match = _ERROR):
            version.get_version()
