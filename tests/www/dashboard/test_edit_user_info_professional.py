from datetime import UTC

import pytest
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from freezegun import freeze_time
from pytest_django.asserts import assertContains, assertNotContains, assertRedirects

from itou.companies.models import CompanyMembership
from itou.directory.models import DirectoryProfile
from itou.users.enums import IdentityProvider
from itou.users.models import User
from tests.companies.factories import CompanyMembershipFactory
from tests.institutions.factories import InstitutionMembershipFactory
from tests.prescribers.factories import PrescriberMembershipFactory
from tests.users.factories import (
    EmployerFactory,
    ItouStaffFactory,
    LaborInspectorFactory,
    PrescriberFactory,
    ProfessionalFactory,
)
from tests.utils.testing import parse_response_to_soup
from tests.www.dashboard.test_edit_user_info_job_seeker import (
    BIRTHDATE_FIELD_NAME,
    DIRECTORY_OPT_OUT_FIELD_ID,
    EMAIL_TRACKING_CONSENT_FIELD_ID,
    LACK_OF_NIR_FIELD_ID,
    LACK_OF_NIR_REASON_FIELD_ID,
    NIR_FIELD_ID,
)


FUNCTIONS_HTML = '<legend class="h3">Fonctions</legend>'
FUNCTION_AT_TEXT = "Fonction chez"
EMAIL_TRACKING_CONSENT_LEGEND = (
    '<legend class="h3" id="email-tracking-consent">Suivi de l’ouverture de vos e-mails</legend>'
)


def membership_formsets_management_data(company_memberships_count=0, prescriber_memberships_count=0):
    return {
        "company_memberships-TOTAL_FORMS": company_memberships_count,
        "company_memberships-INITIAL_FORMS": company_memberships_count,
        "prescriber_memberships-TOTAL_FORMS": prescriber_memberships_count,
        "prescriber_memberships-INITIAL_FORMS": prescriber_memberships_count,
    }


def _function_at_html(display_name):
    return escape(f"{FUNCTION_AT_TEXT} {display_name}")


def assertContainsFunctionAt(response, display_name):
    assertContains(response, _function_at_html(display_name))


def assertNotContainsFunctionAt(response, display_name):
    assertNotContains(response, _function_at_html(display_name))


def test_edit_as_prescriber_PC(client):
    original_user = PrescriberFactory(
        email="bob@saintclair.tld",
        first_name="Not Bob",
        last_name="Not Saint Clair",
        phone="0600000000",
    )
    client.force_login(original_user)
    url = reverse("dashboard:edit_user_info")
    response = client.get(url)
    assertNotContains(response, NIR_FIELD_ID)
    assertNotContains(response, LACK_OF_NIR_FIELD_ID)
    assertNotContains(response, LACK_OF_NIR_REASON_FIELD_ID)
    assertNotContains(response, BIRTHDATE_FIELD_NAME)
    assertContains(response, f"<small>Prénom</small> <strong>{original_user.first_name.title()}</strong>", html=True)
    assertContains(response, f"<small>Nom</small> <strong>{original_user.last_name.upper()}</strong>", html=True)
    assertContains(response, f"<small>Adresse e-mail</small> <strong>{original_user.email}</strong>", html=True)
    assertContains(response, "Vos informations d’identité viennent de ProConnect", count=1)

    post_data = {
        "email": "notbob@notsaintclair.com",
        "first_name": "Bob",
        "last_name": "Saint Clair",
        "phone": "0610203050",
        **membership_formsets_management_data(),
    }
    response = client.post(url, data=post_data)
    assert response.status_code == 302

    updated_user = User.objects.get(pk=original_user.pk)
    assert updated_user.email == original_user.email
    assert updated_user.first_name == original_user.first_name
    assert updated_user.last_name == original_user.last_name
    assert updated_user.phone == post_data["phone"]


@pytest.mark.parametrize(
    "professional_factory",
    [PrescriberFactory, EmployerFactory, LaborInspectorFactory],
)
def test_directory_opt_out_field_displayed_for_professional(client, professional_factory):
    user = professional_factory()
    client.force_login(user)
    url = reverse("dashboard:edit_user_info")
    response = client.get(url)

    assertContains(response, DIRECTORY_OPT_OUT_FIELD_ID)


