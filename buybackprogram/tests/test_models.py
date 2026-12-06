import datetime as dt
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app_utils.testing import NoSocketsTestCase

from django.db import IntegrityError
from django.test import TestCase
from django.utils import timezone
from esi.models import Token

from buybackprogram.models import (
    Contract,
    ContractNotification,
    EveEntity,
    Owner,
    UserSettings,
)

from .testdata.factories import (
    ContractFactory,
    ContractItemFactory,
    ContractNotificationFactory,
    EsiContractFactory,
    EsiContractItemFactory,
    EveEntityCharacterFactory,
    ItemPricesFactory,
    ItemTypeFactory,
    LocationFactory,
    NPCStationFactory,
    OwnerFactory,
    ProgramFactory,
    ProgramItemFactory,
    TrackingFactory,
    TrackingItemFactory,
    UserIssuerFactory,
    UserProjectManagerFactory,
    UserSettingsFactory,
)

MODULE_PATH = "buybackprogram.models"


def _make_esi_contract(**kwargs) -> SimpleNamespace:
    return SimpleNamespace(**EsiContractFactory(**kwargs))


def _make_esi_contract_item(**kwargs) -> SimpleNamespace:
    return SimpleNamespace(**EsiContractItemFactory(**kwargs))


def _configure_contract_esi_mock(
    mock_esi,
    *,
    char_contracts=None,
    corp_contracts=None,
    char_items_by_contract=None,
    corp_items_by_contract=None,
):
    char_contracts = list(char_contracts or [])
    corp_contracts = list(corp_contracts or [])
    char_items_by_contract = dict(char_items_by_contract or {})
    corp_items_by_contract = dict(corp_items_by_contract or {})

    mock_esi.client.Contracts.GetCharactersCharacterIdContracts.return_value.results.return_value = (
        char_contracts
    )
    mock_esi.client.Contracts.GetCorporationsCorporationIdContracts.return_value.results.return_value = (
        corp_contracts
    )

    def _get_char_items(character_id, contract_id, token):
        op = MagicMock()
        op.results.return_value = char_items_by_contract.get(contract_id, [])
        return op

    def _get_corp_items(corporation_id, contract_id, token):
        op = MagicMock()
        op.results.return_value = corp_items_by_contract.get(contract_id, [])
        return op

    mock_esi.client.Contracts.GetCharactersCharacterIdContractsContractIdItems.side_effect = (
        _get_char_items
    )
    mock_esi.client.Contracts.GetCorporationsCorporationIdContractsContractIdItems.side_effect = (
        _get_corp_items
    )


