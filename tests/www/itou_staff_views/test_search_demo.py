import pytest
from django.urls import reverse
from pytest_django.asserts import assertContains, assertRedirects

from itou.utils.enums import ItouEnvironment
from tests.users.factories import ItouStaffFactory, PrescriberFactory


def test_staff_fill_a_review_app_with_the_search_demo_data(client, mocker):
    populate = mocker.patch("itou.www.itou_staff_views.search_demo.populate_search_demo")
    client.force_login(ItouStaffFactory())
    assertContains(client.get(reverse("itou_staff_views:search_demo")), "Services : 0")
    response = client.post(reverse("itou_staff_views:search_demo"))
    assertRedirects(response, reverse("itou_staff_views:search_demo"))
    populate.assert_called_once_with()


@pytest.mark.parametrize("environment, user, status", [
    (ItouEnvironment.PROD, ItouStaffFactory, 404),
    (ItouEnvironment.REVIEW_APP, PrescriberFactory, 403),
])  # fmt: skip
def test_nobody_else_and_never_in_production(client, settings, environment, user, status):
    settings.ITOU_ENVIRONMENT = environment
    client.force_login(user())
    assert client.get(reverse("itou_staff_views:search_demo")).status_code == status
