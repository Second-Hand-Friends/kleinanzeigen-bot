# SPDX-FileCopyrightText: © Jens Bergmann and contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-ArtifactOfProjectHomePage: https://github.com/Second-Hand-Friends/kleinanzeigen-bot/
"""Browser-free ad discovery, validation, selector filtering, and content-hash helpers.

All functions take explicit dependencies — no implicit ``self`` plumbing, no
browser imports.  The module owns:

- file discovery from glob patterns
- selector validation and filtering (``new``, ``changed``, ``due``, ``all``,
  numeric IDs)
- ad model validation and default application
- category alias resolution
- image globbing and validation
- image content fingerprinting
- content-hash comparison and persistence

Orchestration entry point: :func:`load_ads`.
"""
from __future__ import annotations

import hashlib
import os
from datetime import datetime  # noqa: TC003 — used in runtime type narrowing via _misc.now()
from gettext import gettext as _
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from ruamel.yaml.error import YAMLError
from wcmatch import glob

from . import download_selection as _download_selection
from . import price_reduction as _price_reduction
from .ad_description import get_ad_description
from .model.ad_model import Ad, AdPartial
from .utils import dicts as _dicts
from .utils import loggers as _loggers
from .utils import misc as _misc
from .utils.files import abspath
from .utils.i18n import pluralize
from .utils.misc import ensure

if TYPE_CHECKING:
    from collections.abc import Sequence

LOG:Final[_loggers.Logger] = _loggers.get_logger(__name__)


# --------------------------------------------------------------------------- #
# File discovery
# --------------------------------------------------------------------------- #


def discover_ad_files(
    config_file_path:str,
    ad_file_patterns:list[str],
) -> dict[str, str]:
    """Glob for ad config files matching *ad_file_patterns*.

    Returns a ``{abspath: relative_path}`` dict, excluding any file whose
    basename is ``ad_fields.yaml``.
    """
    ad_files:dict[str, str] = {}
    data_root_dir = os.path.dirname(config_file_path)
    for file_pattern in ad_file_patterns:
        for ad_file in glob.glob(
            file_pattern,
            root_dir = data_root_dir,
            flags = glob.GLOBSTAR | glob.BRACE | glob.EXTGLOB,
        ):
            if not str(ad_file).endswith("ad_fields.yaml"):
                ad_files[abspath(ad_file, relative_to = data_root_dir)] = ad_file
    return ad_files


def find_replaced_ids(config_file_path:str, ad_file_patterns:list[str]) -> set[int]:
    """Return the IDs of all earlier ad versions (``replaced_ids``) that local ad files still wait to delete.

    Reads the raw files and ignores unusable ones, so that a broken ad file does not prevent downloads.
    """
    replaced_ids:set[int] = set()
    for ad_file in discover_ad_files(config_file_path, ad_file_patterns):
        try:
            replaced_ids.update(int(ad_id) for ad_id in _dicts.load_dict(ad_file, "ad").get("replaced_ids") or [])
        except (OSError, ValueError, TypeError, AttributeError, YAMLError) as ex:
            LOG.debug("Could not read replaced_ids from [%s]: %s", ad_file, ex)
    return replaced_ids


# --------------------------------------------------------------------------- #
# Ad model loading
# --------------------------------------------------------------------------- #


def load_ad(ad_cfg_orig:dict[str, Any], ad_defaults:Any, ad_file:str) -> Ad:
    """Validate a raw YAML dict into an :class:`Ad` with *ad_defaults* applied."""
    return AdPartial.model_validate(ad_cfg_orig, context = ad_file).to_ad(ad_defaults, context = ad_file)


# --------------------------------------------------------------------------- #
# Selector helpers
# --------------------------------------------------------------------------- #


def is_valid_ads_selector(ads_selector:str, valid_keywords:set[str]) -> bool:
    """Check whether *ads_selector* is valid for *valid_keywords*.

    Accepts a single keyword, a comma-separated list of keywords, or a
    comma-separated list of numeric IDs.  Mixed keyword+numeric selectors
    are rejected.
    """
    return (
        ads_selector in valid_keywords
        or all(s.strip() in valid_keywords for s in ads_selector.split(","))
        or _download_selection.is_numeric_ids_selector(ads_selector)
    )


# --------------------------------------------------------------------------- #
# Pure content-hash / due helpers (no I/O, no logging, no mutation)
# --------------------------------------------------------------------------- #


