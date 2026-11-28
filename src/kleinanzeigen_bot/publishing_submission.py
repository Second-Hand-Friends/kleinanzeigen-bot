# SPDX-FileCopyrightText: © Jens Bergmann and contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-ArtifactOfProjectHomePage: https://github.com/Second-Hand-Friends/kleinanzeigen-bot/
"""Submit, confirm, and recover published ad IDs.

This module owns the browser-side publish boundary: captcha handling,
submit click, confirmation polling, and fallback recovery when the
confirmation page redirects too fast to inspect the URL directly.
"""

import html
import re
import sys
import urllib.parse as urllib_parse
from gettext import gettext as _
from typing import Final, Literal

from nodriver.core.connection import ProtocolException

from . import captcha_flow, published_ads
from .model.ad_model import Ad, AdUpdateStrategy
from .model.config_model import CaptchaConfig
from .utils import loggers as _loggers
from .utils import page_scripts
from .utils.exceptions import AdFormValidationError, ManualPackageSelectionRequiredError, PublishSubmissionUncertainError
from .utils.misc import ainput
from .utils.web_scraping_mixin import By, WebScrapingMixin

LOG = _loggers.get_logger(__name__)
_PUBLISHED_AD_RECOVERY_DELAYS_MS:Final[tuple[int, ...]] = (0, 1_000, 2_000, 4_000)


async def _is_idless_publish_success_page(web:WebScrapingMixin) -> bool:
    """Detect the redesigned successful publish page that exposes no ad ID."""
    try:
        result = await web.web_execute(page_scripts.call("idless_success_page"))
    except (TimeoutError, ProtocolException):
        return False
    return result is True


async def _is_update_success_page(web:WebScrapingMixin, *, root_url:str, ad_id:int | None) -> bool:
    """Bind the native update success marker to the submitted ad."""
    if ad_id is None:
        return False
    try:
        snapshot = await web.web_execute("({pageType: window.pageType, referrer: document.referrer})")
    except (TimeoutError, ProtocolException):
        return False
    if not isinstance(snapshot, dict) or snapshot.get("pageType") != "EditAdSuccess":
        return False
    if not isinstance(snapshot.get("referrer"), str):
        return False
    try:
        referrer = urllib_parse.urlparse(snapshot["referrer"])
        root = urllib_parse.urlparse(root_url)
        ids = urllib_parse.parse_qs(referrer.query, keep_blank_values = True).get("adId", [])
        return (
            (referrer.scheme, referrer.netloc) == (root.scheme, root.netloc)
            and referrer.path == "/p-anzeige-bearbeiten.html"
            and len(ids) == 1
            and ids[0].isascii()
            and ids[0].isdecimal()
            and int(ids[0]) == ad_id
        )
    except ValueError:
        return False


async def _try_recover_ad_id_from_published_ads(
    web:WebScrapingMixin,
    *,
    root_url:str,
    title:str,
    known_published_ad_ids:frozenset[int] | None,
) -> int | None:
    """Recover one newly published exact-title ad from a complete list.

    Recovery makes four strict fetch attempts, after delays of 0, 1, 2, and 4
    seconds. It returns ``None`` when the pre-submit baseline is unavailable,
    no unique match appears, or multiple matching candidates make the result
    ambiguous. A baseline invalidated by an earlier uncertain submission must
    not be used, even after fetching a fresh inventory.
    """
    if known_published_ad_ids is None:
        LOG.warning("Published-ad ID recovery skipped because the pre-submit baseline is unavailable or no longer reliable")
        return None

    for delay_ms in _PUBLISHED_AD_RECOVERY_DELAYS_MS:
        if delay_ms:
            await web.web_sleep(delay_ms)
        try:
            current_ads = await published_ads.fetch_published_ads(web, root_url, strict = True)
        except published_ads.PublishedAdsFetchIncompleteError as ex:
            LOG.debug("Strict published-ad recovery fetch failed: %s", ex)
            continue

        candidates:set[int] = set()
        for published_ad in current_ads:
            raw_title = published_ad.get("title")
            if raw_title != title and (not isinstance(raw_title, str) or html.unescape(raw_title) != title):
                continue
            raw_id = published_ad.get("id")
            if raw_id is None:
                continue
            try:
                candidate_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if candidate_id not in known_published_ad_ids:
                candidates.add(candidate_id)

        if len(candidates) == 1:
            return next(iter(candidates))
        if len(candidates) > 1:
            LOG.warning(
                "Published-ad ID recovery was ambiguous for '%s'; refusing candidate IDs: %s",
                title,
                sorted(candidates),
            )
            return None

    return None


