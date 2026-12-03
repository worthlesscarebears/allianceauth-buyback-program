import math
from typing import Tuple

from django.contrib.auth.models import Group, User
from django.contrib.humanize.templatetags.humanize import intcomma
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import Error, models
from django.db.models import Q, Sum
from django.utils.translation import gettext as _
from esi.errors import TokenExpiredError, TokenInvalidError
from esi.models import Token
from eve_sde.models import ItemType, NPCStation, SolarSystem

from allianceauth.authentication.models import CharacterOwnership, State

# Create your models here.
from allianceauth.eveonline.models import EveCorporationInfo
from allianceauth.services.hooks import get_extension_logger

from buybackprogram import utils
from buybackprogram.notification import (
    send_message_to_discord_channel,
    send_user_notification,
)

from .app_settings import (
    BUYBACKPROGRAM_TRACK_PREFILL_CONTRACTS,
    BUYBACKPROGRAM_TRACKING_PREFILL,
    get_site_url,
)
from .decorators import fetch_token_for_owner
from .providers import esi

logger = get_extension_logger(__name__)

TERMINAL_CONTRACT_STATUSES = {
    "finished",
    "rejected",
    "cancelled",
    "deleted",
    "failed",
}


def get_sentinel_user():
    """
    get user or create one
    :return:
    """

    return User.objects.get_or_create(username="deleted")[0]


class General(models.Model):
    """Meta model for app permissions"""

    class Meta:
        managed = False
        default_permissions = ()
        permissions = (
            ("basic_access", "Can access this app and see own statics."),
            (
                "manage_programs",
                "Can manage own buyback programs and see own program statics.",
            ),
            ("see_leaderboard", "Can see leaderboards for all available programs."),
            ("see_performance", "Can see performance for all available programs."),
            ("see_all_statics", "Can see all program statics."),
        )


