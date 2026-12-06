import uuid
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import FieldError
from django.db import Error
from django.db.models import Q
from django.utils import timezone
from eve_sde.models import ItemType, ItemTypeMaterials

from allianceauth.services.hooks import get_extension_logger

from buybackprogram import app_settings
from buybackprogram.constants import (
    ASTEROID_CATEGORY_ID,
    BLUE_LOOT_TYPE_IDS,
    BONDS_EVE_GROUPS,
    OPE_EVE_GROUPS,
    ORE_EVE_GROUPS,
    RED_LOOT_TYPE_IDS,
)
from buybackprogram.janice import (
    JaniceAppraisalItem,
    extract_janice_prices,
    fetch_bulk_prices,
)
from buybackprogram.models import ItemPrices, ProgramItem, Tracking, TrackingItem
from buybackprogram.notes import (
    note_compressed_price_used,
    note_item_disallowed,
    note_item_specific_tax,
    note_missing_jita_buy,
    note_missing_npc_price,
    note_missing_typematerials,
    note_no_price_data,
    note_npc_price,
    note_price_dencity_tax,
    note_price_outdated,
    note_raw_price_used,
    note_refined_price_used,
    note_unpublished_item,
)

logger = get_extension_logger(__name__)


def _to_decimal(value) -> Decimal:
    if value is None or value is False:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _select_price(buy: Decimal, sell: Decimal, price_type: str) -> Decimal:
    if price_type == "Sell":
        return sell
    if price_type == "Split":
        return (buy + sell) / Decimal("2")
    return buy


def _effective_volume(eve_type) -> Decimal:
    if eve_type is None:
        return Decimal("0")
    raw_vol = (
        eve_type.packaged_volume
        if eve_type.packaged_volume is not None and eve_type.packaged_volume > 0
        else eve_type.volume
    )
    if raw_vol is None:
        return Decimal("0")
    vol = _to_decimal(raw_vol)
    return vol if vol > 0 else Decimal("0")


def user_can_access_program(user, program) -> bool:
    if program.owner.user == user:
        return True

    restricted_groups = program.restricted_to_group.all()
    if restricted_groups.exists():
        if not user.groups.filter(pk__in=restricted_groups.values("pk")).exists():
            return False

    restricted_states = program.restricted_to_state.all()
    if restricted_states.exists():
        user_state = getattr(getattr(user, "profile", None), "state", None)
        if not user_state or not restricted_states.filter(pk=user_state.pk).exists():
            return False

    return True


def _tax_multiplier(program_tax, item_tax, density_tax) -> tuple[Decimal, Decimal]:
    total_tax = (
        _to_decimal(program_tax) + _to_decimal(item_tax) + _to_decimal(density_tax)
    )
    effective_tax = min(total_tax, Decimal("100"))
    multiplier = (Decimal("100") - effective_tax) / Decimal("100")
    return effective_tax, multiplier


def _append_if_truthy(notes_list: list, note) -> None:
    if note:
        notes_list.append(note)


def _get_item_en_name(item_type: ItemType) -> str:
    return getattr(item_type, "name_en", None) or item_type.name or ""


def _compressed_name_for(name: str) -> str:
    if name.startswith("Compressed "):
        return name
    return f"Compressed {name}"


def _lookup_compressed_types_by_names(wanted_names: set[str]) -> dict[str, ItemType]:
    if not wanted_names:
        return {}
    try:
        qs = ItemType.objects.filter(
            Q(name_en__in=wanted_names) | Q(name__in=wanted_names)
        )
    except FieldError:
        qs = ItemType.objects.filter(name__in=wanted_names)

    result: dict[str, ItemType] = {}
    for compressed_type in qs:
        en_name = getattr(compressed_type, "name_en", None)
        if en_name:
            result[en_name] = compressed_type
        if compressed_type.name:
            result[compressed_type.name] = compressed_type
    return result


def _get_compressed_type(compression_prices) -> ItemType | None:
    if not compression_prices:
        return None
    cached = compression_prices.get("item_type")
    if cached is not None:
        return cached
    return ItemType.objects.filter(id=compression_prices["id"]).first()


def _upsert_item_prices(
    price_map: dict[int, tuple[Decimal, Decimal]],
    updated,
) -> dict[int, ItemPrices]:
    if not price_map:
        return {}

    existing = {
        p.eve_type_id: p
        for p in ItemPrices.objects.filter(eve_type_id__in=price_map.keys())
    }
    to_update = []
    to_create = []
    result: dict[int, ItemPrices] = {}

    for eve_type_id, (buy, sell) in price_map.items():
        if eve_type_id in existing:
            obj = existing[eve_type_id]
            obj.buy = buy
            obj.sell = sell
            obj.updated = updated
            to_update.append(obj)
            result[eve_type_id] = obj
        else:
            obj = ItemPrices(
                eve_type_id=eve_type_id,
                buy=buy,
                sell=sell,
                updated=updated,
            )
            to_create.append(obj)
            result[eve_type_id] = obj

    if to_update:
        ItemPrices.objects.bulk_update(to_update, ["buy", "sell", "updated"])
    if to_create:
        ItemPrices.objects.bulk_create(to_create, ignore_conflicts=True)

    return result


