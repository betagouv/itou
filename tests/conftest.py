import argparse
import collections
import contextlib
import copy
import datetime
import enum
import fcntl
import inspect
import io
import json
import logging
import os
import socket
import sys
import threading
import traceback
import uuid
import zlib
from urllib.parse import urlsplit

# Workaround being able to use freezegun with pandas.
# https://github.com/spulec/freezegun/issues/98
import httpx
import pandas  # noqa F401
import paramiko
import patchy
import pytest
import sentry_sdk
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.contrib.gis.db.models.fields import get_srid_info
from django.core import management
from django.core.cache import caches
from django.core.files.storage import storages
from django.db import connection
from django.template import base as base_template
from django.test import override_settings
from factory import Faker
from freezegun import freeze_time
from paramiko import ServerInterface
from slippers.templatetags.slippers import AttrsNode

import itou.emails.utils
from itou.files.management.commands.configure_buckets import Command as configure_buckets_command
from itou.utils.mocks.address_format import (
    mock_get_first_geocoding_data,
    mock_get_geocoding_data,
    mock_get_geocoding_data_by_ban_api_resolved,
)
from tests.openid_connect.pro_connect.testing import ProConnectSetup


# Rewrite before importing itou code.
pytest.register_assert_rewrite("tests.utils.testing", "tests.utils.htmx.testing")

# ruff: disable[E402]
from config.sentry import sentry_init
from itou.emails.markdown import known_domains
from itou.utils import faker_providers
from itou.utils.brevo import BrevoClient
from itou.utils.cache import UnclearableCache
from itou.utils.storage.s3 import (
    NoObjectsInBucket,
    delete_all_objects_versions,
    s3_client,
)
from tests.utils.htmx.testing import HtmxClient
from tests.utils.testing import ItouClient, assert_bonjour  # ruff: enable[E402]


def _parse_shard(value):
    """Parse the `--shard` option, e.g. `"1/4"` into `(1, 4)`."""
    index, _, count = value.partition("/")
    try:
        index, count = int(index), int(count)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected I/N, e.g. 1/4, got {value!r}")
    if not 1 <= index <= count:
        raise argparse.ArgumentTypeError(f"expected 1 <= I <= N, got {value!r}")
    return index, count


def pytest_addoption(parser):
    parser.addoption(
        "--runslow",
        action="store_true",
        default=False,
        help="run slow tests",
    )
    parser.addoption(
        "--shard",
        type=_parse_shard,
        help="only run shard I out of N (e.g. 1/4) and skip the other tests, split by a hash of their ID",
    )


def _skip_other_shards(config, items):
    """Skip the tests outside of the shard given by `--shard`.

    They are skipped rather than deselected: syrupy then sees the whole test suite, ignores the snapshots of the
    skipped tests, and still reports the snapshots that no test uses anymore.

    The split is statistically balanced but doesn't account for test duration: a long test still runs as a whole
    in a single shard, so split it into chunks (like `test_all_admin`).
    """
    shard = config.getoption("--shard")
    if shard is None:
        return
    index, count = shard
    skip_marker = pytest.mark.skip(reason=f"Not in shard {index}/{count}")
    for item in items:
        # Unlike hash(), crc32 isn't salted per process: all the xdist workers and CI jobs agree on the shards
        if zlib.crc32(item.nodeid.encode()) % count != index - 1:
            item.add_marker(skip_marker)


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    """Automatically add pytest db marker if needed, and skip the tests excluded by `--runslow` or `--shard`."""
    run_slow = config.getoption("--runslow")
    skip_slow_marker = pytest.mark.skip(reason="Use --runslow to execute this test")
    for item in items:
        markers = {marker.name for marker in item.iter_markers()}
        if "no_django_db" not in markers and "django_db" not in markers:
            item.add_marker(pytest.mark.django_db)
        if "slow" in markers and not run_slow:
            item.add_marker(skip_slow_marker)
    _skip_other_shards(config, items)


@pytest.hookimpl(trylast=True)
def pytest_configure(config) -> None:
    # Make sure pytest-randomly's pytest_collection_modifyitems hook runs before pytest-django's one
    # Note: _hookimpls execution order is reversed meaning that the last ones are run first
    config.pluginmanager.hook.pytest_collection_modifyitems._hookimpls.sort(
        key=lambda hook_impl: (
            hook_impl.wrapper or hook_impl.hookwrapper,  # Keep hookwrappers last
            hook_impl.plugin_name == "randomly",  # Then pytest-randomly's and after that all the other ones
        )
    )
    config.addinivalue_line(
        "markers",
        (
            "ignore_unknown_variable_template_error(*ignore_names): "
            "ignore unknown variable error in templates, optionally providing specific names to ignore"
        ),
    )
    config.addinivalue_line(
        "markers",
        (
            "empty_temporary_bucket_expected: "
            "configure temporary_bucket fixture to expect an empty bucket instead of one with objects"
        ),
    )
    # Install the integrations' patches, as in production, then remove the client: without one, the patches skip
    # Sentry's code, whereas an active client, even without a DSN, costs about 17 % of the CPU time of the test suite
    sentry_init()
    sentry_sdk.get_global_scope().set_client(None)


