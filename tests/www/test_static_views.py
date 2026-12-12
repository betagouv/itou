import pytest
from django.urls import reverse
from pytest_django.asserts import assertContains, assertNotContains

from itou.utils.constants import ITOU_CONTACT_FORM_URL


@pytest.mark.parametrize(
    "view_name,expected_title",
    [
        ("accessibility", "<h1>Déclaration d'accessibilité</h1>"),
        ("legal-notice", "<h1>Mentions légales</h1>"),
        ("legal-privacy", "<h1>Politique de confidentialité</h1>"),
    ],
)
def test_navigation_not_authenticated(client, view_name, expected_title):
    response = client.get(reverse(view_name))
    assertContains(response, expected_title)
    if view_name == "accessibility":
        assertContains(response, f'href="{ITOU_CONTACT_FORM_URL}"')


@pytest.mark.parametrize("enabled", [True, False])
def test_privacy_email_tracking_consent_withdrawal(client, settings, enabled):
    settings.EMAIL_TRACKING_CONSENT_ENABLED = enabled
    profile_link = f'href="{reverse("dashboard:edit_user_info")}#email-tracking-consent"'
    email_link = "en cliquant sur le lien «\u202fRefuser les pixels de suivi\u202f» présent en bas de chaque e-mail"
    response = client.get(reverse("legal-privacy"))
    if enabled:
        assertContains(response, profile_link)
        assertNotContains(response, email_link)
    else:
        assertContains(response, email_link)
        assertNotContains(response, profile_link)
