# SPDX-FileCopyrightText: © Jens Bergmann and contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-ArtifactOfProjectHomePage: https://github.com/Second-Hand-Friends/kleinanzeigen-bot/
"""Tests for publishing workflow orchestration."""

import asyncio
import copy
import fnmatch
import json
import logging
import os
from collections.abc import Generator, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path, PureWindowsPath
from typing import Any, Literal
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from nodriver.core.connection import ProtocolException

from kleinanzeigen_bot import publishing_submission
from kleinanzeigen_bot.app import KleinanzeigenBot
from kleinanzeigen_bot.model.ad_model import Ad, AdPartial, AdUpdateStrategy
from kleinanzeigen_bot.model.config_model import (
    AutoPriceReductionConfig,
    DiagnosticsConfig,
)
from kleinanzeigen_bot.published_ads import PublishedAdsFetchIncompleteError
from kleinanzeigen_bot.publishing_workflow import (
    SUBMISSION_MAX_RETRIES,
    PostPublishPersistenceError,
    check_publishing_result,
    delete_old_ad_if_needed,
    open_ad_for_edit,
)
from kleinanzeigen_bot.utils import dicts, page_scripts
from kleinanzeigen_bot.utils.exceptions import (
    AdBatchError,
    AdFormValidationError,
    CategoryResolutionError,
    ManualPackageSelectionRequiredError,
    PublishSubmissionUncertainError,
)
from kleinanzeigen_bot.utils.web_scraping_mixin import By
from tests.conftest import build_published_ads, build_update_ad


async def _await_condition(condition:Any, **_:Any) -> Any:
    result = await condition()
    if not result:
        raise TimeoutError("confirmation not observed")
    return result


@pytest.fixture
def mock_page() -> MagicMock:
    """Provide a mock page object for testing."""
    mock = MagicMock()
    mock.sleep = AsyncMock()
    mock.evaluate = AsyncMock()
    mock.click = AsyncMock()
    mock.type = AsyncMock()
    return mock


class TestBatchValidationFailures:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", ["publish", "update"])
    async def test_all_reserved_ads_complete_without_failure(
        self, test_bot:KleinanzeigenBot, base_ad_config:dict[str, Any], operation:str,
    ) -> None:
        """Skipping a reserved ad does not turn a successful run into a failure."""
        reserved = build_update_ad(base_ad_config, 101, "Reserved Test Ad")
        with (
            patch(
                "kleinanzeigen_bot.published_ads.fetch_published_ads", new_callable = AsyncMock,
                return_value = build_published_ads((101, "paused")),
            ),
            patch("kleinanzeigen_bot.publishing_workflow.publish_ad", new_callable = AsyncMock) as publish,
        ):
            await getattr(test_bot, f"{operation}_ads")([reserved])

        publish.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", ["publish", "update"])
    @pytest.mark.parametrize(("failure", "expected_message"), [
        (AdFormValidationError("Art: Bitte gib einen Wert ein."), "Correct the ad configuration before retrying."),
        (
            ManualPackageSelectionRequiredError("manual package selection needs a terminal"),
            "Run in an interactive terminal or explicitly configure publishing.package_selection: BASIS.",
        ),
    ], ids = ["form-validation", "manual-package-selection"])
    async def test_continues_after_nonretryable_failure_and_reports_failed_batch(
        self, test_bot:KleinanzeigenBot, base_ad_config:dict[str, Any], operation:str,
        failure:AdFormValidationError | ManualPackageSelectionRequiredError, expected_message:str, caplog:pytest.LogCaptureFixture,
    ) -> None:
        """Reject an ad once, process the next ad, and report the required corrective action."""
        rejected = build_update_ad(base_ad_config, 101, "Invalid Ad")
        good = build_update_ad(base_ad_config, 102, "Valid Test Ad")
        test_bot.keep_old_ads = True
        with (
            patch(
                "kleinanzeigen_bot.published_ads.fetch_published_ads", new_callable = AsyncMock,
                return_value = build_published_ads((101, "active"), (102, "active")),
            ),
            patch("kleinanzeigen_bot.publishing_workflow.publish_ad", new_callable = AsyncMock, side_effect = [failure, (102, "102.yaml")]) as publish,
            patch.object(test_bot, "_capture_publish_error_diagnostics_if_enabled", new_callable = AsyncMock) as diagnostics,
            patch.object(test_bot, "web_sleep", new_callable = AsyncMock) as sleep,
            patch.object(test_bot, "web_await", new_callable = AsyncMock, return_value = True),
            pytest.raises(AdBatchError, match = f"Failed to {operation} 1 ad"),
        ):
            await getattr(test_bot, f"{operation}_ads")([rejected, good])

        assert [item.args[2].id for item in publish.await_args_list] == [101, 102]
        sleep.assert_not_awaited()
        diagnostics.assert_awaited_once()
        assert diagnostics.await_args is not None
        assert diagnostics.await_args.args[-1] is failure
        assert str(failure) in caplog.text
        assert expected_message in caplog.text
        assert "Manual recovery required" not in caplog.text
        assert "reached submit boundary" not in caplog.text
        assert "1 ad (1 failed)" in caplog.text


class TestKleinanzeigenBotUpdateAdsResilience:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("first_failure", "first_title"),
        [
            (TimeoutError("transient timeout"), "Timeout Ad"),
            (ProtocolException(MagicMock(), "connection lost", 0), "Protocol Failing"),
        ],
        ids = ["timeout_error", "protocol_exception"],
    )
    async def test_update_ads_continues_after_retryable_first_ad_failure(
        self,
        test_bot:KleinanzeigenBot,
        base_ad_config:dict[str, Any],
        first_failure:Exception,
        first_title:str,
    ) -> None:
        """Updating ads continues after a retryable first-ad failure."""
        ad_one = build_update_ad(base_ad_config, 101, first_title)
        ad_two = build_update_ad(base_ad_config, 102, "Success Ad")

        async def publish_side_effect(
            _web:Any,
            _ad_file:str,
            ad_cfg:Ad,
            _ad_cfg_orig:dict[str, Any],
            _published_ads:list[dict[str, Any]],
            _mode:AdUpdateStrategy,
            **kwargs:Any,
        ) -> None:
            if ad_cfg.id == 101:
                raise first_failure

        with (
            patch(
                "kleinanzeigen_bot.published_ads.fetch_published_ads",
                new_callable = AsyncMock,
                return_value = build_published_ads((101, "active"), (102, "active")),
            ),
            patch("kleinanzeigen_bot.publishing_workflow.publish_ad", new_callable = AsyncMock, side_effect = publish_side_effect) as publish_mock,
            patch.object(test_bot, "web_sleep", new_callable = AsyncMock) as sleep_mock,
            patch.object(test_bot, "web_await", new_callable = AsyncMock, return_value = True),
            pytest.raises(AdBatchError, match = "Failed to update 1 ad"),
        ):
            await test_bot.update_ads([ad_one, ad_two])

        assert publish_mock.await_count == SUBMISSION_MAX_RETRIES + 1
        call_ids = [call.args[2].id for call in publish_mock.await_args_list]
        assert call_ids.count(101) == SUBMISSION_MAX_RETRIES
        assert call_ids.count(102) == 1
        assert all(call.args[5] == AdUpdateStrategy.MODIFY for call in publish_mock.await_args_list)
        assert sleep_mock.await_count == SUBMISSION_MAX_RETRIES - 1

    @pytest.mark.asyncio
    async def test_update_ads_publish_submission_uncertain_is_not_retried(self, test_bot:KleinanzeigenBot, base_ad_config:dict[str, Any]) -> None:
        """Uncertain publish-submission outcomes are not retried."""
        ad_one = build_update_ad(base_ad_config, 301, "Uncertain Update")
        ad_two = build_update_ad(base_ad_config, 302, "Second Update")

        async def publish_side_effect(
            _web:Any,
            _ad_file:str,
            ad_cfg:Ad,
            _ad_cfg_orig:dict[str, Any],
            _published_ads:list[dict[str, Any]],
            _mode:AdUpdateStrategy,
            **kwargs:Any,
        ) -> None:
            if ad_cfg.id == 301:
                raise PublishSubmissionUncertainError("submission may have succeeded before failure")

        with (
            patch(
                "kleinanzeigen_bot.published_ads.fetch_published_ads",
                new_callable = AsyncMock,
                return_value = build_published_ads((301, "active"), (302, "active")),
            ),
            patch("kleinanzeigen_bot.publishing_workflow.publish_ad", new_callable = AsyncMock, side_effect = publish_side_effect) as publish_mock,
            patch.object(test_bot, "web_sleep", new_callable = AsyncMock) as sleep_mock,
            patch.object(test_bot, "web_await", new_callable = AsyncMock, return_value = True),
            pytest.raises(AdBatchError, match = "Failed to update 1 ad"),
        ):
            await test_bot.update_ads([ad_one, ad_two])

        assert publish_mock.await_count == 2
        sleep_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_update_ads_category_resolution_error_is_not_retried(self, test_bot:KleinanzeigenBot, base_ad_config:dict[str, Any]) -> None:
        """Category-resolution errors during ad updates are not retried."""
        ad_one = build_update_ad(base_ad_config, 303, "Category Error Update")
        ad_two = build_update_ad(base_ad_config, 304, "Second Update")

        async def publish_side_effect(
            _web:Any,
            _ad_file:str,
            ad_cfg:Ad,
            _ad_cfg_orig:dict[str, Any],
            _published_ads:list[dict[str, Any]],
            _mode:AdUpdateStrategy,
            **kwargs:Any,
        ) -> None:
            if ad_cfg.id == 303:
                raise CategoryResolutionError("no suggestion matched")

        with (
            patch(
                "kleinanzeigen_bot.published_ads.fetch_published_ads",
                new_callable = AsyncMock,
                return_value = build_published_ads((303, "active"), (304, "active")),
            ),
            patch("kleinanzeigen_bot.publishing_workflow.publish_ad", new_callable = AsyncMock, side_effect = publish_side_effect) as publish_mock,
            patch.object(test_bot, "web_sleep", new_callable = AsyncMock) as sleep_mock,
            patch.object(test_bot, "web_await", new_callable = AsyncMock, return_value = True),
            pytest.raises(AdBatchError, match = "Failed to update 1 ad"),
        ):
            await test_bot.update_ads([ad_one, ad_two])

        assert [call.args[2].id for call in publish_mock.await_args_list] == [303, 304]
        sleep_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_update_ads_cancelled_error_propagates_immediately(self, test_bot:KleinanzeigenBot, base_ad_config:dict[str, Any]) -> None:
        """Cancelled errors propagate immediately without retry."""
        ad_one = build_update_ad(base_ad_config, 401, "Cancelled Ad")
        ad_two = build_update_ad(base_ad_config, 402, "Should Not Run")

        with (
            patch(
                "kleinanzeigen_bot.published_ads.fetch_published_ads",
                new_callable = AsyncMock,
                return_value = build_published_ads((401, "active"), (402, "active")),
            ),
            patch("kleinanzeigen_bot.publishing_workflow.publish_ad", new_callable = AsyncMock, side_effect = asyncio.CancelledError()) as publish_mock,
            patch.object(test_bot, "web_await", new_callable = AsyncMock, return_value = True),
            pytest.raises(asyncio.CancelledError),
        ):
            await test_bot.update_ads([ad_one, ad_two])

        assert publish_mock.await_count == 1

    @pytest.mark.asyncio
    async def test_update_ads_publishing_result_timeout_is_non_fatal(self, test_bot:KleinanzeigenBot, base_ad_config:dict[str, Any]) -> None:
        """Publishing-result timeouts are treated as non-fatal."""
        ad_one = build_update_ad(base_ad_config, 501, "Result Timeout")

        with (
            patch(
                "kleinanzeigen_bot.published_ads.fetch_published_ads",
                new_callable = AsyncMock,
                return_value = build_published_ads((501, "active")),
            ),
            patch("kleinanzeigen_bot.publishing_workflow.publish_ad", new_callable = AsyncMock) as publish_mock,
            patch.object(test_bot, "web_await", new_callable = AsyncMock, side_effect = TimeoutError("result timeout")),
        ):
            await test_bot.update_ads([ad_one])

        publish_mock.assert_awaited_once()


