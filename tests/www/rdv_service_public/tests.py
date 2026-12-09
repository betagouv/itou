import httpx
import pytest
from django.contrib import messages
from django.urls import reverse
from django.utils import timezone
from pytest_django.asserts import assertMessages, assertRedirects

from itou.common_apps.address.models import lat_lon_to_coords
from itou.rdv_service_public.models import AppointmentProposal, OAuthToken
from itou.utils.apis import rdv_service_public
from itou.utils.mocks.rdv_service_public import (
    RDV_SERVICE_PUBLIC_AGENT_BODY,
    RDV_SERVICE_PUBLIC_LIEU_BODY,
    RDV_SERVICE_PUBLIC_MOTIF_BODY,
    RDV_SERVICE_PUBLIC_ORGANISATION_BODY,
    RDV_SERVICE_PUBLIC_RDV_PLAN_BODY,
    RDV_SERVICE_PUBLIC_TOKEN_BODY,
)
from itou.www.rdv_service_public.views import (
    OAUTH_SESSION_KEY,
    PENDING_APPOINTMENT_PROPOSAL_SESSION_KEY,
    REQUEST_FAILED_MESSAGE,
    UNAVAILABLE_MESSAGE,
)
from tests.companies.factories import CompanyMembershipFactory
from tests.job_applications.factories import JobApplicationFactory
from tests.rdv_service_public.factories import OAuthTokenFactory
from tests.users.factories import EmployerFactory


BASE_URL = "https://rdv-service-public.fake"
TOKEN_URL = f"{BASE_URL}/oauth/token"
ME_URL = f"{BASE_URL}/api/v1/agents/me"
ORGANISATIONS_URL = f"{BASE_URL}/api/v1/organisations"
MOTIFS_URL = f"{BASE_URL}/api/v1/motifs"
LIEUX_URL = f"{BASE_URL}/api/v1/lieux"
AGENTS_URL = f"{BASE_URL}/api/v1/agents"
RDV_PLANS_URL = f"{BASE_URL}/api/v1/rdv_plans"
RDV_PLAN_URL = RDV_SERVICE_PUBLIC_RDV_PLAN_BODY["rdv_plan"]["url"]
CALLBACK_URL = "http://testserver/rdv-service-public/oauth/callback"
PREPARE_URL = reverse("rdv_service_public:prepare_and_propose_appointment")


@pytest.fixture(autouse=True)
def rdvsp_settings(settings):
    settings.RDV_SERVICE_PUBLIC_BASE_URL = BASE_URL
    settings.RDV_SERVICE_PUBLIC_CLIENT_ID = "client-id"
    settings.RDV_SERVICE_PUBLIC_CLIENT_SECRET = "S3cr3t!"
    return settings


@pytest.fixture
def job_application():
    return JobApplicationFactory(
        to_company__allow_rdv_service_public=True,
        to_company__rdv_service_public_organisation_id=812,
        sent_by_authorized_prescriber=True,
        job_seeker__email="jacques.henry@example.com",
        job_seeker__phone="0601020304",
    )


@pytest.fixture
def employer(job_application):
    return job_application.to_company.members.get()


def propose_url(job_application):
    return reverse("rdv_service_public:propose_appointment", kwargs={"job_application_id": job_application.pk})


def propose_and_follow_redirect_to_preparation(client, job_application):
    response = client.post(propose_url(job_application))
    assertRedirects(response, PREPARE_URL, fetch_redirect_response=False)
    return client.get(PREPARE_URL)


def job_application_path(job_application):
    return reverse("apply:details_for_company", kwargs={"job_application_id": job_application.pk})


def job_application_url(job_application):
    return f"http://localhost:8000{job_application_path(job_application)}"


def mock_create_rdv_plan(respx_mock, job_application, access_token):
    job_seeker = job_application.job_seeker
    return respx_mock.post(
        RDV_PLANS_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        json={
            "user": {
                "external_id": f"{job_seeker.public_id}-{job_application.to_company.uid}",
                "first_name": job_seeker.first_name,
                "last_name": job_seeker.last_name,
                "email": "jacques.henry@example.com",
                "phone_number": "0601020304",
                "address": job_seeker.address_on_one_line,
            },
            "return_url": job_application_url(job_application),
            "dossier_url": job_application_url(job_application),
        },
    ).respond(201, json=RDV_SERVICE_PUBLIC_RDV_PLAN_BODY)


