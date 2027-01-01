# SPDX-FileCopyrightText: © Jens Bergmann and contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-ArtifactOfProjectHomePage: https://github.com/Second-Hand-Friends/kleinanzeigen-bot/
"""Tests for originals kept online until their replacement is active (``replaced_ids``, #1472)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kleinanzeigen_bot import ad_loading, delete_flow, download_flow, status_sync
from kleinanzeigen_bot.model.ad_model import AdPartial
from kleinanzeigen_bot.utils import dicts, xdg_paths
from kleinanzeigen_bot.utils.exceptions import AdBatchError

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from kleinanzeigen_bot.app import KleinanzeigenBot
    from kleinanzeigen_bot.model.ad_model import Ad

pytestmark = pytest.mark.unit

ORIGINAL_ID = 1000000001
REPLACEMENT_ID = 1000000002


class FakeAccount:
    """The account's online ads, served through the manage-ads and delete endpoints."""

    def __init__(self) -> None:
        self.ads:dict[int, str] = {}
        self.inventory_error = False
        self.rejected_deletes:set[int] = set()
        self.deleted:list[int] = []
        self.inventory_requests = 0

    async def web_request(self, url:str, method:str = "GET", **_kwargs:Any) -> dict[str, Any]:
        if "/m-anzeigen-loeschen.json?ids=" in url:
            assert method == "POST"
            ad_id = int(url.rpartition("=")[2])
            if ad_id in self.rejected_deletes:
                raise AssertionError("Invalid response 500 Internal Server Error")
            self.deleted.append(ad_id)
            return {"statusCode": 200 if self.ads.pop(ad_id, None) else 404, "content": "{}"}
        assert "/m-meine-anzeigen-verwalten.json" in url
        self.inventory_requests += 1
        if self.inventory_error:
            return {"content": "invalid response"}
        ads = [{"id": ad_id, "state": state, "title": "Test Title"} for ad_id, state in self.ads.items()]
        return {"content": json.dumps({"ads": ads, "paging": {"pageNum": 1, "last": 1}})}


@pytest.fixture
def account(test_bot:KleinanzeigenBot, tmp_path:Path) -> Iterator[FakeAccount]:
    """Connect the bot to a fake account; submitting the ad form puts REPLACEMENT_ID under review."""
    fake = FakeAccount()
    test_bot.config_file_path = str(tmp_path / "config.yaml")
    test_bot.config.publishing.delete_old_ads = "AFTER_PUBLISH"

    async def submit(*_args:Any, **_kwargs:Any) -> int:
        fake.ads.setdefault(REPLACEMENT_ID, "delayed")
        return REPLACEMENT_ID

    with (
        patch.object(test_bot, "web_request", new = fake.web_request),
        patch.object(test_bot, "web_open", new_callable = AsyncMock),
        patch.object(test_bot, "web_execute", new_callable = AsyncMock, return_value = "csrf-token"),
        patch.object(test_bot, "web_await", new_callable = AsyncMock, return_value = True),
        patch.object(test_bot, "web_sleep", new_callable = AsyncMock),
        patch.object(test_bot, "dismiss_consent_banner", new_callable = AsyncMock),
        patch.object(test_bot, "_bootstrap_runtime"),
        patch.object(test_bot, "_check_for_updates"),
        patch.object(test_bot, "_open_logged_in_browser", new_callable = AsyncMock),
        patch("kleinanzeigen_bot.publishing_form.fill_ad_form", new_callable = AsyncMock),
        patch("kleinanzeigen_bot.publishing_submission.submit_and_confirm_ad", new = AsyncMock(side_effect = submit)),
    ):
        yield fake


def _write_ad(path:Path, base_ad_config:dict[str, Any], *, due:bool = False, **fields:Any) -> Path:
    path.parent.mkdir(parents = True, exist_ok = True)
    timestamp = "2020-01-01T00:00:00" if due else "2999-01-01T00:00:00"
    dicts.save_dict(path, base_ad_config | {"created_on": timestamp, "updated_on": timestamp} | fields)
    return path