def has_ad_content_changed(ad_cfg:Ad, ad_cfg_orig:dict[str, Any]) -> bool:
    """Return ``True`` when the ad's stored *content_hash* differs from the
    current computed hash.

    Unlike :func:`check_ad_changed`, this function is **pure** — no logging,
    no mutation of *ad_cfg_orig*.  A missing or empty stored hash is treated
    as "not changed".
    """
    if ad_cfg.id is None:
        return False
    stored_hash = ad_cfg_orig.get("content_hash")
    if not stored_hash:  # None or empty string — hash never computed
        return False
    current_hash = AdPartial.model_validate(ad_cfg_orig).update_content_hash().content_hash
    return current_hash is not None and current_hash != stored_hash


def is_ad_due_for_republication(ad_cfg:Ad, *, now:datetime | None = None) -> bool:
    """Return ``True`` when *ad_cfg* is due for republication (pure).

    Unlike :func:`check_ad_republication`, this function is **pure** — no
    logging, no side effects.  Pass *now* for deterministic testing.
    """
    if ad_cfg.updated_on is None and ad_cfg.created_on is None:
        return True
    latest = ad_cfg.updated_on or ad_cfg.created_on
    if latest is None:
        return True
    if now is None:
        now = _misc.now()
    return (now - latest).days >= ad_cfg.republication_interval


# --------------------------------------------------------------------------- #
# Republication / change detection (with logging / mutation)
# --------------------------------------------------------------------------- #


def check_ad_republication(
    ad_cfg:Ad,
    ad_file_relative:str,
    *,
    now:datetime | None = None,
) -> bool:
    """Return ``True`` when *ad_cfg* is due for republication.

    Delegates to :func:`is_ad_due_for_republication` for the pure check,
    then adds logging when the ad is **not** due (SKIPPED message).

    The interval is measured against :func:`~kleinanzeigen_bot.utils.misc.now`
    by default; pass *now* to make the function deterministic in tests.
    """
    if is_ad_due_for_republication(ad_cfg, now = now):
        return True

    # Log why it was skipped — only reaches here when not due and a date exists
    if now is None:
        now = _misc.now()
    latest = ad_cfg.updated_on or ad_cfg.created_on
    if latest is not None:
        ad_age = now - latest
        LOG.info(
            " -> SKIPPED: ad [%s] was last published %d days ago. republication is only required every %s days",
            ad_file_relative,
            ad_age.days,
            ad_cfg.republication_interval,
        )
    return False


def check_ad_changed(
    ad_cfg:Ad,
    ad_cfg_orig:dict[str, Any],
    ad_file_relative:str,
) -> bool:
    """Return ``True`` when the ad's content hash differs from its stored hash.

    .. important::

        As a deliberate side effect, this function **mutates**
        ``ad_cfg_orig["content_hash"]`` with the freshly computed hash when a
        change is detected.  Callers must be aware of this mutation.
    """
    if not has_ad_content_changed(ad_cfg, ad_cfg_orig):
        return False

    # Recompute hash for logging and mutation
    current_hash = AdPartial.model_validate(ad_cfg_orig).update_content_hash().content_hash
    stored_hash = ad_cfg_orig.get("content_hash")

    LOG.debug("Hash comparison for [%s]:", ad_file_relative)
    LOG.debug("    Stored hash: %s", stored_hash)
    LOG.debug("    Current hash: %s", current_hash)

    LOG.info("Changes detected in ad [%s], will republish", ad_file_relative)
    # Update hash in original configuration
    ad_cfg_orig["content_hash"] = current_hash
    return True


# --------------------------------------------------------------------------- #
# Category & image resolution
# --------------------------------------------------------------------------- #


def resolve_ad_category(ad_cfg:Ad, categories:dict[str, str]) -> None:
    """Resolve *ad_cfg.category* alias to a numeric category ID in-place.

    An unknown alias is left untouched; the publishing form resolves it from the site's category data
    (or falls back to the parent alias).
    """
    if not ad_cfg.category:
        return

    resolved_category_id = categories.get(ad_cfg.category)
    if resolved_category_id:
        ad_cfg.category = resolved_category_id


