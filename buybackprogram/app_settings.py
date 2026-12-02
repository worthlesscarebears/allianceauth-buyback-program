import re

from django.conf import settings

from .utils import clean_setting


def get_site_url():  # regex sso url
    regex = r"^(.+)\/s.+"
    matches = re.finditer(regex, settings.ESI_SSO_CALLBACK_URL, re.MULTILINE)
    url = "http://"

    for m in matches:
        url = m.groups()[0]  # first match

    return url


# Hard timeout for tasks in seconds to reduce task accumulation during outages
BUYBACKPROGRAM_TASKS_TIME_LIMIT = clean_setting("BUYBACKPROGRAM_TASKS_TIME_LIMIT", 7200)

# Warning limit for Jita price updates if prices have not been updated
BUYBACKPROGRAM_PRICE_AGE_WARNING_LIMIT = clean_setting(
    "BUYBACKPROGRAM_PRICE_AGE_WARNING_LIMIT", 48
)

# Unused tracking purge limit
BUYBACKPROGRAM_UNUSED_TRACKING_PURGE_LIMIT = clean_setting(
    "BUYBACKPROGRAM_UNUSED_TRACKING_PURGE_LIMIT", 48
)

BUYBACKPROGRAM_TRACK_PREFILL_CONTRACTS = clean_setting(
    "BUYBACKPROGRAM_TRACK_PREFILL_CONTRACTS", True
)

# Tracking number tag
BUYBACKPROGRAM_TRACKING_PREFILL = clean_setting(
    "BUYBACKPROGRAM_TRACKING_PREFILL", "aa-bbp"
)

BUYBACKPROGRAM_PRICE_SOURCE_NAME = clean_setting(
    "BUYBACKPROGRAM_PRICE_SOURCE_NAME", "Jita"
)

BUYBACKPROGRAM_PRICE_INSTANT_PRICES = clean_setting(
    "BUYBACKPROGRAM_PRICE_INSTANT_PRICES", False
)

BUYBACKPROGRAM_PRICE_JANICE_API_KEY = clean_setting(
    "BUYBACKPROGRAM_PRICE_JANICE_API_KEY", ""
)

# Janice market ID (default 2 = Jita 4-4)
BUYBACKPROGRAM_PRICE_JANICE_MARKET = clean_setting(
    "BUYBACKPROGRAM_PRICE_JANICE_MARKET", 2
)

# Cache TTL in minutes for derived ore/material prices stored in ItemPrices
BUYBACKPROGRAM_PRICE_CACHE_TTL_MINUTES = clean_setting(
    "BUYBACKPROGRAM_PRICE_CACHE_TTL_MINUTES", 60
)


def _get_dynamic_setting(name: str, default):
    if hasattr(settings, name):
        value = clean_setting(name, default)
        return default if value is None else value
    return globals()[name]


def get_janice_api_key() -> str:
    return _get_dynamic_setting("BUYBACKPROGRAM_PRICE_JANICE_API_KEY", "") or ""


def get_janice_market() -> int:
    return _get_dynamic_setting("BUYBACKPROGRAM_PRICE_JANICE_MARKET", 2)


def get_price_instant_prices() -> bool:
    return bool(_get_dynamic_setting("BUYBACKPROGRAM_PRICE_INSTANT_PRICES", False))


def get_price_cache_ttl_minutes() -> int:
    return _get_dynamic_setting("BUYBACKPROGRAM_PRICE_CACHE_TTL_MINUTES", 60)


def get_price_age_warning_limit() -> int:
    return _get_dynamic_setting("BUYBACKPROGRAM_PRICE_AGE_WARNING_LIMIT", 48)


def get_price_source_name() -> str:
    return _get_dynamic_setting("BUYBACKPROGRAM_PRICE_SOURCE_NAME", "Jita")


def get_tracking_prefill() -> str:
    return _get_dynamic_setting("BUYBACKPROGRAM_TRACKING_PREFILL", "aa-bbp")


def allianceauth_discordbot_active():
    """
    check if allianceauth-dicordbot is installed and active
    :return:
    """
    return "aadiscordbot" in settings.INSTALLED_APPS


def aa_discordnotify_active():
    """
    check if allianceauth-dicordbot is installed and active
    :return:
    """
    return "discordnotify" in settings.INSTALLED_APPS
