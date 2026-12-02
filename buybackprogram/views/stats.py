import json
import os
from collections import defaultdict
from datetime import datetime

from django.conf import settings
from django.contrib.auth.decorators import login_required, permission_required
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from allianceauth.authentication.models import CharacterOwnership
from allianceauth.services.hooks import get_extension_logger

from buybackprogram.app_settings import BUYBACKPROGRAM_TRACK_PREFILL_CONTRACTS
from buybackprogram.helpers import user_can_access_program
from buybackprogram.notes import (
    note_missing_from_contract,
    note_missing_from_tracking,
    note_quantity_missing_from_contract,
    note_quantity_missing_from_tracking,
)
from buybackprogram.utils import messages_plus

from ..models import (
    Contract,
    ContractItem,
    ContractNotification,
    EveEntity,
    Owner,
    Program,
    Tracking,
    TrackingItem,
)

logger = get_extension_logger(__name__)


def _resolve_entity_names(entity_ids) -> dict[int, str]:
    unique_ids = list({eid for eid in entity_ids if eid is not None})
    if not unique_ids:
        return {}
    entities = EveEntity.objects.bulk_get_or_create_esi(unique_ids)
    return {entity.id: entity.name for entity in entities}


@login_required
@permission_required("buybackprogram.basic_access")
def my_stats(request):
    # List for valid contracts to be displayed
    valid_contracts = []
    contract_notes = []

    # Tracker values
    values = {
        "outstanding": 0,
        "finished": 0,
        "outstanding_count": 0,
        "finished_count": 0,
    }

    # Request user owned characters
    characters = CharacterOwnership.objects.filter(user=request.user).values_list(
        "character__character_id", flat=True
    )

    # Get all tracking objects that have a linked contract to them for the user
    tracking_numbers = list(
        Tracking.objects.filter(contract__isnull=False)
        .filter(contract__issuer_id__in=characters)
        .filter(
            Q(contract__status="finished")
            | Q(contract__date_expired__gte=timezone.now())
        )
        .select_related("contract")
    )

    entity_ids = set()
    for tracking in tracking_numbers:
        entity_ids.add(tracking.contract.issuer_id)
        entity_ids.add(tracking.contract.assignee_id)
    entity_names = _resolve_entity_names(entity_ids)

    # Loop tracking objects to see if we have any contracts
    for tracking in tracking_numbers:
        # Get notes for this contract
        tracking.contract.notes = ContractNotification.objects.filter(
            contract=tracking.contract
        )

        # Walk the tracker values for contracts
        if tracking.contract.status == "outstanding":
            values["outstanding"] += tracking.contract.price
            values["outstanding_count"] += 1
        if tracking.contract.status == "finished":
            values["finished"] += tracking.contract.price
            values["finished_count"] += 1

        # Get the name for the issuer
        tracking.contract.issuer_name = entity_names.get(
            tracking.contract.issuer_id, f"Unknown ({tracking.contract.issuer_id})"
        )

        # Get the name for the assignee
        tracking.contract.assignee_name = entity_names.get(
            tracking.contract.assignee_id, f"Unknown ({tracking.contract.assignee_id})"
        )

        # Add contract to the valid contract list
        valid_contracts.append(tracking)
        contract_notes.append(tracking.contract.notes)

    context = {
        "contracts": valid_contracts,
        "contract_notes": contract_notes,
        "values": values,
        "mine": True,
    }

    return render(request, "buybackprogram/stats.html", context)


