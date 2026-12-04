import pytest
from django.urls import reverse
from freezegun import freeze_time
from pytest_django.asserts import assertContains, assertNotContains, assertRedirects

from itou.otp.enums import ResetRequestState
from itou.otp.models import ResetRequest
from tests.companies.factories import CompanyMembershipFactory, CompanyWith2MembershipsFactory
from tests.institutions.factories import InstitutionWith2MembershipFactory
from tests.otp.factories import ResetRequestFactory
from tests.prescribers.factories import PrescriberMembershipFactory, PrescriberOrganizationWith2MembershipFactory
from tests.users.factories import EmployerFactory


WEEKDAY = "2026-08-27 12:32"  # A thursday: the request is not suspicious
WEEKEND = "2026-08-29 12:32"  # A saturday: the request is suspicious (no audit trail)

LIST_URL = reverse("mfa_reset_requests_views:list")


def _admin_and_member(org):
    return (
        org.memberships.filter(is_admin=True).earliest("pk").user,
        org.memberships.filter(is_admin=False).earliest("pk").user,
    )


@pytest.fixture(
    params=[
        CompanyWith2MembershipsFactory,
        PrescriberOrganizationWith2MembershipFactory,
        InstitutionWith2MembershipFactory,
    ]
)
def org(request):
    return request.param()


def details_url(reset_request):
    return reverse("mfa_reset_requests_views:details", args=(reset_request.pk,))


def test_list_and_dashboard(client, org):
    admin, member = _admin_and_member(org)
    client.force_login(admin)

    # No request yet: a simple link on the dashboard
    response = client.get(reverse("dashboard:index"))
    assertContains(response, f'href="{LIST_URL}"')
    assertNotContains(response, f'href="{LIST_URL}?only_pending=on"')
    response = client.get(LIST_URL)
    assertContains(response, "Aucune demande de réinitialisation pour le moment")

    with freeze_time(WEEKDAY):
        pending = ResetRequestFactory(user=member)
    done = ResetRequestFactory(user=member, state=ResetRequestState.DONE)
    cancelled = ResetRequestFactory(user=member, state=ResetRequestState.CANCELLED)
    # Requests from other organizations are not visible
    other = ResetRequestFactory(user=EmployerFactory())
    # The admin's own requests are not visible
    own = ResetRequestFactory(user=admin, state=ResetRequestState.DENIED)

    response = client.get(reverse("dashboard:index"))
    assertContains(response, f'href="{LIST_URL}?only_pending=on"')

    response = client.get(LIST_URL)
    assertContains(response, "3 résultats")
    for reset_request in (pending, done, cancelled):
        assertContains(response, details_url(reset_request))
    for reset_request in (other, own):
        assertNotContains(response, details_url(reset_request))
    assertContains(response, member.get_inverted_full_name())
    assertContains(response, str(org))
    assertContains(response, "27/08/2026")
    assertContains(response, "À traiter")
    assertContains(response, "Traitée")
    assertContains(response, "Annulée")

    response = client.get(LIST_URL, {"only_pending": "on"})
    assertContains(response, "1 résultat")
    assertContains(response, details_url(pending))
    assertNotContains(response, details_url(done))


def test_non_admins_cannot_access(client, org):
    admin, member = _admin_and_member(org)
    reset_request = ResetRequestFactory(user=admin)
    client.force_login(member)

    response = client.get(reverse("dashboard:index"))
    assertNotContains(response, LIST_URL)
    assert client.get(LIST_URL).status_code == 404
    assert client.get(details_url(reset_request)).status_code == 404
    assert client.post(details_url(reset_request), {"action": "deny"}).status_code == 404
    reset_request.refresh_from_db()
    assert reset_request.state == ResetRequestState.PENDING


def test_admin_cannot_process_requests_from_other_organizations(client):
    org = CompanyWith2MembershipsFactory()
    admin, _ = _admin_and_member(org)
    # A member of another organization the admin is a simple member of
    other_org = PrescriberOrganizationWith2MembershipFactory()
    PrescriberMembershipFactory(organization=other_org, user=admin, is_admin=False)
    _, other_member = _admin_and_member(other_org)
    reset_request = ResetRequestFactory(user=other_member)
    client.force_login(admin)

    assert client.get(details_url(reset_request)).status_code == 404
    assert client.post(details_url(reset_request), {"action": "accept", "attestation": "on"}).status_code == 404
    reset_request.refresh_from_db()
    assert reset_request.state == ResetRequestState.PENDING


