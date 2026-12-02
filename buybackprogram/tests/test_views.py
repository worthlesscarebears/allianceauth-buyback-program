import datetime as dt
import json
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import Group, Permission
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from allianceauth.authentication.models import State

from buybackprogram.constants import BLUEPRINT_CATEGORY_ID
from buybackprogram.janice import JaniceApiError, JaniceAppraisal
from buybackprogram.models import ProgramItem, Tracking, TrackingItem

from .testdata.factories import (
    ContractFactory,
    ContractItemFactory,
    EveEntityCharacterFactory,
    ItemCategoryFactory,
    ItemGroupFactory,
    ItemMarketGroupFactory,
    ItemTypeFactory,
    LocationFactory,
    OwnerFactory,
    ProgramFactory,
    ProgramItemFactory,
    TrackingFactory,
    TrackingItemFactory,
    UserIssuerFactory,
    UserProjectManagerFactory,
)


def _grant_perm(user, codename: str):
    perm = Permission.objects.get(
        content_type__app_label="buybackprogram", codename=codename
    )
    user.user_permissions.add(perm)


def _make_appraisal(items_specs, failures=None) -> JaniceAppraisal:
    items_payload = []
    for spec in items_specs:
        price_buy = spec.get("buy", 100.0)
        price_sell = spec.get("sell", 120.0)
        items_payload.append(
            {
                "amount": spec.get("amount", 1),
                "itemType": {
                    "eid": spec["eid"],
                    "name": spec.get("name", f"Item {spec['eid']}"),
                    "volume": 1.0,
                    "packagedVolume": 1.0,
                },
                "immediatePrices": {
                    "buyPrice": price_buy,
                    "sellPrice": price_sell,
                    "buyPrice5DayMedian": price_buy,
                    "sellPrice5DayMedian": price_sell,
                },
                "top5AveragePrices": {
                    "buyPrice": price_buy,
                    "sellPrice": price_sell,
                    "buyPrice5DayMedian": price_buy,
                    "sellPrice5DayMedian": price_sell,
                },
            }
        )
    return JaniceAppraisal.model_validate(
        {
            "id": 1001,
            "failures": failures,
            "items": items_payload,
        }
    )


