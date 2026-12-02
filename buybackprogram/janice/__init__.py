from datetime import datetime
from decimal import Decimal
from enum import Enum

import requests
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from allianceauth.services.hooks import get_extension_logger

from buybackprogram import app_settings
from buybackprogram.utils import batched

logger = get_extension_logger(__name__)

JANICE_API_BASE_URL = "https://janice.e-351.com/api/rest/v2"
JANICE_TIMEOUT_SECONDS = 30
JANICE_KEY_CHECK_TIMEOUT_SECONDS = 15
JANICE_PRICER_BATCH_SIZE = 1000


class JaniceApiError(Exception):
    """Raised when a Janice API request fails or returns an invalid response."""


class JaniceBaseModel(BaseModel):
    model_config = ConfigDict(
        extra="ignore",
        populate_by_name=True,
    )


class JaniceAppraisalDesignation(str, Enum):
    appraisal = "appraisal"
    wtb = "wtb"
    wts = "wts"


class JaniceAppraisalPricing(str, Enum):
    buy = "buy"
    split = "split"
    sell = "sell"
    purchase = "purchase"


class JaniceAppraisalPricingVariant(str, Enum):
    immediate = "immediate"
    top5percent = "top5percent"


class JanicePricerMarket(JaniceBaseModel):
    id: int
    name: str | None = None


class JaniceItemType(JaniceBaseModel):
    eid: int
    name: str | None = None
    volume: float = 0.0
    packaged_volume: float = Field(default=0.0, alias="packagedVolume")


class JaniceAppraisalValues(JaniceBaseModel):
    total_buy_price: float = Field(default=0.0, alias="totalBuyPrice")
    total_split_price: float = Field(default=0.0, alias="totalSplitPrice")
    total_sell_price: float = Field(default=0.0, alias="totalSellPrice")


class JaniceAppraisalItemValues(JaniceBaseModel):
    buy_price: float = Field(default=0.0, alias="buyPrice")
    split_price: float = Field(default=0.0, alias="splitPrice")
    sell_price: float = Field(default=0.0, alias="sellPrice")
    buy_price_total: float | None = Field(default=None, alias="buyPriceTotal")
    split_price_total: float | None = Field(default=None, alias="splitPriceTotal")
    sell_price_total: float | None = Field(default=None, alias="sellPriceTotal")
    buy_price_5_day_median: float = Field(alias="buyPrice5DayMedian")
    split_price_5_day_median: float = Field(default=0.0, alias="splitPrice5DayMedian")
    sell_price_5_day_median: float = Field(alias="sellPrice5DayMedian")
    buy_price_30_day_median: float = Field(default=0.0, alias="buyPrice30DayMedian")
    split_price_30_day_median: float = Field(default=0.0, alias="splitPrice30DayMedian")
    sell_price_30_day_median: float = Field(default=0.0, alias="sellPrice30DayMedian")


class JaniceAppraisalItem(JaniceBaseModel):
    id: int | None = None
    amount: int
    buy_order_count: int = Field(default=0, alias="buyOrderCount")
    buy_volume: int = Field(default=0, alias="buyVolume")
    sell_order_count: int = Field(default=0, alias="sellOrderCount")
    sell_volume: int = Field(default=0, alias="sellVolume")
    effective_prices: JaniceAppraisalItemValues | None = Field(
        default=None, alias="effectivePrices"
    )
    immediate_prices: JaniceAppraisalItemValues = Field(alias="immediatePrices")
    top5_average_prices: JaniceAppraisalItemValues = Field(alias="top5AveragePrices")
    total_volume: float = Field(default=0.0, alias="totalVolume")
    total_packaged_volume: float = Field(default=0.0, alias="totalPackagedVolume")
    item_type: JaniceItemType = Field(alias="itemType")


class JanicePricerItem(JaniceBaseModel):
    date: datetime | None = None
    market: JanicePricerMarket | None = None
    buy_order_count: int = Field(default=0, alias="buyOrderCount")
    buy_volume: int = Field(default=0, alias="buyVolume")
    sell_order_count: int = Field(default=0, alias="sellOrderCount")
    sell_volume: int = Field(default=0, alias="sellVolume")
    effective_prices: JaniceAppraisalItemValues | None = Field(
        default=None, alias="effectivePrices"
    )
    immediate_prices: JaniceAppraisalItemValues = Field(alias="immediatePrices")
    top5_average_prices: JaniceAppraisalItemValues = Field(alias="top5AveragePrices")
    item_type: JaniceItemType = Field(alias="itemType")


