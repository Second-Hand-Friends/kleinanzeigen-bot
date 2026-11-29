# SPDX-FileCopyrightText: © Jens Bergmann and contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-ArtifactOfProjectHomePage: https://github.com/Second-Hand-Friends/kleinanzeigen-bot/
"""Tests for publishing persistence functionality."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kleinanzeigen_bot import (
    ad_loading as _ad_loading,
)
from kleinanzeigen_bot import (
    local_path_renaming as _local_path_renaming,
)
from kleinanzeigen_bot import publishing_persistence
from kleinanzeigen_bot.app import KleinanzeigenBot
from kleinanzeigen_bot.local_path_renaming import ImageRenameResult, LocalPathRenameResult, RenameStatus
from kleinanzeigen_bot.model.ad_model import Ad, AdPartial, AdUpdateStrategy
from kleinanzeigen_bot.model.config_model import Config
from kleinanzeigen_bot.publishing_workflow import PostPublishPersistenceError


def _make_rename_result(*, renamed:bool = False, blocked:bool = False, id_mismatch:bool = True) -> LocalPathRenameResult:
    """Build a LocalPathRenameResult for _log_local_path_rename_result tests."""
    return LocalPathRenameResult(
        ad_file = Path("test_123.yaml"),
        file_status = (
            RenameStatus.TARGET_EXISTS if blocked else
            RenameStatus.RENAMED if renamed else
            RenameStatus.SAME
        ),
        folder_status = (
            RenameStatus.TARGET_EXISTS if blocked else
            RenameStatus.RENAMED if renamed else
            RenameStatus.SAME
        ),
        renamed_image_count = 0,
        blocked_image_count = 0,
        path_old_id = 1,
        yaml_old_id = 3 if id_mismatch else 1,
    )


def _make_image_rename_result() -> ImageRenameResult:
    """Build an ImageRenameResult with no renamed paths."""
    return ImageRenameResult(
        renamed_count = 0,
        blocked_count = 0,
        updated_images = None,
        renamed_paths = [],
    )


def _make_image_rename_result_with_updates() -> ImageRenameResult:
    """Build an ImageRenameResult with updated_images set."""
    return ImageRenameResult(
        renamed_count = 0,
        blocked_count = 0,
        updated_images = ["new_image.jpg"],
        renamed_paths = [],
    )


def _make_image_rename_result_with_rollback() -> ImageRenameResult:
    """Build an ImageRenameResult with renamed_paths for rollback testing."""
    return ImageRenameResult(
        renamed_count = 1,
        blocked_count = 0,
        updated_images = None,
        renamed_paths = [(Path("old.jpg"), Path("new.jpg"))],
    )


def _make_config() -> Config:
    """Minimal config with TEMPLATE_MATCH enabled for local path renaming."""
    return Config.model_validate({
        "active": True,
        "download": {
            "ad_file_name_template": "{id}_{title}",
            "folder_name_template": "{id}",
        },
        "publishing": {
            "local_path_renaming": {
                "mode": "TEMPLATE_MATCH",
            },
        },
    })


def _make_min_ad() -> Ad:
    return Ad.model_validate({
        "title": "Test Ad Title",
        "description": "Test description for the ad listing.",
        "type": "OFFER",
        "price_type": "FIXED",
        "price": 10,
        "sell_directly": False,
        "shipping_type": "NOT_APPLICABLE",
        "category": "160",
        "special_attributes": {},
        "images": [],
        "active": True,
        "republication_interval": 7,
        "contact": {
            "name": "Test User",
            "zipcode": "12345",
            "location": "Test City",
        },
    })


class TestLogLocalPathRenameResult:
    """Tests for the _log_local_path_rename_result helper."""

    @pytest.mark.parametrize(("renamed", "blocked", "id_mismatch", "mode", "expect_info", "expect_warning"), [
        pytest.param(  # noqa: ERA001
            True, False, True, "TEMPLATE_MATCH", True, False,
            id = "renamed-logs-info",
        ),
        pytest.param(  # noqa: ERA001
            False, True, True, "TEMPLATE_MATCH", False, True,
            id = "blocked-logs-warning",
        ),
        pytest.param(  # noqa: ERA001
            False, False, True, "OFF", False, False,
            id = "neither-off-mode-skips",
        ),
        pytest.param(  # noqa: ERA001
            False, False, True, "TEMPLATE_MATCH", True, False,
            id = "neither-template-match-logs-info",
        ),
    ])
    def test_covers_all_branches(  # noqa: PLR0913
        self, renamed:bool, blocked:bool, id_mismatch:bool, mode:str, expect_info:bool, expect_warning:bool,
    ) -> None:
        result = _make_rename_result(renamed = renamed, blocked = blocked, id_mismatch = id_mismatch)
        with (
            patch.object(publishing_persistence.LOG, "info") as mock_info,
            patch.object(publishing_persistence.LOG, "warning") as mock_warning,
        ):
            publishing_persistence._log_local_path_rename_result(result, ad_id = 2, local_path_renaming_mode = mode)

        assert mock_info.called == expect_info
        assert mock_warning.called == expect_warning


class TestPersistPublishedAdTimestamps:
    """Tests for timestamp persistence in persist_published_ad."""

    @staticmethod
    def _make_ad_cfg_orig(*, created_on:str | None = None) -> dict[str, Any]:
        """Minimal ad_cfg_orig with required fields for AdPartial validation."""
        ad_cfg_orig:dict[str, Any] = {
            "title": "Test Ad Title",
            "description": "Test description for the ad listing.",
            "type": "OFFER",
            "category": "160",
        }
        if created_on is not None:
            ad_cfg_orig["created_on"] = created_on
        return ad_cfg_orig

    def test_first_publish_sets_created_on_when_ad_already_has_id(self) -> None:
        """First publish sets created_on based on old_ad_id, not current ad_cfg.id."""
        ad = _make_min_ad()
        ad.id = 12345
        ad_cfg_orig = self._make_ad_cfg_orig()
        cfg = _make_config()
        published_at = datetime(2026, 7, 4, 12, 34, 56, tzinfo = UTC)

        with (
            patch("kleinanzeigen_bot.local_path_renaming.rename_referenced_local_image_files_after_id_change",
                  return_value = _make_image_rename_result()),
            patch("kleinanzeigen_bot.local_path_renaming.rename_local_ad_file_and_folder_after_id_change",
                  return_value = _local_path_renaming.LocalPathRenameResult(
                      ad_file = Path("test.yaml"),
                      file_status = RenameStatus.SAME,
                      folder_status = RenameStatus.SAME,
                  )),
            patch("kleinanzeigen_bot.utils.dicts.save_dict"),
            patch("kleinanzeigen_bot.utils.misc.now", return_value = published_at),
        ):
            publishing_persistence.persist_published_ad(
                ad_file = "test.yaml",
                ad_cfg = ad,
                ad_cfg_orig = ad_cfg_orig,
                old_ad_id = None,
                ad_id = 12345,
                mode = AdUpdateStrategy.REPLACE,
                config = cfg,
            )

        assert ad_cfg_orig["created_on"] == "2026-07-04T12:34:56+00:00"
        assert ad_cfg_orig["updated_on"] == "2026-07-04T12:34:56+00:00"

    def test_update_preserves_existing_created_on(self) -> None:
        """Updating an existing ad keeps the original created_on value."""
        ad = _make_min_ad()
        ad.id = 12345
        ad.created_on = datetime(2024, 1, 2, 3, 4, 5, tzinfo = UTC)
        ad_cfg_orig = self._make_ad_cfg_orig(created_on = "2024-01-02T03:04:05")
        cfg = _make_config()
        updated_at = datetime(2026, 7, 4, 12, 34, 56, tzinfo = UTC)

        with (
            patch("kleinanzeigen_bot.local_path_renaming.rename_referenced_local_image_files_after_id_change",
                  return_value = _make_image_rename_result()),
            patch("kleinanzeigen_bot.local_path_renaming.rename_local_ad_file_and_folder_after_id_change",
                  return_value = _local_path_renaming.LocalPathRenameResult(
                      ad_file = Path("test.yaml"),
                      file_status = RenameStatus.SAME,
                      folder_status = RenameStatus.SAME,
                  )),
            patch("kleinanzeigen_bot.utils.dicts.save_dict"),
            patch("kleinanzeigen_bot.utils.misc.now", return_value = updated_at),
        ):
            publishing_persistence.persist_published_ad(
                ad_file = "test.yaml",
                ad_cfg = ad,
                ad_cfg_orig = ad_cfg_orig,
                old_ad_id = 12345,
                ad_id = 12345,
                mode = AdUpdateStrategy.MODIFY,
                config = cfg,
            )

        assert ad_cfg_orig["created_on"] == "2024-01-02T03:04:05"
        assert ad_cfg_orig["updated_on"] == "2026-07-04T12:34:56+00:00"


class TestPersistPublishedAdPriceReductionCount:
    """Tests for price_reduction_count persistence in persist_published_ad."""

    @staticmethod
    def _make_ad_cfg_orig() -> dict[str, Any]:
        """Minimal ad_cfg_orig with required fields for AdPartial validation."""
        return {
            "title": "Test Ad Title",
            "description": "Test description for the ad listing.",
            "type": "OFFER",
            "category": "160",
        }

    def test_persists_when_positive(self) -> None:
        """When price_reduction_count > 0, it is written to ad_cfg_orig."""
        ad = _make_min_ad()
        ad.price_reduction_count = 3
        ad_cfg_orig = self._make_ad_cfg_orig()
        cfg = _make_config()

        with (
            patch("kleinanzeigen_bot.local_path_renaming.rename_referenced_local_image_files_after_id_change",
                  return_value = _make_image_rename_result()),
            patch("kleinanzeigen_bot.local_path_renaming.rename_local_ad_file_and_folder_after_id_change",
                  return_value = _local_path_renaming.LocalPathRenameResult(
                      ad_file = Path("test.yaml"),
                      file_status = RenameStatus.SAME,
                      folder_status = RenameStatus.SAME,
                  )),
            patch("kleinanzeigen_bot.utils.dicts.save_dict"),
            patch("kleinanzeigen_bot.utils.misc.now"),
        ):
            publishing_persistence.persist_published_ad(
                ad_file = "test.yaml",
                ad_cfg = ad,
                ad_cfg_orig = ad_cfg_orig,
                old_ad_id = None,
                ad_id = 12345,
                mode = AdUpdateStrategy.REPLACE,
                config = cfg,
            )

        assert ad_cfg_orig["price_reduction_count"] == 3

    def test_skips_when_zero(self) -> None:
        """When price_reduction_count is 0 (default), it is NOT written."""
        ad = _make_min_ad()
        ad.price_reduction_count = 0
        ad_cfg_orig = self._make_ad_cfg_orig()
        cfg = _make_config()

        with (
            patch("kleinanzeigen_bot.local_path_renaming.rename_referenced_local_image_files_after_id_change",
                  return_value = _make_image_rename_result()),
            patch("kleinanzeigen_bot.local_path_renaming.rename_local_ad_file_and_folder_after_id_change",
                  return_value = _local_path_renaming.LocalPathRenameResult(
                      ad_file = Path("test.yaml"),
                      file_status = RenameStatus.SAME,
                      folder_status = RenameStatus.SAME,
                  )),
            patch("kleinanzeigen_bot.utils.dicts.save_dict"),
            patch("kleinanzeigen_bot.utils.misc.now"),
        ):
            publishing_persistence.persist_published_ad(
                ad_file = "test.yaml",
                ad_cfg = ad,
                ad_cfg_orig = ad_cfg_orig,
                old_ad_id = None,
                ad_id = 12345,
                mode = AdUpdateStrategy.REPLACE,
                config = cfg,
            )

        assert "price_reduction_count" not in ad_cfg_orig


class TestPersistPublishedAdSaveRollback:
    """Test that a save failure propagates the exception after rollback."""

    def test_propagates_save_error(self) -> None:
        """When save_dict raises, the exception is re-raised after rollback."""
        ad = _make_min_ad()
        ad_cfg_orig:dict[str, Any] = {"title": "Test Ad Title", "description": "Test description for the ad listing.", "type": "OFFER", "category": "160"}
        cfg = _make_config()

        with (
            patch("kleinanzeigen_bot.utils.dicts.save_dict", side_effect = RuntimeError("disk full")),
            patch("kleinanzeigen_bot.local_path_renaming.rename_referenced_local_image_files_after_id_change",
                  return_value = _make_image_rename_result_with_rollback()),
            patch("kleinanzeigen_bot.local_path_renaming.rename_local_ad_file_and_folder_after_id_change",
                  return_value = _local_path_renaming.LocalPathRenameResult(
                      ad_file = Path("test.yaml"),
                      file_status = RenameStatus.SAME,
                      folder_status = RenameStatus.SAME,
                  )),
            patch("kleinanzeigen_bot.utils.misc.now"),
            pytest.raises(RuntimeError, match = "disk full"),
        ):
            publishing_persistence.persist_published_ad(
                ad_file = "test.yaml",
                ad_cfg = ad,
                ad_cfg_orig = ad_cfg_orig,
                old_ad_id = None,
                ad_id = 12345,
                mode = AdUpdateStrategy.REPLACE,
                config = cfg,
            )

    def test_updates_images_from_rename_result(self) -> None:
        """When image_result.updated_images is not None, persist_published_ad writes it to ad_cfg_orig."""
        ad = _make_min_ad()
        ad_cfg_orig:dict[str, Any] = {"title": "Test Ad Title", "description": "Test description for the ad listing.", "type": "OFFER", "category": "160"}
        cfg = _make_config()

        with (
            patch("kleinanzeigen_bot.utils.dicts.save_dict"),
            patch("kleinanzeigen_bot.local_path_renaming.rename_referenced_local_image_files_after_id_change",
                  return_value = _make_image_rename_result_with_updates()),
            patch("kleinanzeigen_bot.local_path_renaming.rename_local_ad_file_and_folder_after_id_change",
                  return_value = _local_path_renaming.LocalPathRenameResult(
                      ad_file = Path("test.yaml"),
                      file_status = RenameStatus.SAME,
                      folder_status = RenameStatus.SAME,
                  )),
            patch("kleinanzeigen_bot.utils.misc.now"),
        ):
            publishing_persistence.persist_published_ad(
                ad_file = "test.yaml",
                ad_cfg = ad,
                ad_cfg_orig = ad_cfg_orig,
                old_ad_id = None,
                ad_id = 12345,
                mode = AdUpdateStrategy.REPLACE,
                config = cfg,
            )

        assert ad_cfg_orig["images"] == ["new_image.jpg"]


class TestPersistPublishedAdImagesHash:
    """Tests for the image fingerprint written by persist_published_ad."""

    @staticmethod
    def _make_ad_cfg_orig() -> dict[str, Any]:
        """Minimal ad_cfg_orig with required fields for AdPartial validation."""
        return {
            "title": "Test Ad Title",
            "description": "Test description for the ad listing.",
            "type": "OFFER",
            "category": "160",
        }

    @staticmethod
    def _persist(ad:Ad, ad_cfg_orig:dict[str, Any], mode:AdUpdateStrategy, image_rename_result:Any = None) -> None:
        rename_patch = (
            patch("kleinanzeigen_bot.local_path_renaming.rename_referenced_local_image_files_after_id_change",
                  side_effect = image_rename_result)
            if callable(image_rename_result) else
            patch("kleinanzeigen_bot.local_path_renaming.rename_referenced_local_image_files_after_id_change",
                  return_value = _make_image_rename_result())
        )
        with (
            rename_patch,
            patch("kleinanzeigen_bot.local_path_renaming.rename_local_ad_file_and_folder_after_id_change",
                  return_value = _local_path_renaming.LocalPathRenameResult(
                      ad_file = Path("test.yaml"),
                      file_status = RenameStatus.SAME,
                      folder_status = RenameStatus.SAME,
                  )),
            patch("kleinanzeigen_bot.utils.dicts.save_dict"),
            patch("kleinanzeigen_bot.utils.misc.now"),
        ):
            publishing_persistence.persist_published_ad(
                ad_file = "test.yaml",
                ad_cfg = ad,
                ad_cfg_orig = ad_cfg_orig,
                old_ad_id = 12345,
                ad_id = 12345,
                mode = mode,
                config = _make_config(),
            )

    @staticmethod
    def _write_images(tmp_path:Path) -> list[str]:
        images = []
        for name in ("a.jpg", "b.jpg"):
            image = tmp_path / name
            image.write_bytes(name.encode())
            images.append(str(image))
        return images

    @pytest.mark.parametrize("mode", [AdUpdateStrategy.REPLACE, AdUpdateStrategy.MODIFY])
    def test_stores_fingerprint_after_success(self, tmp_path:Path, mode:AdUpdateStrategy) -> None:
        """Both publish and update record the fingerprint of the images that are now online."""
        images = self._write_images(tmp_path)
        ad = _make_min_ad()
        ad.images = images
        ad_cfg_orig = self._make_ad_cfg_orig()

        self._persist(ad, ad_cfg_orig, mode)

        expected = _ad_loading.compute_images_hash(images)
        assert expected is not None
        assert ad_cfg_orig["images_hash"] == expected
        assert ad.images_hash == expected

    def test_removes_stale_fingerprint_without_images(self) -> None:
        """An ad without images must not keep a fingerprint from earlier images."""
        ad = _make_min_ad()
        ad.images_hash = "stale"
        ad_cfg_orig = self._make_ad_cfg_orig() | {"images_hash": "stale"}

        self._persist(ad, ad_cfg_orig, AdUpdateStrategy.MODIFY)

        assert "images_hash" not in ad_cfg_orig
        assert ad.images_hash is None

    def test_fingerprint_is_taken_before_local_image_renames(self, tmp_path:Path) -> None:
        """Local path renaming moves the image files; the fingerprint must still describe their content."""
        images = self._write_images(tmp_path)
        expected = _ad_loading.compute_images_hash(images)
        ad = _make_min_ad()
        ad.images = images
        ad_cfg_orig = self._make_ad_cfg_orig() | {"images": ["a.jpg", "b.jpg"]}

        def rename_images(*_:Any, **__:Any) -> ImageRenameResult:
            renamed:list[tuple[Path, Path]] = []
            for image in images:
                old_path = Path(image)
                new_path = old_path.with_name(f"renamed_{old_path.name}")
                old_path.rename(new_path)
                renamed.append((old_path, new_path))
            return ImageRenameResult(
                renamed_count = len(renamed),
                blocked_count = 0,
                updated_images = [new.name for _old, new in renamed],
                renamed_paths = renamed,
            )

        self._persist(ad, ad_cfg_orig, AdUpdateStrategy.REPLACE, image_rename_result = rename_images)

        assert ad_cfg_orig["images"] == ["renamed_a.jpg", "renamed_b.jpg"]
        assert ad_cfg_orig["images_hash"] == expected

    def test_fingerprint_does_not_change_content_hash(self, tmp_path:Path) -> None:
        """images_hash is metadata and must not make the ad count as changed."""
        images = self._write_images(tmp_path)
        ad = _make_min_ad()
        ad.images = images
        ad_cfg_orig = self._make_ad_cfg_orig()

        self._persist(ad, ad_cfg_orig, AdUpdateStrategy.MODIFY)

        # Timestamps are mocked here and excluded from content_hash anyway.
        without_fingerprint = {k: v for k, v in ad_cfg_orig.items() if k not in {"images_hash", "created_on", "updated_on"}}
        assert ad_cfg_orig["content_hash"] == AdPartial.model_validate(without_fingerprint).update_content_hash().content_hash


@pytest.mark.asyncio
async def test_publish_ad_raises_post_publish_persistence_error(caplog:pytest.LogCaptureFixture) -> None:
    """When persist_published_ad fails, publish_ad raises a post-submit persistence error."""
    ad = _make_min_ad()
    ad_cfg_orig:dict[str, Any] = {
        "title": "Test Ad Title",
        "description": "Test description for the ad listing.",
        "type": "OFFER",
        "category": "160",
    }
    cfg = _make_config()
    bot = KleinanzeigenBot()
    bot.browser = MagicMock()
    bot.browser.get = AsyncMock()
    bot.config = cfg

    with (
        patch("kleinanzeigen_bot.publishing_workflow.delete_old_ad_if_needed", new_callable = AsyncMock),
        patch.object(bot, "web_open", new_callable = AsyncMock),
        patch.object(bot, "dismiss_consent_banner", new_callable = AsyncMock),
        patch("kleinanzeigen_bot.publishing_form.fill_ad_form", new_callable = AsyncMock),
        patch("kleinanzeigen_bot.publishing_submission.submit_and_confirm_ad", new_callable = AsyncMock, return_value = 12345),
        patch("kleinanzeigen_bot.publishing_persistence.persist_published_ad",
              side_effect = RuntimeError("disk full")),
        patch("kleinanzeigen_bot.utils.misc.now"),
        caplog.at_level("ERROR"),
        pytest.raises(
            PostPublishPersistenceError,
            match = r"Post-publish persistence failed for 'Test Ad Title' \(ad ID 12345\)",
        ) as exc_info,
    ):
        await bot.publish_ad("test.yaml", ad, ad_cfg_orig, [], AdUpdateStrategy.REPLACE)

    assert exc_info.value.ad_id == 12345
    assert isinstance(exc_info.value.__cause__, RuntimeError)
    assert str(exc_info.value.__cause__) == "disk full"

    diagnostics = [
        record for record in caplog.records
        if "Post-publish persistence failed for 'Test Ad Title'" in record.getMessage()
    ]
    assert diagnostics
