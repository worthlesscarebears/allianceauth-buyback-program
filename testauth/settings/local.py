# flake8: noqa

# Every setting in base.py can be overloaded by redefining it here.
from .base import *

# These are required for Django to function properly. Don't touch.
ROOT_URLCONF = "testauth.urls"
WSGI_APPLICATION = "testauth.wsgi.application"
SECRET_KEY = "t$@h+j#yqhmuy$x7$fkhytd&drajgfsb-6+j9pqn*vj0)gq&-2"

# This is where css/images will be placed for your webserver to read
STATIC_ROOT = os.path.join(BASE_DIR, "static")

# Change this to change the name of the auth site displayed
# in page titles and the site header.
SITE_NAME = "testauth"

# This is your websites URL, set it accordingly
# Make sure this URL is WITHOUT a trailing slash
SITE_URL = "http://127.0.0.1:8000"
CSRF_TRUSTED_ORIGINS = [SITE_URL]

# Change this to enable/disable debug mode, which displays
# useful error messages but can leak sensitive data.
DEBUG = False

INSTALLED_APPS += ["modeltranslation"]
# Add any additional apps to this list.
INSTALLED_APPS += ["buybackprogram", "eve_sde"]

# Enter credentials to use MySQL/MariaDB. Comment out to use sqlite3
"""
DATABASES['default'] = {
    'ENGINE': 'django.db.backends.mysql',
    'NAME': 'alliance_auth',
    'USER': '',
    'PASSWORD': '',
    'HOST': '127.0.0.1',
    'PORT': '3306',
    'OPTIONS': {'charset': 'utf8mb4'},
}
"""

# Register an application at https://developers.eveonline.com for Authentication
# & API Access and fill out these settings. Be sure to set the callback URL
# to https://example.com/sso/callback substituting your domain for example.com
# Logging in to auth requires the publicData scope (can be overridden through the
# LOGIN_TOKEN_SCOPES setting). Other apps may require more (see their docs).
ESI_USER_CONTACT_EMAIL = "contact@eve-linknet.com"
ESI_SSO_CLIENT_ID = "dummy"
ESI_SSO_CLIENT_SECRET = "dummy"
ESI_SSO_CALLBACK_URL = "http://localhost:8000"

# By default emails are validated before new users can log in.
# It's recommended to use a free service like SparkPost or Elastic Email to send email.
# https://www.sparkpost.com/docs/integrations/django/
# https://elasticemail.com/resources/settings/smtp-api/
# Set the default from email to something like 'noreply@example.com'
# Email validation can be turned off by uncommenting the line below. This
# can break some services.
REGISTRATION_VERIFY_EMAIL = False
EMAIL_HOST = ""
EMAIL_PORT = 587
EMAIL_HOST_USER = ""
EMAIL_HOST_PASSWORD = ""
EMAIL_USE_TLS = True
DEFAULT_FROM_EMAIL = ""

#######################################
# Add any custom settings below here. #
#######################################

# workarounds to suppress warnings
LOGGING = None
STATICFILES_DIRS = []

from django.core.cache.backends.locmem import LocMemCache


class _TestRedisStub:
    """Minimal Redis stub for Alliance Auth startup checks when using LocMemCache."""

    IS_STUB = True

    def ping(self) -> bool:
        return True

    def info(self) -> dict:
        return {"redis_version": "7.4.0"}

    def delete(self, *args, **kwargs) -> None:
        pass

    def incr(self, *args, **kwargs) -> int:
        return 0

    def zadd(self, *args, **kwargs) -> None:
        pass

    def zcount(self, *args, **kwargs) -> int:
        return 0

    def zrangebyscore(self, *args, **kwargs) -> list:
        return []


class _TestLocMemCache(LocMemCache):
    """LocMemCache compatible with Alliance Auth 5's django_redis startup hook."""

    class _ClientStub:
        def __init__(self):
            self._stub = _TestRedisStub()

        def get_client(self, write=True):
            return self._stub

    client = _ClientStub()


CACHES = {
    "default": {
        "BACKEND": "testauth.settings.local._TestLocMemCache",
    }
}
SESSION_ENGINE = "django.contrib.sessions.backends.db"

BUYBACKPROGRAM_PRICE_JANICE_API_KEY = "test-api-key"