def resolve_ad_images(ad_file:str, image_patterns:list[str]) -> list[str]:
    """Glob and validate image files matching *image_patterns*.

    Images are resolved relative to *ad_file*'s directory.  Supported
    extensions: ``.gif``, ``.jpg``, ``.jpeg``, ``.png``.

    Returns a deduplicated, ordered list of absolute paths.
    """
    if not image_patterns:
        return []

    images:list[str] = []
    ad_dir = os.path.dirname(ad_file)
    for image_pattern in image_patterns:
        pattern_images = set()
        for image_file in glob.glob(
            image_pattern,
            root_dir = ad_dir,
            flags = glob.GLOBSTAR | glob.BRACE | glob.EXTGLOB,
        ):
            image_file_ext = os.path.splitext(image_file)[1]
            ensure(
                image_file_ext.lower() in {".gif", ".jpg", ".jpeg", ".png"},
                _("Unsupported image file type [%s]") % image_file,
            )
            if os.path.isabs(image_file):
                pattern_images.add(image_file)
            else:
                pattern_images.add(abspath(image_file, relative_to = ad_file))
        images.extend(sorted(pattern_images))

    ensure(
        images or not image_patterns,
        _("No images found for given file patterns %s at %s") % (image_patterns, ad_dir),
    )
    return list(dict.fromkeys(images))


def compute_images_hash(images:Sequence[str] | None) -> str | None:
    """Return a SHA-256 fingerprint over the content of *images* in order.

    Only file contents and their order are hashed, not the paths: renaming or
    moving a file keeps the fingerprint, while replacing a file's content,
    reordering, adding, or removing images changes it.

    Returns ``None`` when there are no images or any file cannot be read, so
    callers treat the image state as unknown.
    """
    if not images:
        return None

    digest = hashlib.sha256()
    try:
        for image in images:
            with Path(image).open("rb") as image_file:
                digest.update(hashlib.file_digest(image_file, "sha256").digest())
    except OSError:
        return None
    return digest.hexdigest()


# --------------------------------------------------------------------------- #
# Main ad loading orchestration
# --------------------------------------------------------------------------- #


# Selector parsing


def _parse_ad_selector(ads_selector:str) -> tuple[list[int] | None, frozenset[str]]:
    """Parse *ads_selector* into numeric IDs and filter tokens.

    Returns:
        ``(ids, tokens)`` — a list of numeric IDs and a frozenset of
        token strings.  When the selector is purely numeric, *ids* is the
        parsed list and *tokens* is empty.  Otherwise *ids* is ``None``
        and *tokens* contains the stripped, non-empty selector tokens.
    """
    if _download_selection.is_numeric_ids_selector(ads_selector):
        return [int(n) for n in ads_selector.split(",")], frozenset()

    tokens = frozenset(token.strip() for token in ads_selector.split(",") if token.strip())
    return None, tokens


# Selector filtering


def _should_include_ad(
    ad_cfg:Ad,
    ad_cfg_orig:dict[str, Any],
    ad_file_relative:str,
    tokens:frozenset[str],
    command:str,
    *,
    exclude_ads_with_id:bool = True,
) -> bool:
    """Return ``True`` when *ad_cfg* matches the given filter *tokens*.

    Side effects: ``check_ad_changed`` may mutate ``ad_cfg_orig["content_hash"]``
    and may emit log messages.
    """
    should_include = False

    if "changed" in tokens and check_ad_changed(ad_cfg, ad_cfg_orig, ad_file_relative):
        should_include = True
    elif "changed" in tokens and command == "update" and _price_reduction.is_auto_price_reduction_due(ad_cfg, ad_file_relative):
        # Only the "update" command considers pending price reductions
        # as a reason to include a "changed" ad.
        should_include = True

    if "new" in tokens and (not ad_cfg.id or not exclude_ads_with_id):
        should_include = True
    elif "new" in tokens and ad_cfg.id and exclude_ads_with_id:
        LOG.info(" -> SKIPPED: ad [%s] is not new. already has an id assigned.", ad_file_relative)

    if "due" in tokens:
        if check_ad_republication(ad_cfg, ad_file_relative):
            should_include = True

    if "all" in tokens:
        should_include = True

    return should_include


# Selected-ad enrichment


def _prepare_selected_ad_entry(
    ad_file:str,
    ad_cfg:Ad,
    ad_defaults:Any,
    categories:dict[str, str],
) -> None:
    """Validate description, resolve category, and resolve images for an ad
    that has already passed inactive and selector filtering.

    May mutate *ad_cfg* (category resolution, image list assignment) and
    may raise :class:`AssertionError` via :func:`ensure`.
    """
    ensure(
        get_ad_description(ad_cfg, ad_defaults, with_affixes = False),
        _("-> property [description] not specified @ [%s]") % ad_file,
    )
    get_ad_description(ad_cfg, ad_defaults, with_affixes = True)  # validates complete description

    resolve_ad_category(ad_cfg, categories)

    if ad_cfg.images:
        ad_cfg.images = resolve_ad_images(ad_file, ad_cfg.images)


