import os
import socket

from django.conf import global_settings

from itou.utils.enums import ItouEnvironment


# Define ITOU_ENVIRONMENT before importing base settings
os.environ["ITOU_ENVIRONMENT"] = ItouEnvironment.DEV

from config.settings.test import *  # noqa: E402,F403


# Override ITOU_ENVIRONMENT value imported from config.settings.test
ITOU_ENVIRONMENT = ItouEnvironment.DEV

PASSWORD_HASHERS = global_settings.PASSWORD_HASHERS  # The users of the fixtures use the default hasher

# Django settings
# ---------------
DEBUG = True

ALLOWED_HOSTS = ["localhost", "127.0.0.1", "192.168.0.1", "0.0.0.0"]
if os.getenv("RUNSERVER_DOMAIN"):
    ALLOWED_HOSTS.append(os.getenv("RUNSERVER_DOMAIN").split(":")[0])

ASYNC_EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"

SHOW_DEMO_ACCOUNTS_BANNER = True

SESSION_COOKIE_SECURE = False

AUTH_PASSWORD_VALIDATORS = []

INSTALLED_APPS.extend(  # noqa: F405
    [
        "debug_toolbar",
    ]
)

INTERNAL_IPS = ["127.0.0.1"]
ITOU_FQDN = "127.0.0.1:8000"  # localhost doesn't work with France Travail Connect

# Enable django-debug-toolbar with Docker.
# Hack is coming from https://stackoverflow.com/a/45624773
# inspired by https://github.com/cookiecutter/cookiecutter-django/blob/master/%7B%7Bcookiecutter.project_slug%7D%7D/config/settings/local.py#L71 # # noqa: E501
_, _, ips = socket.gethostbyname_ex(socket.gethostname())
INTERNAL_IPS += [".".join(ip.split(".")[:-1] + ["1"]) for ip in ips]

MIDDLEWARE += ["debug_toolbar.middleware.DebugToolbarMiddleware"]  # noqa F405
DEBUG_TOOLBAR_CONFIG = {
    # https://django-debug-toolbar.readthedocs.io/en/latest/panels.html#panels
    "DISABLE_PANELS": [
        "debug_toolbar.panels.redirects.RedirectsPanel",
        # ProfilingPanel makes the django admin extremely slow...
        "debug_toolbar.panels.profiling.ProfilingPanel",
        # StaticFilesPanel lists the static files on each request, which has DownloadAndVendorStaticFilesFinder
        # extract the vendored assets again: about 2 seconds a page through a Docker bind mount. It can still be
        # enabled from the toolbar.
        "debug_toolbar.panels.staticfiles.StaticFilesPanel",
    ],
    "SHOW_TEMPLATE_CONTEXT": True,
}


REST_FRAMEWORK["DEFAULT_RENDERER_CLASSES"] += [  # noqa: F405
    # For DRF browsable API access
    "rest_framework.renderers.BrowsableAPIRenderer",
]

API_GEIQ_LABEL_BASE_URL = os.getenv("API_GEIQ_LABEL_BASE_URL")
API_GEIQ_LABEL_TOKEN = os.getenv("API_GEIQ_LABEL_TOKEN")

RDV_INSERTION_PLATEFORME_INCLUSION_API_BASE_URL = os.getenv("RDV_INSERTION_PLATEFORME_INCLUSION_API_BASE_URL")
RDV_INSERTION_PLATEFORME_INCLUSION_API_TOKEN = os.getenv("RDV_INSERTION_PLATEFORME_INCLUSION_API_TOKEN")

# ITOU settings
# -------------

API_GEOPF_BASE_URL = "https://data.geopf.fr"
API_GEO_BASE_URL = os.getenv("API_GEO_BASE_URL", "https://geo.api.gouv.fr")
API_INSEE_METADATA_URL = os.getenv("API_INSEE_METADATA_URL", "https://api.insee.fr/metadonnees/")
MATOMO_BASE_URL = os.getenv("MATOMO_BASE_URL", "https://matomo.inclusion.beta.gouv.fr/")
MATOMO_SITE_ID = 220
SECURE_CSP["img-src"].append(MATOMO_BASE_URL)  # noqa: F405
SECURE_CSP["script-src"].append(MATOMO_BASE_URL)  # noqa: F405
SECURE_CSP["connect-src"].append(MATOMO_BASE_URL)  # noqa: F405

# use almost the same settings for metabase as base PG.
PILOTAGE_DATASTORE_DB_HOST = os.getenv("PILOTAGE_DATASTORE_DB_HOST", os.getenv("PGHOST", "127.0.0.1"))  # noqa: F405
PILOTAGE_DATASTORE_DB_PORT = os.getenv("PILOTAGE_DATASTORE_DB_PORT", os.getenv("PGPORT", "5432"))  # noqa: F405
PILOTAGE_DATASTORE_DB_USER = os.getenv("PILOTAGE_DATASTORE_DB_USER", os.getenv("PGUSER", "postgres"))  # noqa: F405
PILOTAGE_DATASTORE_DB_PASSWORD = os.getenv("PILOTAGE_DATASTORE_DB_PASSWORD", os.getenv("PGPASSWORD", "password"))  # noqa: F405
PILOTAGE_DATASTORE_DB_DATABASE = os.getenv("PILOTAGE_DATASTORE_DB_DATABASE", os.getenv("PGDATABASE", "metabase"))  # noqa: F405

PILOTAGE_DATA_HASH_SALT = os.getenv("PILOTAGE_DATA_HASH_SALT")

AWS_STORAGE_BUCKET_NAME = "dev"

PILOTAGE_DATASTORE_S3_BUCKET_NAME = AWS_STORAGE_BUCKET_NAME
DORA_AWS_S3_STORAGE_BUCKET_NAME = "doradev"

SECURE_CSP["img-src"].append(f"{AWS_S3_ENDPOINT_URL}{AWS_STORAGE_BUCKET_NAME}/news-images/")  # noqa: F405

# Don't use json formatter in dev
del LOGGING["handlers"]["console"]["formatter"]  # noqa: F405

REQUIRE_OTP_FOR_STAFF = os.getenv("REQUIRE_OTP_FOR_STAFF", "False") == "True"

XP_REF_IAE_DEPARTMENT = "83"

# Allow to disable ProConnect on dev environnments
PRO_CONNECT_BASE_URL = os.getenv("PRO_CONNECT_BASE_URL")
PRO_CONNECT_CLIENT_ID = os.getenv("PRO_CONNECT_CLIENT_ID")
PRO_CONNECT_CLIENT_SECRET = os.getenv("PRO_CONNECT_CLIENT_SECRET")
PRO_CONNECT_FT_IDP_HINT = os.getenv("PRO_CONNECT_FT_IDP_HINT")
FORCE_PROCONNECT_LOGIN_FOR_PRO = bool(PRO_CONNECT_BASE_URL)