class Owner(models.Model):
    """A corporation that has buyback programs"""

    ERROR_NONE = 0
    ERROR_TOKEN_INVALID = 1
    ERROR_TOKEN_EXPIRED = 2
    ERROR_NO_CHARACTER = 3
    ERROR_INSUFFICIENT_PERMISSIONS = 4
    ERROR_ESI_UNAVAILABLE = 5

    ERRORS_LIST = [
        (ERROR_NONE, "No error"),
        (ERROR_TOKEN_INVALID, "Invalid token"),
        (ERROR_TOKEN_EXPIRED, "Expired token"),
        (ERROR_NO_CHARACTER, "No character configured"),
        (ERROR_INSUFFICIENT_PERMISSIONS, "Insufficient permissions"),
        (ERROR_ESI_UNAVAILABLE, "ESI API is currently unavailable"),
    ]

    corporation = models.ForeignKey(
        EveCorporationInfo,
        on_delete=models.deletion.CASCADE,
        related_name="+",
    )
    character = models.ForeignKey(
        CharacterOwnership,
        help_text="Character used for retrieving info",
        on_delete=models.deletion.PROTECT,
        related_name="+",
    )

    user = models.ForeignKey(
        User,
        help_text="User that manages the program",
        on_delete=models.deletion.PROTECT,
        related_name="+",
    )

    class Meta:
        default_permissions = ()

    @fetch_token_for_owner(
        [
            "esi-contracts.read_character_contracts.v1",
            "esi-contracts.read_corporation_contracts.v1",
            "esi-universe.read_structures.v1",
        ]
    )
    def update_contracts_esi(self, token):
        logger.debug("Fetching contracts for %s" % self.character)

        # Get all contracts for owner
        contracts = [(contract, False) for contract in self._fetch_contracts()]

        logger.debug("Got %s character contracts" % len(contracts))

        logger.debug("Fetching corporation contracts for %s" % self.corporation)

        # Get all contracts for owner corporation
        corporation_contracts = [
            (contract, True) for contract in self._fetch_corporation_contracts()
        ]

        logger.debug("Got %s corporation contracts" % len(corporation_contracts))

        # Merge all contracts into a single list
        all_contracts = contracts + corporation_contracts
        tracked_contract_ids = set()

        logger.debug("Total contracts received: %s" % len(all_contracts))

        # Get open tracking objects for this owner from the database
        tracking_numbers = (
            Tracking.objects.filter(program__owner=self)
            .filter(
                Q(contract__isnull=True)
                | ~Q(contract__status__in=TERMINAL_CONTRACT_STATUSES)
            )
            .select_related(
                "program",
                "program__owner",
                "program__owner__user",
                "contract",
                "issuer_user",
            )
        )

        logger.debug("Got %s tracking numbers from database" % len(tracking_numbers))

        # Start looping for all stored tracking objects
        for tracking in tracking_numbers:
            # If the tracking has an active program (not deleted)
            if tracking.program:
                # Start checking if we find any matches from our ESI contracts
                for contract, contract_is_corporation in all_contracts:
                    contract_title = contract.title or ""
                    # Only get contracts with the correct prefill ticker
                    if tracking.tracking_number in contract_title:
                        self._process_contract(
                            contract=contract,
                            contract_is_corporation=contract_is_corporation,
                            tracking=tracking,
                            token=token,
                        )

                        tracked_contract_ids.add(contract.contract_id)

                        break  # If we have found a match from our ESI contracts we will stop looping on the contract

        # Check for possible scam contracts that are pretending to be buyback contracts

        if BUYBACKPROGRAM_TRACK_PREFILL_CONTRACTS:
            logger.debug("Starting untracked contracts check")

            # Check what contracts we already have processed earlier
            untracked_contracts = [
                (contract, is_corp)
                for contract, is_corp in all_contracts
                if contract.contract_id not in tracked_contract_ids
            ]

            logger.debug(
                "Found %s untracked contracts out of %s"
                % (len(untracked_contracts), len(all_contracts))
            )

            owner_tracking_numbers = None

            for contract, contract_is_corporation in untracked_contracts:
                if contract.contract_id in tracked_contract_ids:
                    continue

                contract_title = contract.title or ""
                if (
                    BUYBACKPROGRAM_TRACKING_PREFILL
                    and BUYBACKPROGRAM_TRACKING_PREFILL in contract_title
                ):
                    if owner_tracking_numbers is None:
                        owner_tracking_numbers = list(
                            Tracking.objects.filter(program__owner=self).values_list(
                                "tracking_number", flat=True
                            )
                        )

                    is_already_tracked = (
                        Contract.objects.filter(
                            contract_id=contract.contract_id, no_tracking=False
                        ).exists()
                        or Tracking.objects.filter(
                            contract__contract_id=contract.contract_id
                        ).exists()
                        or any(
                            tn and tn in contract_title for tn in owner_tracking_numbers
                        )
                    )

                    if is_already_tracked:
                        logger.debug(
                            "Contract %s already tracked, passing"
                            % contract.contract_id
                        )
                    else:
                        logger.debug(
                            "Contract %s is not tracked, starting updates"
                            % contract.contract_id
                        )

                        self._process_contract_without_tracking(
                            contract=contract,
                            contract_is_corporation=contract_is_corporation,
                            token=token,
                        )
                        tracked_contract_ids.add(contract.contract_id)
        else:
            logger.debug(
                "Track prefill contracts is set to %s, passing prefill contract checks"
                % BUYBACKPROGRAM_TRACK_PREFILL_CONTRACTS
            )

    def _process_contract(
        self,
        contract,
        contract_is_corporation: bool,
        tracking,
        token: Token,
    ):
        # Check if we already have the contract stored
        try:
            old_contract = Contract.objects.get(contract_id=contract.contract_id)

            logger.debug(
                "Contract %s is already stored in database" % contract.contract_id
            )

        except Contract.DoesNotExist:
            logger.debug(
                "No matching contracts stored for %s in database, new contract."
                % contract.contract_id
            )
            old_contract = None

        old_status = old_contract.status if old_contract else None

        logger.debug("User has token: %s" % contract.start_location_id)

        # If we have found a contract from database that is not yet finished
        if old_status not in TERMINAL_CONTRACT_STATUSES:
            logger.debug(
                "Contract %s status is still pending, starting updates"
                % contract.contract_id
            )

            # Get location name for contract
            contract_location_name = self._get_location_name(
                structid=contract.start_location_id
            )

            logger.debug("Got contract location name: %s" % contract_location_name)

            # Create or update the found contract
            obj, created = Contract.objects.update_or_create(
                contract_id=contract.contract_id,
                defaults={
                    "contract_id": contract.contract_id,
                    "assignee_id": contract.assignee_id,
                    "availability": contract.availability,
                    "date_completed": contract.date_completed,
                    "date_expired": contract.date_expired,
                    "date_issued": contract.date_issued,
                    "for_corporation": contract.for_corporation,
                    "issuer_corporation_id": contract.issuer_corporation_id,
                    "issuer_id": contract.issuer_id,
                    "start_location_id": contract.start_location_id,
                    "location_name": contract_location_name,
                    "price": contract.price or 0,
                    "status": contract.status,
                    "title": contract.title or "",
                    "volume": contract.volume or 0,
                    "no_tracking": False,
                },
            )

            # If we have created a new contract
            if created:
                logger.debug(
                    "Contract %s created, linking tracking object %s"
                    % (
                        contract.contract_id,
                        tracking.tracking_number,
                    )
                )

                try:
                    Tracking.objects.filter(pk=tracking.id).update(contract=obj)
                except Error as e:
                    logger.error(
                        "Error linking contract %s with tracking %s: %s"
                        % (
                            contract.contract_id,
                            tracking.tracking_number,
                            e,
                        )
                    )

                logger.debug(
                    "New contract %s has been created. Starting item fetch"
                    % contract.contract_id
                )

                character_id = self.character.character.character_id

                corporation_id = self.character.character.corporation_id

                logger.debug(
                    "Fetching items for %s with character %s. Corporation contract: %s"
                    % (
                        contract.contract_id,
                        character_id,
                        contract_is_corporation,
                    )
                )

                if not contract_is_corporation:
                    logger.debug(
                        "Looking up items for %s via character endpoint"
                        % contract.contract_id
                    )
                    # Get all items in the contract
                    contract_items = esi.client.Contracts.GetCharactersCharacterIdContractsContractIdItems(
                        character_id=character_id,
                        contract_id=contract.contract_id,
                        token=token,
                    ).results(
                        use_etag=False
                    )

                else:
                    logger.debug(
                        "Looking up items for %s via corporation endpoint"
                        % contract.contract_id
                    )
                    contract_items = esi.client.Contracts.GetCorporationsCorporationIdContractsContractIdItems(
                        corporation_id=corporation_id,
                        contract_id=contract.contract_id,
                        token=token,
                    ).results(
                        use_etag=False
                    )

                logger.debug(
                    "%s items found in contract %s"
                    % (len(contract_items), contract.contract_id)
                )

                corporations = CharacterOwnership.objects.filter(
                    user=tracking.program.owner.user
                ).values_list("character__corporation_id", flat=True)

                logger.debug("Got corporations for contract owner: %s" % corporations)

                has_requested_items = any(
                    not getattr(item, "is_included", True) for item in contract_items
                )
                included_items = [
                    item
                    for item in contract_items
                    if getattr(item, "is_included", True)
                ]
                item_types = ItemType.objects.in_bulk(
                    [item.type_id for item in included_items]
                )

                objs = []
                items = []

                # Prepare objects for bulk create
                for item in included_items:
                    itm = item_types.get(item.type_id)
                    if itm is None:
                        logger.warning(
                            "Unknown ItemType id %s in contract %s, skipping"
                            % (item.type_id, contract.contract_id)
                        )
                        continue

                    contract_item = ContractItem(
                        contract=obj,
                        eve_type=itm,
                        quantity=item.quantity,
                    )

                    objs.append(contract_item)

                    items.append(itm.name + " x " + str(item.quantity))

                try:
                    ContractItem.objects.bulk_create(objs)
                    logger.debug(
                        "Succesfully added %s items for contract %s into database"
                        % (len(objs), contract.contract_id)
                    )
                except Error as e:
                    logger.error(
                        "Error adding items for contract %s: %s"
                        % (contract.contract_id, e)
                    )

                # Check and see if any notifications/warnings should be set on the contract
                self._set_contract_notifications(
                    tracking,
                    obj,
                    corporations,
                    tracking.program,
                    has_requested_items=has_requested_items,
                )

                # Notifications for users who have the notifications enabled

                if not contract_is_corporation:
                    assigned_to = self.character.character.character_name
                else:
                    assigned_to = self.character.character.corporation_name

                notifications = ContractNotification.objects.filter(
                    contract__contract_id=contract.contract_id
                )

                notes = str()

                if notifications:
                    for note in notifications:
                        notes += str(note.message)
                        notes += "\n\n"

                logger.debug("Contract contains %s" % "\n".join(items))

                contract_url = (
                    get_site_url()
                    + "/buybackprogram/tracking/"
                    + tracking.tracking_number
                )

                # Check if the program wants to display the item list
                if tracking.program.discord_show_item_list:
                    contract_item_list = "\n".join(items)
                    # Limit contract items to fit into embed limitations
                    if len(contract_item_list) > 1900:
                        contract_item_list = (
                            contract_item_list[:1900].rsplit("\n", 1)[0]
                            + f"\n[See all contract items ...]({contract_url})"
                        )
                else:
                    contract_item_list = f"[See all contract items ...]({contract_url})"

                user_message = {
                    "contract": obj,
                    "contract_items": contract_item_list,
                    "tracking": tracking,
                    "notes": notes,
                    "title": "New buyback contract assigned for program {0}".format(
                        tracking.program.name
                    ),
                    "color": 0x5BC0DE,
                    "value": intcomma(int(contract.price or 0)),
                    "assigned_to": assigned_to,
                    "assigned_from": EveEntity.objects.get_or_create_esi(
                        contract.issuer_id
                    ).name,
                }

                # If tracking is active and we should send a message for our users
                if tracking.program.discord_dm_notification:
                    send_user_notification(
                        user=self.user,
                        level="success",
                        message=user_message,
                    )
                else:
                    logger.debug(
                        "Program owner does not want DM notifications, passing"
                    )

                # Notifications for the discord channel
                if tracking.program.discord_channel_notification:
                    logger.debug(
                        "Program wants channel notification, attempting to send via webhook"
                    )
                    send_message_to_discord_channel(
                        webhook=tracking.program.discord_channel_notification,
                        message=user_message,
                    )
                else:
                    logger.debug(
                        "Program owner does not want channel notifications, passing"
                    )

            # If contract was updated instead of created
            else:
                logger.debug(
                    "Contract %s is not new, updated the old contract."
                    % obj.contract_id
                )

            # Check if the contract status has changed from ongoing to finished.
            if old_status == "outstanding" and obj.status in [
                "finished",
                "rejected",
            ]:
                logger.debug(
                    "Contract %s has been completed. Status has changed to %s"
                    % (obj.contract_id, obj.status)
                )

                # Get notification settings for the contract issuer
                user_settings, _ = UserSettings.objects.get_or_create(
                    user=tracking.issuer_user
                )

                # If user has not disabled notifications
                if user_settings.disable_notifications is False:
                    if not contract_is_corporation:
                        assigned_to = self.character.character.character_name
                    else:
                        assigned_to = self.character.character.corporation_name

                    color = 0x5BC0DE
                    level = "info"

                    # Check if the contract was accepted or rejected
                    if contract.status == "finished":
                        status = "accepted"
                        color = 0x5CB85C
                        level = "success"
                    elif contract.status == "rejected":
                        status = "rejected"
                        color = 0xD9534F
                        level = "danger"
                    else:
                        status = contract.status

                    notifications = ContractNotification.objects.filter(
                        contract__contract_id=contract.contract_id
                    )

                    notes = str()

                    if notifications:
                        for note in notifications:
                            notes += str(note.message)
                            notes += "\n\n"

                    user_message = {
                        "contract": obj,
                        "contract_items": "",
                        "tracking": tracking,
                        "title": "Your buyback contract has been {0}".format(status),
                        "color": color,
                        "notes": notes,
                        "value": intcomma(int(contract.price or 0)),
                        "assigned_to": assigned_to,
                        "assigned_from": EveEntity.objects.get_or_create_esi(
                            contract.issuer_id
                        ).name,
                    }

                    send_user_notification(
                        user=tracking.issuer_user,
                        level=level,
                        message=user_message,
                    )
                else:
                    logger.debug(
                        "Contract assigner has notifications set to %s, passing"
                        % user_settings.disable_notifications
                    )
            else:
                logger.debug(
                    "No changes to the status of contract %s, update completed"
                    % obj.contract_id
                )

    def _process_contract_without_tracking(
        self,
        contract,
        contract_is_corporation: bool,
        token: Token,
    ):
        # Check if we already have the contract stored
        try:
            old_contract = Contract.objects.get(contract_id=contract.contract_id)

            logger.debug(
                "Untracked contract %s is already stored in database"
                % contract.contract_id
            )

        except Contract.DoesNotExist:
            logger.debug(
                "No matching contracts stored for %s in database, new untracked contract."
                % contract.contract_id
            )
            old_contract = None

        old_status = old_contract.status if old_contract else None

        logger.debug("User has token: %s" % contract.start_location_id)

        # If we have found a contract from database that is not yet finished
        if old_status not in TERMINAL_CONTRACT_STATUSES:
            logger.debug(
                "Untracked contract %s status is still pending, starting updates"
                % contract.contract_id
            )

            # Get location name for contract
            contract_location_name = self._get_location_name(
                structid=contract.start_location_id
            )

            logger.debug("Got contract location name: %s" % contract_location_name)

            # Create or update the found contract
            obj, created = Contract.objects.update_or_create(
                contract_id=contract.contract_id,
                defaults={
                    "contract_id": contract.contract_id,
                    "assignee_id": contract.assignee_id,
                    "availability": contract.availability,
                    "date_completed": contract.date_completed,
                    "date_expired": contract.date_expired,
                    "date_issued": contract.date_issued,
                    "for_corporation": contract.for_corporation,
                    "issuer_corporation_id": contract.issuer_corporation_id,
                    "issuer_id": contract.issuer_id,
                    "start_location_id": contract.start_location_id,
                    "location_name": contract_location_name,
                    "price": contract.price or 0,
                    "status": contract.status,
                    "title": contract.title or "",
                    "volume": contract.volume or 0,
                    "no_tracking": True,
                },
            )

            # If we have created a new contract
            if created:
                logger.debug(
                    "Contract %s created without tracking object, possible scam!"
                    % (contract.contract_id,)
                )

                character_id = self.character.character.character_id

                corporation_id = self.character.character.corporation_id

                logger.debug(
                    "Fetching items for %s with character %s. Corporation contract: %s"
                    % (
                        contract.contract_id,
                        character_id,
                        contract_is_corporation,
                    )
                )

                if not contract_is_corporation:
                    logger.debug(
                        "Looking up items for %s via character endpoint"
                        % contract.contract_id
                    )
                    # Get all items in the contract
                    contract_items = esi.client.Contracts.GetCharactersCharacterIdContractsContractIdItems(
                        character_id=character_id,
                        contract_id=contract.contract_id,
                        token=token,
                    ).results(
                        use_etag=False
                    )

                else:
                    logger.debug(
                        "Looking up items for %s via corporation endpoint"
                        % contract.contract_id
                    )
                    contract_items = esi.client.Contracts.GetCorporationsCorporationIdContractsContractIdItems(
                        corporation_id=corporation_id,
                        contract_id=contract.contract_id,
                        token=token,
                    ).results(
                        use_etag=False
                    )

                logger.debug(
                    "%s items found in contract %s"
                    % (len(contract_items), contract.contract_id)
                )

                included_items = [
                    item
                    for item in contract_items
                    if getattr(item, "is_included", True)
                ]
                item_types = ItemType.objects.in_bulk(
                    [item.type_id for item in included_items]
                )

                objs = []

                # Prepare objects for bulk create
                for item in included_items:
                    itm = item_types.get(item.type_id)
                    if itm is None:
                        logger.warning(
                            "Unknown ItemType id %s in contract %s, skipping"
                            % (item.type_id, contract.contract_id)
                        )
                        continue

                    contract_item = ContractItem(
                        contract=obj,
                        eve_type=itm,
                        quantity=item.quantity,
                    )

                    objs.append(contract_item)

                try:
                    ContractItem.objects.bulk_create(objs)
                    logger.debug(
                        "Succesfully added %s items for contract %s into database"
                        % (len(objs), contract.contract_id)
                    )
                except Error as e:
                    logger.error(
                        "Error adding items for contract %s: %s"
                        % (contract.contract_id, e)
                    )

                # Check and see if any notifications/warnings should be set on the contract
                self._set_suspicious_contract_notifications(obj)

            # If contract was updated instead of created
            else:
                logger.debug(
                    "Contract %s is not new, updated the old contract."
                    % obj.contract_id
                )

            # Check if the contract status has changed from ongoing to finished.
            if old_status == "outstanding" and obj.status in [
                "finished",
                "rejected",
            ]:
                logger.debug(
                    "Contract %s has been completed. Status has changed to %s"
                    % (obj.contract_id, obj.status)
                )

            else:
                logger.debug(
                    "No changes to the status of contract %s, update completed"
                    % obj.contract_id
                )

    @fetch_token_for_owner(["esi-universe.read_structures.v1"])
    def _get_location_name(self, token: Token, structid) -> str:
        if structid is None:
            return "Unknown"

        # https://developers.eveonline.com/docs/guides/id-ranges/
        if 60_000_000 <= structid <= 69_999_999:  # likely to be NPC station
            try:
                return NPCStation.objects.get(id=structid).name
            except NPCStation.DoesNotExist:
                return "Unknown"

        operation = esi.client.Universe.GetUniverseStructuresStructureId(
            structure_id=structid, token=token
        )

        try:
            result = operation.result(use_etag=False)
            return result.name
        except Exception as ex:
            logger.error("Error fetching location information %s" % (ex))
            return "Unknown"

    @fetch_token_for_owner(["esi-contracts.read_character_contracts.v1"])
    def _fetch_contracts(self, token: Token) -> list:
        character_id = self.character.character.character_id

        esi_contracts = esi.client.Contracts.GetCharactersCharacterIdContracts(
            character_id=character_id,
            token=token,
        ).results(use_etag=False)

        return [
            c
            for c in esi_contracts
            if getattr(c, "type", None) == "item_exchange"
            and getattr(c, "price", None) is not None
        ]

    @fetch_token_for_owner(["esi-contracts.read_corporation_contracts.v1"])
    def _fetch_corporation_contracts(self, token: Token) -> list:
        corporation_id = self.character.character.corporation_id

        esi_contracts = esi.client.Contracts.GetCorporationsCorporationIdContracts(
            corporation_id=corporation_id,
            token=token,
        ).results(use_etag=False)

        return [
            c
            for c in esi_contracts
            if getattr(c, "type", None) == "item_exchange"
            and getattr(c, "price", None) is not None
        ]

    def _set_suspicious_contract_notifications(self, contract):
        # List for all notes
        notes = []

        note = ContractNotification(
            contract=contract,
            icon="fa-theater-masks",
            color="red",
            header="Suspicious Contract",
            message="Contract has no tracking object but is has a buyback prefill text! Possibly a scam contract.",
        )

        notes.append(note)

        try:
            ContractNotification.objects.bulk_create(notes)

            logger.debug(
                "Succesfully added items for contract %s into database"
                % contract.contract_id
            )

        except Error as e:
            logger.error(
                "Error adding items for contract %s: %s" % (contract.contract_id, e)
            )

    def _set_contract_notifications(
        self,
        tracking,
        contract,
        corporations,
        program,
        has_requested_items: bool = False,
    ):
        # List for all notes
        notes = []

        # Get structure ids for tracked contract
        structure_ids = [
            sid
            for sid in Program.objects.filter(pk=program.id).values_list(
                "location__structure_id", flat=True
            )
            if sid is not None
        ]

        logger.debug("Got valid locations for program: %s" % structure_ids)

        logger.debug(
            "Checking if items in contract %s match items in tracking %s "
            % (contract.id, tracking.tracking_number)
        )

        # Aggregate item quantities by eve_type_id for tracking and contract
        tracking_items = {
            row["eve_type_id"]: row["total_qty"]
            for row in TrackingItem.objects.filter(tracking=tracking)
            .values("eve_type_id")
            .annotate(total_qty=Sum("quantity"))
        }

        logger.debug("Got tracking items: %s" % (tracking_items))

        # Get actual contract items
        contract_items = {
            row["eve_type_id"]: row["total_qty"]
            for row in ContractItem.objects.filter(contract=contract)
            .values("eve_type_id")
            .annotate(total_qty=Sum("quantity"))
        }

        logger.debug("Got contract items: %s" % (contract_items))

        if tracking_items != contract_items:
            note = ContractNotification(
                contract=contract,
                icon="fa-unlink",
                color="red",
                header="Item mismatch",
                message="Tracked items do not match the actual items in the contract. See details for more info.",
            )

            notes.append(note)

        if has_requested_items:
            note = ContractNotification(
                contract=contract,
                icon="fa-exclamation-triangle",
                color="red",
                header="Requested items",
                message="Contract requests items from the buyer in addition to offering items.",
            )

            notes.append(note)

        # If our tracked price is different than the actual contract price
        # We round the numbers in here as most players do not use decimals ingame and the prices might be off by the digits

        logger.debug(
            "Contract Notes: Tracking price before rounding is set to %s and contract price is set to %s"
            % (tracking.net_price, contract.price)
        )

        expected_price = max(0, math.trunc(tracking.net_price))
        contract_net_price = math.trunc(contract.price)

        logger.debug(
            "Contract Notes: Tracking price is set to %s and contract price is set to %s"
            % (expected_price, contract_net_price)
        )

        if expected_price != contract_net_price:
            # If contract price is above tracked price
            if contract_net_price > expected_price:
                note = ContractNotification(
                    contract=contract,
                    icon="fa-dollar-sign",
                    color="red",
                    header="High ask price",
                    message="Ask price is above the calculated price for this contract",
                )

                notes.append(note)

            else:
                note = ContractNotification(
                    contract=contract,
                    icon="fa-dollar-sign",
                    color="orange",
                    header="Low ask price",
                    message="Ask price is below the calculated price for this contract",
                )

                notes.append(note)

        if structure_ids and contract.start_location_id not in structure_ids:
            note = ContractNotification(
                contract=contract,
                icon="fa-compass",
                color="red",
                header="Location mismatch",
                message="Contract location does not match program location",
            )

            notes.append(note)

        if contract.assignee_id in corporations and not tracking.program.is_corporation:
            note = ContractNotification(
                contract=contract,
                icon="fa-home",
                color="orange",
                header="Receiver mismatch",
                message="Contract is made for corporation while it should be made directly to the program managers character",
            )

            notes.append(note)

        if contract.assignee_id not in corporations and tracking.program.is_corporation:
            note = ContractNotification(
                contract=contract,
                icon="fa-user",
                color="orange",
                header="Receiver mismatch",
                message="Contract is made for the program managers character while it should be made to the managers corporation",
            )

            notes.append(note)

        if not tracking.tracking_number == contract.title:
            note = ContractNotification(
                contract=contract,
                icon="fa-exclamation",
                color="orange",
                header="Title variation",
                message="Contract description contains extra characters besides the tracking number. The description should be: '%s', instead it is: '%s'"
                % (tracking.tracking_number, contract.title),
            )

            notes.append(note)

        if tracking.donation:
            note = ContractNotification(
                contract=contract,
                icon="fa-hand-holding-usd",
                color="green",
                header="Donation",
                message="Contract contains a donation",
            )

            notes.append(note)

        if tracking.additional_notes:
            note = ContractNotification(
                contract=contract,
                icon="fa-message",
                color="blue",
                header="Additional notes",
                message="Extra notes provided by the seller",
            )

            notes.append(note)

        try:
            ContractNotification.objects.bulk_create(notes)

            logger.debug(
                "Succesfully added items for contract %s into database"
                % contract.contract_id
            )

        except Error as e:
            logger.error(
                "Error adding items for contract %s: %s" % (contract.contract_id, e)
            )

    def token(self, scopes=None) -> Tuple[Token, int]:
        """returns a valid Token for the owner"""
        token = None
        error = None

        # abort if character is not configured
        if not self.character_id:
            logger.error("Owner %s: No character configured to sync", self.pk)
            error = self.ERROR_NO_CHARACTER

        # abort if character does not have sufficient permissions
        elif not self.character.user.has_perm("buybackprogram.manage_programs"):
            logger.error(
                "%s: This character does not have sufficient permission to sync contracts",
                self,
            )
            error = self.ERROR_INSUFFICIENT_PERMISSIONS

        else:
            try:
                # get token
                token = (
                    Token.objects.filter(
                        user=self.character.user,
                        character_id=self.character.character.character_id,
                    )
                    .require_scopes(scopes)
                    .require_valid()
                    .first()
                )
            except TokenInvalidError:
                logger.error("%s: Invalid token for syncing contracts", self)
                error = self.ERROR_TOKEN_INVALID
            except TokenExpiredError:
                logger.error("%s: Token expired for syncing contracts", self)
                error = self.ERROR_TOKEN_EXPIRED
            else:
                if not token:
                    logger.error("%s: No token found with sufficient scopes", self)
                    error = self.ERROR_TOKEN_INVALID

        return token, error

    def __str__(self):
        return (
            self.character.character.character_name
            + " ["
            + self.corporation.corporation_ticker
            + "]"
        )