def _load(test_bot:KleinanzeigenBot, path:Path) -> tuple[str, Ad, dict[str, Any]]:
    raw = dicts.load_dict(str(path))
    return str(path), ad_loading.load_ad(raw, test_bot.config.ad_defaults, str(path)), raw


def _ad_files(directory:Path) -> list[Path]:
    return list(directory.glob("ad_*.yaml"))


def _replaced_ids(path:Path) -> list[int] | None:
    ids = dicts.load_dict(str(path)).get("replaced_ids")
    return None if ids is None else list(ids)


async def _publish_due(test_bot:KleinanzeigenBot) -> None:
    test_bot.command = "publish"
    test_bot.ads_selector = "due"
    await test_bot._handle_publish()


def test_replaced_ids_do_not_influence_content_hash(base_ad_config:dict[str, Any]) -> None:
    """Remembering a kept original must never mark the ad as changed."""
    without = AdPartial.model_validate(base_ad_config).update_content_hash().content_hash
    assert AdPartial.model_validate(base_ad_config | {"replaced_ids": [ORIGINAL_ID]}).update_content_hash().content_hash == without


@pytest.mark.asyncio
@pytest.mark.parametrize(("replacement_state", "keep_old", "timing", "expected_ids", "original_online"), [
    ("delayed", False, "AFTER_PUBLISH", [ORIGINAL_ID], True),
    ("active", False, "AFTER_PUBLISH", None, False),
    ("delayed", True, "AFTER_PUBLISH", None, True),  # keeping it was requested, so it must not be deleted later
    ("delayed", False, "NEVER", None, True),
    ("delayed", False, "BEFORE_PUBLISH", None, False),
])
@pytest.mark.parametrize("renaming", ["OFF", "TEMPLATE_MATCH"])
async def test_publish_remembers_original_only_while_it_awaits_deletion(
    *, test_bot:KleinanzeigenBot, account:FakeAccount, base_ad_config:dict[str, Any], tmp_path:Path,
    replacement_state:str, keep_old:bool, timing:Any, expected_ids:list[int] | None, original_online:bool, renaming:Any,
) -> None:
    """The kept original is recorded in the ad file, also when the file is renamed to the new ID."""
    test_bot.config.publishing.delete_old_ads = timing
    test_bot.config.publishing.local_path_renaming.mode = renaming
    test_bot.keep_old_ads = keep_old
    account.ads = {ORIGINAL_ID: "active"}
    if replacement_state == "active":
        account.ads[REPLACEMENT_ID] = "active"
    old_path = _write_ad(tmp_path / f"ad_{ORIGINAL_ID}.yaml", base_ad_config, due = True, id = ORIGINAL_ID)

    await _publish_due(test_bot)

    ad_files = _ad_files(tmp_path)
    assert ad_files == [old_path if renaming == "OFF" else tmp_path / f"ad_{REPLACEMENT_ID}.yaml"]
    assert dicts.load_dict(str(ad_files[0]))["id"] == REPLACEMENT_ID
    assert _replaced_ids(ad_files[0]) == expected_ids
    assert (ORIGINAL_ID in account.ads) is original_online


@pytest.mark.asyncio
async def test_republish_before_cleanup_remembers_every_original(
    test_bot:KleinanzeigenBot, account:FakeAccount, base_ad_config:dict[str, Any], tmp_path:Path,
) -> None:
    account.ads = {7: "active", ORIGINAL_ID: "delayed"}
    path = _write_ad(tmp_path / "ad_x.yaml", base_ad_config, due = True, id = ORIGINAL_ID, replaced_ids = [7])

    await _publish_due(test_bot)

    assert _replaced_ids(path) == [7, ORIGINAL_ID]
    assert not account.deleted