class TestKleinanzeigenBotPublishAdsBasics:
    """Publish-ads orchestration tests moved from TestKleinanzeigenBotBasics."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("replacement_state", ["active", "pending", "absent", "unavailable", "http_error"])
    async def test_publish_ads_triggers_publish_and_cleanup(
        self,
        test_bot:KleinanzeigenBot,
        base_ad_config:dict[str, Any],
        mock_page:MagicMock,
        replacement_state:str,
    ) -> None:
        """Delete the original only when the exact replacement is active."""
        test_bot.page = mock_page
        test_bot.config.publishing.delete_old_ads = "AFTER_PUBLISH"
        test_bot.keep_old_ads = False

        original = {"id": 42, "state": "active"}
        ads = [original, {"id": 7, "state": "active"}]
        if replacement_state in {"active", "pending"}:
            ads.append({"id": 12345, "state": replacement_state})
        paging = {"pageNum": 1, "last": 1}
        initial = {"content": json.dumps({"ads": [original], "paging": paging})}
        # Found IDs can use the first page even for a multi-page inventory.
        replacement_paging = {"pageNum": 1, "last": 2, "next": 2} if replacement_state in {"active", "pending"} else paging
        replacement:dict[str, str] | Exception = {"content": json.dumps({"ads": ads, "paging": replacement_paging})}
        if replacement_state == "unavailable":
            replacement = {"content": "invalid response"}
        elif replacement_state == "http_error":
            replacement = AssertionError("503 Service Unavailable")
        ad_cfgs:list[tuple[str, Ad, dict[str, Any]]] = [("ad.yaml", Ad.model_validate(base_ad_config | {"id": 42}), {})]

        with (
            patch.object(test_bot, "web_request", new_callable = AsyncMock, side_effect = [initial, replacement]) as web_request_mock,
            patch("kleinanzeigen_bot.publishing_workflow.publish_ad", new_callable = AsyncMock, return_value = (12345, "ad.yaml")) as publish_ad_mock,
            patch.object(test_bot, "web_await", new_callable = AsyncMock, return_value = True) as web_await_mock,
            patch("kleinanzeigen_bot.delete_flow.delete_ad", new_callable = AsyncMock) as delete_ad_mock,
        ):
            await test_bot.publish_ads(ad_cfgs)

            expected_url = f"{test_bot.root_url}/m-meine-anzeigen-verwalten.json?sort=DEFAULT&pageNum=1"
            assert web_request_mock.await_count == 2
            web_request_mock.assert_awaited_with(expected_url)
            publish_ad_mock.assert_awaited_once()
            call_args = publish_ad_mock.call_args
            assert call_args is not None
            assert call_args.args[1] == "ad.yaml"
            assert call_args.args[2] is ad_cfgs[0][1]
            assert call_args.args[5] == AdUpdateStrategy.REPLACE
            web_await_mock.assert_awaited_once()
            if replacement_state == "active":
                delete_ad_mock.assert_awaited_once_with(
                    web = test_bot, root_url = test_bot.root_url,
                    ad_cfg = ad_cfgs[0][1],
                    published_ads_list = [original],
                    delete_old_ads_by_title = False,
                )
            else:
                delete_ad_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_replacement_inventory_timeout_keeps_original(
        self,
        test_bot:KleinanzeigenBot,
        base_ad_config:dict[str, Any],
    ) -> None:
        test_bot.config.publishing.delete_old_ads = "AFTER_PUBLISH"
        original = Ad.model_validate(base_ad_config | {"id": 42})

        async def stalled_request(_url:str) -> None:
            await asyncio.Event().wait()

        with (
            patch.object(test_bot, "effective_timeout", return_value = 0),
            patch.object(test_bot, "web_request", side_effect = stalled_request) as request_mock,
            patch("kleinanzeigen_bot.delete_flow.delete_ad", new_callable = AsyncMock) as delete_ad_mock,
        ):
            await delete_old_ad_if_needed(
                test_bot, original, [{"id": 42, "state": "active"}],
                timing = "AFTER_PUBLISH", keep_old_ads = False, config = test_bot.config,
                root_url = test_bot.root_url, replacement_ad_id = 12345,
            )

        request_mock.assert_awaited_once()
        delete_ad_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_publish_ads_uses_millisecond_retry_delay_on_retryable_failure(
        self,
        test_bot:KleinanzeigenBot,
        base_ad_config:dict[str, Any],
        mock_page:MagicMock,
    ) -> None:
        """Retry branch should sleep with explicit millisecond delay and reset price-reduction mutations."""
        test_bot.page = mock_page
        test_bot.keep_old_ads = True

        ad_cfg = Ad.model_validate(base_ad_config | {"price": 100, "price_reduction_count": 0, "repost_count": 1})
        ad_cfg_orig = copy.deepcopy(base_ad_config)
        ad_file = "ad.yaml"
        ads_response = {"content": json.dumps({"ads": [], "paging": {"pageNum": 1, "last": 1}})}
        seen_prices:list[tuple[int | None, int | None]] = []

        async def publish_side_effect(
            _web:Any,
            _ad_file:str,
            candidate_cfg:Ad,
            _candidate_orig:dict[str, Any],
            _published_ads:list[dict[str, Any]],
            _mode:AdUpdateStrategy,
            **kwargs:Any,
        ) -> tuple[int, str]:
            seen_prices.append((candidate_cfg.price, candidate_cfg.price_reduction_count))
            if len(seen_prices) == 1:
                # Simulate in-memory mutation done by apply_auto_price_reduction before a failed attempt.
                candidate_cfg.price = 90
                candidate_cfg.price_reduction_count = 1
                raise TimeoutError("transient")
            return 12345, _ad_file

        with (
            patch.object(test_bot, "web_request", new_callable = AsyncMock, return_value = ads_response),
            patch("kleinanzeigen_bot.publishing_workflow.publish_ad", new_callable = AsyncMock, side_effect = publish_side_effect) as publish_mock,
            patch.object(test_bot, "web_sleep", new_callable = AsyncMock) as sleep_mock,
            patch.object(test_bot, "web_await", new_callable = AsyncMock, return_value = True),
        ):
            await test_bot.publish_ads([(ad_file, ad_cfg, ad_cfg_orig)])

            assert publish_mock.await_count == 2
            assert seen_prices == [(100, 0), (100, 0)]
            sleep_mock.assert_awaited_once_with(2_000)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("first_uncertain", "second_idless", "second_listed", "timing"), [
        (True, True, True, "AFTER_PUBLISH"),
        (True, False, True, "AFTER_PUBLISH"),
        (False, True, True, "AFTER_PUBLISH"),
        (True, False, False, "BEFORE_PUBLISH"),
        (True, False, False, "AFTER_PUBLISH"),
    ], ids = ["uncertain-then-idless", "uncertain-then-direct", "confirmed-then-idless", "foreign-original-before", "foreign-original-after"])
    async def test_batch_recovery_does_not_misattribute_an_uncertain_same_title_submission(
        self, test_bot:KleinanzeigenBot, base_ad_config:dict[str, Any], tmp_path:Path, *,
        first_uncertain:bool, second_idless:bool, second_listed:bool,
        timing:Literal["BEFORE_PUBLISH", "AFTER_PUBLISH"],
    ) -> None:
        """Keep uncertain originals intact, but still allow attributable later publications."""
        test_bot.config.publishing.delete_old_ads = timing
        test_bot.keep_old_ads = False
        title = "Same title"
        ad_cfgs:list[tuple[str, Ad, dict[str, Any]]] = []
        original_bytes:dict[int, bytes] = {}
        for old_id in (101, 102):
            _, ad_cfg, original = build_update_ad(base_ad_config, old_id, title)
            filepath = tmp_path / f"ad_{old_id}.yaml"
            dicts.save_dict(filepath, original)
            original_bytes[old_id] = await asyncio.to_thread(filepath.read_bytes)
            ad_cfgs.append((str(filepath), ad_cfg, original))

        submitted_count = 0

        async def click_submit(*_args:Any, **_kwargs:Any) -> None:
            nonlocal submitted_count
            submitted_count += 1
            if submitted_count == 1 and first_uncertain:
                raise PublishSubmissionUncertainError("submission may have succeeded before failure")

        def execute(script:str) -> Any:
            if script == "document.referrer":
                return ""
            if script == "window.location.href":
                if submitted_count == 1 or not second_idless:
                    return f"{test_bot.root_url}/p-anzeige-aufgeben-bestaetigung.html?adId={200 + submitted_count}"
                return f"{test_bot.root_url}/done"
            if script == page_scripts.call("idless_success_page"):
                return True
            return None

        async def inventory(*_args:Any, **_kwargs:Any) -> list[dict[str, Any]]:
            ads = build_published_ads((101, "active"))
            if second_listed:
                ads.extend(build_published_ads((102, "active")))
            if submitted_count:
                ads.extend(build_published_ads((201, "active")))
            # The uncertain first ad appears before the ID-less second ad does.
            if submitted_count >= 2 and (not first_uncertain or not second_idless):
                ads.extend(build_published_ads((202, "active")))
            return [ad | {"title": title} for ad in ads]

        batch_error:AdBatchError | None = None
        with (
            patch("kleinanzeigen_bot.published_ads.fetch_published_ads", new_callable = AsyncMock, side_effect = inventory),
            patch("kleinanzeigen_bot.publishing_form.fill_ad_form", new_callable = AsyncMock),
            patch("kleinanzeigen_bot.captcha_flow.check_and_wait_for_captcha", new_callable = AsyncMock),
            patch("kleinanzeigen_bot.publishing_submission._click_submit_button", new_callable = AsyncMock, side_effect = click_submit),
            patch("kleinanzeigen_bot.publishing_submission._get_form_validation_errors", new_callable = AsyncMock, return_value = []),
            patch("kleinanzeigen_bot.publishing_submission._handle_post_submit_prompts", new_callable = AsyncMock),
            patch("kleinanzeigen_bot.publishing_workflow.check_publishing_result", new_callable = AsyncMock, return_value = True),
            patch("kleinanzeigen_bot.delete_flow.delete_ad", new_callable = AsyncMock) as delete,
            patch.object(test_bot, "web_open", new_callable = AsyncMock),
            patch.object(test_bot, "dismiss_consent_banner", new_callable = AsyncMock),
            patch.object(test_bot, "web_set_input_value", new_callable = AsyncMock),
            patch.object(test_bot, "web_execute", new_callable = AsyncMock, side_effect = execute),
            patch.object(test_bot, "web_await", new_callable = AsyncMock, side_effect = _await_condition),
            patch.object(test_bot, "web_sleep", new_callable = AsyncMock),
        ):
            try:
                await test_bot.publish_ads(ad_cfgs)
            except AdBatchError as ex:
                batch_error = ex

        assert submitted_count == 2, "uncertain submissions must not be retried or stop later ads"
        second_uncertain = first_uncertain and second_idless
        for old_id, (ad_file, _ad_cfg, original), uncertain in zip((101, 102), ad_cfgs, (first_uncertain, second_uncertain), strict = True):
            if uncertain:
                assert await asyncio.to_thread(Path(ad_file).read_bytes) == original_bytes[old_id]
                assert original["id"] == old_id
            else:
                assert dicts.load_dict(ad_file)["id"] == old_id + 100
                assert original["id"] == old_id + 100

        expected_deletions = [101] if not first_uncertain or timing == "BEFORE_PUBLISH" else []
        if not second_uncertain and second_listed:
            expected_deletions.append(102)
        assert [c.kwargs["ad_cfg"].id for c in delete.await_args_list] == expected_deletions
        assert (batch_error is not None) == first_uncertain

    @pytest.mark.asyncio
    async def test_publish_ads_does_not_retry_on_category_resolution_error(
        self,
        test_bot:KleinanzeigenBot,
        base_ad_config:dict[str, Any],
        mock_page:MagicMock,
    ) -> None:
        """CategoryResolutionError is deterministic configuration failure -> no retry, fail fast."""
        test_bot.page = mock_page
        test_bot.keep_old_ads = True

        ad_cfg = Ad.model_validate(base_ad_config)
        ad_cfg_orig = copy.deepcopy(base_ad_config)

        with (
            patch.object(
                test_bot,
                "web_request",
                new_callable = AsyncMock,
                return_value = {"content": json.dumps({"ads": [], "paging": {"pageNum": 1, "last": 1}})},
            ),
            patch(
                "kleinanzeigen_bot.publishing_workflow.publish_ad",
                new_callable = AsyncMock,
                side_effect = CategoryResolutionError("no suggestion matched"),
            ) as publish_mock,
            patch.object(test_bot, "web_sleep", new_callable = AsyncMock) as sleep_mock,
        ):
            with pytest.raises(AdBatchError, match = "Failed to publish 1 ad"):
                await test_bot.publish_ads([("ad.yaml", ad_cfg, ad_cfg_orig)])

            assert publish_mock.await_count == 1
            sleep_mock.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("timing", ["BEFORE_PUBLISH", "AFTER_PUBLISH"])
    @pytest.mark.parametrize(("listed_ids", "expect_delete"), [([42], True), ([7], False)])
    async def test_delete_old_ad_skips_ids_not_listed_in_account(
        self,
        test_bot:KleinanzeigenBot,
        base_ad_config:dict[str, Any],
        caplog:pytest.LogCaptureFixture,
        timing:str,
        listed_ids:list[int],
        *,
        expect_delete:bool,
    ) -> None:
        """An ad ID missing from the account's complete ad list (e.g. ad file moved to another account) is not deleted (#1325)."""
        test_bot.config.publishing.delete_old_ads = timing  # type: ignore[assignment]
        ad_cfg = Ad.model_validate(base_ad_config | {"id": 42})

        with (
            patch("kleinanzeigen_bot.delete_flow.delete_ad", new_callable = AsyncMock) as delete_ad_mock,
            patch("kleinanzeigen_bot.published_ads.fetch_published_ads", new_callable = AsyncMock,
                  return_value = [{"id": 43, "state": "active"}]),
            caplog.at_level("WARNING"),
        ):
            await delete_old_ad_if_needed(
                test_bot, ad_cfg, [],
                timing = timing,
                keep_old_ads = False,
                config = test_bot.config,
                root_url = test_bot.root_url,
                known_published_ad_ids = frozenset(listed_ids),
                replacement_ad_id = 43,
            )

        assert delete_ad_mock.await_count == (1 if expect_delete else 0)
        skipped = any("not listed in this account's ads" in record.getMessage() for record in caplog.records)
        assert skipped is not expect_delete
        assert ad_cfg.id == 42

    @pytest.mark.asyncio
    async def test_publish_ads_treats_post_publish_persistence_error_as_fail_closed(
        self,
        test_bot:KleinanzeigenBot,
        base_ad_config:dict[str, Any],
        mock_page:MagicMock,
        caplog:pytest.LogCaptureFixture,
    ) -> None:
        """Post-publish persistence errors are treated as fail-closed."""
        test_bot.page = mock_page
        test_bot.config.publishing.delete_old_ads = "AFTER_PUBLISH"
        test_bot.keep_old_ads = False

        ad_cfg = Ad.model_validate(base_ad_config)
        ad_cfg_orig = copy.deepcopy(base_ad_config)
        ad_file = "ad.yaml"

        with (
            patch.object(
                test_bot,
                "web_request",
                new_callable = AsyncMock,
                return_value = {"content": json.dumps({"ads": [], "paging": {"pageNum": 1, "last": 1}})},
            ),
            patch(
                "kleinanzeigen_bot.publishing_workflow.publish_ad",
                new_callable = AsyncMock,
                side_effect = PostPublishPersistenceError(
                    ad_id = 12345,
                    ad_title = ad_cfg.title,
                    original = RuntimeError("disk full"),
                ),
            ) as publish_ad_mock,
            patch.object(
                test_bot,
                "_capture_publish_error_diagnostics_if_enabled",
                new_callable = AsyncMock,
            ) as capture_mock,
            patch.object(test_bot, "web_sleep", new_callable = AsyncMock) as sleep_mock,
            patch.object(test_bot, "web_await", new_callable = AsyncMock) as web_await_mock,
            patch("kleinanzeigen_bot.delete_flow.delete_ad", new_callable = AsyncMock) as delete_ad_mock,
            caplog.at_level("INFO"),
        ):
            with pytest.raises(AdBatchError, match = "Failed to publish 1 ad"):
                await test_bot.publish_ads([(ad_file, ad_cfg, ad_cfg_orig)])

            assert web_await_mock.await_count == 0
            assert sleep_mock.await_count == 0
            assert publish_ad_mock.await_count == 1
            assert delete_ad_mock.await_count == 0
            capture_mock.assert_awaited_once()

            assert any("DONE: (Re-)published 0 ads (1 failed)" in record.getMessage() for record in caplog.records)
            assert any("Persistence failed for 'Test Title' after ad submission" in record.getMessage() for record in caplog.records)
            assert any("Ad ID: 12345" in record.getMessage() for record in caplog.records)

    @pytest.mark.asyncio
    async def test_publish_ads_fetches_published_ads_strictly_for_id_less_title_cleanup(
        self,
        test_bot:KleinanzeigenBot,
        base_ad_config:dict[str, Any],
        caplog:pytest.LogCaptureFixture,
    ) -> None:
        """Publishing fetches published ads strictly for ID-less title cleanup."""
        test_bot.config.publishing.delete_old_ads = "BEFORE_PUBLISH"
        test_bot.config.publishing.delete_old_ads_by_title = True

        ad_cfg = Ad.model_validate(base_ad_config)
        ad_cfg_orig = copy.deepcopy(base_ad_config)
        ad_file = "ad.yaml"

        strict_ads = [
            {"id": 10, "state": "active"},
            {"id": "11", "state": "active"},
            {"id": None, "state": "active"},
            {"id": "not-an-id", "state": "active"},
        ]

        with (
            patch(
                "kleinanzeigen_bot.published_ads.fetch_published_ads",
                new_callable = AsyncMock,
                return_value = strict_ads,
            ) as fetch_mock,
            patch(
                "kleinanzeigen_bot.publishing_workflow.publish_ad",
                new_callable = AsyncMock,
                return_value = (12, "ad.yaml"),
            ) as publish_mock,
            patch.object(test_bot, "web_await", new_callable = AsyncMock, return_value = True),
            patch("kleinanzeigen_bot.delete_flow.delete_ad", new_callable = AsyncMock),
        ):
            await test_bot.publish_ads([(ad_file, ad_cfg, ad_cfg_orig)])

            fetch_mock.assert_awaited_once_with(test_bot, test_bot.root_url, strict = True)
            assert publish_mock.await_count == 1
            assert publish_mock.call_args.args[4] == strict_ads
            assert publish_mock.call_args.kwargs["known_published_ad_ids"] == frozenset({10, 11})

            summary = [record for record in caplog.records if "DONE:" in record.getMessage()]
            assert any("DONE: (Re-)published 1" in record.getMessage() for record in summary)

    @pytest.mark.asyncio
    async def test_publish_ads_fails_closed_when_strict_published_ads_fetch_fails_for_id_less_candidates(
        self,
        test_bot:KleinanzeigenBot,
        base_ad_config:dict[str, Any],
        caplog:pytest.LogCaptureFixture,
    ) -> None:
        """Publishing fails closed when strict published-ads fetch fails for ID-less candidates."""
        test_bot.config.publishing.delete_old_ads = "BEFORE_PUBLISH"
        test_bot.config.publishing.delete_old_ads_by_title = True

        ad_cfg = Ad.model_validate(base_ad_config)
        ad_cfg_orig = copy.deepcopy(base_ad_config)
        ad_file = "ad.yaml"

        with (
            patch(
                "kleinanzeigen_bot.published_ads.fetch_published_ads",
                new_callable = AsyncMock,
                side_effect = [PublishedAdsFetchIncompleteError("incomplete published-ad fetch"), []],
            ) as fetch_mock,
            patch("kleinanzeigen_bot.publishing_workflow.publish_ad", new_callable = AsyncMock) as publish_mock,
            patch.object(test_bot, "web_sleep", new_callable = AsyncMock) as sleep_mock,
            patch.object(test_bot, "web_await", new_callable = AsyncMock) as await_mock,
            patch("kleinanzeigen_bot.delete_flow.delete_ad", new_callable = AsyncMock) as delete_mock,
            caplog.at_level(logging.INFO),
        ):
            with pytest.raises(AdBatchError, match = "Failed to publish 1 ad"):
                await test_bot.publish_ads([(ad_file, ad_cfg, ad_cfg_orig)])

            assert fetch_mock.await_count == 2
            publish_mock.assert_not_awaited()
            sleep_mock.assert_not_awaited()
            await_mock.assert_not_awaited()
            delete_mock.assert_not_awaited()

            summary = [record for record in caplog.records if "DONE:" in record.getMessage()]
            assert any("DONE: (Re-)published 0 ads (1 failed)" in record.getMessage() for record in summary)

    @pytest.mark.asyncio
    async def test_publish_ads_keep_old_falls_back_when_strict_recovery_snapshot_fails(
        self,
        test_bot:KleinanzeigenBot,
        base_ad_config:dict[str, Any],
    ) -> None:
        """Keep-old strategy falls back when strict recovery snapshot fetching fails."""
        test_bot.config.publishing.delete_old_ads = "BEFORE_PUBLISH"
        test_bot.config.publishing.delete_old_ads_by_title = True
        test_bot.keep_old_ads = True

        ad_cfg = Ad.model_validate(base_ad_config)
        ad_cfg_orig = copy.deepcopy(base_ad_config)
        ad_file = "ad.yaml"
        published_ads = [{"id": 10, "state": "active"}]

        with (
            patch(
                "kleinanzeigen_bot.published_ads.fetch_published_ads",
                new_callable = AsyncMock,
                side_effect = [PublishedAdsFetchIncompleteError("incomplete published-ad fetch"), published_ads],
            ) as fetch_mock,
            patch("kleinanzeigen_bot.publishing_workflow.publish_ad", new_callable = AsyncMock, return_value = (12345, "ad.yaml")) as publish_mock,
            patch.object(test_bot, "web_await", new_callable = AsyncMock, return_value = True),
            patch("kleinanzeigen_bot.delete_flow.delete_ad", new_callable = AsyncMock) as delete_mock,
        ):
            await test_bot.publish_ads([(ad_file, ad_cfg, ad_cfg_orig)])

            fetch_mock.assert_has_awaits([
                call(test_bot, test_bot.root_url, strict = True),
                call(test_bot, test_bot.root_url),
            ])
            publish_mock.assert_awaited_once()
            assert publish_mock.call_args.args[4] == published_ads
            assert publish_mock.call_args.kwargs["known_published_ad_ids"] is None
            delete_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_update_ads_persistence_failure_is_not_retried_and_still_processes_next_ad(
        self,
        test_bot:KleinanzeigenBot,
        base_ad_config:dict[str, Any],
    ) -> None:
        """Persistence failures are not retried and the next ad is still processed."""
        ad_one = build_update_ad(base_ad_config, 401, "Persistence Error Update")
        ad_two = build_update_ad(base_ad_config, 402, "Healthy Update")

        async def publish_side_effect(
            _web:Any,
            _ad_file:str,
            ad_cfg:Ad,
            _ad_cfg_orig:dict[str, Any],
            _published_ads:list[dict[str, Any]],
            _mode:AdUpdateStrategy,
            **kwargs:Any,
        ) -> None:
            if ad_cfg.id == 401:
                raise PostPublishPersistenceError(
                    ad_id = 401,
                    ad_title = ad_cfg.title,
                    original = RuntimeError("disk full"),
                )

        with (
            patch(
                "kleinanzeigen_bot.published_ads.fetch_published_ads",
                new_callable = AsyncMock,
                return_value = build_published_ads((401, "active"), (402, "active")),
            ),
            patch(
                "kleinanzeigen_bot.publishing_workflow.publish_ad",
                new_callable = AsyncMock,
                side_effect = publish_side_effect,
            ) as publish_mock,
            patch.object(test_bot, "_capture_publish_error_diagnostics_if_enabled", new_callable = AsyncMock) as capture_mock,
            patch.object(test_bot, "web_sleep", new_callable = AsyncMock) as sleep_mock,
            patch.object(test_bot, "web_await", new_callable = AsyncMock, return_value = True) as web_await_mock,
        ):
            with pytest.raises(AdBatchError, match = "Failed to update 1 ad"):
                await test_bot.update_ads([ad_one, ad_two])

            assert publish_mock.await_count == 2
            sleep_mock.assert_not_awaited()
            web_await_mock.assert_awaited_once()
            capture_mock.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("mode", "expected_path"),
        [
            (AdUpdateStrategy.REPLACE, "/p-anzeige-aufgeben-schritt2.html"),
            (AdUpdateStrategy.MODIFY, "/p-anzeige-bearbeiten.html?adId=12345"),
        ],
        ids = ["replace", "modify"],
    )
    @pytest.mark.parametrize("published_count", [0, 11])
    async def test_publish_ad_keeps_pre_submit_timeouts_retryable(
        self,
        test_bot:KleinanzeigenBot,
        base_ad_config:dict[str, Any],
        mode:AdUpdateStrategy,
        expected_path:str,
        published_count:int,
    ) -> None:
        """Timeouts before submit boundary should remain plain retryable failures and force reload."""
        ad_cfg = Ad.model_validate(base_ad_config | {"id": 12345, "shipping_type": "NOT_APPLICABLE", "price_type": "NOT_APPLICABLE"})
        ad_cfg_orig = copy.deepcopy(base_ad_config)
        expected_url = f"{test_bot.root_url}{expected_path}"
        test_bot.keep_old_ads = True

        with (
            patch.object(test_bot, "web_open", new_callable = AsyncMock) as web_open_mock,
            patch.object(test_bot, "dismiss_consent_banner", new_callable = AsyncMock),
            patch("kleinanzeigen_bot.publishing_workflow.open_ad_for_edit", new_callable = AsyncMock) as edit_mock,
            patch("kleinanzeigen_bot.publishing_form.set_category", new_callable = AsyncMock, side_effect = TimeoutError("image upload timeout")),
            pytest.raises(TimeoutError, match = "image upload timeout"),
        ):
            await test_bot.publish_ad("ad.yaml", ad_cfg, ad_cfg_orig, build_published_ads(*[(i, "ACTIVE") for i in range(published_count)]), mode)

        if mode == AdUpdateStrategy.MODIFY:
            edit_mock.assert_awaited_once_with(test_bot, root_url = test_bot.root_url, ad_id = ad_cfg.id, max_pages = max(10, published_count))
            web_open_mock.assert_not_awaited()
        else:
            web_open_mock.assert_awaited_once_with(expected_url, reload_if_already_open = True)