async def _try_recover_ad_id_from_redirect(
    web:WebScrapingMixin,
    *,
    pre_submit_referrer:str | None = None,
) -> int | None:
    """Try to extract the published ad ID from page tracking data.

    Used as a fallback when the confirmation page auto-redirects before
    the URL can be polled. Checks document.referrer first, then scans
    inline script content for the confirmation URL containing adId.

    Returns:
        The extracted ad ID, or None if no ad ID could be found.
    """
    # Layer 1: check document.referrer for the confirmation URL.
    # Note: referrer reflects the most recent navigation, so a stale ID from a
    # previous publish is not a concern — the publish flow navigates to the edit
    # page first, resetting the referrer before the confirmation redirect occurs.
    try:
        referrer = str(await web.web_execute("document.referrer") or "")
    except (TimeoutError, ProtocolException) as ex:
        LOG.debug("document.referrer lookup failed (%s), skipping to script scan", type(ex).__name__)
        referrer = ""

    if pre_submit_referrer is not None and referrer == pre_submit_referrer:
        LOG.debug("document.referrer did not change after submit; skipping referrer fallback")
        referrer = ""

    if "p-anzeige-aufgeben-bestaetigung.html?adId=" in referrer:
        try:
            query = urllib_parse.parse_qs(urllib_parse.urlparse(referrer).query)
            ad_id_str = query.get("adId", [])[0]
            ad_id = int(ad_id_str)
            LOG.debug("Extracted ad ID %s from document.referrer fallback", ad_id)
            return ad_id
        except (IndexError, ValueError, TypeError):
            LOG.debug("Failed to parse ad ID from document.referrer: %s", referrer)

    # Layer 2: scan inline <script> tags for confirmation URL with adId
    try:
        script_content = str(await web.web_execute(
            "[...document.querySelectorAll('script')].map(s => s.textContent).join('\\n')"
        ) or "")
        matches = {
            int(match)
            for match in re.findall(r"p-anzeige-aufgeben-bestaetigung\.html\?adId=(\d+)", script_content)
        }
        if len(matches) == 1:
            ad_id = next(iter(matches))
            LOG.debug("Extracted ad ID %s from inline script fallback", ad_id)
            return ad_id
        if len(matches) > 1:
            LOG.debug("Inline script fallback was ambiguous; refusing matches: %s", sorted(matches))
    except (TimeoutError, ProtocolException, ValueError, TypeError) as ex:
        LOG.debug("Script content scan failed (%s): %s", type(ex).__name__, ex)

    return None


_SUBMIT_LABELS:Final[tuple[str, ...]] = (
    "Anzeige aufgeben",
    "\u00c4nderungen speichern",
    "Anzeige speichern",
)


def _submit_button_script(action:Literal["inspect", "submit", "next"]) -> str:
    """Script that inspects or clicks the editor's submit or next-step button."""
    return page_scripts.call("submit_button", action, _SUBMIT_LABELS)


_DRAFT_LABEL:Final[str] = "Entwurf speichern"
_DRAFT_CONFIRMATION:Final[str] = "Entwurf gespeichert"


def _draft_button_script(action:Literal["inspect", "click", "confirmed"]) -> str:
    """Script that inspects or clicks the editor's "Entwurf speichern" button, or reads the confirmation."""
    return page_scripts.call("draft_button", action, _DRAFT_LABEL, _DRAFT_CONFIRMATION)