def organisations_body(organisation_ids):
    organisation = RDV_SERVICE_PUBLIC_ORGANISATION_BODY["organisation"]
    return {
        "organisations": [{**organisation, "id": organisation_id} for organisation_id in organisation_ids],
        "meta": {
            "current_page": 1,
            "next_page": None,
            "prev_page": None,
            "total_pages": 1,
            "total_count": len(organisation_ids),
        },
    }


def mock_get_organisation_ids(respx_mock, organisation_ids):
    return respx_mock.get(ORGANISATIONS_URL).respond(200, json=organisations_body(organisation_ids))


def create_organisation_json(company, phone_number):
    return {
        "name": company.display_name,
        "phone_number": phone_number,
        "email": company.email,
        "verticale": "rdv_mairie",
        "external_reference": {"external_id": str(company.uid)},
    }


def mock_create_organisation(respx_mock, company, phone_number):
    return respx_mock.post(ORGANISATIONS_URL, json=create_organisation_json(company, phone_number)).respond(
        200, json=RDV_SERVICE_PUBLIC_ORGANISATION_BODY
    )


def mock_create_default_motifs(respx_mock, company):
    routes = []
    for external_id_prefix, motif in [
        (
            "entretien-embauche",
            {
                "name": "Entretien d'embauche",
                "location_type": "public_office",
                "default_duration_in_min": 45,
                "color": "#99CC99",
                "bookable_by": "agents_and_prescripteurs_and_invited_users",
            },
        ),
        (
            "information-collective",
            {
                "name": "Information collective",
                "location_type": "public_office",
                "collectif": True,
                "default_duration_in_min": 45,
                "color": "#6A6AF4",
                "bookable_by": "agents_and_prescripteurs_and_invited_users",
            },
        ),
        (
            "entretien-accompagnement",
            {
                "name": "Entretien d'accompagnement",
                "location_type": "public_office",
                "default_duration_in_min": 45,
                "color": "#E4794A",
                "bookable_by": "agents_and_prescripteurs_and_invited_users",
            },
        ),
    ]:
        route = respx_mock.post(
            MOTIFS_URL,
            json={
                **motif,
                "organisation_id": 812,
                "external_reference": {"external_id": f"{external_id_prefix}-{company.uid}"},
            },
        ).respond(200, json={**RDV_SERVICE_PUBLIC_MOTIF_BODY, **motif})
        routes.append(route)
    return routes


def mock_create_lieu(respx_mock, company):
    return respx_mock.post(
        LIEUX_URL,
        json={
            "name": company.display_name,
            "address": "1 rue de la Paix, 75002 Paris",
            "latitude": 48.8686,
            "longitude": 2.3314,
            "organisation_id": 812,
            "external_reference": {"external_id": str(company.uid)},
        },
    ).respond(200, json=RDV_SERVICE_PUBLIC_LIEU_BODY)


def mock_add_agent(respx_mock, access_token, email):
    return respx_mock.post(
        AGENTS_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        json={"email": email, "organisation_ids": [812], "access_level": "admin"},
    )


def colleague_token(company, *, is_active=True, **kwargs):
    membership = CompanyMembershipFactory(company=company, is_active=is_active)
    return OAuthTokenFactory(user=membership.user, **kwargs)


def assert_proposal_recorded(job_application, employer):
    proposal = AppointmentProposal.objects.get()
    assert proposal.company == job_application.to_company
    assert proposal.job_seeker == job_application.job_seeker
    assert proposal.created_by == employer
    assert proposal.rdv_service_public_plan_id == 1234
    assert proposal.rdv_service_public_user_id == 5678


