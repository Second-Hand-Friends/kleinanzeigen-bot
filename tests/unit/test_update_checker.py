# SPDX-FileCopyrightText: © Jens Bergmann and contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-ArtifactOfProjectHomePage: https://github.com/Second-Hand-Friends/kleinanzeigen-bot/

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

import pytest
import requests

import version

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_mock import MockerFixture

from kleinanzeigen_bot.model import update_check_state as update_check_state_module
from kleinanzeigen_bot.model.config_model import Config
from kleinanzeigen_bot.model.update_check_state import UpdateCheckState
from kleinanzeigen_bot.update_checker import UpdateChecker, parse_version

# the parts of a GitHub release response that the update checker uses
RELEASE:dict[str, Any] = {
    "tag_name": "latest",
    "target_commitish": "206e89fb87cee16f3bbb7e45f78527dc1c69093e",
    "created_at": "2026-12-27T10:23:37Z",
    "prerelease": False,
    "draft": False,
    "body": "What is new",
}


def _freeze_update_state_datetime(monkeypatch:pytest.MonkeyPatch, fixed_now:datetime) -> None:
    """Patch UpdateCheckState to return a deterministic datetime.now/utcnow."""

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz:tzinfo | None = None) -> FixedDateTime:
            base = fixed_now.replace(tzinfo = None) if tz is None else fixed_now.astimezone(tz)
            return cls(base.year, base.month, base.day, base.hour, base.minute, base.second, base.microsecond, tzinfo = base.tzinfo)

        @classmethod
        def utcnow(cls) -> FixedDateTime:
            base = fixed_now.astimezone(UTC).replace(tzinfo = None)
            return cls(base.year, base.month, base.day, base.hour, base.minute, base.second, base.microsecond)

    datetime_module = getattr(update_check_state_module, "dt")
    monkeypatch.setattr(datetime_module, "datetime", FixedDateTime)


@pytest.fixture
def config() -> Config:
    return Config.model_validate({"update_check": {"enabled": True, "channel": "latest", "interval": "7d"}})


@pytest.fixture
def state_file(tmp_path:Path) -> Path:
    return tmp_path / "update_check_state.json"


@pytest.fixture
def checker(config:Config, state_file:Path) -> UpdateChecker:
    return UpdateChecker(config, state_file)


