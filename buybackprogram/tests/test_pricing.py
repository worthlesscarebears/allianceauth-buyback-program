import datetime as dt
import json
from decimal import Decimal
from unittest.mock import MagicMock, patch

import requests

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from buybackprogram.constants import (
    ASTEROID_CATEGORY_ID,
    BLUE_LOOT_TYPE_IDS,
    BONDS_EVE_GROUPS,
    OPE_EVE_GROUPS,
    RED_LOOT_TYPE_IDS,
)
from buybackprogram.helpers import (
    get_item_buy_value,
    get_item_prices,
    get_item_values,
    get_price_dencity_tax,
    is_ore,
    prefetch_prices_for_items,
    use_npc_price,
)
from buybackprogram.janice import (
    JaniceApiError,
    JaniceAppraisal,
    JaniceAppraisalItem,
    JanicePricerItem,
    appraise_items,
    extract_janice_prices,
    fetch_bulk_prices,
    valid_janice_api_key,
)
from buybackprogram.models import ItemPrices, Program, Tracking
from buybackprogram.tasks import update_all_prices, update_program_performance

from .testdata.factories import (
    ContractFactory,
    ItemCategoryFactory,
    ItemGroupFactory,
    ItemPricesFactory,
    ItemTypeFactory,
    ItemTypeMaterialsFactory,
    ProgramFactory,
    ProgramItemFactory,
    TrackingFactory,
    TrackingItemFactory,
)


def _janice_item_payload(
    *,
    eid: int,
    name: str = "Test Item",
    amount: int = 1,
    top5_buy: float = 100.0,
    top5_sell: float = 120.0,
    immediate_buy: float = 95.0,
    immediate_sell: float = 125.0,
    extra_fields: dict | None = None,
) -> dict:
    payload = {
        "amount": amount,
        "itemType": {
            "eid": eid,
            "name": name,
            "volume": 1.0,
            "packagedVolume": 1.0,
        },
        "immediatePrices": {
            "buyPrice": immediate_buy,
            "sellPrice": immediate_sell,
            "buyPrice5DayMedian": immediate_buy,
            "sellPrice5DayMedian": immediate_sell,
        },
        "top5AveragePrices": {
            "buyPrice": top5_buy,
            "sellPrice": top5_sell,
            "buyPrice5DayMedian": top5_buy,
            "sellPrice5DayMedian": top5_sell,
        },
    }
    if extra_fields:
        payload.update(extra_fields)
    return payload


def _janice_appraisal_item(**kwargs) -> JaniceAppraisalItem:
    return JaniceAppraisalItem.model_validate(_janice_item_payload(**kwargs))


def _janice_pricer_payload(
    *,
    eid: int,
    name: str = "Test Item",
    top5_buy: float = 100.0,
    top5_sell: float = 120.0,
    immediate_buy: float = 95.0,
    immediate_sell: float = 125.0,
    extra_fields: dict | None = None,
) -> dict:
    payload = {
        "itemType": {
            "eid": eid,
            "name": name,
            "volume": 1.0,
            "packagedVolume": 1.0,
        },
        "immediatePrices": {
            "buyPrice": immediate_buy,
            "sellPrice": immediate_sell,
            "buyPrice5DayMedian": immediate_buy,
            "sellPrice5DayMedian": immediate_sell,
        },
        "top5AveragePrices": {
            "buyPrice": top5_buy,
            "sellPrice": top5_sell,
            "buyPrice5DayMedian": top5_buy,
            "sellPrice5DayMedian": top5_sell,
        },
    }
    if extra_fields:
        payload.update(extra_fields)
    return payload


def _mock_response(status_code=200, json_data=None, raise_http_error=False):
    resp = MagicMock()
    resp.status_code = status_code
    if raise_http_error:
        resp.raise_for_status.side_effect = requests.HTTPError("HTTP error")
    else:
        resp.raise_for_status.return_value = None
    if isinstance(json_data, Exception):
        resp.json.side_effect = json_data
    else:
        resp.json.return_value = json_data
    return resp