class TestDisplayCounterProgression:
    """Regression tests for issue #977: progress counter must increment for every ad, including skipped ones."""

    @pytest.mark.asyncio
    async def test_publish_ads_counter_progression_with_paused_ads(
        self, test_bot:KleinanzeigenBot, base_ad_config:dict[str, Any], caplog:pytest.LogCaptureFixture
    ) -> None:
        """Display counter must advance for paused ads, and only non-paused ads are published."""
        ad_cfgs = [
            build_update_ad(base_ad_config, 101, "Paused Ad 1"),
            build_update_ad(base_ad_config, 102, "Active Ad 102"),
            build_update_ad(base_ad_config, 103, "Paused Ad 2"),
        ]
        published_ads = build_published_ads((101, "paused"), (102, "active"), (103, "paused"))

        with (
            caplog.at_level(logging.INFO),
            patch("kleinanzeigen_bot.published_ads.fetch_published_ads", new_callable = AsyncMock, return_value = published_ads),
            patch("kleinanzeigen_bot.publishing_workflow.publish_ad", new_callable = AsyncMock, return_value = (12345, "ad.yaml")) as publish_mock,
            patch.object(test_bot, "web_await", new_callable = AsyncMock, return_value = True),
        ):
            await test_bot.publish_ads(ad_cfgs)

        processing = [r for r in caplog.records if r.message.startswith("Processing")]
        assert len(processing) == 3
        assert "1/3" in processing[0].message
        assert "2/3" in processing[1].message
        assert "3/3" in processing[2].message

        skip_msgs = [r for r in caplog.records if "Skipping because ad is reserved" in r.message]
        assert len(skip_msgs) == 2

        publish_mock.assert_awaited_once()
        assert publish_mock.call_args.args[2].id == 102

        summary = [r for r in caplog.records if "DONE:" in r.message]
        assert any("1 ad" in r.message for r in summary)

    @pytest.mark.asyncio
    async def test_update_ads_counter_progression_with_paused_ads(
        self, test_bot:KleinanzeigenBot, base_ad_config:dict[str, Any], caplog:pytest.LogCaptureFixture
    ) -> None:
        """Display counter must advance for paused ads, and only non-paused ads are updated."""
        ad_cfgs = [
            build_update_ad(base_ad_config, 201, "Paused Ad 1"),
            build_update_ad(base_ad_config, 202, "Active Ad 202"),
            build_update_ad(base_ad_config, 203, "Paused Ad 2"),
        ]
        published_ads = build_published_ads((201, "paused"), (202, "active"), (203, "paused"))

        with (
            caplog.at_level(logging.INFO),
            patch("kleinanzeigen_bot.published_ads.fetch_published_ads", new_callable = AsyncMock, return_value = published_ads),
            patch("kleinanzeigen_bot.publishing_workflow.publish_ad", new_callable = AsyncMock) as publish_mock,
            patch.object(test_bot, "web_sleep", new_callable = AsyncMock),
            patch.object(test_bot, "web_await", new_callable = AsyncMock, return_value = True),
        ):
            await test_bot.update_ads(ad_cfgs)

        processing = [r for r in caplog.records if r.message.startswith("Processing")]
        assert len(processing) == 3
        assert "1/3" in processing[0].message
        assert "2/3" in processing[1].message
        assert "3/3" in processing[2].message

        skip_msgs = [r for r in caplog.records if "Skipping because ad is reserved" in r.message]
        assert len(skip_msgs) == 2

        publish_mock.assert_awaited_once()
        assert publish_mock.call_args.args[2].id == 202

        summary = [r for r in caplog.records if "DONE:" in r.message]
        assert any("1 ad" in r.message for r in summary)

    @pytest.mark.asyncio
    async def test_update_ads_counter_includes_not_found_ads(
        self, test_bot:KleinanzeigenBot, base_ad_config:dict[str, Any], caplog:pytest.LogCaptureFixture
    ) -> None:
        """Display counter must advance even for ads not found in published ads."""
        ad_cfgs = [
            build_update_ad(base_ad_config, 301, "Not Found Ad"),
            build_update_ad(base_ad_config, 302, "Active Ad 302"),
        ]
        published_ads = build_published_ads((302, "active"))

        with (
            caplog.at_level(logging.INFO),
            patch("kleinanzeigen_bot.published_ads.fetch_published_ads", new_callable = AsyncMock, return_value = published_ads),
            patch("kleinanzeigen_bot.publishing_workflow.publish_ad", new_callable = AsyncMock) as publish_mock,
            patch.object(test_bot, "web_sleep", new_callable = AsyncMock),
            patch.object(test_bot, "web_await", new_callable = AsyncMock, return_value = True),
        ):
            await test_bot.update_ads(ad_cfgs)

        processing = [r for r in caplog.records if r.message.startswith("Processing")]
        assert len(processing) == 2
        assert "1/2" in processing[0].message
        assert "2/2" in processing[1].message
        assert "Not Found Ad" in processing[0].message

        skip_msgs = [r for r in caplog.records if "SKIPPED" in r.message and "not found" in r.message]
        assert len(skip_msgs) == 1

        publish_mock.assert_awaited_once()
        assert publish_mock.call_args.args[2].id == 302


