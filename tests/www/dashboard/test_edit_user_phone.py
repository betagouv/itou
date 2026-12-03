import pytest
from django.urls import reverse
from pytest_django.asserts import assertContains, assertFormError, assertRedirects, assertTemplateUsed

from tests.users.factories import (
    EmployerFactory,
    ItouStaffFactory,
    JobSeekerFactory,
    LaborInspectorFactory,
    PrescriberFactory,
)
from tests.utils.testing import parse_response_to_soup, pretty_indented


@pytest.mark.parametrize("phone", ["", "   "])
@pytest.mark.parametrize("user_factory", [EmployerFactory, PrescriberFactory, LaborInspectorFactory])
def test_professional_without_phone_is_redirected(client, user_factory, phone):
    user = user_factory(phone=phone)
    client.force_login(user)
    target_url = reverse("dashboard:index")
    response = client.get(target_url)
    assertRedirects(
        response,
        reverse("dashboard:edit_user_phone", query={"next": target_url}),
        fetch_redirect_response=False,
    )


@pytest.mark.parametrize("user_factory", [JobSeekerFactory, ItouStaffFactory])
def test_non_professional_without_phone_is_not_redirected(client, user_factory):
    user = user_factory(phone="")
    client.force_login(user)
    response = client.get(reverse("dashboard:edit_user_info"))
    assert response.status_code == 200
    response = client.get(reverse("dashboard:edit_user_phone"))
    assertRedirects(response, reverse("dashboard:index"), fetch_redirect_response=False)


def test_professional_with_phone_is_not_redirected(client):
    user = EmployerFactory(phone="0601020304")
    client.force_login(user)
    response = client.get(reverse("dashboard:index"))
    assertTemplateUsed(response, "dashboard/dashboard.html")

    response = client.get(
        reverse("dashboard:edit_user_phone", query={"next": reverse("dashboard:edit_user_notifications")})
    )
    assertRedirects(response, reverse("dashboard:edit_user_notifications"), fetch_redirect_response=False)


def test_htmx_requests_are_not_redirected(client):
    user = EmployerFactory(phone="")
    client.force_login(user)
    response = client.get(reverse("dashboard:index"), headers={"HX-Request": "true"})
    assertTemplateUsed(response, "dashboard/dashboard.html")


def test_edit_user_info_is_still_accessible(client):
    user = EmployerFactory(phone="")
    client.force_login(user)
    response = client.get(reverse("dashboard:edit_user_info"))
    assertTemplateUsed(response, "dashboard/edit_user_info.html")


def test_edit_user_phone_snapshot(client, snapshot):
    client.force_login(PrescriberFactory(phone=""))
    response = client.get(reverse("dashboard:edit_user_phone"))
    assert pretty_indented(parse_response_to_soup(response, selector="#missing-phone-alert")) == snapshot(name="alert")
    assert pretty_indented(parse_response_to_soup(response, selector=".c-form")) == snapshot(name="form")


def test_edit_user_phone(client):
    user = PrescriberFactory(phone="")
    client.force_login(user)
    next_url = reverse("dashboard:edit_user_notifications")
    url = reverse("dashboard:edit_user_phone", query={"next": next_url})

    response = client.get(url)
    assertContains(response, "Numéro de téléphone manquant")
    assertContains(response, "Ce numéro <strong>ne sera pas publié sur nos sites</strong>")
    assertContains(response, "Votre numéro de téléphone")
    assertContains(response, "Mettre à jour")

    response = client.post(url, {"phone": "0610203050"})
    assertRedirects(response, next_url, fetch_redirect_response=False)
    user.refresh_from_db()
    assert user.phone == "0610203050"

    response = client.get(next_url)
    assert response.status_code == 200


@pytest.mark.parametrize(
    "phone,error",
    [
        ("", "Ce champ est obligatoire."),
        ("x", "Saisissez un numéro de téléphone valide à 10 chiffres."),
        ("123", "Saisissez un numéro de téléphone valide à 10 chiffres."),
        ("n/a", "Saisissez un numéro de téléphone valide à 10 chiffres."),
    ],
)
def test_edit_user_phone_rejects_invalid_numbers(client, phone, error):
    user = PrescriberFactory(phone="")
    client.force_login(user)
    response = client.post(reverse("dashboard:edit_user_phone"), {"phone": phone})
    assert response.status_code == 200
    assertFormError(response.context["form"], "phone", error)
    user.refresh_from_db()
    assert user.phone == ""


def test_edit_user_phone_normalizes_number(client):
    user = PrescriberFactory(phone="")
    client.force_login(user)
    response = client.post(reverse("dashboard:edit_user_phone"), {"phone": "+33 6 10 20 30 50"})
    assertRedirects(response, reverse("dashboard:index"), fetch_redirect_response=False)
    user.refresh_from_db()
    assert user.phone == "0610203050"


def test_hijacked_professional(client):
    hijacker = ItouStaffFactory(is_superuser=True)
    user = EmployerFactory(phone="")
    client.force_login(hijacker)
    client.post(reverse("hijack:acquire"), {"user_pk": user.pk, "next": reverse("dashboard:index")})

    # The admin is not redirected to the phone screen…
    response = client.get(reverse("dashboard:index"))
    assertTemplateUsed(response, "dashboard/dashboard.html")

    # … and cannot provide a phone number in the user's name.
    response = client.post(reverse("dashboard:edit_user_phone"), {"phone": "0610203050"})
    assert response.status_code == 403
    user.refresh_from_db()
    assert user.phone == ""


def test_email_tracking_consent_comes_first_then_phone(client):
    user = EmployerFactory(phone="", email_tracking_consent_updated_at=None)
    client.force_login(user)
    dashboard_url = reverse("dashboard:index")
    consent_url = reverse("dashboard:email_tracking_consent", query={"next": dashboard_url})
    phone_url = reverse("dashboard:edit_user_phone", query={"next": dashboard_url})

    response = client.get(dashboard_url)
    assertRedirects(response, consent_url, fetch_redirect_response=False)
    # The consent page is not redirected to the phone screen (it would loop between both pages)…
    response = client.get(consent_url)
    assert response.status_code == 200
    # … but the phone screen is redirected to the consent page.
    response = client.get(phone_url)
    assertRedirects(
        response,
        reverse("dashboard:email_tracking_consent", query={"next": phone_url}),
        fetch_redirect_response=False,
    )

    response = client.post(consent_url, data={"email_tracking_consent": "False"})
    assertRedirects(response, dashboard_url, fetch_redirect_response=False)
    response = client.get(dashboard_url)
    assertRedirects(response, phone_url, fetch_redirect_response=False)