async def submit_draft(web:WebScrapingMixin, ad_cfg:Ad, *, captcha_config:CaptchaConfig) -> None:
    """Save the filled ad form as a draft. Never publishes and clicks at most once.

    Raises:
        TimeoutError: The draft button was not found exactly once; nothing was clicked.
        PublishSubmissionUncertainError: The click happened but no confirmation appeared.
            The draft may exist, so the caller must not retry (a retry creates a duplicate draft).
    """
    await captcha_flow.check_and_wait_for_captcha(web, captcha_config, is_login_page = False, page_context = "draft operation")
    # Same React re-render workaround as submit_and_confirm_ad(): set the title last.
    await web.web_set_input_value("ad-title", ad_cfg.title)

    async def _inspect() -> bool:
        """Read-only: True once exactly one draft button is available."""
        return bool(await web.web_execute(_draft_button_script("inspect")) == "draft")

    await web.web_await(_inspect, timeout_error_message = str(_("Could not find draft button")))
    # The single click runs outside polling.
    try:
        clicked = await web.web_execute(_draft_button_script("click"))
    except (TimeoutError, ProtocolException) as ex:
        raise PublishSubmissionUncertainError(_("draft may have been saved; check your drafts before retrying")) from ex
    if clicked != "clicked":
        raise TimeoutError(_("Could not find draft button"))

    async def _confirmed() -> bool:
        return await web.web_execute(_draft_button_script("confirmed")) is True

    try:
        await web.web_await(_confirmed, timeout = web.timeout("publishing_confirmation"))
    except (TimeoutError, ProtocolException) as ex:
        raise PublishSubmissionUncertainError(_("draft may have been saved; check your drafts before retrying")) from ex


async def _find_submit_button(web:WebScrapingMixin) -> object:
    """Wait for a submit control without performing any click inside polling."""
    async def _inspect() -> object:
        """Read the available submit action without clicking any control."""
        return await web.web_execute(_submit_button_script("inspect"))

    return await web.web_await(_inspect, timeout_error_message = str(_("Could not find submit button")))


async def _click_final_submit_button(web:WebScrapingMixin) -> None:
    """Attempt one final click, treating a lost response as an uncertain publish."""
    try:
        submitted = await web.web_execute(_submit_button_script("submit"))
    except (TimeoutError, ProtocolException) as ex:
        raise PublishSubmissionUncertainError(_("submission may have succeeded before failure")) from ex
    if submitted is False:
        # The script explicitly found no button and performed no click.
        raise TimeoutError(_("Could not find submit button"))
    if submitted is not True:
        # The script only returns booleans; any other value means the page context
        # changed mid-call, so a click may already have happened.
        raise PublishSubmissionUncertainError(_("submission may have succeeded before failure"))


async def _submit_free_basis_package(web:WebScrapingMixin) -> None:
    """Choose the verified free package, then submit once outside retry polling."""
    failure_message = _("The free Basis package could not be verified; the ad was not published")

    async def _wait_for_package(*, selected:bool = False) -> None:
        """Poll read-only state; carry rejection out of the retry predicate."""
        async def _check_state() -> dict[str, object] | None:
            """Return package readiness or editor errors without publishing the ad."""
            errors = await _get_form_validation_errors(web)
            if errors:
                return {"errors": errors}
            result = await web.web_execute(page_scripts.call("free_basis_package", "inspect"))
            if not isinstance(result, dict):
                return None
            if result.get("state") == "unsafe" or (
                result.get("state") == "ready" and (not selected or (result.get("selected") and result.get("submitReady")))
            ):
                return result
            return None

        # No final submit has been attempted: transport failures remain retryable.
        state = await web.web_await(_check_state)
        if state is None:
            raise AdFormValidationError(failure_message)
        errors = state.get("errors")
        if isinstance(errors, list):
            raise AdFormValidationError(_("Ad form validation failed: %s") % "; ".join(errors))
        if state.get("state") == "unsafe":
            raise AdFormValidationError(failure_message)

    await _wait_for_package()
    result = await web.web_execute(page_scripts.call("free_basis_package", "select"))
    if not isinstance(result, dict) or result.get("state") == "unsafe":
        raise AdFormValidationError(failure_message)
    await _wait_for_package(selected = True)
    try:
        result = await web.web_execute(page_scripts.call("free_basis_package", "submit"))
    except (TimeoutError, ProtocolException) as ex:
        # The final click may already have published the ad; never retry it.
        raise PublishSubmissionUncertainError(_("submission may have succeeded before failure")) from ex
    if isinstance(result, dict) and result.get("state") == "unsafe":
        raise AdFormValidationError(failure_message)
    if not isinstance(result, dict) or result.get("state") != "submitted":
        raise PublishSubmissionUncertainError(_("submission may have succeeded before failure"))


