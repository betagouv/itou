import json
import uuid

import pytest
from django.db import connection, transaction
from pytest_django.asserts import assertNumQueries

from itou.utils import triggers


@pytest.mark.parametrize("context", [{}, {"key": "value"}], ids=["empty", "non-empty"])
def test_context(context):
    with triggers.connection_wrapper(), transaction.atomic(), assertNumQueries(2):
        with triggers.context(**context), connection.cursor() as cursor:
            cursor.execute("SELECT current_setting('itou.context')")  # 2 queries: set_config + current_setting
            assert cursor.fetchone() == (json.dumps(context),)


def test_context_stacking():
    with triggers.connection_wrapper(), transaction.atomic(), assertNumQueries(6), connection.cursor() as cursor:
        context_1 = {"level": 1}
        with triggers.context(**context_1):
            cursor.execute("SELECT current_setting('itou.context')")  # 2 queries: set_config + current_setting
            assert cursor.fetchone() == (json.dumps(context_1),)

            context_2 = {"level": 1, "sublevel": 1}
            with triggers.context(**context_2):
                cursor.execute("SELECT current_setting('itou.context')")  # 2 queries: set_config + current_setting
            assert cursor.fetchone() == (json.dumps(context_2),)

            cursor.execute("SELECT current_setting('itou.context')")  # 2 queries: set_config + current_setting
            assert cursor.fetchone() == (json.dumps(context_1),)


def test_context_stacking_with_different_data():
    expected = {"uuid": str(uuid.uuid4()), "foo": "bar"}
    # 5 different contexts defined and queried: 10 queries
    with triggers.connection_wrapper(), transaction.atomic(), assertNumQueries(10), connection.cursor() as cursor:
        with triggers.context(**expected):
            cursor.execute("SELECT current_setting('itou.context')")  # 2 queries: set_config + current_setting
            assert cursor.fetchone() == (json.dumps(expected),)

            new_uuid = str(uuid.uuid4())
            with triggers.context(uuid=new_uuid):
                cursor.execute("SELECT current_setting('itou.context')")  # 2 queries: set_config + current_setting
            assert cursor.fetchone() == (json.dumps({"uuid": new_uuid, "foo": "bar"}),)

            with triggers.context(uuid=new_uuid, replace_existing=True):
                cursor.execute("SELECT current_setting('itou.context')")  # 2 queries: set_config + current_setting
            assert cursor.fetchone() == (json.dumps({"uuid": new_uuid}),)

            with triggers.context():
                cursor.execute("SELECT current_setting('itou.context')")  # 2 queries: set_config + current_setting
            assert cursor.fetchone() == (json.dumps(expected),)

            with triggers.context(replace_existing=True):
                cursor.execute("SELECT current_setting('itou.context')")  # 2 queries: set_config + current_setting
            assert cursor.fetchone() == ("{}",)


def test_context_stacking_with_same_data():
    expected = {"uuid": str(uuid.uuid4())}
    with triggers.connection_wrapper(), transaction.atomic(), assertNumQueries(3), connection.cursor() as cursor:
        with triggers.context(**expected):
            cursor.execute("SELECT current_setting('itou.context')")  # 2 queries: set_config + current_setting
            assert cursor.fetchone() == (json.dumps(expected),)

            with triggers.context(**expected):
                cursor.execute("SELECT current_setting('itou.context')")  # 1 query: current_setting
            assert cursor.fetchone() == (json.dumps(expected),)


def test_context_consecutively_with_same_data():
    expected = {"uuid": str(uuid.uuid4())}
    with triggers.connection_wrapper(), transaction.atomic(), assertNumQueries(3), connection.cursor() as cursor:
        with triggers.context(**expected):
            cursor.execute("SELECT current_setting('itou.context')")  # 2 queries: set_config + current_setting
            assert cursor.fetchone() == (json.dumps(expected),)

        with triggers.context(**expected):
            cursor.execute("SELECT current_setting('itou.context')")  # 1 query: current_setting
        assert cursor.fetchone() == (json.dumps(expected),)


