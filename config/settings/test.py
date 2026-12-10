import os

from itou.utils.enums import ItouEnvironment


ITOU_ENVIRONMENT = ItouEnvironment.TEST
os.environ["ITOU_ENVIRONMENT"] = ITOU_ENVIRONMENT

# Inject default redis settings
os.environ["REDIS_HOST"] = os.getenv("REDIS_HOST", "127.0.0.1")
os.environ["REDIS_PORT"] = os.getenv("REDIS_PORT", "6379")
os.environ["REDIS_DB"] = os.getenv("REDIS_DB", "0")
os.environ["REDIS_PASSWORD"] = os.getenv("REDIS_PASSWORD", "")

# Never send events from the test suite, even when the variable is exported in the shell
os.environ.pop("SENTRY_DSN", None)

from config.settings.base import *  # noqa: E402,F403


SECRET_KEY = "foobar"
SALT_KEY = "verymuchsecret"
ALLOWED_HOSTS = []

# The default hasher is slow by design, no need to pay that price on each login
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

ASP_ITOU_PREFIX = "XXXXX"  # same as in our fixtures
ITOU_PROTOCOL = "http"
ITOU_FQDN = "localhost:8000"

DATABASES["default"]["HOST"] = os.getenv("PGHOST", "127.0.0.1")  # noqa: F405
DATABASES["default"]["PORT"] = os.getenv("PGPORT", "5432")  # noqa: F405
DATABASES["default"]["NAME"] = os.getenv("PGDATABASE", "itou")  # noqa: F405
DATABASES["default"]["USER"] = os.getenv("PGUSER", "postgres")  # noqa: F405
DATABASES["default"]["PASSWORD"] = os.getenv("PGPASSWORD", "password")  # noqa: F405

HUEY["immediate"] = True  # noqa: F405
# Tests leaving immediate mode use the Redis queue: xdist workers must not see each other's tasks
if xdist_worker := os.getenv("PYTEST_XDIST_WORKER"):
    HUEY["name"] += f"-{xdist_worker}"  # noqa: F405

cellar_addon_host = os.getenv("CELLAR_ADDON_HOST_TEST")
AWS_S3_ENDPOINT_URL = (
    f"https://{cellar_addon_host}/"
    if cellar_addon_host
    else f"http://{os.getenv('CELLAR_ADDON_HOST', 'localhost:9000')}/"
)
AWS_S3_ACCESS_KEY_ID = os.getenv("CELLAR_ADDON_KEY_ID_TEST", "rustfsadmin")
AWS_S3_SECRET_ACCESS_KEY = os.getenv("CELLAR_ADDON_SECRET_KEY_TEST", "rustfsadmin")
# S3 bucket names must be globally unique. CI uses Cellar, so the storage
# bucket name must not exist on all of Cellar.
# https://www.clever.cloud/developers/doc/addons/cellar/#name-your-bucket
AWS_STORAGE_BUCKET_NAME = None

PILOTAGE_DATA_HASH_SALT = None

PILOTAGE_DATASTORE_S3_ENDPOINT_URL = AWS_S3_ENDPOINT_URL
PILOTAGE_DATASTORE_S3_ACCESS_KEY = AWS_S3_ACCESS_KEY_ID
PILOTAGE_DATASTORE_S3_SECRET_KEY = AWS_S3_SECRET_ACCESS_KEY
PILOTAGE_DATASTORE_S3_BUCKET_NAME = AWS_STORAGE_BUCKET_NAME

DORA_AWS_S3_ENDPOINT_URL = AWS_S3_ENDPOINT_URL
DORA_AWS_S3_ACCESS_KEY_ID = AWS_S3_ACCESS_KEY_ID
DORA_AWS_S3_SECRET_ACCESS_KEY = AWS_S3_SECRET_ACCESS_KEY
DORA_AWS_S3_STORAGE_BUCKET_NAME = None  # In tests, a fixture configures the Dora bucket name

