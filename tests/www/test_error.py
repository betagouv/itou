from unittest.mock import call

import pytest
from django.contrib.auth.models import AnonymousUser
from django.middleware.csrf import CsrfViewMiddleware
from django.urls import reverse
from pytest_django.asserts import assertContains

from itou.utils import constants as global_constants
from itou.www.error import server_error
from tests.companies.factories import CompanyFactory
from tests.utils.testing import get_request
from tests.utils.tests import get_response_for_middlewaremixin


def test_error_handling(client, mocker):
    mocker.patch("itou.www.search_views.universal.carried_params", side_effect=Exception("Something bad"))

    # Make sure we get the original exception
    # and not some "Undefined template variable" in layout/base.html template
    with pytest.raises(Exception, match="Something bad"):
        # We use this view because it is simple and has a step we can patch to fail
        client.get(reverse("search:results"))


def make_employer():
    company = CompanyFactory(with_membership=True)
    return company.members.get()


def test_error_handling_ignores_nav_error(client, mocker):
    # Anonymous pages don’t render any navigation, so only authenticated users exercise the nav tag.
    sentry_mock = mocker.patch("itou.utils.errors.sentry_sdk")
    exc = Exception()
    mocker.patch("itou.utils.templatetags.nav.is_active", side_effect=exc)

    client.force_login(make_employer())
    # Any public page is fine.
    response = client.get(reverse("accessibility"))
    assertContains(response, '<li class="nav-item">')
    assert sentry_mock.capture_exception.mock_calls == [call(exc)]


def test_handler500_view():
    request = get_request(AnonymousUser())
    CsrfViewMiddleware(get_response_for_middlewaremixin).process_request(request)
    response = server_error(request)
    assertContains(
        response,
        "Notre équipe technique a été informée du problème et s'en occupera le plus rapidement possible.",
        status_code=500,
    )
    assertContains(response, global_constants.ITOU_HELP_CENTER_URL, status_code=500)
