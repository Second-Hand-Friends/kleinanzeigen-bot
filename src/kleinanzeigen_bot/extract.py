# SPDX-FileCopyrightText: © Sebastian Thomschke and contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-ArtifactOfProjectHomePage: https://github.com/Second-Hand-Friends/kleinanzeigen-bot/
import asyncio
import errno
import html
import http.client as http_client
import os
import stat
import time
from collections.abc import Callable
from gettext import gettext as _
from string import Formatter

import json, mimetypes, re, shutil  # isort: skip
import urllib.error as urllib_error
import urllib.parse as urllib_parse
import urllib.request as urllib_request
from datetime import datetime
from pathlib import Path
from typing import Any, Final, cast

from nodriver.core.connection import ProtocolException
from pydantic import TypeAdapter

from kleinanzeigen_bot.model.ad_model import ContactPartial

from . import category_picker
from .model.ad_model import OPTION_NAME_BY_CARRIER_CODE, AdPartial, validate_condition_api_mapping
from .model.config_model import AutoPriceReductionConfig, Config
from .utils import dicts, files, i18n, loggers, misc, page_scripts, reflect
from .utils.web_scraping_mixin import Browser, By, WebScrapingMixin

__all__ = [
    "AdExtractor",
]

LOG:Final[loggers.Logger] = loggers.get_logger(__name__)

_BREADCRUMB_MIN_DEPTH:Final[int] = 2
_CATEGORY_PATH_WITH_ATTRIBUTE_LEN:Final[int] = 3  # e.g. 161/227/playstation
BREADCRUMB_RE = re.compile(r"/c(\d+)")
_MAX_FILENAME_COMPONENT_LENGTH:Final[int] = 255
_DOWNLOAD_STEM_SUFFIX_BUDGET:Final[int] = len("__img9999.jpeg")
_ISLAND_ENVELOPE_LENGTH:Final[int] = 2
_STAGING_DIR_PREFIX:Final[str] = ".tmp-"
_BACKUP_DIR_PREFIX:Final[str] = ".bak-"
_RMTREE_RETRY_ATTEMPTS:Final[int] = 5
_RMTREE_RETRY_DELAY_SECONDS:Final[float] = 0.25
_LOG_SNIPPET_LIMIT:Final[int] = 120
_ELLIPSIS:Final[str] = "..."
_ELLIPSIS_LEN:Final[int] = len(_ELLIPSIS)
_AD_DIMENSIONS_RE:Final[re.Pattern[str]] = re.compile(r'\{[^{}]*"ad_attributes"[^{}]*\}')
# Narrower fallback for the dimensions object above: a single dimension value containing a curly
# brace (e.g. click_campaign_parameters) truncates that match, but the attributes are still usable.
_AD_ATTRIBUTES_RE:Final[re.Pattern[str]] = re.compile(r'"ad_attributes"\s*:\s*"([^"]*)"')
# ad_type as published in the dimensions; the anonymous ad page uses "OFFERED", BelenConf "OFFER"
_AD_TYPE_DIMENSION_TO_API:Final[dict[str, str]] = {"OFFER": "OFFER", "OFFERED": "OFFER", "WANTED": "WANTED"}
_AD_PAGE_URL_PREFIX:Final[str] = "https://www.kleinanzeigen.de/s-anzeige/"
# Selected shipping options in the ad edit form: hidden inputs and the island prop.
_EDIT_FORM_SHIPPING_INPUT_PATTERN:Final[re.Pattern[str]] = re.compile(r'name="shippingOptions\[\d+\]\.id"\s+value="([A-Z]+_\d{3})"')
_EDIT_FORM_SHIPPING_ISLAND_PATTERN:Final[re.Pattern[str]] = re.compile(r"&quot;shippingOptions&quot;:\[1,\[(.*?)\]\]")
_CARRIER_CODE_PATTERN:Final[re.Pattern[str]] = re.compile(r'"([A-Z]+_\d{3})"')
_OWNED_AD_TITLE_DECORATION_PREFIXES:Final[tuple[str, ...]] = ("Gelöscht",)
_OWNED_AD_TITLE_DECORATION_RE:Final[re.Pattern[str]] = re.compile(
    rf"^(?:{'|'.join(re.escape(prefix) for prefix in _OWNED_AD_TITLE_DECORATION_PREFIXES)})\s*•\s*"
)
_CONDITION_DISPLAY_TO_API:Final[dict[str, str]] = {
    "neu": "new",
    "sehr gut": "like_new",
    "gut": "ok",
    "in ordnung": "alright",
    "defekt": "defect",
}
validate_condition_api_mapping("_CONDITION_DISPLAY_TO_API", _CONDITION_DISPLAY_TO_API)
_LABEL_TO_KEY:Final[dict[str, str]] = {
    "art": "art_s",
    "zustand": "condition_s",
}
DOWNLOAD_CREATION_DATE_SELECTOR:Final[str] = "#viewad-extra-info > div:nth-child(1) > span:nth-child(2)"


class _TrustedHostRedirectHandler(urllib_request.HTTPRedirectHandler):
    """Follows redirects only while ``is_trusted`` accepts the target.

    Returning ``None`` makes urllib raise the underlying ``HTTPError`` instead of
    following the redirect, which the caller treats as a failed fetch.
    """

    def __init__(self, is_trusted:Callable[[str], bool]) -> None:
        self._is_trusted = is_trusted

    def redirect_request(  # noqa: PLR0917 signature is fixed by urllib
        self,
        req:urllib_request.Request,
        fp:Any,
        code:int,
        msg:str,
        headers:Any,
        newurl:str,
    ) -> urllib_request.Request | None:
        if not self._is_trusted(newurl):
            LOG.debug("Blocked untrusted redirect target during anonymous fallback: %s", newurl)
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _is_retryable_rmtree_error(error:BaseException) -> bool:
    if isinstance(error, PermissionError):
        return True

    if not isinstance(error, OSError):
        return False

    if getattr(error, "winerror", None) in {5, 32}:
        return True

    return error.errno in {errno.EACCES, errno.EPERM, errno.EBUSY}


def _handle_rmtree_onexc(func:Any, path:str, error:BaseException) -> None:
    if not _is_retryable_rmtree_error(error):
        raise error

    if os.name == "nt":
        try:
            current_mode = os.stat(path).st_mode
        except OSError:
            current_mode = None

        if current_mode is not None:
            try:
                os.chmod(path, current_mode | stat.S_IWRITE)
            except OSError:  # Best-effort only; retries handle transient access issues.
                pass

    func(path)


def _remove_tree_with_retries(path:Path) -> None:
    if not path.exists():
        return

    last_error:OSError | None = None
    for attempt in range(_RMTREE_RETRY_ATTEMPTS):
        try:
            shutil.rmtree(path, onexc = _handle_rmtree_onexc)
            return
        except FileNotFoundError:
            return
        except OSError as error:
            if not _is_retryable_rmtree_error(error):
                raise

            last_error = error
            if not path.exists():
                return

            if attempt + 1 < _RMTREE_RETRY_ATTEMPTS:
                time.sleep(_RMTREE_RETRY_DELAY_SECONDS)

    if path.exists() and last_error is not None:
        raise last_error


def _render_name_with_budget(template:str, ad_id:int, title:str, max_length:int) -> tuple[str, bool, bool]:
    """Pure renderer for download name templates with priority-based truncation.

    Returns:
        (rendered_name, id_truncated, title_truncated) — where rendered_name is
        the final sanitized result.
    """
    sanitized_title = misc.sanitize_folder_name(title, max_length)
    parsed_template = list(Formatter().parse(template))
    id_value = str(ad_id)

    has_id = any(field == "id" for _, field, _, _ in parsed_template if field)
    id_rendered = False

    parts:list[str] = []
    current_length = 0

    id_truncated = False
    title_truncated = False

    for index, (literal_text, field_name_part, _format_spec, _conversion) in enumerate(parsed_template):
        remaining_length = max_length - current_length
        # Reserve budget for not-yet-rendered {id} placeholders.
        reserved_for_priority = len(id_value) if has_id and not id_rendered else 0
        literal_length = min(len(literal_text), max(0, remaining_length - reserved_for_priority))
        parts.append(literal_text[:literal_length])
        current_length += literal_length

        if field_name_part is None:
            continue

        remaining_length = max_length - current_length

        if field_name_part == "id":
            id_part = id_value[:remaining_length]
            parts.append(id_part)
            current_length += len(id_part)
            id_rendered = True
            if len(id_part) < len(id_value):
                id_truncated = True
            continue

        if field_name_part == "title":
            reserved_for_id = len(id_value) if has_id and not id_rendered else 0
            reserved_for_future_literals = sum(len(future_literal) for future_literal, _field, _fmt, _conv in parsed_template[index + 1:])
            available_for_title = max(0, remaining_length - reserved_for_id - reserved_for_future_literals)
            title_part = sanitized_title[:available_for_title]
            parts.append(title_part)
            current_length += len(title_part)
            if len(title_part) < len(sanitized_title):
                title_truncated = True
            continue

    rendered_name = "".join(parts).strip()
    result = misc.sanitize_folder_name(rendered_name, max_length)

    return result, id_truncated, title_truncated


