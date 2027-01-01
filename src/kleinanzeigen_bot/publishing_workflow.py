# SPDX-FileCopyrightText: © Jens Bergmann and contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-ArtifactOfProjectHomePage: https://github.com/Second-Hand-Friends/kleinanzeigen-bot/
"""Orchestration for publishing and updating ads.

This module owns publish/update orchestration prelude and sequencing,
retry/uncertainty policy, delete-before/after-publish wiring, and the
post-submit publishing result check.

Does **not** own: form section details (:mod:`publishing_form`),
captcha mechanics (:mod:`captcha_flow`), submit/confirm/ad-id recovery
(:mod:`publishing_submission`), or YAML mutation/local path renaming
(:mod:`publishing_persistence`).
"""

import asyncio
import functools
import sys
from collections.abc import Awaitable, Callable, Collection
from gettext import gettext as _
from typing import Any, Final

from nodriver.core.connection import ProtocolException
from ruamel.yaml import YAML

from . import ad_state as _ad_state
from . import delete_flow, published_ads
from . import price_reduction as _price_reduction
from . import publishing_form as _publishing_form
from . import publishing_persistence as _publishing_persistence
from . import publishing_submission as _publishing_submission
from .model.ad_model import Ad, AdUpdateStrategy
from .model.config_model import Config
from .published_ads import PublishedAd, PublishedAdsFetchIncompleteError, ad_matches_id
from .utils import loggers as _loggers
from .utils.exceptions import (
    AdBatchError,
    AdFormValidationError,
    CategoryResolutionError,
    ManualPackageSelectionRequiredError,
    PageScriptError,
    PublishSubmissionUncertainError,
)
from .utils.i18n import pluralize
from .utils.web_scraping_mixin import By, Is, WebScrapingMixin

LOG = _loggers.get_logger(__name__)

SUBMISSION_MAX_RETRIES:Final[int] = 3


class PostPublishPersistenceError(RuntimeError):
    """Raised when local persistence fails after successful remote publish/update."""

    def __init__(self, *, ad_id:int | None, ad_title:str, original:Exception) -> None:
        self.ad_id = ad_id
        self.ad_title = ad_title
        super().__init__(f"Post-publish persistence failed for '{ad_title}' (ad ID {ad_id})")
        self.original = original


async def open_ad_for_edit(web:WebScrapingMixin, *, root_url:str, ad_id:int | None, max_pages:int = 10) -> None:
    """Open the edit form by its link; if the site does not show it, reach it through the site navigation
    (home → Meins → Meine Anzeigen → edit), which preserves the session context."""
    if ad_id is not None:
        try:
            await web.web_open(f"{root_url}/p-anzeige-bearbeiten.html?adId={ad_id}", reload_if_already_open = True)
            await web.dismiss_consent_banner()
            if await web.web_probe(By.ID, "ad-title", timeout = web.timeout("quick_dom")) is not None:
                LOG.info("Opened edit form for ad %s directly", ad_id)
                return
        except TimeoutError:
            LOG.info("Edit form for ad %s not shown on its direct link; using the ad overview", ad_id)
    await web.web_open(root_url, reload_if_already_open = True)
    await web.dismiss_consent_banner()
    # otherwise the overview reopens on the page and search left by the previous ad
    await web.reset_ad_overview_state()
    await web.web_click(By.ID, "nav-menu-item-my-ads")
    await web.web_click(By.CSS_SELECTOR, '#nav-sub-menu a[href="/m-meine-anzeigen.html"]')

    async def find_ad(_page_num:int) -> bool:
        edit_link = await web.web_probe(
            By.CSS_SELECTOR,
            f'a[href="/p-anzeige-bearbeiten.html?adId={ad_id}"]',
            timeout = web.timeout("quick_dom"),
        )
        if edit_link is None:
            return False
        await edit_link.click()
        return True

    if not await web.navigate_paginated_ad_overview(find_ad, open_page = False, max_pages = max_pages):
        raise TimeoutError(_("Could not reach edit form for ad %s through the ad overview") % ad_id)


