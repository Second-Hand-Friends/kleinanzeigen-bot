"""
SPDX-FileCopyrightText: © Sebastian Thomschke and contributors
SPDX-License-Identifier: AGPL-3.0-or-later
SPDX-ArtifactOfProjectHomePage: https://github.com/Second-Hand-Friends/kleinanzeigen-bot/
"""
import os
import shutil
import subprocess
from datetime import datetime, timezone


_ERROR = "unable to compute version: set GIT_COMMIT_HASH and GIT_COMMIT_DATE or build from a valid git checkout"


# used in pyproject.toml [tool.pdm.version]
def get_version() -> str:
    """Return the commit date (UTC) and hash, e.g. 2026.12.30.0822+b7353b5. The update checker parses this format."""
    commit_hash = os.environ.get("GIT_COMMIT_HASH", "").strip()
    commit_date = os.environ.get("GIT_COMMIT_DATE", "").strip()
    if commit_hash and commit_date:
        return f"{commit_date}+{commit_hash}"

    git = shutil.which("git")
    if git is None:
        raise RuntimeError(_ERROR)
    try:
        result = subprocess.run(  # noqa: S603 running git is safe here
            [git, "log", "-1", "--format=%ct+%h"],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as ex:
        raise RuntimeError(_ERROR) from ex
    timestamp, commit_hash = result.stdout.strip().split("+")
    return f"{datetime.fromtimestamp(int(timestamp), timezone.utc).strftime('%Y.%m.%d.%H%M')}+{commit_hash}"
