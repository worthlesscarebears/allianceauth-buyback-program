import json
import os
from datetime import datetime, timedelta

from celery import shared_task

from django.conf import settings
from django.core.cache import cache
from django.db import Error
from django.utils import timezone
from esi.errors import TokenError
from esi.exceptions import HTTPServerError

from allianceauth.services.hooks import get_extension_logger
from allianceauth.services.tasks import QueueOnce

from buybackprogram.janice import (  # noqa: F401
    JaniceApiError,
    appraise_items,
    fetch_bulk_prices,
    valid_janice_api_key,
)
from buybackprogram.models import ItemPrices, Owner, Program, Tracking, TrackingItem

from .app_settings import (
    BUYBACKPROGRAM_TASKS_TIME_LIMIT,
    BUYBACKPROGRAM_UNUSED_TRACKING_PURGE_LIMIT,
)

logger = get_extension_logger(__name__)

NORMAL_TASK_PRIORITY = 4

# Create your tasks here
TASK_DEFAULT_KWARGS = {
    "time_limit": BUYBACKPROGRAM_TASKS_TIME_LIMIT,
}

TASK_ESI_KWARGS = {
    **TASK_DEFAULT_KWARGS,
    **{
        "bind": True,
        "autoretry_for": (
            OSError,
            HTTPServerError,
        ),
        "retry_kwargs": {"max_retries": 3},
        "retry_backoff": 30,
    },
}


@shared_task
def update_all_prices():
    prices = list(ItemPrices.objects.select_related("eve_type").all())

    if prices:
        logger.debug(
            "Price setup starting for %s items from Janice API for Jita 4-4..."
            % len(prices)
        )
        try:
            market_data = fetch_bulk_prices([p.eve_type_id for p in prices])
        except JaniceApiError as exc:
            logger.error(
                "Failed to fetch prices from Janice API: %s. Existing prices not updated.",
                exc,
            )
        else:
            logger.debug("Market data fetched, starting database update...")
            now = timezone.now()
            missing_items = []
            for price in prices:
                if price.eve_type_id in market_data:
                    buy, sell = market_data[price.eve_type_id]
                else:
                    missing_items.append(price.eve_type.name)
                    buy = 0
                    sell = 0

                price.buy = buy
                price.sell = sell
                price.updated = now

            try:
                ItemPrices.objects.bulk_update(prices, ["buy", "sell", "updated"])
                logger.debug("All prices successfully updated")
            except Error as e:
                logger.error("Error updating prices: %s" % e)

            if missing_items:
                logger.warning(
                    "%s items missing from Janice API response, prices set to 0.",
                    len(missing_items),
                )
    else:
        logger.debug("No ItemPrices objects found to update.")

    if BUYBACKPROGRAM_UNUSED_TRACKING_PURGE_LIMIT > 0:
        """cleanup unused tracking objects"""
        logger.debug(
            "Starting tracking objects cleanup. Removing tracking objects with no contracts assigned to them that are more than %s hours old "
            % BUYBACKPROGRAM_UNUSED_TRACKING_PURGE_LIMIT
        )

        try:
            deleted_count, _ = Tracking.objects.filter(
                contract_id__isnull=True,
                created_at__lte=timezone.now()
                - timedelta(hours=BUYBACKPROGRAM_UNUSED_TRACKING_PURGE_LIMIT),
            ).delete()
            logger.debug("%s old unlinked tracking objects deleted." % deleted_count)
        except Error as e:
            logger.error("Error deleting old tracking objects: %s" % e)
    else:
        logger.debug(
            "Tracking object time limit is set to %s, no old tracking object purging will happen. "
            % BUYBACKPROGRAM_UNUSED_TRACKING_PURGE_LIMIT
        )


@shared_task(
    **{
        **TASK_ESI_KWARGS,
        **{
            "base": QueueOnce,
            "once": {"keys": ["owner_pk"], "graceful": True},
            "max_retries": None,
        },
    }
)
def update_contracts_for_owner(self, owner_pk):
    """fetches all contracts for owner from ESI"""

    try:
        return _get_owner(owner_pk).update_contracts_esi()
    except TokenError:
        logger.warning("Invalid token provided for owner %s.", owner_pk)
        return None
    except (OSError, HTTPServerError):
        raise
    except Exception:
        logger.exception(
            "An unexpected error occurred while updating contracts for owner %s.",
            owner_pk,
        )
        return None


@shared_task(**TASK_DEFAULT_KWARGS)
def update_all_contracts():
    logger.debug("Starting all contract updates")
    for owner in Owner.objects.all():
        logger.debug("Updating contracts for %s" % owner)
        update_contracts_for_owner.apply_async(
            kwargs={"owner_pk": owner.pk},
            priority=NORMAL_TASK_PRIORITY,
        )