async def check_publishing_result(web:WebScrapingMixin, *, root_url:str | None = None, update_ad_id:int | None = None) -> bool:
    """Check for publishing success (redesigned confirmation page or legacy checking-done / not-completed)."""
    # Check the cheap page-state signals first: web_check retries missing elements with backoff, and the
    # redesigned pages no longer render #checking-done / #not-completed, which made every wait run into the timeout.
    current_url = await web.web_execute("window.location.href")
    if isinstance(current_url, str) and "p-anzeige-aufgeben-bestaetigung.html?adId=" in current_url:
        return True
    if await _publishing_submission._is_idless_publish_success_page(web):  # noqa: SLF001
        return True
    # The native update success page counts only for the submitted ad (same binding as the update confirmation flow).
    if root_url is not None and await _publishing_submission._is_update_success_page(web, root_url = root_url, ad_id = update_ad_id):  # noqa: SLF001
        return True
    return await web.web_check(By.ID, "checking-done", Is.DISPLAYED) or await web.web_check(By.ID, "not-completed", Is.DISPLAYED)


async def delete_old_ad_if_needed(  # noqa: SLF001 — accessed by bot seam via publishing_workflow.delete_old_ad_if_needed
    web:WebScrapingMixin,
    ad_cfg:Ad,
    published_ads_list:list[PublishedAd],
    *,
    timing:str,
    keep_old_ads:bool,
    config:Config,
    root_url:str,
    known_published_ad_ids:Collection[int] | None = None,
    replacement_ad_id:int | None = None,
) -> bool:
    """Delete an old ad before or after (re-)publishing, depending on config.

    Returns whether the old ad is gone, i.e. a delete request was answered.

    Skips deletion when *keep_old_ads* is True or when the configured
    ``delete_old_ads`` timing does not match *timing*.

    Also skips deletion when *known_published_ad_ids* (a complete snapshot of
    the logged-in account's ads) does not contain the ad's ID, e.g. after the
    ad file was moved to another account. The server rejects such deletes.

    In ``AFTER_PUBLISH`` mode, deletion requires a distinct replacement ID
    confirmed active in the seller inventory. Title-based deletion is disabled.
    """
    if keep_old_ads:
        return False
    if config.publishing.delete_old_ads != timing:
        return False
    if ad_cfg.id is not None and known_published_ad_ids is not None and ad_cfg.id not in known_published_ad_ids:
        LOG.warning(
            "Skipping deletion of old ad %s for '%s': it is not listed in this account's ads.",
            ad_cfg.id, ad_cfg.title,
        )
        return False
    if (
        timing == "AFTER_PUBLISH"
        and ad_cfg.id is not None
        and not await _replacement_is_active(web, root_url, old_id = ad_cfg.id, new_id = replacement_ad_id)
    ):
        LOG.warning(
            "Keeping old ad %s for '%s': replacement ad %s is not confirmed active.",
            ad_cfg.id, ad_cfg.title, replacement_ad_id,
        )
        return False
    delete_old_ads_by_title = (
        config.publishing.delete_old_ads_by_title
        if timing == "BEFORE_PUBLISH" else False
    )
    result = await delete_flow.delete_ad(
        web = web, root_url = root_url,
        ad_cfg = ad_cfg,
        published_ads_list = published_ads_list,
        delete_old_ads_by_title = delete_old_ads_by_title,
    )
    return result.attempted


async def _replacement_is_active(
    web:WebScrapingMixin,
    root_url:str,
    *,
    old_id:int,
    new_id:int | None,
) -> bool:
    """Require positive seller inventory evidence before deleting the original."""
    if new_id is None or new_id == old_id:
        return False
    try:
        async with asyncio.timeout(web.effective_timeout("page_load")):
            ads = await published_ads.fetch_published_ads(web, root_url, strict = True, stop_after_ad_id = new_id)
    except (PublishedAdsFetchIncompleteError, TimeoutError, ProtocolException, PageScriptError, AssertionError):
        # web_request uses ensure() (AssertionError) for unexpected HTTP statuses; keep the original on fetch failure.
        return False
    matches = [ad for ad in ads if ad_matches_id(ad, new_id)]
    return len(matches) == 1 and matches[0].get("state") == "active"


