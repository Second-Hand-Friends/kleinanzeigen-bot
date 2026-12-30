# SPDX-FileCopyrightText: © Jens Bergmann and contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-ArtifactOfProjectHomePage: https://github.com/Second-Hand-Friends/kleinanzeigen-bot/

"""Publishing form sections."""

import asyncio
import json
import re
from collections.abc import Mapping, Sequence
from gettext import gettext as _
from typing import Any, Final, cast

from . import category_picker
from .ad_description import get_ad_description
from .ad_form_helpers import (
    SPECIAL_ATTRIBUTE_TOKEN_RE,
    WANTED_SHIPPING_LABELS,
    get_marker_value,
    location_matches_target,
    normalize_condition,
    xpath_literal,
)
from .ad_loading import compute_images_hash
from .model.ad_model import (
    CARRIER_CODE_BY_OPTION,
    CARRIER_CODES_BY_SIZE,
    SIZE_INFO_BY_CARRIER_CODE,
    Ad,
    AdUpdateStrategy,
    Contact,
)
from .model.config_model import AdDefaults
from .utils import loggers as _loggers
from .utils import page_scripts
from .utils.exceptions import AdFormValidationError, CategoryResolutionError, PageScriptError
from .utils.i18n import pluralize
from .utils.misc import ensure
from .utils.web_scraping_mixin import By, Element, Is, WebScrapingMixin

LOG:Final[_loggers.Logger] = _loggers.get_logger(__name__)
# CSS-selector counterparts for the redesigned publishing form where nodriver
# XPath evaluation (via CDP dom.perform_search) is unreliable.
# Kleinanzeigen renders overlays as either native <dialog open> or ARIA
# [role="dialog"]; both variants must be probed.  Each selector is tried
# individually because comma-separated CSS triggers CDP error -32000.
_OPEN_DIALOG_SELECTORS:Final[tuple[str, ...]] = (
    "dialog[open]",
    '[role="dialog"]:not([aria-hidden="true"])',
)
_SHIPPING_SIZE_RADIO_VALUES:Final[tuple[str, ...]] = ("SMALL", "MEDIUM", "LARGE")
_BRAND_COMBOBOX_LABELS:Final[dict[str, str]] = {
    "c_a": "C&A",
    "h_m": "H&M",
    "other": "Sonstige Marke",
}


async def _probe_in_dialog(
    web:WebScrapingMixin,
    child_css:str,
    *,
    timeout:int | float,
) -> Element | None:
    """Probe for a child element inside any visible dialog variant.

    Kleinanzeigen renders shipping/condition overlays as either native
    ``<dialog open>`` or ARIA ``[role="dialog"]`` depending on page variant.
    Each dialog selector is probed individually to avoid CDP -32000 errors
    from comma-separated CSS.
    """
    for dialog_sel in _OPEN_DIALOG_SELECTORS:
        elem = await web.web_probe(By.CSS_SELECTOR, f"{dialog_sel} {child_css}", timeout = timeout)
        if elem is not None:
            return elem
    return None


async def _find_in_dialog(
    web:WebScrapingMixin,
    child_css:str,
    *,
    timeout:int | float,
    error_message:str,
) -> Element:
    """Find a child element inside any visible dialog variant, or raise.

    Like :func:`_probe_in_dialog` but raises ``TimeoutError`` with the given
    message when neither dialog variant contains the child element.
    """
    for dialog_sel in _OPEN_DIALOG_SELECTORS:
        try:
            return await web.web_find(By.CSS_SELECTOR, f"{dialog_sel} {child_css}", timeout = timeout)
        except TimeoutError:
            continue
    raise TimeoutError(error_message)


def _category_dialog_label_options(
    category:str,
    categories:Mapping[str, str],
    *,
    product_title:str | None = None,
) -> list[list[str]]:
    """Return visible-label candidates for each segment of a configured category path."""
    path = [segment for segment in category.split("/") if segment]
    options:list[set[str]] = [set() for _ in path]

    for display_path, category_path in categories.items():
        display_segments = [segment.strip() for segment in display_path.split(">")]
        category_segments = [segment.strip() for segment in category_path.split("/") if segment.strip()]
        for depth in range(min(len(path), len(display_segments), len(category_segments))):
            if category_segments[:depth + 1] == path[:depth + 1]:
                options[depth].add(display_segments[depth])

    # Some legacy aliases point to the site's generic "other" category without
    # naming that final level. Resolve it from the current parent's visible label.
    if path and not options[-1]:
        final_segment = path[-1].casefold()
        if final_segment.isdigit() or final_segment in {"sonstiges", "sonstige", "andere", "weiteres", "weitere"}:
            options[-1].update({"Sonstiges", "Sonstige", "Andere", "Weiteres", "Weitere"})
            if len(path) > 1:
                for parent_label in options[-2]:
                    options[-1].update({
                        f"Andere {parent_label}",
                        f"Sonstige {parent_label}",
                        f"Weitere {parent_label}",
                    })
        else:
            options[-1].add(final_segment.replace("_", " "))

    # The current picker splits the legacy combined category into two choices.
    # Use the ad title to distinguish cardigans from pullovers where possible.
    if path and path[-1] == "pullover_strickjacken" and product_title:
        title = product_title.casefold()
        if re.search(r"\b(?:strickjacke|cardigan)\w*\b", title):
            options[-1].add("Strickjacken")
        elif re.search(r"\b(?:pullover|pulli|hoodie|sweatshirt|sweater)\w*\b", title):
            options[-1].add("Pullover")

    return [sorted(labels) for labels in options]


async def _probe_category_dialog(web:WebScrapingMixin) -> str | None:
    """Return the selector for the redesigned category dialog, if it is open."""
    for dialog_selector in _OPEN_DIALOG_SELECTORS:
        dialog = await web.web_probe(By.CSS_SELECTOR, dialog_selector, timeout = web.timeout("quick_dom"))
        if dialog is None:
            continue
        dialog_text = await web.extract_visible_text(dialog)
        if "Kategorie wählen" in dialog_text or "Choose category" in dialog_text:
            return dialog_selector
    return None


async def _category_choice_label(web:WebScrapingMixin, button:Element) -> str:
    """Return a dialog choice label without its sr-only suffix (", öffnet Unterkategorien")."""
    label = str(await web.web_apply(button, page_scripts.function("category_choice_label")) or "").strip()
    return label or await web.extract_visible_text(button)


async def _click_category_dialog_level(
    web:WebScrapingMixin,
    dialog_selector:str,
    category:str,
    depth:int,
    label_candidates:list[str],
) -> str:
    """Click the unique visible choice matching one category-path level."""
    async def read_offered() -> list[tuple[Element, str, int]]:
        try:
            buttons = await web.web_find_all(
                By.CSS_SELECTOR,
                f"{dialog_selector} li > button",
                timeout = web.timeout("quick_dom"),
            )
        except TimeoutError:
            buttons = []

        choices:list[tuple[Element, str, int]] = []
        for button in buttons:
            label = await _category_choice_label(web, button)
            if label:
                score = max(
                    (category_picker.category_label_match_score(label, candidate) for candidate in label_candidates),
                    default = 0,
                )
                choices.append((button, label, score))
        return choices

    offered = await read_offered()
    if (
        depth == 0
        and len(offered) == 1
        and offered[0][2] == 0
        and category_picker.category_label_tokens(offered[0][1]) in {("alle", "kategorien"), ("all", "categories")}
    ):
        # Some sessions initially show only a generic entry point. Open it
        # once, then resolve the requested root against the newly visible list.
        await offered[0][0].click()
        await web.web_sleep()
        offered = await read_offered()

    best_score = max((score for _button, _label, score in offered), default = 0)
    matches = [(button, label) for button, label, score in offered if score == best_score and score > 0]
    if len(matches) != 1:
        visible_labels = ", ".join(sorted(label for _button, label, _score in offered)) or "<none>"
        category_segment = category.split("/")[depth]
        raise CategoryResolutionError(
            _("Category dialog has no unique match for '%(category)s' at path segment '%(segment)s'. Offered choices: %(offered)s")
            % {"category": category, "segment": category_segment, "offered": visible_labels}
        )

    target, label = matches[0]
    await target.click()
    await web.web_sleep()
    return label


