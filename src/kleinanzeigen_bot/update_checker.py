# SPDX-FileCopyrightText: © Jens Bergmann and contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-ArtifactOfProjectHomePage: https://github.com/Second-Hand-Friends/kleinanzeigen-bot/

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import requests

if TYPE_CHECKING:
    from pathlib import Path

    from kleinanzeigen_bot.model.config_model import Config

try:
    from kleinanzeigen_bot._version import __version__
except ImportError:
    __version__ = "unknown"

from kleinanzeigen_bot.model.update_check_state import UpdateCheckState

logger = logging.getLogger(__name__)

_VERSION_DATE_FORMAT = "%Y.%m.%d.%H%M"


def _describe_error(ex:Exception) -> str:
    """Return the error text, for HTTP errors with the rate limit headers and the start of the response body."""
    if not isinstance(ex, requests.HTTPError) or ex.response is None:
        return str(ex)
    details = [f"{name}: {value}" for name, value in ex.response.headers.items() if name.lower().startswith(("retry-after", "x-ratelimit-"))]
    details.append(f"body: {' '.join(ex.response.text.split())[:200]}")
    return f"{ex} ({', '.join(details)})"


def parse_version(version:str) -> tuple[datetime, str] | None:
    """Split a version created by version.py, e.g. 2026.12.30.0822+b7353b5, into commit date and hash."""
    date, _, commit = version.partition("+")
    try:
        return (datetime.strptime(date, _VERSION_DATE_FORMAT).replace(tzinfo = UTC), commit) if commit else None
    except ValueError:
        return None


class UpdateChecker:
    """Checks for updates to the bot."""

    def __init__(self, config:Config, state_file:Path) -> None:
        """Initialize the update checker.

        Args:
            config: The bot configuration.
            state_file: Path to the update-check state JSON file.
        """
        self.config = config
        self.state_file = state_file
        self.state = UpdateCheckState.load(self.state_file)

    def get_local_version(self) -> str | None:
        """Get the local version of the bot.

        Returns:
            The local version string, or None if it cannot be determined.
        """
        return __version__

    def _request_timeout(self) -> float:
        """Return the effective timeout for HTTP calls."""
        return self.config.timeouts.effective("update_check")

    def _get_release(self) -> dict[str, Any] | None:
        """Fetch the applicable release from GitHub.

        Returns:
            The release, or None on any failure (unknown channel, network error, no matching release).
        """
        # --- Fetch release info from GitHub using correct endpoint per channel ---
        try:
            if self.config.update_check.channel == "latest":
                # Use /releases/latest endpoint for stable releases
                response = requests.get("https://api.github.com/repos/Second-Hand-Friends/kleinanzeigen-bot/releases/latest", timeout = self._request_timeout())
                response.raise_for_status()
                release:dict[str, Any] = response.json()
                # Defensive: ensure it's not a prerelease
                if release.get("prerelease", False):
                    logger.warning("Latest release from GitHub is a prerelease, but 'latest' channel expects a stable release.")
                    return None
            elif self.config.update_check.channel == "preview":
                # Use /releases endpoint and select the most recent prerelease
                response = requests.get("https://api.github.com/repos/Second-Hand-Friends/kleinanzeigen-bot/releases", timeout = self._request_timeout())
                response.raise_for_status()
                releases = response.json()
                # Find the most recent prerelease
                release = next((r for r in releases if r.get("prerelease", False) and not r.get("draft", False)), {})
                if not release:
                    logger.warning("No prerelease found for 'preview' channel.")
                    return None
            else:
                logger.warning("Unknown update channel: %s", self.config.update_check.channel)
                return None
        except Exception as e:
            logger.warning("Could not get releases: %s", _describe_error(e))
            return None

        return release

    def check_for_updates(self, *, skip_interval_check:bool = False) -> None:
        """Check for updates to the bot.

        Args:
            skip_interval_check: If True, bypass the interval check and force an update check.
        """
        if not self.config.update_check.enabled:
            return

        # Check if we should perform an update check based on the interval
        if not skip_interval_check and not self.state.should_check(self.config.update_check.interval, self.config.update_check.channel):
            return

        local_version = self.get_local_version()
        local = parse_version(local_version or "")
        if not local:
            logger.warning("Could not determine local version.")
            return
        local_date, local_commit = local

        # Save the time before the request, so that the interval also applies after a failed check
        self.state.update_last_check()
        self.state.save(self.state_file)

        release = self._get_release()
        if release is None:
            return

        # The release response holds everything needed: the commit and, as created_at, the commit date.
        # Do not query the commits endpoint, GitHub throttles it (#1462).
        try:
            release_commit = str(release["target_commitish"])
            release_date = datetime.fromisoformat(release["created_at"]).replace(second = 0)
        except (KeyError, TypeError, ValueError):
            logger.warning("Could not determine the version of the release.")
            return
        release_version = f"{release_date.strftime(_VERSION_DATE_FORMAT)}+{release_commit[:7]}"
        channel = self.config.update_check.channel

        if release_commit.startswith(local_commit):
            logger.info("You are on the latest version: %s (channel: %s)", local_version, channel)
        elif local_date < release_date:
            logger.warning("A new version is available: %s (current: %s, channel: %s)", release_version, local_version, channel)
            if release.get("body"):
                logger.info("Release notes:\n%s", release["body"])
        else:
            logger.info(
                "Your version %s is not older than the release in channel '%s': %s. You may be ahead or on a different branch.",
                local_version,
                channel,
                release_version,
            )