def get_item_tax(program, item_id, program_items_map=None) -> int:
    if program_items_map is not None:
        program_item_settings = program_items_map.get(item_id)
    else:
        program_item_settings = ProgramItem.objects.filter(
            program=program, item_type_id=item_id
        ).first()

    if program_item_settings and program_item_settings.item_tax is not None:
        return int(program_item_settings.item_tax)
    return 0


def use_npc_price(item, program) -> bool:
    group_id = getattr(item, "group_id", None)
    if group_id is None and getattr(item, "group", None) is not None:
        group_id = item.group.id

    if item.id in BLUE_LOOT_TYPE_IDS and program.blue_loot_npc_price:
        return True
    if item.id in RED_LOOT_TYPE_IDS and program.red_loot_npc_price:
        return True
    if group_id in OPE_EVE_GROUPS and program.ope_npc_price:
        return True
    if group_id in BONDS_EVE_GROUPS and program.bonds_npc_price:
        return True
    return False


def get_or_create_prices(item_id: int) -> ItemPrices:
    try:
        return ItemPrices.objects.get(eve_type_id=item_id)
    except ItemPrices.DoesNotExist:
        logger.debug(
            "Item %s does not have prices stored in database, fetching from Janice ...",
            item_id,
        )
        fetched = fetch_bulk_prices([item_id])
        buy, sell = fetched.get(item_id, (Decimal("0"), Decimal("0")))
        updated = timezone.now()
        try:
            price, _ = ItemPrices.objects.update_or_create(
                eve_type_id=item_id,
                defaults={"buy": buy, "sell": sell, "updated": updated},
            )
            return price
        except Error as exc:
            raise RuntimeError(f"Error storing prices for {item_id}: {exc}") from exc


def prefetch_prices_for_items(appraisal_items, item_types_by_id, program):
    now = timezone.now()
    pasted_type_ids = list(item_types_by_id.keys())

    program_items_by_type_id = {
        pi.item_type_id: pi
        for pi in ProgramItem.objects.filter(
            program=program, item_type_id__in=pasted_type_ids
        )
    }

    # 1. Collect pasted type IDs (Janice /appraisal has an upstream bug where
    # sellPrice5DayMedian mirrors buyPrice5DayMedian, so we resolve accurate
    # 5-day median buy & sell prices via fresh ItemPrices cache + single batched
    # /pricer call for all pasted and derived items).
    all_needed_type_ids: set[int] = set()
    for appraisal_item in appraisal_items:
        eid = appraisal_item.item_type.eid
        if eid in item_types_by_id:
            all_needed_type_ids.add(eid)

    # 2. Identify derived type IDs (refined materials & compressed ore variants)
    ore_types = [t for t in item_types_by_id.values() if is_ore(t)]
    ore_ids = [t.id for t in ore_types]

    materials_by_type_id: dict[int, list[ItemTypeMaterials]] = {}
    if ore_ids and program.use_refined_value:
        materials_by_type_id = {oid: [] for oid in ore_ids}
        materials_qs = ItemTypeMaterials.objects.filter(
            item_type_id__in=ore_ids,
            material_item_type__isnull=False,
            quantity__isnull=False,
        ).select_related("material_item_type")
        for material in materials_qs:
            materials_by_type_id[material.item_type_id].append(material)
            all_needed_type_ids.add(material.material_item_type_id)

    compressed_by_type_id: dict[int, ItemType] = {}
    if ore_types and (
        program.use_compressed_value or program.compression_price_dencity_modifier
    ):
        wanted_names: set[str] = set()
        for ore in ore_types:
            en_name = _get_item_en_name(ore)
            if en_name.startswith("Compressed "):
                compressed_by_type_id[ore.id] = ore
                all_needed_type_ids.add(ore.id)
            elif en_name:
                wanted_names.add(_compressed_name_for(en_name))

        found_compressed = _lookup_compressed_types_by_names(wanted_names)
        for ore in ore_types:
            if ore.id in compressed_by_type_id:
                continue
            en_name = _get_item_en_name(ore)
            compressed_name = _compressed_name_for(en_name)
            compressed_type = found_compressed.get(compressed_name)
            if compressed_type is not None:
                compressed_by_type_id[ore.id] = compressed_type
                all_needed_type_ids.add(compressed_type.id)

    # 3. Resolve all needed prices from fresh DB cache, then single bulk /pricer call
    prices_by_type_id: dict[int, ItemPrices] = {}
    if all_needed_type_ids:
        ttl_minutes = app_settings.get_price_cache_ttl_minutes()
        cutoff = now - timedelta(minutes=ttl_minutes)
        cached_qs = ItemPrices.objects.filter(
            eve_type_id__in=all_needed_type_ids,
            updated__gte=cutoff,
        )
        for cached in cached_qs:
            prices_by_type_id[cached.eve_type_id] = cached

        still_missing = [
            tid for tid in all_needed_type_ids if tid not in prices_by_type_id
        ]
        if still_missing:
            fetched = fetch_bulk_prices(still_missing)
            to_upsert = {
                tid: fetched.get(tid, (Decimal("0"), Decimal("0")))
                for tid in still_missing
            }
            prices_by_type_id.update(_upsert_item_prices(to_upsert, now))

    return (
        prices_by_type_id,
        compressed_by_type_id,
        materials_by_type_id,
        program_items_by_type_id,
    )