class TestJaniceClient(TestCase):
    def test_janice_base_model_ignores_unknown_extra_fields(self):
        appraisal_payload = {
            "id": 12345,
            "unknownTopLevelField": "ignored-value",
            "market": {"id": 2, "name": "Jita 4-4", "futureMarketFlag": True},
            "items": [
                _janice_item_payload(
                    eid=34,
                    name="Tritanium",
                    amount=10,
                    extra_fields={"unexpectedItemKey": {"nested": 123}},
                )
            ],
        }
        appraisal = JaniceAppraisal.model_validate(appraisal_payload)
        self.assertEqual(appraisal.id, 12345)
        self.assertEqual(len(appraisal.items), 1)
        self.assertEqual(appraisal.items[0].item_type.eid, 34)

        pricer_item = JanicePricerItem.model_validate(
            _janice_pricer_payload(
                eid=35,
                name="Pyerite",
                extra_fields={"brandNewApiField": "hello"},
            )
        )
        self.assertEqual(pricer_item.item_type.eid, 35)

    def test_extract_janice_prices_respects_instant_setting(self):
        item = _janice_appraisal_item(
            eid=34,
            top5_buy=111.25,
            top5_sell=133.75,
            immediate_buy=105.50,
            immediate_sell=140.00,
        )

        with override_settings(BUYBACKPROGRAM_PRICE_INSTANT_PRICES=False):
            buy, sell = extract_janice_prices(item)
            self.assertEqual(buy, Decimal("111.25"))
            self.assertEqual(sell, Decimal("133.75"))

        with override_settings(BUYBACKPROGRAM_PRICE_INSTANT_PRICES=True):
            buy, sell = extract_janice_prices(item)
            self.assertEqual(buy, Decimal("105.5"))
            self.assertEqual(sell, Decimal("140.0"))

    @override_settings(BUYBACKPROGRAM_PRICE_JANICE_API_KEY="   ")
    def test_appraise_items_raises_on_missing_api_key(self):
        with self.assertRaises(JaniceApiError):
            appraise_items("Tritanium 100")

    @override_settings(BUYBACKPROGRAM_PRICE_JANICE_API_KEY="test-key")
    @patch("buybackprogram.janice.requests.post")
    def test_appraise_items_raises_on_http_error(self, mock_post):
        mock_post.return_value = _mock_response(status_code=502, raise_http_error=True)

        with self.assertRaises(JaniceApiError):
            appraise_items("Tritanium 100")

    @override_settings(BUYBACKPROGRAM_PRICE_JANICE_API_KEY="test-key")
    @patch("buybackprogram.janice.requests.post")
    def test_appraise_items_raises_on_invalid_payload(self, mock_post):
        mock_post.return_value = _mock_response(json_data={"missing_required_id": True})

        with self.assertRaises(JaniceApiError):
            appraise_items("Tritanium 100")

    @override_settings(
        BUYBACKPROGRAM_PRICE_JANICE_API_KEY="test-key",
        BUYBACKPROGRAM_PRICE_INSTANT_PRICES=True,
    )
    @patch("buybackprogram.janice.requests.post")
    def test_appraise_items_succeeds_and_encodes_unicode(self, mock_post):
        mock_post.return_value = _mock_response(
            json_data={
                "id": 99,
                "failures": "Bad line",
                "items": [_janice_item_payload(eid=34, name="Tritanium", amount=5)],
            }
        )

        appraisal = appraise_items("Tritanium\t5\nHéllo")

        self.assertEqual(appraisal.id, 99)
        self.assertEqual(appraisal.failures, "Bad line")
        self.assertEqual(len(appraisal.items), 1)
        call_kwargs = mock_post.call_args.kwargs
        self.assertEqual(call_kwargs["params"]["pricingVariant"], "immediate")
        self.assertIsInstance(call_kwargs["data"], bytes)

    @override_settings(BUYBACKPROGRAM_PRICE_JANICE_API_KEY="")
    def test_fetch_bulk_prices_raises_on_missing_api_key(self):
        with self.assertRaises(JaniceApiError):
            fetch_bulk_prices([34])

    @override_settings(BUYBACKPROGRAM_PRICE_JANICE_API_KEY="test-key")
    @patch("buybackprogram.janice.requests.post")
    def test_fetch_bulk_prices_empty_list_makes_no_requests(self, mock_post):
        result = fetch_bulk_prices([])

        self.assertEqual(result, {})
        mock_post.assert_not_called()

    @override_settings(
        BUYBACKPROGRAM_PRICE_JANICE_API_KEY="test-key",
        BUYBACKPROGRAM_PRICE_INSTANT_PRICES=False,
    )
    @patch("buybackprogram.janice.JANICE_PRICER_BATCH_SIZE", 2)
    @patch("buybackprogram.janice.requests.post")
    def test_fetch_bulk_prices_deduplicates_and_batches(self, mock_post):
        mock_post.side_effect = [
            _mock_response(
                json_data=[
                    _janice_pricer_payload(eid=34, top5_buy=4.5, top5_sell=5.5),
                    _janice_pricer_payload(eid=35, top5_buy=10.0, top5_sell=12.0),
                ]
            ),
            _mock_response(
                json_data=[
                    _janice_pricer_payload(eid=36, top5_buy=20.0, top5_sell=25.0),
                ]
            ),
        ]

        result = fetch_bulk_prices([34, 35, 34, 36, 35])

        self.assertEqual(mock_post.call_count, 2)
        self.assertEqual(mock_post.call_args_list[0].kwargs["data"], "34\n35")
        self.assertEqual(mock_post.call_args_list[1].kwargs["data"], "36")
        self.assertEqual(
            result,
            {
                34: (Decimal("4.5"), Decimal("5.5")),
                35: (Decimal("10.0"), Decimal("12.0")),
                36: (Decimal("20.0"), Decimal("25.0")),
            },
        )

    @override_settings(BUYBACKPROGRAM_PRICE_JANICE_API_KEY="test-key")
    @patch("buybackprogram.janice.requests.post")
    def test_fetch_bulk_prices_raises_on_http_and_invalid_payload(self, mock_post):
        mock_post.return_value = _mock_response(status_code=500, raise_http_error=True)
        with self.assertRaises(JaniceApiError):
            fetch_bulk_prices([34])

        mock_post.return_value = _mock_response(json_data={"error": "not a list"})
        with self.assertRaises(JaniceApiError):
            fetch_bulk_prices([34])

        mock_post.return_value = _mock_response(json_data=[{"bad": "entry"}])
        with self.assertRaises(JaniceApiError):
            fetch_bulk_prices([34])

    @override_settings(BUYBACKPROGRAM_PRICE_JANICE_API_KEY="test-key")
    @patch("buybackprogram.janice.requests.get")
    def test_valid_janice_api_key_checks_status_and_payload(self, mock_get):
        mock_get.return_value = _mock_response(json_data=[{"id": 2, "name": "Jita"}])
        self.assertTrue(valid_janice_api_key())

        mock_get.return_value = _mock_response(json_data={"status": 401})
        self.assertFalse(valid_janice_api_key())

        mock_get.return_value = _mock_response(status_code=403, json_data={})
        self.assertFalse(valid_janice_api_key())

        mock_get.side_effect = requests.ConnectionError("timeout")
        self.assertFalse(valid_janice_api_key())


