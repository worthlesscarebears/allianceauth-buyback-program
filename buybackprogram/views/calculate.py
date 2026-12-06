from django.contrib.auth.decorators import login_required, permission_required
from django.shortcuts import redirect, render
from eve_sde.models import ItemType

from allianceauth.services.hooks import get_extension_logger

from buybackprogram import app_settings
from buybackprogram.constants import BLUEPRINT_CATEGORY_ID
from buybackprogram.forms import CalculatorForm
from buybackprogram.helpers import (
    get_item_buy_value,
    get_item_prices,
    get_item_values,
    get_tracking_number,
    has_buy_price,
    item_missing,
    prefetch_prices_for_items,
    user_can_access_program,
)
from buybackprogram.janice import JaniceApiError, appraise_items
from buybackprogram.models import Program
from buybackprogram.utils import messages_plus

logger = get_extension_logger(__name__)

_user_can_access_program = user_can_access_program


@login_required
@permission_required("buybackprogram.basic_access")
def program_calculate(request, program_pk):
    program = (
        Program.objects.select_related(
            "owner__user",
            "owner__corporation",
            "owner__character__character",
        )
        .filter(pk=program_pk)
        .first()
    )

    if program is None:
        return redirect("buybackprogram:index")

    if not _user_can_access_program(request.user, program):
        messages_plus.error(
            request, "You do not have permission to access this buyback program."
        )
        return redirect("buybackprogram:index")

    buyback_data = []
    contract_price_data = None
    tracking_number = None
    form_donation = 0
    additional_notes = ""

    if request.method != "POST":
        form = CalculatorForm()
    else:
        form = CalculatorForm(request.POST)

        if form.is_valid():
            form_items = form.cleaned_data["items"]
            form_donation = form.cleaned_data["donation"] or 0
            additional_notes = form.cleaned_data["additional_notes"] or ""

            try:
                appraisal = appraise_items(form_items)

                if appraisal.failures:
                    messages_plus.warning(
                        request,
                        f"Some items could not be parsed by Janice: {appraisal.failures}",
                    )

                appraisal_items = appraisal.items or []
                eids = [item.item_type.eid for item in appraisal_items]
                item_types_by_id = {
                    it.id: it
                    for it in ItemType.objects.filter(id__in=eids).select_related(
                        "group__category", "market_group"
                    )
                }

                (
                    prices_by_type_id,
                    compressed_by_type_id,
                    materials_by_type_id,
                    program_items_by_type_id,
                ) = prefetch_prices_for_items(
                    appraisal_items, item_types_by_id, program
                )
            except JaniceApiError as exc:
                logger.error("Janice API error during buyback calculation: %s", exc)
                messages_plus.error(
                    request,
                    f"Unable to calculate prices using Janice: {exc}",
                )
                appraisal_items = []
                item_types_by_id = {}
                prices_by_type_id = {}
                compressed_by_type_id = {}
                materials_by_type_id = {}
                program_items_by_type_id = {}

            for item in appraisal_items:
                item_accepted = True
                notes = []

                item_type = item_types_by_id.get(item.item_type.eid)

                if item_type is not None:
                    item_name = item_type.name
                    if (
                        item_type.group
                        and item_type.group.category_id == BLUEPRINT_CATEGORY_ID
                    ):
                        item_accepted = False
                        category_name = (
                            item_type.group.category.name
                            if item_type.group.category
                            else "Blueprint"
                        )
                        notes.append(
                            {
                                "icon": "fa-print",
                                "color": "orange",
                                "message": "%s belongs to category %s. Blueprints are not accepted."
                                % (item_name, category_name),
                            }
                        )
                else:
                    item_name = (
                        item.item_type.name or f"Unknown item ({item.item_type.eid})"
                    )
                    item_accepted = False
                    notes.append(
                        {
                            "icon": "fa-skull-crossbones",
                            "color": "red",
                            "message": "%s not found in EVE SDE database. It is most likely a new item not yet loaded via `esde_load_sde` or a renamed unpacked item."
                            % item_name,
                        }
                    )

                if item_accepted:
                    item_prices = get_item_prices(
                        item_type,
                        item,
                        program,
                        prices_cache=prices_by_type_id,
                        compressed_map=compressed_by_type_id,
                        materials_map=materials_by_type_id,
                        program_items_map=program_items_by_type_id,
                    )
                    item_values = get_item_values(
                        item_type,
                        item_prices,
                        program,
                        program_items_map=program_items_by_type_id,
                    )
                    buyback_data.append(
                        {
                            "type_data": item_type,
                            "item_prices": item_prices,
                            "item_values": item_values,
                        }
                    )
                else:
                    buyback_data.append(
                        {
                            "type_data": item_type,
                            "item_prices": {
                                "notes": notes,
                                "raw_prices": False,
                                "material_prices": False,
                                "compression_prices": False,
                                "npc_prices": False,
                            },
                            "item_values": item_missing(item_name, item.amount),
                        }
                    )

            if buyback_data:
                contract_price_data = get_item_buy_value(
                    buyback_data, program, form_donation
                )
                logger.debug(
                    "Calculated contract net total is %s",
                    contract_price_data["contract_net_total"],
                )

                has_accepted_items = any(
                    entry["type_data"] and has_buy_price(entry["item_prices"])
                    for entry in buyback_data
                )
                if has_accepted_items:
                    tracking = get_tracking_number(
                        request.user,
                        program,
                        form_donation,
                        buyback_data,
                        contract_price_data,
                        additional_notes,
                    )
                    tracking_number = tracking.tracking_number

    context = {
        "program": program,
        "form": form,
        "donation": form_donation,
        "buyback_data": buyback_data,
        "contract_price_data": contract_price_data,
        "tracking_number": tracking_number,
        "price_source": app_settings.get_price_source_name(),
    }

    return render(request, "buybackprogram/program_calculate.html", context)