def is_ore(item_type_or_group_id) -> bool:
    if isinstance(item_type_or_group_id, int):
        return item_type_or_group_id in ORE_EVE_GROUPS
    if item_type_or_group_id is None:
        return False

    group_id = getattr(item_type_or_group_id, "group_id", None)
    if group_id in ORE_EVE_GROUPS:
        return True

    group = getattr(item_type_or_group_id, "group", None)
    return bool(
        group
        and (group.category_id == ASTEROID_CATEGORY_ID or group.id in ORE_EVE_GROUPS)
    )


def has_buy_price(item) -> bool:
    logger.debug("Has buy price: Value is set to %s", item)

    raw_prices = item.get("raw_prices")
    raw_enabled = bool(raw_prices and raw_prices.get("raw_price_used", True))
    material_enabled = bool(item.get("material_prices"))
    compression_prices = item.get("compression_prices")
    compression_enabled = bool(
        compression_prices and compression_prices.get("compressed_price_used", True)
    )
    npc_enabled = bool(item.get("npc_prices"))

    return raw_enabled or material_enabled or compression_enabled or npc_enabled


def get_price_dencity_tax(
    program, item_value, item_volume, item_quantity=1, is_ore=False
) -> int:
    if not program.price_dencity_modifier:
        logger.debug(
            "ISK density: Program price density modifier is set to %s, no density calculations applied",
            program.price_dencity_modifier,
        )
        return 0

    if item_volume is None or _to_decimal(item_volume) <= 0:
        logger.debug("ISK density: Item has no volume, no density calculations applied")
        return 0

    if item_value is None or _to_decimal(item_value) <= 0:
        logger.debug("ISK density: Item has no value, no density calculations applied")
        return 0

    density = _to_decimal(item_value) / _to_decimal(item_volume)
    threshold = _to_decimal(program.price_dencity_treshold or 0)

    logger.debug(
        "ISK density: Item density is %s ISK/m³ (value=%s, volume=%s, threshold=%s)",
        density,
        item_value,
        item_volume,
        threshold,
    )

    if density < threshold:
        tax = int(program.price_dencity_tax or 0)
        logger.debug(
            "ISK density: Density %s is under threshold %s, applying extra tax %s%%",
            density,
            threshold,
            tax,
        )
        return tax

    return 0