@login_required
def leaderboard(request, program_pk):
    program = get_object_or_404(
        Program.objects.select_related("owner__user"), pk=program_pk
    )

    if not user_can_access_program(request.user, program) or not (
        program.owner.user == request.user
        or request.user.has_perm("buybackprogram.see_leaderboard")
    ):
        raise PermissionDenied

    # Tracker values
    monthstats = {
        "users": {},  # monthly stats per user
        "userinfo": {},  # profile information per user
        "months": None,  # all months
    }
    # Get all tracking objects that have a linked contract to them for the user
    tracking_numbers = list(
        Tracking.objects.filter(program_id=program_pk)
        .filter(contract__isnull=False)
        .select_related("contract")
    )

    finished_trackings = [
        tracking
        for tracking in tracking_numbers
        if tracking.contract.status == "finished"
    ]
    entity_names = _resolve_entity_names(
        tracking.contract.issuer_id for tracking in finished_trackings
    )

    # Loop all finished tracking objects
    for tracking in finished_trackings:
        month = datetime.strftime(tracking.contract.date_issued, "%Y-%m:%B %Y")
        if month not in monthstats["users"]:
            monthstats["users"][month] = {}  # User data per month

        # Collect ISK data per user
        user = tracking.contract.issuer_id
        if user not in monthstats["users"][month]:
            monthstats["users"][month][user] = [
                0,  # contract total
                0,  # donation total
            ]
        monthstats["users"][month][user][0] += float(tracking.contract.price)
        monthstats["users"][month][user][1] += float(tracking.donation or 0)

        if user not in monthstats["userinfo"]:
            monthstats["userinfo"][user] = {
                "name": entity_names.get(user, f"Unknown ({user})"),
                "pic": f"https://images.evetech.net/characters/{user}/portrait?size=32",
            }

    monthstats["months"] = sorted(list(monthstats["users"].keys()))
    context = {
        "stats": json.dumps(monthstats),
        "program": program,
    }

    return render(request, "buybackprogram/leaderboards.html", context)


@login_required
def program_performance(request, program_pk):
    program = get_object_or_404(
        Program.objects.select_related("owner__user"), pk=program_pk
    )

    if not user_can_access_program(request.user, program) or not (
        program.owner.user == request.user
        or request.user.has_perm("buybackprogram.see_performance")
    ):
        raise PermissionDenied

    cache_key = f"buybackprogram:performance:{program_pk}"
    data = cache.get(cache_key)

    if data is None and settings.STATIC_ROOT:
        static_path = os.path.join(
            settings.STATIC_ROOT, "buybackprogram/performance_data"
        )
        filename = f"program_performance_{program_pk}.json"
        file_path = os.path.join(static_path, filename)

        try:
            with open(file_path, "r") as file:
                data = json.load(file)
        except FileNotFoundError:
            data = None

    if data is None:
        messages_plus.error(
            request,
            "Error: The performance data file is missing for this program. Please generate the report first.",
        )
        return render(
            request,
            "buybackprogram/performance.html",
            {"has_data": False, "program": program},
        )

    context = dict(data)
    context["has_data"] = True
    context["program"] = program

    return render(request, "buybackprogram/performance.html", context)


@login_required
@permission_required("buybackprogram.manage_programs")
def program_stats(request):
    # List for valid contracts to be displayed
    valid_contracts = []
    untracked_contracts = False

    # Tracker values
    values = {
        "outstanding": 0,
        "finished": 0,
        "outstanding_count": 0,
        "finished_count": 0,
        "untracked_count": 0,
    }

    # Request user owned characters
    characters = CharacterOwnership.objects.filter(user=request.user).values_list(
        "character__character_id", flat=True
    )

    # Request user owned corporations
    corporations = CharacterOwnership.objects.filter(user=request.user).values_list(
        "character__corporation_id", flat=True
    )

    # Get all tracking objects that have a linked contract to them for the user
    tracking_numbers = list(
        Tracking.objects.filter(contract__isnull=False)
        .filter(
            Q(contract__assignee_id__in=characters)
            | Q(contract__assignee_id__in=corporations)
        )
        .filter(
            Q(contract__status="finished")
            | Q(contract__date_expired__gte=timezone.now())
        )
        .select_related("contract")
    )

    entity_ids = set()
    for tracking in tracking_numbers:
        entity_ids.add(tracking.contract.issuer_id)
        entity_ids.add(tracking.contract.assignee_id)

    untracked_list = []
    if BUYBACKPROGRAM_TRACK_PREFILL_CONTRACTS:
        untracked_list = list(
            Contract.objects.filter(
                Q(assignee_id__in=characters) | Q(assignee_id__in=corporations)
            ).filter(no_tracking=True, status="outstanding")
        )
        for contract in untracked_list:
            entity_ids.add(contract.issuer_id)
            entity_ids.add(contract.assignee_id)

    entity_names = _resolve_entity_names(entity_ids)

    # Loop tracking objects to see if we have any contracts
    for tracking in tracking_numbers:
        # Get notes for this contract
        tracking.contract.notes = ContractNotification.objects.filter(
            contract=tracking.contract
        )

        # Walk the tracker values for contracts
        if tracking.contract.status == "outstanding":
            values["outstanding"] += tracking.contract.price
            values["outstanding_count"] += 1
        if tracking.contract.status == "finished":
            values["finished"] += tracking.contract.price
            values["finished_count"] += 1

        # Get the name for the issuer
        tracking.contract.issuer_name = entity_names.get(
            tracking.contract.issuer_id, f"Unknown ({tracking.contract.issuer_id})"
        )

        # Get the name for the assignee
        tracking.contract.assignee_name = entity_names.get(
            tracking.contract.assignee_id, f"Unknown ({tracking.contract.assignee_id})"
        )

        # Add contract to the valid contract list
        valid_contracts.append(tracking)

    if BUYBACKPROGRAM_TRACK_PREFILL_CONTRACTS:
        untracked_contracts = untracked_list

        logger.debug("Got %s untracked contracts" % len(untracked_contracts))

        for contract in untracked_contracts:
            values["untracked_count"] += 1

            # Get notes for this contract
            contract.notes = ContractNotification.objects.filter(contract=contract)

            # Get the name for the issuer
            contract.issuer_name = entity_names.get(
                contract.issuer_id, f"Unknown ({contract.issuer_id})"
            )

            # Get the name for the assignee
            contract.assignee_name = entity_names.get(
                contract.assignee_id, f"Unknown ({contract.assignee_id})"
            )

    context = {
        "contracts": valid_contracts,
        "untracked_contracts": untracked_contracts,
        "values": values,
        "mine": False,
        "BUYBACKPROGRAM_TRACK_PREFILL_CONTRACTS": BUYBACKPROGRAM_TRACK_PREFILL_CONTRACTS,
    }

    return render(request, "buybackprogram/stats.html", context)


