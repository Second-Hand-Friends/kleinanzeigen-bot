# SPDX-FileCopyrightText: © Sebastian Thomschke and contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-ArtifactOfProjectHomePage: https://github.com/Second-Hand-Friends/kleinanzeigen-bot/
import json  # isort: skip
import asyncio
import errno
import shutil
import stat
from http.client import IncompleteRead
from pathlib import Path
from typing import Any, Final, TypedDict, cast
from unittest.mock import AsyncMock, MagicMock, call, patch
from urllib.error import URLError
from urllib.request import Request

import pytest
from jsonschema import Draft202012Validator
from ruamel.yaml import YAML

import kleinanzeigen_bot.extract as extract_module
from kleinanzeigen_bot.model.ad_model import OPTION_NAME_BY_CARRIER_CODE, AdPartial, ContactPartial
from kleinanzeigen_bot.model.config_model import Config, DownloadConfig
from kleinanzeigen_bot.utils import dicts
from kleinanzeigen_bot.utils.web_scraping_mixin import Browser, By, Element

SCHEMA_PATH:Final[Path] = Path(__file__).resolve().parents[2] / "schemas" / "ad.schema.json"


def _read_text_file(path:Path) -> str:
    return path.read_text(encoding = "utf-8")


def _load_astro_props_fixture(name:str) -> dict[str, Any]:
    """Load a saved Astro island props fixture from ``tests/fixtures``."""
    fixture_path = Path(__file__).resolve().parents[1] / "fixtures" / name
    return cast(dict[str, Any], json.loads(fixture_path.read_text(encoding = "utf-8")))


def _create_test_ad_partial(**overrides:Any) -> AdPartial:
    """Create a valid AdPartial payload for extract staging/rollback tests."""
    payload:dict[str, Any] = {
        "title": "Test Advertisement Title",
        "description": "Test Description",
        "category": "Dienstleistungen",
        "price": 100,
        "images": [],
        "contact": {
            "name": "Test User",
            "street": "Test Street 123",
            "zipcode": "12345",
            "location": "Test City",
        },
    }
    payload.update(overrides)
    return AdPartial.model_validate(payload)


class _DimensionsDict(TypedDict):
    ad_attributes:str


class _UniversalAnalyticsOptsDict(TypedDict):
    dimensions:_DimensionsDict


class _BelenConfDict(TypedDict):
    universalAnalyticsOpts:_UniversalAnalyticsOptsDict


class _SpecialAttributesDict(TypedDict, total=False):
    art_s:str
    condition_s:str


class _TestCaseDict(TypedDict):  # noqa: PYI049 Private TypedDict `...` is never used
    belen_conf:_BelenConfDict
    expected:_SpecialAttributesDict


@pytest.fixture
def test_extractor(browser_mock:MagicMock, test_bot_config:Config) -> extract_module.AdExtractor:
    """Provides a fresh extract_module.AdExtractor instance for testing.

    Dependencies:
        - browser_mock: Used to mock browser interactions
        - test_bot_config: Used to initialize the extractor with a valid configuration
    """
    return extract_module.AdExtractor(browser_mock, test_bot_config, Path("downloaded-ads"))


class TestDependentCategorySegment:
    """#1388: the value of the dependent picker attribute becomes the fourth category path segment."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("category", "attributes", "options", "expected"), [
        pytest.param("161/227/playstation", {"pc_videospiele.platform": "playstation_4"},
                     [("playstation_5", "PlayStation 5"), ("playstation_4", "PlayStation 4")], "161/227/playstation/playstation_4", id = "match"),
        pytest.param("161/227/playstation", {"art_s": "playstation"}, [("playstation_4", "PlayStation 4")], "161/227/playstation", id = "no-value-on-ad"),
        pytest.param("17/23/actionfiguren", {"art_s": "actionfiguren"}, [], "17/23/actionfiguren", id = "no-further-level"),
    ])
    async def test_appends_matching_dependent_value(
        self, test_extractor:extract_module.AdExtractor,
        category:str, attributes:dict[str, str], options:list[tuple[str, str]], expected:str,
    ) -> None:
        with patch("kleinanzeigen_bot.category_picker.dependent_picker_options", new_callable = AsyncMock, return_value = options):
            assert await test_extractor._with_dependent_category_segment(category, attributes) == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize("category", ["161/227", "161/227/playstation/playstation_4"])
    async def test_leaves_other_path_lengths_alone_without_requests(self, test_extractor:extract_module.AdExtractor, category:str) -> None:
        with patch("kleinanzeigen_bot.category_picker.dependent_picker_options", new_callable = AsyncMock) as options:
            assert await test_extractor._with_dependent_category_segment(category, {"x": "playstation_4"}) == category
        options.assert_not_awaited()


class TestAdExtractorBasics:
    """Basic synchronous tests for extract_module.AdExtractor."""

    def test_constructor(self, browser_mock:MagicMock, test_bot_config:Config) -> None:
        """Test the constructor of extract_module.AdExtractor"""
        extractor = extract_module.AdExtractor(browser_mock, test_bot_config, Path("downloaded-ads"))
        assert extractor.browser == browser_mock
        assert extractor.config == test_bot_config
        assert extractor.download_dir == Path("downloaded-ads")

    @pytest.mark.asyncio
    async def test_extract_island_props_preserves_decoded_entity_like_description(self, test_extractor:extract_module.AdExtractor) -> None:
        """Parse the browser-returned attribute before attempting HTML unescaping."""
        description = "Verkaufe LEGO-Set mit &quot;The Great Wall of China&quot;."
        astro_props = json.dumps({"data": [0, {"description": [0, description]}]})

        with patch.object(test_extractor, "web_execute", new_callable = AsyncMock, return_value = astro_props):
            island_props = await test_extractor._extract_island_props()

        assert island_props["description"] == [0, description]

    @pytest.mark.asyncio
    async def test_extract_island_props_unescapes_and_unwraps_ad_data(self, test_extractor:extract_module.AdExtractor) -> None:
        """Extract usable ad data from an HTML-escaped Astro props attribute."""
        astro_props = (
            "{&quot;data&quot;:[0,{&quot;formattedCreationDate&quot;:[0,&quot;22.08.2026&quot;],"
            "&quot;userDetails&quot;:[0,{&quot;contactName&quot;:[0,&quot;DanielP&quot;]}]}]}"
        )

        with patch.object(test_extractor, "web_execute", new_callable = AsyncMock, return_value = astro_props):
            island_props = await test_extractor._extract_island_props()

        assert island_props["formattedCreationDate"] == [0, "22.08.2026"]
        assert island_props["userDetails"] == [0, {"contactName": [0, "DanielP"]}]

    @pytest.mark.asyncio
    async def test_extract_island_props_ignores_malformed_data(self, test_extractor:extract_module.AdExtractor) -> None:
        """Ignore malformed island attributes so legacy extraction can continue."""
        with patch.object(test_extractor, "web_execute", new_callable = AsyncMock, return_value = "{not json"):
            assert await test_extractor._extract_island_props() == {}

    @pytest.mark.asyncio
    async def test_extract_island_props_returns_unwrapped_props_for_unexpected_data_shape(self, test_extractor:extract_module.AdExtractor) -> None:
        """Retain parseable props when their data envelope has an unexpected shape."""
        with patch.object(test_extractor, "web_execute", new_callable = AsyncMock, return_value = '{"data":"unexpected"}'):
            assert await test_extractor._extract_island_props() == {"data": "unexpected"}

    def test_unwrap_island_value_keeps_non_enveloped_values(self, test_extractor:extract_module.AdExtractor) -> None:
        """Keep ordinary values intact when they do not use Astro's tuple envelope."""
        assert test_extractor._unwrap_island_value("plain value") == "plain value"

    @pytest.mark.parametrize(
        ("url", "expected_id"),
        [
            ("https://www.kleinanzeigen.de/s-anzeige/test-title/12345678", 12345678),
            ("https://www.kleinanzeigen.de/s-anzeige/another-test/98765432", 98765432),
            ("https://www.kleinanzeigen.de/s-anzeige/invalid-id/abc", -1),
            ("https://www.kleinanzeigen.de/invalid-url", -1),
        ],
    )
    def test_extract_ad_id_from_ad_url(self, test_extractor:extract_module.AdExtractor, url:str, expected_id:int) -> None:
        """Test extraction of ad ID from different URL formats."""
        assert test_extractor.extract_ad_id_from_ad_url(url) == expected_id

    @pytest.mark.asyncio
    async def test_path_exists_helper(self, tmp_path:Path) -> None:
        """Test files.exists helper function."""

        from kleinanzeigen_bot.utils import files  # noqa: PLC0415

        # Test with existing path
        existing_file = tmp_path / "test.txt"
        existing_file.write_text("test")
        assert await files.exists(existing_file) is True
        assert await files.exists(str(existing_file)) is True

        # Test with non-existing path
        non_existing = tmp_path / "nonexistent.txt"
        assert await files.exists(non_existing) is False
        assert await files.exists(str(non_existing)) is False

    @pytest.mark.asyncio
    async def test_path_is_dir_helper(self, tmp_path:Path) -> None:
        """Test files.is_dir helper function."""

        from kleinanzeigen_bot.utils import files  # noqa: PLC0415

        # Test with directory
        test_dir = tmp_path / "testdir"
        test_dir.mkdir()
        assert await files.is_dir(test_dir) is True
        assert await files.is_dir(str(test_dir)) is True

        # Test with file
        test_file = tmp_path / "test.txt"
        test_file.write_text("test")
        assert await files.is_dir(test_file) is False
        assert await files.is_dir(str(test_file)) is False

        # Test with non-existing path
        non_existing = tmp_path / "nonexistent"
        assert await files.is_dir(non_existing) is False
        assert await files.is_dir(str(non_existing)) is False

    def test_download_and_save_image_sync_success(self, tmp_path:Path) -> None:
        """Test _download_and_save_image_sync with successful download."""
        from unittest.mock import MagicMock, mock_open  # noqa: PLC0415

        test_dir = tmp_path / "images"
        test_dir.mkdir()

        # Mock urllib response
        mock_response = MagicMock()
        mock_response.info().get_content_type.return_value = "image/jpeg"
        mock_response.__enter__ = MagicMock(return_value = mock_response)
        mock_response.__exit__ = MagicMock(return_value = False)

        with (
            patch("kleinanzeigen_bot.extract.urllib_request.urlopen", return_value = mock_response),
            patch("kleinanzeigen_bot.extract.open", mock_open()),
            patch("kleinanzeigen_bot.extract.shutil.copyfileobj"),
        ):
            result = extract_module.AdExtractor._download_and_save_image_sync("http://example.com/image.jpg", str(test_dir), "test_", 1)

            assert result is not None
            assert result.endswith((".jpe", ".jpeg", ".jpg"))
            assert "test_1" in result

    def test_download_and_save_image_sync_failure(self, tmp_path:Path) -> None:
        """Test _download_and_save_image_sync with download failure."""
        with patch("kleinanzeigen_bot.extract.urllib_request.urlopen", side_effect = URLError("Network error")):
            result = extract_module.AdExtractor._download_and_save_image_sync("http://example.com/image.jpg", str(tmp_path), "test_", 1)

            assert result is None