def get_item_prices(
    item_type,
    item: JaniceAppraisalItem,
    program,
    prices_cache=None,
    compressed_map=None,
    materials_map=None,
    program_items_map=None,
):
    notes = []
    display_name = item_type.name
    en_name = _get_item_en_name(item_type)
    quantity = item.amount

    if program_items_map is not None:
        program_item_settings = program_items_map.get(item_type.id)
    else:
        program_item_settings = ProgramItem.objects.filter(
            program=program, item_type_id=item_type.id
        ).first()

    if prices_cache is not None and item_type.id in prices_cache:
        item_price = prices_cache[item_type.id]
    elif isinstance(item, JaniceAppraisalItem):
        buy, sell = extract_janice_prices(item)
        item_price = ItemPrices(
            eve_type_id=item_type.id,
            buy=buy,
            sell=sell,
            updated=timezone.now(),
        )
    else:
        item_price = get_or_create_prices(item_type.id)

    # Check what items are allowed
    if program.allow_all_items:
        item_disallowed = bool(
            program_item_settings and program_item_settings.disallow_item
        )
    else:
        item_disallowed = (not program_item_settings) or bool(
            program_item_settings.disallow_item
        )

    if item_disallowed:
        _append_if_truthy(notes, note_item_disallowed(item_disallowed, display_name))

    # Unpublished or non-market item check
    if not item_type.published or not item_type.market_group:
        item_disallowed = True
        _append_if_truthy(notes, note_unpublished_item(item_type))
        logger.debug(
            "%s published status is %s and market group is %s, item disallowed: %s",
            display_name,
            item_type.published,
            item_type.market_group,
            item_disallowed,
        )

    logger.debug("%s is disallowed: %s", display_name, item_disallowed)

    if not item_disallowed:
        item_is_ore = is_ore(item_type)
        raw_buy = _to_decimal(item_price.buy)
        raw_sell = _to_decimal(item_price.sell)
        raw_price_used = not (item_is_ore and not program.use_raw_ore_value)

        item_raw_price = {
            "id": item_type.id,
            "volume": _effective_volume(item_type),
            "quantity": quantity,
            "buy": raw_buy,
            "sell": raw_sell,
            "raw_price_used": raw_price_used,
        }

        npc_enabled = use_npc_price(item_type, program)
        selected_price = _select_price(raw_buy, raw_sell, program.price_type)
        if raw_price_used and not npc_enabled and selected_price == 0:
            _append_if_truthy(
                notes, note_missing_jita_buy(selected_price, display_name)
            )

        # Check price age
        if item_price.updated is not None:
            update_timediff = (
                timezone.now() - item_price.updated
            ).total_seconds() / 3600
            logger.debug("Raw price data was updated %s hours ago", update_timediff)
            if update_timediff > app_settings.get_price_age_warning_limit():
                _append_if_truthy(
                    notes, note_price_outdated(update_timediff, display_name)
                )

        # Refined variant materials
        if item_is_ore and program.use_refined_value:
            item_material_price = []

            if materials_map is not None:
                type_materials = materials_map.get(item_type.id, [])
            else:
                type_materials = list(
                    ItemTypeMaterials.objects.filter(
                        item_type_id=item_type.id,
                        material_item_type__isnull=False,
                        quantity__isnull=False,
                    ).select_related("material_item_type")
                )

            _append_if_truthy(
                notes, note_missing_typematerials(type_materials, display_name)
            )

            portion_size = item_type.portion_size or 1
            if portion_size <= 0:
                portion_size = 1
            portion_dec = Decimal(portion_size)
            qty_dec = Decimal(quantity)

            for material in type_materials:
                if material.quantity is None or material.material_item_type is None:
                    continue

                mat_type = material.material_item_type
                if prices_cache is not None and mat_type.id in prices_cache:
                    material_price = prices_cache[mat_type.id]
                else:
                    material_price = get_or_create_prices(mat_type.id)

                mat_qty_dec = Decimal(material.quantity)
                material_quantity = (mat_qty_dec * qty_dec) / portion_dec
                unit_quantity = mat_qty_dec / portion_dec

                item_material_price.append(
                    {
                        "id": mat_type.id,
                        "name": mat_type.name,
                        "quantity": material_quantity,
                        "unit_quantity": unit_quantity,
                        "buy": _to_decimal(material_price.buy),
                        "sell": _to_decimal(material_price.sell),
                    }
                )

            logger.debug("Prices: Got refined values for %s", display_name)
        else:
            item_material_price = False
            logger.debug("Prices: No refined value used for %s", display_name)

        # Compressed variant (only when ore AND compressed pricing or compressed volume modifier is enabled)
        compressed_type_prices = False
        if item_is_ore and (
            program.use_compressed_value or program.compression_price_dencity_modifier
        ):
            if compressed_map is not None:
                compressed_type = compressed_map.get(item_type.id)
            else:
                compressed_name = _compressed_name_for(en_name)
                if compressed_name == en_name:
                    compressed_type = item_type
                else:
                    compressed_type = _lookup_compressed_types_by_names(
                        {compressed_name}
                    ).get(compressed_name)

            if compressed_type is not None:
                if prices_cache is not None and compressed_type.id in prices_cache:
                    compression_price = prices_cache[compressed_type.id]
                else:
                    compression_price = get_or_create_prices(compressed_type.id)

                compressed_type_prices = {
                    "id": compressed_type.id,
                    "item_type": compressed_type,
                    "quantity": quantity,
                    "buy": _to_decimal(compression_price.buy),
                    "sell": _to_decimal(compression_price.sell),
                    "compressed_price_used": bool(program.use_compressed_value),
                }
                logger.debug(
                    "Prices: Got compression prices %s ISK for %s based on %s",
                    compression_price.buy,
                    compressed_type.name,
                    display_name,
                )
            else:
                logger.debug("Prices: No compressed variant found for %s", display_name)
        else:
            logger.debug(
                "Prices: No compression required/available for %s", display_name
            )

        # NPC prices
        if npc_enabled:
            if item_type.base_price is not None and item_type.base_price > 0:
                npc_base = _to_decimal(item_type.base_price)
                npc_type_prices = {
                    "id": item_type.id,
                    "quantity": quantity,
                    "buy": npc_base,
                    "sell": npc_base,
                }
                logger.debug("Prices: Got NPC buy price for %s", display_name)
            else:
                npc_type_prices = False
                _append_if_truthy(notes, note_missing_npc_price(display_name))
        else:
            logger.debug(
                "Prices: No NPC prices required/available for %s", display_name
            )
            npc_type_prices = False

        enabled_variants = sum(
            [
                bool(item_raw_price and item_raw_price["raw_price_used"]),
                bool(item_material_price),
                bool(compressed_type_prices and program.use_compressed_value),
                bool(npc_type_prices),
            ]
        )
        has_price_variants = enabled_variants > 1

        prices = {
            "quantity": quantity,
            "type_prices": item_price,
            "raw_prices": item_raw_price,
            "material_prices": item_material_price,
            "compression_prices": compressed_type_prices,
            "npc_prices": npc_type_prices,
            "has_price_variants": has_price_variants,
            "is_disallowed": False,
            "notes": notes,
        }
    else:
        prices = {
            "quantity": quantity,
            "type_prices": item_price,
            "raw_prices": False,
            "material_prices": False,
            "compression_prices": False,
            "npc_prices": False,
            "has_price_variants": False,
            "is_disallowed": True,
            "notes": notes,
        }

    return prices