async def publish_ad(
    web:WebScrapingMixin,
    ad_file:str,
    ad_cfg:Ad,
    ad_cfg_orig:dict[str, Any],
    published_ads_list:list[PublishedAd],
    mode:AdUpdateStrategy = AdUpdateStrategy.REPLACE,
    *,
    root_url:str,
    config:Config,
    keep_old_ads:bool,
    config_file_path:str,
    known_published_ad_ids:frozenset[int] | None = None,
    allow_inventory_recovery:bool = True,
) -> tuple[int, str]:
    """Publish or update an ad on Kleinanzeigen.

    Args:
        web: A WebScrapingMixin instance for browser interactions.
        ad_file: Path to the ad configuration YAML file.
        ad_cfg: The effective ad configuration with default values applied.
        ad_cfg_orig: The original ad config as present in the YAML file.
        published_ads_list: List of published ads from the API, used for
            deduplication and old ad deletion.
        mode: The ad editing strategy. REPLACE creates a new ad (full
            republish), MODIFY updates an existing ad in-place.
        root_url: Base Kleinanzeigen URL.
        config: Full application config.
        keep_old_ads: If True, skip old-ad deletion.
        config_file_path: Path to the config file (for relative path
            resolution).
        known_published_ad_ids: IDs from a complete pre-submit snapshot. ``None``
            disables ID-less publish recovery because ownership cannot be
            established safely.
        allow_inventory_recovery: Whether the baseline can still attribute a new ID to
            this submission. Disabling recovery does not weaken deletion guards.

    Returns:
        The resolved ID of the published or updated ad, and the path of its file after renaming.
    """
    old_ad_id = ad_cfg.id

    if mode == AdUpdateStrategy.REPLACE:
        await delete_old_ad_if_needed(
            web, ad_cfg, published_ads_list,
            timing = "BEFORE_PUBLISH",
            keep_old_ads = keep_old_ads,
            config = config,
            root_url = root_url,
            known_published_ad_ids = known_published_ad_ids,
        )

        # Apply auto price reduction in REPLACE mode (republish flow)
        _price_reduction.apply_auto_price_reduction(
            ad_cfg, ad_cfg_orig,
            _ad_state.relative_ad_path(ad_file, config_file_path),
            mode = AdUpdateStrategy.REPLACE,
        )

        LOG.info("Publishing ad '%s'...", ad_cfg.title)
        await web.web_open(f"{root_url}/p-anzeige-aufgeben-schritt2.html", reload_if_already_open = True)
    else:
        # Always run restore-first when enabled so previously applied reductions
        # are restored even when on_update is false.  The evaluator handles
        # the on_update guard internally (returns early without advancing).
        if ad_cfg.auto_price_reduction and ad_cfg.auto_price_reduction.enabled:
            _price_reduction.apply_auto_price_reduction(
                ad_cfg, ad_cfg_orig,
                _ad_state.relative_ad_path(ad_file, config_file_path),
                mode = AdUpdateStrategy.MODIFY,
            )

        LOG.info("Updating ad '%s'...", ad_cfg.title)
        # Each populated page contains at least one ad, so the complete API
        # listing supplies a sufficient bound without limiting updates to page 10.
        await open_ad_for_edit(web, root_url = root_url, ad_id = ad_cfg.id, max_pages = max(10, len(published_ads_list)))

    await web.dismiss_consent_banner()

    if _loggers.is_debug(LOG):
        LOG.debug(" -> effective ad meta:")
        YAML().dump(ad_cfg.model_dump(), sys.stdout)

    await _publishing_form.fill_ad_form(
        web, ad_file, ad_cfg, mode,
        ad_defaults = config.ad_defaults,
    )

    ad_id = await _publishing_submission.submit_and_confirm_ad(
        web, ad_file, ad_cfg, mode,
        captcha_config = config.captcha,
        root_url = root_url,
        package_selection = config.publishing.package_selection,
        known_published_ad_ids = known_published_ad_ids if allow_inventory_recovery else None,
    )

    # Remember the old ad before trying to delete it: if it has to stay online for now, a later run deletes it.
    awaits_deletion = (
        mode == AdUpdateStrategy.REPLACE
        and config.publishing.delete_old_ads == "AFTER_PUBLISH"
        and not keep_old_ads
        and old_ad_id != ad_id
        and (known_published_ad_ids is None or old_ad_id in known_published_ad_ids)
    )
    try:
        ad_file = _publishing_persistence.persist_published_ad(
            ad_file, ad_cfg, ad_cfg_orig, old_ad_id, ad_id, mode,
            config = config,
            replaced_id = old_ad_id if awaits_deletion else None,
        )
    except Exception as ex:
        LOG.error(  # noqa: G201 — must use .error(exc_info=True) for translation lookup
            "Post-publish persistence failed for '%s' (ad ID %s - ad is live on "
            "Kleinanzeigen but local YAML may be out of sync)",
            ad_cfg.title, ad_id, exc_info = True,
        )
        raise PostPublishPersistenceError(ad_id = ad_id, ad_title = ad_cfg.title, original = ex) from ex

    return ad_id, ad_file