@pytest.mark.asyncio
@pytest.mark.parametrize(("online", "expected_ids", "expected_deletes"), [
    ({ORIGINAL_ID: "active", REPLACEMENT_ID: "active"}, None, [ORIGINAL_ID]),
    ({ORIGINAL_ID: "inactive", REPLACEMENT_ID: "active"}, None, [ORIGINAL_ID]),
    ({ORIGINAL_ID: "active", REPLACEMENT_ID: "delayed"}, [ORIGINAL_ID], []),
    ({ORIGINAL_ID: "active"}, [ORIGINAL_ID], []),  # replacement rejected: the original is the only ad left
    ({ORIGINAL_ID: "paused", REPLACEMENT_ID: "active"}, [ORIGINAL_ID], []),  # reserved for a buyer
    ({REPLACEMENT_ID: "active"}, None, []),  # already gone
])
@pytest.mark.parametrize("active", [True, False])
async def test_later_publish_run_deletes_original_once_replacement_is_active(
    *, test_bot:KleinanzeigenBot, account:FakeAccount, base_ad_config:dict[str, Any], tmp_path:Path,
    online:dict[int, str], expected_ids:list[int] | None, expected_deletes:list[int], active:bool,
) -> None:
    """Cleanup needs no due ad and does not depend on the local ``active`` flag."""
    account.ads = dict(online)
    path = _write_ad(tmp_path / "ad_x.yaml", base_ad_config, id = REPLACEMENT_ID, replaced_ids = [ORIGINAL_ID], active = active)

    await _publish_due(test_bot)

    assert account.deleted == expected_deletes
    assert _replaced_ids(path) == expected_ids
    assert dicts.load_dict(str(path))["id"] == REPLACEMENT_ID
    assert account.inventory_requests == 1


@pytest.mark.asyncio
async def test_cleanup_and_republish_of_the_same_ad_in_one_run(
    test_bot:KleinanzeigenBot, account:FakeAccount, base_ad_config:dict[str, Any], tmp_path:Path,
) -> None:
    """The deleted original must not come back into the file when the same ad is republished afterwards."""
    account.ads = {7: "active", ORIGINAL_ID: "active"}
    path = _write_ad(tmp_path / "ad_x.yaml", base_ad_config, due = True, id = ORIGINAL_ID, replaced_ids = [7])

    await _publish_due(test_bot)

    assert account.deleted == [7]
    assert _replaced_ids(path) == [ORIGINAL_ID]


@pytest.mark.asyncio
async def test_failed_cleanup_is_retried_later_and_does_not_block_publishing(
    test_bot:KleinanzeigenBot, account:FakeAccount, base_ad_config:dict[str, Any], tmp_path:Path,
) -> None:
    account.ads = {7: "active", 8: "active"}
    account.rejected_deletes = {7}
    kept = _write_ad(tmp_path / "ad_a.yaml", base_ad_config, id = 8, replaced_ids = [7])
    new = _write_ad(tmp_path / "ad_b.yaml", base_ad_config, due = True, id = None)

    await _publish_due(test_bot)

    assert _replaced_ids(kept) == [7]
    assert dicts.load_dict(str(new))["id"] == REPLACEMENT_ID


@pytest.mark.asyncio
async def test_cleanup_never_deletes_the_ad_itself(
    test_bot:KleinanzeigenBot, account:FakeAccount, base_ad_config:dict[str, Any], tmp_path:Path,
) -> None:
    account.ads = {REPLACEMENT_ID: "active"}
    path = _write_ad(tmp_path / "ad_x.yaml", base_ad_config, id = REPLACEMENT_ID, replaced_ids = [REPLACEMENT_ID])

    await _publish_due(test_bot)

    assert not account.deleted
    assert _replaced_ids(path) is None


@pytest.mark.asyncio
async def test_incomplete_inventory_changes_nothing(
    test_bot:KleinanzeigenBot, account:FakeAccount, base_ad_config:dict[str, Any], tmp_path:Path,
) -> None:
    account.inventory_error = True
    path = _write_ad(tmp_path / "ad_x.yaml", base_ad_config, id = REPLACEMENT_ID, replaced_ids = [ORIGINAL_ID])

    await _publish_due(test_bot)

    assert not account.deleted
    assert _replaced_ids(path) == [ORIGINAL_ID]