def get_item_values(item_type, item_prices, program, program_items_map=None):
    item_is_ore = is_ore(item_type)
    program_tax = _to_decimal(program.tax or 0)
    item_tax = _to_decimal(get_item_tax(program, item_type.id, program_items_map))

    # RAW VARIANT VALUES
    raw_enabled = False
    if item_prices["raw_prices"] and item_prices["raw_prices"]["raw_price_used"]:
        quantity = item_prices["raw_prices"]["quantity"]
        qty_dec = Decimal(quantity)
        buy = _to_decimal(item_prices["raw_prices"]["buy"])
        sell = _to_decimal(item_prices["raw_prices"]["sell"])
        price = _select_price(buy, sell, program.price_type)

        volume = _effective_volume(item_type)
        if (
            item_is_ore
            and program.compression_price_dencity_modifier
            and item_prices["compression_prices"]
        ):
            compressed_version = _get_compressed_type(item_prices["compression_prices"])
            compressed_vol = _effective_volume(compressed_version)
            if compressed_vol > 0:
                volume = compressed_vol

        price_dencity = (price / volume) if volume > 0 else False
        price_dencity_tax = _to_decimal(
            get_price_dencity_tax(program, price, volume, quantity, item_is_ore)
        )
        total_tax, tax_multiplier = _tax_multiplier(
            program_tax, item_tax, price_dencity_tax
        )

        type_raw_value = qty_dec * price
        type_value = type_raw_value * tax_multiplier

        raw_item = {
            "id": item_type.id,
            "name": item_type.name,
            "quantity": quantity,
            "buy": buy,
            "sell": sell,
            "program_tax": program_tax,
            "item_tax": item_tax,
            "price_dencity_tax": price_dencity_tax,
            "total_tax": total_tax,
            "price_dencity": price_dencity,
            "unit_value": price * tax_multiplier,
            "raw_value": type_raw_value,
            "value": type_value,
            "is_buy_value": False,
            "notes": [],
        }
        _append_if_truthy(
            raw_item["notes"],
            note_price_dencity_tax(raw_item["name"], price_dencity, price_dencity_tax),
        )
        _append_if_truthy(
            raw_item["notes"],
            note_item_specific_tax(item_type.name, item_tax),
        )
        raw_enabled = True
    else:
        raw_item = {
            "unit_value": False,
            "value": False,
            "total_tax": False,
            "raw_value": False,
        }

    # REFINED VARIANT VALUES
    refined_enabled = False
    if item_prices["material_prices"] and program.use_refined_value:
        density_price = Decimal("0")
        density_volume = Decimal("0")
        density_qty = item_prices["quantity"]

        if (
            program.compression_price_dencity_modifier
            and item_prices["compression_prices"]
        ):
            compressed_version = _get_compressed_type(item_prices["compression_prices"])
            compressed_vol = _effective_volume(compressed_version)
            if compressed_vol > 0:
                density_volume = compressed_vol
                density_price = _select_price(
                    _to_decimal(item_prices["compression_prices"]["buy"]),
                    _to_decimal(item_prices["compression_prices"]["sell"]),
                    program.price_type,
                )
                density_qty = item_prices["compression_prices"]["quantity"]

        if density_volume <= 0 and item_prices["raw_prices"]:
            density_volume = _effective_volume(item_type)
            density_price = _select_price(
                _to_decimal(item_prices["raw_prices"]["buy"]),
                _to_decimal(item_prices["raw_prices"]["sell"]),
                program.price_type,
            )
            density_qty = item_prices["raw_prices"]["quantity"]

        price_dencity = (
            (density_price / density_volume) if density_volume > 0 else False
        )
        price_dencity_tax = _to_decimal(
            get_price_dencity_tax(
                program, density_price, density_volume, density_qty, item_is_ore
            )
        )
        total_tax, tax_multiplier = _tax_multiplier(
            program_tax, item_tax, price_dencity_tax
        )
        refining_rate = _to_decimal(program.refining_rate or 0) / Decimal("100")

        refined = {
            "materials": [],
            "buy": Decimal("0"),
            "unit_value": Decimal("0"),
            "total_tax": total_tax,
            "raw_value": Decimal("0"),
            "item_tax": item_tax,
            "value": Decimal("0"),
            "is_buy_value": False,
            "notes": [],
        }
        _append_if_truthy(
            refined["notes"],
            note_price_dencity_tax(item_type.name, price_dencity, price_dencity_tax),
        )

        for material in item_prices["material_prices"]:
            mat_name = material.get("name")
            if mat_name is None:
                mat_obj = ItemType.objects.filter(id=material["id"]).first()
                mat_name = mat_obj.name if mat_obj else str(material["id"])

            mat_quantity = _to_decimal(material["quantity"])
            mat_unit_quantity = _to_decimal(material["unit_quantity"])
            buy = _to_decimal(material["buy"])
            sell = _to_decimal(material["sell"])
            price = _select_price(buy, sell, program.price_type)

            mat_raw_value = mat_quantity * refining_rate * price
            mat_value = mat_raw_value * tax_multiplier

            r = {
                "id": material["id"],
                "name": mat_name,
                "quantity": mat_quantity * refining_rate,
                "buy": buy,
                "sell": sell,
                "program_tax": program_tax,
                "item_tax": item_tax,
                "price_dencity_tax": price_dencity_tax,
                "total_tax": total_tax,
                "price_dencity": price_dencity,
                "unit_value": price * tax_multiplier,
                "raw_value": mat_raw_value,
                "value": mat_value,
                "notes": [],
            }
            _append_if_truthy(
                r["notes"],
                note_price_dencity_tax(
                    item_type.name, price_dencity, price_dencity_tax
                ),
            )
            refined["materials"].append(r)

            refined["buy"] += buy
            refined["value"] += mat_value
            refined["raw_value"] += mat_raw_value
            refined["unit_value"] += (
                price * tax_multiplier * mat_unit_quantity * refining_rate
            )

        refined_enabled = len(refined["materials"]) > 0

    if not refined_enabled:
        refined = {
            "value": False,
            "buy": False,
            "raw_value": False,
            "total_tax": False,
            "unit_value": False,
            "notes": False,
        }

    # COMPRESSION VARIANT VALUES
    compressed_enabled = False
    if item_prices["compression_prices"] and program.use_compressed_value:
        compressed_version = _get_compressed_type(item_prices["compression_prices"])
        if compressed_version is not None:
            quantity = item_prices["compression_prices"]["quantity"]
            qty_dec = Decimal(quantity)
            buy = _to_decimal(item_prices["compression_prices"]["buy"])
            sell = _to_decimal(item_prices["compression_prices"]["sell"])
            price = _select_price(buy, sell, program.price_type)

            compressed_vol = _effective_volume(compressed_version)
            price_dencity = (price / compressed_vol) if compressed_vol > 0 else False
            price_dencity_tax = _to_decimal(
                get_price_dencity_tax(
                    program, price, compressed_vol, quantity, item_is_ore
                )
            )
            total_tax, tax_multiplier = _tax_multiplier(
                program_tax, item_tax, price_dencity_tax
            )

            compression_raw_value = qty_dec * price
            compression_value = compression_raw_value * tax_multiplier

            compressed = {
                "id": compressed_version.id,
                "name": compressed_version.name,
                "quantity": quantity,
                "buy": buy,
                "sell": sell,
                "program_tax": program_tax,
                "item_tax": item_tax,
                "price_dencity_tax": price_dencity_tax,
                "total_tax": total_tax,
                "price_dencity": price_dencity,
                "unit_value": price * tax_multiplier,
                "raw_value": compression_raw_value,
                "value": compression_value,
                "is_buy_value": False,
                "notes": [],
            }
            _append_if_truthy(
                compressed["notes"],
                note_price_dencity_tax(
                    compressed_version.name, price_dencity, price_dencity_tax
                ),
            )
            _append_if_truthy(
                compressed["notes"],
                note_item_specific_tax(compressed_version.name, item_tax),
            )
            compressed_enabled = True

    if not compressed_enabled:
        compressed = {
            "value": False,
            "raw_value": False,
            "total_tax": False,
            "unit_value": False,
        }

    # NPC VARIANT VALUES
    npc_enabled = False
    if item_prices["npc_prices"]:
        quantity = item_prices["npc_prices"]["quantity"]
        qty_dec = Decimal(quantity)
        npc_base = _to_decimal(item_prices["npc_prices"]["buy"])
        price = npc_base

        volume = _effective_volume(item_type)
        price_dencity = (price / volume) if volume > 0 else False
        price_dencity_tax = _to_decimal(
            get_price_dencity_tax(program, price, volume, quantity, item_is_ore)
        )
        total_tax, tax_multiplier = _tax_multiplier(
            program_tax, item_tax, price_dencity_tax
        )

        type_raw_value = qty_dec * price
        type_value = type_raw_value * tax_multiplier

        npc_item = {
            "id": item_type.id,
            "name": item_type.name,
            "quantity": quantity,
            "buy": npc_base,
            "sell": npc_base,
            "program_tax": program_tax,
            "item_tax": item_tax,
            "price_dencity_tax": price_dencity_tax,
            "total_tax": total_tax,
            "price_dencity": price_dencity,
            "unit_value": price * tax_multiplier,
            "raw_value": type_raw_value,
            "value": type_value,
            "is_buy_value": False,
            "notes": [],
        }
        _append_if_truthy(
            npc_item["notes"],
            note_price_dencity_tax(npc_item["name"], price_dencity, price_dencity_tax),
        )
        _append_if_truthy(
            npc_item["notes"],
            note_item_specific_tax(item_type.name, item_tax),
        )
        npc_enabled = True
    else:
        npc_item = {
            "unit_value": False,
            "value": False,
            "total_tax": False,
            "raw_value": False,
        }

    # If there are no price variations at all for the item
    if not has_buy_price(item_prices):
        if not item_prices.get("is_disallowed"):
            item_prices["notes"].append(note_no_price_data(item_type.name))
        raw_enabled = False
        raw_item = {
            "id": item_type.id,
            "name": item_type.name,
            "quantity": item_prices["quantity"],
            "buy": False,
            "sell": False,
            "program_tax": False,
            "item_tax": False,
            "price_dencity_tax": False,
            "total_tax": False,
            "price_dencity": False,
            "unit_value": False,
            "raw_value": False,
            "value": False,
            "is_buy_value": False,
            "notes": [],
        }

    # Single winning variant selection
    winner_kind = None
    winner = None
    if npc_enabled:
        winner_kind = "npc"
        winner = npc_item
    else:
        candidates = []
        if raw_enabled:
            candidates.append(("normal", raw_item))
        if refined_enabled:
            candidates.append(("refined", refined))
        if compressed_enabled:
            candidates.append(("compressed", compressed))
        if candidates:
            winner_kind, winner = max(candidates, key=lambda c: c[1]["value"])

    if winner is not None:
        winner["is_buy_value"] = True
        buy_value = winner["value"]
        raw_value = winner["raw_value"]
        unit_value = winner["unit_value"]
        tax_value = winner["total_tax"]

        if winner_kind == "normal":
            if item_prices["has_price_variants"]:
                item_prices["notes"].append(note_raw_price_used(raw_item["name"]))
            _append_if_truthy(
                item_prices["notes"],
                note_price_dencity_tax(
                    raw_item["name"],
                    raw_item["price_dencity"],
                    raw_item["price_dencity_tax"],
                ),
            )
            _append_if_truthy(
                item_prices["notes"],
                note_item_specific_tax(raw_item["name"], raw_item["item_tax"]),
            )
        elif winner_kind == "npc":
            item_prices["notes"].append(note_npc_price(npc_item["name"]))
            _append_if_truthy(
                item_prices["notes"],
                note_price_dencity_tax(
                    npc_item["name"],
                    npc_item["price_dencity"],
                    npc_item["price_dencity_tax"],
                ),
            )
            _append_if_truthy(
                item_prices["notes"],
                note_item_specific_tax(npc_item["name"], npc_item["item_tax"]),
            )
        elif winner_kind == "refined":
            item_prices["notes"].append(note_refined_price_used(item_type.name))
            for note in refined["notes"]:
                _append_if_truthy(item_prices["notes"], note)
            _append_if_truthy(
                item_prices["notes"],
                note_item_specific_tax(item_type.name, refined["item_tax"]),
            )
        elif winner_kind == "compressed":
            item_prices["notes"].append(note_compressed_price_used(compressed["name"]))
            _append_if_truthy(
                item_prices["notes"],
                note_price_dencity_tax(
                    compressed["name"],
                    compressed["price_dencity"],
                    compressed["price_dencity_tax"],
                ),
            )
            _append_if_truthy(
                item_prices["notes"],
                note_item_specific_tax(compressed["name"], compressed["item_tax"]),
            )
    else:
        buy_value = Decimal("0")
        raw_value = Decimal("0")
        unit_value = Decimal("0")
        tax_value = Decimal("0")

    values = {
        "name": item_type.name,
        "quantity": item_prices["quantity"],
        "normal": raw_item,
        "refined": refined,
        "compressed": compressed,
        "npc": npc_item,
        "type_value": raw_item["value"],
        "material_value": refined["value"],
        "compression_value": compressed["value"],
        "npc_value": npc_item["value"],
        "unit_value": unit_value,
        "raw_value": raw_value,
        "tax_value": tax_value,
        "buy_value": buy_value,
    }

    return values