async def save_ad_draft(web:WebScrapingMixin, ad_file:str, ad_cfg:Ad, *, root_url:str, config:Config) -> None:
    """Fill the ad creation form and save it as a Kleinanzeigen draft instead of publishing it.

    Unlike :func:`publish_ad`, this never deletes old ads, applies no price reduction
    and persists nothing to the ad YAML: a draft has no public ad ID, so a later
    ``publish`` still treats the ad as new.
    """
    LOG.info("Saving draft for ad '%s'...", ad_cfg.title)
    await web.web_open(f"{root_url}/p-anzeige-aufgeben-schritt2.html", reload_if_already_open = True)
    await web.dismiss_consent_banner()
    await _publishing_form.fill_ad_form(web, ad_file, ad_cfg, AdUpdateStrategy.REPLACE, ad_defaults = config.ad_defaults)
    await _publishing_submission.submit_draft(web, ad_cfg, captcha_config = config.captcha)


async def save_ad_drafts(
    web:WebScrapingMixin,
    ad_cfgs:list[tuple[str, Ad, dict[str, Any]]],
    *,
    root_url:str,
    config:Config,
) -> None:
    """Save new ads as drafts, one attempt each.

    There is deliberately no retry: after the click, a retry would create a duplicate draft.
    Ads that already have an ID are skipped, because a draft is always a new ad.
    """
    saved = 0
    failed = 0
    for idx, (ad_file, ad_cfg, _ad_cfg_orig) in enumerate(ad_cfgs, start = 1):
        LOG.info("Processing %s/%s: '%s' from [%s]...", idx, len(ad_cfgs), ad_cfg.title, ad_file)
        if ad_cfg.id is not None:
            LOG.info(" -> SKIPPED: drafts are only created for new ads, '%s' already has an id", ad_cfg.title)
            continue
        try:
            await save_ad_draft(web, ad_file, ad_cfg, root_url = root_url, config = config)
        except PublishSubmissionUncertainError as ex:
            failed += 1
            LOG.error("Draft for '%s' may have been saved (%s). Check your drafts before retrying.", ad_cfg.title, ex)
        except (TimeoutError, ProtocolException, AdFormValidationError) as ex:
            failed += 1
            LOG.error("Could not save draft for '%s': %s", ad_cfg.title, ex)
        else:
            saved += 1
            LOG.info(" -> SUCCESS: draft saved for '%s'", ad_cfg.title)

    LOG.info("############################################")
    if failed:
        LOG.info("DONE: saved %s (%s failed)", pluralize("draft", saved), failed)
    else:
        LOG.info("DONE: saved %s", pluralize("draft", saved))
    LOG.info("############################################")
    if failed:
        raise AdBatchError(_("Failed to save %s") % pluralize("draft", failed))


async def _fetch_published_ads_for_publish(
    web:WebScrapingMixin,
    root_url:str,
    config:Config,
    ad_cfgs:list[tuple[str, Ad, dict[str, Any]]],
    *,
    keep_old_ads:bool,
) -> tuple[list[PublishedAd], list[PublishedAd] | None, bool]:
    """Fetch published ads and a complete baseline for ownership-critical work.

    Returns:
        The ads used for matching, the complete pre-submit snapshot (or
        ``None`` when unavailable), and whether publishing must fail closed
        without that complete snapshot.
    """
    require_strict_fetch = (
        not keep_old_ads
        and config.publishing.delete_old_ads == "BEFORE_PUBLISH"
        and config.publishing.delete_old_ads_by_title
        and any(ad_cfg.id is None for _ad_file, ad_cfg, _ad_cfg_orig in ad_cfgs)
    )
    try:
        strict_published_ads_list = await published_ads.fetch_published_ads(
            web,
            root_url,
            strict = True,
        )
        published_ads_list = strict_published_ads_list
    except PublishedAdsFetchIncompleteError as ex:
        strict_published_ads_list = None
        if require_strict_fetch:
            LOG.error(
                "Skipping title-based publishes because full published-ad list could not "
                "be fetched before publish: %s",
                ex,
            )
        else:
            LOG.warning(
                "Complete published-ad snapshot unavailable; no-ID publish recovery is disabled: %s",
                ex,
            )
        published_ads_list = await published_ads.fetch_published_ads(web, root_url)

    return published_ads_list, strict_published_ads_list, require_strict_fetch


