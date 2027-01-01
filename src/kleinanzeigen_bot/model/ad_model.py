# SPDX-FileCopyrightText: © Sebastian Thomschke and contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-ArtifactOfProjectHomePage: https://github.com/Second-Hand-Friends/kleinanzeigen-bot/
from __future__ import annotations

import enum

import hashlib, json  # isort: skip
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime  # noqa: TC003 Move import into a type-checking block
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from gettext import gettext as _
from typing import Annotated, Any, Final, Literal, Self

from pydantic import AfterValidator, Field, field_validator, model_validator

from kleinanzeigen_bot.model.config_model import AdDefaults, AutoPriceReductionConfig  # noqa: TC001 Move application import into a type-checking block
from kleinanzeigen_bot.utils import dicts
from kleinanzeigen_bot.utils.misc import parse_datetime, parse_decimal
from kleinanzeigen_bot.utils.pydantics import ContextualModel


class AdUpdateStrategy(enum.Enum):
    """Strategy for ad creation vs. modification on publish."""

    REPLACE = enum.auto()
    MODIFY = enum.auto()


MIN_TITLE_LENGTH:Final[int] = 10
MAX_TITLE_LENGTH:Final[int] = 65
MAX_DESCRIPTION_LENGTH:Final[int] = 4000
EURO_PRECISION:Final[Decimal] = Decimal("1")


@dataclass(frozen = True)
class PriceReductionStep:
    """Single reduction step with before/after values and floor clamp state."""

    cycle:int
    price_before:Decimal
    reduction_value:Decimal
    price_after_rounding:Decimal
    floor_applied:bool


def _OPTIONAL() -> Any:
    return Field(default = None)


def _ISO_DATETIME(default:datetime | None = None) -> Any:
    return Field(
        default = default,
        description = "ISO-8601 timestamp with optional timezone (e.g. 2024-12-25T00:00:00 or 2024-12-25T00:00:00Z)",
        json_schema_extra = {
            "anyOf": [
                {"type": "null"},
                {
                    "type": "string",
                    "pattern": (
                        r"^\d{4}-\d{2}-\d{2}T"  # date + 'T'
                        r"\d{2}:\d{2}:\d{2}"  # hh:mm:ss
                        r"(?:\.\d{1,6})?"  # optional .micro
                        r"(?:Z|[+-]\d{2}:\d{2})?$"  # optional Z or ±HH:MM
                    ),
                },
            ],
        },
    )


class ContactPartial(ContextualModel):
    name:str | None = _OPTIONAL()
    street:str | None = _OPTIONAL()
    zipcode:int | str | None = _OPTIONAL()
    location:str | None = _OPTIONAL()

    phone:str | None = _OPTIONAL()


def _validate_shipping_option_item(v:str) -> str:
    if not v.strip():
        raise ValueError("must be non-empty and non-blank")
    return v


ShippingOption = Annotated[str, AfterValidator(_validate_shipping_option_item)]

# ── Shipping option → carrier code mapping ──────────────────────────────────

#: Maps the user-facing config name (used in ad YAML) to the carrier code
#: used by the kleinanzeigen.de API and shipping dialog DOM.
CARRIER_CODE_BY_OPTION:Final[dict[str, str]] = {
    "DHL_2": "DHL_001",
    "Hermes_Päckchen": "HERMES_001",
    "Hermes_S": "HERMES_002",
    "DHL_5": "DHL_002",
    "Hermes_M": "HERMES_003",
    "DHL_10": "DHL_003",
    "DHL_20": "DHL_005",
    "DHL_31,5": "DHL_004",
    "Hermes_L": "HERMES_004",
}

#: Reverse mapping: carrier code → user-facing config name.
OPTION_NAME_BY_CARRIER_CODE:Final[dict[str, str]] = {v: k for k, v in CARRIER_CODE_BY_OPTION.items()}