class TestKleinanzeigenBotDiagnostics:
    @pytest.fixture
    def diagnostics_ad_config(self) -> dict[str, Any]:
        return {
            "active": True,
            "type": "OFFER",
            "title": "Test ad title",
            "description": "Test description",
            "category": "161/176/sonstige",
            "price_type": "NEGOTIABLE",
            "shipping_type": "PICKUP",
            "sell_directly": False,
            "contact": {
                "name": "Tester",
                "zipcode": "12345",
            },
            "republication_interval": 7,
        }

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_publish_ads_captures_diagnostics_on_failures(
        self,
        test_bot:KleinanzeigenBot,
        tmp_path:Path,
        diagnostics_ad_config:dict[str, Any],
    ) -> None:
        """Ensure publish failures capture diagnostics artifacts."""
        log_file_path = tmp_path / "test.log"
        log_file_path.write_text("Test log content\n", encoding = "utf-8")
        test_bot.log_file_path = str(log_file_path)

        test_bot.config.diagnostics = DiagnosticsConfig.model_validate({"capture_on": {"publish": True}, "output_dir": str(tmp_path)})

        page = MagicMock()
        page.save_screenshot = AsyncMock()
        page.get_content = AsyncMock(return_value = "<html></html>")
        page.sleep = AsyncMock()
        page.url = "https://example.com/fail"
        test_bot.page = page

        ad_cfg = Ad.model_validate(diagnostics_ad_config)
        ad_cfg_orig = copy.deepcopy(diagnostics_ad_config)
        ad_file = str(tmp_path / "ad_000001_Test.yml")
        ads_response = {"content": json.dumps({"ads": [], "paging": {"pageNum": 1, "last": 1}})}

        with (
            patch.object(test_bot, "web_request", new_callable = AsyncMock, return_value = ads_response),
            patch("kleinanzeigen_bot.publishing_workflow.publish_ad", new_callable = AsyncMock, side_effect = TimeoutError("boom")),
            pytest.raises(AdBatchError, match = "Failed to publish 1 ad"),
        ):
            await test_bot.publish_ads([(ad_file, ad_cfg, ad_cfg_orig)])

        expected_retries = SUBMISSION_MAX_RETRIES
        assert page.save_screenshot.await_count == expected_retries
        assert page.get_content.await_count == expected_retries
        entries = os.listdir(tmp_path)
        html_files = [name for name in entries if fnmatch.fnmatch(name, "publish_error_*_attempt*_ad_000001_Test.html")]
        json_files = [name for name in entries if fnmatch.fnmatch(name, "publish_error_*_attempt*_ad_000001_Test.json")]
        assert len(html_files) == expected_retries
        assert len(json_files) == expected_retries

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_publish_ads_captures_log_copy_when_enabled(
        self,
        test_bot:KleinanzeigenBot,
        tmp_path:Path,
        diagnostics_ad_config:dict[str, Any],
    ) -> None:
        """Ensure publish failures copy log file when capture_log_copy is enabled."""
        log_file_path = tmp_path / "test.log"
        log_file_path.write_text("Test log content\n", encoding = "utf-8")
        test_bot.log_file_path = str(log_file_path)

        test_bot.config.diagnostics = DiagnosticsConfig.model_validate({"capture_on": {"publish": True}, "capture_log_copy": True, "output_dir": str(tmp_path)})

        page = MagicMock()
        page.save_screenshot = AsyncMock()
        page.get_content = AsyncMock(return_value = "<html></html>")
        page.sleep = AsyncMock()
        page.url = "https://example.com/fail"
        test_bot.page = page

        ad_cfg = Ad.model_validate(diagnostics_ad_config)
        ad_cfg_orig = copy.deepcopy(diagnostics_ad_config)
        ad_file = str(tmp_path / "ad_000001_Test.yml")
        ads_response = {"content": json.dumps({"ads": [], "paging": {"pageNum": 1, "last": 1}})}

        with (
            patch.object(test_bot, "web_request", new_callable = AsyncMock, return_value = ads_response),
            patch("kleinanzeigen_bot.publishing_workflow.publish_ad", new_callable = AsyncMock, side_effect = TimeoutError("boom")),
            pytest.raises(AdBatchError, match = "Failed to publish 1 ad"),
        ):
            await test_bot.publish_ads([(ad_file, ad_cfg, ad_cfg_orig)])

        entries = os.listdir(tmp_path)
        log_files = [name for name in entries if fnmatch.fnmatch(name, "publish_error_*_attempt*_ad_000001_Test.log")]
        assert len(log_files) == SUBMISSION_MAX_RETRIES

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_publish_ads_does_not_capture_diagnostics_when_disabled(
        self,
        test_bot:KleinanzeigenBot,
        tmp_path:Path,
        diagnostics_ad_config:dict[str, Any],
    ) -> None:
        """Ensure diagnostics are not captured when disabled."""
        test_bot.config.diagnostics = DiagnosticsConfig.model_validate({"capture_on": {"publish": False}, "output_dir": str(tmp_path)})

        page = MagicMock()
        page.save_screenshot = AsyncMock()
        page.get_content = AsyncMock(return_value = "<html></html>")
        page.sleep = AsyncMock()
        page.url = "https://example.com/fail"
        test_bot.page = page

        ad_cfg = Ad.model_validate(diagnostics_ad_config)
        ad_cfg_orig = copy.deepcopy(diagnostics_ad_config)
        ad_file = str(tmp_path / "ad_000001_Test.yml")

        with (
            patch.object(
                test_bot,
                "web_request",
                new_callable = AsyncMock,
                return_value = {"content": json.dumps({"ads": [], "paging": {"pageNum": 1, "last": 1}})},
            ),
            patch("kleinanzeigen_bot.publishing_workflow.publish_ad", new_callable = AsyncMock, side_effect = TimeoutError("boom")),
            pytest.raises(AdBatchError, match = "Failed to publish 1 ad"),
        ):
            await test_bot.publish_ads([(ad_file, ad_cfg, ad_cfg_orig)])

        page.save_screenshot.assert_not_called()
        page.get_content.assert_not_called()
        entries = os.listdir(tmp_path)
        html_files = [name for name in entries if fnmatch.fnmatch(name, "publish_error_*_attempt*_ad_000001_Test.html")]
        json_files = [name for name in entries if fnmatch.fnmatch(name, "publish_error_*_attempt*_ad_000001_Test.json")]
        assert not html_files
        assert not json_files