class TestProposeAppointment:
    def test_propose(self, client, respx_mock, job_application, employer):
        OAuthTokenFactory(user=employer, access_token="access-token")
        mock_get_organisation_ids(respx_mock, [812])
        mock_create_rdv_plan(respx_mock, job_application, "access-token")
        client.force_login(employer)

        response = client.post(propose_url(job_application))
        assertRedirects(response, RDV_PLAN_URL, fetch_redirect_response=False)
        assert_proposal_recorded(job_application, employer)

    def test_link_account_first(self, client, respx_mock, job_application, employer):
        client.force_login(employer)

        response = client.post(propose_url(job_application))
        oauth_session = client.session[OAUTH_SESSION_KEY]
        assert oauth_session["job_application_id"] == str(job_application.pk)
        authorize_url = rdv_service_public.RdvServicePublicOAuthClient().get_authorize_url(
            redirect_uri=CALLBACK_URL, state=oauth_session["state"]
        )
        assertRedirects(response, authorize_url, fetch_redirect_response=False)
        assert not AppointmentProposal.objects.exists()

    def test_revoked_token(self, client, respx_mock, job_application, employer):
        OAuthTokenFactory(user=employer)
        respx_mock.get(ORGANISATIONS_URL).respond(401)
        client.force_login(employer)

        response = client.post(propose_url(job_application))
        assertRedirects(response, job_application_path(job_application), fetch_redirect_response=False)
        assertMessages(
            response,
            [
                messages.Message(
                    messages.ERROR, "Votre connexion à RDV Service Public n’est plus valide. Merci de recommencer."
                )
            ],
        )
        assert not OAuthToken.objects.exists()

    @pytest.mark.parametrize(
        "api_response, message",
        [
            pytest.param(httpx.Response(500), UNAVAILABLE_MESSAGE, id="unavailable"),
            # The domain of return_url is not declared in the OAuth application
            pytest.param(
                httpx.Response(
                    422, json={"errors": {"return_url": [{"error": "n'est pas un nom de domaine autorisé"}]}}
                ),
                REQUEST_FAILED_MESSAGE,
                id="refused",
            ),
        ],
    )
    def test_rdv_service_public_error(self, client, respx_mock, job_application, employer, api_response, message):
        OAuthTokenFactory(user=employer)
        mock_get_organisation_ids(respx_mock, [812])
        respx_mock.post(RDV_PLANS_URL).mock(return_value=api_response)
        client.force_login(employer)

        response = client.post(propose_url(job_application))
        assertRedirects(response, job_application_path(job_application), fetch_redirect_response=False)
        assertMessages(response, [messages.Message(messages.ERROR, message)])
        assert not AppointmentProposal.objects.exists()

    def test_invalid_phone_number(self, client, respx_mock, job_application, employer):
        OAuthTokenFactory(user=employer)
        mock_get_organisation_ids(respx_mock, [812])
        respx_mock.post(RDV_PLANS_URL).respond(422, json={"errors": {"phone_number": [{"error": "invalid"}]}})
        client.force_login(employer)

        response = client.post(propose_url(job_application))
        assertRedirects(response, job_application_path(job_application), fetch_redirect_response=False)
        assertMessages(
            response,
            [
                messages.Message(
                    messages.ERROR,
                    "RDV Service Public n’accepte pas le numéro de téléphone du candidat. "
                    "Corrigez-le, puis recommencez.",
                )
            ],
        )
        assert not AppointmentProposal.objects.exists()

    def test_expired_token(self, client, respx_mock, job_application, employer):
        OAuthTokenFactory(user=employer, expires_at=timezone.now())
        client.force_login(employer)

        response = client.post(propose_url(job_application))
        assertRedirects(response, PREPARE_URL, fetch_redirect_response=False)
        assert client.session[PENDING_APPOINTMENT_PROPOSAL_SESSION_KEY] == str(job_application.pk)
        assert not AppointmentProposal.objects.exists()

    def test_job_seeker_without_email(self, client, respx_mock):
        job_application = JobApplicationFactory(
            to_company__allow_rdv_service_public=True,
            sent_by_authorized_prescriber=True,
            job_seeker__email=None,
        )
        client.force_login(job_application.to_company.members.get())

        response = client.post(propose_url(job_application))
        assertRedirects(response, job_application_path(job_application), fetch_redirect_response=False)
        assertMessages(
            response,
            [
                messages.Message(
                    messages.ERROR,
                    "Le candidat doit avoir une adresse e-mail pour que vous puissiez lui proposer un rendez-vous.",
                )
            ],
        )

    def test_company_not_allowed(self, client, job_application, employer):
        job_application.to_company.allow_rdv_service_public = False
        job_application.to_company.save()
        client.force_login(employer)

        assert client.post(propose_url(job_application)).status_code == 404

    def test_not_a_member_of_the_company(self, client, job_application):
        client.force_login(EmployerFactory())
        assert client.post(propose_url(job_application)).status_code == 404

    @pytest.mark.parametrize("profile", ["prescriber", "job_seeker"])
    def test_not_an_employer(self, client, profile_login, job_application, profile):
        profile_login(profile, job_application)
        assert client.post(propose_url(job_application)).status_code == 403