#: Maps carrier code → (size_display_name, radio_value).
SIZE_INFO_BY_CARRIER_CODE:Final[dict[str, tuple[str, str]]] = {
    "HERMES_001": ("Klein", "SMALL"),
    "HERMES_002": ("Klein", "SMALL"),
    "DHL_001": ("Klein", "SMALL"),
    "HERMES_003": ("Mittel", "MEDIUM"),
    "DHL_002": ("Mittel", "MEDIUM"),
    "HERMES_004": ("Groß", "LARGE"),
    "DHL_003": ("Groß", "LARGE"),
    "DHL_004": ("Groß", "LARGE"),
    "DHL_005": ("Groß", "LARGE"),
}

#: Size group → all carrier codes in that group.
CARRIER_CODES_BY_SIZE:Final[dict[str, list[str]]] = {
    "Klein": ["HERMES_001", "HERMES_002", "DHL_001"],
    "Mittel": ["HERMES_003", "DHL_002"],
    "Groß": ["HERMES_004", "DHL_003", "DHL_004", "DHL_005"],
}

CONDITION_API_VALUES:Final[frozenset[str]] = frozenset({"new", "like_new", "ok", "alright", "defect"})


def validate_condition_api_mapping(mapping_name:str, mapping:Mapping[str, str]) -> None:
    unknown_values = set(mapping.values()) - CONDITION_API_VALUES
    if unknown_values:
        raise ValueError(f"{mapping_name} contains unsupported condition API values: {', '.join(sorted(unknown_values))}")


def _validate_auto_price_reduction_constraints(price:int | None, auto_price_reduction:AutoPriceReductionConfig | dict[str, Any] | None) -> None:
    """
    Validate auto_price_reduction configuration constraints.

    Raises ValueError if:
    - auto_price_reduction is enabled but price is None
    - min_price exceeds price
    """
    if not auto_price_reduction:
        return

    # Handle both dict (from before validation) and AutoPriceReductionConfig (after validation)
    if isinstance(auto_price_reduction, dict):
        enabled = auto_price_reduction.get("enabled", False)
        min_price = auto_price_reduction.get("min_price")
    else:
        enabled = auto_price_reduction.enabled
        min_price = auto_price_reduction.min_price

    if not enabled:
        return

    if price is None:
        raise ValueError(_("price must be specified when auto_price_reduction is enabled"))

    if min_price is not None:
        try:
            min_price_dec = Decimal(str(min_price))
            price_dec = Decimal(str(price))
        except Exception:  # noqa: BLE001
            # Let Pydantic's type validation surface the underlying issue
            return
        if min_price_dec > price_dec:
            raise ValueError(_("min_price must not exceed price"))