class TestPublishAdPostSubmitUncertainty:
    """Post-submit uncertainty tests for publish_ad, moved from TestKleinanzeigenBotBasics."""

    @staticmethod
    def _build_publish_ad_cfg(base_ad_config:dict[str, Any]) -> tuple[Ad, dict[str, Any]]:
        """Build ad config and original dict for publish_ad tests."""
        ad_cfg = Ad.model_validate(base_ad_config | {"id": 12345, "shipping_type": "NOT_APPLICABLE", "price_type": "NOT_APPLICABLE"})
        ad_cfg_orig = copy.deepcopy(base_ad_config)
        return ad_cfg, ad_cfg_orig

    @contextmanager
    def _mock_post_submit_dependencies(
        self,
        test_bot:KleinanzeigenBot,
        mock_page:MagicMock,
        *,
        web_await_side_effect:BaseException | None = None,
        web_execute_side_effect:list[Any] | None = None,
        redirect_recovery_return:int | None = None,
        redirect_recovery_side_effect:BaseException | None = None,
        mock_redirect_recovery:bool = True,
        include_success_mocks:bool = False,
    ) -> Generator[None, None, None]:
        """Mock all post-submit publish_ad dependencies for confirmation fallback tests.

        Parameters
        ----------
            web_await_side_effect: Exception to raise from web_await (simulates confirmation timeout).
            redirect_recovery_return: Return value for _try_recover_ad_id_from_redirect.
            redirect_recovery_side_effect: Exception to raise from _try_recover_ad_id_from_redirect.
            include_success_mocks: If True, also mock dicts.save_dict (for success-path tests).
        """
        test_bot.page = mock_page
        scripted_responses = iter(web_execute_side_effect) if web_execute_side_effect is not None else None

        def execute(script:str) -> Any:
            """Keep final-click responses separate from confirmation and referrer values."""
            if script == publishing_submission._submit_button_script("inspect"):
                return "submit"
            if script == publishing_submission._submit_button_script("submit"):
                return True
            if script == "({pageType: window.pageType, referrer: document.referrer})" or script == page_scripts.call("idless_success_page"):
                return None
            if script in {"document.referrer", "window.location.href", "[...document.querySelectorAll('script')].map(s => s.textContent).join('\\n')"}:
                return next(scripted_responses) if scripted_responses is not None else None
            return None

        async def await_condition(condition:Any, **_:Any) -> Any:
            result = await condition()
            if not result:
                if web_await_side_effect is not None:
                    raise web_await_side_effect
                raise TimeoutError("confirmation not observed")
            return result

        common_patches:list[Any] = [
            patch("kleinanzeigen_bot.publishing_workflow.open_ad_for_edit", new_callable = AsyncMock),
            patch.object(test_bot, "web_open", new_callable = AsyncMock),
            patch.object(test_bot, "dismiss_consent_banner", new_callable = AsyncMock),
            patch("kleinanzeigen_bot.publishing_form.set_category", new_callable = AsyncMock),
            patch("kleinanzeigen_bot.publishing_form.set_pricing_fields", new_callable = AsyncMock),
            patch("kleinanzeigen_bot.publishing_form.set_special_attributes", new_callable = AsyncMock),
            patch("kleinanzeigen_bot.publishing_form.set_contact_fields", new_callable = AsyncMock),
            patch("kleinanzeigen_bot.captcha_flow.check_and_wait_for_captcha", new_callable = AsyncMock),
            patch.object(test_bot, "web_input", new_callable = AsyncMock),
            patch.object(test_bot, "web_probe", new_callable = AsyncMock, return_value = None),
            patch.object(test_bot, "web_click", new_callable = AsyncMock),
            patch.object(test_bot, "web_check", new_callable = AsyncMock, return_value = False),
            patch.object(test_bot, "web_execute", new_callable = AsyncMock, side_effect = execute),
            patch.object(test_bot, "web_find", new_callable = AsyncMock),
            patch.object(test_bot, "web_find_all", new_callable = AsyncMock, return_value = []),
            patch.object(test_bot, "_web_find_all_once", new_callable = AsyncMock, return_value = []),
            patch.object(
                test_bot, "web_await", new_callable = AsyncMock,
                side_effect = await_condition,
            ),
            patch.object(test_bot, "web_sleep", new_callable = AsyncMock),
        ]

        if mock_redirect_recovery:
            common_patches.append(
                patch(
                    "kleinanzeigen_bot.publishing_submission._try_recover_ad_id_from_redirect",
                    new_callable = AsyncMock,
                    return_value = redirect_recovery_return,
                    side_effect = redirect_recovery_side_effect,
                ),
            )

        if include_success_mocks:
            common_patches.append(patch("kleinanzeigen_bot.utils.dicts.save_dict"))

        with ExitStack() as stack:
            for p in common_patches:
                stack.enter_context(p)
            yield

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "web_await_error",
        [TimeoutError("confirmation timeout"), ProtocolException(MagicMock(), "connection lost", 0)],
        ids = ["timeout", "protocol-exception"],
    )
    async def test_publish_ad_marks_post_submit_errors_as_uncertain(
        self,
        test_bot:KleinanzeigenBot,
        base_ad_config:dict[str, Any],
        mock_page:MagicMock,
        web_await_error:Exception,
    ) -> None:
        """Post-submit exceptions (TimeoutError, ProtocolException) should be converted to non-retryable uncertainty."""
        ad_cfg, ad_cfg_orig = self._build_publish_ad_cfg(base_ad_config)

        with (
            self._mock_post_submit_dependencies(test_bot, mock_page,
                                                web_await_side_effect = web_await_error,
                                                redirect_recovery_return = None),
            pytest.raises(PublishSubmissionUncertainError, match = "submission may have succeeded before failure"),
        ):
            await test_bot.publish_ad("ad.yaml", ad_cfg, ad_cfg_orig, [], AdUpdateStrategy.MODIFY)

    @pytest.mark.asyncio
    async def test_publish_ad_confirmation_fallback_from_referrer(
        self,
        test_bot:KleinanzeigenBot,
        base_ad_config:dict[str, Any],
        mock_page:MagicMock,
    ) -> None:
        """When confirmation URL polling times out, ad ID should be recovered from document.referrer."""
        ad_cfg, ad_cfg_orig = self._build_publish_ad_cfg(base_ad_config)

        with self._mock_post_submit_dependencies(
            test_bot, mock_page,
            web_await_side_effect = TimeoutError("confirmation timeout"),
            redirect_recovery_return = 99887766,
            include_success_mocks = True,
        ):
            await test_bot.publish_ad("ad.yaml", ad_cfg, ad_cfg_orig, [], AdUpdateStrategy.MODIFY)

        assert ad_cfg_orig["id"] == 99887766

    @pytest.mark.asyncio
    async def test_publish_ad_ignores_stale_referrer_after_timeout(
        self,
        test_bot:KleinanzeigenBot,
        base_ad_config:dict[str, Any],
        mock_page:MagicMock,
    ) -> None:
        """A stale pre-submit referrer must not recover the previous ad ID for a new publish attempt."""
        ad_cfg, ad_cfg_orig = self._build_publish_ad_cfg(base_ad_config)
        stale_confirmation_url = "https://www.kleinanzeigen.de/p-anzeige-aufgeben-bestaetigung.html?adId=99887766"

        with (
            self._mock_post_submit_dependencies(
                test_bot,
                mock_page,
                web_await_side_effect = TimeoutError("confirmation timeout"),
                web_execute_side_effect = [stale_confirmation_url, "https://www.kleinanzeigen.de/edit", stale_confirmation_url, "var x = 42;"],
                mock_redirect_recovery = False,
            ),
            patch("kleinanzeigen_bot.publishing_persistence.persist_published_ad") as mock_persist,
            pytest.raises(PublishSubmissionUncertainError, match = "submission may have succeeded before failure"),
        ):
            await test_bot.publish_ad("ad.yaml", ad_cfg, ad_cfg_orig, [], AdUpdateStrategy.MODIFY)

        mock_persist.assert_not_called()
        assert ad_cfg_orig["id"] is None

    @pytest.mark.asyncio
    async def test_publish_ad_retains_confirmation_when_redirect_happens_after_url_poll(
        self,
        test_bot:KleinanzeigenBot,
        base_ad_config:dict[str, Any],
        mock_page:MagicMock,
    ) -> None:
        """Persist the ID observed during polling even if the next URL read would redirect."""
        ad_cfg, ad_cfg_orig = self._build_publish_ad_cfg(base_ad_config)
        expected_hash = AdPartial.model_validate(ad_cfg_orig).update_content_hash().content_hash
        with self._mock_post_submit_dependencies(
            test_bot, mock_page,
            web_execute_side_effect = ["", "https://www.kleinanzeigen.de/p-anzeige-aufgeben-bestaetigung.html?adId=55667788"],
            include_success_mocks = True,
        ), patch("kleinanzeigen_bot.publishing_submission._try_recover_ad_id_from_redirect", new_callable = AsyncMock) as recovery:
            await test_bot.publish_ad("ad.yaml", ad_cfg, ad_cfg_orig, [], AdUpdateStrategy.MODIFY)

        assert ad_cfg_orig["id"] == 55667788
        assert ad_cfg_orig["updated_on"]
        assert ad_cfg_orig["content_hash"] == expected_hash
        recovery.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_publish_ad_confirmation_fallback_from_tracking_raises_uncertain_when_not_found(
        self,
        test_bot:KleinanzeigenBot,
        base_ad_config:dict[str, Any],
        mock_page:MagicMock,
    ) -> None:
        """When both confirmation URL polling and tracking fallback fail, PublishSubmissionUncertainError should be raised."""
        ad_cfg, ad_cfg_orig = self._build_publish_ad_cfg(base_ad_config)

        with (
            self._mock_post_submit_dependencies(test_bot, mock_page,
                                                web_await_side_effect = TimeoutError("confirmation timeout"),
                                                redirect_recovery_return = None),
            pytest.raises(PublishSubmissionUncertainError, match = "submission may have succeeded before failure"),
        ):
            await test_bot.publish_ad("ad.yaml", ad_cfg, ad_cfg_orig, [], AdUpdateStrategy.MODIFY)

    @pytest.mark.asyncio
    async def test_publish_ad_confirmation_fallback_helper_failure_still_raises_uncertain(
        self,
        test_bot:KleinanzeigenBot,
        base_ad_config:dict[str, Any],
        mock_page:MagicMock,
    ) -> None:
        """When the tracking fallback helper itself raises, it should not change retry behavior — PublishSubmissionUncertainError must still be raised."""
        ad_cfg, ad_cfg_orig = self._build_publish_ad_cfg(base_ad_config)

        with (
            self._mock_post_submit_dependencies(test_bot, mock_page,
                                                web_await_side_effect = TimeoutError("confirmation timeout"),
                                                redirect_recovery_side_effect = RuntimeError("browser disconnected")),
            pytest.raises(PublishSubmissionUncertainError, match = "submission may have succeeded before failure"),
        ):
            await test_bot.publish_ad("ad.yaml", ad_cfg, ad_cfg_orig, [], AdUpdateStrategy.MODIFY)