class AdExtractor(WebScrapingMixin):
    """
    Wrapper class for ad extraction that uses an active bot´s browser session to extract specific elements from an ad page.
    """

    def __init__(
        self,
        browser:Browser,
        config:Config,
        download_dir:Path,
        published_ads_by_id:dict[int, dict[str, Any]] | None = None,
    ) -> None:
        super().__init__()
        self.browser = browser
        self.config:Config = config
        self.download_dir:Path = download_dir
        self.published_ads_by_id:dict[int, dict[str, Any]] = published_ads_by_id or {}

    @staticmethod
    def _truncate_log_snippet(value:str, *, max_length:int = _LOG_SNIPPET_LIMIT) -> str:
        """Return a concise preview for log output."""
        if max_length <= 0:
            return ""
        if len(value) <= max_length:
            return value
        if max_length <= _ELLIPSIS_LEN:
            return _ELLIPSIS[:max_length]
        return value[: max_length - _ELLIPSIS_LEN] + _ELLIPSIS

    @staticmethod
    def _log_download_name_truncation(
        *,
        template:str,
        max_length:int,
        id_value:str,
        title_value:str,
        rendered:str,
        id_truncated:bool,
        title_truncated:bool,
    ) -> None:
        """Log truncation warnings for download name placeholder values."""
        template_preview = AdExtractor._truncate_log_snippet(template)
        title_preview = AdExtractor._truncate_log_snippet(title_value)
        rendered_preview = AdExtractor._truncate_log_snippet(rendered)

        if id_truncated:
            LOG.warning(
                "Download name truncated {id} placeholder: template='%s', max_length=%d, id='%s', rendered='%s'",
                template_preview,
                max_length,
                id_value,
                rendered_preview,
            )
        if title_truncated:
            LOG.warning(
                "Download name truncated {title} placeholder: template='%s', max_length=%d, title='%s', rendered='%s'",
                template_preview,
                max_length,
                title_preview,
                rendered_preview,
            )

    def _render_download_name_with_budget(self, template:str, ad_id:int, title:str, max_length:int) -> str:
        """
        Render a download name template within length constraints.

        Priority order (highest to lowest):
        1. {id} placeholder - protected, only truncated as last resort
        2. Literal text - preserved after {id} and before {title}
        3. {title} placeholder - truncated first under budget pressure

        Emits warnings if {id} or {title} placeholders are truncated.

        Note: Template validation ensures at most one {id} and one {title} placeholder.

        Args:
            template: Format string with {id} and/or {title} placeholders
            ad_id: The ad ID to substitute for {id}
            title: The ad title to substitute for {title}
            max_length: Maximum length of the rendered name

        Returns:
            Rendered and sanitized name within max_length
        """
        rendered, id_truncated, title_truncated = _render_name_with_budget(
            template, ad_id, title, max_length
        )

        # Emit warnings for truncation (log messages in English, no translation)
        if id_truncated or title_truncated:
            self._log_download_name_truncation(
                template = template,
                max_length = max_length,
                id_value = str(ad_id),
                title_value = misc.sanitize_folder_name(title, max_length),
                rendered = rendered,
                id_truncated = id_truncated,
                title_truncated = title_truncated,
            )

        return rendered

    def _render_download_ad_file_stem(self, ad_id:int, title:str) -> str:
        max_stem_length = _MAX_FILENAME_COMPONENT_LENGTH - _DOWNLOAD_STEM_SUFFIX_BUDGET
        return self._render_download_name_with_budget(self.config.download.ad_file_name_template, ad_id, title, max_stem_length)

    def _render_download_folder_name(self, ad_id:int, title:str) -> str:
        return self._render_download_name_with_budget(self.config.download.folder_name_template, ad_id, title, self.config.download.folder_name_max_length)

    async def download_ad(
        self,
        ad_id:int,
        *,
        active:bool | None = None,
        owned_overview:bool = False,
    ) -> None:
        """
        Downloads an ad to a specific location, specified by config and ad ID.
        NOTE: Requires that the driver session currently is on the ad page.

        :param ad_id: the ad ID
        :param active: optional override for ad activity state
        :param owned_overview: whether the ad was discovered in the user's overview
        """

        download_dir = self.download_dir
        LOG.info("Using download directory: %s", download_dir)

        # Extract ad info into a staging directory and determine final target directory
        ad_cfg, staging_dir, final_dir, ad_file_stem = await self._extract_ad_page_info_with_directory_handling(
            download_dir,
            ad_id,
            active_override = active,
            owned_overview = owned_overview,
        )

        # Preserve local-only settings when re-downloading an existing ad
        await self._preserve_local_settings_from_existing_ad(ad_cfg, final_dir, ad_file_stem, ad_id)

        # Save the ad configuration to the final location with backup and rollback
        header_string = (
            "# yaml-language-server: $schema=https://raw.githubusercontent.com/Second-Hand-Friends/kleinanzeigen-bot/refs/heads/main/schemas/ad.schema.json"
        )
        await self._commit_staged_download(
            staging_dir = staging_dir,
            final_dir = final_dir,
            ad_file_stem = ad_file_stem,
            ad_cfg = ad_cfg,
            header_string = header_string,
            ad_id = ad_id,
        )

    async def _preserve_local_settings_from_existing_ad(
        self,
        ad_cfg:AdPartial,
        final_dir:Path,
        ad_file_stem:str,
        ad_id:int,
    ) -> None:
        """Preserve local-only settings from an existing downloaded ad YAML into ad_cfg.

        No-op unless the final directory contains an existing ad YAML. Without
        config.download.preserve_local_settings only replaced_ids is kept.
        """
        if await files.exists(final_dir):
            existing_yaml_path = final_dir / f"{ad_file_stem}.yaml"
            # Fall back to glob if the rendered stem does not match (e.g. title changed)
            if not await files.exists(existing_yaml_path):
                yaml_candidates = await asyncio.to_thread(
                    lambda: sorted(final_dir.glob("*.yaml"))
                )
                if len(yaml_candidates) == 1:
                    existing_yaml_path = yaml_candidates[0]
            if await files.exists(existing_yaml_path):
                try:
                    saved_data = await asyncio.to_thread(
                        dicts.load_dict, str(existing_yaml_path), content_label = f"existing ad {ad_id}"
                    )
                    # Not a setting: without it, earlier versions that are still online would never be deleted.
                    # Kept first, so that settings that no longer fit the online ad cannot discard it.
                    if saved_data.get("replaced_ids") and saved_data.get("id") == ad_id:
                        ad_cfg.replaced_ids = TypeAdapter(list[int]).validate_python(saved_data["replaced_ids"])

                    existing_data = saved_data if self.config.download.preserve_local_settings else {}
                    # Collect candidate local-only values without mutating ad_cfg yet
                    # to avoid saving partially corrupted state if validation fails.
                    # dicts.load_dict returns ruamel CommentedMap; auto_price_reduction is
                    # validated independently so a malformed APR doesn't block other fields.
                    preserved:dict[str, Any] = {}

                    if existing_data.get("auto_price_reduction") is not None:
                        try:
                            preserved["auto_price_reduction"] = AutoPriceReductionConfig.model_validate(
                                dict(existing_data["auto_price_reduction"])
                            )
                        except Exception as apr_ex:
                            LOG.warning(
                                "Could not preserve auto_price_reduction from existing ad %d: %s", ad_id, apr_ex
                            )
                    if "republication_interval" in existing_data:
                        preserved["republication_interval"] = existing_data["republication_interval"]
                    if "repost_count" in existing_data:
                        preserved["repost_count"] = existing_data["repost_count"]
                    if "price_reduction_count" in existing_data:
                        preserved["price_reduction_count"] = existing_data["price_reduction_count"]
                    # Snapshot of the last sync-status run; download itself does not record it.
                    for key in ("online_state", "expires_on"):
                        if existing_data.get(key) is not None:
                            preserved[key] = existing_data[key]

                    if preserved:
                        # Build a fully validated instance from merged data,
                        # then commit only validated attributes back to ad_cfg.
                        merged = {**ad_cfg.model_dump(), **preserved}
                        candidate = ad_cfg.model_validate(merged)
                        candidate.content_hash = candidate.to_ad(self.config.ad_defaults).update_content_hash().content_hash
                        for key in preserved:
                            setattr(ad_cfg, key, getattr(candidate, key))
                        ad_cfg.content_hash = candidate.content_hash
                        LOG.info("Preserved local-only settings from existing ad %d.", ad_id)
                except Exception as ex:
                    LOG.warning("Could not preserve local settings from existing ad %d: %s", ad_id, ex)

    async def _commit_staged_download(
        self,
        *,
        staging_dir:Path,
        final_dir:Path,
        ad_file_stem:str,
        ad_cfg:AdPartial,
        header_string:str,
        ad_id:int,
    ) -> None:
        """Commit the staged download to the final location with backup and rollback.

        Saves the ad config to staging, backs up any existing final directory,
        atomically renames staging → final, and cleans up the backup on success.
        On any failure, restores the backup (if created by us) and removes staging,
        then re-raises.
        """
        ad_file_path = staging_dir / f"{ad_file_stem}.yaml"
        backup_dir = final_dir.with_name(f"{_BACKUP_DIR_PREFIX}{ad_file_stem}")
        final_yaml_path = final_dir / f"{ad_file_stem}.yaml"
        backup_created_by_us = False
        try:
            await asyncio.to_thread(lambda: dicts.save_dict(str(ad_file_path), ad_cfg.model_dump(mode = "json"), header = header_string))

            if await files.exists(backup_dir):
                raise FileExistsError(_("Backup directory %s already exists. Aborting download for ad %s to avoid data loss.") % (backup_dir, ad_id))

            if await files.exists(final_dir):
                await asyncio.to_thread(final_dir.rename, backup_dir)
                backup_created_by_us = True

            await asyncio.to_thread(staging_dir.rename, final_dir)
            LOG.info("Saved ad config to: %s", final_yaml_path)

            if await files.exists(backup_dir):
                try:
                    await asyncio.to_thread(_remove_tree_with_retries, backup_dir)
                except OSError as ex:
                    LOG.warning("Could not remove backup directory %s: %s", backup_dir, ex)
        except Exception:  # noqa: BLE001
            # Broad catch is intentional: run rollback/cleanup for operational failures, then re-raise.
            # asyncio.CancelledError is a BaseException and is therefore not caught here.
            if backup_created_by_us and await files.exists(backup_dir) and not await files.exists(final_dir):
                try:
                    await asyncio.to_thread(backup_dir.rename, final_dir)
                except OSError as restore_ex:
                    LOG.error("Failed to restore backup directory %s to %s after download failure: %s", backup_dir, final_dir, restore_ex)
            if await files.exists(staging_dir):
                try:
                    await asyncio.to_thread(_remove_tree_with_retries, staging_dir)
                except OSError as cleanup_ex:
                    LOG.warning("Could not remove staging directory %s: %s", staging_dir, cleanup_ex)
            raise

    @staticmethod
    def _download_and_save_image_sync(url:str, directory:str, filename_prefix:str, img_nr:int) -> str | None:
        try:
            with urllib_request.urlopen(url) as response:  # noqa: S310 Audit URL open for permitted schemes.
                content_type = response.info().get_content_type()
                file_ending = mimetypes.guess_extension(content_type) or ""
                # Use pathlib.Path for OS-agnostic path handling
                img_path = Path(directory) / f"{filename_prefix}{img_nr}{file_ending}"
                with open(img_path, "wb") as f:
                    shutil.copyfileobj(response, f)
                return str(img_path)
        except (urllib_error.URLError, urllib_error.HTTPError, ValueError, OSError, shutil.Error) as e:
            # ValueError: malformed URL string from island data
            # URLError/HTTPError: network or server errors
            # OSError/shutil.Error: filesystem errors
            LOG.warning("Failed to download image %s: %s", url, e)
            return None

    def _extract_island_image_urls(self, island_props:dict[str, Any]) -> list[str]:
        """Return usable image URLs from Astro island image data."""
        image_details = self._unwrap_island_value(island_props.get("imageDetails", {}))
        if not isinstance(image_details, dict):
            return []

        image_list = self._unwrap_island_value(image_details.get("imageList", []))
        if not isinstance(image_list, list):
            return []

        image_urls:list[str] = []
        for image_entry in image_list:
            image_data = self._unwrap_island_value(image_entry) if isinstance(image_entry, list) else image_entry
            if not isinstance(image_data, dict):
                continue
            image_url_raw = image_data.get("xxLargeUrl") or image_data.get("xLargeUrl") or image_data.get("largeUrl")
            image_url = self._unwrap_island_value(image_url_raw)
            if isinstance(image_url, str):
                image_urls.append(image_url)

        return image_urls

    async def _download_images_from_island(self, directory:str, ad_file_stem:str, island_props:dict[str, Any]) -> list[str]:
        """Download the images embedded in Astro island data."""
        try:
            image_urls = self._extract_island_image_urls(island_props)
            if not image_urls:
                return []

            image_paths:list[str] = []
            image_filename_prefix = f"{ad_file_stem}__img"
            for image_number, image_url in enumerate(image_urls, start = 1):
                image_path = await asyncio.to_thread(
                    self._download_and_save_image_sync,
                    image_url,
                    directory,
                    image_filename_prefix,
                    image_number,
                )
                if image_path:
                    image_paths.append(Path(image_path).name)

            LOG.info("Downloaded %s from Astro component data.", i18n.pluralize("image", len(image_paths)))
            return image_paths
        except Exception as error:
            LOG.warning("Astro component image fallback failed: %s", error)
            return []

    async def _download_images_from_ad_page(self, directory:str, ad_file_stem:str, *, island_props:dict[str, Any] | None = None) -> list[str]:
        """
        Downloads all images of an ad.

        :param directory: the path of the directory created for this ad
        :param ad_file_stem: the rendered filename stem shared by the ad config and images
        :param island_props: optional Astro island props from the redesigned layout
        :return: the relative paths for all downloaded images
        """

        n_images:int
        img_paths = []
        try:
            # Try legacy layout first (galleryimage-large class)
            image_box = await self.web_probe(By.CLASS_NAME, "galleryimage-large")
            if image_box is not None:
                images = await self.web_find_all(By.CSS_SELECTOR, ".galleryimage-element[data-ix] > img", parent = image_box)
            else:
                images = []

            if not images:
                # Redesigned layout: images use Tailwind-style classes.
                # Scope to the main article's image gallery to avoid picking up
                # thumbnails from "other ads" or recommendation sections.
                redesigned_images_selector = "article img[src*='img.kleinanzeigen.de'][class*='object-contain']"
                await self._fail_fast_if_legacy_absent(
                    has_island_fallback = bool(island_props and self._extract_island_image_urls(island_props)),
                    selector_type = By.CSS_SELECTOR, selector_value = redesigned_images_selector,
                )
                images = await self.web_find_all(By.CSS_SELECTOR, redesigned_images_selector)
                if not images:
                    raise TimeoutError("No image area found.")

            n_images = len(images)
            LOG.info("Found %s.", i18n.pluralize("image", n_images))

            img_fn_prefix = f"{ad_file_stem}__img"
            img_nr = 1
            dl_counter = 0

            for img_element in images:
                current_img_url = img_element.attrs["src"]  # URL of the image
                if current_img_url is None:
                    continue

                img_path = await asyncio.to_thread(self._download_and_save_image_sync, str(current_img_url), directory, img_fn_prefix, img_nr)

                if img_path:
                    dl_counter += 1
                    # Use pathlib.Path for OS-agnostic path handling
                    img_paths.append(Path(img_path).name)

                img_nr += 1
            LOG.info("Downloaded %s.", i18n.pluralize("image", dl_counter))

        except TimeoutError:  # some ads do not require images
            # Last-resort fallback: extract image URLs from the Astro island JSON
            if island_props:
                img_paths = await self._download_images_from_island(directory, ad_file_stem, island_props)
            if not img_paths:
                LOG.warning("No image area found. Continuing without downloading images.")

        return img_paths

    @staticmethod
    def _is_valid_creation_date(value:object) -> bool:
        """Return whether value is a calendar date in the page's DD.MM.YYYY format."""
        if not isinstance(value, str):
            return False
        try:
            day, month, year = value.split(".")
            datetime.fromisoformat(f"{year}-{month}-{day} 00:00:00")
        except (ValueError, IndexError):
            return False
        return True

    def extract_ad_id_from_ad_url(self, url:str) -> int:
        """
        Extracts the ID of an ad, given by its reference link.

        :param url: the URL to the ad page
        :return: the ad ID, a (ten-digit) integer number
        """

        try:
            path = url.split("?", maxsplit = 1)[0]  # Remove query string if present
            last_segment = path.rstrip("/").rsplit("/", maxsplit = 1)[-1]  # Get last path component
            id_part = last_segment.split("-", maxsplit = 1)[0]  # Extract part before first hyphen
            return int(id_part)
        except (IndexError, ValueError) as ex:
            LOG.warning("Failed to extract ad ID from URL '%s': %s", url, ex)
            return -1

    async def extract_own_ads_urls(self) -> list[str]:
        """
        Extracts the references to all own ads.

        :return: the links to your ad pages
        """
        refs:list[str] = []

        async def extract_page_refs(page_num:int) -> bool:
            """Extract ad reference URLs from the current page.

            :param page_num: The current page number being processed
            :return: True to stop pagination (e.g. ads container disappeared), False to continue to next page
            """
            try:
                ad_list_container = await self.web_find(By.ID, "my-manageitems-adlist")
                list_items = await self.web_find_all(By.CLASS_NAME, "cardbox", parent = ad_list_container)
                LOG.info("Found %s ad items on page %s.", len(list_items), page_num)

                page_refs:list[str] = []
                for index, li in enumerate(list_items, start = 1):
                    try:
                        link_elem = await self.web_find(By.CSS_SELECTOR, "div h3 a.text-onSurface", parent = li)
                        href = link_elem.attrs.get("href")
                        if href:
                            page_refs.append(str(href))
                        else:
                            LOG.warning(
                                "Skipping ad item %s/%s on page %s: ad reference link has no href attribute.",
                                index,
                                len(list_items),
                                page_num,
                            )
                    except TimeoutError:
                        LOG.warning(
                            "Skipping ad item %s/%s on page %s: no ad reference link found (likely unpublished or draft item).",
                            index,
                            len(list_items),
                            page_num,
                        )
                unique_page_refs = list(dict.fromkeys(page_refs))
                existing_refs = set(refs)
                new_page_refs = [ref for ref in unique_page_refs if ref not in existing_refs]
                if page_refs and not new_page_refs:
                    LOG.warning(
                        "No new ad refs found on page %s. Likely reloaded the same page. Stopping pagination.",
                        page_num,
                    )
                    return True

                refs.extend(new_page_refs)
                LOG.info("Successfully extracted %s refs from page %s.", len(new_page_refs), page_num)
                return False  # Continue to next page

            except TimeoutError:
                LOG.warning("Could not find ad list container or ad items on page %s.", page_num)
                return True  # Stop pagination (ads disappeared)
            except Exception as e:
                # Continue despite error for resilience against transient web scraping issues
                # (e.g., DOM structure changes, network glitches). LOG.exception ensures visibility.
                LOG.exception("Error extracting refs on page %s: %s", page_num, e)
                return False  # Continue to next page

        await self.navigate_paginated_ad_overview(extract_page_refs)

        if not refs:
            LOG.warning("No ad URLs were extracted.")

        return refs

    async def navigate_to_ad_page(self, id_or_url:int | str) -> bool:
        """
        Navigates to an ad page specified with an ad ID; or alternatively by a given URL.
        :return: whether the navigation to the ad page was successful
        """
        if reflect.is_integer(id_or_url):
            # navigate to search page
            await self.web_open(f"https://www.kleinanzeigen.de/s-suchanfrage.html?keywords={id_or_url}")
        else:
            await self.web_open(str(id_or_url))  # navigate to URL directly given
        await self.web_sleep()

        # Handle invalid IDs before waiting for an ad title: the ``k0`` page
        # has no ad content and must retain the documented False result.
        if self.page.url.endswith("k0"):
            LOG.error("There is no ad under the given ID.")
            return False

        # When navigating via the search page, the initial page load completes
        # on the search URL before the JS redirect to the ad page fires.
        # Wait for the ad page content to actually appear.
        if reflect.is_integer(id_or_url):
            LOG.debug("After search redirect, current URL: %s", self.page.url)
            try:
                await self.web_find(By.ID, "viewad-title", timeout = self.effective_timeout("page_load"))
            except TimeoutError:
                LOG.debug("viewad-title not found after search redirect. Current URL: %s", self.page.url)
                # Force-reload the page to ensure the ad page content is present
                await self.web_open(self.page.url, reload_if_already_open = True)
                await self.web_sleep()
                LOG.debug("After force-reload, current URL: %s", self.page.url)
                # Verify ad content is now present after the reload
                await self.web_find(By.ID, "viewad-title", timeout = self.effective_timeout("page_load"))

        # close (warning) popup, if given
        popup = await self.web_probe(By.ID, "vap-ovrly-secure")
        if popup is not None:
            LOG.warning("A popup appeared!")
            await self.web_click(By.CLASS_NAME, "mfp-close")
            await self.web_sleep()
        return True

    async def _fail_fast_if_legacy_absent(self, *, has_island_fallback:bool, selector_type:By, selector_value:str) -> None:
        """Raise ``TimeoutError`` at once if a legacy element is missing and the island data can replace it.

        Redesigned (Astro) ad pages usually lack the classic markup, so a regular lookup would wait the
        full timeout plus retries before the island fallback runs (#1287). When the island data holds this
        field, a single ``quick_dom`` probe decides instead. Without that fallback (classic pages, or the
        field missing from the island data) the regular retrying lookup still runs.
        """
        if has_island_fallback and await self.web_probe(selector_type, selector_value) is None:
            raise TimeoutError(f"Legacy element {selector_value!r} not present on redesigned ad page")

    async def _extract_island_props(self) -> dict[str, Any]:
        """Extract the props JSON from the Astro island on redesigned ad pages.

        Kleinanzeigen's redesigned ad pages embed all ad data in an
        ``<astro-island>`` element's ``props`` attribute as a JSON-encoded
        string. When the page's JavaScript hasn't fully hydrated (common in
        automated browsers), the DOM elements the bot normally queries may be
        absent, but this data is always present in the HTML.

        Returns an empty dict if the island or its props cannot be parsed.
        """
        try:
            raw = await self.web_execute(page_scripts.call("ad_island_props"))
            if not raw or not isinstance(raw, str):
                LOG.debug("No Astro island with ad data found on %s", self.page.url)
                return {}
            # getAttribute() returns an HTML-decoded value. Parse it directly
            # first so entity-like content inside JSON strings is preserved.
            # Retain unescaping as a compatibility fallback for unexpected
            # browser responses that still contain HTML entities.
            props:dict[str, Any] | None = None
            for candidate in (raw, html.unescape(raw)):
                try:
                    parsed = json.loads(candidate)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    props = parsed
                    break
            if props is None:
                return {}
            # The ad data is nested under 'data' -> [0, {...}]
            data_val = props.get("data", {})
            if isinstance(data_val, list) and len(data_val) == _ISLAND_ENVELOPE_LENGTH:
                data_val = data_val[1]
            if isinstance(data_val, dict):
                return cast(dict[str, Any], data_val)
            return props
        except Exception:
            return {}

    def _unwrap_island_value(self, val:Any) -> Any:
        """Unwrap an Astro island prop value from its [type_index, value] envelope."""
        if isinstance(val, list) and len(val) == _ISLAND_ENVELOPE_LENGTH and isinstance(val[0], int):
            return val[1]
        return val

    async def _extract_title_from_ad_page(self) -> str:
        """
        Extracts the title from an ad page.
        Assumes that the web driver currently shows an ad page.

        :return: the ad title
        """
        return await self.web_text(By.ID, "viewad-title")

    async def _resolve_download_title(self, ad_id:int, *, owned_overview:bool = False) -> str:
        """Return the canonical title for a downloaded ad."""
        cached_ad = self.published_ads_by_id.get(ad_id)
        if cached_ad is not None:
            title = cached_ad.get("title")
            if isinstance(title, str) and title.strip():
                return html.unescape(title.strip())

        page_title = await self._extract_title_from_ad_page()
        if not owned_overview:
            return page_title

        cleaned_title = _OWNED_AD_TITLE_DECORATION_RE.sub("", page_title, count = 1).strip()
        if cleaned_title and cleaned_title != page_title:
            LOG.info("Removed owned-ad status decoration from downloaded ad %s title.", ad_id)
            return cleaned_title
        return page_title

    async def _extract_ad_page_info(
        self,
        directory:str,
        ad_id:int,
        ad_file_stem:str,
        title:str,
        *,
        active_override:bool | None = None,
    ) -> AdPartial:
        """
        Extracts ad information and downloads images to the specified directory.
        NOTE: Requires that the driver session currently is on the ad page.

        :param directory: the directory to download images to
        :param ad_id: the ad ID
        :param ad_file_stem: the rendered filename stem shared by the ad config and images
        :param title: the resolved ad title
        :param active_override: optional override for ad activity state
        :return: an AdPartial object containing the ad information
        """
        info:dict[str, Any] = {"active": active_override if active_override is not None else True}

        # Extract embedded Astro island data (redesigned layout fallback)
        island_props = await self._extract_island_props()

        # Get BelenConf data which contains accurate ad_type information
        belen_conf = await self.web_execute("window.BelenConf")
        dimensions = self._dimensions_from_belen_conf(belen_conf)

        # The redesigned (Astro) ad page defines neither window.BelenConf nor the legacy ad details
        # markup, so the canonical dimensions have to come from somewhere else. The same ad URL served
        # to an anonymous visitor still returns the classic layout including those dimensions
        # (ad_attributes, ad_type, l3_category_id) - see issue #1257.
        if not dimensions:
            dimensions = await self._fetch_anonymous_ad_dimensions(ad_id) or {}
            if not dimensions:
                LOG.warning(
                    "Ad %s: neither BelenConf nor the anonymous fallback delivered ad dimensions; "
                    "category attributes may stay incomplete and publishing can fail.", ad_id)

        # Extract ad type from the dimensions - more reliable than URL pattern matching
        # The dimensions contain "ad_type":"WANTED" or "ad_type":"OFFER"/"OFFERED"
        ad_type_from_conf = _AD_TYPE_DIMENSION_TO_API.get(dimensions.get("ad_type", ""))
        info["type"] = ad_type_from_conf if ad_type_from_conf in {"OFFER", "WANTED"} else ("OFFER" if "s-anzeige" in self.page.url else "WANTED")

        info["category"] = await self._extract_category_from_ad_page()

        # append subcategory and change e.g. category "161/172" to "161/172/lautsprecher_kopfhoerer"
        # take subcategory from third_category_name as key 'art_s' sometimes is a special attribute (e.g. gender for clothes)
        # the subcategory isn't really necessary, but when set, the appropriate special attribute gets preselected
        if third_category_id := dimensions.get("l3_category_id"):
            info["category"] += f"/{third_category_id}"

        info["title"] = title

        # Get raw description text
        raw_description = (await self.web_text(By.ID, "viewad-description-text")).strip()

        # Get prefix and suffix from config
        prefix = self.config.ad_defaults.description_prefix
        suffix = self.config.ad_defaults.description_suffix

        # Remove prefix and suffix if present
        description_text = raw_description
        if prefix and description_text.startswith(prefix.strip()):
            description_text = description_text[len(prefix.strip()):]
        if suffix and description_text.endswith(suffix.strip()):
            description_text = description_text[: -len(suffix.strip())]

        info["description"] = description_text.strip()

        info["special_attributes"] = await self._extract_special_attributes_from_ad_page(dimensions, island_props = island_props)
        info["category"] = await self._with_dependent_category_segment(info["category"], info["special_attributes"])

        if "schaden_s" in info["special_attributes"]:
            # change f to  'nein' and 't' to 'ja'
            info["special_attributes"]["schaden_s"] = info["special_attributes"]["schaden_s"].translate(str.maketrans({"t": "ja", "f": "nein"}))
        info["price"], info["price_type"] = await self._extract_pricing_info_from_ad_page(island_props = island_props)
        info["shipping_type"], info["shipping_costs"], info["shipping_options"] = await self._extract_shipping_info_from_ad_page(
            island_props = island_props, ad_id = ad_id,
        )
        info["sell_directly"] = await self._extract_sell_directly_from_ad_page()
        if info["sell_directly"] and not info["shipping_options"]:
            # Eligibility does not identify a carrier. Keep the extracted costs without
            # inventing a predefined option or inheriting unrelated ad defaults.
            info["sell_directly"] = False
            info["shipping_options"] = []
            LOG.warning(
                "Ad %s: no predefined shipping option could be extracted. Saved with sell_directly=false; "
                "review shipping_options before enabling direct purchase.", ad_id,
            )
        info["images"] = await self._download_images_from_ad_page(directory, ad_file_stem, island_props = island_props)
        info["contact"] = await self._extract_contact_from_ad_page(island_props = island_props)
        info["id"] = ad_id

        # Extraction of creation date — try the legacy selector first, fall back
        # to a broader query that works on the redesigned (Tailwind) layout,
        # then finally try the Astro island embedded JSON.
        creation_date:str | None = None
        island_date = self._unwrap_island_value(island_props.get("formattedCreationDate")) if island_props else None
        has_island_date = self._is_valid_creation_date(island_date)
        try:
            await self._fail_fast_if_legacy_absent(
                has_island_fallback = has_island_date, selector_type = By.CSS_SELECTOR, selector_value = DOWNLOAD_CREATION_DATE_SELECTOR,
            )
            legacy_date = await self.web_text(By.CSS_SELECTOR, DOWNLOAD_CREATION_DATE_SELECTOR)
            if self._is_valid_creation_date(legacy_date):
                creation_date = legacy_date
        except TimeoutError:
            pass  # Legacy layout may omit the creation-date element.
        if not creation_date:
            try:
                await self._fail_fast_if_legacy_absent(
                    has_island_fallback = has_island_date, selector_type = By.CSS_SELECTOR, selector_value = "#viewad-extra-info span",
                )
                redesigned_date = await self.web_text(By.CSS_SELECTOR, "#viewad-extra-info span")
                if self._is_valid_creation_date(redesigned_date):
                    creation_date = redesigned_date
            except TimeoutError:
                pass  # Redesigned layout may lack #viewad-extra-info; fall through to island fallback
        if not creation_date and has_island_date:
            creation_date = island_date
        if not creation_date:
            raise TimeoutError(_("Could not extract creation date from any selector or Astro component data."))

        # convert creation date to ISO format
        created_parts = creation_date.split(".")
        creation_date_str = created_parts[2] + "-" + created_parts[1] + "-" + created_parts[0] + " 00:00:00"
        creation_date_dt = datetime.fromisoformat(creation_date_str)
        info["created_on"] = creation_date_dt
        info["updated_on"] = None  # will be set later on

        ad_cfg = AdPartial.model_validate(info)

        # calculate the initial hash for the downloaded ad
        ad_cfg.content_hash = ad_cfg.to_ad(self.config.ad_defaults).update_content_hash().content_hash

        return ad_cfg

    async def _extract_ad_page_info_with_directory_handling(
        self,
        relative_directory:Path,
        ad_id:int,
        *,
        active_override:bool | None = None,
        owned_overview:bool = False,
    ) -> tuple[AdPartial, Path, Path, str]:
        """
        Extracts ad information and handles directory creation/renaming.

        :param relative_directory: Base directory for downloads
        :param ad_id: The ad ID
        :param active_override: optional override for ad activity state
        :param owned_overview: whether the ad was discovered in the user's overview
        :return: AdPartial with staging/final directory information and rendered ad file stem
        """
        title = await self._resolve_download_title(ad_id, owned_overview = owned_overview)
        LOG.info('Resolved title for ad %s: "%s"', ad_id, title)

        # Determine the final directory path
        ad_file_stem = self._render_download_ad_file_stem(ad_id, title)
        final_dir = relative_directory / self._render_download_folder_name(ad_id, title)
        legacy_dir = relative_directory / f"ad_{ad_id}"
        staging_dir = relative_directory / f"{_STAGING_DIR_PREFIX}{ad_file_stem}"

        if await files.exists(legacy_dir):
            if self.config.download.rename_existing_folders:
                # Rename the old folder to the new name with title
                if not await files.exists(final_dir):
                    LOG.info("Renaming folder from %s to %s for ad %s...", legacy_dir.name, final_dir.name, ad_id)
                    LOG.debug("Renaming: %s -> %s", legacy_dir, final_dir)
                    await asyncio.to_thread(legacy_dir.rename, final_dir)
            else:
                # Use the existing folder without renaming
                final_dir = legacy_dir
                LOG.info("Using existing folder for ad %s at %s.", ad_id, final_dir)

        if await files.exists(staging_dir):
            LOG.info("Removing stale staging directory: %s", staging_dir)
            try:
                await asyncio.to_thread(_remove_tree_with_retries, staging_dir)
            except OSError as cleanup_ex:
                LOG.warning("Could not remove stale staging directory %s: %s", staging_dir, cleanup_ex)
                if await files.exists(staging_dir):
                    raise OSError(
                        _("Could not remove stale staging directory %s. Aborting extraction to avoid using a dirty staging directory.") % staging_dir
                    ) from cleanup_ex

        await asyncio.to_thread(staging_dir.mkdir, exist_ok = True)
        LOG.debug("Staging directory for ad: %s", staging_dir)
        LOG.info("Downloading ad to: %s", final_dir)

        try:
            ad_cfg = await self._extract_ad_page_info(str(staging_dir), ad_id, ad_file_stem, title, active_override = active_override)
        except Exception:  # noqa: BLE001 — intentional broad catch for staging directory cleanup on failure
            if await files.exists(staging_dir):
                try:
                    await asyncio.to_thread(_remove_tree_with_retries, staging_dir)
                except OSError as cleanup_ex:
                    LOG.warning("Could not remove staging directory %s: %s", staging_dir, cleanup_ex)
            raise

        return ad_cfg, staging_dir, final_dir, ad_file_stem

    async def _extract_category_from_ad_page(self) -> str:
        """
        Extracts a category of an ad in numerical form.
        Assumes that the web driver currently shows an ad page.

        :return: a category string of form abc/def, where a-f are digits
        """
        try:
            category_line = await self.web_find(By.ID, "vap-brdcrmb")
        except TimeoutError as exc:
            LOG.warning("Breadcrumb container 'vap-brdcrmb' not found; cannot extract ad category: %s", exc)
            raise
        try:
            breadcrumb_links = await self.web_find_all(By.CSS_SELECTOR, "a", parent = category_line)
        except TimeoutError:
            breadcrumb_links = []

        category_ids:list[str] = []
        for link in breadcrumb_links:
            href = str(link.attrs.get("href", "") or "")
            matches = BREADCRUMB_RE.findall(href)
            if matches:
                category_ids.extend(matches)

        # Use the deepest two breadcrumb category codes when available.
        if len(category_ids) >= _BREADCRUMB_MIN_DEPTH:
            return f"{category_ids[-2]}/{category_ids[-1]}"
        if len(category_ids) == 1:
            return f"{category_ids[0]}/{category_ids[0]}"

        # Fallback to legacy selectors in case the breadcrumb structure is unexpected.
        LOG.debug("Falling back to legacy breadcrumb selectors; collected ids: %s", category_ids)
        fallback_timeout = self.effective_timeout()
        try:
            category_first_part = await self.web_find(By.CSS_SELECTOR, "a:nth-of-type(2)", parent = category_line)
            category_second_part = await self.web_find(By.CSS_SELECTOR, "a:nth-of-type(3)", parent = category_line)
        except TimeoutError as exc:
            LOG.error("Legacy breadcrumb selectors not found within %.1f seconds (collected ids: %s)", fallback_timeout, category_ids)
            raise TimeoutError(_("Unable to locate breadcrumb fallback selectors within %(seconds).1f seconds.") % {"seconds": fallback_timeout}) from exc
        href_first:str = str(category_first_part.attrs["href"])
        href_second:str = str(category_second_part.attrs["href"])
        cat_num_first_raw = href_first.rsplit("/", maxsplit = 1)[-1]
        cat_num_second_raw = href_second.rsplit("/", maxsplit = 1)[-1]
        cat_num_first = cat_num_first_raw[1:] if cat_num_first_raw.startswith("c") else cat_num_first_raw
        cat_num_second = cat_num_second_raw[1:] if cat_num_second_raw.startswith("c") else cat_num_second_raw
        category:str = cat_num_first + "/" + cat_num_second

        return category

    @staticmethod
    def _dimensions_from_belen_conf(belen_conf:dict[str, Any] | None) -> dict[str, Any]:
        """Return the canonical ad dimensions from ``window.BelenConf``, or an empty dict if absent.

        The redesigned (Astro) ad page does not define ``window.BelenConf`` at all.
        """
        if not isinstance(belen_conf, dict):
            return {}
        opts = belen_conf.get("universalAnalyticsOpts")
        dimensions = opts.get("dimensions") if isinstance(opts, dict) else None
        return dimensions if isinstance(dimensions, dict) else {}

    async def _with_dependent_category_segment(self, category:str, special_attributes:dict[str, str]) -> str:
        """Append the value of the dependent picker attribute (e.g. the console of a video game) to ``category``.

        The category picker asks for it as one more level (``161/227/playstation/playstation_4``); the
        ad itself only carries it among its attributes, so the value is matched against the options
        the picker offers below the third path segment.
        """
        if len([segment for segment in category.split("/") if segment]) != _CATEGORY_PATH_WITH_ATTRIBUTE_LEN:
            return category
        owned = {value.casefold() for value in special_attributes.values()}
        for value, _label in await category_picker.dependent_picker_options(self, category):
            if value.casefold() in owned:
                return f"{category}/{value}"
        return category

    async def _fetch_anonymous_ad_dimensions(self, ad_id:int) -> dict[str, Any] | None:
        """Fetch the canonical ad dimensions of ``ad_id`` with a single anonymous request.

        The redesigned ad page carries neither ``window.BelenConf`` nor the legacy ad details
        markup, but the same URL served to an anonymous visitor still embeds the canonical
        dimensions (``ad_attributes``, ``ad_type``, ``l3_category_id``). Exactly one request is
        made, without session cookies, after the regular interaction delay, and only when the
        already loaded page had no dimensions.

        :return: the dimension dictionary, or ``None`` when the request or the extraction failed
        """
        url = f"{_AD_PAGE_URL_PREFIX}{ad_id}"

        await self.web_sleep()
        page_html = await asyncio.to_thread(self._fetch_page_source_sync, url, self.timeout("page_load"))
        if page_html is None:
            LOG.warning("Ad %s: anonymous fallback request failed.", ad_id)
            return None

        dimensions = self._parse_ad_dimensions_html(page_html)
        if dimensions is None:
            LOG.warning("Ad %s: anonymous fallback response contains no usable ad dimensions.", ad_id)
        return dimensions

    def _is_trusted_ad_page_url(self, url:str) -> bool:
        """Whether the anonymous fallback may request ``url``: https on a Kleinanzeigen host.

        Reuses :meth:`WebScrapingMixin._is_kleinanzeigen_page` for the host check and only adds
        the scheme requirement, so there is a single definition of "our host".
        """
        try:
            scheme = urllib_parse.urlparse(url).scheme
        except ValueError:
            return False
        return scheme == "https" and self._is_kleinanzeigen_page(url)

    def _fetch_page_source_sync(self, url:str, timeout:float) -> str | None:
        """Fetch a trusted URL without cookies and return its decoded body, or None on failure.

        The caller builds the URL from the ad id, so it is trusted by construction; redirects are
        followed only while they stay on a trusted host, so one cannot steer the request at an
        internal address.
        """
        opener = urllib_request.build_opener(_TrustedHostRedirectHandler(self._is_trusted_ad_page_url))
        request = urllib_request.Request(url, headers = {"Accept-Language": "de-DE,de;q=0.9"})  # noqa: S310 caller builds the URL
        try:
            with opener.open(request, timeout = timeout) as response:
                charset = response.headers.get_content_charset() or "utf-8"
                return cast("bytes", response.read()).decode(charset, errors = "replace")
        except (urllib_error.URLError, urllib_error.HTTPError, OSError, ValueError, http_client.HTTPException) as ex:
            # URLError/HTTPError: network, server or blocked-redirect errors;
            # OSError: socket timeouts; ValueError: malformed URL;
            # HTTPException: truncated or malformed response while reading the body - it does not
            # inherit from OSError, so without it an IncompleteRead would abort the whole download
            LOG.debug("Anonymous fallback request to %s failed: %s", url, ex)
            return None

    @staticmethod
    def _parse_ad_dimensions_html(page_html:str) -> dict[str, Any] | None:
        """Extract the canonical ad dimensions embedded in an ad page's HTML.

        The dimensions are the JSON object carrying ``ad_attributes`` inside ``window.BelenConf``
        (``universalAnalyticsOpts.dimensions``); the surrounding object uses JavaScript literal
        syntax, the dimensions themselves are plain JSON.

        When that object cannot be read as a whole - a dimension value containing a curly brace
        truncates the match - the ``ad_attributes`` string is still recovered on its own, so the
        category attributes survive even though ad type and third-level category do not.

        :return: the dimension dictionary, or ``None`` when the page has none
        """
        match = _AD_DIMENSIONS_RE.search(page_html)
        if match:
            try:
                dimensions = json.loads(match.group(0))
            except json.JSONDecodeError:
                dimensions = None
            if isinstance(dimensions, dict):
                return dimensions

        attributes_match = _AD_ATTRIBUTES_RE.search(page_html)
        if not attributes_match:
            return None
        # read straight out of the markup here, so entities may still be encoded
        return {"ad_attributes": html.unescape(attributes_match.group(1))}

    @staticmethod
    def _parse_ad_attributes(ad_attributes:str) -> dict[str, str]:
        """Parse the ``ad_attributes`` tracking string into API key/value pairs.

        ``versand_s`` is dropped because shipping is modelled separately, ``seller_badges_s`` because
        it is tracking data without a corresponding form field.

        :param ad_attributes: e.g. ``"art_s:lautsprecher_kopfhoerer|condition_s:like_new|versand_s:t"``
        :return: a dictionary (possibly empty) mapping attribute names to their values
        """
        # split once only: a value may itself contain a colon
        parsed = dict(item.split(":", 1) for item in ad_attributes.split("|") if ":" in item)
        return {key: value for key, value in parsed.items() if key.rsplit(".", 1)[-1] not in {"versand_s", "seller_badges_s"}}

    async def _extract_special_attributes_from_ad_page(
        self,
        dimensions:dict[str, Any] | None,
        *,
        island_props:dict[str, Any] | None = None,
    ) -> dict[str, str]:
        """
        Extracts the special attributes from the canonical ad dimensions.
        Without dimension attributes, the ad details section and then the island data are used.
        If no items are available then special_attributes is empty

        :param dimensions: the dimensions as returned by ``window.BelenConf``
            (``universalAnalyticsOpts.dimensions``) or by :meth:`_fetch_anonymous_ad_dimensions`
        :param island_props: optional Astro island props from the redesigned layout
        :return: a dictionary (possibly empty) where the keys are the attribute names, mapped to their values
        """

        # e.g. "art_s:lautsprecher_kopfhoerer|condition_s:like_new|versand_s:t"
        special_attributes_str = dimensions.get("ad_attributes") if isinstance(dimensions, dict) else None
        if not special_attributes_str:
            return await self._extract_special_attributes_from_dom(island_props) or self._extract_special_attributes_from_island(island_props)
        return self._parse_ad_attributes(special_attributes_str)

    async def _extract_special_attributes_from_dom(self, island_props:dict[str, Any] | None = None) -> dict[str, str]:
        """Extract special attributes from the ad details section as a fallback.

        Used when ``BelenConf.universalAnalyticsOpts.dimensions.ad_attributes`` is empty,
        which can happen for categories where condition is an optional field.

        Scrapes ``#viewad-details .addetailslist--detail`` entries and maps
        display labels (e.g. "Zustand") to API keys (e.g. "condition_s").
        """
        attributes:dict[str, str] = {}
        try:
            await self._fail_fast_if_legacy_absent(
                has_island_fallback = bool(self._extract_special_attributes_from_island(island_props)),
                selector_type = By.CSS_SELECTOR, selector_value = "#viewad-details .addetailslist--detail",
            )
            detail_items = await self.web_find_all(
                By.CSS_SELECTOR,
                "#viewad-details .addetailslist--detail",
                timeout = self.effective_timeout(),
            )
        except TimeoutError:
            LOG.debug("No ad details section found on view page for DOM-based attribute extraction.")
            return attributes

        for item in detail_items:
            try:
                value_text = (await self.web_text(By.CSS_SELECTOR, ".addetailslist--detail--value", parent = item)).strip()
                full_text = (await self.extract_visible_text(item)).strip()
            except TimeoutError:
                LOG.debug("Skipping detail row without extractable value in DOM fallback.")
                continue
            label = full_text.lower().removesuffix(value_text.lower()).strip()

            attr_key = _LABEL_TO_KEY.get(label)
            if not attr_key:
                continue

            if attr_key == "condition_s":
                api_value = _CONDITION_DISPLAY_TO_API.get(value_text.lower())
                if api_value:
                    attributes[attr_key] = api_value
            else:
                # keep the display casing: publishing matches option labels case-sensitively
                attributes[attr_key] = value_text

        if attributes:
            LOG.debug("Extracted special attributes from DOM fallback: %s", attributes)
        return attributes

    def _extract_special_attributes_from_island(self, island_props:dict[str, Any] | None) -> dict[str, str]:
        """Extract special attributes from the ``localizedAttributes`` island prop of the redesigned layout.

        The redesigned page has neither ``BelenConf`` attributes nor a ``#viewad-details`` section,
        the attributes are only available as display labels/values (e.g. "Art" -> "Zubehör").
        """
        attributes:dict[str, str] = {}
        localized_attributes = self._unwrap_island_value((island_props or {}).get("localizedAttributes"))
        if not isinstance(localized_attributes, list):
            return attributes

        for raw_entry in localized_attributes:
            entry = self._unwrap_island_value(raw_entry)
            if not isinstance(entry, dict):
                continue
            label = self._unwrap_island_value(entry.get("localizedName"))
            value = self._unwrap_island_value(entry.get("localizedValue"))
            if not isinstance(label, str) or not isinstance(value, str):
                continue

            attr_key = _LABEL_TO_KEY.get(label.strip().lower())
            if not attr_key:
                continue

            if attr_key == "condition_s":
                api_value = _CONDITION_DISPLAY_TO_API.get(value.strip().lower())
                if api_value:
                    attributes[attr_key] = api_value
            else:
                attributes[attr_key] = value.strip()

        if attributes:
            LOG.debug("Extracted special attributes from island data: %s", attributes)
        return attributes

    def _extract_pricing_info_from_island(self, island_props:dict[str, Any] | None) -> tuple[int | None, str] | None:
        """Return price and price type from the ``price`` island prop, or ``None`` if it is absent."""
        price_data = self._unwrap_island_value((island_props or {}).get("price"))
        if not isinstance(price_data, dict):
            return None
        price_type = self._unwrap_island_value(price_data.get("type"))
        if not isinstance(price_type, str) or price_type not in {"FIXED", "NEGOTIABLE", "GIVE_AWAY"}:
            price_type = "NOT_APPLICABLE"
        amount = self._unwrap_island_value(price_data.get("amount"))
        price = int(amount) if isinstance(amount, int | float) and not isinstance(amount, bool) else None
        if price_type == "GIVE_AWAY":
            price = None
        elif price_type == "FIXED" and price is None:
            price_type = "NOT_APPLICABLE"
        LOG.debug("Falling back to price island prop: %s %s", price, price_type)
        return price, price_type

    async def _extract_pricing_info_from_ad_page(self, *, island_props:dict[str, Any] | None = None) -> tuple[int | None, str]:
        """
        Extracts the pricing information (price and pricing type) from an ad page.

        On the redesigned (Astro) layout ``#viewad-price`` can be absent or empty
        (e.g. on give-away ads). In that case the ``price`` island prop is used
        as a fallback.

        :param island_props: optional Astro island props from the redesigned layout
        :return: the price of the offer (optional); and the pricing type
        """
        island_pricing = self._extract_pricing_info_from_island(island_props)
        try:
            await self._fail_fast_if_legacy_absent(
                has_island_fallback = island_pricing is not None and island_pricing[1] != "NOT_APPLICABLE",
                selector_type = By.ID, selector_value = "viewad-price",
            )
            price_str:str = await self.web_text(By.ID, "viewad-price")
        except TimeoutError:  # no 'commercial' ad, has no pricing box etc.
            return self._extract_pricing_info_from_island(island_props) or (None, "NOT_APPLICABLE")

        price_tokens = price_str.rsplit(maxsplit = 1)
        if not price_tokens:  # price box present but empty (redesigned layout)
            island_pricing = self._extract_pricing_info_from_island(island_props)
            if island_pricing is None:
                LOG.warning("Price element is empty and no price data was found; using price type NOT_APPLICABLE")
                return None, "NOT_APPLICABLE"
            return island_pricing

        price:int | None = None
        match price_tokens[-1]:
            case "€":
                price_type = "FIXED"
                # replace('.', '') is to remove the thousands separator before parsing as int
                price = int(price_str.replace(".", "").split(maxsplit = 1)[0])
            case "VB":
                price_type = "NEGOTIABLE"
                if price_str != "VB":  # can be either 'X € VB', or just 'VB'
                    price = int(price_str.replace(".", "").split(maxsplit = 1)[0])
            case "verschenken":
                price_type = "GIVE_AWAY"
            case _:
                price_type = "NOT_APPLICABLE"
        return price, price_type

    async def _extract_shipping_text_from_dom(self, island_props:dict[str, Any] | None = None) -> str | None:
        """Return the legacy shipping wording element, or ``None`` if it is absent."""
        try:
            await self._fail_fast_if_legacy_absent(
                has_island_fallback = self._shipping_text_from_island_props(island_props) is not None,
                selector_type = By.CLASS_NAME, selector_value = "boxedarticle--details--shipping",
            )
            return await self.web_text(By.CLASS_NAME, "boxedarticle--details--shipping")
        except TimeoutError:
            return None

    def _shipping_text_from_island_props(self, island_props:dict[str, Any] | None) -> str | None:
        """Return the shipping wording from the ``shippingHeader`` island prop, if present."""
        if not island_props:
            return None
        header = self._unwrap_island_value(island_props.get("shippingHeader"))
        if isinstance(header, str) and header.strip():
            return header.strip()
        return None

    async def _extract_shipping_info_from_ad_page(
        self, *, island_props:dict[str, Any] | None = None, ad_id:int | None = None,
    ) -> tuple[str, float | None, list[str] | None]:
        """
        Extracts shipping information from an ad page.

        For a shipping ad, the selected options are read from the ad's edit form first (when
        ``ad_id`` is given): the ad page only shows "Versand ab x €" for the cheapest selected
        option, so matching that price finds at most one option, and none for a promotional price.
        Price matching against the shipping-options API is only the fallback, e.g. for ads of
        other users, whose edit form is not accessible.

        On the redesigned (Astro) layout the legacy shipping element
        (``boxedarticle--details--shipping``) is absent on owned ads. In that
        case the ``shippingHeader`` island prop is used as a fallback — it
        carries the same display text (e.g. ``+ Versand ab 5,49 €`` or
        ``Nur Abholung``).

        :param island_props: optional Astro island props from the redesigned layout
        :return: the shipping type, the shipping price (optional), and the matching shipping options (optional)
        """
        ship_type, ship_costs, shipping_options = "NOT_APPLICABLE", None, None
        try:
            shipping_text = await self._extract_shipping_text_from_dom(island_props)
            if not shipping_text:
                # Redesigned layout: legacy shipping element is absent or empty.
                # Fall back to the shippingHeader Astro island prop, which
                # carries the same wording as the legacy element.
                shipping_text = self._shipping_text_from_island_props(island_props)
                if shipping_text is None:  # no shipping info anywhere
                    raise TimeoutError
                LOG.debug("Falling back to shippingHeader island prop: %s", shipping_text)
            # e.g. '+ Versand ab 5,49 €' OR 'Nur Abholung'
            if shipping_text == "Nur Abholung":
                ship_type = "PICKUP"
            elif shipping_text == "Versand möglich":
                ship_type = "SHIPPING"
                if ad_id is not None:
                    shipping_options = await self._extract_shipping_options_from_edit_form(ad_id)
            elif "€" in shipping_text:
                if ad_id is not None and (edit_form_options := await self._extract_shipping_options_from_edit_form(ad_id)):
                    # The selection is known, so the displayed minimum price is not needed.
                    return "SHIPPING", None, edit_form_options
                shipping_price_parts = shipping_text.split(" ")
                ship_type = "SHIPPING"
                ship_costs = float(misc.parse_decimal(shipping_price_parts[-2]))

                # reading shipping option from kleinanzeigen
                # and find the right one by price
                shipping_costs = json.loads(
                    (await self.web_request("https://gateway.kleinanzeigen.de/postad/api/v1/shipping-options?posterType=PRIVATE"))["content"]
                )["data"]["shippingOptionsResponse"]["options"]

                # map to internal shipping identifiers used by kleinanzeigen-bot
                shipping_option_mapping = OPTION_NAME_BY_CARRIER_CODE

                # Convert Euro to cents and round to nearest integer
                price_in_cent = round(ship_costs * 100)

                # If include_all_matching_shipping_options is enabled, get all options for the same package size
                if self.config.download.include_all_matching_shipping_options:
                    # Find all options with the same price to determine the package size
                    matching_options = [opt for opt in shipping_costs if opt["priceInEuroCent"] == price_in_cent]
                    if not matching_options:
                        return "SHIPPING", ship_costs, None

                    # Use the package size of the first matching option
                    matching_size = matching_options[0]["packageSize"]

                    # Get all options of the same size
                    shipping_options = [
                        shipping_option_mapping[opt["id"]]
                        for opt in shipping_costs
                        if opt["packageSize"] == matching_size
                        and opt["id"] in shipping_option_mapping
                        and shipping_option_mapping[opt["id"]] not in self.config.download.excluded_shipping_options
                    ]
                else:
                    # Only use the matching option if it's not excluded
                    matching_option = next((x for x in shipping_costs if x["priceInEuroCent"] == price_in_cent), None)
                    if not matching_option:
                        return "SHIPPING", ship_costs, None

                    shipping_option = shipping_option_mapping.get(matching_option["id"])
                    if not shipping_option or shipping_option in self.config.download.excluded_shipping_options:
                        return "SHIPPING", ship_costs, None
                    shipping_options = [shipping_option]

        except TimeoutError:  # no pricing box -> no shipping given
            ship_type = "NOT_APPLICABLE"

        return ship_type, ship_costs, shipping_options

    async def _extract_shipping_options_from_edit_form(self, ad_id:int) -> list[str] | None:
        """Read the selected predefined shipping options from the ad's edit form (read only).

        The edit form (``p-anzeige-bearbeiten.html``) is fetched with a plain GET request from the
        current page context; nothing is clicked or saved. The selection is rendered as hidden inputs
        ``shippingOptions[N].id`` carrying the carrier codes (e.g. ``HERMES_001``), with the
        ``shippingOptions`` island prop as fallback.

        :return: the bot's option names (e.g. ``["Hermes_Päckchen", "DHL_2"]``), or ``None`` if the
                 form is unavailable or lists no known option
        """
        url = f"https://www.kleinanzeigen.de/p-anzeige-bearbeiten.html?adId={ad_id}"
        try:
            content = str((await self.web_request(url))["content"])
        except (TimeoutError, AssertionError, ProtocolException, KeyError) as ex:
            LOG.debug("Could not read shipping options from edit form of ad %s: %s", ad_id, ex)
            return None

        codes = _EDIT_FORM_SHIPPING_INPUT_PATTERN.findall(content)
        if not codes and (island := _EDIT_FORM_SHIPPING_ISLAND_PATTERN.search(content)):
            codes = _CARRIER_CODE_PATTERN.findall(html.unescape(island.group(1)))
        options = [
            OPTION_NAME_BY_CARRIER_CODE[code]
            for code in dict.fromkeys(codes)
            if code in OPTION_NAME_BY_CARRIER_CODE
            and OPTION_NAME_BY_CARRIER_CODE[code] not in self.config.download.excluded_shipping_options
        ]
        if not options:
            return None
        LOG.info("Ad %s: shipping options read from edit form: %s", ad_id, ", ".join(options))
        return options

    async def _extract_sell_directly_from_ad_page(self) -> bool | None:
        """
        Extracts the sell directly option from an ad page using the published ads data.

        Uses data passed at construction time (from the manage-ads JSON) to avoid
        repetitive API calls that create a bot detection signature.

        :return: bool | None - True if buyNowEligible, False if not eligible, None if unknown
        """
        try:
            # Extract current ad ID from the page URL
            current_ad_id = self.extract_ad_id_from_ad_url(self.page.url)
            if current_ad_id == -1:
                LOG.warning("Could not extract ad ID from URL: %s", self.page.url)
                return None

            # Direct dict lookup (O(1) instead of O(pages) API calls)
            cached_ad = self.published_ads_by_id.get(current_ad_id)
            if cached_ad is not None:
                buy_now_eligible = cached_ad.get("buyNowEligible")
                if isinstance(buy_now_eligible, bool):
                    LOG.debug("sell_directly from data for ad %s: %s", current_ad_id, buy_now_eligible)
                    return buy_now_eligible
                LOG.debug("buyNowEligible not a bool for ad %s: %s", current_ad_id, buy_now_eligible)
                return None

            # Ad not in user's published ads (may be someone else's ad)
            LOG.debug("No data for ad %s, returning None for sell_directly", current_ad_id)
            return None

        except (KeyError, TypeError) as e:
            LOG.debug("Could not determine sell_directly status: %s", e)
            return None

    async def _extract_contact_from_ad_page(self, *, island_props:dict[str, Any] | None = None) -> ContactPartial:
        """
        Processes the address part involving street (optional), zip code + city, and phone number (optional).

        :return: a dictionary containing the address parts with their corresponding values
        """
        contact:dict[str, (str | None)] = {}
        address_text = await self.web_text(By.ID, "viewad-locality")
        # format: e.g. (Beispiel Allee 42,) 12345 Bundesland - Stadt
        street_element = await self.web_probe(By.ID, "street-address")
        if street_element is not None:
            try:
                street = (await self.extract_visible_text(street_element))[:-1]  # trailing comma
            except TimeoutError:
                LOG.debug("Skipping street extraction after timeout.")
            else:
                contact["street"] = street
        else:
            LOG.info("No street given in the contact.")

        (zipcode, location) = address_text.split(" ", maxsplit = 1)
        contact["zipcode"] = zipcode  # e.g. 19372
        contact["location"] = location  # e.g. Mecklenburg-Vorpommern - Steinbeck

        contact_person_element = await self.web_probe(By.ID, "viewad-contact")

        if contact_person_element is not None:
            # Legacy layout: name is inside .iconlist-text > a/span
            name_element = await self.web_probe(By.CLASS_NAME, "iconlist-text", parent = contact_person_element)
            if name_element is not None:
                try:
                    name = await self.web_text(By.TAG_NAME, "a", parent = name_element)
                except TimeoutError:  # edge case: name without link
                    name = await self.web_text(By.TAG_NAME, "span", parent = name_element)
            else:
                # Redesigned layout: the first link to /s-bestandsliste.html?userId= is the avatar
                # showing only the initials, so prefer the full name from the island data.
                user_details = self._unwrap_island_value((island_props or {}).get("userDetails", {}))
                island_name = self._unwrap_island_value(user_details.get("contactName", "")) if isinstance(user_details, dict) else ""
                name_link = None if island_name else await self.web_probe(
                    By.CSS_SELECTOR,
                    "a[href*='/s-bestandsliste.html']",
                    parent = contact_person_element,
                )
                if island_name:
                    name = str(island_name)
                elif name_link is not None:
                    name = await self.extract_visible_text(name_link)
                elif island_props:
                    # Island fallback: extract contact name from embedded JSON
                    user_details = self._unwrap_island_value(island_props.get("userDetails", {}))
                    island_name = self._unwrap_island_value(user_details.get("contactName", "")) if isinstance(user_details, dict) else ""
                    name = str(island_name) if island_name else ""
                    if not name:
                        LOG.warning("Could not extract seller name from contact area or Astro component data.")
                else:
                    LOG.warning("Could not extract seller name from contact area.")
                    name = ""
        elif island_props:
            # No viewad-contact container; try island fallback directly
            user_details = self._unwrap_island_value(island_props.get("userDetails", {}))
            island_name = self._unwrap_island_value(user_details.get("contactName", "")) if isinstance(user_details, dict) else ""
            name = str(island_name) if island_name else ""
            if not name:
                LOG.warning("Could not extract seller name from contact area or Astro component data.")
        else:
            LOG.warning("Could not extract seller name from contact area.")
            name = ""
        contact["name"] = name

        if "street" not in contact:
            contact["street"] = None
        phone_element = await self.web_probe(By.ID, "viewad-contact-phone")
        if phone_element is not None:
            try:
                phone_number = await self.web_text(By.TAG_NAME, "a", parent = phone_element)
            except TimeoutError:
                LOG.debug("Skipping phone extraction after timeout.")
                contact["phone"] = None
            else:
                contact["phone"] = "".join(phone_number.replace("-", " ").split(" ")).replace("+49(0)", "0")
        else:
            contact["phone"] = None  # phone seems to be a deprecated feature (for non-professional users)
        # also see 'https://themen.kleinanzeigen.de/hilfe/deine-anzeigen/Telefon/

        return ContactPartial.model_validate(contact)