def get_item_buy_value(buyback_data, program, donation):
    total_all_items = Decimal("0")
    total_all_items_raw = Decimal("0")
    total_hauling_cost = Decimal("0")
    total_volume = Decimal("0")

    hauling_cost_per_m3 = _to_decimal(program.hauling_fuel_cost or 0)

    for item in buyback_data:
        total_all_items_raw += _to_decimal(item["item_values"]["raw_value"])
        total_all_items += _to_decimal(item["item_values"]["buy_value"])

        if item["type_data"] and has_buy_price(item["item_prices"]):
            item_volume = _effective_volume(item["type_data"])
            compression_prices = item["item_prices"].get("compression_prices")
            if compression_prices and (
                program.use_compressed_value
                or program.compression_price_dencity_modifier
            ):
                compressed_version = _get_compressed_type(compression_prices)
                compressed_vol = _effective_volume(compressed_version)
                if compressed_vol > 0:
                    item_volume = compressed_vol

            quantity = _to_decimal(item["item_values"]["quantity"])
            line_volume = item_volume * quantity
            total_volume += line_volume

            if hauling_cost_per_m3 > 0:
                total_hauling_cost += line_volume * hauling_cost_per_m3

    if donation and donation > 0:
        total_donation = total_all_items * (_to_decimal(donation) / Decimal("100"))
    else:
        total_donation = Decimal("0")

    contract_net_total = total_all_items - total_hauling_cost - total_donation

    return {
        "total_all_items_raw": total_all_items_raw,
        "total_all_items": total_all_items,
        "total_tax_amount": total_all_items_raw - total_all_items,
        "total_donation_amount": total_donation,
        "hauling_cost": hauling_cost_per_m3,
        "total_hauling_cost": total_hauling_cost,
        "contract_net_total": contract_net_total,
        "contract_total_volume": total_volume,
    }