def test_context_cleanup():
    with triggers.connection_wrapper(), transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT current_setting('itou.context')")
        assert cursor.fetchone() == ("",)
        with triggers.context(foo="bar"):
            cursor.execute("SELECT current_setting('itou.context')")
            assert cursor.fetchone() == (json.dumps({"foo": "bar"}),)
        cursor.execute("SELECT current_setting('itou.context')")
        assert cursor.fetchone() == ("",)


@pytest.mark.django_db(transaction=True)
def test_context_savepoint_rollback():
    expected = {"uuid": str(uuid.uuid4())}
    with triggers.connection_wrapper(), transaction.atomic(), assertNumQueries(8), connection.cursor() as cursor:
        savepoint_id = transaction.savepoint_create()  # 1 query: SAVEPOINT
        with triggers.context(**expected):
            cursor.execute("SELECT current_setting('itou.context')")  # 2 queries: set_config + current_setting
            assert cursor.fetchone() == (json.dumps(expected),)

        transaction.savepoint_rollback(savepoint_id)  # 2 queries: set_config + ROLLBACK TO SAVEPOINT
        cursor.execute("SELECT current_setting('itou.context')")  # 1 query: current_setting
        assert cursor.fetchone() == ("",)

        with triggers.context(**expected):
            cursor.execute("SELECT current_setting('itou.context')")  # 2 queries: set_config + current_setting
            assert cursor.fetchone() == (json.dumps(expected),)


def test_context_laziness():
    expected = {"uuid": str(uuid.uuid4())}
    with triggers.connection_wrapper(), transaction.atomic(), assertNumQueries(2), connection.cursor() as cursor:
        with triggers.context(**{"uuid": str(uuid.uuid4())}), triggers.context(**expected):
            cursor.execute("SELECT current_setting('itou.context')")  # 2 queries: set_config + current_setting
            assert cursor.fetchone() == (json.dumps(expected),)


@pytest.mark.django_db(transaction=True)
def test_context_on_error():
    with (
        triggers.connection_wrapper(),
        transaction.atomic(),
        connection.cursor() as cursor,
        pytest.raises(RuntimeError),
        triggers.context(),
    ):
        cursor.execute("SELECT current_setting('itou.context')")
        assert cursor.fetchone() == ("{}",)
        raise RuntimeError("test")
    # Here itou.utils.triggers._context must have been reset
    # So that triggers.context() can be used again with the same context
    with triggers.connection_wrapper(), transaction.atomic(), connection.cursor() as cursor, triggers.context():
        cursor.execute("SELECT current_setting('itou.context')")
        assert cursor.fetchone() == ("{}",)


def test_without_connection_wrapper_set():
    with pytest.raises(RuntimeError, match=r".*without _set_context_connection_wrapper.*"):
        with transaction.atomic(), triggers.context():
            pass


@pytest.mark.django_db(transaction=True)
def test_missing_context_in_succeeding_calls_in_same_test():
    # In a "classic" Django test, all calls happen in the same transaction
    with transaction.atomic():
        # This simulates a view performing changes and setting a context
        with triggers.connection_wrapper(), connection.cursor() as cursor:
            with triggers.context(foo="bar"):
                cursor.execute("SELECT current_setting('itou.context')")  # 2 queries: set_config + current_setting
                assert cursor.fetchone() == ('{"foo": "bar"}',)

        # Now a second view without wrapping context is called: its context should be empty
        with triggers.connection_wrapper(), connection.cursor() as cursor:
            cursor.execute("SELECT current_setting('itou.context')")
            assert cursor.fetchone() == ("",)


@pytest.mark.django_db(transaction=True)
def test_successive_atomic_with_context():
    expected = {"uuid": str(uuid.uuid4())}
    with triggers.connection_wrapper(), assertNumQueries(8):
        with (
            transaction.atomic(),  # 2 queries: BEGIN + COMMIT
            triggers.context(**expected),
            connection.cursor() as cursor,
        ):
            cursor.execute("SELECT current_setting('itou.context')")  # 2 queries: set_config + current_setting
            assert cursor.fetchone() == (json.dumps(expected),)
        with (
            transaction.atomic(),  # 2 queries: BEGIN + COMMIT
            triggers.context(**expected),
            connection.cursor() as cursor,
        ):
            cursor.execute("SELECT current_setting('itou.context')")  # 2 queries: set_config + current_setting
            assert cursor.fetchone() == (json.dumps(expected),)