class TestProgramCalculateView(TestCase):
    def setUp(self) -> None:
        self.owner_user = UserProjectManagerFactory()
        self.owner = OwnerFactory(user=self.owner_user)
        self.location = LocationFactory(owner=self.owner)
        self.program = ProgramFactory(
            owner=self.owner,
            location=[self.location],
            tax=10,
            allow_all_items=True,
        )
        self.user = UserIssuerFactory()
        self.url = reverse("buybackprogram:program_calculate", args=[self.program.pk])

    def test_get_renders_form_and_creates_zero_trackings(self):
        self.client.force_login(self.user)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertIn("form", response.context)
        self.assertIsNone(response.context["tracking_number"])
        self.assertEqual(Tracking.objects.count(), 0)

    @patch("buybackprogram.helpers.fetch_bulk_prices")
    @patch("buybackprogram.views.calculate.appraise_items")
    def test_valid_post_creates_tracking_excludes_disallowed_and_blueprints_and_warns_failures(
        self, mock_appraise, mock_bulk
    ):
        accepted = ItemTypeFactory(name="Tritanium")
        disallowed = ItemTypeFactory(name="Forbidden Ore")
        ProgramItemFactory(
            program=self.program, item_type=disallowed, disallow_item=True
        )
        bp_category = ItemCategoryFactory(id=BLUEPRINT_CATEGORY_ID, name="Blueprint")
        bp_group = ItemGroupFactory(category=bp_category, name="Ship Blueprint")
        blueprint = ItemTypeFactory(name="Rifter Blueprint", group=bp_group)

        mock_bulk.return_value = {
            accepted.id: (Decimal("5.00"), Decimal("6.00")),
            disallowed.id: (Decimal("50.00"), Decimal("60.00")),
            blueprint.id: (Decimal("1000.00"), Decimal("1100.00")),
        }

        mock_appraise.return_value = _make_appraisal(
            [
                {"eid": accepted.id, "name": accepted.name, "amount": 100, "buy": 5.0},
                {
                    "eid": disallowed.id,
                    "name": disallowed.name,
                    "amount": 10,
                    "buy": 50.0,
                },
                {
                    "eid": blueprint.id,
                    "name": blueprint.name,
                    "amount": 1,
                    "buy": 1000.0,
                },
            ],
            failures="Unrecognized Junk Line",
        )

        self.client.force_login(self.user)
        response = self.client.post(
            self.url,
            data={
                "items": "Tritanium 100\nForbidden Ore 10\nRifter Blueprint 1",
                "donation": 0,
                "additional_notes": "Contract note",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Tracking.objects.count(), 1)
        tracking = Tracking.objects.first()
        self.assertEqual(response.context["tracking_number"], tracking.tracking_number)
        self.assertEqual(tracking.issuer_user, self.user)
        self.assertEqual(tracking.additional_notes, "Contract note")

        tracking_items = list(TrackingItem.objects.filter(tracking=tracking))
        self.assertEqual(len(tracking_items), 1)
        self.assertEqual(tracking_items[0].eve_type, accepted)
        self.assertEqual(tracking_items[0].quantity, 100)
        self.assertEqual(tracking_items[0].buy_value, Decimal("4.50"))

        messages_list = list(get_messages(response.wsgi_request))
        self.assertTrue(
            any("Unrecognized Junk Line" in str(m) for m in messages_list),
            f"Expected appraisal failure warning, got: {[str(m) for m in messages_list]}",
        )

    @patch("buybackprogram.helpers.fetch_bulk_prices")
    @patch("buybackprogram.views.calculate.appraise_items")
    def test_post_only_rejected_items_creates_zero_trackings(
        self, mock_appraise, mock_bulk
    ):
        bp_category = ItemCategoryFactory(id=BLUEPRINT_CATEGORY_ID, name="Blueprint")
        bp_group = ItemGroupFactory(category=bp_category, name="Ship Blueprint")
        blueprint = ItemTypeFactory(name="Punisher Blueprint", group=bp_group)
        mock_bulk.return_value = {
            blueprint.id: (Decimal("1000.00"), Decimal("1100.00")),
        }

        mock_appraise.return_value = _make_appraisal(
            [{"eid": blueprint.id, "name": blueprint.name, "amount": 1, "buy": 1000.0}]
        )

        self.client.force_login(self.user)
        response = self.client.post(
            self.url,
            data={"items": "Punisher Blueprint 1", "donation": 0},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Tracking.objects.count(), 0)
        self.assertIsNone(response.context["tracking_number"])

    @patch("buybackprogram.views.calculate.appraise_items")
    def test_janice_api_error_on_post_returns_200_with_error_and_no_tracking(
        self, mock_appraise
    ):
        mock_appraise.side_effect = JaniceApiError("Janice upstream 503")

        self.client.force_login(self.user)
        response = self.client.post(
            self.url,
            data={"items": "Tritanium 100", "donation": 0},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Tracking.objects.count(), 0)
        messages_list = list(get_messages(response.wsgi_request))
        self.assertTrue(
            any("Janice upstream 503" in str(m) for m in messages_list),
            f"Expected Janice error message, got: {[str(m) for m in messages_list]}",
        )

    def test_group_restriction_blocks_unauthorized_user_and_allows_member_and_owner(
        self,
    ):
        group = Group.objects.create(name="VIP Miners")
        self.program.restricted_to_group.add(group)

        # Unauthorized user redirected to index
        self.client.force_login(self.user)
        response = self.client.get(self.url)
        self.assertRedirects(response, reverse("buybackprogram:index"))

        # Program owner always allowed even outside group
        self.client.force_login(self.owner_user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)

        # User added to group is now allowed
        self.user.groups.add(group)
        self.client.force_login(self.user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)

    def test_state_restriction_blocks_unauthorized_user_and_allows_matching_state(
        self,
    ):
        member_state = State.objects.create(name="Alliance Member Test", priority=250)
        self.program.restricted_to_state.add(member_state)

        self.client.force_login(self.user)
        response = self.client.get(self.url)
        self.assertRedirects(response, reverse("buybackprogram:index"))

        member_state.member_characters.add(self.user.profile.main_character)
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.state, member_state)

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)