async def _set_category_in_dialog(
    web:WebScrapingMixin,
    *,
    category:str,
    dialog_selector:str,
    product_title:str | None = None,
    special_attributes:Mapping[str, str] | None = None,
) -> None:
    """Select a configured category path in Kleinanzeigen's redesigned dialog."""
    categories = getattr(web, "categories", {})
    if not isinstance(categories, Mapping):
        categories = {}
    category = await category_picker.with_required_picker_value(web, category, special_attributes or {})
    label_options = _category_dialog_label_options(category, categories, product_title = product_title)
    # The site's own labels win; the bundled names are only the fallback when the site data is missing,
    # because they go stale whenever Kleinanzeigen renames a category.
    for depth, site_label in (await category_picker.category_picker_labels(web, category)).items():
        if depth < len(label_options):
            label_options[depth] = [site_label]
    if not label_options or any(not candidates for candidates in label_options):
        raise CategoryResolutionError(
            _("Category dialog cannot resolve the configured category path '%s' to visible labels.") % category
        )

    selected_leaf = ""
    for depth, candidates in enumerate(label_options):
        selected_leaf = await _click_category_dialog_level(web, dialog_selector, category, depth, candidates)

    # The dialog uses aria-pressed for its selected leaf. Fail closed if the
    # category click did not actually select a leaf before applying it.
    try:
        selected_buttons = await web.web_find_all(
            By.CSS_SELECTOR,
            f'{dialog_selector} li > button[aria-pressed="true"]',
            timeout = web.timeout("quick_dom"),
        )
    except TimeoutError:
        selected_buttons = []
    selected_labels = {await _category_choice_label(web, button) for button in selected_buttons}
    if selected_leaf not in selected_labels:
        if not selected_buttons:
            # Some values (e.g. a console) now open one more level that has to be chosen; the apply
            # button stays disabled until then.
            further = await category_picker.dependent_picker_options(web, category)
            if further:
                raise CategoryResolutionError(
                    _("Kleinanzeigen asks for one more selection under '%(category)s'. Append one of these values to the category path: %(offered)s")
                    % {"category": category, "offered": ", ".join(value for value, _label in further)}
                )
        raise CategoryResolutionError(
            _("Category dialog did not select the requested leaf '%s'.") % selected_leaf
        )

    buttons = await web.web_find_all(
        By.CSS_SELECTOR,
        f"{dialog_selector} button",
        timeout = web.timeout("quick_dom"),
    )
    apply_buttons = [button for button in buttons if (await web.extract_visible_text(button)) in {"Übernehmen", "Apply"}]
    if len(apply_buttons) != 1:
        raise CategoryResolutionError(
            _("Category dialog does not have one unique apply button for '%s'.") % category
        )
    await apply_buttons[0].click()
    await web.web_sleep()

    if await _probe_category_dialog(web) is not None:
        raise TimeoutError(_("Category dialog remained open after applying '%s'.") % category)


async def _resolve_category_text(web:WebScrapingMixin, category:str) -> str:
    """Resolve a category written as names to its ID path using the site's own category data.

    If the names are unknown, it warns with the offered values and falls back to the parent alias of the bundled names
    (the former behavior of ad loading); without such an alias the lookup error is raised. Without site data the text is
    returned unchanged, which ``set_category`` rejects as an unknown alias.
    """
    lookup_error:CategoryResolutionError | None = None
    try:
        resolved = await category_picker.resolve_category_text(web, category)
    except CategoryResolutionError as error:
        lookup_error = error
        resolved = None
    if resolved:
        LOG.info("Category [%s] resolved to ID [%s]. Use the ID in the ad file to skip this lookup.", category, resolved)
        return resolved

    categories = getattr(web, "categories", {})
    parent = category.rpartition(">")[0].strip() if ">" in category else ""
    if isinstance(categories, Mapping) and parent and (parent_id := categories.get(parent)):
        if lookup_error is not None:
            LOG.warning("Category [%s] could not be resolved from the site: %s", category, lookup_error)
        LOG.warning("Category [%s] unknown. Using category [%s] with ID [%s] instead.", category, parent, parent_id)
        return str(parent_id)
    if lookup_error is not None:
        raise lookup_error
    return category


async def set_category(
    web:WebScrapingMixin,
    *,
    category:str | None,
    ad_file:str,
    product_title:str | None = None,
    special_attributes:Mapping[str, str] | None = None,
) -> None:
    """Set or verify the ad category on the publishing form.

    Clicks through the category picker to select the configured category path,
    or verifies the auto-detected category when none is specified.
    """
    # Stray slashes (e.g. "161/176/") would otherwise yield an empty "cat_" ID that never appears.
    segments = [segment for segment in (category or "").split("/") if segment]
    if category and segments and not segments[0].isdigit():
        category = await _resolve_category_text(web, category)
        segments = [segment for segment in category.split("/") if segment]
    if category and not (segments and segments[0].isdigit()):
        raise CategoryResolutionError(
            _("Unknown category alias '%s'. Use a category name from categories.yaml or a numeric category path.") % category
        )
    category = "/".join(segments)

    # click on something to trigger automatic category detection
    await web.web_click(By.ID, "ad-description")
    LOG.debug("Category form layout before selection: %s", await web.page_layout_summary())

    is_category_auto_selected = False
    category_path_elem = await web.web_probe(By.ID, "ad-category-path")
    if category_path_elem and await web.extract_visible_text(category_path_elem):
        is_category_auto_selected = True

    if category:
        await web.web_sleep()  # workaround for https://github.com/Second-Hand-Friends/kleinanzeigen-bot/issues/39
        # Target the actual change link; a text search for "Kategorie" can
        # match the category label instead of the clickable anchor.
        category_link = await web.web_probe(
            By.CSS_SELECTOR, 'a[aria-describedby="ad-category-path"]', timeout = web.timeout("quick_dom")
        )
        if category_link is None:
            category_link = await web.web_probe(By.TEXT, "W\u00e4hle deine Kategorie", timeout = web.timeout("quick_dom"))
        if category_link is None:
            category_link = await web.web_find(By.TEXT, "Kategorie")
        await category_link.click()
        await web.web_sleep()

        dialog_selector = await _probe_category_dialog(web)
        if dialog_selector is not None:
            await _set_category_in_dialog(
                web,
                category = category,
                dialog_selector = dialog_selector,
                product_title = product_title,
                special_attributes = special_attributes,
            )
            return

        # Preserve the form session established by the category link. Reloading
        # this page directly can lose the edit context and fail with HTTP 400/403.
        for segment in category.split("/"):
            try:
                await web.web_click(By.ID, f"cat_{segment}")
            except TimeoutError:
                LOG.warning("Category element 'cat_%s' not found. Page layout: %s", segment, await web.page_layout_summary())
                if await web.web_probe(By.ID, "ad-category-picker", timeout = web.timeout("quick_dom")) is None:
                    raise
                await resolve_category_suggestions(web, category)
                return
            await web.web_sleep()
        weiter_btn = await web.web_find(By.TEXT, "Weiter")
        await weiter_btn.click()
        await web.web_sleep()

        # When the configured path cannot be resolved (e.g. outdated or ambiguous),
        # the site falls back to a React category-suggestion radio picker. Handle it
        # by matching a path segment against one of the offered suggestions.
        await resolve_category_suggestions(web, category)
    else:
        ensure(is_category_auto_selected, f"No category specified in [{ad_file}] and automatic category detection failed")


async def resolve_category_suggestions(web:WebScrapingMixin, category:str) -> None:
    """Handle Kleinanzeigen's post-redesign category-suggestion picker.

    If ``fieldset#ad-category-picker`` is rendered after the category change
    flow (because the configured path could not be resolved), try to click
    the suggestion whose radio ``value`` matches one of the segments of
    ``category`` (deepest first). The radio input is ``sr-only``, so clicks
    go on the associated ``<label for="...">``.

    If the picker shell is present but radios have not rendered yet, retry
    once after a short pause and then raise ``TimeoutError`` so the caller
    can treat it as a retryable pre-submit failure. Raises
    ``CategoryResolutionError`` with the list of offered suggestions if none
    of the segments match — surfaces an actionable error instead of letting
    the submit retry loop trip the duplicate-guard.
    """
    picker_timeout = web.timeout("quick_dom")
    picker = await web.web_probe(By.ID, "ad-category-picker", timeout = picker_timeout)
    if picker is None:
        return

    radio_selector = "#ad-category-picker input[type='radio'][name='category-suggestions']"
    radio_by_value:dict[str, Element] = {}
    for attempt in range(2):
        try:
            radios = await web.web_find_all(By.CSS_SELECTOR, radio_selector, timeout = picker_timeout)
        except TimeoutError:
            radios = []

        radio_by_value = {}
        for radio in radios:
            value = str(cast(Any, radio.attrs.get("value")) or "").strip()
            if value and value not in radio_by_value:
                radio_by_value[value] = radio

        if radio_by_value:
            break

        if attempt == 0:
            await web.web_sleep(200, 350)

    if not radio_by_value:
        raise TimeoutError(_("Category suggestion picker element found but no radio suggestions rendered after waiting."))

    # Try deepest-first segments so "73/76/sachbuecher" first probes the leaf, then 76, then 73.
    for segment in (seg.strip() for seg in reversed(category.split("/")) if seg.strip()):
        radio = radio_by_value.get(segment)
        if radio is None:
            continue
        radio_id = str(cast(Any, radio.attrs.get("id")) or "")
        try:
            if radio_id:
                label_elem = await web.web_find(
                    By.CSS_SELECTOR,
                    f"#ad-category-picker label[for='{radio_id}']",
                    timeout = picker_timeout,
                )
                await label_elem.click()
            else:
                await radio.click()
        except TimeoutError:
            await radio.click()
        LOG.info("Category suggestion picker: selected value=%s (matched path segment).", segment)
        return

    offered = ", ".join(sorted(radio_by_value.keys())) or "(none)"
    message = _("Category suggestion picker shown, but no segment of configured path '%(category)s' matched the offered suggestions [%(offered)s]. Update the ad's 'category' to an offered ID or a valid full path.")  # noqa: E501
    raise CategoryResolutionError(message % {"category": category, "offered": offered})