@pytest.fixture
def admin_client():
    """Gives a Django admin client logged-in as superuser."""
    from tests.users.factories import ItouStaffFactory

    client = ItouClient()
    client.force_login(ItouStaffFactory(is_superuser=True))
    return client


@pytest.fixture
def client():
    return ItouClient()


@pytest.fixture
def api_client():
    from rest_framework.test import APIClient

    return APIClient()


@pytest.fixture()
def htmx_client():
    """
    Mimic a response to an HTMX request.

    Usage
    ```
    def my_test(htmx_client):
        response = htmx_client.get("/)
    ```
    """
    return HtmxClient()


def _create_template_db_once(template_db_name, lock_path, verbosity):
    """Create and migrate the template database, unless another xdist worker of the session already tried."""
    with open(lock_path, "a+") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)  # released when the file is closed
        lock_file.seek(0)
        match lock_file.read():
            case "created":
                return
            case "failed":
                pytest.fail("Another xdist worker failed to create the template database", pytrace=False)
        test_settings = connection.settings_dict["TEST"]
        db_name, worker_db_name = connection.settings_dict["NAME"], test_settings["NAME"]
        test_settings["NAME"] = template_db_name  # temporarily, to create the template database
        try:
            # https://docs.djangoproject.com/en/stable/topics/testing/advanced/#django.db.connection.creation.create_test_db
            connection.creation.create_test_db(verbosity=verbosity, autoclobber=True)
        except BaseException:  # including the SystemExit of Django when it can't create the database
            lock_file.write("failed")  # spare the other workers a migration run bound to fail the same way
            raise
        finally:
            test_settings["NAME"] = worker_db_name
            # create_test_db() points the settings to the database it creates
            settings.DATABASES[connection.alias]["NAME"] = connection.settings_dict["NAME"] = db_name
        connection.close()  # no session may be connected to the template while it is copied
        lock_file.write("created")


@pytest.fixture(scope="session")
def django_db_modify_db_settings(
    request,
    django_test_environment,
    django_db_modify_db_settings_parallel_suffix,
    django_db_blocker,
    django_db_createdb,
    tmp_path_factory,
    worker_id,
):
    """Under xdist with `--create-db`, migrate a template database once, which pytest-django copies for each worker.

    Otherwise, every worker runs all the migrations at the same time, which takes much longer.
    It overrides pytest-django's fixture meant for that purpose, which only adds the xdist and tox suffixes to the
    database names. PostgreSQL's `TEST["TEMPLATE"]` setting makes `create_test_db()` copy the template with
    `CREATE DATABASE … TEMPLATE …`, after which its `migrate` has nothing left to apply.
    """
    # xdist is not used (cf. xdist source code) or `--create-db` is not passed
    if worker_id in ("master", None) or not django_db_createdb:
        return
    # Named after the worker by pytest-django's `django_db_modify_db_settings_xdist_suffix`
    worker_db_name = connection.creation._get_test_db_name()  # e.g. "test_mydb_gw1" for worker 1
    assert worker_db_name.endswith(f"_{worker_id}"), worker_db_name
    template_db_name = worker_db_name.removesuffix(f"_{worker_id}")
    # The parent directory is shared by all the workers of the session
    lock_path = tmp_path_factory.getbasetemp().parent / "django_db_template"
    with django_db_blocker.unblock():
        _create_template_db_once(template_db_name, lock_path, request.config.option.verbose)
    connection.settings_dict["TEST"]["TEMPLATE"] = template_db_name


@pytest.fixture(autouse=True, scope="session")
def preload_spatial_reference(django_db_setup, django_db_blocker):
    """
    Any first acces to a PostGIS field with geodjango loads the associated spatial
    reference information in an memory cache within Django.
    This fixture ensures this cache has been filled so that we have a consistent amount
    of database requests between tests to avoid a potential source of flakiness.

    Make a request for every spatial reference in use in the project.
    """
    with django_db_blocker.unblock():
        get_srid_info(4326, connection)


@pytest.fixture(autouse=True, scope="session")
def preload_contenttype_cache(django_db_setup, django_db_blocker):
    from django.apps import apps
    from django.contrib.contenttypes.models import ContentType

    with django_db_blocker.unblock():
        ContentType.objects.get_for_models(*apps.get_models())


@pytest.fixture(autouse=True)
def cache_per_test(settings):
    caches = copy.deepcopy(settings.CACHES)
    for cache_config in caches.values():
        cache_config["KEY_PREFIX"] = f"{uuid.uuid4()}"
    settings.CACHES = caches