def _require_interactive_terminal() -> None:
    """Manual package selection needs a user at a terminal to confirm in the browser."""
    if sys.stdin is None or not sys.stdin.isatty():
        raise ManualPackageSelectionRequiredError(
            _("Manual package selection requires an interactive terminal; configure publishing.package_selection: BASIS for automatic free-package publication")
        )


async def _wait_for_manual_package_submission(web:WebScrapingMixin) -> None:
    """Let the user select and publish; refuse to confirm a remaining draft."""
    _require_interactive_terminal()
    failure_message = _("Manual package publication was not confirmed; check your listings before retrying")
    try:
        await ainput(_("Choose a package and finish publishing in the browser, then press Enter to continue..."))
        still_editing = await web.web_execute(
            "window.location.pathname.startsWith('/p-anzeigentypauswahl/')"
            " || window.location.pathname === '/p-anzeige-aufgeben-schritt2.html'"
        )
    except (EOFError, OSError, TimeoutError, ProtocolException) as ex:
        # A human may have submitted already. Never retry an uncertain publish.
        raise PublishSubmissionUncertainError(failure_message) from ex
    if still_editing is not False:
        raise PublishSubmissionUncertainError(failure_message)


async def _get_form_validation_errors(web:WebScrapingMixin) -> list[str]:
    """Read visible field errors from the ad form without collecting field values."""
    result = await web.web_execute(page_scripts.call("form_validation_errors"))
    return [error for error in result if isinstance(error, str) and error.strip()] if isinstance(result, list) else []


async def _confirm_image_hint_before_package_page(web:WebScrapingMixin) -> None:
    """Confirm the no-image hint that "Nächster Schritt" shows before the package page.

    Waits (bounded) for either the hint or the package page; only the hint is clicked,
    and only once. Anything else (e.g. editor validation errors) is left to the caller's
    package-page polling, which reports it.
    """
    try:
        outcome = await web.web_await(
            lambda: web.web_execute(page_scripts.call("next_step_outcome")),
            timeout = web.timeout("page_load"),
        )
    except TimeoutError:
        return
    if outcome == "hint":
        # The draft exists already: a vanished hint must not raise a retryable TimeoutError.
        hint = await web.web_probe(By.TEXT, "Ohne Bild ver\u00f6ffentlichen", timeout = web.timeout("quick_dom"))
        if hint is not None:
            await hint.click()


async def _click_submit_button(
    web:WebScrapingMixin,
    *,
    package_selection:Literal["BASIS", "MANUAL"] = "MANUAL",
) -> None:
    """Poll read-only button state, then click once outside retry polling.

    Package selection stays manual unless BASIS is explicitly configured.
    A draft-only next step can fail with a retryable transport error; after
    attempting a final publish click, an unknown outcome is never retryable.
    """
    state = await _find_submit_button(web)
    if state in {"next", "package"} and package_selection != "BASIS":
        # Fail before "Nächster Schritt" creates a draft that nobody finishes.
        _require_interactive_terminal()
    if state == "next":
        # This creates a draft, not a published listing. Preserve retryable
        # TimeoutError/ProtocolException instead of claiming form rejection.
        continued = await web.web_execute(_submit_button_script("next"))
        if continued is not True:
            raise TimeoutError(_("Could not continue to package selection; the ad was not published"))
        await _confirm_image_hint_before_package_page(web)
    if state in {"next", "package"}:
        if package_selection == "BASIS":
            await _submit_free_basis_package(web)
        else:
            await _wait_for_manual_package_submission(web)
    else:
        await _click_final_submit_button(web)
    try:
        await web.web_sleep()
    except (TimeoutError, ProtocolException) as ex:
        raise PublishSubmissionUncertainError(_("submission may have succeeded before failure")) from ex