async def city_option_text(web:WebScrapingMixin, option:Element) -> str:
    """Return the visible text of a city combobox option element."""
    text = str(getattr(option, "text", "") or "").strip()
    if text:
        return text
    try:
        return (await web.extract_visible_text(option)).strip()
    except TimeoutError:
        return ""


async def read_city_selection_text(web:WebScrapingMixin) -> str | None:
    """Read the currently selected city text from the contact location combobox."""
    city_timeout = web.timeout("default")
    quick_dom_timeout = web.timeout("quick_dom")
    try:
        city_element = await web.web_find(By.ID, "ad-city", timeout = city_timeout)
    except TimeoutError:
        return None
    if city_element is None:
        return None

    if city_element.local_name == "input":
        try:
            live_value = await web.web_apply(city_element, "(elem) => (elem.value || '').trim()")
        except PageScriptError:
            live_value = None  # fall through to the selected option and textContent
        if isinstance(live_value, str) and live_value.strip():
            return live_value

    try:
        selected_text = await web.web_text(By.ID, "ad-city-selected-option", timeout = quick_dom_timeout)
        if selected_text:
            return selected_text
    except TimeoutError:
        # #ad-city-selected-option may not exist in all DOM states; fall through to textContent
        pass

    try:
        live_text = await web.web_apply(city_element, "(elem) => (elem.textContent || '').trim()")
    except PageScriptError:
        live_text = None
    if isinstance(live_text, str) and live_text.strip():
        return live_text

    try:
        selected_text = await web.web_text(By.ID, "ad-city", timeout = quick_dom_timeout)
        if selected_text:
            return selected_text
    except TimeoutError:
        return None
    return None


async def select_city_combobox_option(web:WebScrapingMixin, target:str) -> None:
    """Select a city option in the contact-location combobox by visible text."""
    quick_dom_timeout = web.timeout("quick_dom")
    city_flow_timeout = web.timeout("default")

    await web.web_click(By.ID, "ad-city", timeout = quick_dom_timeout)
    city_element = await web.web_find(By.ID, "ad-city", timeout = quick_dom_timeout)
    city_attrs = getattr(city_element, "attrs", None)
    listbox_id_raw = None
    if city_attrs is not None:
        listbox_id_raw = city_attrs.get("aria-controls") if hasattr(city_attrs, "get") else getattr(city_attrs, "aria-controls", None)
    listbox_id = next((candidate for candidate in str(listbox_id_raw or "").split() if candidate.strip()), "")
    if not listbox_id:
        listbox_id = "ad-city-menu"

    listbox_id_css = listbox_id.replace("\\", "\\\\").replace('"', '\\"')
    listbox_scope = f'[id="{listbox_id_css}"]'
    option_selector = (
        f"{listbox_scope} [role='option'], "
        f"{listbox_scope} li[aria-selected='true'], {listbox_scope} li[aria-selected='false'], "
        f"{listbox_scope} button[aria-selected='true'], {listbox_scope} button[aria-selected='false']"
    )

    candidates:list[Element] = []

    async def _options_available() -> bool:
        """Probe whether the city-combobox options are present on the form."""
        nonlocal candidates
        try:
            candidates = await web.web_find_all(By.CSS_SELECTOR, option_selector, timeout = quick_dom_timeout)
        except TimeoutError:
            candidates = []
        return bool(candidates)

    try:
        await web.web_await(_options_available, timeout = city_flow_timeout)
    except TimeoutError as ex:
        raise TimeoutError(_("City combobox options did not load for location: %s") % target) from ex

    def normalize(value:str) -> str:
        """Normalize a city-option label for comparison (strip, lower-case, collapse spaces)."""
        return " ".join(value.split()).casefold()

    target_norm = normalize(target)
    option_entries = [(candidate, normalize(await city_option_text(web, candidate))) for candidate in candidates]

    exact_match = next((entry[0] for entry in option_entries if entry[1] == target_norm), None)
    city_matches:list[Element] = []
    prefix_matches:list[Element] = []
    if " - " not in target_norm:
        city_matches = [entry[0] for entry in option_entries if entry[1] and entry[1].rsplit(" - ", maxsplit = 1)[-1] == target_norm]
        prefix_matches = [entry[0] for entry in option_entries if entry[1].startswith(f"{target_norm} - ")]

    if exact_match is None and len(city_matches) > 1:
        raise TimeoutError(_("City combobox options are ambiguous for location: %s") % target)

    if exact_match is None and not city_matches and len(prefix_matches) > 1:
        raise TimeoutError(_("City combobox options are ambiguous for location: %s") % target)

    selected_option = exact_match or (city_matches[0] if city_matches else None) or (prefix_matches[0] if len(prefix_matches) == 1 else None)
    if selected_option is None:
        raise TimeoutError(_("No city combobox option matched location: %s") % target)

    await selected_option.click()

    async def _selection_converged() -> bool:
        """Check whether the city selection has converged on a stable value across polls."""
        selected_city = await read_city_selection_text(web)
        return location_matches_target(target, selected_city)

    try:
        await web.web_await(_selection_converged, timeout = city_flow_timeout)
    except TimeoutError as ex:
        raise TimeoutError(_("City selection did not converge for location: %s") % target) from ex


async def set_contact_location(web:WebScrapingMixin, location:str) -> None:
    """Fill the contact/location section of the publishing form.

    Sets the city combobox and validates that the selection stabilises.
    """
    target = location.strip()
    if not target:
        return

    selected_city = await read_city_selection_text(web)
    if location_matches_target(target, selected_city):
        return

    city_timeout = web.timeout("default")
    city_element = await web.web_find(By.ID, "ad-city", timeout = city_timeout)
    if city_element is None:
        raise TimeoutError(_("Unsupported city element type while setting contact location: <%s>") % "missing")
    city_tag = city_element.local_name
    city_attrs = getattr(city_element, "attrs", {}) or {}
    city_role = str(city_attrs.get("role") or "").casefold()

    # kleinanzeigen.de switched the city field to a read-only <input> whose
    # value is derived from the entered zip code; it is no longer a
    # selectable combobox. The derivation happens asynchronously after the
    # zip code is typed, so the field can transiently still show a stale
    # value left over from a previous ad in the same browser session/tab.
    # Wait for it to converge on the target location instead of accepting
    # whatever non-empty value happens to be present at this instant.
    if city_tag == "input" and "readonly" in city_attrs:
        async def _derived_city_matches_target() -> bool:
            current = await read_city_selection_text(web)
            return location_matches_target(target, current)

        try:
            await web.web_await(_derived_city_matches_target, timeout = city_timeout)
        except TimeoutError as ex:
            stale_value = await read_city_selection_text(web)
            raise TimeoutError(
                _("Zip-derived city ('%s') did not converge to expected location: %s") % (stale_value, target)
            ) from ex
        LOG.info("ad-city is a <input readonly>, derived value converged to target '%s'.", target)
        return

    if city_tag != "button" or city_role != "combobox":
        raise TimeoutError(_("Unsupported city element type while setting contact location: <%s>") % city_tag)

    await select_city_combobox_option(web, target)


async def set_contact_fields(web:WebScrapingMixin, contact:Contact) -> None:
    """Fill contact fields (name, phone, street, zip) on the publishing form."""
    #############################
    # set contact zipcode + location
    #############################
    if contact.zipcode:
        try:
            await web.web_input(By.ID, "ad-zip-code", str(contact.zipcode))
        except TimeoutError as ex:
            LOG.warning("Could not set contact zipcode: %s", ex)
            raise TimeoutError(_("Failed to set contact zipcode: %s") % contact.zipcode) from ex

        if contact.location:
            try:
                await set_contact_location(web, contact.location)
            except TimeoutError as ex:
                city_element = await web.web_probe(By.ID, "ad-city")
                if city_element is None or city_element.local_name != "input":
                    raise
                # Keystrokes get lost when the zip code field loses focus while typing; the form then never looks up the city.
                LOG.warning("City was not derived from the zip code, entering the zip code again: %s", ex)
                await web.web_input(By.ID, "ad-zip-code", str(contact.zipcode))
                await set_contact_location(web, contact.location)

    #############################
    # set contact street
    #############################
    if contact.street:
        try:
            if await web.web_check(By.ID, "ad-street", Is.DISABLED):
                await web.web_click(By.ID, "ad-address-visibility")
                await web.web_sleep()
            await web.web_set_input_value("ad-street", contact.street)
        except TimeoutError:
            LOG.warning("Could not set contact street.")

    #############################
    # set contact name
    #############################
    if contact.name:
        try:
            if not await web.web_check(By.ID, "ad-name", Is.READONLY):
                await web.web_set_input_value("ad-name", contact.name)
        except TimeoutError:
            LOG.warning("Could not set contact name.")

    #############################
    # set contact phone
    #############################
    if contact.phone:
        phone_elem = await web.web_probe(By.ID, "ad-phone", timeout = web.timeout("quick_dom"))
        if phone_elem is None:
            LOG.info(
                "Phone number field not present on page. This is expected for many private accounts; commercial accounts may still support phone numbers."
            )
        else:
            try:
                if await web.web_check(By.ID, "ad-phone", Is.DISABLED, timeout = web.timeout("quick_dom")):
                    await web.web_click(By.ID, "ad-phone-visibility", timeout = web.timeout("quick_dom"))
                    await web.web_sleep()
                await web.web_set_input_value("ad-phone", contact.phone)
            except TimeoutError as ex:
                LOG.warning("Could not set contact phone despite visible phone field: %s", ex)