class TestNpcPricing(TestCase):
    def test_use_npc_price_blue_red_ope_and_bonds_flags(self):
        blue_item = ItemTypeFactory(id=BLUE_LOOT_TYPE_IDS[0], name="Sleeper Data")
        red_item = ItemTypeFactory(id=RED_LOOT_TYPE_IDS[0], name="Triglavian Survey")
        ope_group = ItemGroupFactory(id=OPE_EVE_GROUPS[0], name="OPE")
        ope_item = ItemTypeFactory(group=ope_group, name="Overseer's Personal Effects")
        bonds_group = ItemGroupFactory(id=BONDS_EVE_GROUPS[0], name="Bonds")
        bonds_item = ItemTypeFactory(group=bonds_group, name="SCC Encrypted Bond")

        program_none = ProgramFactory(
            blue_loot_npc_price=False,
            red_loot_npc_price=False,
            ope_npc_price=False,
            bonds_npc_price=False,
        )
        self.assertFalse(use_npc_price(blue_item, program_none))
        self.assertFalse(use_npc_price(red_item, program_none))
        self.assertFalse(use_npc_price(ope_item, program_none))
        self.assertFalse(use_npc_price(bonds_item, program_none))

        program_blue = ProgramFactory(blue_loot_npc_price=True)
        self.assertTrue(use_npc_price(blue_item, program_blue))

        program_red = ProgramFactory(red_loot_npc_price=True)
        self.assertTrue(use_npc_price(red_item, program_red))

        # OPE enabled alone must NOT enable Bonds
        program_ope_only = ProgramFactory(ope_npc_price=True, bonds_npc_price=False)
        self.assertTrue(use_npc_price(ope_item, program_ope_only))
        self.assertFalse(use_npc_price(bonds_item, program_ope_only))

        # Bonds enabled enables Bonds
        program_bonds = ProgramFactory(ope_npc_price=False, bonds_npc_price=True)
        self.assertFalse(use_npc_price(ope_item, program_bonds))
        self.assertTrue(use_npc_price(bonds_item, program_bonds))

    def test_npc_price_returns_full_base_price_minus_tax_on_buy_sell_and_split(self):
        blue_item = ItemTypeFactory(
            id=BLUE_LOOT_TYPE_IDS[1],
            name="Neural Network Analyzer",
            base_price=Decimal("200000"),
            volume=1.0,
            packaged_volume=1.0,
        )
        appraisal_item = _janice_appraisal_item(
            eid=blue_item.id,
            name=blue_item.name,
            amount=3,
            top5_buy=150_000.0,
            top5_sell=180_000.0,
        )

        for price_type in (
            Program.PriceType.BUY,
            Program.PriceType.SELL,
            Program.PriceType.SPLIT,
        ):
            with self.subTest(price_type=price_type):
                program = ProgramFactory(
                    price_type=price_type,
                    tax=10,
                    blue_loot_npc_price=True,
                )
                item_prices = get_item_prices(blue_item, appraisal_item, program)
                values = get_item_values(blue_item, item_prices, program)

                self.assertEqual(values["raw_value"], Decimal("600000"))
                self.assertEqual(values["buy_value"], Decimal("540000"))
                self.assertEqual(values["unit_value"], Decimal("180000"))
                self.assertEqual(values["tax_value"], Decimal("10"))
                self.assertTrue(values["npc"]["is_buy_value"])
                self.assertFalse(values["normal"]["is_buy_value"])

    def test_npc_base_price_none_handled_safely_with_missing_note(self):
        red_item = ItemTypeFactory(
            id=RED_LOOT_TYPE_IDS[1],
            name="Survey Database Without Base",
            base_price=None,
        )
        program = ProgramFactory(red_loot_npc_price=True)
        appraisal_item = _janice_appraisal_item(
            eid=red_item.id, name=red_item.name, amount=1, top5_buy=500.0
        )

        item_prices = get_item_prices(red_item, appraisal_item, program)

        self.assertFalse(item_prices["npc_prices"])
        note_messages = [n["message"] for n in item_prices["notes"]]
        self.assertTrue(
            any("missing an NPC base price" in msg for msg in note_messages),
            f"Expected missing NPC base price note, got: {note_messages}",
        )

    def test_npc_notes_use_npc_item_fields_without_raw_item_leak(self):
        bonds_group = ItemGroupFactory(id=BONDS_EVE_GROUPS[0], name="Bonds")
        bond_item = ItemTypeFactory(
            group=bonds_group,
            name="SCC Encrypted Bond",
            base_price=Decimal("100"),
            volume=10.0,
            packaged_volume=10.0,
        )
        program = ProgramFactory(
            bonds_npc_price=True,
            tax=5,
            price_dencity_modifier=True,
            price_dencity_treshold=500,
            price_dencity_tax=20,
        )
        ProgramItemFactory(program=program, item_type=bond_item, item_tax=10)

        # Explicitly pass raw_prices=False so raw_item has no 'name' key:
        # verifies NPC winner note generation reads npc_item fields only.
        item_prices = {
            "quantity": 2,
            "raw_prices": False,
            "material_prices": False,
            "compression_prices": False,
            "npc_prices": {
                "id": bond_item.id,
                "quantity": 2,
                "buy": Decimal("100"),
                "sell": Decimal("100"),
            },
            "has_price_variants": False,
            "notes": [],
        }

        values = get_item_values(bond_item, item_prices, program)

        self.assertTrue(values["npc"]["is_buy_value"])
        # density = 100 / 10 = 10 < 500 -> density tax 20; total tax = 5 + 10 + 20 = 35%
        self.assertEqual(values["tax_value"], Decimal("35"))
        self.assertEqual(values["buy_value"], Decimal("130"))
        messages = [n["message"] for n in item_prices["notes"]]
        self.assertTrue(any("Using NPC buy price" in m for m in messages))
        self.assertTrue(any("low price density tax" in m for m in messages))
        self.assertTrue(any("item specific tax" in m for m in messages))