@pytest.fixture(autouse=True)
def cached_announce_campaign():
    """
    Populates cache for AnnouncementCampaign to avoid an extra database hit in many tests
    """
    from itou.communications.cache import CACHE_ACTIVE_ANNOUNCEMENTS_KEY

    caches["failsafe"].set(CACHE_ACTIVE_ANNOUNCEMENTS_KEY, None, None)
    yield
    caches["failsafe"].delete(CACHE_ACTIVE_ANNOUNCEMENTS_KEY)


@pytest.fixture
def empty_active_announcements_cache(cached_announce_campaign):
    from itou.communications.cache import CACHE_ACTIVE_ANNOUNCEMENTS_KEY

    caches["failsafe"].delete(CACHE_ACTIVE_ANNOUNCEMENTS_KEY)
    yield


@pytest.fixture
def failing_cache():
    with socket.create_server(("localhost", 0)) as s:
        empty_port = s.getsockname()[1]
        s.close()
        cache = UnclearableCache(
            f"redis://localhost:{empty_port}",
            {
                "OPTIONS": {
                    "CLIENT_CLASS": "itou.utils.cache.FailSafeRedisCacheClient",
                },
            },
        )
        yield cache


@pytest.fixture
def freeze_time_at_start():
    """Freeze time when the test starts.

    Unlike `@freeze_time()`, which freezes it when the test module is imported: a test running
    more than 15 minutes later would sign its S3 requests too far in the past, and get a 403.
    """
    with freeze_time() as frozen:
        yield frozen


@pytest.fixture(name="temporary_bucket_name", scope="session")
def temporary_bucket_name_fixture():
    yield f"tests-{uuid.uuid4()}"


@pytest.fixture(name="temporary_dora_bucket_name", scope="session")
def temporary_dora_bucket_name_fixture():
    yield f"tests-dora-{uuid.uuid4()}"


@pytest.fixture(name="temporary_bucket_setup", scope="session")
def temporary_bucket_setup_fixture(temporary_bucket_name, temporary_dora_bucket_name):
    with override_settings(
        AWS_STORAGE_BUCKET_NAME=temporary_bucket_name, DORA_AWS_S3_STORAGE_BUCKET_NAME=temporary_dora_bucket_name
    ):
        # The "configure_buckets" command uses `pg_try_advisory_lock`
        # to avoid simultaneous runs (see `BaseCommand`). That
        # requires a database connection. Setting one here is
        # complicated. Just call the underlying code instead.
        configure_buckets_command().handle()
    yield temporary_bucket_name
    client = s3_client()
    with contextlib.suppress(NoObjectsInBucket):
        delete_all_objects_versions(client, bucket=temporary_bucket_name)
        delete_all_objects_versions(client, bucket=temporary_dora_bucket_name)
    client.delete_bucket(Bucket=temporary_bucket_name)
    client.delete_bucket(Bucket=temporary_dora_bucket_name)


@pytest.fixture(scope="function", autouse=True)
def temporary_bucket_settings(temporary_bucket_name, temporary_dora_bucket_name, monkeypatch):
    buckets_data = {
        "default": temporary_bucket_name,
        "public": temporary_bucket_name,
        "dora": temporary_dora_bucket_name,
    }
    with override_settings(
        AWS_STORAGE_BUCKET_NAME=temporary_bucket_name,
        PILOTAGE_DATASTORE_S3_BUCKET_NAME=temporary_bucket_name,
        DORA_AWS_S3_STORAGE_BUCKET_NAME=temporary_dora_bucket_name,
    ):
        for storage, bucket_name in buckets_data.items():
            monkeypatch.setattr(storages[storage], "bucket_name", bucket_name)
            monkeypatch.setattr(storages[storage], "_bucket", None)
        yield


@pytest.fixture(scope="function")
def temporary_bucket(request, temporary_bucket_setup, temporary_bucket_settings):
    marker = request.keywords.get("empty_temporary_bucket_expected", None)

    yield temporary_bucket_setup

    try:
        delete_all_objects_versions(s3_client(), bucket=temporary_bucket_setup)
    except NoObjectsInBucket:
        if not marker:
            pytest.fail("No objects to delete, do you need the fixture?")
    else:
        if marker:
            pytest.fail("The bucket was not empty like expected")


@pytest.fixture(name="storage_http_client")
def storage_http_client_fixture():
    """HTTP client for unauthenticated requests to the S3 storage.

    In CI, the storage is a remote Cellar bucket whose response time sometimes
    exceeds the 5 seconds default timeout of httpx, unlike boto3 calls which
    are retried automatically.
    """
    with httpx.Client(timeout=30, transport=httpx.HTTPTransport(retries=2)) as client:
        yield client


@pytest.fixture(autouse=True, scope="session", name="django_loaddata")
def django_loaddata_fixture(django_db_setup, django_db_blocker):
    with django_db_blocker.unblock():
        management.call_command(
            "loaddata",
            *{
                "test_asp_INSEE_communes_factory.json",
                "test_asp_INSEE_countries_factory.json",
            },
        )