async def _can_keep_existing_images(ad_cfg:Ad, existing_image_count:int) -> bool:
    """Return ``True`` when an update can keep the images already attached to the ad.

    The images are kept only when the fingerprint stored after the last
    successful publish/update matches the current image files and the edit
    form shows exactly as many images as are configured. In every other case
    (no images configured, no stored fingerprint, changed or unreadable files,
    count mismatch) the caller falls back to removing and re-uploading all images.
    """
    if not ad_cfg.images:
        return False

    configured_count = len(ad_cfg.images)
    if not ad_cfg.images_hash:
        LOG.info(" -> no image fingerprint from a previous publish/update, re-uploading all images")
        return False

    current_hash = await asyncio.to_thread(compute_images_hash, ad_cfg.images)
    if current_hash != ad_cfg.images_hash:
        LOG.info(" -> images changed since the last publish/update, re-uploading all images")
        return False

    if existing_image_count != configured_count:
        LOG.info(
            " -> edit form shows %d image(s) but %d are configured, re-uploading all images",
            existing_image_count,
            configured_count,
        )
        return False

    LOG.info(" -> images unchanged since the last publish/update, keeping %d image(s) already online", existing_image_count)
    return True


async def fill_image_section(web:WebScrapingMixin, ad_cfg:Ad, *, mode:AdUpdateStrategy) -> None:
    """Upload images and fill the image section of the publishing form.

    In MODIFY mode the images already attached to the ad are kept when they did
    not change since the last successful publish/update (see
    :func:`_can_keep_existing_images`); otherwise all images are replaced.
    """
    remove_button_selector = "button[aria-label='Bild entfernen']"
    hidden_marker_selector = "input[name^='adImages'][name$='.url']"
    quick_dom = web.timeout("quick_dom")
    removed_count = 0

    try:
        existing_markers = await web._web_find_all_once(By.CSS_SELECTOR, hidden_marker_selector, quick_dom)  # noqa: SLF001 - WebScrapingMixin fast marker probe
        existing_image_count = sum(1 for marker in existing_markers if get_marker_value(marker))
    except TimeoutError:
        existing_image_count = 0

    if mode == AdUpdateStrategy.MODIFY and await _can_keep_existing_images(ad_cfg, existing_image_count):
        return

    #############################
    # delete previous images to ensure a clean slate
    # (needed for MODIFY when the images changed or their state is unknown,
    #  and as defensive cleanup when the form is pre-populated with thumbnails)
    #############################
    if existing_image_count:
        for idx in range(existing_image_count):
            remove_btn = await web.web_probe(By.CSS_SELECTOR, remove_button_selector, timeout = quick_dom)
            if remove_btn is None:
                raise TimeoutError(
                    _("Image cleanup failed before upload. Removed %(removed)d of %(total)d existing images.")
                    % {"removed": idx, "total": existing_image_count}
                )
            await remove_btn.click()
            removed_count += 1
            await web.web_sleep(300, 500)

    if removed_count > 0:
        # A click is not proof of removal: the marker may still hold the old URL (issue #1418).
        # Re-read the markers and use that verified state as the upload baseline.
        await web.web_sleep(200, 350)
        try:
            remaining_markers = await web._web_find_all_once(By.CSS_SELECTOR, hidden_marker_selector, quick_dom)  # noqa: SLF001 - WebScrapingMixin fast marker probe
            verified_count = sum(1 for marker in remaining_markers if get_marker_value(marker))
        except TimeoutError:
            LOG.warning(" -> could not verify image removals after cleanup; assuming the previous images are still attached")
            verified_count = existing_image_count
        if verified_count:
            LOG.warning(
                " -> %d existing image marker(s) survived removal; treating the current form state as the baseline",
                verified_count,
            )
        else:
            LOG.info(" -> removed %d existing image(s) before upload", removed_count)
    else:
        LOG.debug(" -> no pre-existing images found before upload")

    #############################
    # upload images
    #############################
    await upload_images(web, ad_cfg)


async def count_processed_markers(
    web:WebScrapingMixin,
    hidden_marker_selector:str,
    quick_dom_timeout:float,
) -> tuple[int, list[Element]]:
    """Return the number of populated image markers and the raw marker elements."""
    try:
        markers = await web._web_find_all_once(By.CSS_SELECTOR, hidden_marker_selector, quick_dom_timeout)  # noqa: SLF001 - WebScrapingMixin fast marker probe
    except TimeoutError:
        return 0, []
    return sum(1 for marker in markers if get_marker_value(marker)), markers


async def upload_images(web:WebScrapingMixin, ad_cfg:Ad) -> None:
    """Upload image files for an ad via the publishing form uploader."""
    if not ad_cfg.images:
        return

    LOG.info(" -> found %s", pluralize("image", ad_cfg.images))
    hidden_marker_selector = "input[name^='adImages'][name$='.url']"
    quick_dom_timeout = web.timeout("quick_dom")

    # Capture marker baseline before this upload attempt to avoid counting stale values
    baseline_marker_count, _baseline_marker_elements = await count_processed_markers(web, hidden_marker_selector, quick_dom_timeout)

    if baseline_marker_count:
        LOG.debug(" -> detected %d pre-existing image marker(s) before upload", baseline_marker_count)

    total_images = len(ad_cfg.images)
    for index, image in enumerate(ad_cfg.images, start = 1):
        image_upload:Element = await web.web_find(By.CSS_SELECTOR, "input[type=file]")
        LOG.info(" -> uploading image %s/%s [%s]", index, total_images, image)
        await image_upload.send_file(image)
        await web.web_sleep()

    # Wait for all images to be processed
    expected_count = len(ad_cfg.images)
    LOG.info(" -> waiting for %s to be processed...", pluralize("image", ad_cfg.images))

    async def count_processed_images() -> int:
        """Count markers populated by this upload, ignoring leftovers the cleanup could not clear."""
        current_count, _markers = await count_processed_markers(web, hidden_marker_selector, quick_dom_timeout)
        return max(0, current_count - baseline_marker_count)

    async def check_thumbnails_uploaded() -> bool:
        """Check whether all uploaded thumbnails have finished processing."""
        current_count = await count_processed_images()
        if current_count < expected_count:
            LOG.debug(" -> %d of %d images processed", current_count, expected_count)
        return current_count >= expected_count

    try:
        await web.web_await(check_thumbnails_uploaded, timeout = web.timeout("image_upload"), timeout_error_message = _("Image upload timeout exceeded"))
    except TimeoutError as ex:
        # Count the markers now; baseline_marker_elements is the pre-upload state, not the timeout state.
        current_count, populated_markers = await count_processed_markers(web, hidden_marker_selector, quick_dom_timeout)
        raise TimeoutError(
            _(
                "Not all images were uploaded within timeout. Expected %(expected)d, found %(found)d processed images. "
                "The form currently shows %(form)d populated image marker(s)."
            )
            % {
                "expected": expected_count,
                "found": max(0, current_count - baseline_marker_count),
                "form": len(populated_markers),
            }
        ) from ex

    LOG.info(" -> all images uploaded successfully")


async def _set_buy_now(web:WebScrapingMixin, *, enabled:bool) -> bool:
    """Set the direct-buy control to the given state.

    The form shows either two radio buttons or, in a newer variant, a single checkbox.

    Args:
        web: The web scraping mixin instance.
        enabled: Whether direct-buy should be enabled.

    Returns:
        False if the form has neither variant of the control.
    """
    quick_dom = web.timeout("quick_dom")
    radio_id = "ad-buy-now-true" if enabled else "ad-buy-now-false"
    if await web.web_probe(By.ID, radio_id, timeout = quick_dom):
        if not await web.web_check(By.ID, radio_id, Is.SELECTED, timeout = quick_dom):
            await web.web_click(By.ID, radio_id, timeout = quick_dom)
        return True

    checkbox_id = "ad-buy-now-condensed"
    if await web.web_probe(By.ID, checkbox_id, timeout = quick_dom):
        if await web.web_check(By.ID, checkbox_id, Is.SELECTED, timeout = quick_dom) != enabled:
            await web.web_click(By.ID, checkbox_id, timeout = quick_dom)
        return True

    return False