class AdPartial(ContextualModel):
    active:bool | None = _OPTIONAL()
    type:Literal["OFFER", "WANTED"] | None = _OPTIONAL()
    title:str = Field(..., min_length = MIN_TITLE_LENGTH, max_length = MAX_TITLE_LENGTH)
    description:str
    description_prefix:str | None = _OPTIONAL()
    description_suffix:str | None = _OPTIONAL()
    category:str
    special_attributes:dict[str, str] | None = _OPTIONAL()
    price:int | None = _OPTIONAL()
    price_type:Literal["FIXED", "NEGOTIABLE", "GIVE_AWAY", "NOT_APPLICABLE"] | None = _OPTIONAL()
    auto_price_reduction:AutoPriceReductionConfig | None = Field(default = None, description = "automatic price reduction configuration")
    repost_count:int = Field(default = 0, ge = 0, description = "number of successful publications for this ad (persisted between runs)")
    price_reduction_count:int = Field(default = 0, ge = 0, description = "internal counter: number of automatic price reductions already applied")
    shipping_type:Literal["PICKUP", "SHIPPING", "NOT_APPLICABLE"] | None = _OPTIONAL()
    shipping_costs:float | None = Field(
        default = None,
        json_schema_extra = {"deprecated": True},
        description = "DEPRECATED: Individual/custom shipping is no longer supported. Use shipping_options instead.",
    )
    shipping_options:list[ShippingOption] | None = _OPTIONAL()
    sell_directly:bool | None = _OPTIONAL()
    images:list[str] | None = _OPTIONAL()
    contact:ContactPartial | None = _OPTIONAL()
    republication_interval:int | None = _OPTIONAL()

    id:int | None = _OPTIONAL()
    created_on:datetime | None = _ISO_DATETIME()
    updated_on:datetime | None = _ISO_DATETIME()
    content_hash:str | None = _OPTIONAL()
    images_hash:str | None = Field(
        default = None,
        description = "auto-managed: fingerprint of the image files (content and order) as of the last successful publish/update; "
                      "lets 'update' keep unchanged images online instead of uploading them again",
    )
    online_state:str | None = Field(
        default = None,
        description = "auto-managed: state of the ad on kleinanzeigen.de as of the last sync-status run "
                      "(e.g. active, paused = reserved, inactive); independent of 'active'",
    )
    expires_on:date | None = Field(
        default = None,
        description = "auto-managed: expiry date of the ad on kleinanzeigen.de as of the last sync-status run (e.g. 2024-12-25)",
    )
    replaced_ids:list[int] | None = Field(
        default = None,
        description = "auto-managed: IDs of earlier versions of this ad that stay online until the republished ad is active; "
                      "'publish' then deletes them, and 'download --ads=new' and '--ads=all' skip them",
    )

    @field_validator("created_on", "updated_on", mode = "before")
    @classmethod
    def _parse_dates(cls, v:Any) -> Any:
        return parse_datetime(v)

    @field_validator("shipping_costs", mode = "before")
    @classmethod
    def _parse_shipping_costs(cls, v:Any) -> Any:
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        if isinstance(v, Sequence) and not isinstance(v, str):
            candidate = v[0] if len(v) == 1 else None
            if isinstance(candidate, str) and candidate in CARRIER_CODE_BY_OPTION:
                raise ValueError(_("shipping_costs expects a numeric value. Did you mean shipping_options: ['%s']?") % candidate)
            raise ValueError(_("shipping_costs expects a numeric value like 4.95, not a list/sequence"))
        if isinstance(v, str) and v in CARRIER_CODE_BY_OPTION:
            raise ValueError(_("shipping_costs expects a numeric value. Did you mean shipping_options: ['%s']?") % v)
        return round(parse_decimal(v), 2)

    # Keep Field min/max constraints for schema generation, but pre-validate title length
    # so we raise value_error instead of string_too_short/string_too_long. The latter
    # currently crashes format_validation_error() because expected_plural is missing.
    @field_validator("title", mode = "before")
    @classmethod
    def _validate_title_length(cls, v:Any) -> Any:
        if not isinstance(v, str):
            return v
        if len(v) < MIN_TITLE_LENGTH:
            raise ValueError(_("title length must be at least {min} characters").format(min = MIN_TITLE_LENGTH))
        if len(v) > MAX_TITLE_LENGTH:
            raise ValueError(_("title length exceeds {max} characters").format(max = MAX_TITLE_LENGTH))
        return v

    @field_validator("description")
    @classmethod
    def _validate_description_length(cls, v:str) -> str:
        if len(v) > MAX_DESCRIPTION_LENGTH:
            raise ValueError(f"description length exceeds {MAX_DESCRIPTION_LENGTH} characters")
        return v

    @model_validator(mode = "before")
    @classmethod
    def _validate_price_and_price_type(cls, values:dict[str, Any]) -> dict[str, Any]:
        price_type = values.get("price_type")
        price = values.get("price")
        auto_price_reduction = values.get("auto_price_reduction")

        if price_type == "GIVE_AWAY" and price is not None:
            raise ValueError("price must not be specified when price_type is GIVE_AWAY")
        if price_type == "FIXED" and price is None:
            raise ValueError("price is required when price_type is FIXED")

        # Validate auto_price_reduction configuration
        _validate_auto_price_reduction_constraints(price, auto_price_reduction)

        return values

    def update_content_hash(self) -> Self:
        """Calculate and updates the content_hash value for user-modifiable fields of the ad.

        Note: shipping_costs is intentionally included in the content hash during
        the deprecation phase to avoid unnecessary re-publishes for users with
        legacy configs. A future cleanup phase may remove it.
        """

        # 1) Dump to a plain dict, excluding the metadata fields:
        raw = self.model_dump(
            exclude = {
                "id",
                "created_on",
                "updated_on",
                "content_hash",
                "images_hash",
                "repost_count",
                "price_reduction_count",
                "online_state",
                "expires_on",
                "replaced_ids",
            },
            exclude_none = True,
            exclude_unset = True,
        )

        # 2) Recursively prune any empty containers:
        def prune(obj:Any) -> Any:
            if isinstance(obj, Mapping):
                return {
                    k: prune(v)
                    for k, v in obj.items()
                    # drop keys whose values are empty list/dict/set
                    if not (isinstance(v, (Mapping, Sequence, set)) and not isinstance(v, (str, bytes)) and len(v) == 0)
                }
            if isinstance(obj, Sequence) and not isinstance(obj, (str, bytes)):
                return [prune(v) for v in obj if not (isinstance(v, (Mapping, Sequence, set)) and not isinstance(v, (str, bytes)) and len(v) == 0)]
            return obj

        pruned = prune(raw)

        # 3) Produce a canonical JSON string and hash it:
        json_string = json.dumps(pruned, sort_keys = True)
        self.content_hash = hashlib.sha256(json_string.encode()).hexdigest()
        return self

    def to_ad(self, ad_defaults:AdDefaults, *, context:Any | None = None) -> Ad:
        """
        Returns a complete, validated Ad by merging this partial with values from ad_defaults.

        Any field that is `None` or `""` is filled from `ad_defaults` when it's not a list.

        Raises `ValidationError` when, after merging with `ad_defaults`, not all fields required by `Ad` are populated.
        """
        ad_cfg = self.model_dump()
        dicts.apply_defaults(
            target = ad_cfg,
            defaults = ad_defaults.model_dump(),
            ignore = lambda k, _: k == "description",  # ignore legacy global description config
            override = lambda _, v: (
                not isinstance(v, list) and (v is None or (isinstance(v, str) and v == ""))  # noqa: PLC1901
            ),
        )
        # Ensure internal counters are integers (not user-configurable)
        if not isinstance(ad_cfg.get("price_reduction_count"), int):
            ad_cfg["price_reduction_count"] = 0
        if not isinstance(ad_cfg.get("repost_count"), int):
            ad_cfg["repost_count"] = 0
        return Ad.model_validate(ad_cfg, context = context)