@pytest.fixture(autouse=True)
def django_test_environment_email_fixup(django_test_environment, settings) -> None:
    # Django forcefully sets the MAILERS backends to
    # "django.core.mail.backends.locmem.EmailBackend" in
    # django.test.utils.setup_test_environment.
    settings.MAILERS["default"]["BACKEND"] = "itou.emails.tasks.AsyncEmailBackend"
    settings.MAILERS["async"]["BACKEND"] = "django.core.mail.backends.locmem.EmailBackend"


@pytest.fixture(autouse=True, scope="session")
def itou_faker_provider(_session_faker):
    _session_faker.add_provider(faker_providers.ItouProvider)  # For faker
    Faker.add_provider(faker_providers.ItouProvider)  # For factory_boy


@pytest.fixture(autouse=True)
def django_ensure_matomo_titles(monkeypatch) -> None:
    from django.template import base, defaulttags, loader_tags
    from django.template.backends.django import Template

    original_render = Template.render

    def assertive_render(self, context=None, request=None):
        def _walk_template_nodes(nodelist, condition_fn):
            for node in nodelist:
                if isinstance(node, loader_tags.ExtendsNode | defaulttags.IfNode):
                    return _walk_template_nodes(node.nodelist, condition_fn)
                if condition_fn(node):
                    return node

        def is_title_node(node):
            return isinstance(node, loader_tags.BlockNode) and node.name == "title"

        def is_variable_node(node):
            return (
                isinstance(node, base.VariableNode) and "block.super" not in str(node) and "csp_nonce" not in str(node)
            )

        title_node = _walk_template_nodes(self.template.nodelist, is_title_node)
        if title_node:
            var_node = _walk_template_nodes(title_node.nodelist, is_variable_node)
            if var_node and "matomo_custom_title" not in context:
                raise AssertionError(
                    f"template={self.origin} uses a variable title; "
                    "please provide a `matomo_custom_title` in the context!"
                )
        return original_render(self, context, request)

    monkeypatch.setattr(Template, "render", assertive_render)


def _fail_for_invalid_template_variable(var):
    origin = None
    # Start two frames up, skipping this function and Django’s FilterExpression.resolve, which called it.
    # Walk the frames with traceback.walk_stack rather than inspect.stack(): the latter also reads the source line
    # of every frame, and for functions rewritten by patchy (no source file on disk) it falls back to scanning all of
    # sys.modules, which costs ~70 ms per call.
    for frame, _lineno in traceback.walk_stack(sys._getframe(2)):
        if frame.f_code.co_name != "render":
            continue
        render_self = frame.f_locals.get("self")
        if isinstance(render_self, AttrsNode):
            # Escape hatch for AttrsNode, which adds attributes to a tag
            # if the matching variables are defined.
            return ""
        origin = getattr(render_self, "origin", None)
        if origin is not None:
            break

    if origin:
        msg = f"Undefined template variable '{var}' in '{origin}'"
    else:
        msg = f"Undefined template variable '{var}'"
    pytest.fail(msg)


@pytest.fixture(autouse=True, scope="session")
def _fail_for_invalid_template_variable_improved(_fail_for_invalid_template_variable):
    patchy.patch(
        base_template.FilterExpression.resolve,
        """\
            @@ -7,11 +7,11 @@
                             obj = None
                         else:
                             string_if_invalid = context.template.engine.string_if_invalid
            -                if string_if_invalid:
            -                    if "%s" in string_if_invalid:
            -                        return string_if_invalid % self.var
            -                    else:
            -                        return string_if_invalid
            +                from django.template.defaultfilters import default as default_filter
            +                from itou.utils.templatetags.default_if_invalid import default_if_invalid
            +                if not {default_filter, default_if_invalid} & {func for func, _args in self.filters}:
            +                    from tests.conftest import _fail_for_invalid_template_variable
            +                    obj = _fail_for_invalid_template_variable(self.var)
                             else:
                                 obj = string_if_invalid
                 else:
        """,
    )


@pytest.fixture(autouse=True, scope="function")
def unknown_variable_template_error(monkeypatch, request):
    marker = request.keywords.get("ignore_unknown_variable_template_error", None)
    ignore_list = set()
    if marker and marker.args:
        ignore_list.update(marker.args)

    origin_resolve = base_template.FilterExpression.resolve

    seen_variables = set()

    def stricter_resolve(self, context, ignore_failures=False):
        if self.is_var and self.var.lookups is not None:
            variable_name = self.var.lookups[0]
            seen_variables.add(variable_name)
            if ignore_failures and variable_name not in ignore_list:
                if variable_name not in context:
                    ignore_failures = False
                elif variable_name != "csrf_token":
                    # Inspecting the csrf_token variable triggers SQL queries related to the session
                    # Let's avoid that
                    variable = context[variable_name]
                    # For enum variables we want to be strict to detect mispelled attributes
                    if inspect.isclass(variable) and issubclass(variable, enum.Enum):
                        ignore_failures = False
        return origin_resolve(self, context, ignore_failures)

    monkeypatch.setattr(base_template.FilterExpression, "resolve", stricter_resolve)
    yield

    ignored_variable_not_seen = ignore_list - seen_variables
    if ignored_variable_not_seen:
        pytest.fail(f"Unnecessary usage of 'ignore_unknown_variable_template_error' for: {ignored_variable_not_seen}")