@login_required
@permission_required("buybackprogram.see_all_statics")
def program_stats_all(request):
    # List for valid contracts to be displayed
    valid_contracts = []

    untracked_contracts = False

    # Tracker values
    values = {
        "outstanding": 0,
        "finished": 0,
        "outstanding_count": 0,
        "finished_count": 0,
        "untracked_count": 0,
    }

    # Get all tracking objects that have a linked contract to them for the user
    tracking_numbers = list(
        Tracking.objects.filter(contract__isnull=False)
        .filter(
            Q(contract__status="finished")
            | Q(contract__date_expired__gte=timezone.now())
        )
        .select_related("contract")
    )

    entity_ids = set()
    for tracking in tracking_numbers:
        entity_ids.add(tracking.contract.issuer_id)
        entity_ids.add(tracking.contract.assignee_id)

    untracked_list = []
    if BUYBACKPROGRAM_TRACK_PREFILL_CONTRACTS:
        untracked_list = list(
            Contract.objects.filter(no_tracking=True, status="outstanding")
        )
        for contract in untracked_list:
            entity_ids.add(contract.issuer_id)
            entity_ids.add(contract.assignee_id)

    entity_names = _resolve_entity_names(entity_ids)

    # Loop tracking objects to see if we have any contracts
    for tracking in tracking_numbers:
        # Get notes for this contract
        tracking.contract.notes = ContractNotification.objects.filter(
            contract=tracking.contract
        )

        # Walk the tracker values for contracts
        if tracking.contract.status == "outstanding":
            values["outstanding"] += tracking.contract.price
            values["outstanding_count"] += 1
        if tracking.contract.status == "finished":
            values["finished"] += tracking.contract.price
            values["finished_count"] += 1

        # Get the name for the issuer
        tracking.contract.issuer_name = entity_names.get(
            tracking.contract.issuer_id, f"Unknown ({tracking.contract.issuer_id})"
        )
        # Get the name for the assignee
        tracking.contract.assignee_name = entity_names.get(
            tracking.contract.assignee_id, f"Unknown ({tracking.contract.assignee_id})"
        )

        valid_contracts.append(tracking)

    if BUYBACKPROGRAM_TRACK_PREFILL_CONTRACTS:
        untracked_contracts = untracked_list

        logger.debug("Got %s untracked contracts" % len(untracked_contracts))

        for contract in untracked_contracts:
            values["untracked_count"] += 1

            # Get notes for this contract
            contract.notes = ContractNotification.objects.filter(contract=contract)

            # Get the name for the issuer
            contract.issuer_name = entity_names.get(
                contract.issuer_id, f"Unknown ({contract.issuer_id})"
            )

            # Get the name for the assignee
            contract.assignee_name = entity_names.get(
                contract.assignee_id, f"Unknown ({contract.assignee_id})"
            )

    context = {
        "contracts": valid_contracts,
        "untracked_contracts": untracked_contracts,
        "values": values,
        "mine": False,
        "BUYBACKPROGRAM_TRACK_PREFILL_CONTRACTS": BUYBACKPROGRAM_TRACK_PREFILL_CONTRACTS,
    }

    return render(request, "buybackprogram/stats.html", context)