class TestWantedShippingSelection:
    """Orchestration seam test for WANTED shipping delegation.

    Verifies that ``publish_ad`` / ``fill_ad_form`` delegates to
    ``kleinanzeigen_bot.publishing_form.set_shipping_form(self, ad_cfg, mode)``
    with the expected bot/ad/mode arguments. Does not validate selector labels
    or error behavior — those are covered by ``tests/unit/test_publishing_form.py``.
    """

    @pytest.mark.asyncio
    async def test_publish_ad_delegates_to_set_shipping_form(
        self,
        test_bot:KleinanzeigenBot,
        base_ad_config:dict[str, Any],
        mock_page:MagicMock,
        tmp_path:Path,
    ) -> None:
        """``publish_ad`` must delegate the shipping step to ``set_shipping_form``."""
        test_bot.page = mock_page
        test_bot.page.url = "https://www.kleinanzeigen.de/p-anzeige-aufgeben-bestaetigung.html?adId=12345"

        ad_cfg = Ad.model_validate(
            base_ad_config
            | {
                "type": "WANTED",
                "shipping_type": "SHIPPING",
                "shipping_options": [],
                "price_type": "NOT_APPLICABLE",
                "price": None,
            }
        )
        ad_cfg_orig = ad_cfg.model_dump()
        ad_file = str(tmp_path / "ad.yaml")

        async def execute_side_effect(script:str) -> Any:
            """Async side effect for mocking web_execute calls."""
            if "window.location.href" in script:
                return test_bot.page.url
            # _click_submit_button uses JS to find and click the <button>;
            # return True so the click is considered successful.
            if script in {publishing_submission._submit_button_script("inspect"), publishing_submission._submit_button_script("submit")}:
                return True
            return None

        with (
            patch.object(test_bot, "web_open", new_callable = AsyncMock),
            patch.object(test_bot, "dismiss_consent_banner", new_callable = AsyncMock),
            patch("kleinanzeigen_bot.publishing_form.set_category", new_callable = AsyncMock),
            patch("kleinanzeigen_bot.publishing_form.set_pricing_fields", new_callable = AsyncMock),
            patch("kleinanzeigen_bot.publishing_form.set_special_attributes", new_callable = AsyncMock),
            patch("kleinanzeigen_bot.publishing_form.set_shipping_form", new_callable = AsyncMock) as mock_set_shipping_form,
            patch("kleinanzeigen_bot.publishing_form.set_contact_fields", new_callable = AsyncMock),
            patch("kleinanzeigen_bot.publishing_form.fill_image_section", new_callable = AsyncMock),
            patch.object(test_bot, "web_set_input_value", new_callable = AsyncMock),
            patch("kleinanzeigen_bot.captcha_flow.check_and_wait_for_captcha", new_callable = AsyncMock),
            patch.object(test_bot, "web_probe", new_callable = AsyncMock, return_value = None),
            patch.object(test_bot, "_web_find_all_once", new_callable = AsyncMock, return_value = []),
            patch.object(test_bot, "web_scroll_page_down", new_callable = AsyncMock),
            patch.object(test_bot, "web_sleep", new_callable = AsyncMock),
            patch.object(test_bot, "web_await", new_callable = AsyncMock, side_effect = _await_condition),
            patch.object(test_bot, "web_execute", side_effect = execute_side_effect),
            patch.object(test_bot, "web_check", new_callable = AsyncMock),
            patch.object(test_bot, "web_click", new_callable = AsyncMock),
            patch.object(test_bot, "web_find", new_callable = AsyncMock),
        ):
            await test_bot.publish_ad(ad_file, ad_cfg, ad_cfg_orig, [], AdUpdateStrategy.REPLACE)

        mock_set_shipping_form.assert_awaited_once_with(test_bot, ad_cfg, AdUpdateStrategy.REPLACE)


