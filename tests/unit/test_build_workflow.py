# SPDX-FileCopyrightText: © Jens Bergmann and contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-ArtifactOfProjectHomePage: https://github.com/Second-Hand-Friends/kleinanzeigen-bot/
"""Protect release artifacts and referenced container manifests in the build workflow."""

from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML

pytestmark = pytest.mark.unit

_WORKFLOW:dict[str, Any] = YAML(typ = "safe").load(
    (Path(__file__).resolve().parents[2] / ".github/workflows/build.yml").read_text(encoding = "utf-8"),
)


def test_release_publication_cannot_delete_referenced_container_manifests() -> None:
    """Publishing a release must not remove untagged children of the container indexes."""
    jobs = _WORKFLOW["jobs"]
    package_writers = {name for name, job in jobs.items() if job.get("permissions", {}).get("packages") == "write"}
    assert package_writers == {"build", "publish-docker-manifest"}
    assert not any(
        step.get("uses", "").startswith("actions/delete-package-versions@")
        for job in jobs.values() for step in job["steps"]
    )