def _calculate_auto_price_internal(
    *, base_price:int | float | None, auto_price_reduction:AutoPriceReductionConfig | None, target_reduction_cycle:int, with_trace:bool
) -> tuple[int | None, list[PriceReductionStep], Decimal | None]:
    """
    Calculate the effective price for the current run using commercial rounding.

    Args:
        base_price: original configured price used as the starting point.
        auto_price_reduction: reduction configuration (enabled, strategy, amount, min_price, delays).
        target_reduction_cycle: which reduction cycle to calculate the price for (0 = no reduction, 1 = first reduction, etc.).

    Percentage reductions apply to the current price each cycle (compounded). Each reduction step is rounded
    to full euros (commercial rounding with ROUND_HALF_UP) before the next reduction is applied.
    Returns an int representing whole euros, or None when base_price is None.
    """
    if base_price is None:
        return None, [], None

    price = Decimal(str(base_price))

    if not auto_price_reduction or not auto_price_reduction.enabled or target_reduction_cycle <= 0:
        return int(price.quantize(EURO_PRECISION, rounding = ROUND_HALF_UP)), [], None

    if auto_price_reduction.strategy is None or auto_price_reduction.amount is None:
        return int(price.quantize(EURO_PRECISION, rounding = ROUND_HALF_UP)), [], None

    if auto_price_reduction.min_price is None:
        raise ValueError(_("min_price must be specified when auto_price_reduction is enabled"))

    # Prices are published as whole euros; ensure the configured floor cannot be undercut by int() conversion.
    price_floor = Decimal(str(auto_price_reduction.min_price)).quantize(EURO_PRECISION, rounding = ROUND_CEILING)
    repost_cycles = target_reduction_cycle
    steps:list[PriceReductionStep] = []

    for cycle_idx in range(repost_cycles):
        price_before = price
        reduction_value = (
            price * Decimal(str(auto_price_reduction.amount)) / Decimal("100")
            if auto_price_reduction.strategy == "PERCENTAGE"
            else Decimal(str(auto_price_reduction.amount))
        )
        price -= reduction_value
        # Commercial rounding: round to full euros after each reduction step
        price = price.quantize(EURO_PRECISION, rounding = ROUND_HALF_UP)
        floor_applied = False
        if price <= price_floor:
            price = price_floor
            floor_applied = True

        if with_trace:
            steps.append(
                PriceReductionStep(
                    cycle = cycle_idx + 1,
                    price_before = price_before,
                    reduction_value = reduction_value,
                    price_after_rounding = price,
                    floor_applied = floor_applied,
                )
            )

        if floor_applied:
            break

    return int(price), steps, price_floor