class TestAdExtractorPricing:
    """Tests for pricing related functionality."""

    @pytest.mark.parametrize(
        ("price_text", "expected_price", "expected_type"),
        [
            ("50 €", 50, "FIXED"),
            ("1.234 €", 1234, "FIXED"),
            ("50 € VB", 50, "NEGOTIABLE"),
            ("VB", None, "NEGOTIABLE"),
            ("Zu verschenken", None, "GIVE_AWAY"),
        ],
    )
    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_pricing_info(
        self, test_extractor:extract_module.AdExtractor, price_text:str, expected_price:int | None, expected_type:str
    ) -> None:
        """Test price extraction with different formats"""
        with patch.object(test_extractor, "web_text", new_callable = AsyncMock, return_value = price_text):
            price, price_type = await test_extractor._extract_pricing_info_from_ad_page()
            assert price == expected_price
            assert price_type == expected_type

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_pricing_info_timeout(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test price extraction when element is not found"""
        with patch.object(test_extractor, "web_text", new_callable = AsyncMock, side_effect = TimeoutError):
            price, price_type = await test_extractor._extract_pricing_info_from_ad_page()
            assert price is None
            assert price_type == "NOT_APPLICABLE"

    @pytest.mark.parametrize("web_text_result", ["", "\n    ", TimeoutError], ids = ["empty", "whitespace", "missing"])
    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_pricing_from_real_island_props_fixture(
        self, test_extractor:extract_module.AdExtractor, web_text_result:str | type[TimeoutError]
    ) -> None:
        """Real saved redesigned-page props restore the price when #viewad-price is empty or missing."""
        island_props = _load_astro_props_fixture("astro_ad_props_pickup.json")
        assert island_props["price"] == [0, {"amount": [0, 120], "type": [0, "NEGOTIABLE"]}]

        web_text_mock = (
            AsyncMock(side_effect = web_text_result) if web_text_result is TimeoutError else AsyncMock(return_value = web_text_result)
        )
        web_probe_mock = AsyncMock(return_value = None if web_text_result is TimeoutError else MagicMock())
        with patch.object(test_extractor, "web_text", web_text_mock), patch.object(test_extractor, "web_probe", web_probe_mock):
            price, price_type = await test_extractor._extract_pricing_info_from_ad_page(island_props = island_props)

        if web_text_result is TimeoutError:
            web_text_mock.assert_not_awaited()  # absent legacy element is decided by one quick probe (#1287)

        assert price == 120
        assert price_type == "NEGOTIABLE"

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_pricing_give_away_from_island_when_price_element_empty(self, test_extractor:extract_module.AdExtractor) -> None:
        """Give-away pricing ignores an incidental numeric island amount."""
        island_props:dict[str, Any] = {"price": [0, {"amount": [0, 0], "type": [0, "GIVE_AWAY"]}]}
        with (
            patch.object(test_extractor, "web_text", new_callable = AsyncMock, return_value = ""),
            patch.object(test_extractor, "web_probe", new_callable = AsyncMock, return_value = MagicMock()),
        ):
            price, price_type = await test_extractor._extract_pricing_info_from_ad_page(island_props = island_props)

        assert price is None
        assert price_type == "GIVE_AWAY"

    @pytest.mark.parametrize(
        ("amount", "price_type"),
        [
            (None, "FIXED"),
            (None, []),
            (None, {}),
        ],
        ids = ["fixed-without-amount", "list-type", "dict-type"],
    )
    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_pricing_normalizes_invalid_island_data(
        self,
        test_extractor:extract_module.AdExtractor,
        amount:int | None,
        price_type:Any,
    ) -> None:
        """Malformed island pricing yields a model-compatible no-price fallback."""
        island_props:dict[str, Any] = {"price": [0, {"amount": [0, amount], "type": [0, price_type]}]}
        with (
            patch.object(test_extractor, "web_text", new_callable = AsyncMock, return_value = ""),
            patch.object(test_extractor, "web_probe", new_callable = AsyncMock, return_value = MagicMock()),
        ):
            price, extracted_price_type = await test_extractor._extract_pricing_info_from_ad_page(island_props = island_props)

        assert price is None
        assert extracted_price_type == "NOT_APPLICABLE"

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_pricing_empty_element_without_island_data(
        self,
        test_extractor:extract_module.AdExtractor,
        caplog:pytest.LogCaptureFixture,
    ) -> None:
        """An empty #viewad-price without island data yields NOT_APPLICABLE and emits a warning."""
        with (
            patch.object(test_extractor, "web_text", new_callable = AsyncMock, return_value = ""),
            caplog.at_level("WARNING"),
        ):
            price, price_type = await test_extractor._extract_pricing_info_from_ad_page(island_props = {})

        assert price is None
        assert price_type == "NOT_APPLICABLE"
        assert any(record.name == extract_module.__name__ and record.levelname == "WARNING" for record in caplog.records)


@pytest.mark.unit
class TestAdExtractorLegacyProbes:
    """Legacy lookups on redesigned pages fail fast instead of waiting for the full timeout (#1287)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("has_island_fallback", "probe_result", "expect_probe", "expect_timeout"),
        [
            (False, None, False, False),
            (True, None, True, True),
            (True, "element", True, False),
        ],
        ids = ["no-island-fallback-no-probe", "fallback-and-absent-fails-fast", "fallback-and-present-continues"],
    )
    # pylint: disable=protected-access
    async def test_fail_fast_if_legacy_absent(
        self,
        test_extractor:extract_module.AdExtractor,
        probe_result:str | None,
        *,
        has_island_fallback:bool,
        expect_probe:bool,
        expect_timeout:bool,
    ) -> None:
        web_probe_mock = AsyncMock(return_value = MagicMock() if probe_result else None)
        with patch.object(test_extractor, "web_probe", web_probe_mock):
            if expect_timeout:
                with pytest.raises(TimeoutError):
                    await test_extractor._fail_fast_if_legacy_absent(
                        has_island_fallback = has_island_fallback, selector_type = By.ID, selector_value = "viewad-price",
                    )
            else:
                await test_extractor._fail_fast_if_legacy_absent(
                    has_island_fallback = has_island_fallback, selector_type = By.ID, selector_value = "viewad-price",
                )

        assert web_probe_mock.await_count == (1 if expect_probe else 0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "island_props",
        [
            {"shippingHeader": [0, "Nur Abholung"]},
            {"price": [0, {"amount": [0, None], "type": [0, "FIXED"]}]},
        ],
        ids = ["no-island-price", "unusable-island-price"],
    )
    # pylint: disable=protected-access
    async def test_redesigned_price_keeps_full_lookup_without_usable_island_price(
        self, test_extractor:extract_module.AdExtractor, island_props:dict[str, Any]
    ) -> None:
        """Island data without a usable price must not skip the regular, retrying #viewad-price lookup."""
        web_probe_mock = AsyncMock(return_value = None)
        with (
            patch.object(test_extractor, "web_probe", web_probe_mock),
            patch.object(test_extractor, "web_text", new_callable = AsyncMock, return_value = "25 €"),
        ):
            price, price_type = await test_extractor._extract_pricing_info_from_ad_page(island_props = island_props)

        assert (price, price_type) == (25, "FIXED")
        web_probe_mock.assert_not_awaited()

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_redesigned_shipping_skips_full_legacy_lookup(self, test_extractor:extract_module.AdExtractor) -> None:
        """A missing legacy shipping element on a redesigned page goes straight to the island data."""
        island_props:dict[str, Any] = {"shippingHeader": [0, "Nur Abholung"]}
        web_text_mock = AsyncMock(side_effect = AssertionError("full legacy lookup must not run"))
        with (
            patch.object(test_extractor, "web_probe", new_callable = AsyncMock, return_value = None),
            patch.object(test_extractor, "web_text", web_text_mock),
        ):
            shipping_type, costs, options = await test_extractor._extract_shipping_info_from_ad_page(island_props = island_props)

        assert (shipping_type, costs, options) == ("PICKUP", None, None)
        web_text_mock.assert_not_awaited()


class TestAdExtractorShipping:
    """Tests for shipping related functionality."""

    @pytest.mark.parametrize("island_header", [None, "Nur Abholung", "Versand möglich"])
    @pytest.mark.parametrize(
        ("shipping_text", "expected_type", "expected_cost"),
        [
            ("+ Versand ab 2,99 €", "SHIPPING", 2.99),
            ("Nur Abholung", "PICKUP", None),
            ("Versand möglich", "SHIPPING", None),
        ],
    )
    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_shipping_info(
        self, test_extractor:extract_module.AdExtractor, shipping_text:str, expected_type:str, expected_cost:float | None, island_header:str | None
    ) -> None:
        """DOM shipping text takes precedence over potentially conflicting island props."""
        with (
            patch.object(test_extractor, "page", MagicMock()),
            patch.object(test_extractor, "web_text", new_callable = AsyncMock, return_value = shipping_text),
            patch.object(test_extractor, "web_probe", new_callable = AsyncMock, return_value = MagicMock()),
            patch.object(test_extractor, "web_request", new_callable = AsyncMock) as mock_web_request,
        ):
            if expected_cost:
                shipping_response:dict[str, Any] = {
                    "data": {"shippingOptionsResponse": {"options": [{"id": "DHL_001", "priceInEuroCent": int(expected_cost * 100), "packageSize": "SMALL"}]}}
                }
                mock_web_request.return_value = {"content": json.dumps(shipping_response)}

            shipping_type, costs, options = await test_extractor._extract_shipping_info_from_ad_page(
                island_props = {"shippingHeader": [0, island_header]} if island_header is not None else None
            )

            assert shipping_type == expected_type
            assert costs == expected_cost
            if expected_cost:
                assert options == [OPTION_NAME_BY_CARRIER_CODE["DHL_001"]]
            else:
                assert options is None

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    @pytest.mark.parametrize("dom_text", [None, ""], ids = ["absent", "empty"])
    async def test_extract_shipping_info_from_island_props_fallback(self, test_extractor:extract_module.AdExtractor, dom_text:str | None) -> None:
        """Shipping falls back to island props when the legacy DOM element is absent or empty."""
        island_props:dict[str, Any] = {"shippingHeader": [0, "+ Versand ab 2,99 €"]}
        shipping_response:dict[str, Any] = {
            "content": json.dumps({"data": {"shippingOptionsResponse": {"options": [{"id": "DHL_001", "priceInEuroCent": 299, "packageSize": "SMALL"}]}}})
        }
        with (
            patch.object(test_extractor, "page", MagicMock()),
            patch.object(
                test_extractor,
                "web_text",
                new_callable = AsyncMock,
                side_effect = TimeoutError if dom_text is None else None,
                return_value = dom_text,
            ),
            patch.object(test_extractor, "web_probe", new_callable = AsyncMock, return_value = None if dom_text is None else MagicMock()),
            patch.object(test_extractor, "web_request", new_callable = AsyncMock, return_value = shipping_response),
        ):
            shipping_type, costs, options = await test_extractor._extract_shipping_info_from_ad_page(island_props = island_props)

            assert shipping_type == "SHIPPING"
            assert costs == 2.99
            assert options == [OPTION_NAME_BY_CARRIER_CODE["DHL_001"]]

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    @pytest.mark.parametrize(
        ("header_text", "expected_type"),
        [
            ("Nur Abholung", "PICKUP"),
            ("Versand möglich", "SHIPPING"),
        ],
    )
    async def test_extract_shipping_type_from_island_props_fallback_without_costs(
        self, test_extractor:extract_module.AdExtractor, header_text:str, expected_type:str
    ) -> None:
        """Island-prop fallback also covers PICKUP / shipping-without-costs wording."""
        island_props:dict[str, Any] = {"shippingHeader": [0, header_text]}
        with (
            patch.object(test_extractor, "page", MagicMock()),
            patch.object(test_extractor, "web_text", new_callable = AsyncMock, side_effect = TimeoutError),
            patch.object(test_extractor, "web_probe", new_callable = AsyncMock, return_value = None),
            patch.object(test_extractor, "web_request", new_callable = AsyncMock) as mock_web_request,
        ):
            shipping_type, costs, options = await test_extractor._extract_shipping_info_from_ad_page(island_props = island_props)

            assert shipping_type == expected_type
            assert costs is None
            assert options is None
            mock_web_request.assert_not_awaited()

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_shipping_info_island_props_without_shipping_header(self, test_extractor:extract_module.AdExtractor) -> None:
        """Missing shippingHeader island prop keeps the legacy NOT_APPLICABLE behaviour."""
        with (
            patch.object(test_extractor, "page", MagicMock()),
            patch.object(test_extractor, "web_text", new_callable = AsyncMock, side_effect = TimeoutError),
        ):
            shipping_type, costs, options = await test_extractor._extract_shipping_info_from_ad_page(island_props = {"formattedCreationDate": [0, "Heute"]})

            assert shipping_type == "NOT_APPLICABLE"
            assert costs is None
            assert options is None

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_shipping_from_real_island_props_fixture_shipping(self, test_extractor:extract_module.AdExtractor) -> None:
        """Real saved redesigned-page props (shipping ad) restore SHIPPING via the island fallback."""
        island_props = _load_astro_props_fixture("astro_ad_props_shipping.json")
        assert island_props["shippingHeader"] == [0, "+ Versand ab 0,99 €"]

        shipping_response:dict[str, Any] = {
            "content": json.dumps({"data": {"shippingOptionsResponse": {"options": [{"id": "DHL_001", "priceInEuroCent": 99, "packageSize": "SMALL"}]}}})
        }
        with (
            patch.object(test_extractor, "page", MagicMock()),
            patch.object(test_extractor, "web_text", new_callable = AsyncMock, side_effect = TimeoutError),
            patch.object(test_extractor, "web_probe", new_callable = AsyncMock, return_value = None),
            patch.object(test_extractor, "web_request", new_callable = AsyncMock, return_value = shipping_response),
        ):
            shipping_type, costs, options = await test_extractor._extract_shipping_info_from_ad_page(island_props = island_props)

        assert shipping_type == "SHIPPING"
        assert costs == 0.99
        assert options == [OPTION_NAME_BY_CARRIER_CODE["DHL_001"]]

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_shipping_from_real_island_props_fixture_pickup(self, test_extractor:extract_module.AdExtractor) -> None:
        """Real saved redesigned-page props (pickup ad) restore PICKUP via the island fallback."""
        island_props = _load_astro_props_fixture("astro_ad_props_pickup.json")
        assert island_props["shippingHeader"] == [0, "Nur Abholung"]

        with (
            patch.object(test_extractor, "page", MagicMock()),
            patch.object(test_extractor, "web_text", new_callable = AsyncMock, side_effect = TimeoutError),
            patch.object(test_extractor, "web_probe", new_callable = AsyncMock, return_value = None),
            patch.object(test_extractor, "web_request", new_callable = AsyncMock) as mock_web_request,
        ):
            shipping_type, costs, options = await test_extractor._extract_shipping_info_from_ad_page(island_props = island_props)

        assert shipping_type == "PICKUP"
        assert costs is None
        assert options is None
        mock_web_request.assert_not_awaited()

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_shipping_info_with_all_matching_options(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test shipping info extraction with all matching options enabled."""
        shipping_response = {
            "content": json.dumps(
                {
                    "data": {
                        "shippingOptionsResponse": {
                            "options": [
                                {"id": "HERMES_001", "priceInEuroCent": 489, "packageSize": "SMALL"},
                                {"id": "HERMES_002", "priceInEuroCent": 549, "packageSize": "SMALL"},
                                {"id": "DHL_001", "priceInEuroCent": 619, "packageSize": "SMALL"},
                            ]
                        }
                    }
                }
            )
        }

        # Enable all matching options in config
        test_extractor.config.download = DownloadConfig.model_validate({"include_all_matching_shipping_options": True})

        with (
            patch.object(test_extractor, "page", MagicMock()),
            patch.object(test_extractor, "web_text", new_callable = AsyncMock, return_value = "+ Versand ab 4,89 €"),
            patch.object(test_extractor, "web_request", new_callable = AsyncMock, return_value = shipping_response),
        ):
            shipping_type, costs, options = await test_extractor._extract_shipping_info_from_ad_page()

            assert shipping_type == "SHIPPING"
            assert costs == 4.89
            if options is not None:
                assert sorted(options) == ["DHL_2", "Hermes_Päckchen", "Hermes_S"]
            else:
                assert options is None

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_shipping_info_with_all_matching_options_no_match(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test shipping extraction when include-all is enabled but no option matches the price."""
        shipping_response = {
            "content": json.dumps(
                {
                    "data": {
                        "shippingOptionsResponse": {
                            "options": [
                                {"id": "DHL_001", "priceInEuroCent": 500, "packageSize": "SMALL"},
                                {"id": "HERMES_001", "priceInEuroCent": 600, "packageSize": "SMALL"},
                            ]
                        }
                    }
                }
            )
        }

        test_extractor.config.download = DownloadConfig.model_validate({"include_all_matching_shipping_options": True})

        with (
            patch.object(test_extractor, "page", MagicMock()),
            patch.object(test_extractor, "web_text", new_callable = AsyncMock, return_value = "+ Versand ab 4,89 €"),
            patch.object(test_extractor, "web_request", new_callable = AsyncMock, return_value = shipping_response),
        ):
            shipping_type, costs, options = await test_extractor._extract_shipping_info_from_ad_page()

            assert shipping_type == "SHIPPING"
            assert costs == 4.89
            assert options is None

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_shipping_info_with_excluded_options(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test shipping info extraction with excluded options."""
        shipping_response = {
            "content": json.dumps(
                {
                    "data": {
                        "shippingOptionsResponse": {
                            "options": [
                                {"id": "HERMES_001", "priceInEuroCent": 489, "packageSize": "SMALL"},
                                {"id": "HERMES_002", "priceInEuroCent": 549, "packageSize": "SMALL"},
                                {"id": "DHL_001", "priceInEuroCent": 619, "packageSize": "SMALL"},
                            ]
                        }
                    }
                }
            )
        }

        # Enable all matching options and exclude DHL in config
        test_extractor.config.download = DownloadConfig.model_validate({"include_all_matching_shipping_options": True, "excluded_shipping_options": ["DHL_2"]})

        with (
            patch.object(test_extractor, "page", MagicMock()),
            patch.object(test_extractor, "web_text", new_callable = AsyncMock, return_value = "+ Versand ab 4,89 €"),
            patch.object(test_extractor, "web_request", new_callable = AsyncMock, return_value = shipping_response),
        ):
            shipping_type, costs, options = await test_extractor._extract_shipping_info_from_ad_page()

            assert shipping_type == "SHIPPING"
            assert costs == 4.89
            if options is not None:
                assert sorted(options) == ["Hermes_Päckchen", "Hermes_S"]
            else:
                assert options is None

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_shipping_info_with_excluded_matching_option(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test shipping info extraction when the matching option is excluded."""
        shipping_response = {
            "content": json.dumps(
                {
                    "data": {
                        "shippingOptionsResponse": {
                            "options": [
                                {"id": "HERMES_001", "priceInEuroCent": 489, "packageSize": "SMALL"},
                                {"id": "HERMES_002", "priceInEuroCent": 549, "packageSize": "SMALL"},
                            ]
                        }
                    }
                }
            )
        }

        # Exclude the matching option
        test_extractor.config.download = DownloadConfig.model_validate({"excluded_shipping_options": ["Hermes_Päckchen"]})

        with (
            patch.object(test_extractor, "page", MagicMock()),
            patch.object(test_extractor, "web_text", new_callable = AsyncMock, return_value = "+ Versand ab 4,89 €"),
            patch.object(test_extractor, "web_request", new_callable = AsyncMock, return_value = shipping_response),
        ):
            shipping_type, costs, options = await test_extractor._extract_shipping_info_from_ad_page()

            assert shipping_type == "SHIPPING"
            assert costs == 4.89
            assert options is None

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_shipping_info_with_no_matching_option(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test shipping info extraction when price exists but NO matching option in API response."""
        shipping_response = {
            "content": json.dumps(
                {
                    "data": {
                        "shippingOptionsResponse": {
                            "options": [
                                {"id": "DHL_001", "priceInEuroCent": 500, "packageSize": "SMALL"},
                                {"id": "HERMES_001", "priceInEuroCent": 600, "packageSize": "SMALL"},
                            ]
                        }
                    }
                }
            )
        }

        with (
            patch.object(test_extractor, "page", MagicMock()),
            patch.object(test_extractor, "web_text", new_callable = AsyncMock, return_value = "+ Versand ab 7,00 €"),
            patch.object(test_extractor, "web_request", new_callable = AsyncMock, return_value = shipping_response),
        ):
            shipping_type, costs, options = await test_extractor._extract_shipping_info_from_ad_page()

            assert shipping_type == "SHIPPING"
            assert costs == 7.0
            assert options is None

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_shipping_info_timeout(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test shipping info extraction when shipping element is missing (TimeoutError)."""
        with (
            patch.object(test_extractor, "page", MagicMock()),
            patch.object(test_extractor, "web_text", new_callable = AsyncMock, side_effect = TimeoutError),
        ):
            shipping_type, costs, options = await test_extractor._extract_shipping_info_from_ad_page()

            assert shipping_type == "NOT_APPLICABLE"
            assert costs is None
            assert options is None


class TestAdExtractorNavigation:
    """Tests for navigation related functionality."""

    @pytest.mark.asyncio
    async def test_navigate_to_ad_page_with_url(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test navigation to ad page using a URL."""
        page_mock = AsyncMock()
        page_mock.url = "https://www.kleinanzeigen.de/s-anzeige/test/12345"

        with (
            patch.object(test_extractor, "page", page_mock),
            patch.object(test_extractor, "web_open", new_callable = AsyncMock) as mock_web_open,
            patch.object(test_extractor, "web_probe", new_callable = AsyncMock, return_value = None),
        ):
            result = await test_extractor.navigate_to_ad_page("https://www.kleinanzeigen.de/s-anzeige/test/12345")
            assert result is True
            mock_web_open.assert_called_with("https://www.kleinanzeigen.de/s-anzeige/test/12345")

    @pytest.mark.asyncio
    async def test_navigate_to_ad_page_with_id(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test navigation to ad page using an ID."""
        ad_id = 12345
        page_mock = AsyncMock()
        page_mock.url = f"https://www.kleinanzeigen.de/s-anzeige/test/{ad_id}"

        with (
            patch.object(test_extractor, "page", page_mock),
            patch.object(test_extractor, "web_open", new_callable = AsyncMock) as mock_web_open,
            patch.object(test_extractor, "web_probe", new_callable = AsyncMock, return_value = MagicMock()),
            patch.object(test_extractor, "web_find", new_callable = AsyncMock, return_value = MagicMock()),
            patch.object(test_extractor, "web_click", new_callable = AsyncMock) as mock_web_click,
        ):
            result = await test_extractor.navigate_to_ad_page(ad_id)
            assert result is True
            mock_web_open.assert_called_with(f"https://www.kleinanzeigen.de/s-suchanfrage.html?keywords={ad_id}")
            mock_web_click.assert_awaited_once_with(By.CLASS_NAME, "mfp-close")

    @pytest.mark.asyncio
    async def test_navigate_to_ad_page_with_popup(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test navigation to ad page with popup handling."""
        page_mock = AsyncMock()
        page_mock.url = "https://www.kleinanzeigen.de/s-anzeige/test/12345"

        input_mock = AsyncMock()
        input_mock.clear_input = AsyncMock()
        input_mock.send_keys = AsyncMock()
        input_mock.apply = AsyncMock(return_value = True)

        with (
            patch.object(test_extractor, "page", page_mock),
            patch.object(test_extractor, "web_open", new_callable = AsyncMock),
            patch.object(test_extractor, "web_probe", new_callable = AsyncMock, return_value = MagicMock()),
            patch.object(test_extractor, "web_find", new_callable = AsyncMock, return_value = input_mock),
            patch.object(test_extractor, "web_click", new_callable = AsyncMock) as mock_web_click,
            patch.object(test_extractor, "web_check", new_callable = AsyncMock, return_value = True),
        ):
            result = await test_extractor.navigate_to_ad_page(12345)
            assert result is True
            mock_web_click.assert_called_with(By.CLASS_NAME, "mfp-close")

    @pytest.mark.asyncio
    async def test_navigate_to_ad_page_invalid_id(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test navigation to ad page with invalid ID."""
        page_mock = AsyncMock()
        page_mock.url = "https://www.kleinanzeigen.de/s-suchen.html?k0"

        with (
            patch.object(test_extractor, "page", page_mock),
            patch.object(test_extractor, "web_open", new_callable = AsyncMock) as mock_web_open,
            patch.object(test_extractor, "web_find", new_callable = AsyncMock) as mock_web_find,
        ):
            result = await test_extractor.navigate_to_ad_page(99999)

        assert result is False
        mock_web_open.assert_awaited_once_with("https://www.kleinanzeigen.de/s-suchanfrage.html?keywords=99999")
        mock_web_find.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_navigate_to_ad_page_reloads_when_search_redirect_has_no_ad_content(self, test_extractor:extract_module.AdExtractor) -> None:
        """Retry once when the search page has not yet redirected to ad content."""
        page_mock = MagicMock()
        page_mock.url = "https://www.kleinanzeigen.de/s-anzeige/test/12345"

        with (
            patch.object(test_extractor, "page", page_mock),
            patch.object(test_extractor, "web_open", new_callable = AsyncMock) as mock_web_open,
            patch.object(test_extractor, "web_find", new_callable = AsyncMock, side_effect = [TimeoutError(), MagicMock()]),
            patch.object(test_extractor, "web_probe", new_callable = AsyncMock, return_value = None),
        ):
            assert await test_extractor.navigate_to_ad_page(12345) is True

        assert mock_web_open.await_args_list[1].args == (page_mock.url,)
        assert mock_web_open.await_args_list[1].kwargs == {"reload_if_already_open": True}

    @pytest.mark.asyncio
    async def test_extract_own_ads_urls(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test extraction of own ads URLs - basic test."""
        with (
            patch.object(test_extractor, "web_open", new_callable = AsyncMock),
            patch.object(test_extractor, "web_sleep", new_callable = AsyncMock),
            patch.object(test_extractor, "web_find", new_callable = AsyncMock) as mock_web_find,
            patch.object(test_extractor, "web_find_all", new_callable = AsyncMock) as mock_web_find_all,
            patch.object(test_extractor, "web_scroll_page_down", new_callable = AsyncMock),
            patch.object(test_extractor, "web_execute", new_callable = AsyncMock),
        ):
            # --- Setup mock objects for DOM elements ---
            # Mocks needed for the actual execution flow
            ad_list_container_mock = MagicMock()
            cardbox_mock = MagicMock()  # Represents the <li> element
            link_mock = MagicMock()  # Represents the <a> element
            link_mock.attrs = {"href": "/s-anzeige/test/12345"}  # Configure the desired output

            # Mocks for elements potentially checked but maybe not strictly needed for output
            # (depending on how robust the mocking is)
            # next_button_mock = MagicMock() # If needed for multi_page logic

            # --- Setup mock responses for web_find and web_find_all in CORRECT ORDER ---

            # 1. Initial find for ad list container (before loop)
            # 2. Find for ad list container (inside loop)
            # 3. Find for the link (inside list comprehension)
            mock_web_find.side_effect = [
                ad_list_container_mock,  # Call 1: find #my-manageitems-adlist (before loop)
                ad_list_container_mock,  # Call 2: find #my-manageitems-adlist (inside loop)
                link_mock,  # Call 3: find 'div.manageitems-item-ad h3 a.text-onSurface'
                # Add more mocks here if the pagination navigation logic calls web_find again
            ]

            # 1. Find all next buttons (pagination check) - Raise timeout for single page
            # 2. Find all '.cardbox' elements (inside loop)
            mock_web_find_all.side_effect = [
                TimeoutError("No pagination"),  # Call 1: find 'button[aria-label="Nächste"]' -> single page
                [cardbox_mock],  # Call 2: find .cardbox -> One ad item
            ]

            # --- Execute test and verify results ---
            refs = await test_extractor.extract_own_ads_urls()

            # --- Assertions ---
            assert refs == ["/s-anzeige/test/12345"]  # Now it should match

            # Optional: Verify calls were made as expected
            mock_web_find.assert_has_calls(
                [
                    call(By.ID, "my-manageitems-adlist"),
                    call(By.ID, "my-manageitems-adlist"),
                    call(By.CSS_SELECTOR, "div h3 a.text-onSurface", parent = cardbox_mock),
                ],
                any_order = False,
            )  # Check order if important

            mock_web_find_all.assert_has_calls(
                [
                    call(By.CSS_SELECTOR, 'button[aria-label="Nächste"]', timeout = 10),
                    call(By.CLASS_NAME, "cardbox", parent = ad_list_container_mock),
                ],
                any_order = False,
            )

    @pytest.mark.asyncio
    async def test_extract_own_ads_urls_paginates_with_enabled_next_button(self, test_extractor:extract_module.AdExtractor) -> None:
        """Ensure the paginator clicks the first enabled next button and advances."""
        ad_list_container_mock = MagicMock()
        cardbox_page_one = MagicMock()
        cardbox_page_two = MagicMock()
        link_page_one = MagicMock(attrs = {"href": "/s-anzeige/page-one/111"})
        link_page_two = MagicMock(attrs = {"href": "/s-anzeige/page-two/222"})

        next_button_enabled = AsyncMock()
        next_button_enabled.attrs = {}
        disabled_button = MagicMock()
        disabled_button.attrs = {"disabled": True}

        link_queue = [link_page_one, link_page_two]
        next_button_call = {"count": 0}
        cardbox_call = {"count": 0}

        async def fake_web_find(selector_type:By, selector_value:str, *, parent:Element | None = None, timeout:int | float | None = None) -> Element:
            if selector_type == By.ID and selector_value == "my-manageitems-adlist":
                return ad_list_container_mock
            if selector_type == By.CSS_SELECTOR and selector_value == "div h3 a.text-onSurface":
                return link_queue.pop(0)
            raise AssertionError(f"Unexpected selector {selector_type} {selector_value}")

        async def fake_web_find_all(
            selector_type:By, selector_value:str, *, parent:Element | None = None, timeout:int | float | None = None
        ) -> list[Element]:
            if selector_type == By.CSS_SELECTOR and selector_value == 'button[aria-label="Nächste"]':
                next_button_call["count"] += 1
                if next_button_call["count"] == 1:
                    return [next_button_enabled]  # initial detection -> multi page
                if next_button_call["count"] == 2:
                    return [disabled_button, next_button_enabled]  # navigation on page 1
                return [disabled_button]  # after navigating, stop
            if selector_type == By.CLASS_NAME and selector_value == "cardbox":
                cardbox_call["count"] += 1
                return [cardbox_page_one] if cardbox_call["count"] == 1 else [cardbox_page_two]
            raise AssertionError(f"Unexpected find_all selector {selector_type} {selector_value}")

        with (
            patch.object(test_extractor, "web_open", new_callable = AsyncMock),
            patch.object(test_extractor, "web_scroll_page_down", new_callable = AsyncMock),
            patch.object(test_extractor, "web_sleep", new_callable = AsyncMock),
            patch.object(test_extractor, "web_find", new_callable = AsyncMock, side_effect = fake_web_find),
            patch.object(test_extractor, "web_find_all", new_callable = AsyncMock, side_effect = fake_web_find_all),
        ):
            refs = await test_extractor.extract_own_ads_urls()

        assert refs == ["/s-anzeige/page-one/111", "/s-anzeige/page-two/222"]
        next_button_enabled.click.assert_awaited()  # triggered once during navigation

    @pytest.mark.asyncio
    async def test_extract_own_ads_urls_deduplicates_duplicate_refs_on_same_page(self, test_extractor:extract_module.AdExtractor) -> None:
        """Duplicate refs on one page should be deduplicated while still paginating."""
        ad_list_container_mock = MagicMock()
        cardbox_page_one_a = MagicMock()
        cardbox_page_one_b = MagicMock()
        cardbox_page_two = MagicMock()

        link_page_one_a = MagicMock(attrs = {"href": "/s-anzeige/duplicate/111"})
        link_page_one_b = MagicMock(attrs = {"href": "/s-anzeige/duplicate/111"})
        link_page_two = MagicMock(attrs = {"href": "/s-anzeige/page-two/222"})

        next_button_enabled = AsyncMock()
        next_button_enabled.attrs = {}
        disabled_button = MagicMock()
        disabled_button.attrs = {"disabled": True}

        link_queue = [link_page_one_a, link_page_one_b, link_page_two]
        next_button_call = {"count": 0}
        cardbox_call = {"count": 0}

        async def fake_web_find(selector_type:By, selector_value:str, *, parent:Element | None = None, timeout:int | float | None = None) -> Element:
            if selector_type == By.ID and selector_value == "my-manageitems-adlist":
                return ad_list_container_mock
            if selector_type == By.CSS_SELECTOR and selector_value == "div h3 a.text-onSurface":
                return link_queue.pop(0)
            raise AssertionError(f"Unexpected selector {selector_type} {selector_value}")

        async def fake_web_find_all(
            selector_type:By, selector_value:str, *, parent:Element | None = None, timeout:int | float | None = None
        ) -> list[Element]:
            if selector_type == By.CSS_SELECTOR and selector_value == 'button[aria-label="Nächste"]':
                next_button_call["count"] += 1
                if next_button_call["count"] == 1:
                    return [next_button_enabled]  # initial detection -> multi page
                if next_button_call["count"] == 2:
                    return [disabled_button, next_button_enabled]  # navigation on page 1
                return [disabled_button]  # after navigating, stop
            if selector_type == By.CLASS_NAME and selector_value == "cardbox":
                cardbox_call["count"] += 1
                if cardbox_call["count"] == 1:
                    return [cardbox_page_one_a, cardbox_page_one_b]
                return [cardbox_page_two]
            raise AssertionError(f"Unexpected find_all selector {selector_type} {selector_value}")

        with (
            patch.object(test_extractor, "web_open", new_callable = AsyncMock),
            patch.object(test_extractor, "web_scroll_page_down", new_callable = AsyncMock),
            patch.object(test_extractor, "web_sleep", new_callable = AsyncMock),
            patch.object(test_extractor, "web_find", new_callable = AsyncMock, side_effect = fake_web_find),
            patch.object(test_extractor, "web_find_all", new_callable = AsyncMock, side_effect = fake_web_find_all),
        ):
            refs = await test_extractor.extract_own_ads_urls()

        assert refs == ["/s-anzeige/duplicate/111", "/s-anzeige/page-two/222"]
        next_button_enabled.click.assert_awaited()  # triggered once during navigation

    @pytest.mark.asyncio
    async def test_extract_own_ads_urls_stops_when_second_page_contains_only_seen_refs(self, test_extractor:extract_module.AdExtractor) -> None:
        """Pagination should stop when page 2 only contains refs already seen on page 1."""
        ad_list_container_mock = MagicMock()
        cardbox_page_one = MagicMock()
        cardbox_page_two = MagicMock()

        link_page_one = MagicMock(attrs = {"href": "/s-anzeige/repeat/111"})
        link_page_two = MagicMock(attrs = {"href": "/s-anzeige/repeat/111"})

        next_button_enabled = AsyncMock()
        next_button_enabled.attrs = {}
        disabled_button = MagicMock()
        disabled_button.attrs = {"disabled": True}

        link_queue = [link_page_one, link_page_two]
        next_button_call = {"count": 0}
        cardbox_call = {"count": 0}

        async def fake_web_find(selector_type:By, selector_value:str, *, parent:Element | None = None, timeout:int | float | None = None) -> Element:
            if selector_type == By.ID and selector_value == "my-manageitems-adlist":
                return ad_list_container_mock
            if selector_type == By.CSS_SELECTOR and selector_value == "div h3 a.text-onSurface":
                return link_queue.pop(0)
            raise AssertionError(f"Unexpected selector {selector_type} {selector_value}")

        async def fake_web_find_all(
            selector_type:By, selector_value:str, *, parent:Element | None = None, timeout:int | float | None = None
        ) -> list[Element]:
            if selector_type == By.CSS_SELECTOR and selector_value == 'button[aria-label="Nächste"]':
                next_button_call["count"] += 1
                if next_button_call["count"] == 1:
                    return [next_button_enabled]  # initial detection -> multi page
                if next_button_call["count"] == 2:
                    return [disabled_button, next_button_enabled]  # navigation on page 1
                return [disabled_button]  # after navigating, stop
            if selector_type == By.CLASS_NAME and selector_value == "cardbox":
                cardbox_call["count"] += 1
                return [cardbox_page_one] if cardbox_call["count"] == 1 else [cardbox_page_two]
            raise AssertionError(f"Unexpected find_all selector {selector_type} {selector_value}")

        with (
            patch.object(test_extractor, "web_open", new_callable = AsyncMock),
            patch.object(test_extractor, "web_scroll_page_down", new_callable = AsyncMock),
            patch.object(test_extractor, "web_sleep", new_callable = AsyncMock),
            patch.object(test_extractor, "web_find", new_callable = AsyncMock, side_effect = fake_web_find),
            patch.object(test_extractor, "web_find_all", new_callable = AsyncMock, side_effect = fake_web_find_all),
        ):
            refs = await test_extractor.extract_own_ads_urls()

        assert refs == ["/s-anzeige/repeat/111"]
        next_button_enabled.click.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_extract_own_ads_urls_timeout_in_callback(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test that TimeoutError in extract_page_refs callback stops pagination."""
        with (
            patch.object(test_extractor, "web_open", new_callable = AsyncMock),
            patch.object(test_extractor, "web_sleep", new_callable = AsyncMock),
            patch.object(test_extractor, "web_find", new_callable = AsyncMock) as mock_web_find,
            patch.object(test_extractor, "web_find_all", new_callable = AsyncMock, return_value = []),
            patch.object(test_extractor, "web_scroll_page_down", new_callable = AsyncMock),
            patch.object(test_extractor, "web_execute", new_callable = AsyncMock),
        ):
            # Setup: ad list container exists, but web_find_all for cardbox raises TimeoutError
            ad_list_container_mock = MagicMock()

            call_count = {"count": 0}

            def mock_find_side_effect(*args:Any, **kwargs:Any) -> Element:
                call_count["count"] += 1
                if call_count["count"] == 1:
                    # First call: ad list container (before pagination loop)
                    return ad_list_container_mock
                # Second call: ad list container (inside callback)
                return ad_list_container_mock

            mock_web_find.side_effect = mock_find_side_effect

            # Make web_find_all for cardbox raise TimeoutError (simulating missing ad items)
            async def mock_find_all_side_effect(*args:Any, **kwargs:Any) -> list[Element]:
                raise TimeoutError("Ad items not found")

            with patch.object(test_extractor, "web_find_all", new_callable = AsyncMock, side_effect = mock_find_all_side_effect):
                refs = await test_extractor.extract_own_ads_urls()

            # Pagination should stop (TimeoutError in callback returns True)
            assert refs == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "single_item_find_result",
        [
            TimeoutError(),
            MagicMock(attrs = {}),
        ],
        ids = ["timeout", "missing-href"],
    )
    async def test_extract_own_ads_urls_skips_single_item(
        self,
        test_extractor:extract_module.AdExtractor,
        single_item_find_result:Any,
    ) -> None:
        """Bad single ad items should be skipped while valid items are still extracted."""
        ad_list_container_mock = MagicMock()
        first_item = MagicMock()
        second_item = MagicMock()
        valid_link = MagicMock()
        valid_link.attrs = {"href": "/s-anzeige/ok/999"}

        with (
            patch.object(test_extractor, "web_open", new_callable = AsyncMock),
            patch.object(test_extractor, "web_sleep", new_callable = AsyncMock),
            patch.object(test_extractor, "web_scroll_page_down", new_callable = AsyncMock),
            patch.object(
                test_extractor,
                "web_find_all",
                new_callable = AsyncMock,
                side_effect = [TimeoutError("No pagination"), [first_item, second_item]],
            ),
            patch.object(
                test_extractor,
                "web_find",
                new_callable = AsyncMock,
                side_effect = [ad_list_container_mock, ad_list_container_mock, single_item_find_result, valid_link],
            ),
        ):
            refs = await test_extractor.extract_own_ads_urls()

        assert refs == ["/s-anzeige/ok/999"]

    @pytest.mark.asyncio
    async def test_extract_own_ads_urls_generic_exception_in_callback(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test that generic Exception in extract_page_refs callback continues pagination."""
        with (
            patch.object(test_extractor, "web_open", new_callable = AsyncMock),
            patch.object(test_extractor, "web_sleep", new_callable = AsyncMock),
            patch.object(test_extractor, "web_find", new_callable = AsyncMock) as mock_web_find,
            patch.object(test_extractor, "web_scroll_page_down", new_callable = AsyncMock),
        ):
            # Setup: ad list container exists, but web_find_all raises generic Exception
            ad_list_container_mock = MagicMock()

            call_count = {"count": 0}

            def mock_find_side_effect(*args:Any, **kwargs:Any) -> Element:
                call_count["count"] += 1
                if call_count["count"] == 1:
                    # First call: ad list container (before pagination loop)
                    return ad_list_container_mock
                # Second call: ad list container (inside callback)
                return ad_list_container_mock

            mock_web_find.side_effect = mock_find_side_effect

            with patch.object(
                test_extractor,
                "web_find_all",
                new_callable = AsyncMock,
                side_effect = [TimeoutError("No pagination"), AttributeError("Unexpected error")],
            ):
                refs = await test_extractor.extract_own_ads_urls()

            # Pagination should continue despite exception (callback returns False)
            # Since it's a single page (no pagination), refs should be empty
            assert refs == []


class TestAdExtractorContent:
    """Tests for content extraction functionality."""

    # pylint: disable=protected-access

    @pytest.mark.asyncio
    async def test_extract_description_with_affixes(
        self, test_extractor:extract_module.AdExtractor, description_test_cases:list[tuple[dict[str, Any], str, str]], test_bot_config:Config, tmp_path:Path
    ) -> None:
        """Test extraction of description with various prefix/suffix configurations."""
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()

        # Mock the page
        page_mock = MagicMock()
        page_mock.url = "https://www.kleinanzeigen.de/s-anzeige/test/12345"
        test_extractor.page = page_mock

        for config, expected_raw, web_description_with_affixes in description_test_cases:
            test_extractor.config = test_bot_config.with_values(config)

            with patch.multiple(
                test_extractor,
                web_text = AsyncMock(
                    side_effect = [
                        "Test Title",  # Title extraction
                        web_description_with_affixes,  # Description with affixes (as it appears on web)
                        "03.02.2025",  # Creation date
                    ]
                ),
                web_probe = AsyncMock(return_value = None),
                web_execute = AsyncMock(return_value = {"universalAnalyticsOpts": {"dimensions": {"l3_category_id": "", "ad_attributes": ""}}}),
                _extract_category_from_ad_page = AsyncMock(return_value = "160"),
                _extract_special_attributes_from_ad_page = AsyncMock(return_value = {}),
                _extract_pricing_info_from_ad_page = AsyncMock(return_value = (None, "NOT_APPLICABLE")),
                _extract_shipping_info_from_ad_page = AsyncMock(return_value = ("NOT_APPLICABLE", None, None)),
                _extract_sell_directly_from_ad_page = AsyncMock(return_value = False),
                _download_images_from_ad_page = AsyncMock(return_value = []),
                _extract_contact_from_ad_page = AsyncMock(return_value = {}),
            ):
                ad_cfg, _staging_dir, _final_dir, _ad_file_stem = await test_extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)
                assert ad_cfg.description == expected_raw

    @pytest.mark.asyncio
    async def test_extract_description_with_affixes_timeout(self, test_extractor:extract_module.AdExtractor, tmp_path:Path) -> None:
        """Test handling of timeout when extracting description."""
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()

        # Mock the page
        page_mock = MagicMock()
        page_mock.url = "https://www.kleinanzeigen.de/s-anzeige/test/12345"
        test_extractor.page = page_mock

        with (
            patch.multiple(
                test_extractor,
                web_text = AsyncMock(
                    side_effect = [
                        "Test Title",  # Title extraction
                        TimeoutError("Timeout"),  # Description times out
                        "03.02.2025",  # Date succeeds (not reached)
                    ]
                ),
                web_probe = AsyncMock(return_value = None),
                web_execute = AsyncMock(return_value = {"universalAnalyticsOpts": {"dimensions": {"l3_category_id": "", "ad_attributes": ""}}}),
                _extract_category_from_ad_page = AsyncMock(return_value = "160"),
                _extract_special_attributes_from_ad_page = AsyncMock(return_value = {}),
                _extract_pricing_info_from_ad_page = AsyncMock(return_value = (None, "NOT_APPLICABLE")),
                _extract_shipping_info_from_ad_page = AsyncMock(return_value = ("NOT_APPLICABLE", None, None)),
                _extract_sell_directly_from_ad_page = AsyncMock(return_value = False),
                _download_images_from_ad_page = AsyncMock(return_value = []),
                _extract_contact_from_ad_page = AsyncMock(return_value = ContactPartial()),
            ),
            pytest.raises(TimeoutError),
        ):
            await test_extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)

    @pytest.mark.asyncio
    async def test_extract_description_with_affixes_no_affixes(self, test_extractor:extract_module.AdExtractor, tmp_path:Path) -> None:
        """Test extraction of description without any affixes in config."""
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()

        # Mock the page
        page_mock = MagicMock()
        page_mock.url = "https://www.kleinanzeigen.de/s-anzeige/test/12345"
        test_extractor.page = page_mock
        raw_description = "Original Description"

        with patch.multiple(
            test_extractor,
            web_text = AsyncMock(
                side_effect = [
                    "Test Title",  # Title extraction
                    raw_description,  # Description without affixes
                    "03.02.2025",  # Creation date
                ]
            ),
            web_probe = AsyncMock(return_value = None),
            web_execute = AsyncMock(return_value = {"universalAnalyticsOpts": {"dimensions": {"l3_category_id": "", "ad_attributes": ""}}}),
            _extract_category_from_ad_page = AsyncMock(return_value = "160"),
            _extract_special_attributes_from_ad_page = AsyncMock(return_value = {}),
            _extract_pricing_info_from_ad_page = AsyncMock(return_value = (None, "NOT_APPLICABLE")),
            _extract_shipping_info_from_ad_page = AsyncMock(return_value = ("NOT_APPLICABLE", None, None)),
            _extract_sell_directly_from_ad_page = AsyncMock(return_value = False),
            _download_images_from_ad_page = AsyncMock(return_value = []),
            _extract_contact_from_ad_page = AsyncMock(return_value = ContactPartial()),
        ):
            ad_cfg, _staging_dir, _final_dir, _ad_file_stem = await test_extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)
            assert ad_cfg.description == raw_description

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("options", "eligible", "expected", "expected_options", "warned"), [
        (None, True, False, [], True),
        ([], True, False, [], True),
        (["DHL_2"], True, True, ["DHL_2"], False),
        (None, False, False, None, False),
    ])
    async def test_extract_direct_purchase_with_unresolved_shipping(
        self, test_extractor:extract_module.AdExtractor, tmp_path:Path, caplog:pytest.LogCaptureFixture, *,
        options:list[str] | None, eligible:bool, expected:bool, expected_options:list[str] | None, warned:bool,
    ) -> None:
        """Unresolved shipping must not discard the ad, invent a carrier, or let ad defaults re-enable direct purchase."""
        test_extractor.config = test_extractor.config.with_values({"ad_defaults": {"sell_directly": True}})
        test_extractor.page = MagicMock(url = "https://www.kleinanzeigen.de/s-anzeige/test/12345")
        with patch.multiple(
            test_extractor,
            web_text = AsyncMock(side_effect = ["Test Title", "Original Description", "03.02.2025"]),
            web_probe = AsyncMock(return_value = None),
            web_execute = AsyncMock(return_value = {"universalAnalyticsOpts": {"dimensions": {"l3_category_id": "", "ad_attributes": ""}}}),
            _extract_category_from_ad_page = AsyncMock(return_value = "160"),
            _extract_special_attributes_from_ad_page = AsyncMock(return_value = {}),
            _extract_pricing_info_from_ad_page = AsyncMock(return_value = (10, "FIXED")),
            _extract_shipping_info_from_ad_page = AsyncMock(return_value = ("SHIPPING", 4.99, options)),
            _extract_sell_directly_from_ad_page = AsyncMock(return_value = eligible),
            _download_images_from_ad_page = AsyncMock(return_value = []),
            _extract_contact_from_ad_page = AsyncMock(return_value = ContactPartial()),
        ), caplog.at_level("WARNING"):
            ad_cfg, *_ = await test_extractor._extract_ad_page_info_with_directory_handling(tmp_path, 12345)
        assert ad_cfg.sell_directly is expected
        assert ad_cfg.shipping_costs == 4.99
        assert ad_cfg.content_hash
        assert ad_cfg.shipping_options == expected_options
        assert ("no predefined shipping option" in caplog.text) is warned
        assert ad_cfg.to_ad(test_extractor.config.ad_defaults).sell_directly is expected

    @pytest.mark.asyncio
    async def test_extract_passes_ad_id_to_shipping_extraction(self, test_extractor:extract_module.AdExtractor, tmp_path:Path) -> None:
        """The ad id reaches the shipping extraction, which reads the edit form for own ads."""
        test_extractor.page = MagicMock(url = "https://www.kleinanzeigen.de/s-anzeige/test/12345")
        shipping = AsyncMock(return_value = ("SHIPPING", None, ["Hermes_Päckchen", "Hermes_S", "DHL_2"]))
        with patch.multiple(
            test_extractor,
            web_text = AsyncMock(side_effect = ["Test Title", "Original Description", "03.02.2025"]),
            web_probe = AsyncMock(return_value = None),
            web_execute = AsyncMock(return_value = {"universalAnalyticsOpts": {"dimensions": {"l3_category_id": "", "ad_attributes": ""}}}),
            _extract_category_from_ad_page = AsyncMock(return_value = "160"),
            _extract_special_attributes_from_ad_page = AsyncMock(return_value = {}),
            _extract_pricing_info_from_ad_page = AsyncMock(return_value = (10, "FIXED")),
            _extract_shipping_info_from_ad_page = shipping,
            _extract_sell_directly_from_ad_page = AsyncMock(return_value = True),
            _download_images_from_ad_page = AsyncMock(return_value = []),
            _extract_contact_from_ad_page = AsyncMock(return_value = ContactPartial()),
        ):
            ad_cfg, *_ = await test_extractor._extract_ad_page_info_with_directory_handling(tmp_path, 12345)
        assert shipping.await_args is not None
        assert shipping.await_args.kwargs["ad_id"] == 12345
        assert ad_cfg.shipping_options == ["Hermes_Päckchen", "Hermes_S", "DHL_2"]
        assert ad_cfg.shipping_costs is None
        assert ad_cfg.sell_directly is True

    @pytest.mark.asyncio
    async def test_extract_ad_page_info_uses_css_selector_for_creation_date(
        self,
        test_extractor:extract_module.AdExtractor,
        tmp_path:Path,
    ) -> None:
        """Test creation-date extraction uses the CSS selector directly."""
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()

        page_mock = MagicMock()
        page_mock.url = "https://www.kleinanzeigen.de/s-anzeige/test/12345"
        test_extractor.page = page_mock

        with (
            patch.object(test_extractor, "web_text", new_callable = AsyncMock) as mock_web_text,
            patch.multiple(
                test_extractor,
                web_execute = AsyncMock(return_value = {"universalAnalyticsOpts": {"dimensions": {"l3_category_id": "", "ad_attributes": ""}}}),
                _extract_category_from_ad_page = AsyncMock(return_value = "160"),
                _extract_special_attributes_from_ad_page = AsyncMock(return_value = {}),
                _extract_pricing_info_from_ad_page = AsyncMock(return_value = (None, "NOT_APPLICABLE")),
                _extract_shipping_info_from_ad_page = AsyncMock(return_value = ("NOT_APPLICABLE", None, None)),
                _extract_sell_directly_from_ad_page = AsyncMock(return_value = False),
                _download_images_from_ad_page = AsyncMock(return_value = []),
                _extract_contact_from_ad_page = AsyncMock(return_value = ContactPartial()),
            ),
            patch.object(test_extractor, "web_probe", new_callable = AsyncMock, return_value = None),
        ):
            mock_web_text.side_effect = ["Test Title", "Description text", "03.02.2025"]
            ad_cfg, _staging_dir, _final_dir, _ad_file_stem = await test_extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)

        mock_web_text.assert_any_await(By.CSS_SELECTOR, extract_module.DOWNLOAD_CREATION_DATE_SELECTOR)
        assert ad_cfg.created_on is not None
        assert ad_cfg.created_on.isoformat().startswith("2025-02-03")

    @pytest.mark.asyncio
    async def test_extract_ad_page_info_uses_island_creation_date_when_dom_is_missing(
        self,
        test_extractor:extract_module.AdExtractor,
    ) -> None:
        """Use the embedded date when neither supported DOM selector is available."""
        page_mock = MagicMock()
        page_mock.url = "https://www.kleinanzeigen.de/s-anzeige/test/12345"
        test_extractor.page = page_mock
        island_props = {"formattedCreationDate": [0, "22.08.2026"]}

        with (
            patch.object(test_extractor, "_extract_island_props", new_callable = AsyncMock, return_value = island_props),
            patch.object(test_extractor, "web_execute", new_callable = AsyncMock, return_value = None),
            patch.object(
                test_extractor,
                "web_text",
                new_callable = AsyncMock,
                side_effect = ["Description text", TimeoutError(), TimeoutError()],
            ),
            patch.multiple(
                test_extractor,
                _fetch_anonymous_ad_dimensions = AsyncMock(return_value = None),
                _extract_category_from_ad_page = AsyncMock(return_value = "160"),
                _extract_special_attributes_from_ad_page = AsyncMock(return_value = {}),
                _extract_pricing_info_from_ad_page = AsyncMock(return_value = (None, "NOT_APPLICABLE")),
                _extract_shipping_info_from_ad_page = AsyncMock(return_value = ("NOT_APPLICABLE", None, None)),
                _extract_sell_directly_from_ad_page = AsyncMock(return_value = False),
                _download_images_from_ad_page = AsyncMock(return_value = []),
                _extract_contact_from_ad_page = AsyncMock(return_value = ContactPartial()),
            ),
        ):
            ad_cfg = await test_extractor._extract_ad_page_info("/some/dir", 12345, "ad_12345", "Test Title")

        assert ad_cfg.created_on is not None
        assert ad_cfg.created_on.isoformat().startswith("2026-08-22")

    @pytest.mark.asyncio
    async def test_extract_ad_page_info_uses_island_creation_date_when_broader_selector_is_not_a_date(
        self,
        test_extractor:extract_module.AdExtractor,
    ) -> None:
        """Ignore unrelated extra-info text and retain the valid Astro creation date."""
        page_mock = MagicMock()
        page_mock.url = "https://www.kleinanzeigen.de/s-anzeige/test/12345"
        test_extractor.page = page_mock
        island_props = {"formattedCreationDate": [0, "22.08.2026"]}

        with (
            patch.object(test_extractor, "_extract_island_props", new_callable = AsyncMock, return_value = island_props),
            patch.object(test_extractor, "web_execute", new_callable = AsyncMock, return_value = None),
            patch.object(
                test_extractor,
                "web_text",
                new_callable = AsyncMock,
                side_effect = ["Description text", TimeoutError(), "Anzeige online"],
            ),
            patch.multiple(
                test_extractor,
                _fetch_anonymous_ad_dimensions = AsyncMock(return_value = None),
                _extract_category_from_ad_page = AsyncMock(return_value = "160"),
                _extract_special_attributes_from_ad_page = AsyncMock(return_value = {}),
                _extract_pricing_info_from_ad_page = AsyncMock(return_value = (None, "NOT_APPLICABLE")),
                _extract_shipping_info_from_ad_page = AsyncMock(return_value = ("NOT_APPLICABLE", None, None)),
                _extract_sell_directly_from_ad_page = AsyncMock(return_value = False),
                _download_images_from_ad_page = AsyncMock(return_value = []),
                _extract_contact_from_ad_page = AsyncMock(return_value = ContactPartial()),
            ),
        ):
            ad_cfg = await test_extractor._extract_ad_page_info("/some/dir", 12345, "ad_12345", "Test Title")

        assert ad_cfg.created_on is not None
        assert ad_cfg.created_on.isoformat().startswith("2026-08-22")

    @pytest.mark.asyncio
    async def test_resolve_download_title_prefers_published_metadata_for_owned_overview(
        self,
        test_extractor:extract_module.AdExtractor,
    ) -> None:
        """Use the clean manage-ads title even for an owned-overview download."""
        test_extractor.published_ads_by_id = {12345: {"id": 12345, "title": " Clean API Title "}}

        with patch.object(test_extractor, "_extract_title_from_ad_page", new_callable = AsyncMock) as mock_extract_title:
            title = await test_extractor._resolve_download_title(12345, owned_overview = True)

        assert title == "Clean API Title"
        mock_extract_title.assert_not_called()

    @pytest.mark.asyncio
    async def test_resolve_download_title_decodes_published_metadata_entities(self, test_extractor:extract_module.AdExtractor) -> None:
        """Decode HTML entities only when using the cached manage-ads title."""
        test_extractor.published_ads_by_id = {12345: {"id": 12345, "title": " Foo &#x2F; Bar &#x27;Test&#x27; &quot;Example&quot; "}}

        with patch.object(test_extractor, "_extract_title_from_ad_page", new_callable = AsyncMock) as mock_extract_title:
            title = await test_extractor._resolve_download_title(12345)

        assert title == "Foo / Bar 'Test' \"Example\""
        mock_extract_title.assert_not_called()

    @pytest.mark.asyncio
    async def test_resolve_download_title_falls_back_to_page_title(self, test_extractor:extract_module.AdExtractor) -> None:
        """Keep manual page extraction unchanged when manage-ads metadata is missing."""
        test_extractor.published_ads_by_id = {12345: {"id": 12345, "title": "   "}}

        with patch.object(test_extractor, "_extract_title_from_ad_page", new_callable = AsyncMock, return_value = "Page Title"):
            title = await test_extractor._resolve_download_title(12345)

        assert title == "Page Title"

    @pytest.mark.asyncio
    async def test_resolve_download_title_strips_deleted_decoration_for_owned_overview_ad(
        self,
        test_extractor:extract_module.AdExtractor,
    ) -> None:
        """Strip a verified status decoration only on an owned overview fallback."""
        test_extractor.published_ads_by_id = {}

        with patch.object(
            test_extractor,
            "_extract_title_from_ad_page",
            new_callable = AsyncMock,
            return_value = "Gelöscht • Original title",
        ):
            title = await test_extractor._resolve_download_title(12345, owned_overview = True)

        assert title == "Original title"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "page_title",
        ["Gelöscht • Original title", "Pausiert • Original title"],
    )
    async def test_resolve_download_title_keeps_decorations_outside_verified_owned_context(
        self,
        test_extractor:extract_module.AdExtractor,
        page_title:str,
    ) -> None:
        """Manual downloads and unverified status words keep the literal page title."""
        test_extractor.published_ads_by_id = {}

        with patch.object(
            test_extractor,
            "_extract_title_from_ad_page",
            new_callable = AsyncMock,
            return_value = page_title,
        ):
            manual_title = await test_extractor._resolve_download_title(12345)
            owned_title = await test_extractor._resolve_download_title(12345, owned_overview = True)

        assert manual_title == page_title
        assert owned_title == ("Original title" if page_title.startswith("Gelöscht") else page_title)

    @pytest.mark.asyncio
    async def test_cached_title_entities_are_decoded_before_title_validation(
        self,
        test_extractor:extract_module.AdExtractor,
        tmp_path:Path,
    ) -> None:
        """Validate downloaded ad info with the decoded visible title, not encoded entity text."""
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()
        encoded_title = f"{'A' * 58} &#x2F; B"
        decoded_title = f"{'A' * 58} / B"
        test_extractor.published_ads_by_id = {12345: {"id": 12345, "title": encoded_title}}

        page_mock = MagicMock()
        page_mock.url = "https://www.kleinanzeigen.de/s-anzeige/test/12345"
        test_extractor.page = page_mock

        with (
            patch.object(test_extractor, "web_text", new_callable = AsyncMock) as mock_web_text,
            patch.multiple(
                test_extractor,
                web_execute = AsyncMock(return_value = {"universalAnalyticsOpts": {"dimensions": {"l3_category_id": "", "ad_attributes": ""}}}),
                _extract_category_from_ad_page = AsyncMock(return_value = "160"),
                _extract_special_attributes_from_ad_page = AsyncMock(return_value = {}),
                _extract_pricing_info_from_ad_page = AsyncMock(return_value = (None, "NOT_APPLICABLE")),
                _extract_shipping_info_from_ad_page = AsyncMock(return_value = ("NOT_APPLICABLE", None, None)),
                _extract_sell_directly_from_ad_page = AsyncMock(return_value = False),
                _download_images_from_ad_page = AsyncMock(return_value = []),
                _extract_contact_from_ad_page = AsyncMock(return_value = ContactPartial()),
            ),
            patch.object(test_extractor, "_extract_title_from_ad_page", new_callable = AsyncMock) as mock_extract_title,
        ):
            mock_web_text.side_effect = ["Description text", "03.02.2025"]
            ad_cfg, _staging_dir, final_dir, ad_file_stem = await test_extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)

        assert len(encoded_title) > 65
        assert len(decoded_title) <= 65
        assert ad_cfg.title == decoded_title
        assert "&#x2F;" not in ad_file_stem
        assert "&#x2F;" not in final_dir.name
        assert "/" not in ad_file_stem
        assert "/" not in final_dir.name
        mock_extract_title.assert_not_called()

    @pytest.mark.asyncio
    async def test_directory_handling_uses_published_title_for_names_and_ad_info(
        self,
        test_extractor:extract_module.AdExtractor,
        tmp_path:Path,
    ) -> None:
        """Use the canonical manage-ads title consistently for paths and persisted ad info."""
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()
        title = "Beistelltisch aus Holz mit Glaseinsatz und Korb – 67 × 67 × 48 cm"
        test_extractor.published_ads_by_id = {3421140610: {"id": 3421140610, "title": title}}
        test_extractor.config.download.ad_file_name_template = "ad_{id}_{title}"

        ad_cfg = _create_test_ad_partial(title = title)

        with (
            patch.object(test_extractor, "_extract_title_from_ad_page", new_callable = AsyncMock) as mock_extract_title,
            patch.object(test_extractor, "_extract_ad_page_info", new_callable = AsyncMock, return_value = ad_cfg),
        ):
            cfg, staging_dir, final_dir, ad_file_stem = await test_extractor._extract_ad_page_info_with_directory_handling(
                base_dir,
                3421140610,
            )

        assert cfg.title == title
        assert ad_file_stem == "ad_3421140610_Beistelltisch aus Holz mit Glaseinsatz und Korb – 67 × 67 × 48 cm"
        assert staging_dir == base_dir / f".tmp-{ad_file_stem}"
        assert final_dir == base_dir / f"ad_3421140610_{title}"
        mock_extract_title.assert_not_called()

    @pytest.mark.asyncio
    async def test_extract_sell_directly_data_hit_true(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test sell_directly extraction with data hit - buyNowEligible=True."""
        # Setup extractor with published ads data
        test_extractor.published_ads_by_id = {123456789: {"id": 123456789, "buyNowEligible": True}}

        # Setup page URL
        test_extractor.page = MagicMock()
        test_extractor.page.url = "https://www.kleinanzeigen.de/s-anzeige/test-ad/123456789"

        result = await test_extractor._extract_sell_directly_from_ad_page()

        assert result is True

    @pytest.mark.asyncio
    async def test_extract_sell_directly_data_hit_false(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test sell_directly extraction with data hit - buyNowEligible=False."""
        test_extractor.published_ads_by_id = {123456789: {"id": 123456789, "buyNowEligible": False}}

        test_extractor.page = MagicMock()
        test_extractor.page.url = "https://www.kleinanzeigen.de/s-anzeige/test-ad/123456789"

        result = await test_extractor._extract_sell_directly_from_ad_page()

        assert result is False

    @pytest.mark.asyncio
    async def test_extract_sell_directly_data_miss(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test sell_directly extraction with data miss - ad ID not in cache returns None."""
        # Cache has a different ad ID than the one in the URL - true data miss
        test_extractor.published_ads_by_id = {987654321: {"id": 987654321, "buyNowEligible": True}}

        test_extractor.page = MagicMock()
        test_extractor.page.url = "https://www.kleinanzeigen.de/s-anzeige/test-ad/123456789"

        result = await test_extractor._extract_sell_directly_from_ad_page()

        assert result is None

    @pytest.mark.asyncio
    async def test_extract_sell_directly_empty_published_ads(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test sell_directly extraction with empty published_ads_by_id - returns None."""
        test_extractor.published_ads_by_id = {}

        test_extractor.page = MagicMock()
        test_extractor.page.url = "https://www.kleinanzeigen.de/s-anzeige/test-ad/123456789"

        result = await test_extractor._extract_sell_directly_from_ad_page()

        assert result is None

    @pytest.mark.asyncio
    async def test_extract_sell_directly_invalid_url(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test sell_directly extraction with invalid URL - returns None."""
        test_extractor.published_ads_by_id = {123456789: {"id": 123456789, "buyNowEligible": True}}

        test_extractor.page = MagicMock()
        test_extractor.page.url = "https://www.kleinanzeigen.de/invalid-url"

        result = await test_extractor._extract_sell_directly_from_ad_page()

        assert result is None

    @pytest.mark.asyncio
    async def test_extract_sell_directly_non_boolean_value(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test sell_directly extraction when buyNowEligible is not a boolean."""
        test_extractor.published_ads_by_id = {123456789: {"id": 123456789, "buyNowEligible": "true"}}  # String, not bool

        test_extractor.page = MagicMock()
        test_extractor.page.url = "https://www.kleinanzeigen.de/s-anzeige/test-ad/123456789"

        result = await test_extractor._extract_sell_directly_from_ad_page()

        assert result is None

    @pytest.mark.asyncio
    async def test_extract_sell_directly_missing_buy_now_field(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test sell_directly extraction when buyNowEligible field is missing."""
        test_extractor.published_ads_by_id = {123456789: {"id": 123456789, "state": "active"}}  # No buyNowEligible

        test_extractor.page = MagicMock()
        test_extractor.page.url = "https://www.kleinanzeigen.de/s-anzeige/test-ad/123456789"

        result = await test_extractor._extract_sell_directly_from_ad_page()

        assert result is None

    @pytest.mark.asyncio
    async def test_extract_sell_directly_integer_value(self, test_extractor:extract_module.AdExtractor) -> None:
        """Test sell_directly extraction when buyNowEligible is an integer (not bool)."""
        test_extractor.published_ads_by_id = {123456789: {"id": 123456789, "buyNowEligible": 1}}  # Integer, not bool

        test_extractor.page = MagicMock()
        test_extractor.page.url = "https://www.kleinanzeigen.de/s-anzeige/test-ad/123456789"

        result = await test_extractor._extract_sell_directly_from_ad_page()

        assert result is None


class TestAdExtractorCategory:
    """Tests for category extraction functionality."""

    @pytest.fixture
    def extractor(self, test_bot_config:Config) -> extract_module.AdExtractor:
        browser_mock = MagicMock(spec = Browser)
        config = test_bot_config.with_values({"ad_defaults": {"description": {"prefix": "Test Prefix", "suffix": "Test Suffix"}}})
        return extract_module.AdExtractor(browser_mock, config, Path("downloaded-ads"))

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_category(self, extractor:extract_module.AdExtractor) -> None:
        """Test category extraction from breadcrumb."""
        category_line = MagicMock()
        first_part = MagicMock()
        first_part.attrs = {"href": "/s-familie-kind-baby/c17"}
        second_part = MagicMock()
        second_part.attrs = {"href": "/s-spielzeug/c23"}

        with (
            patch.object(extractor, "web_find", new_callable = AsyncMock, side_effect = [category_line]) as mock_web_find,
            patch.object(extractor, "web_find_all", new_callable = AsyncMock, return_value = [first_part, second_part]) as mock_web_find_all,
        ):
            result = await extractor._extract_category_from_ad_page()
            assert result == "17/23"

            mock_web_find.assert_awaited_once_with(By.ID, "vap-brdcrmb")
            mock_web_find_all.assert_awaited_once_with(By.CSS_SELECTOR, "a", parent = category_line)

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_category_single_identifier(self, extractor:extract_module.AdExtractor) -> None:
        """Test category extraction when only a single breadcrumb code exists."""
        category_line = MagicMock()
        first_part = MagicMock()
        first_part.attrs = {"href": "/s-kleidung/c42"}

        with (
            patch.object(extractor, "web_find", new_callable = AsyncMock, side_effect = [category_line]) as mock_web_find,
            patch.object(extractor, "web_find_all", new_callable = AsyncMock, return_value = [first_part]) as mock_web_find_all,
        ):
            result = await extractor._extract_category_from_ad_page()
            assert result == "42/42"

            mock_web_find.assert_awaited_once_with(By.ID, "vap-brdcrmb")
            mock_web_find_all.assert_awaited_once_with(By.CSS_SELECTOR, "a", parent = category_line)

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_category_fallback_to_legacy_selectors(self, extractor:extract_module.AdExtractor) -> None:
        """Test category extraction when breadcrumb links are not available and legacy selectors are used."""
        category_line = MagicMock()
        first_part = MagicMock()
        first_part.attrs = {"href": 12345}  # Ensure str() conversion happens
        second_part = MagicMock()
        second_part.attrs = {"href": 67890}  # This will need str() conversion

        with (
            patch.object(extractor, "web_find", new_callable = AsyncMock) as mock_web_find,
            patch.object(extractor, "web_find_all", new_callable = AsyncMock, side_effect = TimeoutError) as mock_web_find_all,
        ):
            mock_web_find.side_effect = [category_line, first_part, second_part]

            result = await extractor._extract_category_from_ad_page()
            assert result == "12345/67890"

            mock_web_find.assert_any_call(By.ID, "vap-brdcrmb")
            mock_web_find.assert_any_call(By.CSS_SELECTOR, "a:nth-of-type(2)", parent = category_line)
            mock_web_find.assert_any_call(By.CSS_SELECTOR, "a:nth-of-type(3)", parent = category_line)
            mock_web_find_all.assert_awaited_once_with(By.CSS_SELECTOR, "a", parent = category_line)

    @pytest.mark.asyncio
    async def test_extract_category_legacy_selectors_timeout(self, extractor:extract_module.AdExtractor) -> None:
        """Ensure fallback timeout re-raises with translated message."""
        category_line = MagicMock()

        async def fake_web_find(selector_type:By, selector_value:str, *, parent:Element | None = None, timeout:int | float | None = None) -> Element:
            if selector_type == By.ID and selector_value == "vap-brdcrmb":
                return category_line
            raise TimeoutError("legacy selectors missing")

        with (
            patch.object(extractor, "web_find", new_callable = AsyncMock, side_effect = fake_web_find),
            patch.object(extractor, "web_find_all", new_callable = AsyncMock, side_effect = TimeoutError),
            pytest.raises(TimeoutError, match = "Unable to locate breadcrumb fallback selectors"),
        ):
            await extractor._extract_category_from_ad_page()

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_special_attributes_empty(self, extractor:extract_module.AdExtractor) -> None:
        """Test extraction of special attributes when empty."""
        belen_conf:dict[str, Any] = {"ad_attributes": ""}
        with patch.object(extractor, "_extract_special_attributes_from_dom", new_callable = AsyncMock, return_value = {}):
            result = await extractor._extract_special_attributes_from_ad_page(belen_conf)
            assert result == {}

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_special_attributes_not_empty(self, extractor:extract_module.AdExtractor) -> None:
        """Test extraction of special attributes when not empty."""

        special_atts = {"ad_attributes": "versand_s:t|color_s:creme|groesse_s:68|condition_s:alright|type_s:accessoires|art_s:maedchen"}
        result = await extractor._extract_special_attributes_from_ad_page(special_atts)
        assert len(result) == 5
        assert "versand_s" not in result
        assert "color_s" in result
        assert result["color_s"] == "creme"
        assert "groesse_s" in result
        assert result["groesse_s"] == "68"
        assert "condition_s" in result
        assert result["condition_s"] == "alright"
        assert "type_s" in result
        assert result["type_s"] == "accessoires"
        assert "art_s" in result
        assert result["art_s"] == "maedchen"

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_special_attributes_dom_fallback_when_missing(self, extractor:extract_module.AdExtractor) -> None:
        """When ad_attributes is missing, special attributes should be extracted via DOM fallback."""
        belen_conf:dict[str, Any] = {}
        with patch.object(
            extractor,
            "_extract_special_attributes_from_dom",
            new_callable = AsyncMock,
            return_value = {"condition_s": "new"},
        ):
            result = await extractor._extract_special_attributes_from_ad_page(belen_conf)

        assert result == {"condition_s": "new"}

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_special_attributes_falls_back_to_island_data(self, extractor:extract_module.AdExtractor) -> None:
        """Neither the page nor the anonymous fallback delivered dimensions and there is no details section."""
        dimensions:dict[str, Any] = {}
        island_props:dict[str, Any] = {
            "localizedAttributes": [1, [
                [0, {"localizedValue": [0, "Zubehör"], "localizedName": [0, "Art"]}],
                [0, {"localizedValue": [0, "Andere Fahrräder"], "localizedName": [0, "Typ"]}],
                [0, {"localizedValue": [0, "In Ordnung"], "localizedName": [0, "Zustand"]}],
            ]],
        }
        with patch.object(extractor, "_extract_special_attributes_from_dom", new_callable = AsyncMock, return_value = {}):
            result = await extractor._extract_special_attributes_from_ad_page(dimensions, island_props = island_props)

        assert result == {"art_s": "Zubehör", "condition_s": "alright"}

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_special_attributes_prefers_dimensions_over_island_data(self, extractor:extract_module.AdExtractor) -> None:
        """Island data is only a fallback and must not override the canonical dimension attributes."""
        dimensions:dict[str, Any] = {"ad_attributes": "art_s:weiteres|condition_s:alright"}
        island_props:dict[str, Any] = {
            "localizedAttributes": [1, [[0, {"localizedValue": [0, "Zubehör"], "localizedName": [0, "Art"]}]]],
        }

        result = await extractor._extract_special_attributes_from_ad_page(dimensions, island_props = island_props)

        assert result == {"art_s": "weiteres", "condition_s": "alright"}

    # pylint: disable=protected-access
    def test_extract_special_attributes_from_island_skips_unusable_entries(self, extractor:extract_module.AdExtractor) -> None:
        """Malformed entries, unknown labels and unknown condition texts are skipped without dropping usable attributes."""
        island_props:dict[str, Any] = {
            "localizedAttributes": [1, [
                [0, "not-a-dict"],
                [0, {"localizedValue": [0, None], "localizedName": [0, "Art"]}],
                [0, {"localizedValue": [0, "Unbekannt"], "localizedName": [0, "Zustand"]}],
                [0, {"localizedValue": [0, "Andere Fahrräder"], "localizedName": [0, "Typ"]}],
                [0, {"localizedValue": [0, "Zubehör"], "localizedName": [0, "Art"]}],
            ]],
        }

        assert extractor._extract_special_attributes_from_island(island_props) == {"art_s": "Zubehör"}

    @pytest.mark.parametrize(
        "island_props",
        [
            None,
            {"localizedAttributes": [1, []]},
            {"localizedAttributes": [1, [[0, {"localizedValue": [0, "Andere Fahrräder"], "localizedName": [0, "Typ"]}]]]},
        ],
    )
    # pylint: disable=protected-access
    def test_extract_special_attributes_from_island_returns_empty_without_recognized_attributes(
        self,
        extractor:extract_module.AdExtractor,
        island_props:dict[str, Any] | None,
    ) -> None:
        """No island data, an empty attribute list or only unknown labels yield no special attributes."""
        assert extractor._extract_special_attributes_from_island(island_props) == {}

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_special_attributes_from_dom_extracts_condition(self, extractor:extract_module.AdExtractor) -> None:
        """DOM fallback should extract condition_s from #viewad-details section."""
        detail_item = MagicMock()
        detail_item.text = "Zustand Neu"

        async def text_side_effect(by:Any, selector:str, *, parent:Any = None, **__:Any) -> str:
            if parent is detail_item:
                return "Neu"
            return ""

        async def visible_text_side_effect(element:Any) -> str:
            if element is detail_item:
                return "Zustand Neu"
            return ""

        with (
            patch.object(extractor, "web_find_all", new_callable = AsyncMock, return_value = [detail_item]),
            patch.object(extractor, "web_text", new_callable = AsyncMock, side_effect = text_side_effect),
            patch.object(extractor, "extract_visible_text", new_callable = AsyncMock, side_effect = visible_text_side_effect),
        ):
            result = await extractor._extract_special_attributes_from_dom()

        assert result == {"condition_s": "new"}

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_special_attributes_from_dom_keeps_art_display_casing(self, extractor:extract_module.AdExtractor) -> None:
        """Non-condition values keep their display casing, since publishing matches option labels case-sensitively."""
        art_item = MagicMock()
        condition_item = MagicMock()
        values = {id(art_item): ("Art Zubehör", "Zubehör"), id(condition_item): ("Zustand In Ordnung", "In Ordnung")}

        async def text_side_effect(by:Any, selector:str, *, parent:Any = None, **__:Any) -> str:
            return values[id(parent)][1]

        async def visible_text_side_effect(element:Any) -> str:
            return values[id(element)][0]

        with (
            patch.object(extractor, "web_find_all", new_callable = AsyncMock, return_value = [art_item, condition_item]),
            patch.object(extractor, "web_text", new_callable = AsyncMock, side_effect = text_side_effect),
            patch.object(extractor, "extract_visible_text", new_callable = AsyncMock, side_effect = visible_text_side_effect),
        ):
            result = await extractor._extract_special_attributes_from_dom()

        assert result == {"art_s": "Zubehör", "condition_s": "alright"}

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_special_attributes_from_dom_skips_malformed_row(self, extractor:extract_module.AdExtractor) -> None:
        """DOM fallback should skip rows where web_text raises TimeoutError and still extract valid rows."""
        good_item = MagicMock()
        good_item.text = "Zustand Neu"

        async def text_side_effect(by:Any, selector:str, *, parent:Any = None, **__:Any) -> str:
            if parent is good_item:
                return "Neu"
            raise TimeoutError("value span not found")

        async def visible_text_side_effect(element:Any) -> str:
            if element is good_item:
                return "Zustand Neu"
            return ""

        malformed_item = MagicMock()

        with (
            patch.object(
                extractor,
                "web_find_all",
                new_callable = AsyncMock,
                return_value = [malformed_item, good_item],
            ),
            patch.object(extractor, "web_text", new_callable = AsyncMock, side_effect = text_side_effect),
            patch.object(extractor, "extract_visible_text", new_callable = AsyncMock, side_effect = visible_text_side_effect),
        ):
            result = await extractor._extract_special_attributes_from_dom()

        assert result == {"condition_s": "new"}

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_special_attributes_from_dom_returns_empty_when_no_details_section(self, extractor:extract_module.AdExtractor) -> None:
        """DOM fallback should return empty dict when the details section is not found."""
        with patch.object(
            extractor,
            "web_find_all",
            new_callable = AsyncMock,
            side_effect = TimeoutError,
        ):
            result = await extractor._extract_special_attributes_from_dom()

        assert result == {}

    @pytest.mark.asyncio
    async def test_extract_special_attributes_falls_back_when_belen_conf_is_missing(self, extractor:extract_module.AdExtractor) -> None:
        """Use the DOM fallback when BelenConf is unavailable."""
        with patch.object(extractor, "_extract_special_attributes_from_dom", new_callable = AsyncMock, return_value = {"condition_s": "ok"}):
            result = await extractor._extract_special_attributes_from_ad_page(None)

        assert result == {"condition_s": "ok"}

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_special_attributes_from_dom_skips_unrecognized_label(self, extractor:extract_module.AdExtractor) -> None:
        """DOM fallback should skip rows whose label is not in the lookup map."""
        detail_item = MagicMock()

        async def text_side_effect(by:Any, selector:str, *, parent:Any = None, **__:Any) -> str:
            if parent is detail_item:
                return "SomeValue"
            return ""

        async def visible_text_side_effect(element:Any) -> str:
            if element is detail_item:
                return "UnrecognizedLabel SomeValue"
            return ""

        with (
            patch.object(extractor, "web_find_all", new_callable = AsyncMock, return_value = [detail_item]),
            patch.object(extractor, "web_text", new_callable = AsyncMock, side_effect = text_side_effect),
            patch.object(extractor, "extract_visible_text", new_callable = AsyncMock, side_effect = visible_text_side_effect),
        ):
            result = await extractor._extract_special_attributes_from_dom()

        assert result == {}

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_special_attributes_from_dom_skips_unmapped_condition_value(self, extractor:extract_module.AdExtractor) -> None:
        """DOM fallback should skip condition rows whose display value is not in the API mapping."""
        detail_item = MagicMock()

        async def text_side_effect(by:Any, selector:str, *, parent:Any = None, **__:Any) -> str:
            if parent is detail_item:
                return "Unbekannt"
            return ""

        async def visible_text_side_effect(element:Any) -> str:
            if element is detail_item:
                return "Zustand Unbekannt"
            return ""

        with (
            patch.object(extractor, "web_find_all", new_callable = AsyncMock, return_value = [detail_item]),
            patch.object(extractor, "web_text", new_callable = AsyncMock, side_effect = text_side_effect),
            patch.object(extractor, "extract_visible_text", new_callable = AsyncMock, side_effect = visible_text_side_effect),
        ):
            result = await extractor._extract_special_attributes_from_dom()

        assert result == {}


class TestAdExtractorContact:
    """Tests for contact information extraction."""

    @pytest.fixture
    def extractor(self, test_bot_config:Config) -> extract_module.AdExtractor:
        browser_mock = MagicMock(spec = Browser)
        config = test_bot_config.with_values({"ad_defaults": {"description": {"prefix": "Test Prefix", "suffix": "Test Suffix"}}})
        return extract_module.AdExtractor(browser_mock, config, Path("downloaded-ads"))

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_contact_info(self, extractor:extract_module.AdExtractor) -> None:
        """Test extraction of contact information."""
        street_element = MagicMock()
        contact_person_element = MagicMock()
        name_element = MagicMock()

        async def visible_text_side_effect(element:Any) -> str:
            if element is street_element:
                return "Example Street 123,"
            return ""

        with (
            patch.object(extractor, "page", MagicMock()),
            patch.object(extractor, "web_text", new_callable = AsyncMock) as mock_web_text,
            patch.object(extractor, "web_find", new_callable = AsyncMock),
            patch.object(extractor, "web_probe", new_callable = AsyncMock, side_effect = [street_element, contact_person_element, name_element, None]),
            patch.object(extractor, "extract_visible_text", new_callable = AsyncMock, side_effect = visible_text_side_effect),
        ):
            mock_web_text.side_effect = [
                "12345 Berlin - Mitte",
                "Test User",
            ]

            contact_info = await extractor._extract_contact_from_ad_page()
            assert contact_info.street == "Example Street 123"
            assert contact_info.zipcode == "12345"
            assert contact_info.location == "Berlin - Mitte"
            assert contact_info.name == "Test User"
            assert contact_info.phone is None

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_contact_info_timeout(self, extractor:extract_module.AdExtractor) -> None:
        """Test contact info extraction when elements are not found."""
        with (
            patch.object(extractor, "page", MagicMock()),
            patch.object(extractor, "web_text", new_callable = AsyncMock, side_effect = TimeoutError()),
            patch.object(extractor, "web_find", new_callable = AsyncMock, side_effect = TimeoutError()),
            pytest.raises(TimeoutError),
        ):
            await extractor._extract_contact_from_ad_page()

    @pytest.mark.asyncio
    async def test_extract_contact_uses_island_name_without_legacy_contact_container(self, extractor:extract_module.AdExtractor) -> None:
        """Keep the seller name when the redesigned page omits viewad-contact."""
        island_props = {"userDetails": [0, {"contactName": [0, "DanielP"]}]}

        with (
            patch.object(extractor, "web_text", new_callable = AsyncMock, return_value = "12345 Berlin - Mitte"),
            patch.object(extractor, "web_probe", new_callable = AsyncMock, side_effect = [None, None, None]),
        ):
            contact = await extractor._extract_contact_from_ad_page(island_props = island_props)

        assert contact.name == "DanielP"
        assert contact.street is None
        assert contact.phone is None

    @pytest.mark.asyncio
    async def test_extract_contact_uses_redesigned_seller_link(self, extractor:extract_module.AdExtractor) -> None:
        """Use the redesigned seller-profile link when legacy name markup is absent."""
        contact_element = MagicMock()
        seller_link = MagicMock()

        with (
            patch.object(extractor, "web_text", new_callable = AsyncMock, return_value = "12345 Berlin - Mitte"),
            patch.object(extractor, "web_probe", new_callable = AsyncMock, side_effect = [None, contact_element, None, seller_link, None]),
            patch.object(extractor, "extract_visible_text", new_callable = AsyncMock, return_value = "DanielP"),
        ):
            contact = await extractor._extract_contact_from_ad_page()

        assert contact.name == "DanielP"

    @pytest.mark.asyncio
    async def test_extract_contact_prefers_island_name_over_avatar_link(self, extractor:extract_module.AdExtractor) -> None:
        """The first seller link of the redesigned layout is the avatar and only contains the initials."""
        contact_element = MagicMock()
        avatar_link = MagicMock()
        island_props = {"userDetails": [0, {"contactName": [0, "Jane Doe"], "initials": [0, "J"]}]}

        async def probe_side_effect(by:By, value:str, **_kwargs:Any) -> Any:
            if by == By.ID and value == "viewad-contact":
                return contact_element
            if by == By.CSS_SELECTOR and value == "a[href*='/s-bestandsliste.html']":
                return avatar_link
            return None

        with (
            patch.object(extractor, "web_text", new_callable = AsyncMock, return_value = "12345 Berlin - Mitte"),
            patch.object(extractor, "web_probe", new_callable = AsyncMock, side_effect = probe_side_effect),
            patch.object(extractor, "extract_visible_text", new_callable = AsyncMock, return_value = "J") as mock_visible_text,
        ):
            contact = await extractor._extract_contact_from_ad_page(island_props = island_props)

        assert contact.name == "Jane Doe"
        mock_visible_text.assert_not_called()

    @pytest.mark.asyncio
    async def test_extract_contact_warns_when_island_has_no_seller_name_and_no_link(
        self,
        extractor:extract_module.AdExtractor,
        caplog:pytest.LogCaptureFixture,
    ) -> None:
        """Keep the seller name empty and warn when neither the seller link nor the island data provide a name."""
        contact_element = MagicMock()
        island_props = {"userDetails": [0, {"initials": [0, "J"]}]}

        async def probe_side_effect(by:By, value:str, **_kwargs:Any) -> Any:
            return contact_element if by == By.ID and value == "viewad-contact" else None

        with (
            patch.object(extractor, "web_text", new_callable = AsyncMock, return_value = "12345 Berlin - Mitte"),
            patch.object(extractor, "web_probe", new_callable = AsyncMock, side_effect = probe_side_effect),
            caplog.at_level("WARNING"),
        ):
            contact = await extractor._extract_contact_from_ad_page(island_props = island_props)

        assert not contact.name
        assert any("Could not extract seller name from contact area or Astro component data" in message for message in caplog.messages)

    @pytest.mark.asyncio
    async def test_extract_contact_uses_span_when_legacy_name_has_no_link(self, extractor:extract_module.AdExtractor) -> None:
        """Support legacy seller names rendered without an anchor element."""
        contact_element = MagicMock()
        name_element = MagicMock()

        with (
            patch.object(
                extractor,
                "web_text",
                new_callable = AsyncMock,
                side_effect = ["12345 Berlin - Mitte", TimeoutError(), "DanielP"],
            ),
            patch.object(extractor, "web_probe", new_callable = AsyncMock, side_effect = [None, contact_element, name_element, None]),
        ):
            contact = await extractor._extract_contact_from_ad_page()

        assert contact.name == "DanielP"

    @pytest.mark.asyncio
    async def test_extract_contact_keeps_empty_name_when_no_seller_source_exists(self, extractor:extract_module.AdExtractor) -> None:
        """Return an empty seller name when neither DOM nor Astro data provides one."""
        with (
            patch.object(extractor, "web_text", new_callable = AsyncMock, return_value = "12345 Berlin - Mitte"),
            patch.object(extractor, "web_probe", new_callable = AsyncMock, side_effect = [None, None, None]),
        ):
            contact = await extractor._extract_contact_from_ad_page()

        assert not contact.name

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_contact_info_with_street_timeout(self, extractor:extract_module.AdExtractor) -> None:
        """Test street extraction timeout does not abort contact extraction."""
        contact_person_element = MagicMock()
        name_element = MagicMock()
        street_element = MagicMock()

        with (
            patch.object(extractor, "page", MagicMock()),
            patch.object(extractor, "web_text", new_callable = AsyncMock) as mock_web_text,
            patch.object(extractor, "web_find", new_callable = AsyncMock),
            patch.object(extractor, "web_probe", new_callable = AsyncMock, side_effect = [street_element, contact_person_element, name_element, None]),
            patch.object(extractor, "extract_visible_text", new_callable = AsyncMock, side_effect = TimeoutError()),
        ):
            mock_web_text.side_effect = ["12345 Berlin - Mitte", "Test User"]

            contact_info = await extractor._extract_contact_from_ad_page()
            assert contact_info.street is None
            assert contact_info.zipcode == "12345"
            assert contact_info.location == "Berlin - Mitte"
            assert contact_info.name == "Test User"
            assert contact_info.phone is None

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_contact_info_with_phone_timeout(self, extractor:extract_module.AdExtractor) -> None:
        """Test phone extraction timeout does not abort contact extraction."""
        contact_person_element = MagicMock()
        name_element = MagicMock()
        phone_element = MagicMock()

        with (
            patch.object(extractor, "page", MagicMock()),
            patch.object(extractor, "web_text", new_callable = AsyncMock) as mock_web_text,
            patch.object(extractor, "web_find", new_callable = AsyncMock),
            patch.object(extractor, "web_probe", new_callable = AsyncMock, side_effect = [None, contact_person_element, name_element, phone_element]),
        ):
            mock_web_text.side_effect = ["12345 Berlin - Mitte", "Test User", TimeoutError()]

            contact_info = await extractor._extract_contact_from_ad_page()
            assert contact_info.street is None
            assert contact_info.zipcode == "12345"
            assert contact_info.location == "Berlin - Mitte"
            assert contact_info.name == "Test User"
            assert contact_info.phone is None

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_contact_info_with_phone(self, extractor:extract_module.AdExtractor) -> None:
        """Test extraction of contact information including phone number."""
        contact_person_element = MagicMock()
        name_element = MagicMock()
        phone_element = MagicMock()

        with (
            patch.object(extractor, "page", MagicMock()),
            patch.object(extractor, "web_text", new_callable = AsyncMock) as mock_web_text,
            patch.object(extractor, "web_find", new_callable = AsyncMock),
            patch.object(extractor, "web_probe", new_callable = AsyncMock, side_effect = [None, contact_person_element, name_element, phone_element]),
        ):
            mock_web_text.side_effect = ["12345 Berlin - Mitte", "Test User", "+49(0)1234 567890"]

            contact_info = await extractor._extract_contact_from_ad_page()
            assert contact_info.phone == "01234567890"  # Normalized phone number


class TestAdExtractorDownload:
    """Tests for download functionality."""

    @pytest.fixture
    def extractor(self, test_bot_config:Config) -> extract_module.AdExtractor:
        browser_mock = MagicMock(spec = Browser)
        config = test_bot_config.with_values({"ad_defaults": {"description": {"prefix": "Test Prefix", "suffix": "Test Suffix"}}})
        return extract_module.AdExtractor(browser_mock, config, Path("downloaded-ads"))

    @pytest.mark.asyncio
    async def test_download_ad(self, extractor:extract_module.AdExtractor, tmp_path:Path) -> None:
        """Test downloading an ad - directory creation and saving ad data."""
        # Use tmp_path for OS-agnostic path handling
        download_base = tmp_path / "downloaded-ads"
        final_dir = download_base / "ad_12345_Test Advertisement Title"
        staging_dir = download_base / ".tmp-ad_12345"
        staging_yaml_path = staging_dir / "ad_12345.yaml"
        extractor.download_dir = download_base
        staging_dir.mkdir(parents = True)

        with (
            patch("kleinanzeigen_bot.extract.dicts.save_dict", autospec = True) as mock_save_dict,
            patch.object(extractor, "_extract_ad_page_info_with_directory_handling", new_callable = AsyncMock) as mock_extract_with_dir,
        ):
            mock_extract_with_dir.return_value = (
                _create_test_ad_partial(),
                staging_dir,
                final_dir,
                "ad_12345",
            )

            await extractor.download_ad(12345)

            # Verify observable behavior: extraction and save were called
            mock_extract_with_dir.assert_called_once()
            mock_save_dict.assert_called_once()

            # Verify saved to correct location with correct data
            actual_call = mock_save_dict.call_args
            actual_path = Path(actual_call[0][0])
            assert actual_path == staging_yaml_path
            assert actual_call[0][1] == mock_extract_with_dir.return_value[0].model_dump(mode = "json")
            assert final_dir.exists()
            assert not staging_dir.exists()

    @pytest.mark.asyncio
    async def test_download_ad_passes_active_override(self, extractor:extract_module.AdExtractor, tmp_path:Path) -> None:
        """Test that download_ad forwards the active override to extraction."""
        download_base = tmp_path / "downloaded-ads"
        final_dir = download_base / "ad_12345_Test Advertisement Title"
        staging_dir = download_base / ".tmp-ad_12345"
        extractor.download_dir = download_base
        staging_dir.mkdir(parents = True)

        with (
            patch("kleinanzeigen_bot.extract.dicts.save_dict", autospec = True),
            patch.object(extractor, "_extract_ad_page_info_with_directory_handling", new_callable = AsyncMock) as mock_extract_with_dir,
        ):
            mock_extract_with_dir.return_value = (
                _create_test_ad_partial(active = False),
                staging_dir,
                final_dir,
                "ad_12345",
            )

            await extractor.download_ad(12345, active = False)

            await_args = mock_extract_with_dir.await_args
            assert await_args is not None
            assert await_args.args == (download_base, 12345)
            assert await_args.kwargs["active_override"] is False

    @pytest.mark.asyncio
    async def test_download_ad_writes_schema_compliant_yaml(self, extractor:extract_module.AdExtractor, tmp_path:Path) -> None:
        """Test that downloaded ad YAML validates against ad.schema.json."""
        download_base = tmp_path / "downloaded-ads"
        final_dir = download_base / "ad_12345_Test Advertisement Title"
        staging_dir = download_base / ".tmp-ad_12345"
        yaml_path = final_dir / "ad_12345.yaml"
        extractor.download_dir = download_base
        staging_dir.mkdir(parents = True)

        with patch.object(extractor, "_extract_ad_page_info_with_directory_handling", new_callable = AsyncMock) as mock_extract_with_dir:
            mock_extract_with_dir.return_value = (
                _create_test_ad_partial(created_on = "2026-03-08T00:00:00+01:00", updated_on = "2026-03-09T01:02:03+01:00"),
                staging_dir,
                final_dir,
                "ad_12345",
            )

            await extractor.download_ad(12345)

        loaded_ad = YAML(typ = "safe").load(await asyncio.to_thread(_read_text_file, yaml_path))
        schema = json.loads(await asyncio.to_thread(_read_text_file, SCHEMA_PATH))

        Draft202012Validator(schema).validate(loaded_ad)
        assert isinstance(loaded_ad["created_on"], str)
        assert isinstance(loaded_ad["updated_on"], str)

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_download_images_no_images(self, extractor:extract_module.AdExtractor) -> None:
        """Test image download when no images are found."""
        with (
            patch.object(extractor, "web_probe", new_callable = AsyncMock, return_value = None),
            patch.object(extractor, "web_find_all", new_callable = AsyncMock, return_value = []),
        ):
            image_paths = await extractor._download_images_from_ad_page("/some/dir", "ad_12345")
            assert len(image_paths) == 0

    @pytest.mark.asyncio
    async def test_download_images_uses_island_urls_after_missing_dom_gallery(self, extractor:extract_module.AdExtractor) -> None:
        """Download valid island image URLs and skip malformed entries independently."""
        island_props = {
            "imageDetails": [
                0,
                {
                    "imageList": [
                        0,
                        [
                            [0, {"xxLargeUrl": [0, "https://images.example/one.jpg"]}],
                            [0, {"xLargeUrl": [0, "https://images.example/two.jpg"]}],
                            [0, {"largeUrl": [0, None]}],
                        ],
                    ],
                },
            ],
        }

        with (
            patch.object(extractor, "web_probe", new_callable = AsyncMock, return_value = None),
            patch.object(extractor, "web_find_all", new_callable = AsyncMock, return_value = []),
            patch.object(
                extract_module.AdExtractor,
                "_download_and_save_image_sync",
                side_effect = ["/some/dir/ad_12345__img1.jpg", None],
            ) as download_image,
        ):
            image_paths = await extractor._download_images_from_ad_page("/some/dir", "ad_12345", island_props = island_props)

        assert image_paths == ["ad_12345__img1.jpg"]
        assert download_image.call_args_list[0].args[0] == "https://images.example/one.jpg"
        assert download_image.call_args_list[1].args[0] == "https://images.example/two.jpg"

    @pytest.mark.asyncio
    async def test_download_images_uses_island_urls_when_legacy_gallery_is_empty(self, extractor:extract_module.AdExtractor) -> None:
        """Fall back when a legacy gallery container exists but contains no images."""
        island_props = {"imageDetails": [0, {"imageList": [0, [[0, {"xxLargeUrl": [0, "https://images.example/one.jpg"]}]]]}]}

        with (
            patch.object(extractor, "web_probe", new_callable = AsyncMock, return_value = MagicMock()),
            patch.object(extractor, "web_find_all", new_callable = AsyncMock, return_value = []),
            patch.object(extract_module.AdExtractor, "_download_and_save_image_sync", return_value = "/some/dir/ad_12345__img1.jpg"),
        ):
            image_paths = await extractor._download_images_from_ad_page("/some/dir", "ad_12345", island_props = island_props)

        assert image_paths == ["ad_12345__img1.jpg"]

    def test_extract_island_image_urls_skips_unusable_values(self, extractor:extract_module.AdExtractor) -> None:
        """Ignore malformed image structures and URLs from embedded Astro data."""
        assert extractor._extract_island_image_urls({"imageDetails": [0, []]}) == []
        assert extractor._extract_island_image_urls({"imageDetails": [0, {"imageList": [0, {}]}]}) == []
        malformed_entries = {
            "imageDetails": [
                0,
                {"imageList": [0, [[0, "invalid"], [0, {"largeUrl": [0, 42]}]]]},
            ],
        }
        assert extractor._extract_island_image_urls(malformed_entries) == []

    @pytest.mark.asyncio
    async def test_download_images_from_island_handles_missing_urls_and_extraction_errors(self, extractor:extract_module.AdExtractor) -> None:
        """Treat unusable Astro image data as a non-fatal fallback failure."""
        empty_props = {"imageDetails": [0, {"imageList": [0, []]}]}
        assert await extractor._download_images_from_island("/some/dir", "ad_12345", empty_props) == []

        with patch.object(extractor, "_extract_island_image_urls", side_effect = RuntimeError("bad data")):
            assert await extractor._download_images_from_island("/some/dir", "ad_12345", empty_props) == []

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_download_images_with_none_url(self, extractor:extract_module.AdExtractor) -> None:
        """Test image download when some images have None as src attribute."""
        image_box_mock = MagicMock()

        # Create image elements - one with valid src, one with None src
        img_with_url = MagicMock()
        img_with_url.attrs = {"src": "http://example.com/valid_image.jpg"}

        img_without_url = MagicMock()
        img_without_url.attrs = {"src": None}

        with (
            patch.object(extractor, "web_probe", new_callable = AsyncMock, return_value = image_box_mock),
            patch.object(extractor, "web_find_all", new_callable = AsyncMock, return_value = [img_with_url, img_without_url]),
            patch.object(extract_module.AdExtractor, "_download_and_save_image_sync", return_value = "/some/dir/ad_12345__img1.jpg"),
        ):
            image_paths = await extractor._download_images_from_ad_page("/some/dir", "ad_12345")

            # Should only download the one valid image (skip the None)
            assert len(image_paths) == 1
            assert image_paths[0] == "ad_12345__img1.jpg"

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_ad_page_info_with_directory_handling_final_dir_exists(self, extractor:extract_module.AdExtractor, tmp_path:Path) -> None:
        """Test directory handling when final_dir already exists - extraction should stage."""
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()

        # Create the final directory that should be deleted
        final_dir = base_dir / "ad_12345_Test Title"
        final_dir.mkdir()
        old_file = final_dir / "old_file.txt"
        old_file.write_text("old content")

        # Mock the page
        page_mock = MagicMock()
        page_mock.url = "https://www.kleinanzeigen.de/s-anzeige/test/12345"
        extractor.page = page_mock

        with (
            patch.object(
                extractor,
                "web_text",
                new_callable = AsyncMock,
                side_effect = [
                    "Test Title",  # Title extraction
                    "Description text",  # Description
                    "03.02.2025",  # Creation date
                ],
            ),
            patch.object(extractor, "web_probe", new_callable = AsyncMock, return_value = None),
            patch.object(
                extractor,
                "web_execute",
                new_callable = AsyncMock,
                return_value = {"universalAnalyticsOpts": {"dimensions": {"l3_category_id": "", "ad_attributes": ""}}},
            ),
            patch.object(extractor, "_extract_category_from_ad_page", new_callable = AsyncMock, return_value = "160"),
            patch.object(extractor, "_extract_special_attributes_from_ad_page", new_callable = AsyncMock, return_value = {}),
            patch.object(extractor, "_extract_pricing_info_from_ad_page", new_callable = AsyncMock, return_value = (None, "NOT_APPLICABLE")),
            patch.object(extractor, "_extract_shipping_info_from_ad_page", new_callable = AsyncMock, return_value = ("NOT_APPLICABLE", None, None)),
            patch.object(extractor, "_extract_sell_directly_from_ad_page", new_callable = AsyncMock, return_value = False),
            patch.object(extractor, "_download_images_from_ad_page", new_callable = AsyncMock, return_value = []),
            patch.object(
                extractor,
                "_extract_contact_from_ad_page",
                new_callable = AsyncMock,
                return_value = ContactPartial(
                    name = "Test",
                    zipcode = "12345",
                    location = "Berlin",
                ),
            ),
        ):
            ad_cfg, staging_dir, final_dir_result, _ad_file_stem = await extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)

            assert final_dir_result == final_dir
            assert final_dir_result.exists()
            assert old_file.exists()
            assert staging_dir.exists()
            assert ad_cfg.title == "Test Title"

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_ad_page_info_with_directory_handling_rename_enabled(self, extractor:extract_module.AdExtractor, tmp_path:Path) -> None:
        """Test directory handling when temp_dir exists and rename_existing_folders is True."""
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()

        # Create the temp directory (without title)
        temp_dir = base_dir / "ad_12345"
        temp_dir.mkdir()
        existing_file = temp_dir / "existing_image.jpg"
        existing_file.write_text("existing image data")

        # Enable rename_existing_folders in config
        extractor.config.download.rename_existing_folders = True

        # Mock the page
        page_mock = MagicMock()
        page_mock.url = "https://www.kleinanzeigen.de/s-anzeige/test/12345"
        extractor.page = page_mock

        with (
            patch.object(
                extractor,
                "web_text",
                new_callable = AsyncMock,
                side_effect = [
                    "Test Title",  # Title extraction
                    "Description text",  # Description
                    "03.02.2025",  # Creation date
                ],
            ),
            patch.object(extractor, "web_probe", new_callable = AsyncMock, return_value = None),
            patch.object(
                extractor,
                "web_execute",
                new_callable = AsyncMock,
                return_value = {"universalAnalyticsOpts": {"dimensions": {"l3_category_id": "", "ad_attributes": ""}}},
            ),
            patch.object(extractor, "_extract_category_from_ad_page", new_callable = AsyncMock, return_value = "160"),
            patch.object(extractor, "_extract_special_attributes_from_ad_page", new_callable = AsyncMock, return_value = {}),
            patch.object(extractor, "_extract_pricing_info_from_ad_page", new_callable = AsyncMock, return_value = (None, "NOT_APPLICABLE")),
            patch.object(extractor, "_extract_shipping_info_from_ad_page", new_callable = AsyncMock, return_value = ("NOT_APPLICABLE", None, None)),
            patch.object(extractor, "_extract_sell_directly_from_ad_page", new_callable = AsyncMock, return_value = False),
            patch.object(extractor, "_download_images_from_ad_page", new_callable = AsyncMock, return_value = []),
            patch.object(
                extractor,
                "_extract_contact_from_ad_page",
                new_callable = AsyncMock,
                return_value = ContactPartial(
                    name = "Test",
                    zipcode = "12345",
                    location = "Berlin",
                ),
            ),
        ):
            ad_cfg, staging_dir, result_dir, _ad_file_stem = await extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)

            # Verify the directory was renamed from temp_dir to final_dir
            final_dir = base_dir / "ad_12345_Test Title"
            assert result_dir == final_dir
            assert result_dir.exists()
            assert not temp_dir.exists()  # Old temp dir should be gone
            assert (result_dir / "existing_image.jpg").exists()  # File should be preserved
            assert staging_dir.exists()
            assert ad_cfg.title == "Test Title"

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_ad_page_info_with_directory_handling_use_existing(self, extractor:extract_module.AdExtractor, tmp_path:Path) -> None:
        """Test directory handling when temp_dir exists and rename_existing_folders is False (default)."""
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()

        # Create the temp directory (without title)
        temp_dir = base_dir / "ad_12345"
        temp_dir.mkdir()
        existing_file = temp_dir / "existing_image.jpg"
        existing_file.write_text("existing image data")

        # Ensure rename_existing_folders is False (default)
        extractor.config.download.rename_existing_folders = False

        # Mock the page
        page_mock = MagicMock()
        page_mock.url = "https://www.kleinanzeigen.de/s-anzeige/test/12345"
        extractor.page = page_mock

        with (
            patch.object(
                extractor,
                "web_text",
                new_callable = AsyncMock,
                side_effect = [
                    "Test Title",  # Title extraction
                    "Description text",  # Description
                    "03.02.2025",  # Creation date
                ],
            ),
            patch.object(extractor, "web_probe", new_callable = AsyncMock, return_value = None),
            patch.object(
                extractor,
                "web_execute",
                new_callable = AsyncMock,
                return_value = {"universalAnalyticsOpts": {"dimensions": {"l3_category_id": "", "ad_attributes": ""}}},
            ),
            patch.object(extractor, "_extract_category_from_ad_page", new_callable = AsyncMock, return_value = "160"),
            patch.object(extractor, "_extract_special_attributes_from_ad_page", new_callable = AsyncMock, return_value = {}),
            patch.object(extractor, "_extract_pricing_info_from_ad_page", new_callable = AsyncMock, return_value = (None, "NOT_APPLICABLE")),
            patch.object(extractor, "_extract_shipping_info_from_ad_page", new_callable = AsyncMock, return_value = ("NOT_APPLICABLE", None, None)),
            patch.object(extractor, "_extract_sell_directly_from_ad_page", new_callable = AsyncMock, return_value = False),
            patch.object(extractor, "_download_images_from_ad_page", new_callable = AsyncMock, return_value = []),
            patch.object(
                extractor,
                "_extract_contact_from_ad_page",
                new_callable = AsyncMock,
                return_value = ContactPartial(
                    name = "Test",
                    zipcode = "12345",
                    location = "Berlin",
                ),
            ),
        ):
            ad_cfg, staging_dir, result_dir, _ad_file_stem = await extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)

            # Verify the existing temp_dir was used (not renamed)
            assert result_dir == temp_dir
            assert result_dir.exists()
            assert (result_dir / "existing_image.jpg").exists()  # File should be preserved
            assert staging_dir.exists()
            assert ad_cfg.title == "Test Title"

    @pytest.mark.asyncio
    async def test_download_ad_with_umlauts_in_title(self, extractor:extract_module.AdExtractor, tmp_path:Path) -> None:
        """Test cross-platform Unicode handling for ad titles with umlauts (issue #728).

        Verifies that:
        1. Directories are created with NFC-normalized names (via sanitize_folder_name)
        2. Files can be saved to those directories (via save_dict's NFC normalization)
        3. No FileNotFoundError occurs due to NFC/NFD mismatch on Linux/Windows
        """
        # Title with German umlauts (ä) - common in real ads
        title_with_umlauts = "KitchenAid Zuhälter - nie benutzt"

        # Mock the page
        page_mock = MagicMock()
        page_mock.url = "https://www.kleinanzeigen.de/s-anzeige/test/12345"
        extractor.page = page_mock

        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()

        with (
            patch.object(
                extractor,
                "web_text",
                new_callable = AsyncMock,
                side_effect = [
                    title_with_umlauts,  # Title extraction
                    "Description text",  # Description
                    "03.02.2025",  # Creation date
                ],
            ),
            patch.object(extractor, "web_probe", new_callable = AsyncMock, return_value = None),
            patch.object(
                extractor,
                "web_execute",
                new_callable = AsyncMock,
                return_value = {"universalAnalyticsOpts": {"dimensions": {"l3_category_id": "", "ad_attributes": ""}}},
            ),
            patch.object(extractor, "_extract_category_from_ad_page", new_callable = AsyncMock, return_value = "160"),
            patch.object(extractor, "_extract_special_attributes_from_ad_page", new_callable = AsyncMock, return_value = {}),
            patch.object(extractor, "_extract_pricing_info_from_ad_page", new_callable = AsyncMock, return_value = (None, "NOT_APPLICABLE")),
            patch.object(extractor, "_extract_shipping_info_from_ad_page", new_callable = AsyncMock, return_value = ("NOT_APPLICABLE", None, None)),
            patch.object(extractor, "_extract_sell_directly_from_ad_page", new_callable = AsyncMock, return_value = False),
            patch.object(extractor, "_download_images_from_ad_page", new_callable = AsyncMock, return_value = []),
            patch.object(
                extractor,
                "_extract_contact_from_ad_page",
                new_callable = AsyncMock,
                return_value = ContactPartial(
                    name = "Test",
                    zipcode = "12345",
                    location = "Berlin",
                ),
            ),
        ):
            ad_cfg, staging_dir, _result_dir, _ad_file_stem = await extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)

            # Verify directory was created with NFC-normalized name
            assert staging_dir.exists()
            assert ad_cfg.title == title_with_umlauts

            # Test saving YAML file to the Unicode directory path
            # Before fix: Failed on Linux/Windows due to NFC/NFD mismatch
            # After fix: Both directory and file use NFC normalization
            ad_file_path = Path(staging_dir) / "ad_12345.yaml"

            from kleinanzeigen_bot.utils import dicts  # noqa: PLC0415

            header_string = (
                "# yaml-language-server: $schema=https://raw.githubusercontent.com/Second-Hand-Friends/kleinanzeigen-bot/refs/heads/main/schemas/ad.schema.json"
            )

            # save_dict normalizes path to NFC, matching the NFC directory name
            dicts.save_dict(str(ad_file_path), ad_cfg.model_dump(), header = header_string)

            # Verify file was created successfully (no FileNotFoundError)
            assert ad_file_path.exists()
            assert ad_file_path.is_file()

    @pytest.mark.asyncio
    async def test_download_ad_uses_custom_folder_and_file_templates(self, extractor:extract_module.AdExtractor, tmp_path:Path) -> None:
        download_base = tmp_path / "downloaded-ads"
        final_dir = download_base / "listing_12345_Test Advertisement Title"
        ad_file_stem = "listing_12345_Test Advertisement Title"
        staging_dir = download_base / f".tmp-{ad_file_stem}"
        yaml_path = staging_dir / f"{ad_file_stem}.yaml"
        extractor.download_dir = download_base
        extractor.config.download.folder_name_template = "listing_{id}_{title}"
        extractor.config.download.ad_file_name_template = "listing_{id}_{title}"
        staging_dir.mkdir(parents = True)

        with (
            patch("kleinanzeigen_bot.extract.dicts.save_dict", autospec = True) as mock_save_dict,
            patch.object(extractor, "_extract_ad_page_info_with_directory_handling", new_callable = AsyncMock) as mock_extract_with_dir,
        ):
            mock_extract_with_dir.return_value = (
                _create_test_ad_partial(),
                staging_dir,
                final_dir,
                ad_file_stem,
            )

            await extractor.download_ad(12345)

            mock_extract_with_dir.assert_called_once()
            mock_save_dict.assert_called_once()
            assert Path(mock_save_dict.call_args[0][0]) == yaml_path

    @pytest.mark.asyncio
    async def test_download_ad_replaces_final_dir_after_staging_success(self, extractor:extract_module.AdExtractor, tmp_path:Path) -> None:
        download_base = tmp_path / "downloaded-ads"
        final_dir = download_base / "ad_12345_Test Advertisement Title"
        staging_dir = download_base / ".tmp-ad_12345"
        backup_dir = download_base / ".bak-ad_12345"
        old_file = final_dir / "old_file.txt"
        final_yaml = final_dir / "ad_12345.yaml"

        extractor.download_dir = download_base
        final_dir.mkdir(parents = True)
        old_file.write_text("old content")
        staging_dir.mkdir(parents = True)
        original_rename = Path.rename

        with (
            patch.object(extractor, "_extract_ad_page_info_with_directory_handling", new_callable = AsyncMock) as mock_extract_with_dir,
            patch.object(Path, "rename", autospec = True, side_effect = original_rename) as mock_rename,
        ):
            mock_extract_with_dir.return_value = (
                _create_test_ad_partial(),
                staging_dir,
                final_dir,
                "ad_12345",
            )

            await extractor.download_ad(12345)

        assert final_dir.exists()
        assert final_yaml.exists()
        assert not old_file.exists()
        assert not backup_dir.exists()
        assert not staging_dir.exists()
        assert mock_rename.call_args_list == [
            call(final_dir, backup_dir),
            call(staging_dir, final_dir),
        ]

    @pytest.mark.parametrize("error_type", [OSError, TimeoutError])
    @pytest.mark.asyncio
    async def test_download_ad_preserves_final_dir_when_yaml_write_fails(
        self,
        extractor:extract_module.AdExtractor,
        tmp_path:Path,
        error_type:type[OSError],
    ) -> None:
        download_base = tmp_path / "downloaded-ads"
        final_dir = download_base / "ad_12345_Test Advertisement Title"
        staging_dir = download_base / ".tmp-ad_12345"
        backup_dir = download_base / ".bak-ad_12345"
        old_file = final_dir / "old_file.txt"

        extractor.download_dir = download_base
        final_dir.mkdir(parents = True)
        old_file.write_text("old content")
        staging_dir.mkdir(parents = True)

        with (
            patch.object(extractor, "_extract_ad_page_info_with_directory_handling", new_callable = AsyncMock) as mock_extract_with_dir,
            patch("kleinanzeigen_bot.extract.dicts.save_dict", autospec = True, side_effect = error_type("write failed")),
            patch.object(Path, "rename", autospec = True) as mock_rename,
        ):
            mock_extract_with_dir.return_value = (
                _create_test_ad_partial(),
                staging_dir,
                final_dir,
                "ad_12345",
            )

            with pytest.raises(error_type, match = "write failed"):
                await extractor.download_ad(12345)

        assert final_dir.exists()
        assert old_file.read_text() == "old content"
        assert not backup_dir.exists()
        assert not staging_dir.exists()
        mock_rename.assert_not_called()

    @pytest.mark.asyncio
    async def test_download_ad_cleans_staging_when_yaml_write_fails_without_existing_final_dir(
        self,
        extractor:extract_module.AdExtractor,
        tmp_path:Path,
    ) -> None:
        download_base = tmp_path / "downloaded-ads"
        final_dir = download_base / "ad_12345_Test Advertisement Title"
        staging_dir = download_base / ".tmp-ad_12345"
        backup_dir = download_base / ".bak-ad_12345"

        extractor.download_dir = download_base
        staging_dir.mkdir(parents = True)

        with (
            patch.object(extractor, "_extract_ad_page_info_with_directory_handling", new_callable = AsyncMock) as mock_extract_with_dir,
            patch("kleinanzeigen_bot.extract.dicts.save_dict", autospec = True, side_effect = OSError("write failed")),
            patch.object(Path, "rename", autospec = True) as mock_rename,
        ):
            mock_extract_with_dir.return_value = (
                _create_test_ad_partial(),
                staging_dir,
                final_dir,
                "ad_12345",
            )

            with pytest.raises(OSError, match = "write failed"):
                await extractor.download_ad(12345)

        assert not final_dir.exists()
        assert not backup_dir.exists()
        assert not staging_dir.exists()
        mock_rename.assert_not_called()

    @pytest.mark.asyncio
    async def test_download_ad_skips_staging_cleanup_when_staging_dir_is_missing(
        self,
        extractor:extract_module.AdExtractor,
        tmp_path:Path,
    ) -> None:
        download_base = tmp_path / "downloaded-ads"
        final_dir = download_base / "ad_12345_Test Advertisement Title"
        staging_dir = download_base / ".tmp-ad_12345"

        extractor.download_dir = download_base

        with (
            patch.object(extractor, "_extract_ad_page_info_with_directory_handling", new_callable = AsyncMock) as mock_extract_with_dir,
            patch("kleinanzeigen_bot.extract.dicts.save_dict", autospec = True, side_effect = OSError("write failed")),
            patch("kleinanzeigen_bot.extract.shutil.rmtree", autospec = True) as mock_rmtree,
        ):
            mock_extract_with_dir.return_value = (
                _create_test_ad_partial(),
                staging_dir,
                final_dir,
                "ad_12345",
            )

            with pytest.raises(OSError, match = "write failed"):
                await extractor.download_ad(12345)

        mock_rmtree.assert_not_called()

    @pytest.mark.parametrize(
        ("cleanup_target", "expected_warning"),
        [
            pytest.param("staging", "Could not remove staging directory", id = "staging"),
            pytest.param("backup", "Could not remove backup directory", id = "backup"),
        ],
    )
    @pytest.mark.asyncio
    async def test_download_ad_logs_warning_when_cleanup_fails(
        self,
        extractor:extract_module.AdExtractor,
        tmp_path:Path,
        caplog:pytest.LogCaptureFixture,
        cleanup_target:str,
        expected_warning:str,
    ) -> None:
        download_base = tmp_path / "downloaded-ads"
        final_dir = download_base / "ad_12345_Test Advertisement Title"
        staging_dir = download_base / ".tmp-ad_12345"
        backup_dir = download_base / ".bak-ad_12345"
        final_yaml = final_dir / "ad_12345.yaml"

        extractor.download_dir = download_base
        final_dir.mkdir(parents = True)
        staging_dir.mkdir(parents = True)

        def rmtree_side_effect(path:str | Path, *_args:object, **_kwargs:object) -> None:
            normalized_path = Path(path)
            if cleanup_target == "backup" and normalized_path == backup_dir:
                raise PermissionError("busy")
            if cleanup_target == "staging" and normalized_path == staging_dir:
                raise PermissionError("busy")
            # Any other cleanup target would be unexpected for this scenario.
            raise AssertionError(f"Unexpected rmtree path: {path}")

        if cleanup_target == "staging":
            with (
                patch.object(extractor, "_extract_ad_page_info_with_directory_handling", new_callable = AsyncMock) as mock_extract_with_dir,
                patch("kleinanzeigen_bot.extract.dicts.save_dict", autospec = True, side_effect = OSError("write failed")),
                patch("kleinanzeigen_bot.extract.shutil.rmtree", autospec = True, side_effect = rmtree_side_effect),
                patch("kleinanzeigen_bot.extract.time.sleep", return_value = None),
                caplog.at_level("WARNING"),
            ):
                mock_extract_with_dir.return_value = (
                    _create_test_ad_partial(),
                    staging_dir,
                    final_dir,
                    "ad_12345",
                )
                with pytest.raises(OSError, match = "write failed"):
                    await extractor.download_ad(12345)
        else:
            with (
                patch.object(extractor, "_extract_ad_page_info_with_directory_handling", new_callable = AsyncMock) as mock_extract_with_dir,
                patch("kleinanzeigen_bot.extract.shutil.rmtree", autospec = True, side_effect = rmtree_side_effect),
                patch("kleinanzeigen_bot.extract.time.sleep", return_value = None),
                caplog.at_level("WARNING"),
            ):
                mock_extract_with_dir.return_value = (
                    _create_test_ad_partial(),
                    staging_dir,
                    final_dir,
                    "ad_12345",
                )
                await extractor.download_ad(12345)

        if cleanup_target == "backup":
            assert final_dir.exists()
            assert final_yaml.exists()
            assert backup_dir.exists()
            assert not staging_dir.exists()
        else:
            assert staging_dir.exists()

        assert any(expected_warning in message for message in caplog.messages)

    @pytest.mark.asyncio
    async def test_download_ad_restores_final_dir_when_swap_rename_fails(self, extractor:extract_module.AdExtractor, tmp_path:Path) -> None:
        download_base = tmp_path / "downloaded-ads"
        final_dir = download_base / "ad_12345_Test Advertisement Title"
        staging_dir = download_base / ".tmp-ad_12345"
        backup_dir = download_base / ".bak-ad_12345"
        old_file = final_dir / "old_file.txt"

        extractor.download_dir = download_base
        final_dir.mkdir(parents = True)
        old_file.write_text("old content")
        staging_dir.mkdir(parents = True)

        original_rename = Path.rename
        rename_calls:list[tuple[Path, Path]] = []

        def rename_side_effect(path_obj:Path, target:Path) -> Path:
            rename_calls.append((path_obj, target))
            if path_obj == staging_dir and target == final_dir:
                raise OSError("rename failed")
            return original_rename(path_obj, target)

        with (
            patch.object(extractor, "_extract_ad_page_info_with_directory_handling", new_callable = AsyncMock) as mock_extract_with_dir,
            patch("kleinanzeigen_bot.extract.dicts.save_dict", autospec = True),
            patch.object(Path, "rename", autospec = True, side_effect = rename_side_effect),
        ):
            mock_extract_with_dir.return_value = (
                _create_test_ad_partial(),
                staging_dir,
                final_dir,
                "ad_12345",
            )

            with pytest.raises(OSError, match = "rename failed"):
                await extractor.download_ad(12345)

        assert final_dir.exists()
        assert old_file.exists()
        assert not staging_dir.exists()
        assert not backup_dir.exists()
        assert rename_calls == [
            (final_dir, backup_dir),
            (staging_dir, final_dir),
            (backup_dir, final_dir),
        ]

    @pytest.mark.asyncio
    async def test_download_ad_fails_when_backup_dir_already_exists(self, extractor:extract_module.AdExtractor, tmp_path:Path) -> None:
        download_base = tmp_path / "downloaded-ads"
        final_dir = download_base / "ad_12345_Test Advertisement Title"
        staging_dir = download_base / ".tmp-ad_12345"
        backup_dir = download_base / ".bak-ad_12345"
        old_file = final_dir / "old_file.txt"

        extractor.download_dir = download_base
        final_dir.mkdir(parents = True)
        old_file.write_text("old content")
        staging_dir.mkdir(parents = True)
        backup_dir.mkdir(parents = True)

        with patch.object(extractor, "_extract_ad_page_info_with_directory_handling", new_callable = AsyncMock) as mock_extract_with_dir:
            mock_extract_with_dir.return_value = (
                _create_test_ad_partial(),
                staging_dir,
                final_dir,
                "ad_12345",
            )

            with pytest.raises(FileExistsError):
                await extractor.download_ad(12345)

        assert final_dir.exists()
        assert old_file.exists()
        assert backup_dir.exists()
        assert not staging_dir.exists()

    @pytest.mark.asyncio
    async def test_download_ad_does_not_restore_preexisting_backup_when_final_dir_missing(
        self,
        extractor:extract_module.AdExtractor,
        tmp_path:Path,
    ) -> None:
        download_base = tmp_path / "downloaded-ads"
        final_dir = download_base / "ad_12345_Test Advertisement Title"
        staging_dir = download_base / ".tmp-ad_12345"
        backup_dir = download_base / ".bak-ad_12345"
        backup_file = backup_dir / "old_file.txt"

        extractor.download_dir = download_base
        staging_dir.mkdir(parents = True)
        backup_dir.mkdir(parents = True)
        backup_file.write_text("old content")

        with patch.object(extractor, "_extract_ad_page_info_with_directory_handling", new_callable = AsyncMock) as mock_extract_with_dir:
            mock_extract_with_dir.return_value = (
                _create_test_ad_partial(),
                staging_dir,
                final_dir,
                "ad_12345",
            )

            with pytest.raises(FileExistsError):
                await extractor.download_ad(12345)

        assert not final_dir.exists()
        assert backup_dir.exists()
        assert backup_file.exists()
        assert not staging_dir.exists()

    @pytest.mark.asyncio
    async def test_download_ad_logs_restore_error_when_backup_restore_fails(
        self,
        extractor:extract_module.AdExtractor,
        tmp_path:Path,
        caplog:pytest.LogCaptureFixture,
    ) -> None:
        download_base = tmp_path / "downloaded-ads"
        final_dir = download_base / "ad_12345_Test Advertisement Title"
        staging_dir = download_base / ".tmp-ad_12345"
        backup_dir = download_base / ".bak-ad_12345"
        old_file = final_dir / "old_file.txt"

        extractor.download_dir = download_base
        final_dir.mkdir(parents = True)
        old_file.write_text("old content")
        staging_dir.mkdir(parents = True)

        original_rename = Path.rename

        def rename_side_effect(path_obj:Path, target:Path) -> Path:
            if path_obj == staging_dir and target == final_dir:
                raise OSError("staging rename failed")
            if path_obj == backup_dir and target == final_dir:
                raise OSError("backup restore failed")
            return original_rename(path_obj, target)

        with (
            patch.object(extractor, "_extract_ad_page_info_with_directory_handling", new_callable = AsyncMock) as mock_extract_with_dir,
            patch("kleinanzeigen_bot.extract.dicts.save_dict", autospec = True),
            patch.object(Path, "rename", autospec = True, side_effect = rename_side_effect),
        ):
            mock_extract_with_dir.return_value = (
                _create_test_ad_partial(),
                staging_dir,
                final_dir,
                "ad_12345",
            )

            with caplog.at_level("ERROR"), pytest.raises(OSError, match = "staging rename failed"):
                await extractor.download_ad(12345)

        assert not final_dir.exists()
        assert backup_dir.exists()
        assert not staging_dir.exists()
        assert any("Failed to restore backup directory" in message for message in caplog.messages)

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_ad_page_info_with_directory_handling_cleans_staging_on_failure(
        self,
        extractor:extract_module.AdExtractor,
        tmp_path:Path,
    ) -> None:
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()
        expected_staging_dir = base_dir / ".tmp-ad_12345"

        with (
            patch.object(extractor, "_extract_title_from_ad_page", new_callable = AsyncMock, return_value = "Test Title"),
            patch.object(extractor, "_extract_ad_page_info", new_callable = AsyncMock, side_effect = RuntimeError("extract failed")),
            pytest.raises(RuntimeError, match = "extract failed"),
        ):
            await extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)

        assert not expected_staging_dir.exists()

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_ad_page_info_with_directory_handling_removes_stale_staging_dir(
        self,
        extractor:extract_module.AdExtractor,
        tmp_path:Path,
    ) -> None:
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()
        stale_staging_dir = base_dir / ".tmp-ad_12345"
        stale_staging_dir.mkdir()
        stale_file = stale_staging_dir / "stale.txt"
        stale_file.write_text("stale")

        ad_cfg = _create_test_ad_partial(title = "Test Title")

        with (
            patch.object(extractor, "_extract_title_from_ad_page", new_callable = AsyncMock, return_value = "Test Title"),
            patch.object(extractor, "_extract_ad_page_info", new_callable = AsyncMock, return_value = ad_cfg),
        ):
            _cfg, staging_dir, _final_dir, _ad_file_stem = await extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)

        assert staging_dir.exists()
        assert not stale_file.exists()

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_ad_page_info_with_directory_handling_continues_when_stale_cleanup_raises_but_dir_is_gone(
        self,
        extractor:extract_module.AdExtractor,
        tmp_path:Path,
    ) -> None:
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()
        stale_staging_dir = base_dir / ".tmp-ad_12345"
        stale_staging_dir.mkdir()

        ad_cfg = _create_test_ad_partial(title = "Test Title")

        original_rmtree = shutil.rmtree

        def rmtree_side_effect(path:str, *_args:object, **_kwargs:object) -> None:
            original_rmtree(path)
            raise OSError("cleanup race")

        with (
            patch.object(extractor, "_extract_title_from_ad_page", new_callable = AsyncMock, return_value = "Test Title"),
            patch("kleinanzeigen_bot.extract.shutil.rmtree", autospec = True, side_effect = rmtree_side_effect),
            patch.object(extractor, "_extract_ad_page_info", new_callable = AsyncMock, return_value = ad_cfg),
        ):
            _cfg, staging_dir, _final_dir, _ad_file_stem = await extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)

        assert staging_dir.exists()

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_ad_page_info_with_directory_handling_skips_legacy_rename_when_final_dir_exists(
        self,
        extractor:extract_module.AdExtractor,
        tmp_path:Path,
    ) -> None:
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()
        legacy_dir = base_dir / "ad_12345"
        final_dir = base_dir / "ad_12345_Test Title"
        legacy_dir.mkdir()
        final_dir.mkdir()

        ad_cfg = _create_test_ad_partial(title = "Test Title")

        extractor.config.download.rename_existing_folders = True

        with (
            patch.object(extractor, "_extract_title_from_ad_page", new_callable = AsyncMock, return_value = "Test Title"),
            patch.object(extractor, "_extract_ad_page_info", new_callable = AsyncMock, return_value = ad_cfg),
        ):
            _cfg, staging_dir, result_dir, _ad_file_stem = await extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)

        assert result_dir == final_dir
        assert legacy_dir.exists()
        assert final_dir.exists()
        assert staging_dir.exists()

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_ad_page_info_with_directory_handling_aborts_when_stale_staging_cleanup_fails(
        self,
        extractor:extract_module.AdExtractor,
        tmp_path:Path,
    ) -> None:
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()
        stale_staging_dir = base_dir / ".tmp-ad_12345"
        stale_staging_dir.mkdir()

        with (
            patch.object(extractor, "_extract_title_from_ad_page", new_callable = AsyncMock, return_value = "Test Title"),
            patch("kleinanzeigen_bot.extract.shutil.rmtree", autospec = True, side_effect = PermissionError("busy")),
            patch("kleinanzeigen_bot.extract.time.sleep", return_value = None),
            patch.object(extractor, "_extract_ad_page_info", new_callable = AsyncMock) as mock_extract,
            pytest.raises(OSError, match = "Could not remove stale staging directory"),
        ):
            await extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)

        mock_extract.assert_not_called()
        assert stale_staging_dir.exists()

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_ad_page_info_with_directory_handling_retries_stale_staging_cleanup(
        self,
        extractor:extract_module.AdExtractor,
        tmp_path:Path,
    ) -> None:
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()
        stale_staging_dir = base_dir / ".tmp-ad_12345"
        stale_staging_dir.mkdir()
        stale_marker = stale_staging_dir / "stale.txt"
        stale_marker.write_text("stale")
        original_rmtree = shutil.rmtree
        calls:int = 0

        def rmtree_side_effect(path:str | Path, *_args:object, **_kwargs:object) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise PermissionError("busy")
            original_rmtree(path)

        with (
            patch.object(extractor, "_extract_title_from_ad_page", new_callable = AsyncMock, return_value = "Test Title"),
            patch.object(
                extractor,
                "_extract_ad_page_info",
                new_callable = AsyncMock,
                return_value = _create_test_ad_partial(title = "Test Title"),
            ) as mock_extract,
            patch("kleinanzeigen_bot.extract.shutil.rmtree", autospec = True, side_effect = rmtree_side_effect),
            patch("kleinanzeigen_bot.extract.time.sleep", return_value = None),
        ):
            ad_cfg, staging_dir, final_dir, ad_file_stem = await extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)

        assert calls == 2
        mock_extract.assert_awaited_once()
        assert ad_cfg.title == "Test Title"
        assert staging_dir.exists()
        assert final_dir == base_dir / "ad_12345_Test Title"
        assert ad_file_stem == "ad_12345"
        assert not stale_marker.exists()

    def test_remove_tree_with_retries_returns_when_path_disappears_after_failure(self, tmp_path:Path) -> None:
        path = tmp_path / "staging"
        path.mkdir()
        original_rmtree = shutil.rmtree
        calls:int = 0

        def rmtree_side_effect(target:str | Path, *_args:object, **_kwargs:object) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                original_rmtree(target)
                raise PermissionError("busy")
            raise AssertionError("rmtree should not be retried once the path disappears")

        with (
            patch("kleinanzeigen_bot.extract.shutil.rmtree", autospec = True, side_effect = rmtree_side_effect),
            patch("kleinanzeigen_bot.extract.time.sleep", return_value = None),
        ):
            extract_module._remove_tree_with_retries(path)

        assert calls == 1
        assert not path.exists()

    def test_remove_tree_with_retries_retries_then_succeeds(self, tmp_path:Path) -> None:
        path = tmp_path / "staging"
        path.mkdir()
        original_rmtree = shutil.rmtree
        calls:int = 0

        def rmtree_side_effect(target:str | Path, *_args:object, **_kwargs:object) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise PermissionError("busy")
            original_rmtree(target)

        with (
            patch("kleinanzeigen_bot.extract.shutil.rmtree", autospec = True, side_effect = rmtree_side_effect),
            patch("kleinanzeigen_bot.extract.time.sleep", return_value = None),
        ):
            extract_module._remove_tree_with_retries(path)

        assert calls == 2
        assert not path.exists()

    @pytest.mark.parametrize(
        ("error_factory", "expected", "winerror"),
        [
            pytest.param(lambda: PermissionError("busy"), True, None, id = "permissionerror"),
            pytest.param(lambda: OSError(errno.EACCES, "denied"), True, None, id = "eacces"),
            pytest.param(lambda: OSError(errno.EPERM, "denied"), True, None, id = "eperm"),
            pytest.param(lambda: OSError(errno.EBUSY, "busy"), True, None, id = "ebusy"),
            pytest.param(lambda: OSError("busy"), False, None, id = "generic-oserror"),
            pytest.param(lambda: OSError("busy"), True, 5, id = "winerror-access-denied"),
            pytest.param(lambda: OSError("busy"), True, 32, id = "winerror-sharing-violation"),
            pytest.param(lambda: ValueError("bad"), False, None, id = "non-oserror"),
        ],
    )
    def test_is_retryable_rmtree_error(self, error_factory:Any, expected:bool, winerror:int | None) -> None:
        error = error_factory()
        if winerror is not None:
            setattr(error, "winerror", winerror)
        assert extract_module._is_retryable_rmtree_error(error) is expected

    def test_remove_tree_with_retries_fails_fast_for_non_retryable_error(self, tmp_path:Path) -> None:
        path = tmp_path / "staging"
        path.mkdir()
        calls:int = 0

        def rmtree_side_effect(_target:str | Path, *_args:object, **_kwargs:object) -> None:
            nonlocal calls
            calls += 1
            raise OSError(errno.EINVAL, "invalid")

        with (
            patch("kleinanzeigen_bot.extract.shutil.rmtree", autospec = True, side_effect = rmtree_side_effect),
            patch("kleinanzeigen_bot.extract.time.sleep", return_value = None),
            pytest.raises(OSError, match = "invalid"),
        ):
            extract_module._remove_tree_with_retries(path)

        assert calls == 1
        assert path.exists()

    def test_handle_rmtree_onexc_adds_write_bit_preserving_other_mode_bits_on_windows(self) -> None:
        path = "C:/Temp/readonly.txt"
        retry_func = MagicMock()
        stat_result = MagicMock(st_mode = 0o555)

        with (
            patch("kleinanzeigen_bot.extract.os.name", "nt"),
            patch("kleinanzeigen_bot.extract.os.stat", return_value = stat_result) as mock_stat,
            patch("kleinanzeigen_bot.extract.os.chmod") as mock_chmod,
        ):
            extract_module._handle_rmtree_onexc(retry_func, path, PermissionError("busy"))

        mock_stat.assert_any_call(path)
        mock_chmod.assert_called_once_with(path, 0o555 | stat.S_IWRITE)
        retry_func.assert_called_once_with(path)

    def test_handle_rmtree_onexc_skips_chmod_on_posix(self, tmp_path:Path) -> None:
        path = str(tmp_path / "readonly.txt")
        retry_func = MagicMock()

        with (
            patch("kleinanzeigen_bot.extract.os.name", "posix"),
            patch("kleinanzeigen_bot.extract.os.stat"),
            patch("kleinanzeigen_bot.extract.os.chmod") as mock_chmod,
        ):
            extract_module._handle_rmtree_onexc(retry_func, path, PermissionError("busy"))

        mock_chmod.assert_not_called()
        retry_func.assert_called_once_with(path)

    def test_handle_rmtree_onexc_ignores_chmod_failures_on_windows(self) -> None:
        path = "C:/Temp/readonly.txt"
        retry_func = MagicMock()
        stat_result = MagicMock(st_mode = 0o555)

        with (
            patch("kleinanzeigen_bot.extract.os.name", "nt"),
            patch("kleinanzeigen_bot.extract.os.stat", return_value = stat_result),
            patch("kleinanzeigen_bot.extract.os.chmod", side_effect = OSError("chmod failed")),
        ):
            extract_module._handle_rmtree_onexc(retry_func, path, PermissionError("busy"))

        retry_func.assert_called_once_with(path)

    def test_handle_rmtree_onexc_continues_when_stat_fails_on_windows(self) -> None:
        path = "C:/Temp/readonly.txt"
        retry_func = MagicMock()

        with (
            patch("kleinanzeigen_bot.extract.os.name", "nt"),
            patch("kleinanzeigen_bot.extract.os.stat", side_effect = OSError("stat failed")),
            patch("kleinanzeigen_bot.extract.os.chmod") as mock_chmod,
        ):
            extract_module._handle_rmtree_onexc(retry_func, path, PermissionError("busy"))

        mock_chmod.assert_not_called()
        retry_func.assert_called_once_with(path)

    def test_handle_rmtree_onexc_raises_for_non_retryable_error(self, tmp_path:Path) -> None:
        path = str(tmp_path / "file.txt")
        retry_func = MagicMock()

        with pytest.raises(OSError, match = "bad"):
            extract_module._handle_rmtree_onexc(retry_func, path, OSError(errno.EINVAL, "bad"))

        retry_func.assert_not_called()

    def test_remove_tree_with_retries_returns_when_path_missing(self, tmp_path:Path) -> None:
        path = tmp_path / "missing-staging"

        with patch("kleinanzeigen_bot.extract.shutil.rmtree", autospec = True) as mock_rmtree:
            extract_module._remove_tree_with_retries(path)

        mock_rmtree.assert_not_called()

    def test_remove_tree_with_retries_returns_when_rmtree_reports_missing(self, tmp_path:Path) -> None:
        path = tmp_path / "staging"
        path.mkdir()

        with patch("kleinanzeigen_bot.extract.shutil.rmtree", autospec = True, side_effect = FileNotFoundError()) as mock_rmtree:
            extract_module._remove_tree_with_retries(path)

        mock_rmtree.assert_called_once()

    def test_remove_tree_with_retries_returns_when_path_disappears_before_final_check(self, tmp_path:Path) -> None:
        path = tmp_path / "staging"
        path.mkdir()
        calls:int = 0

        def rmtree_side_effect(_target:str | Path, *_args:object, **_kwargs:object) -> None:
            nonlocal calls
            calls += 1
            raise PermissionError("busy")

        exists_calls:int = 0
        observed_false = False
        original_exists = Path.exists

        # Budget the mocked exists checks so _remove_tree_with_retries sees one pre-loop check,
        # _RMTREE_RETRY_ATTEMPTS in-loop retries, and then a final False via exists_side_effect;
        # observed_false confirms the last_error path is suppressed once the tree is gone.
        def exists_side_effect(self:Path) -> bool:
            nonlocal exists_calls, observed_false
            if self == path:
                exists_calls += 1
                result = exists_calls <= extract_module._RMTREE_RETRY_ATTEMPTS + 1
                observed_false = observed_false or not result
                return result
            return original_exists(self)

        with (
            patch("kleinanzeigen_bot.extract.shutil.rmtree", autospec = True, side_effect = rmtree_side_effect),
            patch("kleinanzeigen_bot.extract.Path.exists", autospec = True, side_effect = exists_side_effect),
            patch("kleinanzeigen_bot.extract.time.sleep", return_value = None),
        ):
            extract_module._remove_tree_with_retries(path)

        assert calls == extract_module._RMTREE_RETRY_ATTEMPTS
        assert exists_calls > extract_module._RMTREE_RETRY_ATTEMPTS
        assert observed_false

    def test_remove_tree_with_retries_raises_after_exhausting_retries(self, tmp_path:Path) -> None:
        path = tmp_path / "staging"
        path.mkdir()
        calls:int = 0

        def rmtree_side_effect(_target:str | Path, *_args:object, **_kwargs:object) -> None:
            nonlocal calls
            calls += 1
            raise PermissionError("busy")

        with (
            patch("kleinanzeigen_bot.extract.shutil.rmtree", autospec = True, side_effect = rmtree_side_effect),
            patch("kleinanzeigen_bot.extract.time.sleep", return_value = None),
            pytest.raises(PermissionError, match = "busy"),
        ):
            extract_module._remove_tree_with_retries(path)

        assert calls == extract_module._RMTREE_RETRY_ATTEMPTS
        assert path.exists()

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_ad_page_info_with_directory_handling_logs_warning_when_failure_cleanup_fails(
        self,
        extractor:extract_module.AdExtractor,
        tmp_path:Path,
        caplog:pytest.LogCaptureFixture,
    ) -> None:
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()

        with (
            patch.object(extractor, "_extract_title_from_ad_page", new_callable = AsyncMock, return_value = "Test Title"),
            patch.object(extractor, "_extract_ad_page_info", new_callable = AsyncMock, side_effect = RuntimeError("extract failed")),
            patch("kleinanzeigen_bot.extract.shutil.rmtree", autospec = True, side_effect = PermissionError("busy")),
            patch("kleinanzeigen_bot.extract.time.sleep", return_value = None),
            caplog.at_level("WARNING"),
            pytest.raises(RuntimeError, match = "extract failed"),
        ):
            await extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)

        assert any("Could not remove staging directory" in message for message in caplog.messages)

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_extract_ad_page_info_with_directory_handling_skips_failure_cleanup_when_staging_is_missing(
        self,
        extractor:extract_module.AdExtractor,
        tmp_path:Path,
    ) -> None:
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()
        expected_staging_dir = base_dir / ".tmp-ad_12345"

        async def failing_extract(*_args:object, **_kwargs:object) -> None:
            if expected_staging_dir.exists():
                expected_staging_dir.rmdir()
            raise RuntimeError("extract failed")

        with (
            patch.object(extractor, "_extract_title_from_ad_page", new_callable = AsyncMock, return_value = "Test Title"),
            patch.object(extractor, "_extract_ad_page_info", new_callable = AsyncMock, side_effect = failing_extract),
            patch("kleinanzeigen_bot.extract.shutil.rmtree", autospec = True) as mock_rmtree,
            pytest.raises(RuntimeError, match = "extract failed"),
        ):
            await extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)

        # only stale cleanup (if any) should be attempted; failure cleanup branch skips when staging is already gone
        assert all(Path(call.args[0]) != expected_staging_dir for call in mock_rmtree.call_args_list)

    @pytest.mark.asyncio
    async def test_download_images_use_provided_ad_file_stem(self, extractor:extract_module.AdExtractor) -> None:
        image_box_mock = MagicMock()

        img_with_url = MagicMock()
        img_with_url.attrs = {"src": "http://example.com/valid_image.jpg"}

        with (
            patch.object(extractor, "web_probe", new_callable = AsyncMock, return_value = image_box_mock),
            patch.object(extractor, "web_find_all", new_callable = AsyncMock, return_value = [img_with_url]),
            patch.object(extract_module.AdExtractor, "_download_and_save_image_sync", return_value = "/some/dir/listing_12345__img1.jpg"),
        ):
            image_paths = await extractor._download_images_from_ad_page("/some/dir", "listing_12345")

        assert image_paths == ["listing_12345__img1.jpg"]

    def test_render_download_ad_file_stem_reserves_suffix_budget(self, extractor:extract_module.AdExtractor) -> None:
        long_title = "x" * 600
        stem = extractor._render_download_ad_file_stem(12345, long_title)

        assert "12345" in stem
        assert len(stem) <= 255 - len("__img9999.jpeg")

    def test_render_download_folder_name_applies_folder_name_max_length(self, extractor:extract_module.AdExtractor) -> None:
        extractor.config.download.folder_name_max_length = 24
        folder_name = extractor._render_download_folder_name(12345, "title " * 20)

        assert len(folder_name) <= 24
        assert "12345" in folder_name

    def test_render_download_name_with_budget_handles_literal_only_template(self, extractor:extract_module.AdExtractor) -> None:
        rendered = extractor._render_download_name_with_budget("prefix", 12345, "Any Title", 6)

        assert rendered == "prefix"

    def test_render_download_name_with_budget_handles_zero_title_budget(self, extractor:extract_module.AdExtractor) -> None:
        rendered = extractor._render_download_name_with_budget("{id}_{title}", 12345, "Any Title", 5)

        assert rendered == "12345"

    def test_render_download_name_with_budget_handles_title_before_id(self, extractor:extract_module.AdExtractor) -> None:
        rendered = extractor._render_download_name_with_budget("{title}_{id}", 12345, "Any Title", 20)

        assert "12345" in rendered
        assert rendered.endswith("_12345")
        assert len(rendered) <= 20

    @pytest.mark.parametrize(
        "rendered_stem",
        [
            "ad_12345",  # matches saved filename — direct lookup
            "ad_12345_newtitle",  # mismatched — triggers glob fallback
        ],
    )
    @pytest.mark.parametrize(
        "apr_fields",
        [
            pytest.param({}, id = "absent"),
            pytest.param({"auto_price_reduction": None}, id = "null"),
            pytest.param({"auto_price_reduction": {}}, id = "empty-disabled"),
            pytest.param(
                {"auto_price_reduction": {"enabled": True, "strategy": "PERCENTAGE", "amount": 10, "min_price": 1}},
                id = "valid",
            ),
        ],
    )
    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_download_ad_preserves_local_settings_when_enabled(
        self, extractor:extract_module.AdExtractor, tmp_path:Path, rendered_stem:str, apr_fields:dict[str, Any], caplog:pytest.LogCaptureFixture
    ) -> None:
        """Re-downloading an existing ad with preserve_local_settings=True keeps local counters and overrides."""
        download_base = tmp_path / "downloaded-ads"
        final_dir = download_base / "ad_12345_Test Advertisement Title"
        staging_dir = download_base / ".tmp-ad_12345"

        extractor.download_dir = download_base
        final_dir.mkdir(parents = True)
        staging_dir.mkdir(parents = True)

        # Write an existing ad YAML with local-only fields set to non-default values
        existing_yaml = final_dir / "ad_12345.yaml"
        existing_data:dict[str, Any] = {
            "title": "Old Advertisement Title",
            "description": "Old description text",
            "category": "Garten & Freizeit > Camping",
            "price": 200,
            "price_type": "NEGOTIABLE",
            "repost_count": 5,
            "price_reduction_count": 3,
            **apr_fields,
            "republication_interval": 14,
            "online_state": "paused",
            "expires_on": "2026-12-24",
        }
        await asyncio.to_thread(dicts.save_dict, str(existing_yaml), existing_data)

        extractor.config.download.preserve_local_settings = True

        with patch.object(extractor, "_extract_ad_page_info_with_directory_handling", new_callable = AsyncMock) as mock_extract:
            mock_extract.return_value = (
                _create_test_ad_partial(),
                staging_dir,
                final_dir,
                rendered_stem,
            )

            await extractor.download_ad(12345)

        saved_data = await asyncio.to_thread(dicts.load_dict, str(final_dir / f"{rendered_stem}.yaml"))
        assert saved_data["title"] == "Test Advertisement Title"
        assert saved_data["description"] == "Test Description"
        assert saved_data["category"] == "Dienstleistungen"
        assert saved_data["price"] == 100
        assert saved_data["repost_count"] == 5
        assert saved_data["price_reduction_count"] == 3
        if apr_fields.get("auto_price_reduction") is None:
            assert saved_data.get("auto_price_reduction") is None
        else:
            assert saved_data["auto_price_reduction"]["enabled"] is apr_fields["auto_price_reduction"].get("enabled", False)
            for field, value in apr_fields["auto_price_reduction"].items():
                assert saved_data["auto_price_reduction"][field] == value
        assert saved_data["republication_interval"] == 14
        assert saved_data["online_state"] == "paused"
        assert str(saved_data["expires_on"]) == "2026-12-24"
        assert isinstance(saved_data.get("content_hash"), str)
        assert len(saved_data["content_hash"]) == 64
        assert not any("Could not preserve" in message for message in caplog.messages)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("preserve_local_settings", [True, False])
    @pytest.mark.parametrize(("existing_id", "expected"), [
        (12345, [111]),
        (999, None),  # the folder still has the old ID in its name, but the file belongs to another ad
    ])
    async def test_download_ad_keeps_replaced_ids_of_the_same_ad(
        self, extractor:extract_module.AdExtractor, tmp_path:Path, preserve_local_settings:bool, existing_id:int, expected:list[int] | None,
    ) -> None:
        """Losing replaced_ids would orphan originals that still have to be deleted (#1472)."""
        final_dir = tmp_path / "ad_12345"
        staging_dir = tmp_path / ".tmp-ad_12345"
        extractor.download_dir = tmp_path
        final_dir.mkdir()
        staging_dir.mkdir()
        await asyncio.to_thread(
            dicts.save_dict, str(final_dir / "ad_12345.yaml"), {"id": existing_id, "repost_count": 5, "replaced_ids": [111]},
        )
        extractor.config.download.preserve_local_settings = preserve_local_settings

        with patch.object(
            extractor, "_extract_ad_page_info_with_directory_handling", new_callable = AsyncMock,
            return_value = (_create_test_ad_partial(), staging_dir, final_dir, "ad_12345"),
        ):
            await extractor.download_ad(12345)

        saved_data = await asyncio.to_thread(dicts.load_dict, str(final_dir / "ad_12345.yaml"))
        assert saved_data.get("replaced_ids") == expected
        assert (saved_data.get("repost_count") == 5) is preserve_local_settings

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("saved_ids", "expected"), [
        ([111], [111]),
        ([111.5], None),  # must not be truncated to the ID of another ad, which would then be deleted
    ])
    async def test_download_ad_keeps_replaced_ids_when_local_settings_are_invalid(
        self, extractor:extract_module.AdExtractor, tmp_path:Path, caplog:pytest.LogCaptureFixture, saved_ids:list[Any], expected:list[int] | None,
    ) -> None:
        """Local settings that no longer fit the online ad are dropped, but the originals must not be orphaned (#1472)."""
        final_dir = tmp_path / "ad_12345"
        staging_dir = tmp_path / ".tmp-ad_12345"
        extractor.download_dir = tmp_path
        final_dir.mkdir()
        staging_dir.mkdir()
        await asyncio.to_thread(dicts.save_dict, str(final_dir / "ad_12345.yaml"), {
            "id": 12345,
            "price": 100,
            "auto_price_reduction": {"enabled": True, "strategy": "FIXED", "amount": 5, "min_price": 80},
            "repost_count": 5,
            "replaced_ids": saved_ids,
        })
        extractor.config.download.preserve_local_settings = True

        with patch.object(
            extractor, "_extract_ad_page_info_with_directory_handling", new_callable = AsyncMock,
            return_value = (_create_test_ad_partial(price = 50), staging_dir, final_dir, "ad_12345"),  # online price is below min_price
        ):
            await extractor.download_ad(12345)

        saved_data = await asyncio.to_thread(dicts.load_dict, str(final_dir / "ad_12345.yaml"))
        assert any("Could not preserve local settings" in message for message in caplog.messages)
        assert saved_data["price"] == 50
        assert saved_data.get("repost_count") != 5
        assert saved_data.get("replaced_ids") == expected

    @pytest.mark.asyncio
    async def test_download_ad_logs_warning_when_preservation_fails(
        self, extractor:extract_module.AdExtractor, tmp_path:Path, caplog:pytest.LogCaptureFixture
    ) -> None:
        """When preservation validation fails, a warning is logged and the download proceeds normally."""
        download_base = tmp_path / "downloaded-ads"
        final_dir = download_base / "ad_12345_Test Advertisement Title"
        staging_dir = download_base / ".tmp-ad_12345"

        extractor.download_dir = download_base
        final_dir.mkdir(parents = True)
        staging_dir.mkdir(parents = True)

        # Write an existing YAML so preservation is triggered
        existing_yaml = final_dir / "ad_12345.yaml"
        existing_data:dict[str, Any] = {
            "title": "Old Advertisement Title",
            "description": "Old description text",
            "category": "Dienstleistungen",
            "price": 100,
            "price_type": "FIXED",
            "repost_count": 5,
        }
        await asyncio.to_thread(dicts.save_dict, str(existing_yaml), existing_data)

        extractor.config.download.preserve_local_settings = True

        # Create the test ad before patching model_validate (since it uses model_validate internally)
        ad_cfg = _create_test_ad_partial()

        with (
            patch.object(extractor, "_extract_ad_page_info_with_directory_handling", new_callable = AsyncMock) as mock_extract,
            patch.object(AdPartial, "model_validate", side_effect = ValueError("validation failed")),
        ):
            mock_extract.return_value = (
                ad_cfg,
                staging_dir,
                final_dir,
                "ad_12345",
            )

            await extractor.download_ad(12345)

        # Download completed normally despite preservation failure
        assert (final_dir / "ad_12345.yaml").exists()
        assert not staging_dir.exists()
        assert any("Could not preserve local settings" in message for message in caplog.messages)

    @pytest.mark.parametrize("apr_value", [{"enabled": True}, False], ids = ["incomplete", "false"])
    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_download_ad_preserves_other_fields_when_apr_invalid(
        self, extractor:extract_module.AdExtractor, tmp_path:Path, apr_value:Any, caplog:pytest.LogCaptureFixture
    ) -> None:
        """Malformed auto_price_reduction skips only that field; counters still preserved."""
        download_base = tmp_path / "downloaded-ads"
        final_dir = download_base / "ad_12345_Test Advertisement Title"
        staging_dir = download_base / ".tmp-ad_12345"

        extractor.download_dir = download_base
        final_dir.mkdir(parents = True)
        staging_dir.mkdir(parents = True)

        # Write existing YAML with a malformed auto_price_reduction
        existing_yaml = final_dir / "ad_12345.yaml"
        existing_data:dict[str, Any] = {
            "title": "Old Advertisement Title",
            "description": "Old description text",
            "category": "Dienstleistungen",
            "price": 100,
            "price_type": "FIXED",
            "repost_count": 5,
            "price_reduction_count": 3,
            "republication_interval": 14,
            "auto_price_reduction": apr_value,
        }
        await asyncio.to_thread(dicts.save_dict, str(existing_yaml), existing_data)

        extractor.config.download.preserve_local_settings = True

        with patch.object(extractor, "_extract_ad_page_info_with_directory_handling", new_callable = AsyncMock) as mock_extract:
            mock_extract.return_value = (
                _create_test_ad_partial(),
                staging_dir,
                final_dir,
                "ad_12345",
            )

            await extractor.download_ad(12345)

        saved_data = await asyncio.to_thread(dicts.load_dict, str(final_dir / "ad_12345.yaml"))
        assert saved_data["repost_count"] == 5
        assert saved_data["price_reduction_count"] == 3
        assert saved_data["republication_interval"] == 14
        # auto_price_reduction was not preserved (malformed), so it stays at the fresh download's value
        assert saved_data.get("auto_price_reduction") is None
        assert any("Could not preserve auto_price_reduction" in message for message in caplog.messages)