class TestAutoPriceReductionDispatch:
    """Price reduction dispatch tests across REPLACE and MODIFY modes."""

    @pytest.fixture(autouse = True)
    def mock_edit_navigation(self) -> Iterator[None]:
        """Isolate price reduction dispatch from browser navigation."""
        with patch("kleinanzeigen_bot.publishing_workflow.open_ad_for_edit", new_callable = AsyncMock):
            yield

    @pytest.mark.asyncio
    async def test_auto_price_reduction_conditional_on_mode_and_on_update(
        self, test_bot:KleinanzeigenBot, base_ad_config:dict[str, Any], tmp_path:Path
    ) -> None:
        """Test price reduction dispatch across REPLACE and MODIFY modes.

        - REPLACE mode always calls apply_auto_price_reduction.
        - MODIFY mode with on_update=false still calls it for restore-first (no cycle advance).
        - MODIFY mode with on_update=true calls it with full evaluation and cycle advance.
        """
        # Shared ad config with auto price reduction enabled
        ad_cfg = Ad.model_validate(
            base_ad_config
            | {
                "id": 12345,
                "price": 200,
                "auto_price_reduction": {"enabled": True, "strategy": "FIXED", "amount": 50, "min_price": 50, "delay_reposts": 0, "delay_days": 0},
                "repost_count": 1,
                "price_reduction_count": 0,
                "updated_on": "2024-01-01T00:00:00",
                "created_on": "2024-01-01T00:00:00",
            }
        )
        ad_cfg.update_content_hash()
        ad_cfg_orig = ad_cfg.model_dump()

        mock_response = {"statusCode": 200, "statusMessage": "OK", "content": "{}"}

        async def mock_web_execute_price_reduction(script:str) -> Any:
            """Return explicit button acknowledgement and stable confirmation data."""
            if script == publishing_submission._submit_button_script("inspect"):
                return "submit"
            if script == publishing_submission._submit_button_script("submit"):
                return True
            if "window.location.href" in script:
                return "https://www.kleinanzeigen.de/p-anzeige-aufgeben-bestaetigung.html?adId=12345"
            return mock_response

        async def mock_web_probe(selector_type:Any, selector_value:str, **_kwargs:Any) -> Any:
            return None

        with (
            patch("kleinanzeigen_bot.price_reduction.apply_auto_price_reduction") as mock_apply,
            patch("kleinanzeigen_bot.delete_flow.delete_ad", new_callable = AsyncMock),
            patch.object(test_bot, "web_probe", new_callable = AsyncMock, side_effect = mock_web_probe),
            patch.object(test_bot, "web_find", new_callable = AsyncMock),
            patch.object(test_bot, "web_input", new_callable = AsyncMock),
            patch.object(test_bot, "web_click", new_callable = AsyncMock),
            patch.object(test_bot, "web_open", new_callable = AsyncMock),
            patch.object(test_bot, "web_select", new_callable = AsyncMock),
            patch.object(test_bot, "web_check", new_callable = AsyncMock, return_value = False),
            patch.object(test_bot, "web_await", new_callable = AsyncMock, side_effect = _await_condition),
            patch.object(test_bot, "web_sleep", new_callable = AsyncMock),
            patch.object(test_bot, "web_execute", side_effect = mock_web_execute_price_reduction),
            patch.object(test_bot, "web_request", new_callable = AsyncMock, return_value = mock_response),
            patch.object(test_bot, "web_scroll_page_down", new_callable = AsyncMock),
            patch.object(test_bot, "web_find_all", new_callable = AsyncMock, return_value = []),
            patch.object(test_bot, "_web_find_all_once", new_callable = AsyncMock, return_value = []),
            patch("kleinanzeigen_bot.captcha_flow.check_and_wait_for_captcha", new_callable = AsyncMock),
            patch("kleinanzeigen_bot.publishing_form.set_contact_fields", new_callable = AsyncMock),
            patch("builtins.input", return_value = ""),
            patch("kleinanzeigen_bot.utils.misc.ainput", new_callable = AsyncMock, return_value = ""),
        ):
            test_bot.page = MagicMock()
            test_bot.page.url = "https://www.kleinanzeigen.de/p-anzeige-aufgeben-bestaetigung.html?adId=12345"
            test_bot.config.publishing.delete_old_ads = "BEFORE_PUBLISH"

            # --- REPLACE mode: always calls apply_auto_price_reduction ---
            await test_bot.publish_ad(str(tmp_path / "ad.yaml"), ad_cfg, ad_cfg_orig, [], AdUpdateStrategy.REPLACE)
            mock_apply.assert_called_once()
            assert mock_apply.call_args.kwargs["mode"] == AdUpdateStrategy.REPLACE

            # --- MODIFY mode with default config (on_update=false): still calls for restore-first ---
            mock_apply.reset_mock()
            await test_bot.publish_ad(str(tmp_path / "ad.yaml"), ad_cfg, ad_cfg_orig, [], AdUpdateStrategy.MODIFY)
            mock_apply.assert_called_once()
            assert mock_apply.call_args.kwargs["mode"] == AdUpdateStrategy.MODIFY

            # --- MODIFY mode with on_update=true: SHOULD call (new conditional behavior) ---
            mock_apply.reset_mock()
            ad_cfg.auto_price_reduction = AutoPriceReductionConfig(
                enabled = True,
                strategy = "FIXED",
                amount = 50,
                min_price = 50,
                delay_reposts = 0,
                delay_days = 0,
                on_update = True,
            )
            await test_bot.publish_ad(str(tmp_path / "ad.yaml"), ad_cfg, ad_cfg_orig, [], AdUpdateStrategy.MODIFY)
            mock_apply.assert_called_once()
            assert mock_apply.call_args.kwargs["mode"] == AdUpdateStrategy.MODIFY

    @pytest.mark.asyncio
    async def test_cross_drive_path_fallback_windows(
        self, test_bot:KleinanzeigenBot, base_ad_config:dict[str, Any]
    ) -> None:
        """Test that cross-drive path handling falls back to absolute path on Windows."""
        # Create ad config
        ad_cfg = Ad.model_validate(
            base_ad_config
            | {
                "updated_on": "2024-01-01T00:00:00",
                "created_on": "2024-01-01T00:00:00",
                "auto_price_reduction": {"enabled": True, "strategy": "FIXED", "amount": 10, "min_price": 50, "delay_reposts": 0, "delay_days": 0},
                "price": 100,
                "repost_count": 1,
                "price_reduction_count": 0,
            }
        )
        ad_cfg.update_content_hash()
        ad_cfg_orig = ad_cfg.model_dump()

        # Simulate Windows cross-drive scenario
        # Config on D:, ad file on C:
        test_bot.config_file_path = str(PureWindowsPath("D:\\project\\config.yaml"))
        ad_file = str(PureWindowsPath("C:\\temp\\test_ad.yaml"))

        # Create a sentinel exception to abort publish_ad early
        class _SentinelException(Exception):
            pass

        # Track what path argument __apply_auto_price_reduction receives
        recorded_path:list[str] = []

        def mock_apply_auto_price_reduction(
            ad_cfg:Ad,
            ad_cfg_orig:dict[str, Any],
            ad_file_relative:str,
            *,
            mode:AdUpdateStrategy = AdUpdateStrategy.REPLACE,
        ) -> None:
            _ = mode
            recorded_path.append(ad_file_relative)
            raise _SentinelException("Abort early for test")

        with (
            # Force PureWindowsPath so that the cross-drive relative_to raises
            # ValueError deterministically, even on non-Windows runners.
            patch("kleinanzeigen_bot.ad_state.Path", PureWindowsPath),
            patch("kleinanzeigen_bot.price_reduction.apply_auto_price_reduction", side_effect = mock_apply_auto_price_reduction),
            patch.object(test_bot, "web_open", new_callable = AsyncMock),
            patch("kleinanzeigen_bot.delete_flow.delete_ad", new_callable = AsyncMock),
        ):
            # Call publish_ad and expect sentinel exception
            try:
                await test_bot.publish_ad(ad_file, ad_cfg, ad_cfg_orig, [], AdUpdateStrategy.REPLACE)
                pytest.fail("Expected _SentinelException to be raised")
            except _SentinelException:
                # SentinelException is raised by mock_apply_auto_price_reduction
                # to abort publish_ad early after recording the path argument.
                pass  # No cleanup needed — the real workflow would continue here.

        # Verify the path argument is the absolute path (fallback behavior)
        assert len(recorded_path) == 1
        assert recorded_path[0] == ad_file, f"Expected absolute path fallback, got: {recorded_path[0]}"