class TestOwnershipAndSpecialTaxViews(TestCase):
    def setUp(self) -> None:
        self.owner_user = UserProjectManagerFactory()
        self.owner = OwnerFactory(user=self.owner_user)
        self.location = LocationFactory(owner=self.owner)
        self.program = ProgramFactory(
            name="Owner Program",
            owner=self.owner,
            location=[self.location],
            tax=5,
        )
        self.other_manager = UserProjectManagerFactory()
        self.item_1 = ItemTypeFactory(name="Pyerite")
        self.item_2 = ItemTypeFactory(name="Mexallon")
        self.program_item_1 = ProgramItemFactory(
            program=self.program, item_type=self.item_1, item_tax=3
        )
        self.program_item_2 = ProgramItemFactory(
            program=self.program, item_type=self.item_2, item_tax=4
        )

    def test_non_owner_manager_cannot_edit_program_or_special_taxes(self):
        self.client.force_login(self.other_manager)
        index_url = reverse("buybackprogram:index")
        special_taxes_url = reverse(
            "buybackprogram:program_special_taxes", args=[self.program.pk]
        )

        # program_edit GET & POST
        edit_url = reverse("buybackprogram:program_edit", args=[self.program.pk])
        self.assertRedirects(self.client.get(edit_url), index_url)
        self.assertRedirects(
            self.client.post(edit_url, data={"name": "Hijacked"}), index_url
        )
        self.program.refresh_from_db()
        self.assertEqual(self.program.name, "Owner Program")

        # program_edit_item GET & POST
        new_item = ItemTypeFactory(name="Isogen")
        edit_item_url = reverse(
            "buybackprogram:program_edit_item", args=[self.program.pk]
        )
        self.assertRedirects(self.client.get(edit_item_url), special_taxes_url)
        self.assertRedirects(
            self.client.post(
                edit_item_url,
                data={"item_type": new_item.id, "item_tax": 10},
            ),
            special_taxes_url,
        )
        self.assertFalse(
            ProgramItem.objects.filter(
                program=self.program, item_type=new_item
            ).exists()
        )

        # program_edit_marketgroup GET & POST
        mg = ItemMarketGroupFactory(name="Minerals")
        ItemTypeFactory(name="Nocxium", market_group=mg)
        edit_mg_url = reverse(
            "buybackprogram:program_edit_marketgroup", args=[self.program.pk]
        )
        self.assertRedirects(self.client.get(edit_mg_url), special_taxes_url)
        self.assertRedirects(
            self.client.post(
                edit_mg_url,
                data={"marketgroup": mg.id, "item_tax": 10},
            ),
            special_taxes_url,
        )
        self.assertEqual(ProgramItem.objects.filter(program=self.program).count(), 2)

        # program_item_remove
        remove_item_url = reverse(
            "buybackprogram:program_item_remove",
            args=[self.program.pk, self.item_1.id],
        )
        self.assertRedirects(self.client.get(remove_item_url), special_taxes_url)
        self.assertTrue(ProgramItem.objects.filter(pk=self.program_item_1.pk).exists())

        # program_item_remove_all
        remove_all_url = reverse(
            "buybackprogram:program_item_remove_all", args=[self.program.pk]
        )
        self.assertRedirects(self.client.get(remove_all_url), special_taxes_url)
        self.assertEqual(ProgramItem.objects.filter(program=self.program).count(), 2)

    def test_program_edit_marketgroup_traverses_nested_children_and_excludes_blueprints(
        self,
    ):
        root = ItemMarketGroupFactory(name="Root Group", parent_group=None)
        level1 = ItemMarketGroupFactory(name="Level 1", parent_group=root)
        level2 = ItemMarketGroupFactory(name="Level 2", parent_group=level1)
        level3 = ItemMarketGroupFactory(name="Level 3", parent_group=level2)
        outside = ItemMarketGroupFactory(name="Outside Group", parent_group=None)

        item_root = ItemTypeFactory(name="Root Item", market_group=root)
        item_l1 = ItemTypeFactory(name="L1 Item", market_group=level1)
        item_l2 = ItemTypeFactory(name="L2 Item", market_group=level2)
        item_l3 = ItemTypeFactory(name="L3 Item", market_group=level3)
        item_unpublished = ItemTypeFactory(
            name="Unpublished Item", market_group=level3, published=False
        )
        bp_cat = ItemCategoryFactory(id=BLUEPRINT_CATEGORY_ID, name="Blueprint")
        bp_group = ItemGroupFactory(category=bp_cat, name="Module Blueprint")
        item_blueprint = ItemTypeFactory(
            name="Laser Blueprint", group=bp_group, market_group=level2
        )
        item_outside = ItemTypeFactory(name="Outside Item", market_group=outside)

        ProgramItem.objects.filter(program=self.program).delete()

        self.client.force_login(self.owner_user)
        url = reverse("buybackprogram:program_edit_marketgroup", args=[self.program.pk])
        response = self.client.post(
            url,
            data={"marketgroup": root.id, "item_tax": 12, "disallow_item": ""},
        )

        self.assertEqual(response.status_code, 302)
        created_ids = set(
            ProgramItem.objects.filter(program=self.program).values_list(
                "item_type_id", flat=True
            )
        )
        self.assertEqual(
            created_ids,
            {item_root.id, item_l1.id, item_l2.id, item_l3.id},
        )
        self.assertNotIn(item_blueprint.id, created_ids)
        self.assertNotIn(item_unpublished.id, created_ids)
        self.assertNotIn(item_outside.id, created_ids)
        for pi in ProgramItem.objects.filter(program=self.program):
            self.assertEqual(pi.item_tax, 12)
            self.assertFalse(pi.disallow_item)

    def test_owner_can_edit_and_remove_special_taxes(self):
        self.client.force_login(self.owner_user)
        new_item = ItemTypeFactory(name="Zydrine")

        edit_item_url = reverse(
            "buybackprogram:program_edit_item", args=[self.program.pk]
        )
        resp = self.client.post(
            edit_item_url,
            data={"item_type": new_item.id, "item_tax": 8, "disallow_item": ""},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(
            ProgramItem.objects.filter(
                program=self.program, item_type=new_item, item_tax=8
            ).exists()
        )

        remove_url = reverse(
            "buybackprogram:program_item_remove",
            args=[self.program.pk, new_item.id],
        )
        self.assertEqual(self.client.get(remove_url).status_code, 302)
        self.assertFalse(
            ProgramItem.objects.filter(
                program=self.program, item_type=new_item
            ).exists()
        )

        remove_all_url = reverse(
            "buybackprogram:program_item_remove_all", args=[self.program.pk]
        )
        self.assertEqual(self.client.get(remove_all_url).status_code, 302)
        self.assertEqual(ProgramItem.objects.filter(program=self.program).count(), 0)


class TestStatsLeaderboardPerformanceAndContractDetailsViews(TestCase):
    def setUp(self) -> None:
        self.owner_user = UserProjectManagerFactory()
        self.owner = OwnerFactory(user=self.owner_user)
        self.program = ProgramFactory(owner=self.owner)

    def test_leaderboard_allows_see_leaderboard_or_manage_programs_and_handles_null_donation(
        self,
    ):
        issuer = EveEntityCharacterFactory(name="Top Miner")
        contract_1 = ContractFactory(
            status="finished",
            issuer_id=issuer.id,
            price=Decimal("100000"),
            date_issued=timezone.now(),
        )
        contract_2 = ContractFactory(
            status="finished",
            issuer_id=issuer.id,
            price=Decimal("50000"),
            date_issued=timezone.now(),
        )
        TrackingFactory(program=self.program, contract=contract_1, donation=None)
        TrackingFactory(
            program=self.program, contract=contract_2, donation=Decimal("5000")
        )

        url = reverse("buybackprogram:program_leaderboard", args=[self.program.pk])

        # Regular basic_access user -> 403 PermissionDenied
        regular_user = UserIssuerFactory()
        self.client.force_login(regular_user)
        self.assertEqual(self.client.get(url).status_code, 403)

        # User with see_leaderboard -> 200
        leaderboard_user = UserIssuerFactory()
        _grant_perm(leaderboard_user, "see_leaderboard")
        self.client.force_login(leaderboard_user)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        stats = json.loads(resp.context["stats"])
        self.assertEqual(len(stats["months"]), 1)
        month_key = stats["months"][0]
        self.assertEqual(stats["users"][month_key][str(issuer.id)], [150000.0, 5000.0])

        # Program owner (without see_leaderboard) -> 200
        self.client.force_login(self.owner_user)
        self.assertEqual(self.client.get(url).status_code, 200)

        # Different manager (without see_leaderboard) -> 403
        other_manager = UserProjectManagerFactory()
        self.client.force_login(other_manager)
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_program_performance_reads_cache_and_handles_missing_data(self):
        cache.clear()
        url = reverse("buybackprogram:program_performance", args=[self.program.pk])

        # Unauthorized user -> 403
        regular_user = UserIssuerFactory()
        self.client.force_login(regular_user)
        self.assertEqual(self.client.get(url).status_code, 403)

        # Authorized user with missing cache -> 200, has_data=False
        perf_user = UserIssuerFactory()
        _grant_perm(perf_user, "see_performance")
        self.client.force_login(perf_user)
        resp_missing = self.client.get(url)
        self.assertEqual(resp_missing.status_code, 200)
        self.assertFalse(resp_missing.context["has_data"])

        # Populated cache -> 200, has_data=True
        cached_payload = {
            "stats": json.dumps({"x": ["x"], "overall": {"all": []}, "status": {}}),
            "lastthree": json.dumps([]),
            "categories": json.dumps({}),
            "export": json.dumps([["Contract ID"]]),
            "hscaling": json.dumps({"overall": ""}),
        }
        cache.set(
            f"buybackprogram:performance:{self.program.pk}",
            cached_payload,
            timeout=None,
        )
        resp_cached = self.client.get(url)
        self.assertEqual(resp_cached.status_code, 200)
        self.assertTrue(resp_cached.context["has_data"])

    def test_my_stats_retains_finished_contracts_with_past_date_expired(self):
        user = UserIssuerFactory()
        char_id = user.profile.main_character.character_id
        assignee = EveEntityCharacterFactory(name="Buyer Corp")
        EveEntityCharacterFactory(
            id=char_id, name=user.profile.main_character.character_name
        )

        now = timezone.now()
        finished_old = ContractFactory(
            issuer_id=char_id,
            assignee_id=assignee.id,
            status="finished",
            price=Decimal("200000"),
            date_expired=now - dt.timedelta(days=30),
        )
        outstanding_active = ContractFactory(
            issuer_id=char_id,
            assignee_id=assignee.id,
            status="outstanding",
            price=Decimal("50000"),
            date_expired=now + dt.timedelta(days=5),
        )
        outstanding_expired = ContractFactory(
            issuer_id=char_id,
            assignee_id=assignee.id,
            status="outstanding",
            price=Decimal("99999"),
            date_expired=now - dt.timedelta(days=2),
        )

        t_finished = TrackingFactory(
            program=self.program, issuer_user=user, contract=finished_old
        )
        t_active = TrackingFactory(
            program=self.program, issuer_user=user, contract=outstanding_active
        )
        t_expired = TrackingFactory(
            program=self.program, issuer_user=user, contract=outstanding_expired
        )

        self.client.force_login(user)
        response = self.client.get(reverse("buybackprogram:my_stats"))

        self.assertEqual(response.status_code, 200)
        returned_pks = {t.pk for t in response.context["contracts"]}
        self.assertIn(t_finished.pk, returned_pks)
        self.assertIn(t_active.pk, returned_pks)
        self.assertNotIn(t_expired.pk, returned_pks)
        self.assertEqual(response.context["values"]["finished_count"], 1)
        self.assertEqual(response.context["values"]["finished"], Decimal("200000"))
        self.assertEqual(response.context["values"]["outstanding_count"], 1)
        self.assertEqual(response.context["values"]["outstanding"], Decimal("50000"))

    def test_contract_details_denies_unauthorized_user(self):
        issuer_user = UserIssuerFactory()
        stranger = UserIssuerFactory()
        contract = ContractFactory(
            issuer_id=issuer_user.profile.main_character.character_id,
            assignee_id=self.owner.character.character.character_id,
        )
        tracking = TrackingFactory(
            program=self.program,
            issuer_user=issuer_user,
            contract=contract,
        )

        self.client.force_login(stranger)
        url = reverse(
            "buybackprogram:contract_details", args=[tracking.tracking_number]
        )
        response = self.client.get(url)

        self.assertRedirects(response, reverse("buybackprogram:index"))
        messages_list = list(get_messages(response.wsgi_request))
        self.assertTrue(
            any("do not have permission" in str(m) for m in messages_list),
            f"Expected permission error message, got: {[str(m) for m in messages_list]}",
        )

    def test_contract_details_denies_corp_line_member_for_corp_buyback_contract(self):
        issuer_user = UserIssuerFactory()
        corp_member = UserIssuerFactory(
            main_character__corporation_id=self.owner.corporation.corporation_id,
        )
        corp_program = ProgramFactory(owner=self.owner, is_corporation=True)
        contract = ContractFactory(
            issuer_id=issuer_user.profile.main_character.character_id,
            assignee_id=self.owner.corporation.corporation_id,
            for_corporation=True,
        )
        tracking = TrackingFactory(
            program=corp_program,
            issuer_user=issuer_user,
            contract=contract,
        )

        self.client.force_login(corp_member)
        url = reverse(
            "buybackprogram:contract_details", args=[tracking.tracking_number]
        )
        response = self.client.get(url)

        self.assertRedirects(response, reverse("buybackprogram:index"))

    def test_contract_details_aggregates_duplicate_stacks_without_false_mismatch(self):
        issuer_user = UserIssuerFactory()
        issuer_id = issuer_user.profile.main_character.character_id
        assignee_id = self.owner.character.character.character_id
        EveEntityCharacterFactory(id=issuer_id, name="Seller Pilot")
        EveEntityCharacterFactory(id=assignee_id, name="Buyer Pilot")

        trit = ItemTypeFactory(name="Tritanium")
        contract = ContractFactory(
            issuer_id=issuer_id,
            assignee_id=assignee_id,
            status="outstanding",
        )
        tracking = TrackingFactory(
            program=self.program,
            issuer_user=issuer_user,
            contract=contract,
        )
        TrackingItemFactory(tracking=tracking, eve_type=trit, quantity=100)
        ContractItemFactory(contract=contract, eve_type=trit, quantity=40)
        ContractItemFactory(contract=contract, eve_type=trit, quantity=60)

        self.client.force_login(issuer_user)
        url = reverse(
            "buybackprogram:contract_details", args=[tracking.tracking_number]
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        tracking_items = response.context["tracking_items"]
        contract_items = response.context["contract_items"]
        self.assertEqual(len(tracking_items), 1)
        self.assertEqual(len(contract_items), 2)
        self.assertTrue(tracking_items[0].item_match)
        self.assertEqual(tracking_items[0].notes, [])
        for ci in contract_items:
            self.assertTrue(ci.item_match)
            self.assertEqual(ci.notes, [])

    def test_contract_details_flags_genuine_quantity_mismatch(self):
        issuer_user = UserIssuerFactory()
        issuer_id = issuer_user.profile.main_character.character_id
        assignee_id = self.owner.character.character.character_id
        EveEntityCharacterFactory(id=issuer_id, name="Seller Pilot 2")
        EveEntityCharacterFactory(id=assignee_id, name="Buyer Pilot 2")

        trit = ItemTypeFactory(name="Tritanium")
        contract = ContractFactory(
            issuer_id=issuer_id,
            assignee_id=assignee_id,
            status="outstanding",
        )
        tracking = TrackingFactory(
            program=self.program,
            issuer_user=issuer_user,
            contract=contract,
        )
        TrackingItemFactory(tracking=tracking, eve_type=trit, quantity=100)
        ContractItemFactory(contract=contract, eve_type=trit, quantity=40)
        ContractItemFactory(contract=contract, eve_type=trit, quantity=50)

        self.client.force_login(self.owner_user)
        url = reverse(
            "buybackprogram:contract_details", args=[tracking.tracking_number]
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["tracking_items"][0].notes), 1)
        for ci in response.context["contract_items"]:
            self.assertEqual(len(ci.notes), 1)