@pytest.fixture(scope="session", autouse=True)
def make_unordered_queries_randomly_ordered():
    """
    Patch Django’s ORM to randomly order all queries without a specified
    order.

    This discovers problems where code expects a given order but the
    database doesn’t guarantee one.

    https://adamj.eu/tech/2023/07/04/django-test-random-order-querysets/
    """
    from django.db.models.sql.compiler import SQLCompiler

    patchy.patch(
        SQLCompiler._order_by_pairs,
        """\
        @@ -9,7 +9,7 @@
                 ordering = meta.ordering
                 self._meta_ordering = ordering
             else:
        -        ordering = []
        +        ordering = ["?"] if not self.query.distinct else []
             if self.query.standard_ordering:
                 default_order, _ = ORDER_DIR["ASC"]
             else:
        """,
    )


@pytest.fixture(scope="session", autouse=True)
def warn_select_for_update_with_select_related():
    """
    To avoid accidentally locking all rows in a join with select_for_update,
    enforce usage of the `of` keyword argument to `select_for_update`.
    """
    from django.db.models.sql.compiler import SQLCompiler

    # Django maintains the joins in alias_map.
    patchy.patch(
        SQLCompiler.as_sql,
        """\
        @@ -105,6 +105,12 @@
                         skip_locked = self.query.select_for_update_skip_locked
                         of = self.query.select_for_update_of
                         no_key = self.query.select_for_no_key_update
        +                if self.query.select_related and not of:
        +                    raise TypeError(
        +                       "select_for_update(of=...) must be specified "
        +                       "to avoid locking relations unexpectedly when "
        +                       "select_related is used."
        +                    )
                         # If it's a NOWAIT/SKIP LOCKED/OF/NO KEY query but the
                         # backend doesn't support it, raise NotSupportedError to
                         # prevent a possible deadlock.
        """,
    )


@pytest.fixture(scope="session", autouse=True)
def strict_excel_rendering():
    from xlsx_streaming.render import update_cell

    patchy.patch(
        update_cell,
        """\
        @@ -13,10 +13,5 @@
                 'b': _update_boolean_cell,
             }.get(cell_type, _update_text_cell)

        -    try:
        -        update_function(cell, value)
        -    except Exception as e:  # pylint: disable=broad-except
        -        args = e.args or ['']
        -        msg = f"(column '{column}', line '{line}') data does not match template: {args[0]}"
        -        logger.debug(msg)
        +    update_function(cell, value)
             cell.set('r', f'{column}{line}')
         """,
    )


@pytest.fixture
def pdf_file():
    with open("tests/data/empty.pdf", "rb") as pdf:
        yield pdf


@pytest.fixture
def xlsx_file():
    with open("tests/data/empty.xlsx", "rb") as xlsx:
        yield xlsx


# SFTP related fixtures
# ------------------------------------------------------------------------------
class Server(paramiko.ServerInterface):
    def check_auth_password(self, *args, **kwargs):
        # all are allowed
        return paramiko.AUTH_SUCCESSFUL

    def check_channel_request(self, *args, **kwargs):
        return paramiko.OPEN_SUCCEEDED


class RootedSFTPServer(paramiko.SFTPServerInterface):
    """Taken and adapted from https://github.com/paramiko/paramiko/blob/main/tests/_stub_sftp.py"""

    def __init__(self, server: ServerInterface, *args, root_path, **kwargs):
        self._root_path = root_path
        super().__init__(server, *args, **kwargs)

    def _realpath(self, path):
        return str(self._root_path) + self.canonicalize(path)

    def list_folder(self, path):
        path = self._realpath(path)
        try:
            out = []
            for file_name in os.listdir(path):
                attr = paramiko.SFTPAttributes.from_stat(os.stat(os.path.join(path, file_name)))
                attr.filename = file_name
                out.append(attr)
            return out
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

    def stat(self, path):
        try:
            return paramiko.SFTPAttributes.from_stat(os.stat(self._realpath(path)))
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

    def open(self, path, flags, attr):
        path = self._realpath(path)

        flags = flags | getattr(os, "O_BINARY", 0)
        mode = getattr(attr, "st_mode", None) or 0o777
        try:
            fd = os.open(path, flags, mode)
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

        if (flags & os.O_CREAT) and (attr is not None):
            attr._flags &= ~attr.FLAG_PERMISSIONS
            paramiko.SFTPServer.set_file_attr(path, attr)

        if flags & os.O_WRONLY:
            mode_from_flags = "a" if flags & os.O_APPEND else "w"
        elif flags & os.O_RDWR:
            mode_from_flags = "a+" if flags & os.O_APPEND else "r+"
        else:
            mode_from_flags = "r"  # O_RDONLY (== 0)
        try:
            f = os.fdopen(fd, mode_from_flags + "b")
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

        handle = paramiko.SFTPHandle(flags)
        handle.filename = path
        handle.readfile = f
        handle.writefile = f
        return handle

    def remove(self, path):
        try:
            os.remove(self._realpath(path))
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)
        return paramiko.SFTP_OK


