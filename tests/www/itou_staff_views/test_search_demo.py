import logging

import pytest
from django.core.cache import caches
from django.urls import reverse
from pytest_django.asserts import assertContains, assertRedirects

from itou.universal_search.tasks import DEMO_LOCK_KEY, DEMO_REPORT_KEY, DEMO_STATUS_KEY, populate_search_demo
from itou.utils.enums import ItouEnvironment
from tests.users.factories import ItouStaffFactory, PrescriberFactory


def test_staff_fill_a_review_app_with_the_search_demo_data(client, mocker):
    populate = mocker.patch("itou.www.itou_staff_views.search_demo.populate_search_demo")
    client.force_login(ItouStaffFactory())
    assertContains(client.get(reverse("itou_staff_views:search_demo")), "Services : 0")
    response = client.post(reverse("itou_staff_views:search_demo"))
    assertRedirects(response, reverse("itou_staff_views:search_demo"))
    populate.assert_called_once_with(("services", "employers"))
    assertContains(client.get(reverse("itou_staff_views:search_demo")), "État : En file d’attente")


def test_the_filling_says_how_it_goes_and_runs_once_at_a_time(mocker):
    command = mocker.patch("itou.universal_search.tasks.call_command", side_effect=[None, RuntimeError("API down")])
    with pytest.raises(RuntimeError):
        populate_search_demo.call_local()
    assert [c.args for c in command.call_args_list] == [
        ("populate_search_demo", "services"),
        ("populate_search_demo", "employers"),
    ]
    assert caches["failsafe"].get(DEMO_STATUS_KEY) == "Échec : RuntimeError('API down')"
    lock = caches["failsafe"].lock(DEMO_LOCK_KEY, timeout=60)
    lock.acquire()
    command.reset_mock()
    populate_search_demo.call_local()
    command.assert_not_called()
    assert caches["failsafe"].get(DEMO_STATUS_KEY) == "Arrêté : un remplissage tient déjà le verrou"


def test_staff_lift_the_lock_of_a_filling_cut_by_a_redeploy(client):
    caches["failsafe"].lock(DEMO_LOCK_KEY, timeout=60).acquire()
    client.force_login(ItouStaffFactory())
    client.post(reverse("itou_staff_views:search_demo"), {"action": "unlock"})
    assert caches["failsafe"].lock(DEMO_LOCK_KEY, timeout=60).acquire(blocking=False)


@pytest.mark.parametrize("environment, user, status", [
    (ItouEnvironment.PROD, ItouStaffFactory, 404),
    (ItouEnvironment.REVIEW_APP, PrescriberFactory, 403),
])  # fmt: skip
def test_nobody_else_and_never_in_production(client, settings, environment, user, status):
    settings.ITOU_ENVIRONMENT = environment
    client.force_login(user())
    assert client.get(reverse("itou_staff_views:search_demo")).status_code == status


def test_a_step_reports_its_summaries_and_warnings(mocker):
    def command(*args):
        logger = logging.getLogger("itou.insertion.management.commands.import_structures_and_services")
        logger.info("SUMMARY Service added_keys_count=0")
        for uid in ("a", "b"):
            logger.warning("Service uid=%s declare a structure_id=x but it was not found", uid)

    mocker.patch("itou.universal_search.tasks.call_command", side_effect=command)
    populate_search_demo.call_local(("services",))
    report = caches["failsafe"].get(DEMO_REPORT_KEY)
    assert "Service added_keys_count=0" in report
    assert "2 × Service uid=… declare a structure_id=… but it was not found" in report