class TestRenderDownloadNameWithBudgetWarnings:
    """Tests for truncation warnings in download name rendering."""

    def test_truncate_log_snippet_returns_value_when_within_limit(self) -> None:
        """Values within max_length are returned unchanged."""
        result = extract_module.AdExtractor._truncate_log_snippet("short", max_length = 10)

        assert result == "short"

    def test_truncate_log_snippet_truncates_and_respects_limit(self) -> None:
        """Values over max_length are truncated and final length stays within the cap."""
        result = extract_module.AdExtractor._truncate_log_snippet("x" * 150, max_length = 20)

        assert result == ("x" * 17) + "..."
        assert len(result) == 20

    def test_truncate_log_snippet_handles_small_limits(self) -> None:
        """Small limits return a shortened ellipsis-only preview."""
        result = extract_module.AdExtractor._truncate_log_snippet("abcdef", max_length = 2)

        assert result == ".."

    def test_truncate_log_snippet_returns_empty_for_zero_max_length(self) -> None:
        """Zero max_length returns empty string."""
        result = extract_module.AdExtractor._truncate_log_snippet("any value", max_length = 0)

        assert not result

    def test_truncate_log_snippet_returns_empty_for_negative_max_length(self) -> None:
        """Negative max_length returns empty string."""
        result = extract_module.AdExtractor._truncate_log_snippet("any value", max_length = -1)

        assert not result

    def test_truncate_log_snippet_returns_exact_ellipsis_at_limit_three(self) -> None:
        """When max_length equals ellipsis length, return exact ellipsis."""
        result = extract_module.AdExtractor._truncate_log_snippet("long value here", max_length = 3)

        assert result == "..."

    def test_render_download_name_with_title_only_template(self, test_extractor:extract_module.AdExtractor) -> None:
        """Template with only {title} placeholder (no {id}) renders correctly."""
        rendered = test_extractor._render_download_name_with_budget("{title}", 12345, "My Item Title", 50)

        assert rendered == "My Item Title"
        assert "12345" not in rendered

    def test_render_download_name_with_title_only_truncated(self, test_extractor:extract_module.AdExtractor) -> None:
        """Template with only {title} truncates when budget is tight."""
        rendered = test_extractor._render_download_name_with_budget("{title}", 12345, "Very Long Title Here", 10)

        assert len(rendered) <= 10
        # Title is truncated to fit budget via sanitize_folder_name
        assert rendered == "Very Long"

    def test_render_download_name_ignores_unknown_placeholder(self, test_extractor:extract_module.AdExtractor) -> None:
        """Unknown placeholders are ignored (defensive fallback)."""
        rendered = test_extractor._render_download_name_with_budget("prefix_{unknown}_suffix", 12345, "Title", 50)

        # Unknown placeholder is skipped, only literals remain
        assert rendered == "prefix__suffix"

    def test_no_warning_when_everything_fits(self, test_extractor:extract_module.AdExtractor, caplog:pytest.LogCaptureFixture) -> None:
        """No warning when all placeholders fit within budget."""
        with caplog.at_level("WARNING"):
            rendered = test_extractor._render_download_name_with_budget("{id}_{title}", 12345, "Short", 50)

        assert "12345" in rendered
        assert "Short" in rendered
        assert "truncated" not in caplog.text.lower()

    def test_truncates_id_when_budget_exhausted(self, test_extractor:extract_module.AdExtractor) -> None:
        """{id} is truncated to fit within budget."""
        rendered = test_extractor._render_download_name_with_budget("{id}", 12345678901234567890, "", 5)

        assert rendered == "12345"
        assert "12345678901234567890" not in rendered
        assert len(rendered) <= 5

    def test_truncates_title_when_budget_exhausted(
        self,
        test_extractor:extract_module.AdExtractor,
        caplog:pytest.LogCaptureFixture,
    ) -> None:
        """{title} is truncated to fit within budget while {id} is preserved."""
        with caplog.at_level("WARNING"):
            rendered = test_extractor._render_download_name_with_budget("{id}_{title}", 12345, "Very Long Title Here", 12)

        assert "12345" in rendered
        assert "Very Long Title Here" not in rendered
        assert len(rendered) <= 12
        assert any("Download name truncated {title} placeholder" in record.getMessage() for record in caplog.records)

    def test_id_protected_over_literals(self, test_extractor:extract_module.AdExtractor) -> None:
        """{id} is protected over literal text with tight budget."""
        rendered = test_extractor._render_download_name_with_budget("LONGPREFIX_{id}", 12345, "", 10)

        # Exact output: "LONGPREFIX_" (12 chars) truncated to 5, id=12345 (5 chars) preserved
        # Priority: {id} > literals → result = "LONGP" + "12345" = 10 chars
        assert rendered == "LONGP12345"
        assert rendered.endswith("12345")
        assert "12345" in rendered
        assert len(rendered) <= 10

    def test_title_truncated_to_reserve_id_space(self, test_extractor:extract_module.AdExtractor) -> None:
        """{title} is truncated to reserve space for {id} and literals."""
        rendered = test_extractor._render_download_name_with_budget("{title}_{id}", 12345, "Very Long Title", 18)

        assert rendered.endswith("_12345")
        assert "12345" in rendered
        assert "Very Long Title" not in rendered
        assert len(rendered) <= 18

    def test_title_before_id_with_tight_budget_preserves_full_id(self, test_extractor:extract_module.AdExtractor) -> None:
        """When budget is tight, {title} is truncated before {id} and separators."""
        rendered = test_extractor._render_download_name_with_budget("{title}_{id}", 12345, "Any Title", 14)

        assert rendered.endswith("_12345")
        assert "12345" in rendered
        assert len(rendered) <= 14

    def test_literals_preserved_before_title(self, test_extractor:extract_module.AdExtractor) -> None:
        """Literal text is preserved before {title} under budget pressure."""
        # Budget calculation: PREFIX_ (7) + 12345 (5) + _ (1) = 13 chars reserved for id+literals
        # Remaining budget for title: 15 - 13 = 2 chars → "Hello" truncated to "He"
        rendered = test_extractor._render_download_name_with_budget("PREFIX_{id}_{title}", 12345, "Hello", 15)

        assert rendered.startswith("PREFIX_12345_")
        assert rendered == "PREFIX_12345_He"
        assert len(rendered) <= 15

    def test_suffix_literal_preserved_with_tight_budget(self, test_extractor:extract_module.AdExtractor) -> None:
        """Suffix literal survives when {title} truncates first under tight budget."""
        # Priority: {id} > literals > {title}
        # Budget 18: id=12345 (5) + _ (1) + _SUFFIX (7) = 13 chars for id+suffix literals
        # Remaining for title: 18 - 13 = 5 chars → "Any Title" truncated to "Any T"
        rendered = test_extractor._render_download_name_with_budget("{id}_{title}_SUFFIX", 12345, "Any Title", 18)

        assert "12345" in rendered
        assert rendered.endswith("_SUFFIX")
        assert len(rendered) <= 18

    def test_title_truncates_before_suffix_and_id(self, test_extractor:extract_module.AdExtractor) -> None:
        """When {title} precedes suffix literal and {id}, title truncates to preserve both."""
        # Priority: {id} > literals > {title}
        # Budget 20: id=12345 (5) + _SUFFIX_ (8) = 13 chars for id+suffix literals
        # Remaining for title: 20 - 13 = 7 chars → "Very Long Title" truncated to "Very Lo"
        rendered = test_extractor._render_download_name_with_budget("{title}_SUFFIX_{id}", 12345, "Very Long Title", 20)

        assert "12345" in rendered
        assert "_SUFFIX_" in rendered
        assert rendered.endswith("_12345")
        assert len(rendered) <= 20

    def test_truncates_both_id_and_title_under_extreme_budget(self, test_extractor:extract_module.AdExtractor) -> None:
        """Both {id} and {title} are truncated to fit within a tight budget."""
        rendered = test_extractor._render_download_name_with_budget("{title}_{id}", 12345678901234567890, "Very Long Title Here", 15)

        assert len(rendered) <= 15
        assert "Very Long Title Here" not in rendered
        assert "12345678901234567890" not in rendered