def _published_ad_ids(ads:list[PublishedAd]) -> set[int]:
    """Return parseable IDs from a complete published-ad snapshot."""
    result:set[int] = set()
    for published_ad in ads:
        raw_id = published_ad.get("id")
        if raw_id is None:
            continue
        try:
            result.add(int(raw_id))
        except (TypeError, ValueError):
            continue
    return result


def _report_batch_result(mode:AdUpdateStrategy, succeeded:int, failed:int) -> None:
    """Log the completed batch and propagate failures to the CLI exit handler."""
    LOG.info("############################################")
    if mode == AdUpdateStrategy.MODIFY:
        if failed:
            LOG.info("DONE: updated %s (%s failed)", pluralize("ad", succeeded), failed)
        else:
            LOG.info("DONE: updated %s", pluralize("ad", succeeded))
    elif failed:
        LOG.info("DONE: (Re-)published %s (%s failed)", pluralize("ad", succeeded), failed)
    else:
        LOG.info("DONE: (Re-)published %s", pluralize("ad", succeeded))
    LOG.info("############################################")
    if failed:
        if mode == AdUpdateStrategy.MODIFY:
            raise AdBatchError(_("Failed to update %s") % pluralize("ad", failed))
        raise AdBatchError(_("Failed to publish %s") % pluralize("ad", failed))


def _report_required_action(ad_title:str, exc:AdFormValidationError | ManualPackageSelectionRequiredError) -> None:
    """Explain the corrective action for a deterministic failure before final submission."""
    if isinstance(exc, ManualPackageSelectionRequiredError):
        LOG.error(
            "Manual package selection required for '%s': %s. Run in an interactive terminal "
            "or explicitly configure publishing.package_selection: BASIS.",
            ad_title, exc,
        )
    else:
        LOG.error("Form rejected for '%s': %s. Correct the ad configuration before retrying.", ad_title, exc)


async def _check_result_and_delete_old_ad(
    web:WebScrapingMixin,
    ad_file:str,
    ad_cfg:Ad,
    ad_cfg_orig:dict[str, Any],
    published_ads_list:list[PublishedAd],
    *,
    keep_old_ads:bool,
    config:Config,
    root_url:str,
    known_published_ad_ids:Collection[int] | None,
    replacement_ad_id:int,
) -> None:
    """Wait for the publishing result, then delete the old ad if its replacement is already active."""
    try:
        publish_timeout = web.timeout("publishing_result")
        await web.web_await(
            lambda: check_publishing_result(web),
            timeout = publish_timeout,
        )
    except TimeoutError:
        LOG.warning(
            " -> Could not confirm publishing for '%s', but ad may be online",
            ad_cfg.title,
        )

    old_ad_id = ad_cfg.id  # cleared by the deletion
    if await delete_old_ad_if_needed(
        web, ad_cfg, published_ads_list,
        timing = "AFTER_PUBLISH",
        keep_old_ads = keep_old_ads,
        config = config,
        root_url = root_url,
        known_published_ad_ids = known_published_ad_ids,
        replacement_ad_id = replacement_ad_id,
    ):
        remaining_ids = [ad_id for ad_id in ad_cfg_orig.get("replaced_ids") or [] if ad_id != old_ad_id]
        delete_flow.save_replaced_ids(ad_file, ad_cfg_orig, remaining_ids)