def test_professional_can_opt_out_of_directory(client):
    user = PrescriberFactory()
    client.force_login(user)
    url = reverse("dashboard:edit_user_info")

    response = client.post(
        url,
        {
            "first_name": user.first_name,
            "last_name": user.last_name,
            "phone": user.phone,
            "is_directory_opted_out": "on",
            **membership_formsets_management_data(),
        },
    )

    assertRedirects(response, reverse("dashboard:index"))
    profile = DirectoryProfile.objects.get(user=user)
    assert profile.is_opted_out is True

    response = client.get(url)
    assert response.context["form"]["is_directory_opted_out"].value() is True

    response = client.post(
        url,
        {
            "first_name": user.first_name,
            "last_name": user.last_name,
            "phone": user.phone,
            **membership_formsets_management_data(),
        },
    )

    assertRedirects(response, reverse("dashboard:index"))
    profile.refresh_from_db()
    assert profile.is_opted_out is False


def test_function_field_displayed_for_each_organization(client):
    user = ProfessionalFactory()
    company_membership = CompanyMembershipFactory(user=user)
    prescriber_membership = PrescriberMembershipFactory(user=user)
    client.force_login(user)

    response = client.get(reverse("dashboard:edit_user_info"))

    assertContains(response, FUNCTIONS_HTML)
    assertContainsFunctionAt(response, company_membership.company.display_name)
    assertContainsFunctionAt(response, prescriber_membership.organization.display_name)
    assertContains(response, 'list="membership-function-suggestions"', count=2)
    assertContains(response, '<datalist id="membership-function-suggestions">', count=1)


def test_function_field_not_displayed_for_inactive_company(client):
    user = ProfessionalFactory()
    active_membership = CompanyMembershipFactory(user=user)
    inactive_membership = CompanyMembershipFactory(
        user=user,
        company__subject_to_iae_rules=True,
        company__convention__after_grace_period=True,
    )
    client.force_login(user)

    response = client.get(reverse("dashboard:edit_user_info"))

    assertContainsFunctionAt(response, active_membership.company.display_name)
    assertNotContainsFunctionAt(response, inactive_membership.company.display_name)


def test_function_field_not_displayed_for_institution_member(client):
    user = ProfessionalFactory()
    InstitutionMembershipFactory(user=user)
    client.force_login(user)

    response = client.get(reverse("dashboard:edit_user_info"))

    assertNotContains(response, FUNCTIONS_HTML)
    assertNotContains(response, FUNCTION_AT_TEXT)


def test_function_fields_collapsed_beyond_three_memberships(client):
    user = ProfessionalFactory()
    CompanyMembershipFactory.create_batch(2, user=user)
    PrescriberMembershipFactory.create_batch(2, user=user)
    client.force_login(user)

    response = client.get(reverse("dashboard:edit_user_info"))

    collapse_button = parse_response_to_soup(response, "[aria-controls=collapse-more-memberships]")
    assert collapse_button.get_text(strip=True) == "1 autre structure"
    collapse = parse_response_to_soup(response, "#collapse-more-memberships")
    assert collapse.select_one("input")["name"] == "prescriber_memberships-1-function"


def test_professional_can_set_function_for_each_organization(client):
    COMPANY_FUNCTION = "Directeur"
    PRESCRIBER_FUNCTION = "Conseiller à l'emploi"
    user = ProfessionalFactory()
    company_membership = CompanyMembershipFactory(user=user)
    prescriber_membership = PrescriberMembershipFactory(user=user)
    client.force_login(user)
    url = reverse("dashboard:edit_user_info")

    with freeze_time():
        now = timezone.now()
        post_data = {
            **membership_formsets_management_data(company_memberships_count=1, prescriber_memberships_count=1),
            "company_memberships-0-id": company_membership.pk,
            "company_memberships-0-function": COMPANY_FUNCTION,
            "prescriber_memberships-0-id": prescriber_membership.pk,
            "prescriber_memberships-0-function": PRESCRIBER_FUNCTION,
        }
        response = client.post(url, post_data)

    assert response.status_code == 302
    company_membership.refresh_from_db()
    assert company_membership.function == COMPANY_FUNCTION
    assert company_membership.updated_at == now

    prescriber_membership.refresh_from_db()
    assert prescriber_membership.function == PRESCRIBER_FUNCTION
    assert prescriber_membership.updated_at == now


def test_unchanged_membership_is_not_updated(client):
    COMPANY_FUNCTION = "Directeur"
    user = ProfessionalFactory()
    unchanged_membership = CompanyMembershipFactory(user=user, function=COMPANY_FUNCTION)
    client.force_login(user)

    with freeze_time():
        now = timezone.now()
        post_data = {
            **membership_formsets_management_data(company_memberships_count=1),
            "company_memberships-0-id": unchanged_membership.pk,
            "company_memberships-0-function": COMPANY_FUNCTION,
        }
        response = client.post(reverse("dashboard:edit_user_info"), post_data)

    assert response.status_code == 302
    unchanged_membership.refresh_from_db()
    assert unchanged_membership.function == COMPANY_FUNCTION
    assert unchanged_membership.updated_at < now