@pytest.mark.asyncio
@pytest.mark.parametrize(("replaced_ids", "keep_old", "timing", "expect_login"), [
    ([ORIGINAL_ID], False, "AFTER_PUBLISH", True),
    ([ORIGINAL_ID], False, "BEFORE_PUBLISH", True),
    ([ORIGINAL_ID], True, "AFTER_PUBLISH", False),
    ([ORIGINAL_ID], False, "NEVER", False),
    (None, False, "AFTER_PUBLISH", False),
])
async def test_publish_without_due_ads_logs_in_only_for_cleanup(
    *, test_bot:KleinanzeigenBot, account:FakeAccount, base_ad_config:dict[str, Any], tmp_path:Path,
    replaced_ids:list[int] | None, keep_old:bool, timing:Any, expect_login:bool,
) -> None:
    account.ads = {ORIGINAL_ID: "active", REPLACEMENT_ID: "active"}
    test_bot.keep_old_ads = keep_old
    test_bot.config.publishing.delete_old_ads = timing
    _write_ad(tmp_path / "ad_x.yaml", base_ad_config, id = REPLACEMENT_ID, replaced_ids = replaced_ids)

    with patch.object(test_bot, "_open_logged_in_browser", new_callable = AsyncMock) as login:
        await _publish_due(test_bot)

    assert login.await_count == int(expect_login)
    assert account.deleted == ([ORIGINAL_ID] if expect_login else [])


@pytest.mark.asyncio
@pytest.mark.parametrize(("selector", "expected"), [
    ("new", [3]),
    ("all", [REPLACEMENT_ID, 3]),
    (str(ORIGINAL_ID), [ORIGINAL_ID]),  # explicitly requested
])
async def test_download_skips_kept_originals(
    test_bot:KleinanzeigenBot, base_ad_config:dict[str, Any], tmp_path:Path, selector:str, expected:list[int],
) -> None:
    """A kept original must not come back as a separate local ad, which would then be republished."""
    _write_ad(tmp_path / "ad_x.yaml", base_ad_config, id = REPLACEMENT_ID, replaced_ids = [ORIGINAL_ID])
    test_bot.config_file_path = str(tmp_path / "config.yaml")
    test_bot.ads_selector = selector
    test_bot.browser = MagicMock()
    online_ids = [ORIGINAL_ID, REPLACEMENT_ID, 3]
    extractor = MagicMock()
    extractor.extract_own_ads_urls = AsyncMock(return_value = [f"https://example.invalid/{ad_id}" for ad_id in online_ids])
    extractor.extract_ad_id_from_ad_url = lambda url: int(url.rpartition("/")[2])
    extractor.navigate_to_ad_page = AsyncMock(return_value = True)
    extractor.download_ad = AsyncMock()

    with (
        patch("kleinanzeigen_bot.published_ads.fetch_published_ads", new_callable = AsyncMock,
              return_value = [{"id": ad_id, "state": "active"} for ad_id in online_ids]),
        patch("kleinanzeigen_bot.extract.AdExtractor", return_value = extractor),
    ):
        await download_flow.download_ads(
            web = test_bot, config = test_bot.config, config_file_path = test_bot.config_file_path,
            workspace = xdg_paths.Workspace.for_config(tmp_path / "config.yaml", "kleinanzeigen-bot"),
            ads_selector = selector, load_ads_func = test_bot.load_ads, root_url = test_bot.root_url,
        )

    assert [call.args[0] for call in extractor.download_ad.await_args_list] == expected


def test_find_replaced_ids_ignores_unreadable_ad_files(base_ad_config:dict[str, Any], tmp_path:Path) -> None:
    """``download --ads=all`` must still work when a local ad file is broken."""
    _write_ad(tmp_path / "ad_x.yaml", base_ad_config, id = REPLACEMENT_ID, replaced_ids = [ORIGINAL_ID])
    (tmp_path / "ad_broken.yaml").write_text("title: [", encoding = "utf-8")
    (tmp_path / "ad_empty.yaml").write_text("", encoding = "utf-8")
    (tmp_path / "ad_wrong.yaml").write_text("replaced_ids: [abc]\n", encoding = "utf-8")

    assert ad_loading.find_replaced_ids(str(tmp_path / "config.yaml"), ["./**/ad_*.yaml"]) == {ORIGINAL_ID}