class Location(models.Model):
    """Location where the buyback program is operated at"""

    name = models.CharField(
        max_length=32, help_text="Structure name where the contracts are accepted at"
    )

    eve_solar_system = models.ForeignKey(
        SolarSystem,
        verbose_name="Solar system",
        help_text="System where the buyback structure is located",
        blank=True,
        default=None,
        null=True,
        on_delete=models.deletion.SET_DEFAULT,
        related_name="+",
    )

    owner = models.ForeignKey(
        Owner,
        verbose_name="Manager",
        help_text="Player managing this location",
        null=True,
        on_delete=models.deletion.CASCADE,
    )

    structure_id = models.BigIntegerField(
        verbose_name="Ingame unique ID for structure",
        default=None,
        blank=True,
        null=True,
        help_text="The ID for the structure you wish to accept the contracts at. If left empty the program statistics page will not track if the contract is actually made at the correct structure or not. To get the ID for the structure see readme for getting structure IDs",
    )

    def __str__(self):
        system_name = self.eve_solar_system.name if self.eve_solar_system else "Unknown"
        return system_name + " | " + self.name + ", ID: " + str(self.structure_id)

    @property
    def location_display_name(self):
        system_name = self.eve_solar_system.name if self.eve_solar_system else "Unknown"
        return system_name + ": " + self.name