_UPSELL_SKIP_LABEL_SELECTORS:Final[tuple[tuple[By, str], ...]] = (
    (By.TEXT, "Ohne Top-Anzeige weiter"),
    (By.TEXT, "Ohne Hochschieben weiter"),
)


async def _handle_post_submit_prompts(web:WebScrapingMixin, *, has_images:bool) -> None:
    """Dismiss optional prompts before waiting for publication confirmation."""
    quick_dom = web.timeout("quick_dom")

    # PostListingForm v2 may show an "Effektiver verkaufen" upsell
    # dialog after clicking submit.  Dismiss it so the actual form
    # POST can proceed.
    upsell_dialog_text = await web.web_probe(By.TEXT, "Effektiver verkaufen", timeout = quick_dom)
    if upsell_dialog_text is not None:
        LOG.info("Dismissing upsell dialog...")
        # The skip label depends on the offered feature: "Ohne Top-Anzeige weiter"
        # (TOP_AD) or "Ohne Hochschieben weiter" (BUMP_UP). Both are current.
        dismiss_btn, _matched_index = await web.web_find_first_available(
            _UPSELL_SKIP_LABEL_SELECTORS,
            timeout = quick_dom,
            key = "quick_dom",
            description = "upsell_dialog(skip)",
        )
        await dismiss_btn.click()
        await web.web_sleep(500)  # let the dialog close animation finish

    imprint_btn = await web.web_probe(By.ID, "imprint-guidance-submit", timeout = quick_dom)
    if imprint_btn is not None:
        await imprint_btn.click()

    # check for no image question
    if not has_images:
        image_hint_button = await web.web_probe(By.TEXT, "Ohne Bild ver\u00f6ffentlichen", timeout = quick_dom)
        if image_hint_button is not None:
            await image_hint_button.click()

    #############################
    # wait for payment form if commercial account is used
    #############################
    payment_form = await web.web_probe(By.ID, "myftr-shppngcrt-frm", timeout = quick_dom)
    if payment_form is not None:
        LOG.warning("############################################")
        LOG.warning("# Payment form detected! Please proceed with payment.")
        LOG.warning("############################################")
        await web.web_scroll_page_down()
        await ainput(_("Press a key to continue..."))