async def set_pricing_fields(web:WebScrapingMixin, ad_cfg:Ad, ad_defaults:AdDefaults) -> None:
    """Set pricing, direct-buy, and description fields on the ad form.

    Args:
        web: The web scraping mixin instance.
        ad_cfg: The effective ad configuration.
        ad_defaults: The configured defaults (used for description affixes).
    """
    #############################
    # set price
    #############################
    price_type = ad_cfg.price_type
    if price_type != "NOT_APPLICABLE":
        price_type_options = {"FIXED": 0, "NEGOTIABLE": 1, "GIVE_AWAY": 2}
        option_idx = price_type_options.get(price_type)
        if option_idx is not None:
            try:
                await web.web_click(By.ID, "ad-price-type")
                await web.web_click(By.ID, f"ad-price-type-menu-option-{option_idx}")
            except TimeoutError as ex:
                raise TimeoutError(_("Failed to set price type '%s'") % price_type) from ex
        if ad_cfg.price is not None:
            await web.web_set_input_value("ad-price-amount", str(ad_cfg.price))

    #############################
    # set sell_directly
    #############################
    if ad_cfg.type != "WANTED":
        sell_directly = ad_cfg.sell_directly
        if ad_cfg.shipping_type == "SHIPPING":
            if sell_directly and price_type in {"FIXED", "NEGOTIABLE"}:
                # Publishing guard: predefined shipping_options are required for direct-buy.
                # Model validator catches most cases; this is a defensive check in publishing.
                if not ad_cfg.shipping_options:
                    raise ValueError(
                        _("Direct-buy (sell_directly) requires predefined 'shipping_options'. 'shipping_costs' alone is not sufficient.")
                    )
                if not await _set_buy_now(web, enabled = True):
                    LOG.warning("Direct-buy (sell_directly) is not available for the selected category. Skipping.")
            elif not await _set_buy_now(web, enabled = False):
                # Usually harmless (many categories have no direct-buy), but must not go unnoticed if the form changes again.
                LOG.info("No direct-buy control found in the form, so direct-buy (sell_directly) could not be disabled.")
        else:
            # For PICKUP/other types: always opt out of buy-now if a control exists
            await _set_buy_now(web, enabled = False)

    #############################
    # set description
    #############################
    description = get_ad_description(ad_cfg, ad_defaults, with_affixes = True)
    await web.web_set_input_value("ad-description", description)


async def _select_button_combobox(web:WebScrapingMixin, elem_id:str, value:str) -> None:
    """Select an option from a <button role="combobox"> dropdown by its API value.

    Opens the control with a full native click sequence (pointerdown → mousedown →
    mouseup → click) and selects the matching option in a single async browser
    script execution.  Uses React fiber matching first, then DOM attribute
    matching, then normalized text fallback.  The listbox search first checks the button's ID-suffixed element,
    then the button's parentElement, then uses aria-controls/owns
    association, and finally falls back to visible document-level
    portal candidates with aria-labelledby matching.
    """
    # Use web.timeout("quick_dom") as the JS-side polling budget, converted to milliseconds.
    poll_deadline_ms = int(web.timeout("quick_dom") * 1000)
    status = await web.web_execute(page_scripts.call("select_button_combobox", elem_id, value, poll_deadline_ms))
    if not isinstance(status, dict) or not status.get("ok"):
        observed = status.get("options", []) if isinstance(status, dict) else []
        reason_code = status.get("reason", "unknown") if isinstance(status, dict) else "unknown"
        _reason_labels:dict[str, str] = {
            "button_not_found": _("Button not found"),
            "no_options_after_opening": _("No options appeared after opening"),
            "option_not_found": _("Option not found"),
        }
        reason = _reason_labels.get(reason_code, _("Unknown failure: %s") % reason_code)
        raise TimeoutError(
            _("Option '%(value)s' not found in button combobox '%(id)s': %(reason)s (observed: %(options)s)")
            % {"value": value, "id": elem_id, "reason": reason, "options": observed}
        )


_WANTED_VERSAND_SELECTORS:Final[tuple[str, ...]] = (
    'button[role="combobox"][id="versand"]',
    'button[role="combobox"][id$=".versand"]',
    'button[role="combobox"][aria-labelledby$="versand-selected-option"]',
)


async def _find_versand_combobox(web:WebScrapingMixin, timeout:float | int) -> Element | None:
    """Find the Versand combobox, probing each selector individually."""
    for css_sel in _WANTED_VERSAND_SELECTORS:
        elem = await web.web_probe(By.CSS_SELECTOR, css_sel, timeout = timeout)
        if elem is not None:
            return elem
    return None


async def set_shipping_form(web:WebScrapingMixin, ad_cfg:Ad, mode:AdUpdateStrategy = AdUpdateStrategy.REPLACE) -> None:
    """Fill the shipping type/options/costs section on the ad form."""
    shipping_type = ad_cfg.shipping_type
    if shipping_type != "NOT_APPLICABLE":
        if ad_cfg.type == "WANTED":
            # WANTED ads render shipping as a special-attribute combobox dropdown,
            # not as radio buttons.  Select by display text using the standard
            # DOM-based web_select_button_combobox (no React fiber internals).
            # See issue #930 for broader React fiber migration.
            display_text = WANTED_SHIPPING_LABELS.get(shipping_type)
            if display_text:
                try:
                    shipping_btn = await _find_versand_combobox(web, web.timeout("quick_dom"))
                    if shipping_btn is None:
                        raise TimeoutError(_("Shipping combobox button not found"))
                    btn_id = cast(str, shipping_btn.attrs.get("id"))
                    if not btn_id:
                        raise TimeoutError(_("Shipping combobox button has no id attribute"))
                    await web.web_select_button_combobox(btn_id, display_text)
                except TimeoutError as ex:
                    LOG.warning("Failed to set shipping attribute for type '%s'!", shipping_type)
                    raise TimeoutError(_("Failed to set shipping attribute for type '%s'!") % shipping_type) from ex
        else:
            await set_shipping(web, ad_cfg, mode)
    else:
        LOG.debug("Shipping step skipped - reason: NOT_APPLICABLE")


async def set_shipping(web:WebScrapingMixin, ad_cfg:Ad, mode:AdUpdateStrategy = AdUpdateStrategy.REPLACE) -> None:
    """Set shipping for non-WANTED ads (radio button or combobox flow)."""
    short_timeout = web.timeout("quick_dom")

    if await _select_shipping_combobox_if_present(web, ad_cfg, short_timeout):
        return
    if ad_cfg.shipping_type == "PICKUP":
        await _set_pickup_shipping(web, ad_cfg, short_timeout)
        return
    if ad_cfg.shipping_options:
        await _set_configured_shipping_options(web, ad_cfg, mode, short_timeout)
        return
    if ad_cfg.shipping_costs is not None:
        # Fail-fast: configured shipping_costs with no shipping_options will not
        # publish safely (Kleinanzeigen defaults may not match the article).
        raise ValueError(
            _("Individual shipping (shipping_costs) is no longer supported. "
              "Remove shipping_costs and configure predefined 'shipping_options' instead.")
        )
    await _enable_platform_default_shipping(web, short_timeout)


async def _select_shipping_combobox_if_present(
    web:WebScrapingMixin, ad_cfg:Ad, short_timeout:int | float
) -> bool:
    """PRO/commercial accounts: select shipping via special-attribute combobox.

    Returns True if the Versand combobox was found and handled, False otherwise.
    """
    shipping_combobox = await _find_versand_combobox(web, short_timeout)
    if shipping_combobox is not None:
        try:
            btn_id = cast(str, shipping_combobox.attrs.get("id"))
            if not btn_id:
                raise TimeoutError(_("Shipping combobox button has no id attribute"))
            await web.web_select_button_combobox(btn_id, WANTED_SHIPPING_LABELS[ad_cfg.shipping_type], timeout = short_timeout)
            LOG.debug("Selected shipping type via Versand combobox: %s", ad_cfg.shipping_type)
            return True
        except KeyError as ex:
            raise ValueError(_("Unsupported shipping_type: %s") % ad_cfg.shipping_type) from ex
        except TimeoutError as ex:
            LOG.debug(ex, exc_info = True)
            raise TimeoutError(_("Failed to set shipping attribute for type '%s'!") % ad_cfg.shipping_type) from ex
    return False


async def _set_pickup_shipping(
    web:WebScrapingMixin, ad_cfg:Ad, short_timeout:int | float
) -> None:
    """Set PICKUP shipping via radio button with category-fallback handling."""
    pickup_radio = await web.web_probe(By.ID, "ad-shipping-enabled-no", timeout = short_timeout)
    if pickup_radio is None:
        shipping_fieldset = await web.web_probe(By.ID, "ad-shipping-enabled", timeout = short_timeout)
        if shipping_fieldset is not None:
            raise TimeoutError(
                _("Shipping fieldset is rendered, but the pickup radio is missing; page may not be fully loaded.")
            )
        LOG.debug("PICKUP: no shipping fieldset for this category; treating as already PICKUP.")
        return
    try:
        if not await web.web_check(By.ID, "ad-shipping-enabled-no", Is.SELECTED, timeout = short_timeout):
            await web.web_click(By.ID, "ad-shipping-enabled-no", timeout = short_timeout)
    except TimeoutError as ex:
        LOG.debug(ex, exc_info = True)
        raise TimeoutError(_("Failed to set shipping attribute for type '%s'!") % ad_cfg.shipping_type) from ex


async def _set_configured_shipping_options(
    web:WebScrapingMixin, ad_cfg:Ad, mode:AdUpdateStrategy, short_timeout:int | float
) -> None:
    """Open the shipping options dialog and configure carrier selections."""
    try:
        await web.web_click(By.ID, "ad-shipping-enabled-yes", timeout = short_timeout)
        await web.web_sleep(500, 800)
    except TimeoutError as ex:
        LOG.debug("Shipping enabled toggle not found before options dialog: %s", ex)
    try:
        await web.web_click(By.ID, "ad-shipping-options")
    except TimeoutError as ex:
        # Some categories (e.g. services like 210/280) render no shipping fieldset at all.
        # Retrying can't fix that, the ad's category or shipping_type has to change.
        # Probe with the full default timeout so a slow-rendering page isn't mistaken for a category without shipping.
        if await web.web_probe(By.ID, "ad-shipping-enabled", timeout = web.timeout("default")) is None:
            raise AdFormValidationError(
                _("Category '%s' does not offer shipping. Choose a category with shipping or set shipping_type: PICKUP.")
                % ad_cfg.category
            ) from ex
        raise

    await _open_shipping_size_selection(web, short_timeout)
    await set_shipping_options(web, ad_cfg, mode)