class Program(models.Model):
    """An Eve Online buyback program"""

    class Expiration(models.TextChoices):
        DAY1 = "1 Day", _("1 Day")
        DAY3 = "3 Days", _("3 Days")
        WEEK1 = "1 Week", _("1 Week")
        WEEK2 = "2 Weeks", _("2 Weeks")
        WEEK4 = "4 Weeks", _("4 Weeks")

    class PriceType(models.TextChoices):
        BUY = "Buy", _("Buy")
        SELL = "Sell", _("Sell")
        SPLIT = "Split", _("Split")

    name = models.CharField(
        verbose_name="Name/description",
        max_length=64,
        help_text="A name or a description for this program",
        blank=True,
        default="",
    )

    owner = models.ForeignKey(
        Owner,
        verbose_name="Manager",
        help_text="Character that is used to manage this program.",
        on_delete=models.deletion.CASCADE,
        related_name="+",
    )

    is_corporation = models.BooleanField(
        default=False,
        help_text="If we should use the corporation of the manager as the contract receiver instead of the character.",
    )

    location = models.ManyToManyField(
        Location,
        help_text="The location where contracts should be created at.",
        related_name="+",
    )

    expiration = models.CharField(
        max_length=7,
        choices=Expiration.choices,
        default=Expiration.WEEK2,
        help_text="Expiration time the contracts should bet set to.",
    )

    price_type = models.CharField(
        max_length=7,
        choices=PriceType.choices,
        default=PriceType.BUY,
        help_text="What prices should we use as the source for prices. Default: Buy",
    )

    tax = models.IntegerField(
        verbose_name="Default tax",
        default=0,
        blank=False,
        null=False,
        help_text="A default tax rate in this program that is applied on all items.",
        validators=[MaxValueValidator(100), MinValueValidator(0)],
    )

    hauling_fuel_cost = models.IntegerField(
        verbose_name="Hauling fuel cost per m³",
        default=0,
        help_text="ISK per m³ that will be removed from the buy price ie. to cover jump freighet fuel costs. <b>Should not be used with price dencity modifier</b>",
    )

    price_dencity_modifier = models.BooleanField(
        verbose_name="Price density modifier",
        default=False,
        help_text="Should we modify buy prices for items with high volume and low value ie. T1 industrial hulls. <b>Should not be used with hauling fuel cost</b>",
    )

    compression_price_dencity_modifier = models.BooleanField(
        verbose_name="Ore volume based on compressed volume",
        default=False,
        help_text="Should we use compressed volume for items that can be compressed such as ore and ice in fuel cost and price dencity calculations. If set to False the raw volume is used for volume calculations if the item does not have a compressed price variant available from the use compressed value setting.",
    )

    price_dencity_treshold = models.IntegerField(
        verbose_name="Price density threshold",
        default=0,
        null=True,
        help_text="At what ISK/m3 do we start to apply the low isk dencity tax. Tritanium is 500 ISK/m³ @ 5 ISK per unit price. PLEX is 14,5Trillion ISK/m³ @2.9M per unit price.",
    )

    price_dencity_tax = models.IntegerField(
        verbose_name="Price density tax",
        default=0,
        null=True,
        help_text="How much tax do we apply on the low isk density items.",
        validators=[MaxValueValidator(100), MinValueValidator(0)],
    )

    allow_all_items = models.BooleanField(
        default=True,
        help_text="If true all items are accepted to the buyback program. You can set extra taxes or disallow individual items from the program item section. If set to false you need to add each accepted item into the program item section. Blueprints are not included in all items.",
    )

    use_refined_value = models.BooleanField(
        verbose_name="Ore: Use refined value",
        default=False,
        help_text="Take refined value into account when calculating prices for ore, ice and moon goo",
    )

    use_compressed_value = models.BooleanField(
        verbose_name="Ore: Use compressed value",
        default=False,
        help_text="Take compressed value into account when calculating prices for ore, ice and moon goo",
    )

    use_raw_ore_value = models.BooleanField(
        verbose_name="Ore: Use raw value",
        default=True,
        help_text="Take raw ore value into account when calculating prices for ore, ice and moon goo",
    )

    allow_unpacked_items = models.BooleanField(
        verbose_name="Allow unpacked items",
        default=False,
        help_text="Do you want to allow unpacked items in this program such as assembled ship hulls?",
    )

    refining_rate = models.DecimalField(
        verbose_name="Refining rate",
        max_digits=5,
        decimal_places=2,
        default=0,
        null=True,
        help_text="Refining rate to be used if ore refined value is active",
        validators=[MaxValueValidator(100), MinValueValidator(0)],
    )

    blue_loot_npc_price = models.BooleanField(
        verbose_name="NPC price for: Sleeper Components",
        default=False,
        help_text="Use NPC price as value for blue loot",
    )

    red_loot_npc_price = models.BooleanField(
        verbose_name="NPC price for: Triglavian Survey Database",
        default=False,
        help_text="Use NPC price as value for red loot",
    )

    ope_npc_price = models.BooleanField(
        verbose_name="NPC price for: Overseer's Personal Effects",
        default=False,
        help_text="Use NPC price as value for OPEs",
    )

    bonds_npc_price = models.BooleanField(
        verbose_name="NPC price for: Bounty Encrypted Bonds",
        default=False,
        help_text="Use NPC price as value for SCC Encrypted Bond",
    )

    restricted_to_group = models.ManyToManyField(
        Group,
        blank=True,
        related_name="buybackprogram_require_groups",
        help_text="The group(s) that will be able to see this buyback program. If none is selected program is open for all.",
    )
    restricted_to_state = models.ManyToManyField(
        State,
        blank=True,
        related_name="buybackprogram_require_states",
        help_text="The state(s) that will be able to see this buyback program. If none is selected program is open for all.",
    )

    discord_dm_notification = models.BooleanField(
        verbose_name="Discord direct messages for new contracts",
        default=False,
        help_text="Check if you want to receive a direct message notification each time a new contract is created. <b>Requires aa-discordbot app or discordproxy app to work</b>",
    )

    discord_show_item_list = models.BooleanField(
        verbose_name="Show list of items on discord message",
        default=False,
        help_text="Determines if you want to show the contract items in the discord messages. This applies to both webhooks and direct messages.",
    )

    discord_channel_notification = models.CharField(
        verbose_name="Discord webhook for notifications",
        max_length=256,
        null=True,
        blank=True,
        help_text="Discord webhook to send contract notifications to.",
    )

    class Meta:
        default_permissions = ()

    def clean(self):
        super().clean()
        if (
            self.allow_all_items
            and not self.use_refined_value
            and not self.use_compressed_value
            and not self.use_raw_ore_value
        ):
            raise ValidationError(
                "All items are allowed but not a single pricing method for ores is selected. Please use at least one pricing method for ores if all items is allowed."
            )
        if self.price_dencity_modifier and not self.price_dencity_tax:
            raise ValidationError(
                "Price density is used but value for price density tax is missing"
            )
        if self.price_dencity_modifier and not self.price_dencity_treshold:
            raise ValidationError(
                "Price density is used but value for price density threshold is missing"
            )
        if self.use_refined_value and not self.refining_rate:
            raise ValidationError(
                "Refined value is used for ore pricing method but no refining rate is provided. Provide a refining rate to used with this pricing model."
            )