@login_required
@permission_required("buybackprogram.basic_access")
def contract_details(request, contract_title):
    tracking = get_object_or_404(
        Tracking.objects.select_related(
            "contract", "program", "program__owner", "issuer_user"
        ),
        tracking_number=contract_title,
    )

    contract = tracking.contract
    if contract is None:
        messages_plus.error(
            request,
            "No contract is currently linked to this tracking number.",
        )
        return redirect("buybackprogram:my_stats")

    is_authorized = (
        tracking.issuer_user == request.user
        or (
            tracking.program is not None and tracking.program.owner.user == request.user
        )
        or request.user.has_perm("buybackprogram.see_all_statics")
    )

    if not is_authorized:
        user_characters = set(
            CharacterOwnership.objects.filter(user=request.user).values_list(
                "character__character_id", flat=True
            )
        )
        is_corp_manager = (
            request.user.has_perm("buybackprogram.manage_programs")
            and Owner.objects.filter(
                user=request.user, corporation__corporation_id=contract.assignee_id
            ).exists()
        )
        if (
            contract.issuer_id in user_characters
            or contract.assignee_id in user_characters
            or is_corp_manager
        ):
            is_authorized = True

    if not is_authorized:
        messages_plus.error(
            request,
            "You do not have permission to view this contract.",
        )
        return redirect("buybackprogram:index")

    # Get notes for this contract
    notes = ContractNotification.objects.filter(contract=contract)

    # Get items for this contract and tracking
    contract_items = list(
        ContractItem.objects.filter(contract=contract).select_related("eve_type")
    )
    tracking_items = list(
        TrackingItem.objects.filter(tracking=tracking).select_related("eve_type")
    )

    # Aggregate quantities by eve_type_id so duplicate stacks don't cause false mismatches
    contract_qty_by_type = defaultdict(int)
    for contract_item in contract_items:
        contract_qty_by_type[contract_item.eve_type_id] += contract_item.quantity

    tracking_qty_by_type = defaultdict(int)
    for tracking_item in tracking_items:
        tracking_qty_by_type[tracking_item.eve_type_id] += tracking_item.quantity

    # Find the difference in the created contract and original calculation
    for tracking_item in tracking_items:
        tracking_notes = []

        item_match = tracking_item.eve_type_id in contract_qty_by_type
        quantity_match = (
            item_match
            and contract_qty_by_type[tracking_item.eve_type_id]
            == tracking_qty_by_type[tracking_item.eve_type_id]
        )

        tracking_item.item_match = item_match

        if not item_match:
            tracking_notes.append(note_missing_from_contract(tracking_item.eve_type))
        elif not quantity_match:
            tracking_notes.append(
                note_quantity_missing_from_contract(tracking_item.eve_type)
            )

        tracking_item.notes = tracking_notes

    for contract_item in contract_items:
        contract_notes = []

        item_match = contract_item.eve_type_id in tracking_qty_by_type
        quantity_match = (
            item_match
            and contract_qty_by_type[contract_item.eve_type_id]
            == tracking_qty_by_type[contract_item.eve_type_id]
        )

        contract_item.item_match = item_match

        if not item_match:
            contract_notes.append(note_missing_from_tracking(contract_item.eve_type))
        elif not quantity_match:
            contract_notes.append(
                note_quantity_missing_from_tracking(contract_item.eve_type)
            )

        contract_item.notes = contract_notes

    entity_names = _resolve_entity_names([contract.issuer_id, contract.assignee_id])

    # Get the name for the issuer
    contract.issuer_name = entity_names.get(
        contract.issuer_id, f"Unknown ({contract.issuer_id})"
    )

    # Get the name for the assignee
    contract.assignee_name = entity_names.get(
        contract.assignee_id, f"Unknown ({contract.assignee_id})"
    )

    # Sort lists by reverse quantity order
    contract_items = sorted(contract_items, key=lambda x: -x.quantity)
    tracking_items = sorted(tracking_items, key=lambda x: -x.quantity)

    context = {
        "notes": notes,
        "contract": contract,
        "contract_items": contract_items,
        "tracking": tracking,
        "tracking_items": tracking_items,
    }

    return render(request, "buybackprogram/contract_details.html", context)