async def publish_ads(
    web:WebScrapingMixin,
    ad_cfgs:list[tuple[str, Ad, dict[str, Any]]],
    *,
    root_url:str,
    config:Config,
    keep_old_ads:bool,
    capture_diagnostics:Callable[..., Awaitable[None]] | None = None,
    config_file_path:str,
    replaced_ads:list[tuple[str, Ad, dict[str, Any]]] | None = None,
) -> None:
    """Publish multiple ads with retry and uncertainty handling.

    Args:
        web: A WebScrapingMixin instance for browser interactions.
        ad_cfgs: List of (ad_file, ad_cfg, ad_cfg_orig) tuples.
        root_url: Base Kleinanzeigen URL.
        config: Full application config.
        keep_old_ads: If True, skip old-ad deletion.
        capture_diagnostics: Optional async callable that captures publish
            error diagnostics. Expected signature:
            ``(ad_cfg, ad_cfg_orig, ad_file, attempt, exc)``.
        config_file_path: Path to the config file (for relative path
            resolution).
        replaced_ads: Local ads with ``replaced_ids``, i.e. with earlier versions
            to delete first if possible. Independent of *ad_cfgs*.
    """
    count = failed_count = 0
    max_retries = SUBMISSION_MAX_RETRIES
    published_ads_list, strict_published_ads_list, require_strict_fetch = await _fetch_published_ads_for_publish(
        web,
        root_url,
        config,
        ad_cfgs,
        keep_old_ads = keep_old_ads,
    )
    known_published_ad_ids = (
        _published_ad_ids(strict_published_ads_list)
        if strict_published_ads_list is not None
        else None
    )
    allow_inventory_recovery = True

    if replaced_ads and strict_published_ads_list is not None:
        await delete_flow.delete_replaced_ads(web, root_url, replaced_ads, strict_published_ads_list)
    if not ad_cfgs:
        return

    for idx, (ad_file, ad_cfg, ad_cfg_orig) in enumerate(ad_cfgs, start = 1):
        LOG.info("Processing %s/%s: '%s' from [%s]...", idx, len(ad_cfgs), ad_cfg.title, ad_file)

        published_ads_for_matching = (
            strict_published_ads_list
            if ad_cfg.id is None and strict_published_ads_list is not None
            else published_ads_list
        )

        if ad_cfg.id is None and strict_published_ads_list is None and require_strict_fetch:
            LOG.warning(
                "Skipping '%s' because strict published-ad fetch failed before publish. "
                "Retry by re-running the publish after transient API issues have resolved.",
                ad_cfg.title,
            )
            count += 1
            failed_count += 1
            continue

        if any(ad_matches_id(x, ad_cfg.id) and x.get("state") == "paused" for x in published_ads_for_matching):
            LOG.info("Skipping because ad is reserved")
            continue

        count += 1
        resolved_ad_id:int | None = None
        baseline_price = ad_cfg.price
        baseline_price_reduction_count = ad_cfg.price_reduction_count

        for attempt in range(1, max_retries + 1):
            try:
                # publish_ad mutates pricing fields before submit; reset them
                # so retries remain idempotent for a single eligible reduction cycle.
                ad_cfg.price = baseline_price
                ad_cfg.price_reduction_count = baseline_price_reduction_count
                resolved_ad_id, ad_file = await publish_ad(  # noqa: PLW2901 — publishing may rename the file
                    web, ad_file, ad_cfg, ad_cfg_orig,
                    published_ads_for_matching, AdUpdateStrategy.REPLACE,
                    root_url = root_url, config = config,
                    keep_old_ads = keep_old_ads,
                    config_file_path = config_file_path,
                    known_published_ad_ids = (
                        frozenset(known_published_ad_ids)
                        if known_published_ad_ids is not None
                        else None
                    ),
                    allow_inventory_recovery = allow_inventory_recovery,
                )
                if known_published_ad_ids is not None and isinstance(resolved_ad_id, int):
                    known_published_ad_ids.add(resolved_ad_id)
                break  # Publish succeeded, exit retry loop
            except asyncio.CancelledError:
                raise  # Respect task cancellation
            except CategoryResolutionError as ex:
                if capture_diagnostics:
                    await capture_diagnostics(ad_cfg, ad_cfg_orig, ad_file, attempt, ex)
                LOG.error(
                    "Category resolution failed for '%s': %s. Skipping ad (configuration error, no retry).",
                    ad_cfg.title, ex,
                )
                failed_count += 1
                break
            except (AdFormValidationError, ManualPackageSelectionRequiredError) as ex:
                if capture_diagnostics:
                    await capture_diagnostics(ad_cfg, ad_cfg_orig, ad_file, attempt, ex)
                _report_required_action(ad_cfg.title, ex)
                failed_count += 1
                break
            except PublishSubmissionUncertainError as ex:
                # Its unknown ID may appear later and be mistaken for another submission.
                allow_inventory_recovery = False
                if capture_diagnostics:
                    await capture_diagnostics(ad_cfg, ad_cfg_orig, ad_file, attempt, ex)
                LOG.warning(
                    "Attempt %s/%s for '%s' reached submit boundary but failed: %s. "
                    "Not retrying to prevent duplicate listings. Inventory-based ID recovery is disabled for the remaining batch.",
                    attempt, max_retries, ad_cfg.title, ex,
                )
                LOG.warning(
                    "Manual recovery required for '%s'. Check 'Meine Anzeigen' to "
                    "confirm whether the ad was posted.",
                    ad_cfg.title,
                )
                LOG.warning(
                    "If posted, sync local state with 'kleinanzeigen-bot download "
                    "--ads=new' or 'kleinanzeigen-bot download --ads=<id>'; "
                    "otherwise rerun publish for this ad.",
                )
                failed_count += 1
                break
            except PostPublishPersistenceError as ex:
                if known_published_ad_ids is not None and ex.ad_id is not None:
                    known_published_ad_ids.add(ex.ad_id)
                if capture_diagnostics:
                    await capture_diagnostics(ad_cfg, ad_cfg_orig, ad_file, attempt, ex)
                LOG.warning(
                    "Persistence failed for '%s' after ad submission. Ad ID: %s. "
                    "No retry performed. If the ad is online, sync local state manually.",
                    ad_cfg.title, ex.ad_id,
                )
                failed_count += 1
                break
            except (TimeoutError, ProtocolException) as ex:
                if capture_diagnostics:
                    await capture_diagnostics(ad_cfg, ad_cfg_orig, ad_file, attempt, ex)
                if attempt >= max_retries:
                    LOG.error(
                        "All %s attempts failed for '%s': %s. Skipping ad.",
                        max_retries, ad_cfg.title, ex,
                    )
                    failed_count += 1
                    break

                LOG.warning(
                    "Attempt %s/%s failed for '%s': %s. Retrying...",
                    attempt, max_retries, ad_cfg.title, ex,
                )
                await web.web_sleep(2_000)  # Wait before retry

        # Check publishing result separately (no retry - ad is already submitted)
        if resolved_ad_id is not None:
            await _check_result_and_delete_old_ad(
                web, ad_file, ad_cfg, ad_cfg_orig, published_ads_for_matching,
                keep_old_ads = keep_old_ads,
                config = config,
                root_url = root_url,
                known_published_ad_ids = known_published_ad_ids,
                replacement_ad_id = resolved_ad_id,
            )

    _report_batch_result(AdUpdateStrategy.REPLACE, count - failed_count, failed_count)