class ProgramItem(models.Model):
    """Items in the buyback program for a corp"""

    program = models.ForeignKey(
        Program,
        on_delete=models.deletion.CASCADE,
        help_text="What program do these items belong to",
    )
    item_type = models.ForeignKey(
        ItemType,
        on_delete=models.deletion.CASCADE,
        help_text="Select item for special tax",
        related_name="+",
    )
    item_tax = models.IntegerField(
        verbose_name="Item tax adjustment",
        default=0,
        null=True,
        help_text="How much do you want to adjust the default tax on this item. Can be a positive or a negative value.",
        validators=[MaxValueValidator(100), MinValueValidator(-100)],
    )

    disallow_item = models.BooleanField(
        verbose_name="Disallow item in program",
        default=False,
        help_text="You can disallow an item from a buyback location. It will return 0 price if disallowed.",
    )

    class Meta:
        default_permissions = ()
        unique_together = ["program", "item_type"]


class ItemPrices(models.Model):
    eve_type = models.OneToOneField(
        ItemType,
        on_delete=models.deletion.CASCADE,
        unique=True,
        related_name="+",
    )
    buy = models.DecimalField(max_digits=20, decimal_places=2)
    sell = models.DecimalField(max_digits=20, decimal_places=2)
    updated = models.DateTimeField()