@pytest.mark.asyncio
@pytest.mark.parametrize(("rejected", "after_delete", "expected_ids"), [
    (set(), "NONE", None),
    (set(), "RESET", None),
    ({ORIGINAL_ID}, "RESET", [ORIGINAL_ID]),  # still online, so it must stay known
])
@pytest.mark.parametrize("replacement_listed", [True, False])
async def test_delete_command_also_deletes_kept_originals(
    *, test_bot:KleinanzeigenBot, account:FakeAccount, base_ad_config:dict[str, Any], tmp_path:Path,
    rejected:set[int], after_delete:Any, expected_ids:list[int] | None, replacement_listed:bool,
) -> None:
    account.ads = {ORIGINAL_ID: "active"} | ({REPLACEMENT_ID: "delayed"} if replacement_listed else {})
    account.rejected_deletes = rejected
    path = _write_ad(tmp_path / "ad_x.yaml", base_ad_config, id = REPLACEMENT_ID, replaced_ids = [ORIGINAL_ID])

    async def delete() -> None:
        await delete_flow.delete_ads(
            test_bot, test_bot.root_url, after_delete, delete_old_ads_by_title = False, ad_cfgs = [_load(test_bot, path)],
        )

    if rejected:
        with pytest.raises(AdBatchError):
            await delete()
    else:
        await delete()

    assert set(account.ads) == rejected
    assert _replaced_ids(path) == expected_ids


@pytest.mark.asyncio
async def test_delete_command_leaves_files_of_another_account_unchanged(
    test_bot:KleinanzeigenBot, account:FakeAccount, base_ad_config:dict[str, Any], tmp_path:Path,
) -> None:
    """Neither ID is listed in this account, so nothing proves that the original is gone."""
    account.ads = {3: "active"}
    path = _write_ad(tmp_path / "ad_x.yaml", base_ad_config, id = REPLACEMENT_ID, replaced_ids = [ORIGINAL_ID])

    await delete_flow.delete_ads(test_bot, test_bot.root_url, "RESET", delete_old_ads_by_title = False, ad_cfgs = [_load(test_bot, path)])

    assert not account.deleted
    assert _replaced_ids(path) == [ORIGINAL_ID]


@pytest.mark.asyncio
async def test_delete_command_handles_originals_of_ads_without_id(
    test_bot:KleinanzeigenBot, account:FakeAccount, base_ad_config:dict[str, Any], tmp_path:Path,
) -> None:
    account.ads = {ORIGINAL_ID: "active"}
    path = _write_ad(tmp_path / "ad_x.yaml", base_ad_config, id = None, replaced_ids = [ORIGINAL_ID])

    await delete_flow.delete_ads(test_bot, test_bot.root_url, "NONE", delete_old_ads_by_title = False, ad_cfgs = [_load(test_bot, path)])

    assert account.deleted == [ORIGINAL_ID]
    assert _replaced_ids(path) is None


def test_sync_status_does_not_report_kept_originals_as_missing(
    test_bot:KleinanzeigenBot, base_ad_config:dict[str, Any], tmp_path:Path, caplog:pytest.LogCaptureFixture,
) -> None:
    path, ad_cfg, raw = _load(test_bot, _write_ad(tmp_path / "ad_x.yaml", base_ad_config, id = REPLACEMENT_ID, replaced_ids = [ORIGINAL_ID]))

    with caplog.at_level("INFO"):
        status_sync.sync_ad_status([(path, "ad_x.yaml", ad_cfg, raw)], [{"id": i, "state": "active"} for i in (ORIGINAL_ID, REPLACEMENT_ID)])

    assert "has no local ad file" not in caplog.text