class TestAdExtractorAnonymousFallback:
    """Tests for the anonymous dimension fallback used when the ad page has no window.BelenConf."""

    # pylint: disable=protected-access

    def test_parse_ad_dimensions_from_anonymous_page(self) -> None:
        """The dimensions embedded in the anonymous ad page are read from the surrounding JS literal."""
        dimensions = _load_astro_props_fixture("anonymous_ad_dimensions_sample.json")
        page_html = (
            "<html><script>window.BelenConf = { jsBaseUrl: 'https://static.kleinanzeigen.de/static/js', isBrowse: 'true', "
            'universalAnalyticsOpts: { account: "UA-24356365-9", dimensions: '
            + json.dumps(dimensions)
            + ", extraDimensions: {dimension73: '1'}, sendPageView: true, }, "
            "tnsPhoneVerificationBundleUrl: 'https://www.kleinanzeigen.de/bffstatic' }</script></html>"
        )

        parsed = extract_module.AdExtractor._parse_ad_dimensions_html(page_html)

        assert parsed is not None
        assert parsed["ad_attributes"] == dimensions["ad_attributes"]
        assert parsed["l3_category_id"] == dimensions["l3_category_id"]
        assert parsed["ad_type"] == dimensions["ad_type"]

    def test_parse_ad_dimensions_without_usable_dimensions(self) -> None:
        """Pages without dimensions or with malformed dimensions yield None instead of raising."""
        assert extract_module.AdExtractor._parse_ad_dimensions_html("<html><body>Nothing to see here</body></html>") is None
        assert extract_module.AdExtractor._parse_ad_dimensions_html('{"ad_attributes":}') is None

    def test_dimensions_from_belen_conf(self) -> None:
        """BelenConf yields its dimensions; anything unexpected yields an empty dict."""
        assert extract_module.AdExtractor._dimensions_from_belen_conf({"universalAnalyticsOpts": {"dimensions": {"ad_type": "OFFER"}}}) == {"ad_type": "OFFER"}
        assert extract_module.AdExtractor._dimensions_from_belen_conf(None) == {}
        assert extract_module.AdExtractor._dimensions_from_belen_conf({"universalAnalyticsOpts": "unexpected"}) == {}
        assert extract_module.AdExtractor._dimensions_from_belen_conf({"universalAnalyticsOpts": {"dimensions": "unexpected"}}) == {}

    @pytest.mark.asyncio
    async def test_extract_ad_page_uses_anonymous_dimensions_when_belen_conf_is_missing(
        self, test_extractor:extract_module.AdExtractor, tmp_path:Path
    ) -> None:
        """Without window.BelenConf the dimensions are taken from one anonymous request."""
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()
        page_mock = MagicMock()
        page_mock.url = "https://www.kleinanzeigen.de/s-anzeige/test/12345"
        test_extractor.page = page_mock
        fallback_mock = AsyncMock(return_value = _load_astro_props_fixture("anonymous_ad_dimensions_sample.json"))

        with patch.multiple(
            test_extractor,
            web_text = AsyncMock(side_effect = ["Test Title", "Test Description", "03.02.2025"]),
            web_probe = AsyncMock(return_value = None),
            web_execute = AsyncMock(return_value = None),
            _fetch_anonymous_ad_dimensions = fallback_mock,
            _extract_category_from_ad_page = AsyncMock(return_value = "17/23"),
            _extract_pricing_info_from_ad_page = AsyncMock(return_value = (15.0, "FIXED")),
            _extract_shipping_info_from_ad_page = AsyncMock(return_value = ("NOT_APPLICABLE", None, None)),
            _extract_sell_directly_from_ad_page = AsyncMock(return_value = False),
            _download_images_from_ad_page = AsyncMock(return_value = []),
            _extract_contact_from_ad_page = AsyncMock(return_value = ContactPartial()),
        ):
            ad_cfg, _staging_dir, _final_dir, _ad_file_stem = await test_extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)

        fallback_mock.assert_awaited_once_with(12345)
        assert ad_cfg.type == "OFFER"
        assert ad_cfg.category == "17/23/gesellschaftsspiele"
        assert ad_cfg.special_attributes == {"art_s": "gesellschaftsspiele"}

    @pytest.mark.asyncio
    async def test_extract_ad_page_skips_anonymous_request_when_belen_conf_is_present(self, test_extractor:extract_module.AdExtractor, tmp_path:Path) -> None:
        """The classic ad page provides the dimensions itself, so no extra request is made."""
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()
        page_mock = MagicMock()
        page_mock.url = "https://www.kleinanzeigen.de/s-anzeige/test/12345"
        test_extractor.page = page_mock
        fallback_mock = AsyncMock(return_value = None)

        with patch.multiple(
            test_extractor,
            web_text = AsyncMock(side_effect = ["Test Title", "Test Description", "03.02.2025"]),
            web_probe = AsyncMock(return_value = None),
            web_execute = AsyncMock(
                return_value = {
                    "universalAnalyticsOpts": {
                        "dimensions": {"ad_type": "OFFER", "l3_category_id": "gesellschaftsspiele", "ad_attributes": "art_s:gesellschaftsspiele"}
                    }
                }
            ),
            _fetch_anonymous_ad_dimensions = fallback_mock,
            _extract_category_from_ad_page = AsyncMock(return_value = "17/23"),
            _extract_pricing_info_from_ad_page = AsyncMock(return_value = (15.0, "FIXED")),
            _extract_shipping_info_from_ad_page = AsyncMock(return_value = ("NOT_APPLICABLE", None, None)),
            _extract_sell_directly_from_ad_page = AsyncMock(return_value = False),
            _download_images_from_ad_page = AsyncMock(return_value = []),
            _extract_contact_from_ad_page = AsyncMock(return_value = ContactPartial()),
        ):
            ad_cfg, _staging_dir, _final_dir, _ad_file_stem = await test_extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)

        fallback_mock.assert_not_awaited()
        assert ad_cfg.type == "OFFER"
        assert ad_cfg.category == "17/23/gesellschaftsspiele"
        assert ad_cfg.special_attributes == {"art_s": "gesellschaftsspiele"}

    @pytest.mark.parametrize(
        ("anonymous_dimensions", "dom_attributes", "expected"),
        [
            ({"ad_attributes": "art_s:weiteres"}, {"art_s": "Spiele"}, {"art_s": "weiteres"}),
            (None, {"art_s": "Spiele"}, {"art_s": "Spiele"}),
            (None, {}, {"art_s": "Zubehör", "condition_s": "alright"}),
        ],
        ids = ["anonymous-dimensions-win", "dom-before-island", "island-last"],
    )
    @pytest.mark.asyncio
    async def test_extract_ad_page_special_attributes_precedence_on_redesigned_page(
        self,
        test_extractor:extract_module.AdExtractor,
        tmp_path:Path,
        anonymous_dimensions:dict[str, Any] | None,
        dom_attributes:dict[str, str],
        expected:dict[str, str],
    ) -> None:
        """Without window.BelenConf: anonymous dimensions first, then the DOM, then the island data."""
        base_dir = tmp_path / "downloaded-ads"
        base_dir.mkdir()
        page_mock = MagicMock()
        page_mock.url = "https://www.kleinanzeigen.de/s-anzeige/test/12345"
        test_extractor.page = page_mock
        island_props:dict[str, Any] = {
            "formattedCreationDate": [0, "03.02.2025"],
            "localizedAttributes": [
                1,
                [
                    [0, {"localizedValue": [0, "Zubehör"], "localizedName": [0, "Art"]}],
                    [0, {"localizedValue": [0, "In Ordnung"], "localizedName": [0, "Zustand"]}],
                ],
            ],
        }

        with patch.multiple(
            test_extractor,
            web_text = AsyncMock(side_effect = ["Test Title", "Test Description", "03.02.2025"]),
            web_probe = AsyncMock(return_value = None),
            web_execute = AsyncMock(return_value = None),
            _extract_island_props = AsyncMock(return_value = island_props),
            _fetch_anonymous_ad_dimensions = AsyncMock(return_value = anonymous_dimensions),
            _extract_special_attributes_from_dom = AsyncMock(return_value = dom_attributes),
            _extract_category_from_ad_page = AsyncMock(return_value = "17/23"),
            _extract_pricing_info_from_ad_page = AsyncMock(return_value = (15, "FIXED")),
            _extract_shipping_info_from_ad_page = AsyncMock(return_value = ("NOT_APPLICABLE", None, None)),
            _extract_sell_directly_from_ad_page = AsyncMock(return_value = False),
            _download_images_from_ad_page = AsyncMock(return_value = []),
            _extract_contact_from_ad_page = AsyncMock(return_value = ContactPartial()),
        ):
            ad_cfg, _staging_dir, _final_dir, _ad_file_stem = await test_extractor._extract_ad_page_info_with_directory_handling(base_dir, 12345)

        assert ad_cfg.special_attributes == expected

    @pytest.mark.parametrize(
        ("ad_attributes", "expected"),
        [
            ("versand_s:t|condition_s:alright", {"condition_s": "alright"}),
            ("wohnzimmer.versand_s:f|art_s:tische", {"art_s": "tische"}),
            ("condition_s:new|seller_badges_s:none|versand_s:t", {"condition_s": "new"}),
            ("haushalt.seller_badges_s:none|art_s:tische", {"art_s": "tische"}),
            ("", {}),
            ("malformed", {}),
            ("note_s:size:large|art_s:tische", {"note_s": "size:large", "art_s": "tische"}),
        ],
    )
    def test_parse_ad_attributes(self, ad_attributes:str, expected:dict[str, str]) -> None:
        """Shipping and seller badge keys are dropped and values may themselves contain a colon."""
        assert extract_module.AdExtractor._parse_ad_attributes(ad_attributes) == expected

    def test_parse_ad_dimensions_recovers_attributes_from_truncated_object(self) -> None:
        """A dimension value containing a curly brace breaks the object match; attributes still survive."""
        page_html = (
            "<script>window.BelenConf = { universalAnalyticsOpts: { dimensions: "
            '{"click_campaign_parameters":"{utm}","ad_attributes":"art_s:tische|condition_s:alright",'
            '"ad_type":"OFFERED"} } }</script>'
        )

        parsed = extract_module.AdExtractor._parse_ad_dimensions_html(page_html)

        assert parsed == {"ad_attributes": "art_s:tische|condition_s:alright"}

    def test_parse_ad_dimensions_unescapes_recovered_attributes(self) -> None:
        """Attributes recovered straight from the markup may still carry HTML entities."""
        parsed = extract_module.AdExtractor._parse_ad_dimensions_html('<astro-island props="ad_attributes":"art_s:b&amp;o"></astro-island>')

        assert parsed == {"ad_attributes": "art_s:b&o"}

    @pytest.mark.parametrize(
        ("url", "trusted"),
        [
            ("https://www.kleinanzeigen.de/s-anzeige/123", True),
            ("https://kleinanzeigen.de/s-anzeige/123", True),
            ("http://www.kleinanzeigen.de/s-anzeige/123", False),  # plaintext
            ("https://kleinanzeigen.de.evil.example/x", False),  # suffix lookalike
            ("https://evil.example/x", False),
            ("https://127.0.0.1/x", False),
            ("https://169.254.169.254/latest/meta-data/", False),
            ("file:///etc/passwd", False),
            ("", False),
        ],
    )
    def test_is_trusted_ad_page_url(self, test_extractor:extract_module.AdExtractor, url:str, trusted:bool) -> None:
        """Only https on a Kleinanzeigen host may be requested."""
        assert test_extractor._is_trusted_ad_page_url(url) is trusted

    @pytest.mark.parametrize(
        ("newurl", "followed"),
        [
            ("https://www.kleinanzeigen.de/s-anzeige/123", True),
            ("https://evil.example/x", False),
            ("http://www.kleinanzeigen.de/x", False),
            ("https://169.254.169.254/latest/meta-data/", False),
        ],
    )
    def test_redirect_handler_only_follows_trusted_targets(self, test_extractor:extract_module.AdExtractor, newurl:str, followed:bool) -> None:
        """A redirect cannot steer the fallback request off the trusted host."""
        handler = extract_module._TrustedHostRedirectHandler(test_extractor._is_trusted_ad_page_url)
        request = Request("https://www.kleinanzeigen.de/s-anzeige/123")  # noqa: S310 trusted literal

        result = handler.redirect_request(request, MagicMock(), 301, "Moved", {}, newurl)

        assert (result is not None) is followed

    @pytest.mark.parametrize(
        ("charset", "expected"),
        [
            ("utf-8", "Grün"),
            ("iso-8859-1", "GrÃ¼n"),  # body is utf-8 bytes; a declared latin-1 charset decodes them differently
            (None, "Grün"),  # no charset declared -> utf-8
        ],
    )
    def test_fetch_page_source_sync_decodes_body(self, test_extractor:extract_module.AdExtractor, charset:str | None, expected:str) -> None:
        """The response is decoded with the declared charset, defaulting to utf-8."""
        response = MagicMock()
        response.headers.get_content_charset.return_value = charset
        response.read.return_value = "Grün".encode()
        response.__enter__.return_value = response
        response.__exit__.return_value = False

        with patch("kleinanzeigen_bot.extract.urllib_request.build_opener") as build_opener:
            build_opener.return_value.open.return_value = response
            result = test_extractor._fetch_page_source_sync("https://www.kleinanzeigen.de/ad", 7.5)

        assert result == expected
        assert build_opener.return_value.open.call_args.kwargs["timeout"] == 7.5
        assert isinstance(build_opener.call_args.args[0], extract_module._TrustedHostRedirectHandler)

    @pytest.mark.parametrize(
        "error",
        [
            URLError("boom"),
            OSError("timed out"),
            ValueError("bad url"),
            # HTTPException does not inherit from OSError; it must not escape the fallback
            IncompleteRead(b"partial"),
        ],
    )
    def test_fetch_page_source_sync_returns_none_on_error(self, test_extractor:extract_module.AdExtractor, error:Exception) -> None:
        """Network, socket and URL errors are swallowed so the download can continue."""
        with patch("kleinanzeigen_bot.extract.urllib_request.build_opener") as build_opener:
            build_opener.return_value.open.side_effect = error
            assert test_extractor._fetch_page_source_sync("https://www.kleinanzeigen.de/ad", 5.0) is None

    @pytest.mark.asyncio
    async def test_fetch_anonymous_ad_dimensions_paces_request_and_uses_configured_timeout(self, test_extractor:extract_module.AdExtractor) -> None:
        """The single extra request is paced and uses the configured page_load timeout."""
        dimensions = _load_astro_props_fixture("anonymous_ad_dimensions_sample.json")
        page_html = "<script>window.BelenConf = { universalAnalyticsOpts: { dimensions: " + json.dumps(dimensions) + " } }</script>"

        with (
            patch.object(test_extractor, "web_sleep", new_callable = AsyncMock) as web_sleep,
            patch.object(extract_module.AdExtractor, "_fetch_page_source_sync", return_value = page_html) as fetch,
        ):
            result = await test_extractor._fetch_anonymous_ad_dimensions(12345)

        assert result is not None
        assert result["ad_attributes"] == dimensions["ad_attributes"]
        web_sleep.assert_awaited_once()
        assert fetch.call_count == 1, "at most one extra request per ad"
        fetch.assert_called_once_with("https://www.kleinanzeigen.de/s-anzeige/12345", test_extractor.timeout("page_load"))

    @pytest.mark.asyncio
    async def test_fetch_anonymous_ad_dimensions_returns_none_when_request_fails(self, test_extractor:extract_module.AdExtractor) -> None:
        """A failed request is reported as None rather than raising."""
        with (
            patch.object(test_extractor, "web_sleep", new_callable = AsyncMock),
            patch.object(extract_module.AdExtractor, "_fetch_page_source_sync", return_value = None),
        ):
            assert await test_extractor._fetch_anonymous_ad_dimensions(12345) is None


