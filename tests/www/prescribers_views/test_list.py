from django.urls import reverse
from pytest_django.asserts import assertRedirects

from tests.www.professionals_views.test_authorizations import dept_user


def test_list_accredited_organizations_redirects_to_authorizations_list(client):
    client.force_login(dept_user())
    response = client.get("/prescribers/list_accredited_organizations")
    assertRedirects(
        response,
        reverse("professionals_views:authorizations_list"),
        status_code=301,
        fetch_redirect_response=False,
    )