def test_professional_cannot_set_function_of_another_user_membership(client):
    user = ProfessionalFactory()
    other_user_membership = CompanyMembershipFactory()
    client.force_login(user)
    url = reverse("dashboard:edit_user_info")

    post_data = {
        **membership_formsets_management_data(company_memberships_count=1),
        "company_memberships-0-id": other_user_membership.pk,
        "company_memberships-0-function": "Directeur",
    }
    response = client.post(url, post_data)

    assert response.status_code == 302
    other_user_membership.refresh_from_db()
    assert not other_user_membership.function


def test_professional_cannot_create_membership_with_extra_form(client):
    user = ProfessionalFactory()
    company_membership = CompanyMembershipFactory(user=user)
    client.force_login(user)
    url = reverse("dashboard:edit_user_info")

    post_data = {
        **membership_formsets_management_data(company_memberships_count=1),
        "company_memberships-TOTAL_FORMS": 2,
        "company_memberships-0-id": company_membership.pk,
        "company_memberships-0-function": "",
        "company_memberships-1-function": "Directeur",
    }
    response = client.post(url, post_data)

    assert response.status_code == 302
    assert CompanyMembership.include_inactive.count() == 1


def test_professional_cannot_set_function_with_error(client):
    COMPANY_FUNCTION_TOO_LONG = "a" * 200
    user = ProfessionalFactory()
    company_membership = CompanyMembershipFactory(user=user)
    client.force_login(user)

    post_data = {
        **membership_formsets_management_data(company_memberships_count=1),
        "company_memberships-0-id": company_membership.pk,
        "company_memberships-0-function": COMPANY_FUNCTION_TOO_LONG,
    }
    response = client.post(reverse("dashboard:edit_user_info"), post_data)

    error = "Assurez-vous que cette valeur comporte au plus 150 caractères (actuellement 200)."
    assertContains(response, error)
    company_membership.refresh_from_db()
    assert company_membership.function == ""


@pytest.mark.parametrize("factory", [PrescriberFactory, LaborInspectorFactory])
@pytest.mark.parametrize("consent", [True, False])
def test_email_tracking_consent_section(client, factory, consent):
    with freeze_time("2026-09-28"):
        user = factory(email_tracking_consent=consent)
    client.force_login(user)
    response = client.get(reverse("dashboard:edit_user_info"))
    assertContains(response, EMAIL_TRACKING_CONSENT_LEGEND, html=True)
    assertContains(response, EMAIL_TRACKING_CONSENT_FIELD_ID)
    field = response.context["form"]["email_tracking_consent"]
    assert field.value() is consent
    assert field.help_text == (
        "Choix enregistré le 28/09/2026. Une modification peut prendre jusqu’à 48 heures pour être prise en compte."
    )


def test_no_email_tracking_consent_section_for_staff(client):
    client.force_login(ItouStaffFactory())
    response = client.get(reverse("dashboard:edit_user_info"))
    assertNotContains(response, EMAIL_TRACKING_CONSENT_FIELD_ID)
    assert "email_tracking_consent" not in response.context["form"].fields


def _post_user_info(client, user, **extra_data):
    data = {
        "first_name": user.first_name,
        "last_name": user.last_name,
        "phone": user.phone,
        **membership_formsets_management_data(),
    }
    response = client.post(reverse("dashboard:edit_user_info"), data | extra_data)
    assertRedirects(response, reverse("dashboard:index"), fetch_redirect_response=False)
    user.refresh_from_db()


@pytest.mark.parametrize(
    "initial_consent,post_data,expected_consent",
    [
        (True, {"email_tracking_consent": "False"}, False),  # withdrawal
        (False, {"email_tracking_consent": "True"}, True),
    ],
)
def test_change_email_tracking_consent(client, caplog, initial_consent, post_data, expected_consent):
    user = PrescriberFactory(email_tracking_consent=initial_consent)
    client.force_login(user)
    with freeze_time("2026-09-28T10:00:00+02:00") as frozen_time:
        _post_user_info(client, user, **post_data)
    assert user.email_tracking_consent is expected_consent
    assert user.email_tracking_consent_updated_at == frozen_time().replace(tzinfo=UTC)
    assert f"user={user.pk} changed the email tracking consent: consent={expected_consent}" in caplog.messages


@pytest.mark.parametrize("consent", [True, False])
def test_unchanged_email_tracking_consent(client, caplog, consent):
    user = PrescriberFactory(email_tracking_consent=consent)
    answered_at = user.email_tracking_consent_updated_at
    client.force_login(user)
    _post_user_info(client, user, email_tracking_consent=str(consent))
    assert user.email_tracking_consent is consent
    assert user.email_tracking_consent_updated_at == answered_at
    assert not any("changed the email tracking consent" in message for message in caplog.messages)