async def _open_shipping_size_selection(
    web:WebScrapingMixin,
    short_timeout:int | float,
) -> None:
    """Reach a supported shipping size pane across Kleinanzeigen A/B variants.

    A size pane may be visible directly or behind ``Andere Versandmethoden``.
    Nested panes are unwound by at most two back steps; unsupported dialog
    states fail with a clear timeout error.

    Examples:
        A direct size pane returns immediately. An alternate-methods action is
        opened before returning. A nested carrier pane is unwound with bounded
        back navigation. A dialog exposing none of these routes times out.
    """
    max_back_steps = 2
    try:
        for back_steps in range(max_back_steps + 1):
            # Check for shipping size radios via CSS selector (redesign-safe).
            # Probe each size individually to avoid comma-separated CSS selectors
            # which can trigger CDP dom-query errors (-32000).
            size_radio:Element | None = None
            for size_value in _SHIPPING_SIZE_RADIO_VALUES:
                size_radio = await _probe_in_dialog(
                    web,
                    f'input[type="radio"][value="{size_value}"]',
                    timeout = short_timeout,
                )
                if size_radio is not None:
                    break
            if size_radio is not None:
                LOG.debug("Shipping dialog route: direct size selection (%s back step(s)).", back_steps)
                return

            # Check for "Andere Versandmethoden" button via text.
            other_methods = await web.web_probe(By.TEXT, "Andere Versandmethoden", timeout = short_timeout)
            if other_methods is not None:
                await other_methods.click()
                await web.web_sleep(300, 500)
                # Verify size radios appeared after clicking.
                for size_value in _SHIPPING_SIZE_RADIO_VALUES:
                    size_radio = await _probe_in_dialog(
                        web,
                        f'input[type="radio"][value="{size_value}"]',
                        timeout = short_timeout,
                    )
                    if size_radio is not None:
                        break
                if size_radio is not None:
                    LOG.debug("Shipping dialog route: Andere Versandmethoden (%s back step(s)).", back_steps)
                    return
                # Radios didn't appear after clicking; continue loop to try back navigation.

            if back_steps == max_back_steps:
                break
            # Try back navigation via text.
            back_button = await web.web_probe(By.TEXT, "Zur\u00fcck", timeout = short_timeout)
            if back_button is None:
                break
            await back_button.click()
            await web.web_sleep(300, 500)
    except TimeoutError as ex:
        raise TimeoutError(_("Failed to configure shipping options in dialog!")) from ex

    raise TimeoutError(_("Failed to configure shipping options in dialog!"))


async def _enable_platform_default_shipping(
    web:WebScrapingMixin, short_timeout:int | float
) -> None:
    """Enable shipping at the form level without selecting carrier options."""
    try:
        await web.web_click(By.ID, "ad-shipping-enabled-yes", timeout = short_timeout)
    except TimeoutError as ex:
        LOG.debug("Shipping enabled toggle not found: %s", ex)

    LOG.debug(
        "No shipping options and no shipping_costs configured; "
        "shipping is enabled at the form level but no carrier/package is selected."
    )


async def set_shipping_options(web:WebScrapingMixin, ad_cfg:Ad, mode:AdUpdateStrategy = AdUpdateStrategy.REPLACE) -> None:
    """Configure shipping options dialog (carrier selection)."""
    if not ad_cfg.shipping_options:
        raise ValueError(_("shipping_options must be provided"))

    # Resolve user-facing config names to carrier codes
    try:
        wanted_carrier_codes = [CARRIER_CODE_BY_OPTION[opt] for opt in set(ad_cfg.shipping_options)]
    except KeyError as ex:
        raise KeyError(_("Unknown shipping option(s), please refer to the documentation/README: %s") % ad_cfg.shipping_options) from ex

    # Determine the size group — all options must belong to the same group
    size_info = {SIZE_INFO_BY_CARRIER_CODE[code] for code in wanted_carrier_codes}
    if len(size_info) != 1:
        raise ValueError(_("You can only specify shipping options for one package size!"))
    ((shipping_size, shipping_radio_value),) = size_info
    wanted_codes = set(wanted_carrier_codes)
    all_codes_for_size = CARRIER_CODES_BY_SIZE[shipping_size]

    short_timeout = web.timeout("quick_dom")

    try:
        # Select the size group via radio button value (e.g. "SMALL", "MEDIUM", "LARGE").
        # Use CSS selector scoped to the open dialog (redesign-safe).
        shipping_size_radio = await _find_in_dialog(
            web,
            f'input[type="radio"][value="{shipping_radio_value}"]',
            timeout = short_timeout,
            error_message = _("Failed to configure shipping options in dialog!"),
        )
        shipping_size_radio_is_checked = shipping_size_radio.attrs.get("checked") is not None

        if not shipping_size_radio_is_checked:
            LOG.debug("Selecting size '%s' (radio value=%s)", shipping_size, shipping_radio_value)
            await shipping_size_radio.click()

        await web.web_sleep(300, 500)
        weiter_btn = await web.web_find(By.TEXT, "Weiter", timeout = short_timeout)
        await weiter_btn.click()
        await web.web_sleep(500, 800)

        # Toggle package checkboxes by carrier code value attribute.
        # IMPORTANT: REPLACE intentionally uses the same state-based sync as MODIFY.
        # Live DOM defaults after "Weiter" are not stable across size/category (issue #956),
        # so we must read current checkbox state and reconcile with desired state.
        LOG.debug("Using state-based shipping option sync for mode '%s'", mode)
        LOG.debug("Processing %d packages for size '%s'", len(all_codes_for_size), shipping_size)

        # Select wanted carriers before deselecting unwanted ones: the redesigned dialog
        # clears its carrier list as soon as no carrier is selected.
        for carrier_code in sorted(all_codes_for_size, key = lambda code: code not in wanted_codes):
            checkbox = await _find_in_dialog(
                web,
                f'input[type="checkbox"][value="{carrier_code}"]',
                timeout = short_timeout,
                error_message = _("Failed to configure shipping options in dialog!"),
            )
            is_checked = checkbox.attrs.get("checked") is not None
            should_be_checked = carrier_code in wanted_codes

            LOG.debug("Carrier '%s': checked=%s, wanted=%s", carrier_code, is_checked, should_be_checked)

            if is_checked != should_be_checked:
                LOG.debug("Toggling carrier '%s'", carrier_code)
                await checkbox.click()
    except TimeoutError as ex:
        LOG.debug(ex, exc_info = True)
        raise TimeoutError(_("Failed to configure shipping options in dialog!")) from ex

    try:
        # Click apply button
        fertig_btn = await web.web_find(By.TEXT, "Fertig", timeout = short_timeout)
        await fertig_btn.click()
    except TimeoutError as ex:
        raise TimeoutError(_("Unable to close shipping dialog!")) from ex