@pytest.fixture(scope="session", name="sftp_host_key")
def sftp_host_key_fixture():
    # Use a 1024-bits key otherwise we get an OpenSSLError("digest too big for rsa key")
    return (
        rsa.generate_private_key(key_size=1024, public_exponent=65537)
        .private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
        .decode()
    )


@pytest.fixture(name="sftp_directory")
def sftp_directory_fixture(tmp_path_factory):
    return tmp_path_factory.mktemp("sftp")


@pytest.fixture(name="sftp_client_factory")
def sftp_client_factory_fixture(sftp_host_key, sftp_directory):
    """
    Set up an in-memory SFTP server thread. Return the client Transport/socket.

    The resulting client Transport (along with all the server components) will
    be the same object throughout the test session; the `sftp_client_factory` fixture then
    creates new higher level client objects wrapped around the client Transport, as necessary.
    """
    # Sockets & transports
    server_socket, client_socket = socket.socketpair()
    server_transport = paramiko.Transport(server_socket)
    client_transport = paramiko.Transport(client_socket)

    # Auth
    server_transport.add_server_key(paramiko.RSAKey.from_private_key(io.StringIO(sftp_host_key)))

    # Server setup
    server_transport.set_subsystem_handler("sftp", paramiko.SFTPServer, RootedSFTPServer, root_path=sftp_directory)
    # The event parameter is here to not block waiting for a client connection
    server_transport.start_server(event=threading.Event(), server=Server())

    client_transport.connect(username="user", password="password")

    def sftp_client_factory(*args, **kwargs):
        return paramiko.SFTPClient.from_transport(client_transport)

    return sftp_client_factory


@pytest.fixture
def profile_login(client):
    def login(profile, job_application):
        if profile == "employer":
            client.force_login(job_application.to_company.members.first())
        elif profile == "prescriber":
            client.force_login(job_application.sender_prescriber_organization.members.first())
        elif profile == "job_seeker":
            client.force_login(job_application.job_seeker)
        else:
            raise ValueError(f"Invalid profile: '{profile}'")

    return login


@pytest.fixture(name="sentry")
def sentry_fixture():
    """Give Sentry a client, which the test session removes to keep the test suite fast."""
    sentry_init()
    yield
    # The integrations stay installed but do nothing without a client
    sentry_sdk.get_global_scope().set_client(None)


## Mockers
@pytest.fixture(name="sentry_respx_mock")
def sentry_respx_mock_fixture(respx_mock):
    json = {
        "data": [
            {
                "tuple(('duration', 300))": [["duration", 300]],
                "apdex()": 0.9556246545071905,
                "failure_rate()": 0.08123341283760084,
                "project_threshold_config": ["duration", 300],
            }
        ],
        "meta": {
            "fields": {
                "tuple(('duration', 300))": "string",
                "apdex()": "number",
                "failure_rate()": "percentage",
                "project_threshold_config": "string",
            },
            "units": {
                "tuple(('duration', 300))": None,
                "apdex()": None,
                "failure_rate()": None,
                "project_threshold_config": None,
            },
            "isMetricsData": False,
            "isMetricsExtractedData": False,
            "tips": {"query": None, "columns": None},
            "datasetReason": "unchanged",
            "dataset": "discover",
        },
    }

    end = datetime.datetime(2024, 12, 3, 0, 0, 0, tzinfo=datetime.UTC)
    start = end - relativedelta(days=1)
    params = {
        "query": '(event.type:"transaction")',
        "project": settings.API_SENTRY_PROJECT_ID,
        "field": ["apdex()", "failure_rate()"],
        "start": start.isoformat(),
        "end": end.isoformat(),
    }

    url = f"{settings.API_SENTRY_BASE_URL}/organizations/{settings.API_SENTRY_ORG_NAME}/events/"
    return start, respx_mock.route(
        method="GET", params=params, url=url, headers={"Authorization": f"Bearer {settings.API_SENTRY_STATS_TOKEN}"}
    ).respond(json=json)