def test_saving_the_profile_is_not_an_email_tracking_consent_answer(client):
    user = PrescriberFactory(email_tracking_consent_updated_at=None)
    client.force_login(user)
    _post_user_info(client, user)
    assert user.email_tracking_consent is False
    assert user.email_tracking_consent_updated_at is None


def test_missing_email_tracking_consent_keeps_the_answer(client, caplog):
    user = PrescriberFactory(email_tracking_consent=True)
    answered_at = user.email_tracking_consent_updated_at
    client.force_login(user)
    _post_user_info(client, user)
    assert user.email_tracking_consent is True
    assert user.email_tracking_consent_updated_at == answered_at
    assert not any("changed the email tracking consent" in message for message in caplog.messages)


def test_hijacker_cannot_change_email_tracking_consent(client):
    user = PrescriberFactory(email_tracking_consent=False)
    answered_at = user.email_tracking_consent_updated_at
    client.force_login(ItouStaffFactory(is_superuser=True))
    client.post(reverse("hijack:acquire"), {"user_pk": user.pk})

    response = client.get(reverse("dashboard:edit_user_info"))
    field = response.context["form"]["email_tracking_consent"]
    assert field.field.disabled is True
    assert field.help_text.endswith("Seul l’utilisateur peut modifier ce choix.")

    _post_user_info(client, user, email_tracking_consent="True")
    assert user.email_tracking_consent is False
    assert user.email_tracking_consent_updated_at == answered_at


def test_edit_user_sso_alert(client):
    ALERT_COMPONENT = (
        "Pour les modifier, rendez-vous directement sur votre compte "
        '<a href="https://identite.proconnect.gouv.fr/personal-information" target="_blank" '
        'class="has-external-link" rel="noopener" '
        'aria-label="Votre compte ProConnect (ouverture dans un nouvel onglet)"> ProConnect</a> . '
        "Les changements seront automatiquement répercutés ici lors de votre prochaine connexion. "
        "En cas de difficultés, rapprochez-vous de "
        '<a href="https://proconnect.crisp.help/fr/" target="_blank" class="has-external-link" rel="noopener" '
        'aria-label="Service d’aide de ProConnect (ouverture dans un nouvel onglet)">leur service d’aide</a>. '
        "Une fois modifiées, vos informations seront mises à jour à votre prochaine connexion."
    )

    user = PrescriberFactory(identity_provider=IdentityProvider.PRO_CONNECT)

    client.force_login(user)
    url = reverse("dashboard:edit_user_info")
    response = client.get(url)

    assertContains(response, f"Vos informations d’identité viennent de {IdentityProvider.PRO_CONNECT.label}")
    # djlint wraps long tags over several lines
    normalized_content = " ".join(response.content.decode().split())
    assert ALERT_COMPONENT in normalized_content


@pytest.mark.parametrize(
    "prefix,number,expected",
    [
        ("FR", "+33 (0)6 10 20 30 50", "0610203050"),
        ("RE", "0692 12 34 56", "0692123456"),
        ("NC", "75 12 34", "+687751234"),
        ("FR", "3949", "3949"),
        ("FR", "", ""),
    ],
)
def test_edit_phone(client, prefix, number, expected):
    user = PrescriberFactory(phone="0601020304")
    client.force_login(user)
    _post_user_info(client, user, phone_0=prefix, phone_1=number)
    assert user.phone == expected


def test_edit_phone_invalid(client):
    user = PrescriberFactory(phone="0601020304")
    client.force_login(user)
    url = reverse("dashboard:edit_user_info")
    post_data = {
        "first_name": user.first_name,
        "last_name": user.last_name,
        "phone_0": "FR",
        "phone_1": "06 01 02 03",
        **membership_formsets_management_data(),
    }
    response = client.post(url, data=post_data)
    assert response.status_code == 200
    assert response.context["form"].errors == {
        "phone": ["Saisissez un numéro de téléphone valide (par exemple 01 23 45 67 89)."]
    }
    user.refresh_from_db()
    assert user.phone == "0601020304"


def test_edit_phone_legacy_value(client):
    # Legacy values are displayed as is so the user can fix them.
    user = PrescriberFactory(phone="06 01 02 03 (bureau)")
    client.force_login(user)
    response = client.get(reverse("dashboard:edit_user_info"))
    soup = parse_response_to_soup(response)
    assert soup.select_one("select[name=phone_0] option[selected]")["value"] == "FR"
    assert soup.select_one("input[name=phone_1]")["value"] == "06 01 02 03 (bureau)"