async def _set_condition(web:WebScrapingMixin, condition_value:str) -> bool:
    """Try to set condition via dialog path.

    Returns True when dialog handling succeeded, otherwise False to indicate
    that caller should use generic special-attribute handling.
    """
    canonical_value, legacy_value = normalize_condition(condition_value)
    if legacy_value is not None:
        LOG.warning("Condition value [%s] is deprecated; update your config to [%s].", legacy_value, canonical_value)

    short_timeout = web.timeout("quick_dom")

    # On the redesigned form, find the condition trigger via CSS label association.
    # The trigger is a <button aria-haspopup="dialog"> that is a cousin of the
    # <label for*=".condition"> — they share a common ancestor div.
    # nodriver CSS doesn't support ::has() or complex sibling combinators reliably,
    # so use JS to locate the trigger.
    trigger_info = await web.web_execute(page_scripts.call("condition_dialog_trigger"))

    try:
        ti = json.loads(trigger_info) if isinstance(trigger_info, str) else {}
    except (json.JSONDecodeError, TypeError):
        LOG.debug("Condition dialog trigger returned malformed data for [%s]; falling back to generic handler.", condition_value)
        return False
    if not ti.get("found"):
        LOG.debug("Condition dialog trigger not available for [%s]; falling back to generic handler.", condition_value)
        return False

    trigger_id = ti.get("id", "")
    trigger_controls = ti.get("ariaControls", "")
    LOG.debug("Condition dialog trigger resolved: id='%s', aria-controls='%s'", trigger_id, trigger_controls)

    # Some categories render condition as a combobox and the broad dialog-trigger XPath
    # may accidentally resolve to shipping controls (for example: id='ad-shipping-options').
    # In that case we deliberately skip the dialog path and fall back to generic handling.
    if "shipping" in trigger_id.lower() or "shipping" in trigger_controls.lower():
        LOG.debug(
            "Condition dialog trigger appears to be shipping-related (id='%s', aria-controls='%s'); skipping dialog path for condition_s.",
            trigger_id,
            trigger_controls,
        )
        return False

    # CONDITION_GERMAN_TO_API maps German legacy condition tiers to English API
    # values. Some legacy tiers are intentionally collapsed by the API
    # (e.g. "sehr_gut" / legacy "very good" maps to "like_new").
    # Build candidate_values by probing canonical_value first to avoid quick_dom
    # timeout delays on the current API-valued dialog, then legacy_value as fallback.
    candidate_values:list[str] = [canonical_value]
    if legacy_value is not None:
        candidate_values.append(legacy_value)

    try:
        # Click the trigger button via JS (we located it above but need the actual element).
        # Use its ID when available; otherwise use the marker on the located button.
        if trigger_id:
            trigger_btn = await web.web_find(By.ID, trigger_id, timeout = short_timeout)
            await trigger_btn.click()
        else:
            hp_btn = await web.web_probe(By.CSS_SELECTOR, 'button[data-kab-condition-trigger="true"]', timeout = short_timeout)
            if hp_btn is None:
                raise TimeoutError(_("Condition dialog trigger button not found"))
            await hp_btn.click()

        # Wait for dialog to open (CSS selector — redesign-safe).
        # Probe both native <dialog open> and ARIA [role="dialog"] variants.
        for dialog_sel in _OPEN_DIALOG_SELECTORS:
            try:
                await web.web_find(By.CSS_SELECTOR, dialog_sel, timeout = short_timeout)
                break
            except TimeoutError:
                continue
        else:
            raise TimeoutError(_("Condition dialog did not open"))
        condition_radio = None
        for candidate in candidate_values:
            condition_radio = await _probe_in_dialog(
                web,
                f'input[type="radio"][value="{candidate}"]',
                timeout = short_timeout,
            )
            if condition_radio is not None:
                break
        if condition_radio is None:
            raise TimeoutError(_("No condition radio matched values %(values)s") % {"values": candidate_values})
        condition_radio_id = str(condition_radio.attrs.get("id") or "")
        if condition_radio_id:
            try:
                label_elem = await _find_in_dialog(
                    web,
                    f'label[for="{condition_radio_id}"]',
                    timeout = short_timeout,
                    error_message = _("Condition dialog label not found"),
                )
                await label_elem.click()
            except TimeoutError:
                await condition_radio.click()
        else:
            await condition_radio.click()
    except TimeoutError as ex:
        LOG.debug("Unable to select condition [%s]", condition_value, exc_info = True)
        raise TimeoutError(_("Failed to set attribute '%s'") % "condition_s") from ex

    try:
        # Click accept button
        bestaetigen_btn = await web.web_find(By.TEXT, "Best\u00e4tigen", timeout = short_timeout)
        await bestaetigen_btn.click()
    except TimeoutError as ex:
        raise TimeoutError(_("Unable to close condition dialog!")) from ex

    return True


def _build_special_attribute_xpath(normalized_special_attribute_key:str, special_attribute_key:str) -> str:
    """Build an XPath expression that matches attribute fields by six patterns."""
    id_suffix_literal = xpath_literal(f".{normalized_special_attribute_key}")
    name_suffix_literal = xpath_literal(f".{normalized_special_attribute_key}]")
    name_plus_literal = xpath_literal(f".{normalized_special_attribute_key}+")
    bare_id_literal = xpath_literal(normalized_special_attribute_key)
    bare_name_literal = xpath_literal(f"attributeMap[{normalized_special_attribute_key}]")
    original_key_literal = xpath_literal(special_attribute_key)
    # Match attribute fields by six patterns:
    # 1) exact id                 -> @id={bare_id_literal}
    # 2) dotted id suffix         -> ... = {id_suffix_literal}
    # 3) exact attributeMap name  -> @name={bare_name_literal}
    # 4) dotted name suffix       -> ... = {name_suffix_literal}
    # 5) compound key marker      -> contains(@name, {name_plus_literal})
    # 6) original config key      -> contains(@name, {original_key_literal}) for compound keys
    return (
        "//*["
        f"@id={bare_id_literal}"
        f" or (contains(@id, '.') and substring(@id, string-length(@id) - string-length({id_suffix_literal}) + 1) = {id_suffix_literal})"
        f" or @name={bare_name_literal}"
        f" or (contains(@name, '.') and substring(@name, string-length(@name) - string-length({name_suffix_literal}) + 1) = {name_suffix_literal})"
        f" or contains(@name, {name_plus_literal})"
        f" or contains(@name, {original_key_literal})"
        "]"
    )


def _special_attribute_candidate_priority(elem:Element) -> tuple[int, int]:
    """Compute a sorting priority for a special-attribute candidate element."""
    local_name = elem.local_name
    elem_type = str(cast(Any, elem.attrs.get("type")) or "").lower()
    role = str(cast(Any, elem.attrs.get("role")) or "").lower()

    if local_name == "button" and role == "combobox":
        return (0, 0)
    if local_name == "input" and elem_type in {"text", ""} and role == "combobox":
        return (1, 0)
    if local_name == "select":
        return (2, 0)
    if elem_type == "checkbox":
        return (3, 0)
    if local_name in {"input", "textarea"} and elem_type != "hidden":
        return (4, 0)
    if elem_type == "hidden":
        return (9, 1)
    return (8, 0)


def _describe_special_attribute_candidate(elem:Element) -> str:
    """Return a short human-readable description of a special-attribute candidate."""
    elem_id = cast(str | None, elem.attrs.get("id"))
    elem_name = cast(str | None, elem.attrs.get("name"))
    elem_type = cast(str | None, elem.attrs.get("type"))
    elem_role = cast(str | None, elem.attrs.get("role"))
    return f"{elem.local_name}#'{elem_id}' name='{elem_name}' type='{elem_type}' role='{elem_role}'"


def _pick_special_attribute_candidate(candidates:Sequence[Element], special_attribute_key:str) -> Element:
    """Pick the best special-attribute candidate from a list of matching elements."""
    ensure(candidates, f"No candidates found for special attribute [{special_attribute_key}]")
    ranked_candidates = sorted(
        enumerate(candidates),
        key = lambda entry: (_special_attribute_candidate_priority(entry[1]), entry[0]),
    )
    selected_idx, selected = ranked_candidates[0]

    if len(candidates) > 1:
        debug_candidates = ", ".join(f"#{idx}:{_describe_special_attribute_candidate(candidate)}" for idx, candidate in enumerate(candidates))
        LOG.debug(
            "Attribute field '%s' matched %s elements. Selected #%s: %s. Candidates: %s",
            special_attribute_key,
            len(candidates),
            selected_idx,
            _describe_special_attribute_candidate(selected),
            debug_candidates,
        )

    return selected


async def _resolve_special_attribute_element(
    web:WebScrapingMixin,
    special_attr_xpath:str,
    special_attribute_key:str,
) -> Element:
    """Find DOM candidates for a special attribute and pick the best match."""
    special_attr_candidates:list[Element] = []
    try:
        special_attr_candidates = await web.web_find_all(By.XPATH, special_attr_xpath)
    except TimeoutError:
        # XPath via CDP dom.perform_search is unreliable on redesigned pages;
        # fall through to the CSS selector fallback below.
        pass

    if not special_attr_candidates:
        # XPath via CDP dom.perform_search is unreliable on the redesigned
        # Astro/Tailwind form. Fall back to CSS selectors scoped by id/name.
        # Probe each pattern individually to avoid comma-separated CSS selectors
        # which can trigger CDP dom-query errors (-32000).
        # Use the same normalization as _build_special_attribute_xpath:
        # strip trailing _<suffix> (e.g. art_s -> art) then take last dot-segment.
        normalized_key = re.sub(r"_[a-z]+$", "", special_attribute_key).rsplit(".", maxsplit = 1)[-1]
        css_patterns = [
            f"#{normalized_key}",
            f"[id$='.{normalized_key}']",
            f"[name='attributeMap[{normalized_key}]']",
            f"[name$='.{normalized_key}]']",
            f"[name*='.{normalized_key}+']",
            f"[name*='{normalized_key}']",
        ]
        for css_sel in css_patterns:
            try:
                found = await web.web_find_all(By.CSS_SELECTOR, css_sel)
                special_attr_candidates.extend(found)
            except TimeoutError:
                # Selector didn't match any elements; try the next pattern.
                pass
            if special_attr_candidates:
                break

    return _pick_special_attribute_candidate(special_attr_candidates, special_attribute_key)