STORAGES["dora"]["OPTIONS"] = {  # noqa: F405
    "bucket_name": None,  # In tests, a fixture configures the Dora bucket name
    "access_key": AWS_S3_ACCESS_KEY_ID,
    "secret_key": AWS_S3_SECRET_ACCESS_KEY,
    "endpoint_url": AWS_S3_ENDPOINT_URL,
}
# We *want* to do the same `collectstatic` on the CI than on PROD to catch errors early,
# but we don't want to do it when running the test suite locally for performance reasons.
if not os.getenv("CI", False):
    # `ManifestStaticFilesStorage` (used in base settings) requires `collectstatic` to be run.
    STORAGES["staticfiles"]["BACKEND"] = "django.contrib.staticfiles.storage.StaticFilesStorage"  # noqa: F405

API_GEOPF_BASE_URL = None

API_DATADOG_API_KEY = "abcde"
API_DATADOG_APPLICATION_KEY = "fghij"

API_PARTICULIER_BASE_URL = None

API_UPDOWN_TOKEN = "ro-XXXXXXXX"
API_UPDOWN_CHECK_ID = "blabla"

if os.getenv("DEBUG_SQL_SNAPSHOT"):
    # Mandatory to have detailed stacktrace inside templates
    TEMPLATES[0]["OPTIONS"]["debug"] = True  # noqa: F405

REQUIRE_OTP_FOR_STAFF = False
REQUIRE_MFA_FOR_PROS = False
REQUIRE_MFA_ON_COMPANY_IDS = set()
REQUIRE_MFA_ON_ORGANIZATION_IDS = set()
REQUIRE_EMAIL_TRACKING_CONSENT = True

BREVO_API_URL = "https://mailer.test.com"

# Tests using the Label API set their own credentials (cf. `label_settings` fixture) and mock the HTTP calls.
# Setting them to None prevents other tests from reaching the real API when creating an assessment.
API_GEIQ_LABEL_BASE_URL = None
API_GEIQ_LABEL_TOKEN = None

RDV_INSERTION_PLATEFORME_INCLUSION_API_BASE_URL = None
RDV_INSERTION_PLATEFORME_INCLUSION_API_TOKEN = None

RDV_SERVICE_PUBLIC_BASE_URL = None
RDV_SERVICE_PUBLIC_CLIENT_ID = None
RDV_SERVICE_PUBLIC_CLIENT_SECRET = None

# Nexus
# ---------------------------------------
NEXUS_ALLOWED_REDIRECT_HOSTS = ["emplois.fr", "emplois.com"]
PDI_JWT_KEY = {"k": "aTR4ZnR1WlpYYmphbFdtaXVlVjB3alljNjhrWXpfYSE", "kty": "oct"}


ASSERT_SNAPSHOT_QUERIES_EXTRA_PACKAGES_ALLOWLIST = [
    ("rest_framework/mixins.py", "list"),
    ("xlsx_streaming/streaming.py", "serialize_queryset_by_batch"),
]

# Custom paths for GDAL and GEOS libraries.
# ------------------------------------------------------------------------------
GDAL_LIBRARY_PATH = os.getenv("GDAL_LIBRARY_PATH")
GEOS_LIBRARY_PATH = os.getenv("GEOS_LIBRARY_PATH")

# Inbound parsing
# ------------------------------------------------------------------------------
INBOUND_PARSING_SUBDOMAIN = "reply.inclusion.test.fr"

# Force pro connect in all tests
PRO_CONNECT_BASE_URL = "https://pro.connect.fake"
PRO_CONNECT_CLIENT_ID = "PC_CLIENT_ID_123"
PRO_CONNECT_CLIENT_SECRET = "PC_CLIENT_SECRET_QUUUUUUUUUUUUUX"
PRO_CONNECT_FT_IDP_HINT = "xxxxxx"
FORCE_PROCONNECT_LOGIN_FOR_PRO = True
