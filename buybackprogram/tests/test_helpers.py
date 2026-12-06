from decimal import Decimal

from django.test import TestCase

from buybackprogram.helpers import (
    get_item_tax,
    get_tracking_number,
    has_buy_price,
    item_missing,
)
from buybackprogram.models import TrackingItem

from .testdata.factories import (
    ItemTypeFactory,
    ProgramFactory,
    ProgramItemFactory,
    UserIssuerFactory,
)


class TestHelpers(TestCase):
    def test_should_create_tracking_when_first(self):
        user = UserIssuerFactory()
        program = ProgramFactory()
        additional_notes = "Test note"
        contract_net_prices = {
            "total_all_items_raw": 1,
            "total_all_items": 1,
            "total_tax_amount": 1,
            "total_donation_amount": 1,
            "hauling_cost": 0,
            "total_hauling_cost": 0,
            "contract_net_total": 1,
        }

        tracking = get_tracking_number(
            user, program, None, [], contract_net_prices, additional_notes
        )

        self.assertEqual(tracking.program, program)
        self.assertEqual(tracking.issuer_user, user)
        self.assertEqual(tracking.additional_notes, "Test note")
        self.assertTrue(tracking.tracking_number.startswith("aa-bbp-"))

    def test_get_tracking_number_creates_items_for_priced_entries_only(self):
        user = UserIssuerFactory()
        program = ProgramFactory()
        accepted_type = ItemTypeFactory(name="Tritanium")
        disallowed_type = ItemTypeFactory(name="Disallowed Item")

        buyback_data = [
            {
                "type_data": accepted_type,
                "item_prices": {
                    "raw_prices": {"raw_price_used": True},
                    "material_prices": False,
                    "compression_prices": False,
                    "npc_prices": False,
                },
                "item_values": {
                    "unit_value": Decimal("4.50"),
                    "quantity": 1000,
                },
            },
            {
                "type_data": disallowed_type,
                "item_prices": {
                    "raw_prices": False,
                    "material_prices": False,
                    "compression_prices": False,
                    "npc_prices": False,
                },
                "item_values": {
                    "unit_value": Decimal("0"),
                    "quantity": 5,
                },
            },
            {
                "type_data": None,
                "item_prices": {
                    "raw_prices": False,
                    "material_prices": False,
                    "compression_prices": False,
                    "npc_prices": False,
                },
                "item_values": item_missing("Unknown Thing", 2),
            },
        ]
        contract_price_data = {
            "total_all_items_raw": Decimal("5000"),
            "total_all_items": Decimal("4500"),
            "total_tax_amount": Decimal("500"),
            "total_donation_amount": Decimal("0"),
            "hauling_cost": Decimal("0"),
            "total_hauling_cost": Decimal("0"),
            "contract_net_total": Decimal("4500"),
        }

        tracking = get_tracking_number(
            user, program, 0, buyback_data, contract_price_data, None
        )

        items = list(TrackingItem.objects.filter(tracking=tracking))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].eve_type, accepted_type)
        self.assertEqual(items[0].buy_value, Decimal("4.50"))
        self.assertEqual(items[0].quantity, 1000)
        self.assertEqual(tracking.additional_notes, "")

    def test_get_item_tax_uses_map_or_database(self):
        program = ProgramFactory()
        item_type = ItemTypeFactory()
        program_item = ProgramItemFactory(
            program=program, item_type=item_type, item_tax=7
        )
        other_type = ItemTypeFactory()

        self.assertEqual(get_item_tax(program, item_type.id), 7)
        self.assertEqual(get_item_tax(program, other_type.id), 0)
        self.assertEqual(
            get_item_tax(
                program, item_type.id, program_items_map={item_type.id: program_item}
            ),
            7,
        )
        self.assertEqual(get_item_tax(program, item_type.id, program_items_map={}), 0)

    def test_has_buy_price_respects_variant_flags(self):
        self.assertFalse(
            has_buy_price(
                {
                    "raw_prices": {"raw_price_used": False},
                    "material_prices": False,
                    "compression_prices": {"compressed_price_used": False},
                    "npc_prices": False,
                }
            )
        )
        self.assertTrue(
            has_buy_price(
                {
                    "raw_prices": {"raw_price_used": False},
                    "material_prices": False,
                    "compression_prices": {"compressed_price_used": True},
                    "npc_prices": False,
                }
            )
        )
        self.assertTrue(
            has_buy_price(
                {
                    "raw_prices": False,
                    "material_prices": False,
                    "compression_prices": False,
                    "npc_prices": {"id": 1, "buy": Decimal("100")},
                }
            )
        )
