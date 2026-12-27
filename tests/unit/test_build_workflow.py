# SPDX-FileCopyrightText: © Jens Bergmann and contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-ArtifactOfProjectHomePage: https://github.com/Second-Hand-Friends/kleinanzeigen-bot/
"""Protect release artifacts and referenced container manifests in the build workflow."""

import itertools
import shutil
import subprocess  # noqa: S404
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML

pytestmark = pytest.mark.unit

_WORKFLOW:dict[str, Any] = YAML(typ = "safe").load(
    (Path(__file__).resolve().parents[2] / ".github/workflows/build.yml").read_text(encoding = "utf-8"),
)


def _build_matrix() -> list[dict[str, Any]]:
    """Return all build jobs of a run without exclusions, i.e. of any event except pull_request."""
    matrix = _WORKFLOW["jobs"]["build"]["strategy"]["matrix"]
    keys = ("os", "PYTHON_VERSION", "PUBLISH_RELEASE")
    return [*(dict(zip(keys, values, strict = True)) for values in itertools.product(*(matrix[key] for key in keys))), *matrix["include"]]


def test_release_publication_cannot_delete_referenced_container_manifests() -> None:
    """Publishing a release must not remove untagged children of the container indexes."""
    jobs = _WORKFLOW["jobs"]
    package_writers = {name for name, job in jobs.items() if job.get("permissions", {}).get("packages") == "write"}
    assert package_writers == {"build", "publish-docker-manifest"}
    assert not any(
        step.get("uses", "").startswith("actions/delete-package-versions@")
        for job in jobs.values() for step in job["steps"]
    )


def test_linux_amd64_release_uses_a_fixed_runner_and_checks_the_cpu_baseline() -> None:
    """Pin published Linux x64 binaries, while retaining latest-runner coverage on Python 3.15."""
    build = _WORKFLOW["jobs"]["build"]
    matrix = _build_matrix()
    linux_amd64_releases = [entry for entry in matrix if entry["os"].startswith("ubuntu") and not entry["os"].endswith("-arm")
                            and entry["PUBLISH_RELEASE"]]
    assert linux_amd64_releases == [{"os": "ubuntu-24.04", "PYTHON_VERSION": "3.12", "PUBLISH_RELEASE": True}]
    assert {"os": "ubuntu-latest", "PYTHON_VERSION": "3.15", "PUBLISH_RELEASE": False} in matrix
    baseline_check = next(step for step in build["steps"] if "qemu-x86_64" in step.get("run", ""))
    assert baseline_check["if"] == "matrix.os == 'ubuntu-24.04' && matrix.PUBLISH_RELEASE"
    assert 'qemu-x86_64 -cpu Nehalem "$(pdm info --python)" -m kleinanzeigen_bot version' in baseline_check["run"]


def test_release_artifact_collection_matches_the_publishing_matrix(tmp_path:Path) -> None:
    """Execute the release rename commands with the artifacts produced by the publishing jobs."""
    jobs = _WORKFLOW["jobs"]
    for entry in _build_matrix():
        if entry["PUBLISH_RELEASE"]:
            folder = tmp_path / f"artifacts-{entry['os']}"
            folder.mkdir()
            filenames = ["kleinanzeigen-bot.exe", "kleinanzeigen-bot-uncompressed.exe"] if entry["os"].startswith("windows") else ["kleinanzeigen-bot"]
            for filename in filenames:
                (folder / filename).write_text(entry["os"], encoding = "utf-8")
    rename = next(step["run"] for step in jobs["publish-release"]["steps"] if step.get("name") == "Rename build artifacts")
    bash = shutil.which("bash")
    assert bash is not None
    subprocess.run([bash, "-e", "-c", rename], cwd = tmp_path, check = True)  # noqa: S603
    assert {path.name: path.read_text(encoding = "utf-8") for path in tmp_path.iterdir() if path.is_file()} == {
        "kleinanzeigen-bot-darwin-amd64": "macos-15-intel",
        "kleinanzeigen-bot-darwin-arm64": "macos-latest",
        "kleinanzeigen-bot-linux-amd64": "ubuntu-24.04",
        "kleinanzeigen-bot-linux-arm64": "ubuntu-24.04-arm",
        "kleinanzeigen-bot-windows-amd64.exe": "windows-latest",
        "kleinanzeigen-bot-windows-amd64-uncompressed.exe": "windows-latest",
    }


def test_only_pull_requests_skip_the_slow_macos_intel_job() -> None:
    """The Intel binary is still released, so only pull requests may skip its build."""
    matrix = _WORKFLOW["jobs"]["build"]["strategy"]["matrix"]
    assert matrix["os"] == ["macos-15-intel", "macos-latest"]
    assert matrix["exclude"] == [{"os": "${{ github.event_name == 'pull_request' && 'macos-15-intel' || 'none' }}"}]


def test_dependency_auto_merge_triggers_the_main_build() -> None:
    """Pushes made with GITHUB_TOKEN start no workflows, so the merge must use the GitHub App token."""
    steps = _WORKFLOW["jobs"]["pdm-pr-auto-merge"]["steps"]
    token_step = next(step for step in steps if step.get("uses", "").startswith("actions/create-github-app-token@"))
    merge_step = next(step for step in steps if "gh pr merge" in step.get("run", ""))
    assert merge_step["env"]["GITHUB_TOKEN"] == f"${{{{ steps.{token_step['id']}.outputs.token }}}}"
