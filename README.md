# Buyback Program

[![PyPI - Version](https://img.shields.io/pypi/v/worthlesscarebears-allianceauth-buyback-program?style=for-the-badge)](https://pypi.org/project/worthlesscarebears-allianceauth-buyback-program)

An Alliance Auth app for creating buyback programs and calculating prices for buyback contracts. Forked from [allianceauth-buyback-program](https://gitlab.com/paulipa/allianceauth-buyback-program) to use [django-eveonline-sde](https://github.com/Solar-Helix-Independent-Transport/django-eveonline-sde) and live [Janice](https://janice.e-351.com/) pricing.

## Settings

`BUYBACKPROGRAM_PRICE_JANICE_API_KEY` is required. All other settings are optional and show their defaults below.

```python
# Buyback Program
# Janice API key used for appraisals and bulk price lookups (required)
BUYBACKPROGRAM_PRICE_JANICE_API_KEY = ""
# Janice market ID (2 = Jita 4-4)
BUYBACKPROGRAM_PRICE_JANICE_MARKET = 2
# Display name of the price source shown in the UI
BUYBACKPROGRAM_PRICE_SOURCE_NAME = "Jita"
# Use immediate 5-day median prices instead of top 5% average 5-day median prices
BUYBACKPROGRAM_PRICE_INSTANT_PRICES = False
# Cache TTL in minutes for derived ore/material prices
BUYBACKPROGRAM_PRICE_CACHE_TTL_MINUTES = 60
# Hours before a cached item price is flagged as outdated
BUYBACKPROGRAM_PRICE_AGE_WARNING_LIMIT = 48
# Prefill tag used in contract tracking descriptions
BUYBACKPROGRAM_TRACKING_PREFILL = "aa-bbp"
# Track contracts starting with the prefill tag even without a matching calculation
BUYBACKPROGRAM_TRACK_PREFILL_CONTRACTS = True
# Hours before unlinked tracking objects are purged (0 disables purging)
BUYBACKPROGRAM_UNUSED_TRACKING_PURGE_LIMIT = 48

# Celery beat tasks
CELERYBEAT_SCHEDULE["buybackprogram_update_all_prices"] = {
    "task": "buybackprogram.tasks.update_all_prices",
    "schedule": crontab(minute=0, hour="0"),
}
CELERYBEAT_SCHEDULE["buybackprogram_update_all_contracts"] = {
    "task": "buybackprogram.tasks.update_all_contracts",
    "schedule": crontab(minute="*/30"),
}
CELERYBEAT_SCHEDULE["buybackprogram_update_program_performance"] = {
    "task": "buybackprogram.tasks.update_program_performance",
    "schedule": crontab(minute=0, hour="0"),
}
```

## Installation

We depend on [django-eveonline-sde](https://github.com/Solar-Helix-Independent-Transport/django-eveonline-sde), so follow its setup instructions and load SDE data (`python manage.py esde_load_sde`) before configuring programs.

Install the package and add `"buybackprogram"` to `INSTALLED_APPS` in `local.py`:

```bash
pip install worthlesscarebears-allianceauth-buyback-program
python manage.py migrate
python manage.py collectstatic --no-input
```

Ensure your EVE Online ESI application includes the following scopes:

- `esi-contracts.read_character_contracts.v1`
- `esi-contracts.read_corporation_contracts.v1`
- `esi-universe.read_structures.v1`

## Permissions

All permissions are under `buybackprogram | general`:

| Permission        | Description                                                          |
| ----------------- | -------------------------------------------------------------------- |
| `basic_access`    | Access the app, use allowed buyback programs, and view own stats.    |
| `manage_programs` | Create and manage locations and buyback programs and view own stats. |
| `see_leaderboard` | View leaderboards for visible programs.                              |
| `see_performance` | View performance stats for visible programs.                         |
| `see_all_statics` | View statistics for all buyback programs.                            |