@pytest.mark.asyncio
@pytest.mark.parametrize("found_page", [1, 2, 11, None])
async def test_open_ad_for_edit_uses_overview_clicks(test_bot:KleinanzeigenBot, found_page:int | None) -> None:
    """When the direct edit link shows no form, find the exact edit link across the overview pages."""
    edit_link = MagicMock()
    edit_link.click = AsyncMock()
    page = 0

    async def probe(selector_type:Any, selector_value:str, **_kwargs:Any) -> Any:
        if selector_type == By.ID:
            assert selector_value == "ad-title"
            return None  # the site refused the direct link
        assert selector_value == 'a[href="/p-anzeige-bearbeiten.html?adId=12345"]'
        return edit_link if page == found_page else None

    async def navigate(action:Any, *, open_page:bool, max_pages:int) -> bool:
        nonlocal page
        assert open_page is False
        assert max_pages == 11
        for page in range(1, max_pages + 1):
            if await action(page):
                return True
        return False

    steps:list[str] = []

    async def reset() -> None:
        steps.append("reset")

    async def click(*_args:Any, **_kwargs:Any) -> None:
        steps.append("click")

    with (
        patch.object(test_bot, "web_open", new_callable = AsyncMock) as open_mock,
        patch.object(test_bot, "dismiss_consent_banner", new_callable = AsyncMock),
        patch.object(test_bot, "reset_ad_overview_state", side_effect = reset),
        patch.object(test_bot, "web_click", new_callable = AsyncMock, side_effect = click) as click_mock,
        patch.object(test_bot, "web_probe", new_callable = AsyncMock, side_effect = probe),
        patch.object(test_bot, "navigate_paginated_ad_overview", new_callable = AsyncMock, side_effect = navigate),
    ):
        if found_page is None:
            with pytest.raises(TimeoutError, match = "12345"):
                await open_ad_for_edit(test_bot, root_url = test_bot.root_url, ad_id = 12345, max_pages = 11)
        else:
            await open_ad_for_edit(test_bot, root_url = test_bot.root_url, ad_id = 12345, max_pages = 11)

    assert open_mock.await_args_list == [
        call(f"{test_bot.root_url}/p-anzeige-bearbeiten.html?adId=12345", reload_if_already_open = True),
        call(test_bot.root_url, reload_if_already_open = True),
    ]
    # the stored overview page and search must be gone before the navigation click opens it (#1302)
    assert steps == ["reset", "click", "click"]
    assert click_mock.await_args_list == [
        call(By.ID, "nav-menu-item-my-ads"),
        call(By.CSS_SELECTOR, '#nav-sub-menu a[href="/m-meine-anzeigen.html"]'),
    ]
    assert edit_link.click.await_count == (0 if found_page is None else 1)


@pytest.mark.asyncio
async def test_open_ad_for_edit_falls_back_when_the_direct_link_times_out(test_bot:KleinanzeigenBot) -> None:
    """A TimeoutError on the direct edit link is treated as 'form not shown', so the overview fallback still runs."""
    async def timed_out_open(url:str, **_kwargs:Any) -> None:
        if "p-anzeige-bearbeiten" in url:
            raise TimeoutError

    with (
        patch.object(test_bot, "web_open", new_callable = AsyncMock, side_effect = timed_out_open) as open_mock,
        patch.object(test_bot, "dismiss_consent_banner", new_callable = AsyncMock),
        patch.object(test_bot, "reset_ad_overview_state", new_callable = AsyncMock) as reset_mock,
        patch.object(test_bot, "web_click", new_callable = AsyncMock) as click_mock,
        patch.object(test_bot, "web_probe", new_callable = AsyncMock, return_value = MagicMock()) as probe_mock,
        patch.object(test_bot, "navigate_paginated_ad_overview", new_callable = AsyncMock, return_value = True) as navigate_mock,
    ):
        await open_ad_for_edit(test_bot, root_url = test_bot.root_url, ad_id = 12345, max_pages = 11)

    open_mock.assert_awaited_with(test_bot.root_url, reload_if_already_open = True)
    probe_mock.assert_not_awaited()
    reset_mock.assert_awaited_once()
    click_mock.assert_awaited()
    navigate_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_open_ad_for_edit_uses_the_direct_link_when_the_form_shows(test_bot:KleinanzeigenBot) -> None:
    """The edit form reached by its link needs no walk through the ad overview."""
    with (
        patch.object(test_bot, "web_open", new_callable = AsyncMock) as open_mock,
        patch.object(test_bot, "dismiss_consent_banner", new_callable = AsyncMock),
        patch.object(test_bot, "reset_ad_overview_state", new_callable = AsyncMock) as reset_mock,
        patch.object(test_bot, "web_click", new_callable = AsyncMock) as click_mock,
        patch.object(test_bot, "web_probe", new_callable = AsyncMock, return_value = MagicMock()) as probe_mock,
        patch.object(test_bot, "navigate_paginated_ad_overview", new_callable = AsyncMock) as navigate_mock,
    ):
        await open_ad_for_edit(test_bot, root_url = test_bot.root_url, ad_id = 12345, max_pages = 11)

    open_mock.assert_awaited_once_with(f"{test_bot.root_url}/p-anzeige-bearbeiten.html?adId=12345", reload_if_already_open = True)
    probe_mock.assert_awaited_once_with(By.ID, "ad-title", timeout = test_bot.timeout("quick_dom"))
    reset_mock.assert_not_awaited()
    click_mock.assert_not_awaited()
    navigate_mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("package_selection", ["BASIS", "MANUAL"])
async def test_publish_ad_passes_configured_package_selection(
    test_bot:KleinanzeigenBot, base_ad_config:dict[str, Any], package_selection:Literal["BASIS", "MANUAL"], tmp_path:Path,
) -> None:
    """The publishing config reaches the submission boundary for new ads."""
    test_bot.config.publishing.package_selection = package_selection
    ad_cfg = Ad.model_validate(base_ad_config | {"id": None})
    ad_cfg_orig = ad_cfg.model_dump()
    ad_file = str(tmp_path / "ad.yaml")
    with (
        patch.object(test_bot, "web_open", new_callable = AsyncMock),
        patch.object(test_bot, "dismiss_consent_banner", new_callable = AsyncMock),
        patch("kleinanzeigen_bot.price_reduction.apply_auto_price_reduction"),
        patch("kleinanzeigen_bot.publishing_form.fill_ad_form", new_callable = AsyncMock),
        patch("kleinanzeigen_bot.publishing_submission.submit_and_confirm_ad", new_callable = AsyncMock,
              return_value = 12345) as submit,
        patch("kleinanzeigen_bot.publishing_persistence.persist_published_ad"),
    ):
        await test_bot.publish_ad(
            ad_file, ad_cfg, ad_cfg_orig, [], AdUpdateStrategy.REPLACE,
        )
    submit.assert_awaited_once_with(
        test_bot, ad_file, ad_cfg, AdUpdateStrategy.REPLACE,
        captcha_config = test_bot.config.captcha, root_url = test_bot.root_url,
        known_published_ad_ids = None, package_selection = package_selection,
    )


class TestCheckPublishingResult:
    """check_publishing_result must recognize the redesigned pages without waiting for legacy elements."""

    @staticmethod
    def _web(*, url:str = "https://www.kleinanzeigen.de/m-meine-anzeigen.html", idless:bool = False, page_type:str | None = None,
            referrer:str = "https://www.kleinanzeigen.de/p-anzeige-bearbeiten.html?adId=123") -> MagicMock:
        async def execute(script:str) -> Any:
            if script == "window.location.href":
                return url
            if "pageType" in script:
                return {"pageType": page_type, "referrer": referrer}
            return idless

        web = MagicMock()
        web.web_execute = AsyncMock(side_effect = execute)
        web.web_check = AsyncMock(return_value = False)
        return web

    @pytest.mark.asyncio
    async def test_confirmation_url_with_ad_id(self) -> None:
        web = self._web(url = "https://www.kleinanzeigen.de/p-anzeige-aufgeben-bestaetigung.html?adId=123&edited=true")
        assert await check_publishing_result(web) is True
        web.web_check.assert_not_called()

    @pytest.mark.asyncio
    async def test_idless_publish_success_page(self) -> None:
        web = self._web(idless = True)
        assert await check_publishing_result(web) is True
        web.web_check.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_success_page(self) -> None:
        web = self._web(page_type = "EditAdSuccess")
        assert await check_publishing_result(web, root_url = "https://www.kleinanzeigen.de", update_ad_id = 123) is True
        web.web_check.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_success_page_of_other_ad_is_not_success(self) -> None:
        web = self._web(page_type = "EditAdSuccess")
        assert await check_publishing_result(web, root_url = "https://www.kleinanzeigen.de", update_ad_id = 999) is False

    @pytest.mark.asyncio
    async def test_update_success_page_without_ad_binding_is_not_success(self) -> None:
        assert await check_publishing_result(self._web(page_type = "EditAdSuccess")) is False

    @pytest.mark.asyncio
    async def test_legacy_element_displayed(self) -> None:
        web = self._web()
        web.web_check = AsyncMock(side_effect = [True])
        assert await check_publishing_result(web) is True

    @pytest.mark.asyncio
    async def test_unrelated_page_is_not_success(self) -> None:
        assert await check_publishing_result(self._web()) is False