async def _set_special_attribute_input(
    web:WebScrapingMixin,
    special_attr_elem:Element,
    special_attribute_key:str,
    special_attribute_value_str:str,
) -> None:
    """Set a special attribute value on the matched DOM element.

    Inspects the element's type/role and dispatches to the appropriate
    setter: button combobox (hidden input), select, checkbox,
    button combobox, input combobox, or text input.
    """
    elem_id = cast(str | None, special_attr_elem.attrs.get("id"))
    elem_type = str(cast(Any, special_attr_elem.attrs.get("type")) or "").lower()
    elem_role = str(cast(Any, special_attr_elem.attrs.get("role")) or "").lower()
    elem_name = cast(str | None, special_attr_elem.attrs.get("name"))
    if elem_id:
        elem_selector_type = By.ID
        elem_selector_value = elem_id
    elif elem_name:
        elem_selector_type = By.CSS_SELECTOR
        elem_selector_value = f"[name='{elem_name}']"
    else:
        raise TimeoutError(_("Failed to set attribute '%s'") % special_attribute_key)

    button_value = special_attribute_value_str
    normalized_key = re.sub(r"_[a-z]+$", "", special_attribute_key).rsplit(".", maxsplit = 1)[-1]
    if (
        special_attribute_key.startswith("baby_kinderkleidung.")
        and normalized_key == "groesse"
        and re.fullmatch(r"\d+\s*/\s*\d+", special_attribute_value_str.strip())
    ):
        # The redesigned child-clothing form has individual numeric sizes
        # and an "Andere Größe" option, but no combined ranges such as 158/164.
        button_value = "andere_groesse"

    # If the only match was a hidden backing input, search for the
    # associated <button role="combobox"> by walking up the DOM tree.
    if elem_type == "hidden":
        LOG.debug("Attribute field '%s': only matched hidden input, searching for associated button combobox...", special_attribute_key)
        hidden_input_name = special_attr_elem.attrs.get("name")
        if not hidden_input_name:
            raise TimeoutError(_("Failed to set attribute '%s'") % special_attribute_key)
        associated_button_id = await web._find_associated_button_combobox(  # noqa: SLF001 - WebScrapingMixin DOM helper
            hidden_input_name = str(hidden_input_name)
        )
        if associated_button_id is None:
            raise TimeoutError(_("Failed to set attribute '%s'") % special_attribute_key)
        LOG.debug("Attribute field '%s': found associated button combobox id='%s'", special_attribute_key, associated_button_id)
        await _select_button_combobox(web, associated_button_id, button_value)
        return  # NO log here — caller logs success

    if special_attr_elem.local_name == "select":
        LOG.debug("Attribute field '%s' seems to be a select...", special_attribute_key)
        await web.web_select(elem_selector_type, elem_selector_value, special_attribute_value_str)
    elif elem_type == "checkbox":
        LOG.debug("Attribute field '%s' seems to be a checkbox...", special_attribute_key)
        truthy_values = {"1", "true", "yes", "on", "ja", "checked"}
        falsy_values = {"", "0", "false", "no", "off", "nein", "unchecked", "none"}
        normalized_checkbox_value = special_attribute_value_str.strip().lower()
        if normalized_checkbox_value in truthy_values:
            desired_checked = True
        elif normalized_checkbox_value in falsy_values:
            desired_checked = False
        else:
            LOG.debug(
                "Attribute field '%s' has unsupported checkbox value '%s'.",
                special_attribute_key,
                special_attribute_value_str,
            )
            raise TimeoutError(_("Failed to set attribute '%s'") % special_attribute_key)

        current_checked_attr = special_attr_elem.attrs.get("checked")
        if isinstance(current_checked_attr, bool):
            current_checked = current_checked_attr
        else:
            normalized_current_checked = str(current_checked_attr).strip().lower() if current_checked_attr is not None else ""
            current_checked = normalized_current_checked not in falsy_values

        if desired_checked != current_checked:
            await web.web_click(elem_selector_type, elem_selector_value)
    elif special_attr_elem.local_name == "button" and elem_role == "combobox":
        LOG.debug("Attribute field '%s' seems to be a button combobox (click-to-open dropdown)...", special_attribute_key)
        ensure(elem_id, f"No id available for button combobox special attribute [{special_attribute_key}]")
        await _select_button_combobox(web, cast(str, elem_id), button_value)
    elif elem_role == "combobox" and elem_type in {"text", ""} and special_attr_elem.local_name == "input":
        LOG.debug("Attribute field '%s' seems to be a Combobox (i.e. text input with filtering dropdown)...", special_attribute_key)
        combobox_value = special_attribute_value_str
        if normalized_key == "brand":
            brand_slug = special_attribute_value_str.strip().casefold()
            if brand_slug == "other" and special_attribute_key.startswith(("kleidung_damen.", "kleidung_herren.")):
                combobox_value = "Sonstige"
            else:
                combobox_value = _BRAND_COMBOBOX_LABELS.get(brand_slug, special_attribute_value_str)
        await web.web_select_combobox(elem_selector_type, elem_selector_value, combobox_value)
    else:
        LOG.debug("Attribute field '%s' seems to be a text input...", special_attribute_key)
        await web.web_input(elem_selector_type, elem_selector_value, special_attribute_value_str)


async def set_special_attributes(web:WebScrapingMixin, ad_cfg:Ad) -> None:
    """Set special attributes (condition, brand, etc.) on the publishing form.

    Iterates configured special attributes, resolves the form element via XPath
    or CSS fallback, and dispatches to the appropriate input handler.
    """
    if not ad_cfg.special_attributes:
        return

    LOG.debug("Found %i special attributes", len(ad_cfg.special_attributes))
    for special_attribute_key, special_attribute_value in ad_cfg.special_attributes.items():
        # Ensure special_attribute_value is treated as a string
        special_attribute_value_str = str(special_attribute_value)
        normalized_special_attribute_key = re.sub(r"_[a-z]+$", "", special_attribute_key).rsplit(".", maxsplit = 1)[-1]
        if not SPECIAL_ATTRIBUTE_TOKEN_RE.fullmatch(normalized_special_attribute_key):
            LOG.debug(
                "Attribute field '%s' has unsupported normalized key '%s'.",
                special_attribute_key,
                normalized_special_attribute_key,
            )
            raise TimeoutError(_("Failed to set attribute '%s'") % special_attribute_key)

        if normalized_special_attribute_key == "condition":
            LOG.debug("Special attribute [%s]: trying dedicated condition dialog path", special_attribute_key)
            if await _set_condition(web, special_attribute_value_str):
                LOG.debug("Special attribute [%s]: condition dialog path succeeded", special_attribute_key)
                continue

            LOG.info("Condition dialog not available, falling back to generic attribute handler for [%s]...", special_attribute_key)
            special_attribute_value_str = normalize_condition(special_attribute_value_str)[0]

        LOG.debug("Setting special attribute [%s] to [%s]...", special_attribute_key, special_attribute_value_str)
        special_attr_xpath = _build_special_attribute_xpath(normalized_special_attribute_key, special_attribute_key)

        quick_dom = web.timeout("quick_dom")
        if special_attribute_key == "condition_s":
            special_attr_probe = None
            try:
                special_attr_probe = await web.web_probe(By.XPATH, special_attr_xpath, timeout = quick_dom)
            except TimeoutError:
                # XPath probe failed on redesigned page; fall through to CSS fallback.
                pass
            if special_attr_probe is None:
                # XPath fallback: try CSS selectors for the condition attribute.
                # The redesigned form uses name="attributeMap[sonstiges.condition]"
                # and label[for="sonstiges.condition"].
                for cond_css in (
                    "label[for*='.condition']",
                    "[name*='condition']",
                    "[id*='condition']",
                ):
                    special_attr_probe = await web.web_probe(By.CSS_SELECTOR, cond_css, timeout = quick_dom)
                    if special_attr_probe is not None:
                        break
            if special_attr_probe is None:
                LOG.warning("Special attribute '%s' is not available for the selected category. Skipping.", special_attribute_key)
                continue

        try:
            special_attr_elem = await _resolve_special_attribute_element(web, special_attr_xpath, special_attribute_key)
        except AssertionError as ex:
            LOG.debug(
                "Attribute field '%s' (normalized: '%s') could not be found.",
                special_attribute_key,
                normalized_special_attribute_key,
            )
            if special_attribute_key == "condition_s":
                LOG.warning("Special attribute '%s' is not available for the selected category. Skipping.", special_attribute_key)
                continue
            raise TimeoutError(_("Failed to set attribute '%s'") % special_attribute_key) from ex

        try:
            await _set_special_attribute_input(web, special_attr_elem, special_attribute_key, special_attribute_value_str)
        except TimeoutError as ex:
            LOG.debug("Failed to set attribute field '%s' via known input types: %s", special_attribute_key, ex)
            raise TimeoutError(_("Failed to set attribute '%s'") % special_attribute_key) from ex
        LOG.debug("Successfully set attribute field [%s] to [%s]...", special_attribute_key, special_attribute_value_str)


async def fill_ad_form(
    web:WebScrapingMixin,
    ad_file:str,
    ad_cfg:Ad,
    mode:AdUpdateStrategy,
    *,
    ad_defaults:AdDefaults,
) -> None:
    """Fill the ad creation/edit form — category, attributes, shipping, price,
    sell-directly, description, contact, and images."""

    #############################
    # set ad type (WANTED ads need to select the wanted-ad radio before form sections render)
    #############################
    if ad_cfg.type == "WANTED":
        await web.web_click(By.ID, "ad-type-WANTED")

    #############################
    # set category (before title to avoid form reset clearing title)
    #############################
    await set_category(
        web, category = ad_cfg.category, ad_file = ad_file, product_title = ad_cfg.title, special_attributes = ad_cfg.special_attributes,
    )
    await web.web_sleep()  # wait for category-dependent fields to render before setting attributes

    #############################
    # set special attributes
    #############################
    await set_special_attributes(web, ad_cfg)

    #############################
    # set shipping type/options/costs
    #############################
    await set_shipping_form(web, ad_cfg, mode)

    await set_pricing_fields(web, ad_cfg, ad_defaults)

    await set_contact_fields(web, ad_cfg.contact)

    await fill_image_section(web, ad_cfg, mode = mode)