class Contract(models.Model):
    assignee_id = models.IntegerField()
    availability = models.CharField(max_length=20)
    contract_id = models.IntegerField(unique=True)
    date_completed = models.DateTimeField(null=True)
    date_expired = models.DateTimeField(null=True)
    date_issued = models.DateTimeField()
    for_corporation = models.BooleanField()
    issuer_corporation_id = models.IntegerField()
    issuer_id = models.IntegerField()
    start_location_id = models.BigIntegerField(null=True)
    location_name = models.CharField(max_length=128, null=True)
    price = models.DecimalField(max_digits=20, decimal_places=2)
    status = models.CharField(max_length=30)
    title = models.CharField(max_length=128)
    volume = models.DecimalField(max_digits=20, decimal_places=2)
    no_tracking = models.BooleanField(default=False)

    def __str__(self) -> str:
        return str(self.contract_id)


class ContractItem(models.Model):
    contract = models.ForeignKey(
        Contract,
        on_delete=models.deletion.CASCADE,
        help_text="What contract do these items belong to",
    )

    eve_type = models.ForeignKey(
        ItemType,
        on_delete=models.deletion.CASCADE,
        help_text="Item type information",
        related_name="+",
    )

    quantity = models.IntegerField()


class ContractNotification(models.Model):
    contract = models.ForeignKey(
        Contract,
        on_delete=models.deletion.CASCADE,
    )

    icon = models.CharField(
        max_length=64,
    )

    color = models.CharField(
        max_length=32,
    )

    header = models.CharField(
        max_length=1024,
        null=True,
        blank=True,
    )

    message = models.CharField(
        max_length=1024,
    )