class TestPrepareAndProposeAppointment:
    url = PREPARE_URL

    def start_proposal(self, client, job_application):
        session = client.session
        session[PENDING_APPOINTMENT_PROPOSAL_SESSION_KEY] = str(job_application.pk)
        session.save()

    def test_refresh_and_propose(self, client, respx_mock, job_application, employer):
        OAuthTokenFactory(user=employer, expires_at=timezone.now())
        client.force_login(employer)
        self.start_proposal(client, job_application)
        respx_mock.post(TOKEN_URL).respond(200, json=RDV_SERVICE_PUBLIC_TOKEN_BODY)
        mock_get_organisation_ids(respx_mock, [812])
        mock_create_rdv_plan(respx_mock, job_application, "access-token")

        response = client.get(self.url)
        assertRedirects(response, RDV_PLAN_URL, fetch_redirect_response=False)
        assert OAuthToken.objects.get().access_token == "access-token"
        assert_proposal_recorded(job_application, employer)
        assert PENDING_APPOINTMENT_PROPOSAL_SESSION_KEY not in client.session

    def test_no_pending_proposal(self, client, respx_mock, employer):
        OAuthTokenFactory(user=employer, expires_at=timezone.now())
        client.force_login(employer)

        response = client.get(self.url)
        assertRedirects(response, reverse("dashboard:index"), fetch_redirect_response=False)
        assertMessages(
            response, [messages.Message(messages.ERROR, "Une erreur technique est survenue. Merci de recommencer.")]
        )
        assert not AppointmentProposal.objects.exists()

    @pytest.mark.parametrize(
        "api_response, message",
        [
            pytest.param(httpx.Response(500), UNAVAILABLE_MESSAGE, id="unavailable"),
            pytest.param(httpx.Response(401, json={"error": "invalid_client"}), REQUEST_FAILED_MESSAGE, id="refused"),
        ],
    )
    def test_refresh_error(self, client, respx_mock, job_application, employer, api_response, message):
        OAuthTokenFactory(user=employer, expires_at=timezone.now())
        client.force_login(employer)
        self.start_proposal(client, job_application)
        respx_mock.post(TOKEN_URL).mock(return_value=api_response)

        response = client.get(self.url)
        assertRedirects(response, job_application_path(job_application), fetch_redirect_response=False)
        assertMessages(response, [messages.Message(messages.ERROR, message)])
        assert OAuthToken.objects.exists()

    def test_refresh_refused(self, client, respx_mock, job_application, employer):
        OAuthTokenFactory(user=employer, expires_at=timezone.now())
        client.force_login(employer)
        self.start_proposal(client, job_application)
        respx_mock.post(TOKEN_URL).respond(400, json={"error": "invalid_grant"})

        response = client.get(self.url)
        assert response.status_code == 302
        assert response.url.startswith(f"{BASE_URL}/oauth/authorize?")
        assert not OAuthToken.objects.exists()

    def test_not_a_member_of_the_company(self, client, job_application):
        client.force_login(EmployerFactory())
        self.start_proposal(client, job_application)
        assert client.get(self.url).status_code == 404

    @pytest.mark.parametrize("profile", ["prescriber", "job_seeker"])
    def test_not_an_employer(self, client, profile_login, job_application, profile):
        profile_login(profile, job_application)
        assert client.get(self.url).status_code == 403