def calculate_auto_price(*, base_price:int | float | None, auto_price_reduction:AutoPriceReductionConfig | None, target_reduction_cycle:int) -> int | None:
    return _calculate_auto_price_internal(
        base_price = base_price,
        auto_price_reduction = auto_price_reduction,
        target_reduction_cycle = target_reduction_cycle,
        with_trace = False,
    )[0]


def calculate_auto_price_with_trace(
    *, base_price:int | float | None, auto_price_reduction:AutoPriceReductionConfig | None, target_reduction_cycle:int
) -> tuple[int | None, list[PriceReductionStep], Decimal | None]:
    """Calculate auto price and return a step-by-step reduction trace.

    Args:
        base_price: starting price before reductions.
        auto_price_reduction: reduction configuration (strategy, amount, floor, enabled).
        target_reduction_cycle: reduction cycle to compute (0 = no reduction, 1 = first reduction).

    Returns:
        A tuple of ``(price, steps, price_floor)`` where:
        - ``price`` is the computed effective price (``int``) or ``None`` when ``base_price`` is ``None``.
        - ``steps`` is a list of ``PriceReductionStep`` entries containing the cycle trace.
        - ``price_floor`` is the rounded ``Decimal`` floor used for clamping, or ``None`` when not applicable.
    """
    return _calculate_auto_price_internal(
        base_price = base_price,
        auto_price_reduction = auto_price_reduction,
        target_reduction_cycle = target_reduction_cycle,
        with_trace = True,
    )


# pyright: reportGeneralTypeIssues=false, reportIncompatibleVariableOverride=false
class Contact(ContactPartial):
    name:str
    zipcode:int | str


# pyright: reportGeneralTypeIssues=false, reportIncompatibleVariableOverride=false
class Ad(AdPartial):
    active:bool
    type:Literal["OFFER", "WANTED"]
    description:str
    price_type:Literal["FIXED", "NEGOTIABLE", "GIVE_AWAY", "NOT_APPLICABLE"]
    shipping_type:Literal["PICKUP", "SHIPPING", "NOT_APPLICABLE"]
    sell_directly:bool
    contact:Contact
    republication_interval:int
    auto_price_reduction:AutoPriceReductionConfig = Field(default_factory = AutoPriceReductionConfig)
    price_reduction_count:int = 0

    @model_validator(mode = "after")
    def _validate_auto_price_config(self) -> Ad:
        # Validate the final Ad object after merging with defaults
        # This ensures the merged configuration is valid even if raw YAML had None values
        _validate_auto_price_reduction_constraints(self.price, self.auto_price_reduction)
        return self

    @model_validator(mode = "after")
    def _validate_sell_directly(self) -> Ad:
        # Direct-buy rules apply only to non-WANTED ads.
        # WANTED ads with sell_directly: true are silently accepted
        # (publishing skips direct-buy handling for them).
        if self.type == "WANTED" or not self.sell_directly:
            return self

        if self.shipping_type != "SHIPPING":
            raise ValueError(
                _("sell_directly requires shipping_type to be SHIPPING")
            )
        if not self.shipping_options:
            raise ValueError(
                _("sell_directly requires at least one predefined shipping_options entry (shipping_costs alone is not sufficient)")
            )
        if self.price_type not in {"FIXED", "NEGOTIABLE"}:
            raise ValueError(
                _("sell_directly requires price_type to be FIXED or NEGOTIABLE")
            )

        return self