def item_missing(item_name, quantity):
    return {
        "name": item_name,
        "quantity": quantity,
        "normal": False,
        "refined": False,
        "compressed": False,
        "npc": False,
        "type_value": False,
        "material_value": False,
        "compression_value": False,
        "npc_value": False,
        "unit_value": False,
        "raw_value": False,
        "tax_value": False,
        "buy_value": False,
    }


def get_tracking_number(
    user, program, form_donation, buyback_data, contract_price_data, additional_notes
):
    tracking_number = (
        f"{app_settings.get_tracking_prefill()}-{uuid.uuid4().hex[:8].upper()}"
    )

    logger.debug(
        "Contract net total for tracking %s is %s",
        tracking_number,
        contract_price_data["contract_net_total"],
    )

    tracking = Tracking(
        program=program,
        issuer_user=user,
        value=_to_decimal(contract_price_data["total_all_items_raw"]),
        taxes=_to_decimal(contract_price_data["total_tax_amount"]),
        hauling_cost=_to_decimal(contract_price_data["total_hauling_cost"]),
        donation=_to_decimal(contract_price_data["total_donation_amount"]),
        net_price=_to_decimal(contract_price_data["contract_net_total"]),
        tracking_number=tracking_number,
        created_at=timezone.now(),
        additional_notes=additional_notes or "",
    )
    tracking.save()

    objs = []
    for item in buyback_data:
        if item["type_data"] and has_buy_price(item["item_prices"]):
            objs.append(
                TrackingItem(
                    tracking=tracking,
                    eve_type=item["type_data"],
                    buy_value=_to_decimal(item["item_values"]["unit_value"]),
                    quantity=item["item_values"]["quantity"],
                )
            )

    if objs:
        try:
            TrackingItem.objects.bulk_create(objs)
            logger.debug("Successfully created items for tracking %s", tracking_number)
        except Error as exc:
            logger.error("Error creating tracking items: %s", exc)

    return tracking