@pytest.fixture(autouse=True, scope="session")
def detect_silent_date_cast():
    from django.db.models import DateField

    original_pre_save = DateField.pre_save

    def strict_pre_save(self, model_instance, add):
        # DateTimeField inherits DateField, hence the check on self.__class__
        if self.__class__ is DateField and isinstance(getattr(model_instance, self.attname), datetime.datetime):
            raise ValueError(
                f"<{model_instance}>.{self.attname}={getattr(model_instance, self.attname)} needs to be a date"
            )
        return original_pre_save(self, model_instance, add)

    DateField.pre_save = strict_pre_save


@pytest.fixture(autouse=True, scope="session")
def detect_missing_auto_now_in_update_fields():
    from django.apps import apps
    from django.db.models import Model

    auto_now_fields = collections.defaultdict(list)
    for model in apps.get_models():
        for field in model._meta.get_fields():
            if getattr(field, "auto_now", False):
                auto_now_fields[model._meta.label].append(field.name)

    original_save = Model.save

    def strict_save(self, *args, update_fields=None, **kwargs):
        if update_fields:
            for auto_now_field in auto_now_fields[self._meta.label]:
                if auto_now_field not in update_fields:
                    raise ValueError(f"Calling save with update_fields without {auto_now_field}")
        return original_save(self, *args, update_fields=update_fields, **kwargs)

    Model.save = strict_save


@pytest.fixture(name="updown_respx_mock")
def updown_respx_mock_fixture(respx_mock):
    json = {
        "uptime": 100.0,
        "apdex": 0.986,
        "timings": {"redirect": 148, "namelookup": 1, "connection": 22, "handshake": 25, "response": 99, "total": 295},
        "requests": {
            "samples": 44214,
            "failures": 12,
            "satisfied": 43256,
            "tolerated": 664,
            "by_response_time": {
                "under125": 42383,
                "under250": 42874,
                "under500": 43256,
                "under1000": 43620,
                "under2000": 43920,
                "under4000": 44100,
                "under8000": 44183,
                "under16000": 44201,
                "under32000": 44202,
            },
        },
    }
    end = datetime.datetime(2024, 12, 3, 0, 0, 0, tzinfo=datetime.UTC)
    start = end - relativedelta(days=1)
    params = {
        "api-key": settings.API_UPDOWN_TOKEN,
        "from": start.isoformat(),
        "to": end.isoformat(),
    }
    headers = {
        "Content-Type": "application/json",
    }

    url = f"{settings.API_UPDOWN_BASE_URL}/checks/{settings.API_UPDOWN_CHECK_ID}/metrics/"
    return start, respx_mock.route(headers=headers, method="GET", params=params, url=url).respond(json=json)