class TestVariantSelectionAndTaxMath(TestCase):
    def test_single_winning_variant_reconciles_raw_buy_unit_and_tax(self):
        asteroid_cat = ItemCategoryFactory(id=ASTEROID_CATEGORY_ID, name="Asteroid")
        ore_group = ItemGroupFactory(id=462, category=asteroid_cat, name="Veldspar")
        raw_ore = ItemTypeFactory(
            name="Veldspar",
            group=ore_group,
            volume=100.0,
            packaged_volume=100.0,
        )
        compressed_ore = ItemTypeFactory(
            name="Compressed Veldspar",
            group=ore_group,
            volume=1.0,
            packaged_volume=1.0,
        )
        program = ProgramFactory(
            tax=10,
            use_raw_ore_value=True,
            use_compressed_value=True,
            compression_price_dencity_modifier=False,
            price_dencity_modifier=True,
            price_dencity_treshold=500,
            price_dencity_tax=50,
        )
        now = timezone.now()
        prices_cache = {
            raw_ore.id: ItemPrices(
                eve_type=raw_ore,
                buy=Decimal("1000"),
                sell=Decimal("1100"),
                updated=now,
            ),
            compressed_ore.id: ItemPrices(
                eve_type=compressed_ore,
                buy=Decimal("900"),
                sell=Decimal("950"),
                updated=now,
            ),
        }
        appraisal_item = _janice_appraisal_item(
            eid=raw_ore.id, name=raw_ore.name, amount=10, top5_buy=1000.0
        )

        item_prices = get_item_prices(
            raw_ore,
            appraisal_item,
            program,
            prices_cache=prices_cache,
            compressed_map={raw_ore.id: compressed_ore},
        )
        values = get_item_values(raw_ore, item_prices, program)

        # Raw: raw_value=10000, density=1000/100=10 < 500 -> tax=60% -> value=4000
        # Compressed: raw_value=9000, density=900/1=900 >= 500 -> tax=10% -> value=8100
        self.assertEqual(values["normal"]["raw_value"], Decimal("10000"))
        self.assertEqual(values["normal"]["value"], Decimal("4000"))
        self.assertEqual(values["compressed"]["raw_value"], Decimal("9000"))
        self.assertEqual(values["compressed"]["value"], Decimal("8100"))

        self.assertTrue(values["compressed"]["is_buy_value"])
        self.assertFalse(values["normal"]["is_buy_value"])
        self.assertEqual(values["raw_value"], Decimal("9000"))
        self.assertEqual(values["buy_value"], Decimal("8100"))
        self.assertEqual(values["unit_value"], Decimal("810"))
        self.assertEqual(values["tax_value"], Decimal("10"))
        self.assertEqual(
            values["raw_value"] - values["buy_value"],
            values["raw_value"] * (values["tax_value"] / Decimal("100")),
        )

        summary = get_item_buy_value(
            [
                {
                    "type_data": raw_ore,
                    "item_prices": item_prices,
                    "item_values": values,
                }
            ],
            program,
            donation=0,
        )
        self.assertEqual(summary["total_tax_amount"], Decimal("900"))
        self.assertEqual(
            summary["total_all_items_raw"] - summary["total_all_items"],
            summary["total_tax_amount"],
        )

    def test_stacked_taxes_over_100_percent_clamp_multiplier_at_zero(self):
        item_type = ItemTypeFactory(
            name="Bulky Hull", volume=1000.0, packaged_volume=1000.0
        )
        program = ProgramFactory(
            tax=60,
            price_dencity_modifier=True,
            price_dencity_treshold=10_000,
            price_dencity_tax=40,
        )
        ProgramItemFactory(program=program, item_type=item_type, item_tax=30)
        appraisal_item = _janice_appraisal_item(
            eid=item_type.id, name=item_type.name, amount=5, top5_buy=1000.0
        )

        item_prices = get_item_prices(item_type, appraisal_item, program)
        values = get_item_values(item_type, item_prices, program)

        self.assertEqual(values["tax_value"], Decimal("100"))
        self.assertEqual(values["buy_value"], Decimal("0"))
        self.assertEqual(values["unit_value"], Decimal("0"))
        self.assertGreaterEqual(values["buy_value"], Decimal("0"))

    def test_use_raw_ore_value_false_with_zero_price_ore_does_not_crash(self):
        asteroid_cat = ItemCategoryFactory(id=ASTEROID_CATEGORY_ID, name="Asteroid")
        ore_group = ItemGroupFactory(id=460, category=asteroid_cat, name="Scordite")
        ore_type = ItemTypeFactory(name="Scordite", group=ore_group)
        program = ProgramFactory(
            use_raw_ore_value=False,
            use_compressed_value=False,
            use_refined_value=False,
        )
        appraisal_item = _janice_appraisal_item(
            eid=ore_type.id,
            name=ore_type.name,
            amount=10,
            top5_buy=0.0,
            top5_sell=0.0,
        )

        item_prices = get_item_prices(ore_type, appraisal_item, program)
        values = get_item_values(ore_type, item_prices, program)

        self.assertEqual(values["buy_value"], Decimal("0"))
        self.assertEqual(values["raw_value"], Decimal("0"))
        self.assertEqual(values["unit_value"], Decimal("0"))
        self.assertTrue(
            any("has no price data" in n["message"] for n in item_prices["notes"])
        )