class JaniceAppraisal(JaniceBaseModel):
    id: int
    created: datetime | None = None
    expires: datetime | None = None
    dataset_time: datetime | None = Field(default=None, alias="datasetTime")
    code: str | None = None
    designation: JaniceAppraisalDesignation | str | None = None
    pricing: JaniceAppraisalPricing | str | None = None
    pricing_variant: JaniceAppraisalPricingVariant | str | None = Field(
        default=None, alias="pricingVariant"
    )
    price_percentage: float | None = Field(default=None, alias="pricePercentage")
    comment: str | None = None
    is_compactized: bool | None = Field(default=None, alias="isCompactized")
    input: str | None = None
    failures: str | None = None
    market: JanicePricerMarket | None = None
    total_volume: float | None = Field(default=None, alias="totalVolume")
    total_packaged_volume: float | None = Field(
        default=None, alias="totalPackagedVolume"
    )
    effective_prices: JaniceAppraisalValues | None = Field(
        default=None, alias="effectivePrices"
    )
    immediate_prices: JaniceAppraisalValues | None = Field(
        default=None, alias="immediatePrices"
    )
    top5_average_prices: JaniceAppraisalValues | None = Field(
        default=None, alias="top5AveragePrices"
    )
    items: list[JaniceAppraisalItem] | None = None


def _get_headers(api_key: str) -> dict[str, str]:
    return {
        "Content-Type": "text/plain",
        "X-ApiKey": api_key,
        "accept": "application/json",
    }


def _require_api_key() -> str:
    api_key = app_settings.get_janice_api_key().strip()
    if not api_key:
        raise JaniceApiError("Janice API key is not configured.")
    return api_key


def extract_janice_prices(
    prices_obj: JaniceAppraisalItem | JanicePricerItem,
    instant: bool | None = None,
) -> tuple[Decimal, Decimal]:
    if instant is None:
        instant = app_settings.get_price_instant_prices()

    price_bucket = (
        prices_obj.immediate_prices if instant else prices_obj.top5_average_prices
    )
    buy = Decimal(str(price_bucket.buy_price_5_day_median))
    sell = Decimal(str(price_bucket.sell_price_5_day_median))
    return buy, sell


def valid_janice_api_key() -> bool:
    api_key = app_settings.get_janice_api_key().strip()
    if not api_key:
        return False

    try:
        response = requests.get(
            f"{JANICE_API_BASE_URL}/markets",
            headers=_get_headers(api_key),
            timeout=JANICE_KEY_CHECK_TIMEOUT_SECONDS,
        )
        if response.status_code != 200:
            logger.debug(
                "Janice API key check failed with status %s", response.status_code
            )
            return False
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        logger.debug("Janice API key check failed: %s", exc)
        return False

    if isinstance(payload, dict) and "status" in payload:
        logger.debug("Janice API status: %s", payload)
        return False

    return True


def appraise_items(text: str) -> JaniceAppraisal:
    api_key = _require_api_key()
    market = app_settings.get_janice_market()
    instant = app_settings.get_price_instant_prices()

    params = {
        "market": market,
        "designation": "appraisal",
        "pricing": "buy",
        "pricingVariant": "immediate" if instant else "top5percent",
        "persist": "false",
        "compactize": "true",
        "pricePercentage": "1",
    }
    data = text if text.isascii() else text.encode("utf-8")

    try:
        response = requests.post(
            f"{JANICE_API_BASE_URL}/appraisal",
            params=params,
            data=data,
            headers=_get_headers(api_key),
            timeout=JANICE_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        payload = response.json()
        return JaniceAppraisal.model_validate(payload)
    except (requests.RequestException, ValueError, ValidationError) as exc:
        raise JaniceApiError(f"Janice appraisal request failed: {exc}") from exc


def fetch_bulk_prices(type_ids: list[int]) -> dict[int, tuple[Decimal, Decimal]]:
    unique_ids = list(dict.fromkeys(int(x) for x in type_ids))
    if not unique_ids:
        return {}

    api_key = _require_api_key()
    market = app_settings.get_janice_market()
    headers = _get_headers(api_key)
    results: dict[int, tuple[Decimal, Decimal]] = {}

    for batch in batched(unique_ids, JANICE_PRICER_BATCH_SIZE):
        try:
            response = requests.post(
                f"{JANICE_API_BASE_URL}/pricer",
                params={"market": market},
                data="\n".join(str(x) for x in batch),
                headers=headers,
                timeout=JANICE_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, list):
                raise JaniceApiError(
                    "Unexpected Janice pricer response: expected a JSON list."
                )
            for entry in payload:
                pricer_item = JanicePricerItem.model_validate(entry)
                results[pricer_item.item_type.eid] = extract_janice_prices(pricer_item)
        except JaniceApiError:
            raise
        except (requests.RequestException, ValueError, ValidationError) as exc:
            raise JaniceApiError(f"Janice bulk pricer request failed: {exc}") from exc

    return results