def _get_owner(owner_pk: int) -> Owner:
    """returns the owner or raises exception"""
    try:
        owner = Owner.objects.get(pk=owner_pk)
    except Owner.DoesNotExist:
        raise Owner.DoesNotExist(
            "Requested owner with pk {} does not exist".format(owner_pk)
        )
    return owner


@shared_task(**TASK_DEFAULT_KWARGS)
def update_program_performance():
    programs = Program.objects.all()
    logger.debug("Got programs %s" % programs)
    for program in programs:
        logger.debug("Starting performance calculations for %s" % program.pk)
        firstbench = datetime.now()
        lastbench = datetime.now()
        # Tracker values
        monthstats = {
            "status": {},
            "overall": {"all": {}},
            "items": {},
            "categories": {},
            "donations": {"all": {}},
        }
        allmonths = set()

        # Category to Item mapping
        category2items = {}

        # Export data
        dumpdata = [
            [
                "Contract ID",
                "Date Issued",
                "Date Finished",
                "User ID",
                "Total ISK",
                "Object Cateogry",
                "Object ID",
                "Object Name",
                "Object Quant",
                "Object ISK",
            ]
        ]

        # Get all tracking objects that have a linked contract to them for the user
        tracking_numbers = (
            Tracking.objects.filter(program_id=program.pk)
            .filter(contract__isnull=False)
            .prefetch_related("contract")
        )

        logger.debug(
            "Performance bench: %.2f" % (datetime.now() - lastbench).total_seconds()
        )
        lastbench = datetime.now()
        # Loop all tracking objects
        for tracking in tracking_numbers:
            month = datetime.strftime(tracking.contract.date_issued, "%Y-%m") + "-15"
            allmonths.add(month)

            if month not in monthstats["status"]:
                monthstats["status"][
                    month
                ] = {}  # status of all contracts issued during a given month

            # Gather stats on all contracts' statuses
            if tracking.contract.status not in monthstats["status"][month]:
                monthstats["status"][month][tracking.contract.status] = 0
            monthstats["status"][month][tracking.contract.status] += 1

            # For finished contracts, gather more data
            if tracking.contract.status == "finished":
                # "overall": {"all": {"isk": {}, "q": {}, }
                if month not in monthstats["overall"]["all"]:
                    monthstats["overall"]["all"][month] = [0, 0]  # isk, q
                    monthstats["donations"]["all"][month] = [0, 0]  # isk, q

                monthstats["overall"]["all"][month][0] += tracking.contract.price
                monthstats["overall"]["all"][month][1] += 1

                donation = tracking.donation or 0
                monthstats["donations"]["all"][month][0] += donation
                if donation > 0:
                    monthstats["donations"]["all"][month][1] += 1

                logger.debug(
                    "Performance loop bench: %.2f"
                    % (datetime.now() - lastbench).total_seconds()
                )
                lastbench = datetime.now()
                # Collect ISK data per items
                tracking_items = TrackingItem.objects.filter(
                    tracking=tracking
                ).select_related("eve_type__group")
                date_completed_str = (
                    datetime.strftime(
                        tracking.contract.date_completed, "%Y-%m-%d %H:%M:%S"
                    )
                    if tracking.contract.date_completed
                    else ""
                )
                for item in tracking_items:
                    item_total_isk = item.buy_value * item.quantity
                    if item.eve_type.name not in monthstats["items"]:
                        monthstats["items"][item.eve_type.name] = {}
                    if month not in monthstats["items"][item.eve_type.name]:
                        monthstats["items"][item.eve_type.name][month] = [0, 0]
                    monthstats["items"][item.eve_type.name][month][0] += item_total_isk
                    monthstats["items"][item.eve_type.name][month][1] += item.quantity
                    # cache[tracking.contract.issuer_id] = EveEntity.objects.resolve_name(tracking.contract.issuer_id)

                    # Collect item category data
                    catid = (
                        item.eve_type.group.name if item.eve_type.group else "Unknown"
                    )
                    if catid not in category2items:
                        category2items[catid] = set()
                    category2items[catid].add(item.eve_type.name)

                    if catid not in monthstats["categories"]:
                        monthstats["categories"][catid] = {}
                    if month not in monthstats["categories"][catid]:
                        monthstats["categories"][catid][month] = [0, 0]
                    monthstats["categories"][catid][month][0] += item_total_isk
                    monthstats["categories"][catid][month][1] += item.quantity

                    logger.debug("Processing contract %s" % tracking.contract.id)

                    # Collect data for export
                    dumpdata.append(
                        [
                            tracking.id,
                            datetime.strftime(
                                tracking.contract.date_issued, "%Y-%m-%d %H:%M:%S"
                            ),
                            date_completed_str,
                            tracking.contract.issuer_id,
                            tracking.contract.price,
                            catid,
                            item.eve_type.id,
                            item.eve_type.name,
                            item.quantity,
                            item_total_isk,
                        ]
                    )

        logger.debug(
            "Performance exit loop bench: %.2f"
            % (datetime.now() - lastbench).total_seconds()
        )
        lastbench = datetime.now()
        # Reformat data so that it is easier to use billboard.js
        allmonths = sorted(list(allmonths))

        scaling = {}
        hscaling = {}
        for strata in ("overall", "items", "categories", "donations"):
            scaling[strata] = []
            for yi in monthstats[strata].keys():
                scaling[strata] += [
                    monthstats[strata][yi][x][0] for x in monthstats[strata][yi].keys()
                ]
            if len(scaling[strata]) == 0:
                scaling[strata] = 1
            else:
                scaling[strata] = float(sum(scaling[strata])) / len(scaling[strata])
            for s, h in ((1e9, "Billions"), (1e6, "Millions")):
                if scaling[strata] >= s:
                    scaling[strata] = s
                    hscaling[strata] = h
                    break
            if scaling[strata] < 1e6:
                scaling[strata] = 1
                hscaling[strata] = ""

        # Always set donations to be the same scale as overall since they are plotted together.
        scaling["donations"] = scaling["overall"]
        hscaling["donations"] = hscaling["overall"]

        for strata in ("overall", "items", "categories", "donations"):
            for yi in monthstats[strata].keys():
                y = [[yi], [yi]]
                # Overall ISK
                if strata == "overall":
                    y = [["Bought"], ["Contract count"]]
                # Donation ISK
                if strata == "donations":
                    y = [["Donations"], ["Donation count"]]

                for m in allmonths:
                    if m not in (monthstats[strata][yi]):
                        monthstats[strata][yi][m] = [0, 0]
                    y[0].append(
                        round(float(monthstats[strata][yi][m][0]) / scaling[strata], 3)
                    )
                    y[1].append(float(monthstats[strata][yi][m][1]))
                monthstats[strata][yi] = y
        monthstats["x"] = ["x"] + allmonths

        for cat in category2items:
            category2items[cat] = list(category2items[cat])

        # Break down of categories by last three months:
        lastthree = {}
        for yi in monthstats["categories"].keys():
            calc = monthstats["categories"][yi][0].copy()
            calc.pop(0)
            lastthree[yi] = sum(calc[-3:])

        if len(lastthree.keys()) > 10:
            th = lastthree[sorted(lastthree.keys(), key=lambda x: -lastthree[x])[10]]
            lastthree["Other"] = 0
            for k in list(lastthree.keys()):
                if k != "Other" and lastthree[k] <= th:
                    lastthree["Other"] += lastthree[k]
                    del lastthree[k]

            monthstats["categories"]["Other"] = None
            for k in list(monthstats["categories"].keys()):
                if k not in lastthree:
                    if monthstats["categories"]["Other"] is None:
                        monthstats["categories"]["Other"] = monthstats["categories"][k]
                    else:
                        monthstats["categories"]["Other"][0][1:] = [
                            sum(x)
                            for x in zip(
                                monthstats["categories"]["Other"][0][1:],
                                monthstats["categories"][k][0][1:],
                            )
                        ]
                        monthstats["categories"]["Other"][1][1:] = [
                            sum(x)
                            for x in zip(
                                monthstats["categories"]["Other"][1][1:],
                                monthstats["categories"][k][1][1:],
                            )
                        ]
                    del monthstats["categories"][k]
            monthstats["categories"]["Other"][0][0] = "Other"
            monthstats["categories"]["Other"][1][0] = "Other"

        lastthree = list(lastthree.items())

        # Sanitize CSV data
        for i in range(len(dumpdata)):
            for j in range(len(dumpdata[i])):
                dumpdata[i][j] = str(dumpdata[i][j]).replace(",", " ")

        context = {
            "stats": json.dumps(monthstats),
            "lastthree": json.dumps(lastthree),
            "categories": json.dumps(category2items),
            "export": json.dumps(dumpdata),
            "hscaling": json.dumps(hscaling),
        }
        logger.debug(
            "Performance finished: %.2f" % (datetime.now() - lastbench).total_seconds()
        )
        logger.debug(
            "Performance total: %.2f" % (datetime.now() - firstbench).total_seconds()
        )

        logger.debug(context)

        cache.set(f"buybackprogram:performance:{program.pk}", context, timeout=None)

        if settings.STATIC_ROOT:
            static_path = os.path.join(
                settings.STATIC_ROOT, "buybackprogram/performance_data"
            )
            filename = f"program_performance_{program.pk}.json"
            file_path = os.path.join(static_path, filename)

            try:
                os.makedirs(static_path, exist_ok=True)
                with open(file_path, "w") as file:
                    json.dump(context, file)
            except OSError as exc:
                logger.warning(
                    "Could not write performance data file %s: %s",
                    file_path,
                    exc,
                )