class TestOreRefiningCompressionDensityAndHauling(TestCase):
    def test_asteroid_category_recognized_as_ore_even_outside_ore_eve_groups(self):
        asteroid_cat = ItemCategoryFactory(id=ASTEROID_CATEGORY_ID, name="Asteroid")
        new_ore_group = ItemGroupFactory(
            id=99_888, category=asteroid_cat, name="Future Expansion Ore"
        )
        future_ore = ItemTypeFactory(name="Future Ore", group=new_ore_group)

        self.assertTrue(is_ore(future_ore))

        other_cat = ItemCategoryFactory(id=999, name="Module")
        other_group = ItemGroupFactory(id=99_889, category=other_cat, name="Other")
        non_ore = ItemTypeFactory(name="Laser", group=other_group)
        self.assertFalse(is_ore(non_ore))

    @patch("buybackprogram.helpers.fetch_bulk_prices")
    def test_compressed_lookup_skipped_when_disabled_and_has_price_variants_false(
        self, mock_bulk
    ):
        asteroid_cat = ItemCategoryFactory(id=ASTEROID_CATEGORY_ID, name="Asteroid")
        ore_group = ItemGroupFactory(id=462, category=asteroid_cat, name="Veldspar")
        raw_ore = ItemTypeFactory(name="Veldspar", group=ore_group)
        ItemTypeFactory(name="Compressed Veldspar", group=ore_group)

        program = ProgramFactory(
            use_raw_ore_value=True,
            use_compressed_value=False,
            compression_price_dencity_modifier=False,
            use_refined_value=False,
        )
        appraisal_item = _janice_appraisal_item(
            eid=raw_ore.id, name=raw_ore.name, amount=100, top5_buy=15.0
        )

        item_prices = get_item_prices(raw_ore, appraisal_item, program)

        self.assertFalse(item_prices["compression_prices"])
        self.assertFalse(item_prices["has_price_variants"])
        mock_bulk.assert_not_called()

    def test_refined_materials_respects_portion_size_refining_rate_and_skips_null_qty(
        self,
    ):
        asteroid_cat = ItemCategoryFactory(id=ASTEROID_CATEGORY_ID, name="Asteroid")
        ore_group = ItemGroupFactory(id=450, category=asteroid_cat, name="Arkonor")
        ore = ItemTypeFactory(
            name="Arkonor",
            group=ore_group,
            portion_size=100,
            volume=16.0,
            packaged_volume=16.0,
        )
        trit = ItemTypeFactory(name="Tritanium")
        pyerite = ItemTypeFactory(name="Pyerite")
        ItemTypeMaterialsFactory(item_type=ore, material_item_type=trit, quantity=400)
        ItemTypeMaterialsFactory(
            item_type=ore, material_item_type=pyerite, quantity=None
        )

        program = ProgramFactory(
            use_raw_ore_value=False,
            use_refined_value=True,
            refining_rate=Decimal("80.00"),
            tax=0,
        )
        now = timezone.now()
        prices_cache = {
            ore.id: ItemPrices(
                eve_type=ore, buy=Decimal("10"), sell=Decimal("12"), updated=now
            ),
            trit.id: ItemPrices(
                eve_type=trit, buy=Decimal("5"), sell=Decimal("6"), updated=now
            ),
        }
        appraisal_item = _janice_appraisal_item(
            eid=ore.id, name=ore.name, amount=250, top5_buy=10.0
        )

        item_prices = get_item_prices(
            ore, appraisal_item, program, prices_cache=prices_cache
        )
        self.assertEqual(len(item_prices["material_prices"]), 1)
        self.assertEqual(item_prices["material_prices"][0]["id"], trit.id)
        # 250 units / portion_size 100 * 400 = 1000 raw trit
        self.assertEqual(item_prices["material_prices"][0]["quantity"], Decimal("1000"))

        values = get_item_values(ore, item_prices, program)
        # 1000 * 80% = 800 refined trit * 5 ISK = 4000 ISK
        self.assertEqual(values["refined"]["value"], Decimal("4000"))
        self.assertEqual(values["buy_value"], Decimal("4000"))
        self.assertEqual(values["unit_value"], Decimal("16"))
        self.assertTrue(values["refined"]["is_buy_value"])

    def test_price_density_tax_raw_vs_compressed_volume_modifier(self):
        asteroid_cat = ItemCategoryFactory(id=ASTEROID_CATEGORY_ID, name="Asteroid")
        ore_group = ItemGroupFactory(id=462, category=asteroid_cat, name="Veldspar")
        raw_ore = ItemTypeFactory(
            name="Veldspar",
            group=ore_group,
            volume=10.0,
            packaged_volume=10.0,
        )
        compressed_ore = ItemTypeFactory(
            name="Compressed Veldspar",
            group=ore_group,
            volume=0.1,
            packaged_volume=0.1,
        )
        now = timezone.now()
        prices_cache = {
            raw_ore.id: ItemPrices(
                eve_type=raw_ore, buy=Decimal("100"), sell=Decimal("110"), updated=now
            ),
            compressed_ore.id: ItemPrices(
                eve_type=compressed_ore,
                buy=Decimal("100"),
                sell=Decimal("110"),
                updated=now,
            ),
        }
        appraisal_item = _janice_appraisal_item(
            eid=raw_ore.id, name=raw_ore.name, amount=10, top5_buy=100.0
        )

        # Direct helper check
        prog_raw_density = ProgramFactory(
            tax=0,
            price_dencity_modifier=True,
            price_dencity_treshold=500,
            price_dencity_tax=25,
            use_raw_ore_value=True,
            use_compressed_value=False,
            compression_price_dencity_modifier=False,
        )
        self.assertEqual(
            get_price_dencity_tax(prog_raw_density, Decimal("100"), Decimal("10")), 25
        )
        self.assertEqual(
            get_price_dencity_tax(prog_raw_density, Decimal("100"), Decimal("0.1")), 0
        )

        # With compression_price_dencity_modifier=False -> uses raw volume (10 m3) -> density 10 < 500 -> 25% tax
        prices_no_comp = get_item_prices(
            raw_ore, appraisal_item, prog_raw_density, prices_cache=prices_cache
        )
        vals_no_comp = get_item_values(raw_ore, prices_no_comp, prog_raw_density)
        self.assertEqual(vals_no_comp["normal"]["price_dencity_tax"], Decimal("25"))
        self.assertEqual(vals_no_comp["buy_value"], Decimal("750"))

        # With compression_price_dencity_modifier=True -> uses compressed volume (0.1 m3) -> density 1000 >= 500 -> 0% tax
        prog_comp_density = ProgramFactory(
            tax=0,
            price_dencity_modifier=True,
            price_dencity_treshold=500,
            price_dencity_tax=25,
            use_raw_ore_value=True,
            use_compressed_value=False,
            compression_price_dencity_modifier=True,
        )
        prices_comp = get_item_prices(
            raw_ore,
            appraisal_item,
            prog_comp_density,
            prices_cache=prices_cache,
            compressed_map={raw_ore.id: compressed_ore},
        )
        vals_comp = get_item_values(raw_ore, prices_comp, prog_comp_density)
        self.assertEqual(vals_comp["normal"]["price_dencity_tax"], Decimal("0"))
        self.assertEqual(vals_comp["buy_value"], Decimal("1000"))

    def test_get_item_buy_value_volume_zero_hauling_non_compressible_and_negative_net(
        self,
    ):
        asteroid_cat = ItemCategoryFactory(id=ASTEROID_CATEGORY_ID, name="Asteroid")
        ore_group = ItemGroupFactory(id=467, category=asteroid_cat, name="Gneiss")
        non_compressible_ore = ItemTypeFactory(
            name="Uncompressible Moon Rock",
            group=ore_group,
            volume=50.0,
            packaged_volume=50.0,
        )

        # Zero hauling fuel cost still computes contract_total_volume and handles
        # non-compressible ore when compression_price_dencity_modifier=True.
        program_no_haul = ProgramFactory(
            hauling_fuel_cost=0,
            compression_price_dencity_modifier=True,
            use_raw_ore_value=True,
            tax=0,
        )
        appraisal_item = _janice_appraisal_item(
            eid=non_compressible_ore.id,
            name=non_compressible_ore.name,
            amount=4,
            top5_buy=100.0,
        )
        item_prices = get_item_prices(
            non_compressible_ore,
            appraisal_item,
            program_no_haul,
            compressed_map={},
        )
        item_values = get_item_values(
            non_compressible_ore, item_prices, program_no_haul
        )
        buyback_data = [
            {
                "type_data": non_compressible_ore,
                "item_prices": item_prices,
                "item_values": item_values,
            }
        ]

        res_no_haul = get_item_buy_value(buyback_data, program_no_haul, donation=10)
        self.assertEqual(res_no_haul["contract_total_volume"], Decimal("200"))
        self.assertEqual(res_no_haul["total_hauling_cost"], Decimal("0"))
        self.assertEqual(res_no_haul["total_donation_amount"], Decimal("40"))
        self.assertEqual(res_no_haul["contract_net_total"], Decimal("360"))

        # High hauling cost + donation yields negative contract_net_total accurately
        program_high_haul = ProgramFactory(
            hauling_fuel_cost=10,
            compression_price_dencity_modifier=True,
            use_raw_ore_value=True,
            tax=0,
        )
        res_neg = get_item_buy_value(buyback_data, program_high_haul, donation=25)
        # total_all_items = 400, volume = 200 -> hauling = 2000, donation = 100 -> net = 400 - 2000 - 100 = -1700
        self.assertEqual(res_neg["contract_total_volume"], Decimal("200"))
        self.assertEqual(res_neg["total_hauling_cost"], Decimal("2000"))
        self.assertEqual(res_neg["total_donation_amount"], Decimal("100"))
        self.assertEqual(res_neg["contract_net_total"], Decimal("-1700"))


