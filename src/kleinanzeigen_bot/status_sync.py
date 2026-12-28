# SPDX-FileCopyrightText: © Ollornog and contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-ArtifactOfProjectHomePage: https://github.com/Second-Hand-Friends/kleinanzeigen-bot/
"""Write the online state and expiry date of published ads back to the local ad files (``sync-status``).

The online data comes from the same manage-ads JSON API that ``list`` uses
(:func:`published_ads.fetch_published_ads`). Only the auto-managed fields
``online_state`` and ``expires_on`` are written. Both are excluded from the
content hash, so a sync never makes an ad count as "changed". With
``--disable-missing``, ads no longer listed online also get ``active: false``.
Nothing is changed online, and no local file is created, deleted or otherwise modified.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from gettext import gettext as _
from typing import TYPE_CHECKING, Any, Final

from ruamel.yaml.error import YAMLError

from . import download_selection as _download_selection
from . import published_ads as _published_ads
from .utils import dicts as _dicts
from .utils import loggers as _loggers
from .utils.exceptions import AdBatchError
from .utils.i18n import pluralize

if TYPE_CHECKING:
    from .model.ad_model import Ad
    from .published_ads import PublishedAd

LOG:Final[_loggers.Logger] = _loggers.get_logger(__name__)

type LoadedAd = tuple[str, str, Ad, dict[str, Any]]
"""``(absolute path, relative path, validated Ad, raw YAML dict)`` as returned by :func:`ad_loading.load_ad_configs`."""

# Date format of ``endDate`` in the manage-ads JSON API, e.g. "05.10.2026".
_API_DATE_FORMAT:Final[str] = "%d.%m.%Y"


@dataclass(slots = True)
class SyncStatusResult:
    """Counts of one ``sync-status`` run."""

    updated:int = 0
    unchanged:int = 0
    not_found_online:int = 0
    disabled:int = 0
    failed:int = 0


def parse_expiry_date(value:Any) -> date | None:
    """Parse the API's ``endDate`` ("dd.mm.yyyy"); missing or empty values mean "no expiry date".

    >>> parse_expiry_date("05.10.2026")
    datetime.date(2026, 10, 5)
    >>> parse_expiry_date(None) is None
    True

    :raises ValueError: if the value is present but not a valid date
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str):
        raise ValueError(value)
    # The API returns a plain calendar date; a timezone is irrelevant for it.
    return datetime.strptime(value.strip(), _API_DATE_FORMAT).date()  # noqa: DTZ007


def select_ads_to_sync(loaded_ads:list[LoadedAd], ads_selector:str) -> list[LoadedAd]:
    """Return the local ads that have an ID and match ``ads_selector`` (``all`` or numeric IDs).

    Ads without an ID were never published, so there is no online state to sync.
    """
    requested_ids:set[int] | None = None
    if _download_selection.is_numeric_ids_selector(ads_selector):
        requested_ids = {int(ad_id) for ad_id in ads_selector.split(",")}

    selected:list[LoadedAd] = []
    for entry in loaded_ads:
        _ad_file, ad_file_relative, ad_cfg, _ad_cfg_orig = entry
        if ad_cfg.id is None:
            LOG.debug(" -> SKIPPED: ad [%s] has no ID (not published yet)", ad_file_relative)
            continue
        if requested_ids is not None and ad_cfg.id not in requested_ids:
            continue
        selected.append(entry)

    if requested_ids is not None:
        found_ids = {entry[2].id for entry in selected}
        for ad_id in sorted(requested_ids - found_ids):
            LOG.warning("No local ad file found for ID %s", ad_id)
    return selected


def _set_or_remove(ad_cfg_orig:dict[str, Any], key:str, value:str | None) -> None:
    """Set ``key`` to ``value``, or remove it when the value is unknown, keeping the rest of the file intact."""
    if value is None:
        ad_cfg_orig.pop(key, None)
    else:
        ad_cfg_orig[key] = value


def _stored_expiry(value:Any) -> Any:
    """Return a stored ``expires_on`` as a date when it is one (ruamel loads unquoted dates as ``date``)."""
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            return value
    return value


def _reload_ad(entry:LoadedAd, result:SyncStatusResult) -> dict[str, Any] | None:
    """Re-read the ad file right before writing; return ``None`` (counted as failed) if it is unusable.

    It was loaded before the login and the online fetch, and an edit made in the meantime
    (e.g. a changed price) must not be overwritten with the content loaded earlier.
    """
    ad_file, ad_file_relative, ad_cfg, _ad_cfg_orig = entry
    try:
        current = _dicts.load_dict(ad_file, "ad")
        if not isinstance(current, dict):
            raise ValueError(type(current).__name__)
    except (OSError, ValueError, YAMLError) as ex:
        LOG.error(" -> FAILED: could not re-read ad [%s]: %s", ad_file_relative, ex)
        result.failed += 1
        return None
    if not _published_ads.ad_matches_id(current, ad_cfg.id):
        LOG.warning(" -> SKIPPED: ad [%s] changed its ID since it was loaded; run sync-status again", ad_file_relative)
        result.failed += 1
        return None
    return current


def _save_ad(entry:LoadedAd, content:dict[str, Any], result:SyncStatusResult) -> bool:
    """Save the ad file; return ``False`` (counted as failed) if that is not possible."""
    ad_file, ad_file_relative, _ad_cfg, _ad_cfg_orig = entry
    try:
        _dicts.save_dict(ad_file, content)
    except OSError as ex:
        LOG.error(" -> FAILED: could not save ad [%s]: %s", ad_file_relative, ex)
        result.failed += 1
        return False
    return True