class TestOpenOrganisation:
    @pytest.fixture
    def job_application(self):
        # Replaces the fixture of the module, also for the employer fixture: the company has no organisation yet
        return JobApplicationFactory(
            to_company__allow_rdv_service_public=True,
            to_company__phone="0102030405",
            to_company__address_line_1="1 rue de la Paix",
            to_company__post_code="75002",
            to_company__city="Paris",
            to_company__coords=lat_lon_to_coords(48.8686, 2.3314),
            sent_by_authorized_prescriber=True,
            job_seeker__email="jacques.henry@example.com",
            job_seeker__phone="0601020304",
        )

    def test_open_organisation(self, client, respx_mock, job_application, employer):
        company = job_application.to_company
        OAuthTokenFactory(user=employer, access_token="access-token")
        mock_get_organisation_ids(respx_mock, [])
        mock_create_organisation(respx_mock, company, phone_number="0102030405")
        motif_routes = mock_create_default_motifs(respx_mock, company)
        lieu_route = mock_create_lieu(respx_mock, company)
        mock_create_rdv_plan(respx_mock, job_application, "access-token")
        client.force_login(employer)

        response = propose_and_follow_redirect_to_preparation(client, job_application)
        assertRedirects(response, RDV_PLAN_URL, fetch_redirect_response=False)
        company.refresh_from_db()
        assert company.rdv_service_public_organisation_id == 812
        assert all(route.called for route in motif_routes)
        assert lieu_route.called
        assert_proposal_recorded(job_application, employer)

    def test_phone_number_refused(self, client, respx_mock, job_application, employer):
        company = job_application.to_company
        company.phone = "12"
        company.save()
        OAuthTokenFactory(user=employer, access_token="access-token")
        mock_get_organisation_ids(respx_mock, [])
        respx_mock.post(ORGANISATIONS_URL, json=create_organisation_json(company, phone_number="12")).respond(
            422, json={"errors": {"phone_number": [{"error": "invalid"}]}}
        )
        mock_create_organisation(respx_mock, company, phone_number="")
        mock_create_default_motifs(respx_mock, company)
        mock_create_lieu(respx_mock, company)
        mock_create_rdv_plan(respx_mock, job_application, "access-token")
        client.force_login(employer)

        response = propose_and_follow_redirect_to_preparation(client, job_application)
        assertRedirects(response, RDV_PLAN_URL, fetch_redirect_response=False)
        company.refresh_from_db()
        assert company.rdv_service_public_organisation_id == 812

    def test_without_coordinates(self, client, respx_mock, job_application, employer):
        company = job_application.to_company
        company.coords = None
        company.save()
        OAuthTokenFactory(user=employer, access_token="access-token")
        mock_get_organisation_ids(respx_mock, [])
        mock_create_organisation(respx_mock, company, phone_number="0102030405")
        mock_create_default_motifs(respx_mock, company)
        mock_create_rdv_plan(respx_mock, job_application, "access-token")
        client.force_login(employer)

        response = propose_and_follow_redirect_to_preparation(client, job_application)
        assertRedirects(response, RDV_PLAN_URL, fetch_redirect_response=False)
        company.refresh_from_db()
        assert company.rdv_service_public_organisation_id == 812

    def test_default_motifs_error(self, client, respx_mock, caplog, job_application, employer):
        company = job_application.to_company
        OAuthTokenFactory(user=employer, access_token="access-token")
        mock_get_organisation_ids(respx_mock, [])
        mock_create_organisation(respx_mock, company, phone_number="0102030405")
        respx_mock.post(MOTIFS_URL).respond(500)
        mock_create_rdv_plan(respx_mock, job_application, "access-token")
        client.force_login(employer)

        response = propose_and_follow_redirect_to_preparation(client, job_application)
        assertRedirects(response, RDV_PLAN_URL, fetch_redirect_response=False)
        company.refresh_from_db()
        assert company.rdv_service_public_organisation_id == 812
        assert "Error creating the default motifs and lieu in RDV Service Public" in caplog.text

    def test_employer_already_has_a_space(self, client, respx_mock, job_application, employer):
        company = job_application.to_company
        OAuthTokenFactory(user=employer)
        mock_get_organisation_ids(respx_mock, [700])
        client.force_login(employer)

        response = propose_and_follow_redirect_to_preparation(client, job_application)
        assertRedirects(response, job_application_path(job_application), fetch_redirect_response=False)
        assertMessages(
            response,
            [
                messages.Message(
                    messages.ERROR,
                    "Vous utilisez déjà RDV Service Public pour une autre structure. "
                    f"Pour ouvrir l’espace de {company.display_name}, un collègue qui n’a pas encore de compte "
                    "RDV Service Public doit proposer le premier rendez-vous.",
                )
            ],
        )
        company.refresh_from_db()
        assert company.rdv_service_public_organisation_id is None
        assert not AppointmentProposal.objects.exists()

    def test_rdv_service_public_error(self, client, respx_mock, job_application, employer):
        company = job_application.to_company
        OAuthTokenFactory(user=employer)
        mock_get_organisation_ids(respx_mock, [])
        respx_mock.post(ORGANISATIONS_URL).respond(500)
        client.force_login(employer)

        response = propose_and_follow_redirect_to_preparation(client, job_application)
        assertRedirects(response, job_application_path(job_application), fetch_redirect_response=False)
        assertMessages(response, [messages.Message(messages.ERROR, UNAVAILABLE_MESSAGE)])
        company.refresh_from_db()
        assert company.rdv_service_public_organisation_id is None
        assert not AppointmentProposal.objects.exists()