class TestShippingFromEditForm:
    """Selected shipping options are read from the edit form when the price match fails."""

    _FORM = (
        '<input type="hidden" name="shippingOptions[0].id" value="HERMES_001">'
        '<input type="hidden" name="shippingOptions[1].id" value="HERMES_002">'
        '<input type="hidden" name="shippingOptions[2].id" value="DHL_001">'
    )

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_reads_hidden_inputs(self, test_extractor:extract_module.AdExtractor) -> None:
        with patch.object(test_extractor, "web_request", new_callable = AsyncMock, return_value = {"content": self._FORM}) as req:
            options = await test_extractor._extract_shipping_options_from_edit_form(123)
        assert options == ["Hermes_Päckchen", "Hermes_S", "DHL_2"]
        req.assert_awaited_once_with("https://www.kleinanzeigen.de/p-anzeige-bearbeiten.html?adId=123")

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_falls_back_to_island_prop(self, test_extractor:extract_module.AdExtractor) -> None:
        island = "&quot;shippingOptions&quot;:[1,[[0,&quot;HERMES_001&quot;],[0,&quot;DHL_001&quot;]]],&quot;images&quot;:[1,[]]"
        with patch.object(test_extractor, "web_request", new_callable = AsyncMock, return_value = {"content": island}):
            assert await test_extractor._extract_shipping_options_from_edit_form(123) == ["Hermes_Päckchen", "DHL_2"]

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_respects_excluded_options(self, test_extractor:extract_module.AdExtractor) -> None:
        test_extractor.config.download.excluded_shipping_options = ["DHL_2"]
        with patch.object(test_extractor, "web_request", new_callable = AsyncMock, return_value = {"content": self._FORM}):
            assert await test_extractor._extract_shipping_options_from_edit_form(123) == ["Hermes_Päckchen", "Hermes_S"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", [TimeoutError("t"), AssertionError("404")])
    # pylint: disable=protected-access
    async def test_unavailable_form_returns_none(self, test_extractor:extract_module.AdExtractor, failure:Exception) -> None:
        with patch.object(test_extractor, "web_request", new_callable = AsyncMock, side_effect = failure):
            assert await test_extractor._extract_shipping_options_from_edit_form(123) is None

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_unknown_or_missing_codes_return_none(self, test_extractor:extract_module.AdExtractor) -> None:
        with patch.object(test_extractor, "web_request", new_callable = AsyncMock, return_value = {"content": "<form></form>"}):
            assert await test_extractor._extract_shipping_options_from_edit_form(123) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("shipping_text", ["+ Versand ab 0,99 €", "Versand möglich"])
    # pylint: disable=protected-access
    async def test_edit_form_is_read_before_price_api(self, test_extractor:extract_module.AdExtractor, shipping_text:str) -> None:
        """With a usable edit form the price API is never requested, so its timeout cannot drop the options."""
        edit_form = AsyncMock(return_value = ["Hermes_Päckchen", "DHL_2"])
        with (
            patch.object(test_extractor, "page", MagicMock()),
            patch.object(test_extractor, "web_text", new_callable = AsyncMock, return_value = shipping_text),
            patch.object(test_extractor, "web_request", new_callable = AsyncMock, side_effect = TimeoutError("price API down")) as req,
            patch.object(test_extractor, "_extract_shipping_options_from_edit_form", edit_form),
        ):
            result = await test_extractor._extract_shipping_info_from_ad_page(ad_id = 123)
        assert result == ("SHIPPING", None, ["Hermes_Päckchen", "DHL_2"])
        edit_form.assert_awaited_once_with(123)
        req.assert_not_called()

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_price_match_is_fallback_without_edit_form(self, test_extractor:extract_module.AdExtractor) -> None:
        """Without usable edit form options the price is matched against the shipping-options API."""
        price_api = {"content": json.dumps({"data": {"shippingOptionsResponse": {"options": [
            {"id": "DHL_001", "priceInEuroCent": 619, "packageSize": "SMALL"},
        ]}}})}
        with (
            patch.object(test_extractor, "page", MagicMock()),
            patch.object(test_extractor, "web_text", new_callable = AsyncMock, return_value = "+ Versand ab 6,19 €"),
            patch.object(test_extractor, "web_request", new_callable = AsyncMock, return_value = price_api),
            patch.object(test_extractor, "_extract_shipping_options_from_edit_form", new_callable = AsyncMock, return_value = None),
        ):
            assert await test_extractor._extract_shipping_info_from_ad_page(ad_id = 123) == ("SHIPPING", 6.19, ["DHL_2"])

    @pytest.mark.asyncio
    # pylint: disable=protected-access
    async def test_pickup_ads_do_not_read_the_edit_form(self, test_extractor:extract_module.AdExtractor) -> None:
        """Pickup-only ads need no extra request."""
        edit_form = AsyncMock(return_value = ["DHL_2"])
        with (
            patch.object(test_extractor, "page", MagicMock()),
            patch.object(test_extractor, "web_text", new_callable = AsyncMock, return_value = "Nur Abholung"),
            patch.object(test_extractor, "_extract_shipping_options_from_edit_form", edit_form),
        ):
            assert await test_extractor._extract_shipping_info_from_ad_page(ad_id = 123) == ("PICKUP", None, None)
        edit_form.assert_not_called()