def _disable_ad(entry:LoadedAd, result:SyncStatusResult) -> None:
    """Set ``active: false`` in the file of an ad that is no longer listed online."""
    _ad_file, ad_file_relative, ad_cfg, _ad_cfg_orig = entry
    current = _reload_ad(entry, result)
    if current is None:
        return
    if current.get("active") is False:
        LOG.info(" -> SKIPPED: inactive ad [%s]", ad_file_relative)
        return
    current["active"] = False
    if _save_ad(entry, current, result):
        LOG.info(" -> DISABLED: ad [%s] (ID: %s) is not listed in your account; set to active: false", ad_file_relative, ad_cfg.id)
        result.disabled += 1


def _sync_ad(entry:LoadedAd, online_ad:PublishedAd, result:SyncStatusResult) -> None:
    """Write the online state and expiry date of one ad to its file if they differ from the stored values."""
    _ad_file, ad_file_relative, ad_cfg, _ad_cfg_orig = entry
    current = _reload_ad(entry, result)
    if current is None:
        return
    stored_state = current.get("online_state")
    stored_expires_on = _stored_expiry(current.get("expires_on"))

    state = online_ad.get("state")
    new_state = str(state) if state is not None and str(state).strip() else None  # missing or empty means unknown
    expiry_valid = True
    try:
        new_expires_on = parse_expiry_date(online_ad.get("endDate"))
    except ValueError:
        LOG.warning(
            " -> ad [%s] (ID: %s): invalid expiry date from kleinanzeigen.de: %s; keeping the local value",
            ad_file_relative, ad_cfg.id, online_ad.get("endDate"),
        )
        expiry_valid = False
        new_expires_on = stored_expires_on

    if new_state == stored_state and new_expires_on == stored_expires_on:
        LOG.info(" -> UNCHANGED: ad [%s] (ID: %s)", ad_file_relative, ad_cfg.id)
        result.unchanged += 1
        return

    # Only the two auto-managed fields are touched; the round-trip dict keeps comments, order and all other values.
    # The date is written as an ISO string, which also works for JSON ad files.
    _set_or_remove(current, "online_state", new_state)
    if expiry_valid:
        _set_or_remove(current, "expires_on", new_expires_on.isoformat() if new_expires_on else None)
    if not _save_ad(entry, current, result):
        return

    LOG.info(
        " -> UPDATED: ad [%s] (ID: %s): state %s -> %s, expires %s -> %s",
        ad_file_relative, ad_cfg.id,
        stored_state or "-", new_state or "-",
        stored_expires_on.isoformat() if isinstance(stored_expires_on, date) else stored_expires_on or "-",
        new_expires_on.isoformat() if isinstance(new_expires_on, date) else new_expires_on or "-",
    )
    result.updated += 1


def sync_ad_status(
    ads:list[LoadedAd],
    online_ads:list[PublishedAd],
    *,
    report_online_ads_without_local_file:bool = True,
    disable_missing:bool = False,
) -> SyncStatusResult:
    """Match ``ads`` to ``online_ads`` by ID and write each ad's online state and expiry date to its file.

    - Local ads not listed online are reported and left unchanged, or set to ``active: false``
      when ``disable_missing`` is set.
    - Online ads without a local file are reported when ``report_online_ads_without_local_file`` is set.

    :raises AdBatchError: if at least one ad file could not be saved (after all other ads were processed)
    """
    online_by_id:dict[int, PublishedAd] = {}
    for published_ad in online_ads:
        try:
            online_by_id[int(published_ad["id"])] = published_ad
        except (KeyError, TypeError, ValueError):
            LOG.warning("Skipping online ad with non-numeric id: %s", published_ad.get("id"))

    result = SyncStatusResult()
    for entry in ads:
        _ad_file, ad_file_relative, ad_cfg, _ad_cfg_orig = entry
        matching_ad = online_by_id.get(ad_cfg.id) if ad_cfg.id is not None else None
        if matching_ad is None:
            result.not_found_online += 1
            if disable_missing and ad_cfg.active:
                _disable_ad(entry, result)
            else:
                LOG.warning(" -> NOT FOUND ONLINE: ad [%s] (ID: %s) is not listed in your account; local file left unchanged", ad_file_relative, ad_cfg.id)
            continue
        _sync_ad(entry, matching_ad, result)

    if report_online_ads_without_local_file:
        local_ids = {entry[2].id for entry in ads}
        missing_locally = [(ad_id, online_ad) for ad_id, online_ad in online_by_id.items() if ad_id not in local_ids]
        for ad_id, online_ad in missing_locally:
            LOG.info("Online ad %s ('%s') has no local ad file.", ad_id, online_ad.get("title") or "-")
        if missing_locally:
            LOG.info("Use 'download --ads=new' to download online ads that have no local ad file.")

    LOG.info("############################################")
    LOG.info(
        "DONE: Checked %s: %s updated, %s unchanged, %s not found online, %s disabled, %s failed",
        pluralize("ad", len(ads)), result.updated, result.unchanged, result.not_found_online, result.disabled, result.failed,
    )
    LOG.info("############################################")

    if result.failed:
        raise AdBatchError(_("Failed to save %s") % pluralize("ad", result.failed))
    return result