class TestJoinOrganisation:
    def test_add_employer(self, client, respx_mock, job_application, employer):
        OAuthTokenFactory(user=employer, access_token="access-token")
        colleague_token(job_application.to_company, access_token="colleague-token")
        mock_get_organisation_ids(respx_mock, [])
        add_agent_route = mock_add_agent(respx_mock, "colleague-token", employer.email).respond(
            200, json=RDV_SERVICE_PUBLIC_AGENT_BODY
        )
        mock_create_rdv_plan(respx_mock, job_application, "access-token")
        client.force_login(employer)

        response = propose_and_follow_redirect_to_preparation(client, job_application)
        assertRedirects(response, RDV_PLAN_URL, fetch_redirect_response=False)
        assert add_agent_route.called
        assert_proposal_recorded(job_application, employer)

    def test_colleague_not_admin(self, client, respx_mock, job_application, employer):
        OAuthTokenFactory(user=employer, access_token="access-token")
        colleague_token(job_application.to_company, access_token="older-token")
        colleague_token(job_application.to_company, access_token="recent-token")
        mock_get_organisation_ids(respx_mock, [])
        mock_add_agent(respx_mock, "recent-token", employer.email).respond(
            403, json={"errors": [{"base": "forbidden"}]}
        )
        mock_add_agent(respx_mock, "older-token", employer.email).respond(200, json=RDV_SERVICE_PUBLIC_AGENT_BODY)
        mock_create_rdv_plan(respx_mock, job_application, "access-token")
        client.force_login(employer)

        response = propose_and_follow_redirect_to_preparation(client, job_application)
        assertRedirects(response, RDV_PLAN_URL, fetch_redirect_response=False)

    def test_already_added_meanwhile(self, client, respx_mock, job_application, employer):
        OAuthTokenFactory(user=employer, access_token="access-token")
        colleague_token(job_application.to_company, access_token="older-token")
        colleague_token(job_application.to_company, access_token="recent-token")
        mock_get_organisation_ids(respx_mock, [])
        mock_add_agent(respx_mock, "recent-token", employer.email).respond(
            422, json={"error_messages": [f"L’agent {employer.email} fait déjà partie de votre organisation."]}
        )
        older_colleague_route = mock_add_agent(respx_mock, "older-token", employer.email)
        client.force_login(employer)

        response = propose_and_follow_redirect_to_preparation(client, job_application)
        assertRedirects(response, job_application_path(job_application), fetch_redirect_response=False)
        assertMessages(response, [messages.Message(messages.ERROR, REQUEST_FAILED_MESSAGE)])
        assert not older_colleague_route.called
        assert not AppointmentProposal.objects.exists()

    def test_refresh_colleague_token(self, client, respx_mock, job_application, employer):
        OAuthTokenFactory(user=employer, access_token="employer-token")
        token = colleague_token(job_application.to_company, expires_at=timezone.now())
        respx_mock.post(TOKEN_URL).respond(200, json=RDV_SERVICE_PUBLIC_TOKEN_BODY)
        mock_get_organisation_ids(respx_mock, [])
        # With the new access token of the colleague
        mock_add_agent(respx_mock, "access-token", employer.email).respond(200, json=RDV_SERVICE_PUBLIC_AGENT_BODY)
        mock_create_rdv_plan(respx_mock, job_application, "employer-token")
        client.force_login(employer)

        response = propose_and_follow_redirect_to_preparation(client, job_application)
        assertRedirects(response, RDV_PLAN_URL, fetch_redirect_response=False)
        token.refresh_from_db()
        assert token.access_token == "access-token"

    def test_no_usable_token(self, client, respx_mock, caplog, job_application, employer):
        company = job_application.to_company
        OAuthTokenFactory(user=employer)
        revoked_token = colleague_token(company, access_token="revoked-token")
        # Never used: this colleague left the company
        colleague_token(company, is_active=False)
        mock_get_organisation_ids(respx_mock, [])
        mock_add_agent(respx_mock, "revoked-token", employer.email).respond(401)
        client.force_login(employer)

        response = propose_and_follow_redirect_to_preparation(client, job_application)
        assertRedirects(response, job_application_path(job_application), fetch_redirect_response=False)
        assertMessages(
            response,
            [
                messages.Message(
                    messages.ERROR,
                    "Nous ne pouvons pas vous ajouter à l’espace RDV Service Public de votre structure. "
                    "Demandez à un collègue qui l’utilise de vous y ajouter depuis RDV Service Public, "
                    "ou contactez le support.",
                )
            ],
        )
        assert not OAuthToken.objects.filter(pk=revoked_token.pk).exists()
        assert f"No member of the company {company.pk} can add an employer to its organisation" in caplog.text
        assert not AppointmentProposal.objects.exists()