def load_ad_configs(
    *,
    config_file_path:str,
    ad_file_patterns:list[str],
    ad_defaults:Any,
) -> list[tuple[str, str, Ad, dict[str, Any]]]:
    """Discover, load raw YAML, validate, and apply defaults for every ad file.

    This is a **neutral** loading step — no selector filtering, no category
    resolution, no image globbing, no ``_prepare_selected_ad_entry()``.
    Returns a sorted list of ``(abspath, relpath, Ad, raw_dict)`` tuples.
    """
    ad_files = discover_ad_files(config_file_path, ad_file_patterns)
    result:list[tuple[str, str, Ad, dict[str, Any]]] = []
    for ad_file, ad_file_relative in sorted(ad_files.items()):
        ad_cfg_orig = _dicts.load_dict(ad_file, "ad")
        ad_cfg = load_ad(ad_cfg_orig, ad_defaults, ad_file)
        result.append((ad_file, ad_file_relative, ad_cfg, ad_cfg_orig))
    return result


_ONLINE_AD_COMMANDS = frozenset({"delete", "extend", "reserve", "activate"})


def load_ads(
    *,
    config_file_path:str,
    ad_file_patterns:list[str],
    ad_defaults:Any,
    categories:dict[str, str],
    ads_selector:str,
    command:str,
    ignore_inactive:bool = True,
    exclude_ads_with_id:bool = True,
) -> list[tuple[str, Ad, dict[str, Any]]]:
    """Load and validate all ad config files, optionally filtering inactive or already-published ads.

    This is the main orchestration function — it wires together file
    discovery, model validation, selector filtering, category resolution,
    and image globbing.  All inputs are explicit.

    Returns:
        list[tuple[str, Ad, dict[str, Any]]]:
        Tuples of ``(file_path, validated Ad model, original raw data)``.
    """
    LOG.info("Searching for ad config files...")
    loaded = load_ad_configs(
        config_file_path = config_file_path,
        ad_file_patterns = ad_file_patterns,
        ad_defaults = ad_defaults,
    )
    LOG.info(" -> found %s", pluralize("ad config file", loaded))
    if not loaded:
        return []

    ids, tokens = _parse_ad_selector(ads_selector)
    if ids is not None:
        LOG.info("Start fetch task for the ad(s) with id(s):")
        LOG.info(" | ".join(str(id_) for id_ in ids))

    ads:list[tuple[str, Ad, dict[str, Any]]] = []
    for ad_file, ad_file_relative, ad_cfg, ad_cfg_orig in loaded:

        # Keywords never select inactive ads. Commands acting on already-online ads
        # (delete, extend, reserve, activate) honour explicitly named IDs regardless
        # of ``active``; for publish/update, ``active: false`` still wins.
        explicit_id_overrides = ids is not None and command in _ONLINE_AD_COMMANDS
        if ignore_inactive and not ad_cfg.active and not explicit_id_overrides:
            LOG.info(" -> SKIPPED: inactive ad [%s]", ad_file_relative)
            continue

        if ids is not None:
            if ad_cfg.id not in ids:
                LOG.info(" -> SKIPPED: ad [%s] is not in list of given ids.", ad_file_relative)
                continue
        elif not _should_include_ad(
            ad_cfg, ad_cfg_orig, ad_file_relative,
            tokens, command, exclude_ads_with_id = exclude_ads_with_id,
        ):
            continue

        _prepare_selected_ad_entry(ad_file, ad_cfg, ad_defaults, categories)

        LOG.info(" -> LOADED: ad [%s]", ad_file_relative)
        ads.append((ad_file, ad_cfg, ad_cfg_orig))

    LOG.info("Loaded %s", pluralize("ad", ads))
    return ads


# --------------------------------------------------------------------------- #
# Content hash updates
# --------------------------------------------------------------------------- #


def update_content_hashes(ads:list[tuple[str, Ad, dict[str, Any]]]) -> int:
    """Recompute and persist content hashes for every loaded ad.

    Returns the count of ads whose hash actually changed.
    """
    changed = 0

    for idx, (ad_file, ad_cfg, ad_cfg_orig) in enumerate(ads, start = 1):
        LOG.info("Processing %s/%s: '%s' from [%s]...", idx, len(ads), ad_cfg.title, ad_file)
        current_hash = AdPartial.model_validate(ad_cfg_orig).update_content_hash().content_hash
        if current_hash != ad_cfg_orig.get("content_hash"):
            changed += 1
            ad_cfg_orig["content_hash"] = current_hash
            _dicts.save_dict(ad_file, ad_cfg_orig)

    LOG.info("############################################")
    LOG.info("DONE: Updated [content_hash] in %s", pluralize("ad", changed))
    LOG.info("############################################")
    return changed