class Tracking(models.Model):
    program = models.ForeignKey(
        Program,
        null=True,
        on_delete=models.deletion.SET_NULL,
        related_name="+",
    )
    contract = models.ForeignKey(
        Contract,
        null=True,
        blank=True,
        on_delete=models.deletion.SET_NULL,
    )
    issuer_user = models.ForeignKey(
        User,
        on_delete=models.deletion.CASCADE,
        related_name="+",
    )
    value = models.DecimalField(max_digits=20, decimal_places=2, null=False)
    taxes = models.DecimalField(max_digits=20, decimal_places=2, null=False)
    hauling_cost = models.DecimalField(max_digits=20, decimal_places=2, null=False)
    donation = models.DecimalField(
        max_digits=20, decimal_places=2, null=True, blank=True
    )
    net_price = models.DecimalField(max_digits=20, decimal_places=2, null=False)
    tracking_number = models.CharField(max_length=32)
    created_at = models.DateTimeField(null=True, blank=True)
    additional_notes = models.TextField(null=True, blank=True)


class TrackingItem(models.Model):
    tracking = models.ForeignKey(
        Tracking,
        on_delete=models.deletion.CASCADE,
        help_text="What tracking do these items belong to",
    )

    eve_type = models.ForeignKey(
        ItemType,
        on_delete=models.deletion.CASCADE,
        help_text="Item type information",
        related_name="+",
    )

    buy_value = models.DecimalField(max_digits=20, decimal_places=2, null=False)

    quantity = models.IntegerField()