async def update_ads(
    web:WebScrapingMixin,
    ad_cfgs:list[tuple[str, Ad, dict[str, Any]]],
    *,
    root_url:str,
    config:Config,
    keep_old_ads:bool,
    capture_diagnostics:Callable[..., Awaitable[None]] | None = None,
    config_file_path:str,
) -> None:
    """Update multiple published ads with retry and uncertainty handling.

    Filters to only already-published ads. Calls :func:`publish_ad` in
    MODIFY mode.

    Args:
        web: A WebScrapingMixin instance for browser interactions.
        ad_cfgs: List of (ad_file, ad_cfg, ad_cfg_orig) tuples.
        root_url: Base Kleinanzeigen URL.
        config: Full application config.
        keep_old_ads: If True, skip old-ad deletion.
        capture_diagnostics: Optional async callable that captures publish
            error diagnostics. Expected signature:
            ``(ad_cfg, ad_cfg_orig, ad_file, attempt, exc)``.
        config_file_path: Path to the config file (for relative path
            resolution).
    """
    count = 0
    failed_count = 0
    max_retries = SUBMISSION_MAX_RETRIES

    published_ads_list = await published_ads.fetch_published_ads(web, root_url)

    for idx, (ad_file, ad_cfg, ad_cfg_orig) in enumerate(ad_cfgs, start = 1):
        LOG.info("Processing %s/%s: '%s' from [%s]...", idx, len(ad_cfgs), ad_cfg.title, ad_file)

        ad = next((published_ad for published_ad in published_ads_list if ad_matches_id(published_ad, ad_cfg.id)), None)

        if not ad:
            LOG.warning(
                " -> SKIPPED: ad '%s' (ID: %s) not found in published ads",
                ad_cfg.title, ad_cfg.id,
            )
            continue

        if ad["state"] == "paused":
            LOG.info("Skipping because ad is reserved")
            continue

        count += 1
        success = False
        baseline_price = ad_cfg.price
        baseline_price_reduction_count = ad_cfg.price_reduction_count

        for attempt in range(1, max_retries + 1):
            try:
                ad_cfg.price = baseline_price
                ad_cfg.price_reduction_count = baseline_price_reduction_count
                await publish_ad(
                    web, ad_file, ad_cfg, ad_cfg_orig,
                    published_ads_list, AdUpdateStrategy.MODIFY,
                    root_url = root_url, config = config,
                    keep_old_ads = keep_old_ads,
                    config_file_path = config_file_path,
                    known_published_ad_ids = None,
                )
                success = True
                break
            except asyncio.CancelledError:
                raise
            except (AdFormValidationError, ManualPackageSelectionRequiredError) as ex:
                if capture_diagnostics:
                    await capture_diagnostics(ad_cfg, ad_cfg_orig, ad_file, attempt, ex)
                _report_required_action(ad_cfg.title, ex)
                failed_count += 1
                break
            except PublishSubmissionUncertainError as ex:
                if capture_diagnostics:
                    await capture_diagnostics(ad_cfg, ad_cfg_orig, ad_file, attempt, ex)
                LOG.warning(
                    "Attempt %s/%s for '%s' reached submit boundary but failed: %s. "
                    "Not retrying to prevent duplicate modifications.",
                    attempt, max_retries, ad_cfg.title, ex,
                )
                LOG.warning(
                    "Manual recovery required for '%s'. Check 'Meine Anzeigen' to "
                    "confirm whether the update was applied.",
                    ad_cfg.title,
                )
                failed_count += 1
                break
            except PostPublishPersistenceError as ex:
                if capture_diagnostics:
                    await capture_diagnostics(ad_cfg, ad_cfg_orig, ad_file, attempt, ex)
                LOG.warning(
                    "Persistence failed for '%s' after ad update submission. Ad ID: %s. "
                    "No retry performed. If the ad is online, sync local state manually.",
                    ad_cfg.title, ex.ad_id,
                )
                failed_count += 1
                break
            except CategoryResolutionError as ex:
                if capture_diagnostics:
                    await capture_diagnostics(ad_cfg, ad_cfg_orig, ad_file, attempt, ex)
                LOG.error(
                    "Category resolution failed for '%s': %s. Skipping ad (configuration error, no retry).",
                    ad_cfg.title, ex,
                )
                failed_count += 1
                break
            except (TimeoutError, ProtocolException) as ex:
                if capture_diagnostics:
                    await capture_diagnostics(ad_cfg, ad_cfg_orig, ad_file, attempt, ex)
                if attempt >= max_retries:
                    LOG.error(
                        "All %s attempts failed for '%s': %s. Skipping ad.",
                        max_retries, ad_cfg.title, ex,
                    )
                    failed_count += 1
                    break

                LOG.warning(
                    "Attempt %s/%s failed for '%s': %s. Retrying...",
                    attempt, max_retries, ad_cfg.title, ex,
                )
                await web.web_sleep(2_000)

        if success:
            try:
                publish_timeout = web.timeout("publishing_result")
                await web.web_await(
                    functools.partial(check_publishing_result, web, root_url = root_url, update_ad_id = ad_cfg.id),
                    timeout = publish_timeout,
                )
            except TimeoutError:
                LOG.warning(
                    " -> Could not confirm update for '%s', but changes may be online",
                    ad_cfg.title,
                )

    _report_batch_result(AdUpdateStrategy.MODIFY, count - failed_count, failed_count)