class TestPrefetchPricesForItems(TestCase):
    @patch("buybackprogram.helpers.fetch_bulk_prices")
    def test_normal_items_batch_fetch_accurate_buy_and_sell_from_pricer(
        self, mock_bulk
    ):
        trit = ItemTypeFactory(name="Tritanium")
        pyer = ItemTypeFactory(name="Pyerite")
        program = ProgramFactory()
        # Simulate Janice /appraisal bug where sellPrice5DayMedian equals buyPrice5DayMedian
        appraisal_items = [
            _janice_appraisal_item(
                eid=trit.id, name=trit.name, amount=100, top5_buy=4.0, top5_sell=4.0
            ),
            _janice_appraisal_item(
                eid=pyer.id, name=pyer.name, amount=50, top5_buy=10.0, top5_sell=10.0
            ),
        ]
        mock_bulk.return_value = {
            trit.id: (Decimal("4.00"), Decimal("5.00")),
            pyer.id: (Decimal("10.00"), Decimal("12.00")),
        }

        prices, compressed, materials, _ = prefetch_prices_for_items(
            appraisal_items, {trit.id: trit, pyer.id: pyer}, program
        )

        mock_bulk.assert_called_once()
        self.assertEqual(set(mock_bulk.call_args.args[0]), {trit.id, pyer.id})
        self.assertEqual(prices[trit.id].buy, Decimal("4.00"))
        self.assertEqual(prices[trit.id].sell, Decimal("5.00"))
        self.assertEqual(prices[pyer.id].sell, Decimal("12.00"))
        self.assertEqual(compressed, {})
        self.assertEqual(materials, {})
        self.assertTrue(ItemPrices.objects.filter(eve_type=trit).exists())

    @patch("buybackprogram.helpers.fetch_bulk_prices")
    def test_ore_items_batch_missing_pasted_compressed_and_material_prices_in_one_call(
        self, mock_bulk
    ):
        asteroid_cat = ItemCategoryFactory(id=ASTEROID_CATEGORY_ID, name="Asteroid")
        ore_group = ItemGroupFactory(id=462, category=asteroid_cat, name="Veldspar")
        raw_ore = ItemTypeFactory(name="Veldspar", group=ore_group, portion_size=100)
        compressed_ore = ItemTypeFactory(name="Compressed Veldspar", group=ore_group)
        trit = ItemTypeFactory(name="Tritanium")
        pyer = ItemTypeFactory(name="Pyerite")
        ItemTypeMaterialsFactory(
            item_type=raw_ore, material_item_type=trit, quantity=415
        )
        ItemTypeMaterialsFactory(
            item_type=raw_ore, material_item_type=pyer, quantity=100
        )

        # Pyerite has a fresh cached price, so it should NOT be requested from Janice
        ItemPricesFactory(
            eve_type=pyer,
            buy=Decimal("11.00"),
            sell=Decimal("13.00"),
            updated=timezone.now(),
        )
        # Tritanium has a stale cached price (beyond TTL), so it SHOULD be fetched
        ItemPricesFactory(
            eve_type=trit,
            buy=Decimal("1.00"),
            sell=Decimal("2.00"),
            updated=timezone.now() - dt.timedelta(hours=5),
        )

        mock_bulk.return_value = {
            raw_ore.id: (Decimal("14.00"), Decimal("16.00")),
            compressed_ore.id: (Decimal("150.00"), Decimal("160.00")),
            trit.id: (Decimal("4.50"), Decimal("5.00")),
        }

        program = ProgramFactory(
            use_compressed_value=True,
            use_refined_value=True,
            refining_rate=Decimal("80.00"),
        )
        appraisal_items = [
            _janice_appraisal_item(
                eid=raw_ore.id, name=raw_ore.name, amount=1000, top5_buy=14.0
            )
        ]

        prices, compressed, materials, _ = prefetch_prices_for_items(
            appraisal_items, {raw_ore.id: raw_ore}, program
        )

        mock_bulk.assert_called_once()
        requested_ids = set(mock_bulk.call_args.args[0])
        self.assertEqual(requested_ids, {raw_ore.id, compressed_ore.id, trit.id})
        self.assertEqual(compressed[raw_ore.id], compressed_ore)
        self.assertEqual(len(materials[raw_ore.id]), 2)
        self.assertEqual(prices[raw_ore.id].sell, Decimal("16.00"))
        self.assertEqual(prices[compressed_ore.id].buy, Decimal("150.00"))
        self.assertEqual(prices[trit.id].buy, Decimal("4.50"))
        self.assertEqual(prices[pyer.id].buy, Decimal("11.00"))