class TestOwners(NoSocketsTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.project_manager = UserProjectManagerFactory()

    def test_should_have_str_method(self):
        obj = OwnerFactory(user=self.project_manager)
        self.assertIsInstance(str(obj), str)

    def test_token_returns_insufficient_permissions_without_manage_programs(self):
        regular_user = UserIssuerFactory()
        owner = OwnerFactory(user=regular_user)

        token, error = owner.token(["esi-contracts.read_character_contracts.v1"])

        self.assertIsNone(token)
        self.assertEqual(error, Owner.ERROR_INSUFFICIENT_PERMISSIONS)

    def test_token_returns_valid_token_when_authorized(self):
        owner = OwnerFactory(user=self.project_manager)

        token, error = owner.token(["esi-contracts.read_character_contracts.v1"])

        self.assertIsInstance(token, Token)
        self.assertIsNone(error)

    def test_token_returns_invalid_when_missing_required_scope(self):
        owner = OwnerFactory(user=self.project_manager)

        token, error = owner.token(["esi-wallet.read_character_wallet.v1"])

        self.assertIsNone(token)
        self.assertEqual(error, Owner.ERROR_TOKEN_INVALID)


@patch(MODULE_PATH + ".send_message_to_discord_channel")
@patch(MODULE_PATH + ".send_user_notification")
@patch(MODULE_PATH + ".Owner._get_location_name")
@patch(MODULE_PATH + ".esi")
class TestOwnersUpdateContractFromEsi(NoSocketsTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.project_manager = UserProjectManagerFactory()

    def test_should_create_new_contract_and_ignore_non_item_exchange(
        self,
        mock_esi,
        mock_get_location_name,
        mock_send_user_notification,
        mock_send_channel,
    ):
        tracking_number = "aa-bbp-NEW001"
        eve_type = ItemTypeFactory(name="Pyerite")
        owner = OwnerFactory(user=self.project_manager)
        issuer = EveEntityCharacterFactory()

        valid_contract = _make_esi_contract(
            title=tracking_number,
            issuer_id=issuer.id,
            price=100_000,
            type="item_exchange",
        )
        courier_contract = _make_esi_contract(
            title=tracking_number,
            issuer_id=issuer.id,
            price=None,
            type="courier",
        )
        none_price_contract = _make_esi_contract(
            title="aa-bbp-NOPRICE",
            issuer_id=issuer.id,
            price=None,
            type="item_exchange",
        )
        esi_item = _make_esi_contract_item(type_id=eve_type.id, quantity=50)

        _configure_contract_esi_mock(
            mock_esi,
            char_contracts=[courier_contract, none_price_contract, valid_contract],
            char_items_by_contract={valid_contract.contract_id: [esi_item]},
        )

        program = ProgramFactory(owner=owner)
        tracking = TrackingFactory(
            program=program,
            tracking_number=tracking_number,
            net_price=Decimal("100000"),
        )
        TrackingItemFactory(tracking=tracking, eve_type=eve_type, quantity=50)
        mock_get_location_name.return_value = "Jita 4-4"

        owner.update_contracts_esi()

        self.assertEqual(Contract.objects.count(), 1)
        contract = Contract.objects.get(contract_id=valid_contract.contract_id)
        self.assertEqual(contract.title, tracking_number)
        self.assertEqual(contract.location_name, "Jita 4-4")
        self.assertEqual(contract.contractitem_set.count(), 1)
        item = contract.contractitem_set.first()
        self.assertEqual(item.eve_type_id, eve_type.id)
        self.assertEqual(item.quantity, 50)

        tracking.refresh_from_db()
        self.assertEqual(tracking.contract, contract)

    def test_should_create_new_corporation_contract(
        self,
        mock_esi,
        mock_get_location_name,
        mock_send_user_notification,
        mock_send_channel,
    ):
        tracking_number = "aa-bbp-CORP01"
        eve_type = ItemTypeFactory(name="Tritanium")
        owner = OwnerFactory(user=self.project_manager)
        issuer = EveEntityCharacterFactory()

        corp_contract = _make_esi_contract(
            title=tracking_number,
            issuer_id=issuer.id,
            assignee_id=owner.corporation.corporation_id,
            for_corporation=True,
            price=50_000,
            type="item_exchange",
        )
        esi_item = _make_esi_contract_item(type_id=eve_type.id, quantity=200)

        _configure_contract_esi_mock(
            mock_esi,
            corp_contracts=[corp_contract],
            corp_items_by_contract={corp_contract.contract_id: [esi_item]},
        )

        program = ProgramFactory(owner=owner, is_corporation=True)
        tracking = TrackingFactory(
            program=program,
            tracking_number=tracking_number,
            net_price=Decimal("50000"),
        )
        TrackingItemFactory(tracking=tracking, eve_type=eve_type, quantity=200)
        mock_get_location_name.return_value = "Corp Keepstar"

        owner.update_contracts_esi()

        self.assertEqual(Contract.objects.count(), 1)
        contract = Contract.objects.first()
        self.assertEqual(contract.contract_id, corp_contract.contract_id)
        self.assertEqual(contract.contractitem_set.count(), 1)
        mock_esi.client.Contracts.GetCorporationsCorporationIdContractsContractIdItems.assert_called_once()

    def test_should_handle_none_contract_title_safely(
        self,
        mock_esi,
        mock_get_location_name,
        mock_send_user_notification,
        mock_send_channel,
    ):
        owner = OwnerFactory(user=self.project_manager)
        issuer = EveEntityCharacterFactory()
        untitled_contract = _make_esi_contract(
            title=None,
            issuer_id=issuer.id,
            price=10_000,
            type="item_exchange",
        )
        _configure_contract_esi_mock(mock_esi, char_contracts=[untitled_contract])
        program = ProgramFactory(owner=owner)
        TrackingFactory(program=program, tracking_number="aa-bbp-TITLE1")
        mock_get_location_name.return_value = "Unknown"

        owner.update_contracts_esi()

        self.assertEqual(Contract.objects.count(), 0)

    def test_should_scope_to_owners_trackings_only(
        self,
        mock_esi,
        mock_get_location_name,
        mock_send_user_notification,
        mock_send_channel,
    ):
        tracking_number = "aa-bbp-OTHER1"
        owner_a = OwnerFactory(user=self.project_manager)
        other_manager = UserProjectManagerFactory()
        owner_b = OwnerFactory(user=other_manager)
        issuer = EveEntityCharacterFactory()

        esi_contract = _make_esi_contract(
            title=tracking_number,
            issuer_id=issuer.id,
            price=25_000,
            type="item_exchange",
        )
        _configure_contract_esi_mock(mock_esi, char_contracts=[esi_contract])

        other_program = ProgramFactory(owner=owner_b)
        other_tracking = TrackingFactory(
            program=other_program,
            tracking_number=tracking_number,
            net_price=Decimal("25000"),
        )
        mock_get_location_name.return_value = "Unknown"

        with patch(MODULE_PATH + ".BUYBACKPROGRAM_TRACK_PREFILL_CONTRACTS", False):
            owner_a.update_contracts_esi()

        other_tracking.refresh_from_db()
        self.assertIsNone(other_tracking.contract)
        self.assertEqual(Contract.objects.count(), 0)

    def test_should_aggregate_duplicate_stacks_without_item_mismatch(
        self,
        mock_esi,
        mock_get_location_name,
        mock_send_user_notification,
        mock_send_channel,
    ):
        tracking_number = "aa-bbp-STACK1"
        eve_type = ItemTypeFactory(name="Mexallon")
        owner = OwnerFactory(user=self.project_manager)
        issuer = EveEntityCharacterFactory()

        esi_contract = _make_esi_contract(
            title=tracking_number,
            issuer_id=issuer.id,
            price=100_000,
            type="item_exchange",
        )
        stack_1 = _make_esi_contract_item(type_id=eve_type.id, quantity=40)
        stack_2 = _make_esi_contract_item(type_id=eve_type.id, quantity=60)
        _configure_contract_esi_mock(
            mock_esi,
            char_contracts=[esi_contract],
            char_items_by_contract={esi_contract.contract_id: [stack_1, stack_2]},
        )

        program = ProgramFactory(owner=owner)
        tracking = TrackingFactory(
            program=program,
            tracking_number=tracking_number,
            net_price=Decimal("100000"),
        )
        TrackingItemFactory(tracking=tracking, eve_type=eve_type, quantity=100)
        mock_get_location_name.return_value = "Unknown"

        owner.update_contracts_esi()

        contract = Contract.objects.get(contract_id=esi_contract.contract_id)
        self.assertEqual(contract.contractitem_set.count(), 2)
        headers = list(
            ContractNotification.objects.filter(contract=contract).values_list(
                "header", flat=True
            )
        )
        self.assertNotIn("Item mismatch", headers)

    def test_should_flag_item_mismatch_when_aggregated_quantities_differ(
        self,
        mock_esi,
        mock_get_location_name,
        mock_send_user_notification,
        mock_send_channel,
    ):
        tracking_number = "aa-bbp-MISM01"
        eve_type = ItemTypeFactory(name="Mexallon")
        owner = OwnerFactory(user=self.project_manager)
        issuer = EveEntityCharacterFactory()

        esi_contract = _make_esi_contract(
            title=tracking_number,
            issuer_id=issuer.id,
            price=100_000,
            type="item_exchange",
        )
        esi_item = _make_esi_contract_item(type_id=eve_type.id, quantity=50)
        _configure_contract_esi_mock(
            mock_esi,
            char_contracts=[esi_contract],
            char_items_by_contract={esi_contract.contract_id: [esi_item]},
        )

        program = ProgramFactory(owner=owner)
        tracking = TrackingFactory(
            program=program,
            tracking_number=tracking_number,
            net_price=Decimal("100000"),
        )
        TrackingItemFactory(tracking=tracking, eve_type=eve_type, quantity=100)
        mock_get_location_name.return_value = "Unknown"

        owner.update_contracts_esi()

        contract = Contract.objects.get(contract_id=esi_contract.contract_id)
        mismatch = ContractNotification.objects.filter(
            contract=contract, header="Item mismatch"
        ).first()
        self.assertIsNotNone(mismatch)
        self.assertEqual(mismatch.color, "red")

    def test_should_exclude_requested_items_and_add_warning(
        self,
        mock_esi,
        mock_get_location_name,
        mock_send_user_notification,
        mock_send_channel,
    ):
        tracking_number = "aa-bbp-REQ001"
        offered_type = ItemTypeFactory(name="Isogen")
        requested_type = ItemTypeFactory(name="PLEX")
        owner = OwnerFactory(user=self.project_manager)
        issuer = EveEntityCharacterFactory()

        esi_contract = _make_esi_contract(
            title=tracking_number,
            issuer_id=issuer.id,
            price=100_000,
            type="item_exchange",
        )
        included_item = _make_esi_contract_item(
            type_id=offered_type.id, quantity=10, is_included=True
        )
        requested_item = _make_esi_contract_item(
            type_id=requested_type.id, quantity=5, is_included=False
        )
        _configure_contract_esi_mock(
            mock_esi,
            char_contracts=[esi_contract],
            char_items_by_contract={
                esi_contract.contract_id: [included_item, requested_item]
            },
        )

        program = ProgramFactory(owner=owner)
        tracking = TrackingFactory(
            program=program,
            tracking_number=tracking_number,
            net_price=Decimal("100000"),
        )
        TrackingItemFactory(tracking=tracking, eve_type=offered_type, quantity=10)
        mock_get_location_name.return_value = "Unknown"

        owner.update_contracts_esi()

        contract = Contract.objects.get(contract_id=esi_contract.contract_id)
        saved_type_ids = list(
            contract.contractitem_set.values_list("eve_type_id", flat=True)
        )
        self.assertEqual(saved_type_ids, [offered_type.id])

        requested_note = ContractNotification.objects.filter(
            contract=contract, header="Requested items"
        ).first()
        self.assertIsNotNone(requested_note)
        self.assertEqual(requested_note.color, "red")

    def test_negative_net_price_with_positive_contract_price_warns_high_ask(
        self,
        mock_esi,
        mock_get_location_name,
        mock_send_user_notification,
        mock_send_channel,
    ):
        tracking_number = "aa-bbp-NEG001"
        eve_type = ItemTypeFactory(name="Nocxium")
        owner = OwnerFactory(user=self.project_manager)
        issuer = EveEntityCharacterFactory()

        esi_contract = _make_esi_contract(
            title=tracking_number,
            issuer_id=issuer.id,
            price=10_000,
            type="item_exchange",
        )
        esi_item = _make_esi_contract_item(type_id=eve_type.id, quantity=5)
        _configure_contract_esi_mock(
            mock_esi,
            char_contracts=[esi_contract],
            char_items_by_contract={esi_contract.contract_id: [esi_item]},
        )

        program = ProgramFactory(owner=owner)
        tracking = TrackingFactory(
            program=program,
            tracking_number=tracking_number,
            net_price=Decimal("-50000"),
        )
        TrackingItemFactory(tracking=tracking, eve_type=eve_type, quantity=5)
        mock_get_location_name.return_value = "Unknown"

        owner.update_contracts_esi()

        contract = Contract.objects.get(contract_id=esi_contract.contract_id)
        high_ask = ContractNotification.objects.filter(
            contract=contract, header="High ask price"
        ).first()
        self.assertIsNotNone(high_ask)
        self.assertEqual(high_ask.color, "red")

    def test_negative_net_price_with_zero_contract_price_has_no_price_warning(
        self,
        mock_esi,
        mock_get_location_name,
        mock_send_user_notification,
        mock_send_channel,
    ):
        tracking_number = "aa-bbp-NEG002"
        eve_type = ItemTypeFactory(name="Zydrine")
        owner = OwnerFactory(user=self.project_manager)
        issuer = EveEntityCharacterFactory()

        esi_contract = _make_esi_contract(
            title=tracking_number,
            issuer_id=issuer.id,
            price=0,
            type="item_exchange",
        )
        esi_item = _make_esi_contract_item(type_id=eve_type.id, quantity=5)
        _configure_contract_esi_mock(
            mock_esi,
            char_contracts=[esi_contract],
            char_items_by_contract={esi_contract.contract_id: [esi_item]},
        )

        program = ProgramFactory(owner=owner)
        tracking = TrackingFactory(
            program=program,
            tracking_number=tracking_number,
            net_price=Decimal("-50000"),
        )
        TrackingItemFactory(tracking=tracking, eve_type=eve_type, quantity=5)
        mock_get_location_name.return_value = "Unknown"

        owner.update_contracts_esi()

        contract = Contract.objects.get(contract_id=esi_contract.contract_id)
        headers = list(
            ContractNotification.objects.filter(contract=contract).values_list(
                "header", flat=True
            )
        )
        self.assertNotIn("High ask price", headers)
        self.assertNotIn("Low ask price", headers)

    def test_should_update_existing_contract_and_notify_creating_user_settings(
        self,
        mock_esi,
        mock_get_location_name,
        mock_send_user_notification,
        mock_send_channel,
    ):
        tracking_number = "aa-bbp-FIN001"
        eve_type = ItemTypeFactory(name="Megacyte")
        owner = OwnerFactory(user=self.project_manager)
        issuer = EveEntityCharacterFactory()
        contract = ContractFactory(
            title=tracking_number, issuer_id=issuer.id, status="outstanding"
        )
        esi_contract = _make_esi_contract(
            contract_id=contract.contract_id,
            title=tracking_number,
            issuer_id=issuer.id,
            status="finished",
            date_completed=timezone.now(),
        )
        _configure_contract_esi_mock(mock_esi, char_contracts=[esi_contract])

        program = ProgramFactory(owner=owner)
        tracking = TrackingFactory(
            program=program,
            contract=contract,
            tracking_number=tracking_number,
        )
        TrackingItemFactory(tracking=tracking, eve_type=eve_type)
        # Deliberately do NOT pre-create UserSettings for tracking.issuer_user
        self.assertFalse(
            UserSettings.objects.filter(user=tracking.issuer_user).exists()
        )
        mock_get_location_name.return_value = "Unknown"

        owner.update_contracts_esi()

        contract.refresh_from_db()
        self.assertEqual(contract.status, "finished")
        self.assertTrue(UserSettings.objects.filter(user=tracking.issuer_user).exists())
        mock_send_user_notification.assert_called_once()
        call_kwargs = mock_send_user_notification.call_args.kwargs
        self.assertEqual(call_kwargs["user"], tracking.issuer_user)
        self.assertEqual(call_kwargs["level"], "success")
        self.assertIn("accepted", call_kwargs["message"]["title"])

    def test_should_suppress_notification_when_user_disabled_notifications(
        self,
        mock_esi,
        mock_get_location_name,
        mock_send_user_notification,
        mock_send_channel,
    ):
        tracking_number = "aa-bbp-FIN002"
        owner = OwnerFactory(user=self.project_manager)
        issuer = EveEntityCharacterFactory()
        contract = ContractFactory(
            title=tracking_number, issuer_id=issuer.id, status="outstanding"
        )
        esi_contract = _make_esi_contract(
            contract_id=contract.contract_id,
            title=tracking_number,
            issuer_id=issuer.id,
            status="finished",
            date_completed=timezone.now(),
        )
        _configure_contract_esi_mock(mock_esi, char_contracts=[esi_contract])

        program = ProgramFactory(owner=owner)
        tracking = TrackingFactory(
            program=program, contract=contract, tracking_number=tracking_number
        )
        UserSettingsFactory(user=tracking.issuer_user, disable_notifications=True)
        mock_get_location_name.return_value = "Unknown"

        owner.update_contracts_esi()

        contract.refresh_from_db()
        self.assertEqual(contract.status, "finished")
        mock_send_user_notification.assert_not_called()

    def test_should_disable_etag_on_contract_and_item_esi_requests(
        self,
        mock_esi,
        mock_get_location_name,
        mock_send_user_notification,
        mock_send_channel,
    ):
        eve_type = ItemTypeFactory(name="Zydrine")
        owner = OwnerFactory(user=self.project_manager)
        issuer = EveEntityCharacterFactory()

        tracked_char = _make_esi_contract(
            title="aa-bbp-ETAG01",
            issuer_id=issuer.id,
            price=10_000,
            type="item_exchange",
        )
        tracked_corp = _make_esi_contract(
            title="aa-bbp-ETAG02",
            issuer_id=issuer.id,
            assignee_id=owner.corporation.corporation_id,
            for_corporation=True,
            price=20_000,
            type="item_exchange",
        )
        untracked_char = _make_esi_contract(
            title="aa-bbp-UNTRACKED1",
            issuer_id=issuer.id,
            price=30_000,
            type="item_exchange",
        )
        untracked_corp = _make_esi_contract(
            title="aa-bbp-UNTRACKED2",
            issuer_id=issuer.id,
            assignee_id=owner.corporation.corporation_id,
            for_corporation=True,
            price=40_000,
            type="item_exchange",
        )
        esi_item = _make_esi_contract_item(type_id=eve_type.id, quantity=10)

        char_item_ops = []
        corp_item_ops = []

        def _get_char_items(character_id, contract_id, token):
            op = MagicMock()
            op.results.return_value = [esi_item]
            char_item_ops.append(op)
            return op

        def _get_corp_items(corporation_id, contract_id, token):
            op = MagicMock()
            op.results.return_value = [esi_item]
            corp_item_ops.append(op)
            return op

        mock_esi.client.Contracts.GetCharactersCharacterIdContracts.return_value.results.return_value = [
            tracked_char,
            untracked_char,
        ]
        mock_esi.client.Contracts.GetCorporationsCorporationIdContracts.return_value.results.return_value = [
            tracked_corp,
            untracked_corp,
        ]
        mock_esi.client.Contracts.GetCharactersCharacterIdContractsContractIdItems.side_effect = (
            _get_char_items
        )
        mock_esi.client.Contracts.GetCorporationsCorporationIdContractsContractIdItems.side_effect = (
            _get_corp_items
        )

        program = ProgramFactory(owner=owner)
        TrackingFactory(program=program, tracking_number="aa-bbp-ETAG01")
        TrackingFactory(program=program, tracking_number="aa-bbp-ETAG02")
        mock_get_location_name.return_value = "Jita 4-4"

        owner.update_contracts_esi()

        mock_esi.client.Contracts.GetCharactersCharacterIdContracts.return_value.results.assert_called_once_with(
            use_etag=False
        )
        mock_esi.client.Contracts.GetCorporationsCorporationIdContracts.return_value.results.assert_called_once_with(
            use_etag=False
        )
        self.assertEqual(len(char_item_ops), 2)
        self.assertEqual(len(corp_item_ops), 2)
        for op in char_item_ops + corp_item_ops:
            op.results.assert_called_once_with(use_etag=False)


@patch(MODULE_PATH + ".esi")
class TestOwnerGetLocationName(NoSocketsTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.owner = OwnerFactory()

    def test_should_return_name_for_npc_station(self, mock_esi):
        station = NPCStationFactory(
            id=60003760, name="Jita IV - Moon 4 - Caldari Navy Assembly Plant"
        )

        result = self.owner._get_location_name(structid=station.id)

        self.assertEqual(result, station.name)
        mock_esi.client.Universe.GetUniverseStructuresStructureId.assert_not_called()

    def test_should_return_unknown_for_missing_npc_station(self, mock_esi):
        result = self.owner._get_location_name(structid=60009999)

        self.assertEqual(result, "Unknown")
        mock_esi.client.Universe.GetUniverseStructuresStructureId.assert_not_called()

    def test_should_return_unknown_when_structid_is_none(self, mock_esi):
        result = self.owner._get_location_name(structid=None)

        self.assertEqual(result, "Unknown")
        mock_esi.client.Universe.GetUniverseStructuresStructureId.assert_not_called()

    def test_should_return_name_for_structure(self, mock_esi):
        mock_esi.client.Universe.GetUniverseStructuresStructureId.return_value.result.return_value = SimpleNamespace(
            name="My structure"
        )

        result = self.owner._get_location_name(structid=1_000_000_001)

        self.assertEqual(result, "My structure")
        mock_esi.client.Universe.GetUniverseStructuresStructureId.assert_called_once()
        mock_esi.client.Universe.GetUniverseStructuresStructureId.return_value.result.assert_called_once_with(
            use_etag=False
        )

    def test_should_return_unknown_when_structure_endpoint_errors(self, mock_esi):
        mock_esi.client.Universe.GetUniverseStructuresStructureId.return_value.result.side_effect = OSError(
            "ESI unavailable"
        )

        result = self.owner._get_location_name(structid=1_000_000_001)

        self.assertEqual(result, "Unknown")


class TestLocations(TestCase):
    def test_should_have_str_method(self):
        obj = LocationFactory()
        self.assertIsInstance(str(obj), str)

    def test_str_and_display_name_when_solar_system_is_none(self):
        obj = LocationFactory(
            eve_solar_system=None,
            name="Fortizar Alpha",
            structure_id=1029384756,
        )

        self.assertEqual(str(obj), "Unknown | Fortizar Alpha, ID: 1029384756")
        self.assertEqual(obj.location_display_name, "Unknown: Fortizar Alpha")


@patch(MODULE_PATH + ".esi")
class TestEveEntityManager(NoSocketsTestCase):
    def test_get_or_create_esi_creates_from_esi(self, mock_esi):
        mock_esi.client.Universe.PostUniverseNames.return_value.results.return_value = (
            [SimpleNamespace(id=2112000001, name="Pilot One", category="character")],
            SimpleNamespace(status_code=200),
        )

        entity = EveEntity.objects.get_or_create_esi(2112000001)

        self.assertEqual(entity.id, 2112000001)
        self.assertEqual(entity.name, "Pilot One")
        self.assertTrue(EveEntity.objects.filter(id=2112000001).exists())
        mock_esi.client.Universe.PostUniverseNames.return_value.results.assert_called_once_with(
            use_etag=False, return_response=True
        )

    def test_get_or_create_esi_fallback_when_esi_returns_empty(self, mock_esi):
        mock_esi.client.Universe.PostUniverseNames.return_value.results.return_value = (
            [],
            SimpleNamespace(status_code=200),
        )

        entity = EveEntity.objects.get_or_create_esi(2112000002)

        self.assertEqual(entity.id, 2112000002)
        self.assertEqual(entity.name, "Unknown (2112000002)")
        self.assertEqual(entity.category, EveEntity.Category.CHARACTER)

    def test_get_or_create_esi_fallback_when_esi_returns_304(self, mock_esi):
        mock_esi.client.Universe.PostUniverseNames.return_value.results.return_value = (
            [],
            SimpleNamespace(status_code=304),
        )

        entity = EveEntity.objects.get_or_create_esi(2112000003)

        self.assertEqual(entity.id, 2112000003)
        self.assertEqual(entity.name, "Unknown (2112000003)")
        self.assertFalse(EveEntity.objects.filter(id=2112000003).exists())


class TestProgram(TestCase):
    def test_should_have_str_method(self):
        obj = ProgramFactory()
        self.assertIsInstance(str(obj), str)


class TestProgramItem(TestCase):
    def test_should_have_str_method(self):
        obj = ProgramItemFactory()
        self.assertIsInstance(str(obj), str)


class TestItemPrices(TestCase):
    def test_should_have_str_method(self):
        obj = ItemPricesFactory()
        self.assertIsInstance(str(obj), str)


class TestContracts(TestCase):
    def test_should_have_str_method(self):
        obj = ContractFactory()
        self.assertIsInstance(str(obj), str)

    def test_contract_id_should_be_unique(self):
        contract = ContractFactory()
        with self.assertRaises(IntegrityError):
            ContractFactory(contract_id=contract.contract_id)


class TestContractItems(TestCase):
    def test_should_have_str_method(self):
        obj = ContractItemFactory()
        self.assertIsInstance(str(obj), str)


class TestContractNotifications(TestCase):
    def test_should_have_str_method(self):
        obj = ContractNotificationFactory()
        self.assertIsInstance(str(obj), str)


class TestTrackings(TestCase):
    def test_should_have_str_method(self):
        obj = TrackingFactory()
        self.assertIsInstance(str(obj), str)


class TestTrackingItems(TestCase):
    def test_should_have_str_method(self):
        obj = TrackingItemFactory()
        self.assertIsInstance(str(obj), str)


class TestUnusedHelperTimestampSanity(TestCase):
    def test_contract_factory_date_fields(self):
        contract = ContractFactory(date_expired=timezone.now() + dt.timedelta(days=5))
        self.assertIsNotNone(contract.date_expired)