@pytest.fixture(name="github_respx_mock")
def github_respx_mock_fixture(respx_mock):
    with open(os.path.join(settings.ROOT_DIR, "tests", "data", "github.json")) as file:
        resp_json = json.load(file)

    start = datetime.datetime(2024, 12, 2, tzinfo=datetime.UTC)
    params = {
        "labels": ["bug"],
        "state": "closed",
        "pulls": True,
        "per_page": 100,
        "since": start.isoformat(),  # The GH API does not allow an end date.
    }
    headers = {
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    url = f"{settings.API_GITHUB_BASE_URL}/repos/gip-inclusion/les-emplois/issues"
    return start, respx_mock.route(headers=headers, method="GET", params=params, url=url).respond(json=resp_json)


@pytest.fixture
def api_particulier_settings(settings):
    settings.API_PARTICULIER_BASE_URL = "https://fake-api-particulier.com/"
    settings.API_PARTICULIER_TOKEN = "test"


@pytest.fixture(name="brevo_client")
def brevo_client_fixture(settings):
    settings.BREVO_API_KEY = "BREVO_API_KEY"
    return BrevoClient()


@pytest.fixture(name="console_log")
def console_log_fixture(mocker):
    """Capture what the `console` handler writes: the log output that leaves the process.

    Unlike `capture_stream_handler_log`, it leaves out the handlers pytest adds to the root logger,
    which write the record as it is, before `ItouDataDogJSONFormatter` redacts it.

    In other terms, this fixture captures what really leaves the process, unlike `caplog`, which sees
    the record before the formatter redacts it.
    """
    [handler] = [handler for handler in logging.getLogger().handlers if handler.get_name() == "console"]
    return mocker.patch.object(handler, "stream", io.StringIO())


@pytest.fixture(name="pro_connect")
def setup_pro_connect(respx_mock):
    yield ProConnectSetup()


@pytest.fixture(autouse=True, scope="session")
def detect_missing_csrf_token():
    from django.template.defaulttags import CsrfTokenNode

    origin_render = CsrfTokenNode.render

    def render(self, context):
        if context.get("csrf_token") is None:
            pytest.fail(f"Missing csrf_token variable: {self.origin}")
        return origin_render(self, context)

    CsrfTokenNode.render = render


@pytest.fixture(autouse=True)
def do_not_bypass_terms_acceptance(settings):
    settings.BYPASS_TERMS_ACCEPTANCE = False


TEMPLATE_TYPO_IGNORE_LIST = (
    "account/password_change.html",  # allauth.account.forms.ChangePasswordForm.oldpassword help_text issue
    "admin",
    "releases/list.html",
)


@pytest.fixture(autouse=True, scope="session")
def detect_typography_rules():
    from django.template.base import Template

    detected_errors = {
        " :": "A colon should follow a no-break space",
        " ?": "A question mark should follow a narrow no-break space",
        " !": "An exclamation mark should follow a narrow no-break space",
        " ;": "A semicolon should follow a narrow no-break space",
        "« ": "Left-pointing double angle quotation mark should be followed by a no-break space",
        " »": "Right-pointing double angle quotation mark should follow a no-break space",
        "PASS IAE": "PASS IAE requires a non-breaking space between PASS and IAE",
    }

    origin_render = Template.render

    RECURSIVE_FLAG = "_FLAG_TO_DETECT_RECURSIVE_RENDER_CALL"

    def render(self, context):
        first_render_call = not getattr(Template, RECURSIVE_FLAG, False)
        if first_render_call:
            setattr(Template, RECURSIVE_FLAG, True)
        try:
            result = origin_render(self, context)
        finally:
            if first_render_call:
                setattr(Template, RECURSIVE_FLAG, False)

        ignore_check = (
            # self.origin.template_name can be None (mostly in template tag tests)
            self.origin.template_name is None
            # Ignore templates that have not been fixed yet
            or self.origin.template_name.startswith(TEMPLATE_TYPO_IGNORE_LIST)
            # Emails subjects are processed by textwrap.shorten which drops unbreakable spaces: no need to enforce them
            or ("email" in self.origin.template_name and self.origin.template_name.endswith("_subject.txt"))
        )
        if first_render_call and not ignore_check:
            errors_found = []
            for error_str, error_explanation in detected_errors.items():
                if (error_index := result.find(error_str)) != -1:
                    end_of_line_index = result.find("\n", error_index)
                    if end_of_line_index != -1:
                        end_of_line = result[error_index:end_of_line_index]
                        if (
                            # Ignore the finding (useful for well-formatted JS script)
                            "no-typography-rule-check" in end_of_line
                            # Ignore: probable CSS line
                            or " !important;" in end_of_line
                        ):
                            continue
                    error_context = result[max(0, error_index - 30) : error_index + 30]
                    errors_found.append((error_explanation, error_context))
            if errors_found:
                pytest.fail(f"Typography mistake detected: {errors_found}")

        return result

    Template.render = render


@pytest.fixture()
def mailoutbox(mailoutbox):
    yield mailoutbox
    assert_bonjour(mailoutbox)
    # When markdownify-ing plain text emails, only links to an authorized known
    # domain are transformed to <a href=""> tags. This fixture helps catching a
    # domain that has not been added to known_domains.
    for mail in mailoutbox:
        for line in mail.body:
            if "https://" in line:
                links = [part for part in line.split() if part.startswith("https://")]
                for link in links:
                    domain = urlsplit(link).netloc
                    assert domain in known_domains()


@pytest.fixture(autouse=True)
def short_circuit_accept_domain_based_on_mx_function(request, monkeypatch):
    if "do_not_patch_accept_domain_based_on_mx" in request.keywords:
        return
    monkeypatch.setattr(itou.emails.utils, "_accept_domain_based_on_mx", lambda _email: True)


@pytest.fixture(name="mock_get_geocoding_data")
def _mock_get_geocoding_data(mocker):
    mocker.patch(
        "itou.utils.apis.geocoding.get_geocoding_data",
        side_effect=mock_get_geocoding_data,
    )
    mocker.patch(
        "itou.common_apps.address.models.get_geocoding_data",
        side_effect=mock_get_geocoding_data,
    )
    mocker.patch(
        "itou.common_apps.address.format.get_geocoding_data",
        side_effect=mock_get_geocoding_data,
    )


@pytest.fixture()
def mock_get_geocoding_data_resolved(mocker):
    mocker.patch(
        "itou.utils.apis.geocoding.get_geocoding_data",
        side_effect=mock_get_geocoding_data_by_ban_api_resolved,
    )
    mocker.patch(
        "itou.common_apps.address.models.get_geocoding_data",
        side_effect=mock_get_geocoding_data_by_ban_api_resolved,
    )


@pytest.fixture()
def mock_get_geocoding_data_first(mocker):
    mocker.patch(
        "itou.utils.apis.geocoding.get_geocoding_data",
        side_effect=mock_get_first_geocoding_data,
    )
    mocker.patch(
        "itou.common_apps.address.models.get_geocoding_data",
        side_effect=mock_get_first_geocoding_data,
    )