class TestUpdateChecker:
    """Tests for the update checker functionality."""

    def test_get_local_version(self, config:Config, state_file:Path) -> None:
        """Test that the local version is correctly retrieved."""
        checker = UpdateChecker(config, state_file)
        assert checker.get_local_version() is not None

    @pytest.mark.parametrize("channel", ["latest", "preview"])
    @pytest.mark.parametrize(("local_version", "expected"), [
        ("2026.12.27.1023+206e89f", "You are on the latest version: 2026.12.27.1023+206e89f (channel: {channel})"),
        # the commit decides, also if GitHub should ever report another date
        ("2026.12.01.0000+206e89f", "You are on the latest version: 2026.12.01.0000+206e89f (channel: {channel})"),
        ("2026.12.27.1022+5adad81", "A new version is available: 2026.12.27.1023+206e89f (current: 2026.12.27.1022+5adad81, channel: {channel})"),
        ("2026.12.30.0822+b7353b5", "Your version 2026.12.30.0822+b7353b5 is not older than the release in channel '{channel}': 2026.12.27.1023+206e89f."),
        # same minute, other commit: the order is unknown, so do not announce an update
        ("2026.12.27.1023+b7353b5", "Your version 2026.12.27.1023+b7353b5 is not older than the release in channel '{channel}': 2026.12.27.1023+206e89f."),
    ])
    def test_compares_versions_with_a_single_request(
        self, checker:UpdateChecker, mocker:MockerFixture, caplog:pytest.LogCaptureFixture, channel:str, local_version:str, expected:str,
    ) -> None:
        """The release response alone tells whether the local version is current, older or newer (#1462)."""
        checker.config.update_check.channel = cast(Any, channel)
        checker.config.timeouts.multiplier = 1.5
        release = {**RELEASE, "prerelease": channel == "preview"}
        stable = {**RELEASE, "target_commitish": "f" * 40}
        mocker.patch.object(UpdateChecker, "get_local_version", return_value = local_version)
        get_mock = mocker.patch("requests.get", return_value = mocker.Mock(json = lambda: [stable, release] if channel == "preview" else release))

        with caplog.at_level("INFO", logger = "kleinanzeigen_bot.update_checker"):
            checker.check_for_updates()

        assert expected.format(channel = channel) in caplog.text
        assert ("Release notes:\nWhat is new" in caplog.text) == expected.startswith("A new version")
        get_mock.assert_called_once()
        assert get_mock.call_args.kwargs["timeout"] == checker.config.timeouts.effective("update_check")

    def test_reads_the_version_of_the_build(self, monkeypatch:pytest.MonkeyPatch, mocker:MockerFixture) -> None:
        """version.py and the update checker must agree on the version format."""
        monkeypatch.delenv("GIT_COMMIT_HASH", raising = False)
        monkeypatch.delenv("GIT_COMMIT_DATE", raising = False)
        mocker.patch("version.shutil.which", return_value = "git")
        mocker.patch("version.subprocess.run", return_value = mocker.Mock(stdout = "1767601320+0012345\n"))

        assert parse_version(version.get_version()) == (datetime(2026, 1, 5, 8, 22, tzinfo = UTC), "0012345")

    @pytest.mark.parametrize("local_version", [None, "unknown", "2026+b7353b5", "2026.12.30.0822", "2026.12.30.0822+"])
    def test_unreadable_local_version(
        self, config:Config, state_file:Path, mocker:MockerFixture, caplog:pytest.LogCaptureFixture, local_version:str | None,
    ) -> None:
        """Without a commit date and hash there is nothing to compare, so GitHub is not asked."""
        mocker.patch.object(UpdateChecker, "get_local_version", return_value = local_version)
        get_mock = mocker.patch("requests.get")

        with caplog.at_level("WARNING", logger = "kleinanzeigen_bot.update_checker"):
            UpdateChecker(config, state_file).check_for_updates()

        assert "Could not determine local version." in caplog.text
        get_mock.assert_not_called()

    @pytest.mark.parametrize(("channel", "response", "expected"), [
        ("latest", {"prerelease": True}, "Latest release from GitHub is a prerelease, but 'latest' channel expects a stable release."),
        ("latest", {"created_at": "2026-12-27T10:23:37Z"}, "Could not determine the version of the release."),
        ("latest", {"target_commitish": "206e89f"}, "Could not determine the version of the release."),
        ("latest", {"target_commitish": "206e89f", "created_at": "yesterday"}, "Could not determine the version of the release."),
        ("preview", [], "No prerelease found for 'preview' channel."),
        ("preview", [{"prerelease": False}, {"prerelease": True, "draft": True}], "No prerelease found for 'preview' channel."),
        ("unknown", {}, "Unknown update channel: unknown"),
    ])
    def test_unusable_release(
        self, checker:UpdateChecker, mocker:MockerFixture, caplog:pytest.LogCaptureFixture, channel:str, response:Any, expected:str,
    ) -> None:
        """An unusable release is reported and does not stop the bot."""
        checker.config.update_check.channel = cast(Any, channel)
        mocker.patch.object(UpdateChecker, "get_local_version", return_value = "2026.12.30.0822+b7353b5")
        get_mock = mocker.patch("requests.get", return_value = mocker.Mock(json = lambda: response))

        with caplog.at_level("WARNING", logger = "kleinanzeigen_bot.update_checker"):
            checker.check_for_updates()

        assert expected in caplog.text
        assert get_mock.call_count == (0 if channel == "unknown" else 1)

    def test_check_for_updates_disabled(self, config:Config, state_file:Path) -> None:
        """Test that the update checker does not check for updates if disabled."""
        config.update_check.enabled = False
        checker = UpdateChecker(config, state_file)
        with patch("requests.get") as mock_get:
            checker.check_for_updates()
            mock_get.assert_not_called()

    def test_check_for_updates_api_error(self, config:Config, state_file:Path) -> None:
        """Test that the update checker handles API errors gracefully."""
        checker = UpdateChecker(config, state_file)
        with patch("requests.get", side_effect = Exception("API Error")):
            checker.check_for_updates()  # Should not raise exception

    def test_failed_check_respects_interval_and_logs_response(
        self, config:Config, state_file:Path, mocker:MockerFixture, caplog:pytest.LogCaptureFixture,
    ) -> None:
        """A failed check waits for the interval like a successful one, and its log shows why GitHub refused (#1462)."""
        def get(url:str, **_:Any) -> requests.Response:
            response = requests.Response()
            response.url = url
            response.status_code = 429
            response._content = b"slow\ndown"
            response.headers.update({"Retry-After": "60", "X-RateLimit-Remaining": "0", "Server": "github.com"})
            return response

        mocker.patch.object(UpdateChecker, "get_local_version", return_value = "2026.12.30.0822+b7353b5")
        get_mock = mocker.patch("requests.get", side_effect = get)

        with caplog.at_level("WARNING", logger = "kleinanzeigen_bot.update_checker"):
            UpdateChecker(config, state_file).check_for_updates()
        assert "429" in caplog.text
        assert "Retry-After: 60, X-RateLimit-Remaining: 0, body: slow down" in caplog.text
        assert "github.com, " not in caplog.text

        get_mock.reset_mock()
        UpdateChecker(config, state_file).check_for_updates()
        get_mock.assert_not_called()

    def test_check_for_updates_respects_interval_gate(self, config:Config, state_file:Path, caplog:pytest.LogCaptureFixture) -> None:
        """Ensure the interval guard short-circuits update checks without touching the network."""
        caplog.set_level(logging.WARNING)

        with (
            patch.object(UpdateCheckState, "should_check", return_value = False) as should_check_mock,
            patch.object(UpdateCheckState, "update_last_check") as update_last_check_mock,
            patch("requests.get") as mock_get,
        ):
            checker = UpdateChecker(config, state_file)
            checker.check_for_updates()

        should_check_mock.assert_called_once()
        mock_get.assert_not_called()
        update_last_check_mock.assert_not_called()
        assert all("Could not determine local version" not in message for message in caplog.messages)

    def test_update_check_state_empty_file(self, state_file:Path) -> None:
        """Test that loading an empty state file returns a new state."""
        state_file.touch()  # Create empty file
        state = UpdateCheckState.load(state_file)
        assert state.last_check is None

    def test_update_check_state_invalid_data(self, state_file:Path) -> None:
        """Test that loading invalid state data returns a new state."""
        state_file.write_text("invalid json", encoding = "utf-8")
        state = UpdateCheckState.load(state_file)
        assert state.last_check is None

    def test_update_check_state_missing_last_check(self, state_file:Path) -> None:
        """Test that loading state data without last_check returns a new state."""
        state_file.write_text("{}", encoding = "utf-8")
        state = UpdateCheckState.load(state_file)
        assert state.last_check is None

    def test_update_check_state_interval_units(self, monkeypatch:pytest.MonkeyPatch) -> None:
        """Test that different interval units are handled correctly."""
        state = UpdateCheckState()
        fixed_now = datetime(2025, 1, 15, 8, 0, tzinfo = UTC)
        _freeze_update_state_datetime(monkeypatch, fixed_now)
        now = fixed_now

        # Test seconds (should always be too short, fallback to 7d, only 2 days elapsed, so should_check is False)
        state.last_check = now - timedelta(seconds = 30)
        assert state.should_check("60s") is False
        assert state.should_check("20s") is False

        # Test minutes (should always be too short)
        state.last_check = now - timedelta(minutes = 30)
        assert state.should_check("60m") is False
        assert state.should_check("20m") is False

        # Test hours (should always be too short)
        state.last_check = now - timedelta(hours = 2)
        assert state.should_check("4h") is False
        assert state.should_check("1h") is False

        # Test days
        state.last_check = now - timedelta(days = 3)
        assert state.should_check("7d") is False
        assert state.should_check("2d") is True
        state.last_check = now - timedelta(days = 3)
        assert state.should_check("3d") is False
        state.last_check = now - timedelta(days = 3, seconds = 1)
        assert state.should_check("3d") is True

        # Test multi-day intervals (was weeks)
        state.last_check = now - timedelta(days = 14)
        assert state.should_check("14d") is False
        state.last_check = now - timedelta(days = 14, seconds = 1)
        assert state.should_check("14d") is True

        # Test invalid unit (should fallback to 7d, 14 days elapsed, so should_check is True)
        state.last_check = now - timedelta(days = 14)
        assert state.should_check("1x") is True
        # If fallback interval has not elapsed, should_check is False
        state.last_check = now - timedelta(days = 6)
        assert state.should_check("1x") is False
        # Test truly unknown unit (case _)
        state.last_check = now - timedelta(days = 14)
        assert state.should_check("1z") is True
        state.last_check = now - timedelta(days = 6)
        assert state.should_check("1z") is False

    def test_update_check_state_interval_validation(self, monkeypatch:pytest.MonkeyPatch) -> None:
        """Test that interval validation works correctly."""
        state = UpdateCheckState()
        fixed_now = datetime(2025, 1, 1, 12, 0, tzinfo = UTC)

        _freeze_update_state_datetime(monkeypatch, fixed_now)

        now = fixed_now
        state.last_check = now - timedelta(days = 1)

        # Test minimum value (1d)
        assert state.should_check("12h") is False  # Too short, fallback to 7d, only 1 day elapsed
        assert state.should_check("1d") is False  # Minimum allowed
        assert state.should_check("2d") is False  # Valid, but only 1 day elapsed

        # Test maximum value (30d)
        assert state.should_check("31d") is False  # Too long, fallback to 7d, only 1 day elapsed
        assert state.should_check("60d") is False  # Too long, fallback to 7d, only 1 day elapsed
        state.last_check = now - timedelta(days = 30)
        assert state.should_check("30d") is False  # Exactly 30 days, should_check is False
        state.last_check = now - timedelta(days = 30, seconds = 1)
        assert state.should_check("30d") is True  # Should check if just over interval
        state.last_check = now - timedelta(days = 21)
        assert state.should_check("21d") is False  # Exactly 21 days, should_check is False
        state.last_check = now - timedelta(days = 21, seconds = 1)
        assert state.should_check("21d") is True  # Should check if just over interval
        state.last_check = now - timedelta(days = 7)
        assert state.should_check("7d") is False  # 7 days, should_check is False
        state.last_check = now - timedelta(days = 7, seconds = 1)
        assert state.should_check("7d") is True  # Should check if just over interval

        # Test negative values
        state.last_check = now - timedelta(days = 1)
        assert state.should_check("-1d") is False  # Negative value, fallback to 7d, only 1 day elapsed
        state.last_check = now - timedelta(days = 8)
        assert state.should_check("-1d") is True  # Negative value, fallback to 7d, 8 days elapsed
        # Test zero value
        state.last_check = now - timedelta(days = 1)
        assert state.should_check("0d") is False  # Zero value, fallback to 7d, only 1 day elapsed
        state.last_check = now - timedelta(days = 8)
        assert state.should_check("0d") is True  # Zero value, fallback to 7d, 8 days elapsed

        # Test invalid formats
        state.last_check = now - timedelta(days = 1)
        assert state.should_check("invalid") is False  # Invalid format, fallback to 7d, only 1 day elapsed
        state.last_check = now - timedelta(days = 8)
        assert state.should_check("invalid") is True  # Invalid format, fallback to 7d, 8 days elapsed
        state.last_check = now - timedelta(days = 1)
        assert state.should_check("1") is False  # Missing unit, fallback to 7d, only 1 day elapsed
        state.last_check = now - timedelta(days = 8)
        assert state.should_check("1") is True  # Missing unit, fallback to 7d, 8 days elapsed
        state.last_check = now - timedelta(days = 1)
        assert state.should_check("d") is False  # Missing value, fallback to 7d, only 1 day elapsed
        state.last_check = now - timedelta(days = 8)
        assert state.should_check("d") is True  # Missing value, fallback to 7d, 8 days elapsed

        # Test unit conversions (all sub-day intervals are too short)
        state.last_check = now - timedelta(days = 1)
        assert state.should_check("24h") is False  # 1 day in hours, fallback to 7d, only 1 day elapsed
        state.last_check = now - timedelta(days = 8)
        assert state.should_check("24h") is True  # 1 day in hours, fallback to 7d, 8 days elapsed
        state.last_check = now - timedelta(days = 1)
        assert state.should_check("1440m") is False  # 1 day in minutes, fallback to 7d, only 1 day elapsed
        state.last_check = now - timedelta(days = 8)
        assert state.should_check("1440m") is True  # 1 day in minutes, fallback to 7d, 8 days elapsed
        state.last_check = now - timedelta(days = 1)
        assert state.should_check("86400s") is False  # 1 day in seconds, fallback to 7d, only 1 day elapsed
        state.last_check = now - timedelta(days = 8)
        assert state.should_check("86400s") is True  # 1 day in seconds, fallback to 7d, 8 days elapsed

    def test_update_check_state_invalid_date(self, state_file:Path) -> None:
        """Test that loading a state file with an invalid date string for last_check returns a new state (triggers ValueError)."""
        state_file.write_text(json.dumps({"last_check": "not-a-date"}), encoding = "utf-8")
        state = UpdateCheckState.load(state_file)
        assert state.last_check is None

    def test_update_check_state_version_tracking(self, state_file:Path) -> None:
        """Test that version tracking works correctly."""
        # Create a state with version 0 (old format)
        state_file.write_text(json.dumps({"last_check": datetime.now(UTC).isoformat()}), encoding = "utf-8")

        # Load the state - should migrate to version 1
        state = UpdateCheckState.load(state_file)
        assert state.version == 1

        # Save the state
        state.save(state_file)

        # Load again - should keep version 1
        state = UpdateCheckState.load(state_file)
        assert state.version == 1

    def test_update_check_state_migration(self, state_file:Path) -> None:
        """Test that state migration works correctly."""
        # Create a state with version 0 (old format)
        old_time = datetime.now(UTC)
        state_file.write_text(json.dumps({"last_check": old_time.isoformat()}), encoding = "utf-8")

        # Load the state - should migrate to version 1
        state = UpdateCheckState.load(state_file)
        assert state.version == 1
        assert state.last_check == old_time

        # Save the state
        state.save(state_file)

        # Verify the saved file has the new version
        with open(state_file, encoding = "utf-8") as f:
            data = json.load(f)
            assert data["version"] == 1
            assert data["last_check"] == old_time.isoformat()

    def test_update_check_state_save_errors(self, state_file:Path, mocker:MockerFixture) -> None:
        """Test that save errors are handled gracefully."""
        state = UpdateCheckState()
        state.last_check = datetime.now(UTC)

        # Test permission error
        mocker.patch("kleinanzeigen_bot.utils.dicts.save_dict", side_effect = PermissionError)
        state.save(state_file)  # Should not raise

        # Test other errors
        mocker.patch("kleinanzeigen_bot.utils.dicts.save_dict", side_effect = Exception("Test error"))
        state.save(state_file)  # Should not raise

    def test_update_check_state_timezone_handling(self, state_file:Path) -> None:
        """Test that timezone handling works correctly."""
        # Test loading timestamp without timezone (should assume UTC)
        state_file.write_text(json.dumps({"version": 1, "last_check": "2024-03-20T12:00:00"}), encoding = "utf-8")
        state = UpdateCheckState.load(state_file)
        assert state.last_check is not None
        assert state.last_check.tzinfo == UTC
        assert state.last_check.hour == 12

        # Test loading timestamp with different timezone (should convert to UTC)
        state_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "last_check": "2024-03-20T12:00:00+02:00",  # 2 hours ahead of UTC
                }
            ),
            encoding = "utf-8",
        )
        state = UpdateCheckState.load(state_file)
        assert state.last_check is not None
        assert state.last_check.tzinfo == UTC
        assert state.last_check.hour == 10  # Converted to UTC

        # Test saving timestamp (should always be in UTC)
        state = UpdateCheckState()
        state.last_check = datetime(2024, 3, 20, 12, 0, tzinfo = timezone(timedelta(hours = 2)))
        state.save(state_file)
        with open(state_file, encoding = "utf-8") as f:
            data = json.load(f)
            assert data["last_check"] == "2024-03-20T10:00:00+00:00"  # Converted to UTC

    def test_update_check_state_missing_file(self, state_file:Path) -> None:
        """Test that loading a missing state file returns a new state and should_check returns True."""
        # Ensure the file doesn't exist
        if state_file.exists():
            state_file.unlink()

        # Load state from non-existent file
        state = UpdateCheckState.load(state_file)
        assert state.last_check is None
        assert state.version == 1

        # Verify should_check returns True for any interval
        assert state.should_check("7d") is True
        assert state.should_check("1d") is True
        assert state.should_check("4w") is True

        # No longer check _time_since_last_check (method removed)

    def test_should_check_fallback_to_default_interval(self, caplog:pytest.LogCaptureFixture) -> None:
        """Test that should_check falls back to default interval and logs a warning for invalid/too short/too long/zero intervals and unsupported units."""
        state = UpdateCheckState()
        now = datetime.now(UTC)
        state.last_check = now - timedelta(days = 2)

        # Invalid format (unsupported unit)
        caplog.clear()
        assert state.should_check("notaninterval", channel = "latest") is False  # 2 days since last check, default 7d
        assert any("Invalid interval format or unsupported unit" in r.getMessage() for r in caplog.records)
        assert any("Falling back to default interval: 7d" in r.getMessage() for r in caplog.records)

        caplog.clear()
        assert state.should_check("notaninterval", channel = "preview") is True  # 2 days since last check, default 1d
        assert any("Invalid interval format or unsupported unit" in r.getMessage() for r in caplog.records)
        assert any("Falling back to default interval: 1d" in r.getMessage() for r in caplog.records)

        # Explicit zero interval
        for zero in ["0d", "0h", "0m", "0s", "0"]:
            caplog.clear()
            assert state.should_check(zero, channel = "latest") is False
            assert any("Interval is zero" in r.getMessage() for r in caplog.records)
            assert any("Falling back to default interval: 7d" in r.getMessage() for r in caplog.records)

            caplog.clear()
            assert state.should_check(zero, channel = "preview") is True
            assert any("Interval is zero" in r.getMessage() for r in caplog.records)
            assert any("Falling back to default interval: 1d" in r.getMessage() for r in caplog.records)

        # Too short
        caplog.clear()
        assert state.should_check("12h", channel = "latest") is False  # 2 days since last check, default 7d
        assert any("Interval too short" in r.getMessage() for r in caplog.records)
        assert any("Falling back to default interval: 7d" in r.getMessage() for r in caplog.records)

        caplog.clear()
        assert state.should_check("12h", channel = "preview") is True  # 2 days since last check, default 1d
        assert any("Interval too short" in r.getMessage() for r in caplog.records)
        assert any("Falling back to default interval: 1d" in r.getMessage() for r in caplog.records)

        # Too long
        caplog.clear()
        assert state.should_check("60d", channel = "latest") is False  # 2 days since last check, default 7d
        assert any("Interval too long" in r.getMessage() for r in caplog.records)
        assert any("Falling back to default interval: 7d" in r.getMessage() for r in caplog.records)

        caplog.clear()
        assert state.should_check("60d", channel = "preview") is True  # 2 days since last check, default 1d
        assert any("Interval too long" in r.getMessage() for r in caplog.records)
        assert any("Falling back to default interval: 1d" in r.getMessage() for r in caplog.records)

        # Valid interval, no fallback
        caplog.clear()
        assert state.should_check("7d", channel = "latest") is False
        assert not any("Falling back to default interval" in r.getMessage() for r in caplog.records)
        caplog.clear()
        assert state.should_check("1d", channel = "preview") is True
        assert not any("Falling back to default interval" in r.getMessage() for r in caplog.records)