class TestOAuthCallback:
    url = reverse("rdv_service_public:oauth_callback")

    def start_oauth(self, client, job_application):
        session = client.session
        session[OAUTH_SESSION_KEY] = {"state": "the-state", "job_application_id": str(job_application.pk)}
        session.save()

    def mock_get_token(self, respx_mock):
        respx_mock.post(
            TOKEN_URL,
            data={
                "client_id": "client-id",
                "client_secret": "S3cr3t!",
                "grant_type": "authorization_code",
                "code": "the-code",
                "redirect_uri": CALLBACK_URL,
            },
        ).respond(200, json=RDV_SERVICE_PUBLIC_TOKEN_BODY)

    def mock_get_me(self, respx_mock, email):
        respx_mock.get(ME_URL, headers={"Authorization": "Bearer access-token"}).respond(
            200, json={"agent": {"id": 42, "first_name": "Alice", "last_name": "Martin", "email": email}}
        )

    def test_callback(self, client, respx_mock, job_application, employer):
        client.force_login(employer)
        self.start_oauth(client, job_application)
        self.mock_get_token(respx_mock)
        # The case of the email doesn't matter
        self.mock_get_me(respx_mock, email=employer.email.upper())
        mock_get_organisation_ids(respx_mock, [812])
        mock_create_rdv_plan(respx_mock, job_application, "access-token")

        response = client.get(self.url, {"code": "the-code", "state": "the-state"})
        assertRedirects(response, RDV_PLAN_URL, fetch_redirect_response=False)
        token = OAuthToken.objects.get(user=employer)
        assert token.access_token == "access-token"
        assert token.refresh_token == "refresh-token"
        assert token.rdv_service_public_agent_id == 42
        assert_proposal_recorded(job_application, employer)
        assert OAUTH_SESSION_KEY not in client.session

    @pytest.mark.parametrize(
        "with_oauth_session",
        [pytest.param(False, id="no_session"), pytest.param(True, id="wrong_state")],
    )
    def test_invalid_state(self, client, respx_mock, job_application, employer, with_oauth_session):
        client.force_login(employer)
        if with_oauth_session:
            self.start_oauth(client, job_application)

        response = client.get(self.url, {"code": "the-code", "state": "another-state"})
        assertRedirects(response, reverse("dashboard:index"), fetch_redirect_response=False)
        assertMessages(
            response, [messages.Message(messages.ERROR, "Une erreur technique est survenue. Merci de recommencer.")]
        )
        assert OAUTH_SESSION_KEY not in client.session

    def test_access_denied(self, client, respx_mock, job_application, employer):
        client.force_login(employer)
        self.start_oauth(client, job_application)

        response = client.get(self.url, {"error": "access_denied", "state": "the-state"})
        assertRedirects(response, job_application_path(job_application), fetch_redirect_response=False)
        assertMessages(
            response,
            [
                messages.Message(
                    messages.ERROR,
                    "Vous devez autoriser La plateforme de l’inclusion à accéder à RDV Service Public "
                    "pour proposer un rendez-vous.",
                )
            ],
        )
        assert not OAuthToken.objects.exists()

    def test_authorization_error(self, client, respx_mock, job_application, employer):
        client.force_login(employer)
        self.start_oauth(client, job_application)

        response = client.get(self.url, {"error": "invalid_scope", "state": "the-state"})
        assertRedirects(response, job_application_path(job_application), fetch_redirect_response=False)
        assertMessages(response, [messages.Message(messages.ERROR, UNAVAILABLE_MESSAGE)])

    def test_missing_code(self, client, respx_mock, job_application, employer):
        client.force_login(employer)
        self.start_oauth(client, job_application)

        response = client.get(self.url, {"state": "the-state"})
        assertRedirects(response, job_application_path(job_application), fetch_redirect_response=False)
        assertMessages(
            response, [messages.Message(messages.ERROR, "Une erreur technique est survenue. Merci de recommencer.")]
        )
        assert not respx_mock.calls.called
        assert not OAuthToken.objects.exists()

    @pytest.mark.parametrize(
        "api_response, message",
        [
            pytest.param(httpx.Response(500), UNAVAILABLE_MESSAGE, id="unavailable"),
            pytest.param(httpx.Response(401, json={"error": "invalid_client"}), REQUEST_FAILED_MESSAGE, id="refused"),
        ],
    )
    def test_rdv_service_public_error(self, client, respx_mock, job_application, employer, api_response, message):
        client.force_login(employer)
        self.start_oauth(client, job_application)
        respx_mock.post(TOKEN_URL).mock(return_value=api_response)

        response = client.get(self.url, {"code": "the-code", "state": "the-state"})
        assertRedirects(response, job_application_path(job_application), fetch_redirect_response=False)
        assertMessages(response, [messages.Message(messages.ERROR, message)])
        assert not OAuthToken.objects.exists()

    def test_agent_of_a_colleague(self, client, respx_mock, job_application, employer):
        client.force_login(employer)
        self.start_oauth(client, job_application)
        self.mock_get_token(respx_mock)
        # A colleague is logged in RDV Service Public in this browser
        self.mock_get_me(respx_mock, email="bob@example.com")

        response = client.get(self.url, {"code": "the-code", "state": "the-state"})
        assertRedirects(response, job_application_path(job_application), fetch_redirect_response=False)
        assertMessages(
            response,
            [
                messages.Message(
                    messages.ERROR,
                    "Vous êtes connecté à RDV Service Public avec le compte bob@example.com. "
                    "Déconnectez-vous de RDV Service Public, puis recommencez.",
                )
            ],
        )
        assert not OAuthToken.objects.exists()
        assert not AppointmentProposal.objects.exists()