async def submit_and_confirm_ad(
    web:WebScrapingMixin,
    ad_file:str,
    ad_cfg:Ad,
    mode:AdUpdateStrategy,
    *,
    captcha_config:CaptchaConfig,
    root_url:str,
    package_selection:Literal["BASIS", "MANUAL"] = "MANUAL",
    known_published_ad_ids:frozenset[int] | None = None,
) -> int:
    """Submit the ad form, handle post-submit dialogs, wait for confirmation,
    and extract the published ad ID.

    Returns:
        The published ad ID.

    Raises:
        AdFormValidationError: The form explicitly rejected the submitted values.
        ManualPackageSelectionRequiredError: Package selection requires an
            interactive terminal before any final publication attempt.
        PublishSubmissionUncertainError: The submission may have succeeded
            but the ad ID could not be recovered.
        RuntimeError: An internal invariant was violated (ad_id is None
            despite the recovery path).
    """

    #############################
    # wait for captcha
    #############################
    operation_label = {
        AdUpdateStrategy.REPLACE: "publish",
        AdUpdateStrategy.MODIFY: "update",
    }.get(mode, mode.name.lower())
    await captcha_flow.check_and_wait_for_captcha(web, captcha_config, is_login_page = False, page_context = f"{operation_label} operation")

    #############################
    # set title (right before submit to prevent React re-render clearing it)
    #############################
    LOG.debug("Setting title '%s' (deferred to prevent React re-render clearing it)", ad_cfg.title)
    await web.web_set_input_value("ad-title", ad_cfg.title)

    #############################
    # submit
    #############################
    # Button discovery is retryable; the final click runs once outside polling.
    # Edit page uses 'Änderungen speichern' or 'Anzeige speichern'; publish page uses 'Anzeige aufgeben'
    pre_submit_referrer = str(await web.web_execute("document.referrer") or "")
    await _click_submit_button(web, package_selection = package_selection)

    # After the first click, only explicit form rejection proves submission failed.
    ad_id:int | None = None
    idless_success_detected = False
    validation_errors:list[str] = []

    async def _check_idless_success() -> bool:
        if mode == AdUpdateStrategy.MODIFY and await _is_update_success_page(web, root_url = root_url, ad_id = ad_cfg.id):
            return True
        return await _is_idless_publish_success_page(web)

    try:
        validation_errors = await _get_form_validation_errors(web)
        if validation_errors:
            raise AdFormValidationError(_("Ad form validation failed: %s") % "; ".join(validation_errors))

        await _handle_post_submit_prompts(web, has_images = bool(ad_cfg.images))

        confirmation_timeout = web.timeout("publishing_confirmation")

        async def _check_confirmation_state() -> bool:
            """Stop polling on confirmation or explicit form rejection."""
            nonlocal ad_id, idless_success_detected, validation_errors
            url = str(await web.web_execute("window.location.href"))
            if "p-anzeige-aufgeben-bestaetigung.html?adId=" in url:
                query = urllib_parse.parse_qs(urllib_parse.urlparse(url).query)
                ad_id = int(query.get("adId", [])[0])
                return True
            if await _check_idless_success():
                idless_success_detected = True
                return True
            validation_errors = await _get_form_validation_errors(web)
            # web_await retries predicate exceptions. Return a terminal state
            # and raise outside it so deterministic rejection fails promptly.
            return bool(validation_errors)

        await web.web_await(_check_confirmation_state, timeout = confirmation_timeout)

        if validation_errors:
            raise AdFormValidationError(_("Ad form validation failed: %s") % "; ".join(validation_errors))

        if idless_success_detected:
            if mode == AdUpdateStrategy.MODIFY:
                ad_id = ad_cfg.id
                if ad_id is None:
                    raise PublishSubmissionUncertainError(
                        _("update succeeded but the configured ad ID is missing")
                    )
                LOG.warning(
                    "Update confirmation page exposed no ad ID; using configured ad ID %s",
                    ad_id,
                )
            else:
                try:
                    ad_id = await _try_recover_ad_id_from_published_ads(
                        web,
                        root_url = root_url,
                        title = ad_cfg.title,
                        known_published_ad_ids = known_published_ad_ids,
                    )
                except Exception as recovery_ex:  # noqa: BLE001
                    LOG.debug("Published-ad list fallback failed: %s", recovery_ex)
                    raise PublishSubmissionUncertainError(
                        "publish succeeded but no ad ID could be recovered"
                    ) from recovery_ex
                if ad_id is None:
                    raise PublishSubmissionUncertainError(
                        "publish succeeded but no ad ID could be recovered"
                    )
                LOG.warning(
                    "Confirmation page exposed no ad ID; recovered ad ID %s from the published ads list",
                    ad_id,
                )
    except (TimeoutError, ProtocolException, IndexError, ValueError, TypeError) as ex:
        LOG.debug(
            "Post-submit confirmation failed (%s): %s; attempting success-page and tracking recovery",
            type(ex).__name__, ex, exc_info = True,
        )
        recovered_from_tracking = False
        try:
            if mode == AdUpdateStrategy.MODIFY and await _check_idless_success():
                ad_id = ad_cfg.id
            if ad_id is None:
                ad_id = await _try_recover_ad_id_from_redirect(web, pre_submit_referrer = pre_submit_referrer)
                recovered_from_tracking = ad_id is not None
        except Exception as fallback_ex:  # noqa: BLE001
            LOG.debug("Tracking data fallback failed: %s", fallback_ex)

        if ad_id is None:
            raise PublishSubmissionUncertainError("submission may have succeeded before failure") from ex

        if recovered_from_tracking:
            LOG.warning(
                "Confirmation page redirected too fast; extracted ad ID %s from page tracking data",
                ad_id,
            )

    # Defensive guard: ad_id must be set by now — either from the confirmation URL
    # (try block) or the tracking fallback (except block). The except block always
    # either sets ad_id or raises PublishSubmissionUncertainError, making this
    # unreachable in the current code. Guards against future regressions.
    if ad_id is None:
        msg = _("ad_id is unexpectedly None after confirmation flow for %s") % ad_file
        raise RuntimeError(msg)

    return ad_id