class TestPricingTasks(TestCase):
    @patch("buybackprogram.tasks.fetch_bulk_prices")
    def test_update_all_prices_updates_prices_and_purges_old_unlinked_trackings(
        self, mock_bulk
    ):
        item_1 = ItemTypeFactory(name="Tritanium")
        item_2 = ItemTypeFactory(name="Pyerite")
        price_1 = ItemPricesFactory(
            eve_type=item_1, buy=Decimal("1.00"), sell=Decimal("2.00")
        )
        price_2 = ItemPricesFactory(
            eve_type=item_2, buy=Decimal("3.00"), sell=Decimal("4.00")
        )
        mock_bulk.return_value = {
            item_1.id: (Decimal("5.50"), Decimal("6.25")),
            # item_2 omitted -> expected 0
        }

        old_unlinked = TrackingFactory(
            contract=None,
            created_at=timezone.now() - dt.timedelta(hours=100),
        )
        recent_unlinked = TrackingFactory(
            contract=None,
            created_at=timezone.now() - dt.timedelta(hours=1),
        )
        old_linked = TrackingFactory(
            contract=ContractFactory(),
            created_at=timezone.now() - dt.timedelta(hours=100),
        )

        update_all_prices()

        price_1.refresh_from_db()
        price_2.refresh_from_db()
        self.assertEqual(price_1.buy, Decimal("5.50"))
        self.assertEqual(price_1.sell, Decimal("6.25"))
        self.assertEqual(price_2.buy, Decimal("0.00"))
        self.assertEqual(price_2.sell, Decimal("0.00"))

        self.assertFalse(Tracking.objects.filter(pk=old_unlinked.pk).exists())
        self.assertTrue(Tracking.objects.filter(pk=recent_unlinked.pk).exists())
        self.assertTrue(Tracking.objects.filter(pk=old_linked.pk).exists())

    @patch("buybackprogram.tasks.fetch_bulk_prices")
    def test_update_all_prices_does_not_wipe_prices_on_janice_error_and_still_purges(
        self, mock_bulk
    ):
        item = ItemTypeFactory(name="Mexallon")
        price = ItemPricesFactory(
            eve_type=item, buy=Decimal("42.50"), sell=Decimal("49.00")
        )
        mock_bulk.side_effect = JaniceApiError("Janice is down")

        old_unlinked = TrackingFactory(
            contract=None,
            created_at=timezone.now() - dt.timedelta(hours=100),
        )

        update_all_prices()

        price.refresh_from_db()
        self.assertEqual(price.buy, Decimal("42.50"))
        self.assertEqual(price.sell, Decimal("49.00"))
        self.assertFalse(Tracking.objects.filter(pk=old_unlinked.pk).exists())

    @override_settings(STATIC_ROOT=None)
    def test_update_program_performance_multiplies_unit_price_and_handles_nulls(self):
        cache.clear()
        program = ProgramFactory()
        group = ItemGroupFactory(name="Minerals")
        trit = ItemTypeFactory(name="Tritanium", group=group)

        issued = timezone.now().replace(day=10, hour=12, minute=0, second=0)
        contract = ContractFactory(
            status="finished",
            price=Decimal("50000"),
            date_issued=issued,
            date_completed=None,
        )
        tracking = TrackingFactory(
            program=program,
            contract=contract,
            donation=None,
        )
        TrackingItemFactory(
            tracking=tracking,
            eve_type=trit,
            buy_value=Decimal("5.00"),
            quantity=10_000,
        )

        update_program_performance()

        cached = cache.get(f"buybackprogram:performance:{program.pk}")
        self.assertIsNotNone(cached)

        stats = json.loads(cached["stats"])
        # 5.00 * 10000 = 50000 ISK
        self.assertEqual(stats["items"]["Tritanium"][0], ["Tritanium", 50000.0])
        self.assertEqual(stats["items"]["Tritanium"][1], ["Tritanium", 10000.0])
        self.assertEqual(stats["categories"]["Minerals"][0], ["Minerals", 50000.0])
        self.assertEqual(stats["donations"]["all"][0], ["Donations", 0.0])
        self.assertEqual(stats["donations"]["all"][1], ["Donation count", 0.0])

        export_rows = json.loads(cached["export"])
        # Header + 1 item row
        self.assertEqual(len(export_rows), 2)
        self.assertEqual(export_rows[1][2], "")  # date_completed=None -> ""
        self.assertEqual(export_rows[1][8], "10000")
        self.assertEqual(export_rows[1][9], "50000.00")