class UserSettings(models.Model):
    """
    User settings
    """

    user = models.ForeignKey(
        User,
        related_name="+",
        null=True,
        blank=True,
        default=None,
        on_delete=models.SET(get_sentinel_user),
    )

    disable_notifications = models.BooleanField(
        default=False,
    )

    class Meta:
        """
        Meta definitions
        """

        default_permissions = ()
        verbose_name = _("User Settings")
        verbose_name_plural = _("User Settings")


class Faq(models.Model):
    header = models.CharField(
        max_length=1024,
    )

    body = models.TextField()


class EveEntityManager(models.Manager):
    def bulk_get_or_create_esi(self, entity_ids: list[int]):
        unique_ids = sorted({eid for eid in entity_ids if eid})
        if not unique_ids:
            return self.none()

        existing = self.filter(id__in=unique_ids)
        existing_ids = set(existing.values_list("id", flat=True))

        missing_ids = [eid for eid in unique_ids if eid not in existing_ids]

        if len(missing_ids) == 0:
            return existing

        new_entities = []
        for missing in utils.batched(missing_ids, 1000):
            names, response = esi.client.Universe.PostUniverseNames(
                body=list(missing)
            ).results(use_etag=False, return_response=True)

            if response is not None and response.status_code == 304:
                continue

            new_entities.extend(
                [
                    self.model(id=item.id, name=item.name, category=item.category)
                    for item in names
                ]
            )

        if new_entities:
            self.bulk_create(new_entities, ignore_conflicts=True)

        return self.filter(id__in=unique_ids)

    def get_or_create_esi(self, entity_id: int):
        entity = self.bulk_get_or_create_esi(entity_ids=[entity_id]).first()
        if entity is None:
            return self.model(
                id=entity_id,
                name=f"Unknown ({entity_id})",
                category=self.model.Category.CHARACTER,
            )
        return entity


class EveEntity(models.Model):
    id = models.BigIntegerField(primary_key=True, null=False, auto_created=False)
    name = models.TextField(null=False)

    class Category(models.TextChoices):
        ALLIANCE = "alliance", _("Alliance")
        CHARACTER = "character", _("Character")
        CONSTELLATION = "constellation", _("Constellation")
        CORPORATION = "corporation", _("Corporation")
        INVENTORY_TYPE = "inventory_type", _("Inventory Type")
        REGION = "region", _("Region")
        SOLAR_SYSTEM = "solar_system", _("Solar System")
        STATION = "station", _("Station")
        FACTION = "faction", _("Faction")

    category = models.TextField(choices=Category.choices, null=False)

    objects = EveEntityManager()