def test_admin_cannot_process_own_request(client):
    org = CompanyWith2MembershipsFactory()
    admin, _ = _admin_and_member(org)
    reset_request = ResetRequestFactory(user=admin)
    client.force_login(admin)
    assert client.post(details_url(reset_request), {"action": "accept", "attestation": "on"}).status_code == 404


@freeze_time(WEEKDAY)
def test_accept(client, mailoutbox):
    org = CompanyWith2MembershipsFactory()
    admin, member = _admin_and_member(org)
    reset_request = ResetRequestFactory(user=member)
    client.force_login(admin)

    response = client.get(details_url(reset_request))
    assertContains(response, f"de {member.get_full_name()}")
    assertContains(response, "27/08/2026 à 14h32")
    assertContains(response, member.email)
    assertContains(response, "Ne vous fiez pas uniquement aux échanges par e-mail")
    assertNotContains(response, "Paramètres de connexion inhabituels")

    # The attestation is required
    response = client.post(details_url(reset_request), {"action": "accept"})
    assert response.status_code == 200
    assertContains(response, "Ce champ est obligatoire")
    reset_request.refresh_from_db()
    assert reset_request.state == ResetRequestState.PENDING
    assert mailoutbox == []

    response = client.post(details_url(reset_request), {"action": "accept", "attestation": "on"})
    assertRedirects(response, f"{LIST_URL}?only_pending=on")
    reset_request.refresh_from_db()
    assert reset_request.state == ResetRequestState.ACCEPTED
    transition = reset_request.logs.get()
    assert transition.user == admin
    [email] = mailoutbox
    assert email.to == [member.email]
    assert reset_request.reset_link in email.body

    # Cannot be processed twice
    response = client.post(details_url(reset_request), {"action": "deny"})
    assertRedirects(response, f"{LIST_URL}?only_pending=on")
    reset_request.refresh_from_db()
    assert reset_request.state == ResetRequestState.ACCEPTED

    response = client.get(details_url(reset_request))
    assertNotContains(response, "Accepter")
    assertContains(response, "Traitée")


@freeze_time(WEEKDAY)
def test_deny(client, mailoutbox):
    org = PrescriberOrganizationWith2MembershipFactory()
    admin, member = _admin_and_member(org)
    reset_request = ResetRequestFactory(user=member)
    client.force_login(admin)

    # No attestation required to deny
    response = client.post(details_url(reset_request), {"action": "deny"})
    assertRedirects(response, f"{LIST_URL}?only_pending=on")
    reset_request.refresh_from_db()
    assert reset_request.state == ResetRequestState.DENIED
    [email] = mailoutbox
    assert email.to == [member.email]


@freeze_time(WEEKEND)
def test_suspicious_request(client):
    org = CompanyWith2MembershipsFactory()
    admin, member = _admin_and_member(org)
    reset_request = ResetRequestFactory(user=member)
    assert reset_request.is_suspicious
    client.force_login(admin)

    response = client.get(details_url(reset_request))
    assertContains(response, "Paramètres de connexion inhabituels")
    assertContains(response, "J’atteste avoir pris connaissance de l’alerte ci-dessus")
    assertNotContains(response, "Ne vous fiez pas uniquement aux échanges par e-mail")


def test_admin_of_several_organizations(client):
    org1 = CompanyWith2MembershipsFactory()
    admin, member1 = _admin_and_member(org1)
    org2 = PrescriberOrganizationWith2MembershipFactory()
    PrescriberMembershipFactory(organization=org2, user=admin, is_admin=True)
    _, member2 = _admin_and_member(org2)
    # member2 is also a member of org1
    CompanyMembershipFactory(company=org1, user=member2, is_admin=False)
    req1 = ResetRequestFactory(user=member1)
    req2 = ResetRequestFactory(user=member2)
    client.force_login(admin)

    response = client.get(LIST_URL)
    assertContains(response, "2 résultats")
    assertContains(response, details_url(req1))
    assertContains(response, details_url(req2))
    assert ResetRequest.objects.count() == 2
