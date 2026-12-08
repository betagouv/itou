import datetime
import hashlib
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.gis.geos import Point
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from pytest_django.asserts import (
    assertContains,
    assertNotContains,
    assertQuerySetEqual,
    assertRedirects,
    assertTemplateNotUsed,
    assertTemplateUsed,
)

from itou.asp.models import Country
from itou.eligibility.enums import AdministrativeCriteriaKind
from itou.files.models import File
from itou.geo.utils import coords_to_geometry
from itou.insertion.models import GenericReferenceItemKind, MobilizationEventKind, Orientation, OrientationProcessLink
from itou.job_applications.enums import SenderKind
from itou.users.enums import ActionKind
from itou.users.models import JobSeekerAssignment
from itou.utils.mocks.api_particulier import RESPONSES, ResponseKind
from itou.www.insertion_views.views import DORA_CAMPAIGN_SESSION_KEY, OrientationStep, OrientationWizardView
from itou.www.job_seekers_views.enums import JobSeekerSessionKinds
from tests.companies.factories import CompanyFactory, CompanyMembershipFactory
from tests.geo.factories import create_qpv
from tests.insertion.factories import (
    GenericReferenceItemFactory,
    MobilizationEventFactory,
    ServiceFactory,
    internal_mobilization_link,
)
from tests.prescribers.factories import PrescriberMembershipFactory
from tests.users.factories import JobSeekerAssignmentFactory, JobSeekerFactory, PrescriberFactory
from tests.utils.testing import get_session_name, parse_response_to_soup, pretty_indented


@pytest.mark.usefixtures("temporary_bucket")
def test_orientation_wizard_happy_path(client, snapshot, mailoutbox):
    membership = PrescriberMembershipFactory(
        organization__authorized=True,
        organization__for_snapshot=True,
        user__for_snapshot=True,
    )
    prescriber = membership.user
    job_seeker = JobSeekerFactory(
        for_snapshot=True,
        email="usager@example.org",
        phone="0607080910",
        address_line_1="9 Allée des Peupliers",
        post_code="33000",
        city="Bordeaux",
        jobseeker_profile__birth_country=Country.objects.get(name="DANEMARK"),
        jobseeker_profile__pole_emploi_id="5555555A",
    )
    JobSeekerAssignmentFactory(job_seeker=job_seeker, professional=prescriber)
    fee = GenericReferenceItemFactory(
        kind=GenericReferenceItemKind.FEE,
        value="payant",
        label="20€",
    )
    public = GenericReferenceItemFactory(
        kind=GenericReferenceItemKind.PUBLIC,
        value="demandeur-emploi",
        label="Demandeur d'emploi",
    )
    service = ServiceFactory(
        uid="test-orientation-wizard-uid",
        name="Service orientation wizard",
        updated_on="2025-01-15",
        source__value="dora",
        lien_mobilisation=internal_mobilization_link(),
        structure__uid="test-structure-orientation-wizard-uid",
        structure__name="Structure orientation wizard",
        structure__updated_on="2025-01-15",
        fee=fee,
        fee_details="adhésion annuelle de 10€ à la MJC Champ Libre + frais de location",
        access_conditions_di="Résident **QPV / ZFRR**",
        contact_email="service.contact@email.fake",
    )
    service.publics.add(public)

    select_job_seeker_url = reverse(
        "insertion_views:orientation_select_job_seeker",
        kwargs={"service_uid": service.uid},
    )
    start_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})

    client.force_login(prescriber)
    response = client.get(start_url)
    assertRedirects(response, select_job_seeker_url, fetch_redirect_response=False)

    response = client.get(select_job_seeker_url)
    assert pretty_indented(parse_response_to_soup(response, "#main .s-section")) == snapshot(name="select-job-seeker")

    response = client.post(select_job_seeker_url, data={"job_seeker": job_seeker.public_id}, follow=True)
    session_uuid = get_session_name(client.session, OrientationWizardView.expected_session_kind)
    conformity_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.CONFORMITY},
    )
    assert response.request["PATH_INFO"] == conformity_url

    replace_session_uuid = [("href", session_uuid, "[UUID of session]"), ("action", session_uuid, "[UUID of session]")]
    response = client.get(conformity_url)
    assert pretty_indented(
        parse_response_to_soup(response, "#main .s-section", replace_in_attr=replace_session_uuid)
    ) == snapshot(name="conformity")

    response = client.post(conformity_url, {"confirms_conditions": "on"})
    referent_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.REFERENT},
    )
    assertRedirects(response, referent_url, fetch_redirect_response=False)

    response = client.get(referent_url)
    assert pretty_indented(
        parse_response_to_soup(response, "#main .s-section", replace_in_attr=replace_session_uuid)
    ) == snapshot(name="referent")

    response = client.post(
        referent_url,
        {
            "referent_last_name": "Dupont",
            "referent_first_name": "Jean",
            "referent_phone": "0612345678",
            "referent_email": "jean@example.com",
        },
    )
    documents_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.DOCUMENTS},
    )
    assertRedirects(response, documents_url, fetch_redirect_response=False)

    response = client.get(documents_url)
    assert pretty_indented(
        parse_response_to_soup(response, "#main .s-section", replace_in_attr=replace_session_uuid)
    ) == snapshot(name="documents")

    response = client.post(
        documents_url,
        {
            "credentials_documents_files": SimpleUploadedFile("doc.pdf", b"x", content_type="application/pdf"),
            "credentials_proof_files": SimpleUploadedFile("proof.pdf", b"y", content_type="application/pdf"),
            "gdpr_consent": "on",
        },
    )
    orientation = Orientation.objects.get()
    details_url = reverse(
        "insertion_views:orientation_details_for_sender",
        kwargs={"orientation_id": orientation.pk},
    )
    assertRedirects(response, details_url, fetch_redirect_response=False)

    assert orientation.beneficiary == job_seeker
    assert orientation.sender == prescriber
    assert orientation.sender_kind == SenderKind.PRESCRIBER
    assert orientation.sender_prescriber_organization == membership.organization
    assert orientation.sender_company is None
    assert orientation.service == service
    assert orientation.referent_first_name == "Jean"
    assert orientation.referent_last_name == "Dupont"
    assert orientation.referent_email == "jean@example.com"
    assert orientation.referent_phone == "0612345678"
    assert orientation.data_protection_commitment is True
    assertQuerySetEqual(
        orientation.documents.all(),
        File.objects.filter(key__in=["orientations/doc.pdf", "orientations/proof.pdf"]),
        ordered=False,
    )

    assert JobSeekerAssignment.objects.filter(
        job_seeker=job_seeker,
        professional=prescriber,
        prescriber_organization=membership.organization,
        last_action_kind=ActionKind.ORIENT,
    ).exists()

    response = client.get(details_url)
    assert pretty_indented(parse_response_to_soup(response, ".toast-container")) == snapshot(name="toast")

    # Notifications
    [structure_email, referent_email, beneficiary_email, sender_email] = mailoutbox
    assert structure_email.to == [service.contact_email]
    assert OrientationProcessLink.objects.filter(orientation=orientation).exists()
    assert referent_email.to == [orientation.referent_email]
    assert beneficiary_email.to == [orientation.beneficiary.email]
    assert sender_email.to == [orientation.sender.email]


def test_documents_step_credential_documents(client):
    prescriber = PrescriberFactory()
    job_seeker = JobSeekerFactory(phone="0606060606")
    service = ServiceFactory(
        extra={
            "forms": [
                {
                    "name": "flyer_PACEA_2025.pdf",
                    "url": "production/eed8a0d4-238d-4921-a133-f5895e79fafb/flyer_PACEA_2025.pdf",
                },
                {
                    "name": "flyer_CEJ_2025.pdf",
                    "url": "production/eed8a0d4-238d-4921-a133-f5895e79fafb/flyer_CEJ_2025.pdf",
                },
            ]
        },
        structure__name="Structure orientation wizard",
    )
    start_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})

    client.force_login(prescriber)
    client.get(start_url + f"?job_seeker_public_id={job_seeker.public_id}")
    session_uuid = get_session_name(client.session, OrientationWizardView.expected_session_kind)
    conformity_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.CONFORMITY},
    )
    referent_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.REFERENT},
    )
    documents_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.DOCUMENTS},
    )

    client.post(conformity_url, {"confirms_conditions": "on"})
    client.post(
        referent_url,
        {
            "referent_last_name": "Dupont",
            "referent_first_name": "Jean",
            "referent_phone": "0612345678",
            "referent_email": "jean@example.com",
        },
    )

    s3_urls = [
        "https://s3.example.com/flyer_PACEA_2025.pdf?token=aaa",
        "https://s3.example.com/flyer_CEJ_2025.pdf?token=bbb",
    ]
    with patch(
        "itou.insertion.models.generate_dora_storage_url",
        side_effect=s3_urls,
    ) as mock_generate_url:
        response = client.get(documents_url)

    assert response.status_code == 200
    assert response.context["credential_documents"] == [
        ("flyer_PACEA_2025.pdf", "https://s3.example.com/flyer_PACEA_2025.pdf?token=aaa"),
        ("flyer_CEJ_2025.pdf", "https://s3.example.com/flyer_CEJ_2025.pdf?token=bbb"),
    ]
    mock_generate_url.assert_any_call("production/eed8a0d4-238d-4921-a133-f5895e79fafb/flyer_PACEA_2025.pdf")
    mock_generate_url.assert_any_call("production/eed8a0d4-238d-4921-a133-f5895e79fafb/flyer_CEJ_2025.pdf")
    assertContains(response, "flyer_PACEA_2025.pdf")
    assertContains(response, "flyer_CEJ_2025.pdf")
    assertContains(response, "https://s3.example.com/flyer_PACEA_2025.pdf?token=aaa")
    assertNotContains(response, "production/eed8a0d4-238d-4921-a133-f5895e79fafb")


def test_start_requires_login(client):
    service = ServiceFactory(
        structure__name="Structure orientation wizard",
    )
    start_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})

    response = client.get(start_url)

    assert response.status_code == 302
    assert "/accounts/login" in response.headers["Location"]


@pytest.mark.parametrize("is_blacklisted, status_code", [(True, 404), (False, 302)])
def test_start_with_non_orientable_di_sources(client, settings, is_blacklisted, status_code):
    prescriber = PrescriberFactory()
    source_value = "source-name"
    if is_blacklisted:
        settings.NON_ORIENTABLE_DI_SOURCES = [source_value]
    service = ServiceFactory(source__value=source_value)
    start_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})
    client.force_login(prescriber)

    response = client.get(start_url)
    assert response.status_code == status_code


def test_start_without_mobilization_link_uses_wizard(client):
    prescriber = PrescriberFactory()
    service = ServiceFactory()
    start_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})
    client.force_login(prescriber)

    response = client.get(start_url)
    assert response.status_code == 302


def test_start_without_mobilization_link_nor_contact_email_stops(client):
    prescriber = PrescriberFactory()
    service = ServiceFactory(contact_email="")
    start_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})
    client.force_login(prescriber)

    response = client.get(start_url)
    assert response.status_code == 404


def test_start_orientation_redirects_when_external_link_preferred(client, settings):
    prescriber = PrescriberFactory()
    source_value = "blacklisted-source"
    settings.NON_ORIENTABLE_DI_SOURCES = [source_value]
    service = ServiceFactory(
        source__value=source_value,
        lien_mobilisation="https://test.example.com",
    )
    assert service.should_mobilize_via_external_link
    start_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})
    service_detail_url = reverse("insertion_views:service_detail", kwargs={"service_uid": service.uid})
    client.force_login(prescriber)

    response = client.get(start_url)
    assertRedirects(response, service_detail_url, fetch_redirect_response=False)


@pytest.mark.parametrize("is_blacklisted,status_code", [(True, 404), (False, 200)])
def test_orientation_select_job_seeker_with_non_orientable_di_sources(client, settings, is_blacklisted, status_code):
    prescriber = PrescriberFactory()
    source_value = "source-name"
    if is_blacklisted:
        settings.NON_ORIENTABLE_DI_SOURCES = [source_value]
    service = ServiceFactory(source__value=source_value)
    select_url = reverse("insertion_views:orientation_select_job_seeker", kwargs={"service_uid": service.uid})
    client.force_login(prescriber)

    response = client.get(select_url)

    assert response.status_code == status_code


def test_orientation_select_job_seeker_redirects_when_external_link_preferred(client):
    prescriber = PrescriberFactory()
    service = ServiceFactory(
        source__value="other",
        lien_mobilisation="https://test.example.com",
    )
    assert service.should_mobilize_via_external_link
    select_url = reverse("insertion_views:orientation_select_job_seeker", kwargs={"service_uid": service.uid})
    service_detail_url = reverse("insertion_views:service_detail", kwargs={"service_uid": service.uid})
    client.force_login(prescriber)

    response = client.get(select_url)
    assertRedirects(response, service_detail_url, fetch_redirect_response=False)


@pytest.mark.parametrize(
    "query,shown",
    [
        ({"mtm_campaign": "DORA"}, True),
        ({"mtm_campaign": "other"}, False),
        ({}, False),
    ],
)
def test_orientation_select_job_seeker_dora_modal(client, query, shown):
    prescriber = PrescriberFactory()
    service = ServiceFactory(source__value="dora", lien_mobilisation=internal_mobilization_link())
    client.force_login(prescriber)

    response = client.get(
        reverse("insertion_views:orientation_select_job_seeker", kwargs={"service_uid": service.uid}, query=query)
    )

    assert response.context["show_dora_modal"] is shown


@pytest.mark.parametrize(
    "query,flagged",
    [
        ({"mtm_campaign": "DORA"}, True),
        ({"mtm_campaign": "other"}, False),
        ({}, False),
    ],
)
def test_orientation_select_job_seeker_stores_dora_campaign(client, query, flagged):
    prescriber = PrescriberFactory()
    service = ServiceFactory(source__value="dora", lien_mobilisation=internal_mobilization_link())
    client.force_login(prescriber)

    client.get(
        reverse("insertion_views:orientation_select_job_seeker", kwargs={"service_uid": service.uid}, query=query)
    )

    assert client.session.get(DORA_CAMPAIGN_SESSION_KEY) is (True if flagged else None)


def test_session_isolation_between_users(client):
    prescriber = PrescriberFactory()
    job_seeker = JobSeekerFactory(phone="0606060606")
    service = ServiceFactory(
        structure__name="Structure orientation wizard",
    )
    intruder = PrescriberFactory()
    start_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})

    client.force_login(prescriber)
    client.get(start_url + f"?job_seeker_public_id={job_seeker.public_id}")
    session_uuid = get_session_name(client.session, OrientationWizardView.expected_session_kind)
    conformity_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.CONFORMITY},
    )

    client.force_login(intruder)
    response = client.get(conformity_url)

    assert response.status_code == 404


def test_orientation_wizard_shows_banner_and_generic_title(client):
    prescriber = PrescriberMembershipFactory(organization__authorized=True).user
    job_seeker = JobSeekerFactory(first_name="Jane", last_name="Doe")
    service = ServiceFactory()
    start_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})

    client.force_login(prescriber)
    client.get(start_url + f"?job_seeker_public_id={job_seeker.public_id}")
    session_uuid = get_session_name(client.session, OrientationWizardView.expected_session_kind)
    conformity_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.CONFORMITY},
    )

    response = client.get(conformity_url)
    assertContains(response, "Vous orientez actuellement")
    assertContains(response, "vers un service")
    assertContains(response, "DOE Jane")
    assertContains(response, "<h1>Orienter vers un service d'insertion</h1>", html=True)


def test_conformity_step_blocks_when_beneficiary_info_is_incomplete(client, snapshot):
    prescriber = PrescriberFactory()
    job_seeker = JobSeekerFactory(first_name="", last_name="DUPONT", phone="0606060606", email="test@example.org")
    service = ServiceFactory(
        uid="test-orientation-incomplete-uid",
        name="Service orientation incomplete",
        updated_on="2025-01-15",
        structure__uid="test-structure-orientation-incomplete-uid",
        structure__name="Structure orientation wizard",
        structure__updated_on="2025-01-15",
    )
    start_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})

    client.force_login(prescriber)
    client.get(start_url + f"?job_seeker_public_id={job_seeker.public_id}")
    session_uuid = get_session_name(client.session, OrientationWizardView.expected_session_kind)
    conformity_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.CONFORMITY},
    )

    response = client.post(conformity_url, {"confirms_conditions": "on"})

    assert response.status_code == 200
    assert (
        pretty_indented(
            parse_response_to_soup(
                response,
                "#main .s-section",
                replace_in_attr=[
                    ("href", session_uuid, "[UUID of session]"),
                    ("action", session_uuid, "[UUID of session]"),
                ],
            )
        )
        == snapshot
    )


def test_conformity_step_with_unblocking_missing_beneficiary_information(client, snapshot):
    prescriber = PrescriberMembershipFactory(organization__authorized=True).user
    job_seeker = JobSeekerFactory(
        for_snapshot=True,
        first_name="Pierre",
        last_name="DUPONT",
        phone="0606060606",
        email="test@example.org",
        title="",
        jobseeker_profile__birthdate=None,
        jobseeker_profile__birth_country=None,
        address_line_1="",
        address_line_2="",
        city="",
        department="",
        post_code="",
    )
    service = ServiceFactory(uid="service-uid")
    start_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})

    client.force_login(prescriber)
    client.get(start_url + f"?job_seeker_public_id={job_seeker.public_id}")
    session_uuid = get_session_name(client.session, OrientationWizardView.expected_session_kind)
    conformity_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.CONFORMITY},
    )

    response = client.get(conformity_url)
    assert (
        pretty_indented(
            parse_response_to_soup(
                response,
                "#main div.c-form",
                replace_in_attr=[
                    ("href", session_uuid, "[UUID of session]"),
                    ("action", session_uuid, "[UUID of session]"),
                ],
            )
        )
        == snapshot
    )


@pytest.mark.parametrize("is_in_qpv,assertion", [(True, assertContains), (False, assertNotContains)])
def test_address_qpv(client, is_in_qpv, assertion):
    create_qpv("QP075019")
    prescriber = PrescriberMembershipFactory(organization__authorized=True).user
    job_seeker = JobSeekerFactory(
        for_snapshot=True,
        geocoding_score=1,
        coords=coords_to_geometry("48.85592", "2.41299") if is_in_qpv else Point(0, 0),
    )
    qpv_markup = '<span class="badge badge-sm rounded-pill bg-success text-white">QPV</span>'
    service = ServiceFactory(uid="service-uid")
    client.force_login(prescriber)
    start_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})
    client.get(start_url + f"?job_seeker_public_id={job_seeker.public_id}")
    session_uuid = get_session_name(client.session, OrientationWizardView.expected_session_kind)

    conformity_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.CONFORMITY},
    )
    response = client.get(conformity_url)
    assertion(response, qpv_markup, html=True)


def test_orientation_wizard_happy_path_as_employer(client, mailoutbox):
    organization = CompanyFactory()
    user = CompanyMembershipFactory(company=organization).user
    job_seeker = JobSeekerFactory(
        first_name="Jean",
        last_name="Dupont",
        email="usager@example.org",
        phone="",
    )
    JobSeekerAssignmentFactory(professional=user, company=organization, job_seeker=job_seeker)
    service = ServiceFactory(
        structure__name="Structure orientation employeur",
        contact_email="service.contact@email.fake",
    )
    start_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})

    client.force_login(user)
    client.get(start_url + f"?job_seeker_public_id={job_seeker.public_id}")

    session_uuid = get_session_name(client.session, OrientationWizardView.expected_session_kind)
    conformity_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.CONFORMITY},
    )
    referent_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.REFERENT},
    )
    documents_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.DOCUMENTS},
    )

    client.post(conformity_url, {"confirms_conditions": "on"})
    client.post(
        referent_url,
        {
            "referent_last_name": "Dupont",
            "referent_first_name": "Jean",
            "referent_phone": "0612345678",
            "referent_email": "jean@example.com",
        },
    )

    response = client.post(documents_url, {"gdpr_consent": "on"})

    orientation = Orientation.objects.get()
    assertRedirects(
        response, reverse("insertion_views:orientation_details_for_sender", kwargs={"orientation_id": orientation.id})
    )
    assert orientation.sender == user
    assert orientation.sender_kind == SenderKind.EMPLOYER
    assert orientation.sender_company == organization
    assert orientation.sender_prescriber_organization is None
    assert not orientation.documents.exists()

    assert JobSeekerAssignment.objects.filter(
        job_seeker=job_seeker,
        professional=user,
        company=organization,
        last_action_kind=ActionKind.ORIENT,
    ).exists()

    # Notifications
    [structure_email, referent_email, beneficiary_email, sender_email] = mailoutbox
    assert structure_email.to == [service.contact_email]
    assert OrientationProcessLink.objects.filter(orientation=orientation).exists()
    assert referent_email.to == [orientation.referent_email]
    assert beneficiary_email.to == [orientation.beneficiary.email]
    assert sender_email.to == [orientation.sender.email]


@pytest.mark.parametrize(
    "authorized,created_by,expected",
    [
        pytest.param(True, False, "Jean DUPONT : usager@example.org", id="authorized"),
        # Expected: a job seeker may turn to a non-authorized prescriber for the first time,
        # who can orient them without being allowed to see their personal information
        pytest.param(False, False, "J… D… : u…", id="not_authorized"),
        pytest.param(False, True, "Jean DUPONT : usager@example.org", id="not_authorized_creator"),
    ],
)
def test_orientation_wizard_and_personal_information(client, authorized, created_by, expected):
    prescriber = PrescriberMembershipFactory(organization__authorized=authorized).user
    job_seeker = JobSeekerFactory(
        first_name="Jean",
        last_name="Dupont",
        email="usager@example.org",
        created_by=prescriber if created_by else None,
    )
    JobSeekerAssignmentFactory(job_seeker=job_seeker, professional=prescriber)
    service = ServiceFactory()
    start_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})
    beneficiary_info_template = "insertion/includes/orientation_beneficiary_contact.html"

    client.force_login(prescriber)
    client.get(start_url, {"job_seeker_public_id": job_seeker.public_id})
    session_uuid = get_session_name(client.session, OrientationWizardView.expected_session_kind)

    response = client.get(
        reverse(
            "insertion_views:orientation_steps",
            kwargs={"session_uuid": session_uuid, "step": OrientationStep.CONFORMITY},
        )
    )
    if authorized or created_by:
        assertTemplateUsed(response, beneficiary_info_template)
    else:
        assertTemplateNotUsed(response, beneficiary_info_template)

    client.post(
        reverse(
            "insertion_views:orientation_steps",
            kwargs={"session_uuid": session_uuid, "step": OrientationStep.CONFORMITY},
        ),
        {"confirms_conditions": "on"},
    )
    client.post(
        reverse(
            "insertion_views:orientation_steps",
            kwargs={"session_uuid": session_uuid, "step": OrientationStep.REFERENT},
        ),
        {
            "referent_last_name": "Dupont",
            "referent_first_name": "Jean",
            "referent_phone": "0612345678",
            "referent_email": "jean@example.com",
        },
    )

    response = client.post(
        reverse(
            "insertion_views:orientation_steps",
            kwargs={"session_uuid": session_uuid, "step": OrientationStep.DOCUMENTS},
        ),
        {"gdpr_consent": "on"},
        follow=True,
    )

    toast_body = (
        '<div class="toast-body">Le récapitulatif de la demande vous a été envoyé, '
        f"ainsi qu’à l’adresse e-mail de {expected}</div>"
    )
    assertContains(response, toast_body, html=True)


def test_orientation_wizard_links_latest_unlinked_mobilization_event(client):
    membership = PrescriberMembershipFactory(organization__authorized=True)
    prescriber = membership.user
    organization = membership.organization
    job_seeker = JobSeekerFactory(first_name="Jean", last_name="Dupont", email="usager@example.org")
    JobSeekerAssignmentFactory(job_seeker=job_seeker, professional=prescriber)
    service = ServiceFactory()
    start_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})

    client.force_login(prescriber)
    client.get(start_url + f"?job_seeker_public_id={job_seeker.public_id}")
    session_uuid = get_session_name(client.session, OrientationWizardView.expected_session_kind)
    conformity_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.CONFORMITY},
    )
    referent_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.REFERENT},
    )
    documents_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.DOCUMENTS},
    )
    client.post(conformity_url, {"confirms_conditions": "on"})
    client.post(
        referent_url,
        {
            "referent_last_name": "Dupont",
            "referent_first_name": "Jean",
            "referent_phone": "0612345678",
            "referent_email": "jean@example.com",
        },
    )

    hashed_session_key = hashlib.sha256(client.session.session_key.encode()).hexdigest()
    event_kwargs = {
        "kind": MobilizationEventKind.SERVICE_ORIENTATION,
        "hashed_session_key": hashed_session_key,
        "user": prescriber,
        "prescriber_organization": organization,
    }
    with freeze_time(timezone.now() - timedelta(hours=1)):
        older_event = MobilizationEventFactory(service=service, structure=service.structure, **event_kwargs)
    latest_event = MobilizationEventFactory(service=service, structure=service.structure, **event_kwargs)
    # An iMER for another service must not be linked.
    other_service = ServiceFactory()
    other_event = MobilizationEventFactory(service=other_service, structure=other_service.structure, **event_kwargs)

    client.post(documents_url, {"gdpr_consent": "on"})

    orientation = Orientation.objects.get()
    latest_event.refresh_from_db()
    older_event.refresh_from_db()
    other_event.refresh_from_db()
    assert latest_event.orientation == orientation
    assert older_event.orientation is None
    assert other_event.orientation is None


def test_orientation_wizard_no_email_if_sender_is_referent(client, mailoutbox):
    organization = CompanyFactory()
    user = CompanyMembershipFactory(company=organization).user
    job_seeker = JobSeekerFactory()
    JobSeekerAssignmentFactory(professional=user, company=organization, job_seeker=job_seeker)
    service = ServiceFactory(
        structure__name="Structure orientation employeur",
        contact_email="service.contact@email.fake",
    )
    start_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})

    client.force_login(user)
    client.get(start_url + f"?job_seeker_public_id={job_seeker.public_id}")

    session_uuid = get_session_name(client.session, OrientationWizardView.expected_session_kind)
    conformity_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.CONFORMITY},
    )
    referent_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.REFERENT},
    )
    documents_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.DOCUMENTS},
    )

    client.post(conformity_url, {"confirms_conditions": "on"})
    client.post(
        referent_url,
        {
            "referent_last_name": "Dupont",
            "referent_first_name": "Jean",
            "referent_phone": "0612345678",
            "referent_email": user.email,
        },
    )
    client.post(documents_url, {"gdpr_consent": "on"})

    orientation = Orientation.objects.get()
    assert orientation.sender_is_referent is True
    assert len(mailoutbox) == 3  # new orientation for structure, sender and beneficiary


def test_orientation_select_job_seeker_lists_company_beneficiaries_for_employer(client):
    company = CompanyFactory()
    employer = CompanyMembershipFactory(company=company).user
    coworker = CompanyMembershipFactory(company=company).user
    job_seeker = JobSeekerFactory(first_name="Jean", last_name="Dupont")
    JobSeekerAssignmentFactory(professional=coworker, company=company, job_seeker=job_seeker)
    service = ServiceFactory()
    select_job_seeker_url = reverse(
        "insertion_views:orientation_select_job_seeker",
        kwargs={"service_uid": service.uid},
    )

    client.force_login(employer)
    response = client.get(select_job_seeker_url)

    assertContains(response, job_seeker.get_inverted_full_name())


def test_conformity_step_allows_missing_beneficiary_phone(client):
    prescriber = PrescriberFactory()
    job_seeker = JobSeekerFactory(
        first_name="Jean",
        last_name="Dupont",
        phone="",
        email="test@example.org",
    )
    service = ServiceFactory()
    start_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})

    client.force_login(prescriber)
    client.get(start_url + f"?job_seeker_public_id={job_seeker.public_id}")
    session_uuid = get_session_name(client.session, OrientationWizardView.expected_session_kind)
    conformity_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.CONFORMITY},
    )

    response = client.post(conformity_url, {"confirms_conditions": "on"})
    referent_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.REFERENT},
    )
    assertRedirects(response, referent_url, fetch_redirect_response=False)


def test_orientation_banner_quitter_ignores_back_url(client):
    prescriber = PrescriberFactory()
    job_seeker = JobSeekerFactory()
    service = ServiceFactory()
    service_detail_url = (
        reverse("insertion_views:service_detail", kwargs={"service_uid": service.uid})
        + f"?job_seeker_public_id={job_seeker.public_id}&back_url=/search/services/results"
    )

    client.force_login(prescriber)
    response = client.get(service_detail_url)
    quit_link = parse_response_to_soup(response, 'a[aria-label="Quitter la procédure"]')
    assert quit_link["href"] == reverse("job_seekers_views:list")


def test_orientation_wizard_banner_quitter_goes_to_job_seekers_list(client):
    prescriber = PrescriberFactory()
    job_seeker = JobSeekerFactory()
    service = ServiceFactory()
    start_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})

    client.force_login(prescriber)
    client.get(start_url + f"?job_seeker_public_id={job_seeker.public_id}")
    session_uuid = get_session_name(client.session, OrientationWizardView.expected_session_kind)
    conformity_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.CONFORMITY},
    )

    response = client.get(conformity_url)
    quit_link = parse_response_to_soup(response, 'a[aria-label="Quitter la procédure"]')
    assert quit_link["href"] == reverse("job_seekers_views:list")


def test_no_error_when_special_chars_in_uid(client):
    """Check that reset url and redirection to orientation_select_job_seeker have encoded uids"""
    prescriber = PrescriberFactory()
    service = ServiceFactory(
        structure__name="Structure orientation wizard",
        uid="fredo--97416_13643-activités / ateliers",  # real case
    )
    start_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})
    select_job_seeker_url = reverse(
        "insertion_views:orientation_select_job_seeker", kwargs={"service_uid": service.uid}
    )
    service_url = reverse("insertion_views:service_detail", kwargs={"service_uid": service.uid})

    client.force_login(prescriber)
    response = client.get(start_url)
    assertRedirects(response, select_job_seeker_url, fetch_redirect_response=False)
    response = client.get(select_job_seeker_url)
    assertContains(response, service_url)  # reset button


def test_orientation_create_job_seeker_starts_with_search_by_email(client):
    prescriber = PrescriberFactory()
    service = ServiceFactory()
    create_job_seeker_url = reverse(
        "job_seekers_views:get_or_create_start",
        query={
            "tunnel": "orientation",
            "from_url": reverse("insertion_views:service_detail", kwargs={"service_uid": service.uid}),
            "service_uid": service.uid,
        },
    )

    client.force_login(prescriber)
    response = client.get(create_job_seeker_url, follow=True)

    job_seeker_session_name = get_session_name(client.session, JobSeekerSessionKinds.GET_OR_CREATE)
    assertRedirects(
        response,
        reverse(
            "job_seekers_views:search_by_email_for_sender",
            kwargs={"session_uuid": job_seeker_session_name},
        ),
    )
    assertContains(response, "<title>Orienter vers un service d'insertion", html=False)
    assertContains(response, "<h1>Orienter vers un service d'insertion</h1>", html=True)
    assertContains(response, '<div class="form-text mt-n2 mb-2">Par exemple\xa0: julie@example.com</div>', html=True)


@pytest.mark.usefixtures("api_particulier_settings")
@freeze_time("2025-01-06 11:11:11")
def test_conformity_step_refreshes_rsa_rights(client, respx_mock):
    response_json = RESPONSES[AdministrativeCriteriaKind.RSA][ResponseKind.CERTIFIED]["json"]
    rsa_mock = respx_mock.get("https://fake-api-particulier.com/v3/dss/revenu_solidarite_active/identite").respond(
        200, json=response_json
    )
    membership = PrescriberMembershipFactory(organization__authorized=True)
    job_seeker = JobSeekerFactory(born_in_france=True)
    JobSeekerAssignmentFactory(job_seeker=job_seeker, professional=membership.user)
    service = ServiceFactory()

    client.force_login(membership.user)
    select_job_seeker_url = reverse(
        "insertion_views:orientation_select_job_seeker", kwargs={"service_uid": service.uid}
    )
    # The POST redirects to start_orientation, which is what creates the wizard session.
    response = client.post(select_job_seeker_url, data={"job_seeker": job_seeker.public_id}, follow=True)
    session_uuid = get_session_name(client.session, OrientationWizardView.expected_session_kind)
    conformity_url = reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.CONFORMITY},
    )
    assert response.request["PATH_INFO"] == conformity_url

    assert len(rsa_mock.calls) == 1
    assertContains(response, "Droits BRSA")
    assertContains(response, "<strong>Ouverts depuis le 01/08/2024</strong>", html=True)
    # Rights open since date_debut_droit, plus the day we asked the API.
    assertContains(response, "vérifié le 06/01/2025")
    job_seeker.jobseeker_profile.refresh_from_db()
    assert job_seeker.jobseeker_profile.rsa_certified_beneficiary is True

    # Rights are not refreshed again on the next visit.
    client.get(conformity_url)
    assert len(rsa_mock.calls) == 1


@pytest.mark.usefixtures("api_particulier_settings")
@freeze_time("2025-01-06 11:11:11")
def test_conformity_step_when_job_seeker_has_no_rsa(client, respx_mock):
    response_json = RESPONSES[AdministrativeCriteriaKind.RSA][ResponseKind.NOT_CERTIFIED]["json"]
    respx_mock.get("https://fake-api-particulier.com/v3/dss/revenu_solidarite_active/identite").respond(
        200, json=response_json
    )
    membership = PrescriberMembershipFactory(organization__authorized=True)
    job_seeker = JobSeekerFactory(born_in_france=True)
    JobSeekerAssignmentFactory(job_seeker=job_seeker, professional=membership.user)
    service = ServiceFactory()

    client.force_login(membership.user)
    response = client.post(
        reverse("insertion_views:orientation_select_job_seeker", kwargs={"service_uid": service.uid}),
        data={"job_seeker": job_seeker.public_id},
        follow=True,
    )
    session_uuid = get_session_name(client.session, OrientationWizardView.expected_session_kind)
    assert response.request["PATH_INFO"] == reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.CONFORMITY},
    )

    assertContains(response, "Droits BRSA")
    assertContains(response, "<strong>Fermés</strong>", html=True)
    # No start date to show, but the user needs to know when we asked.
    assertContains(response, "vérifié le 06/01/2025")
    assertNotContains(response, "Ouverts depuis le")
    job_seeker.jobseeker_profile.refresh_from_db()
    assert job_seeker.jobseeker_profile.rsa_certified_beneficiary is False
    assert job_seeker.jobseeker_profile.rsa_certified_start_date is None


@pytest.mark.usefixtures("api_particulier_settings")
def test_conformity_step_when_api_particulier_is_down(client, respx_mock):
    respx_mock.get("https://fake-api-particulier.com/v3/dss/revenu_solidarite_active/identite").respond(503, json={})
    membership = PrescriberMembershipFactory(organization__authorized=True)
    job_seeker = JobSeekerFactory(born_in_france=True)
    JobSeekerAssignmentFactory(job_seeker=job_seeker, professional=membership.user)
    service = ServiceFactory()

    client.force_login(membership.user)
    response = client.post(
        reverse("insertion_views:orientation_select_job_seeker", kwargs={"service_uid": service.uid}),
        data={"job_seeker": job_seeker.public_id},
        follow=True,
    )
    session_uuid = get_session_name(client.session, OrientationWizardView.expected_session_kind)
    assert response.request["PATH_INFO"] == reverse(
        "insertion_views:orientation_steps",
        kwargs={"session_uuid": session_uuid, "step": OrientationStep.CONFORMITY},
    )

    assert response.status_code == 200
    assertContains(response, "Droits BRSA")
    assertContains(response, "Non renseigné", html=True)
    job_seeker.jobseeker_profile.refresh_from_db()
    assert job_seeker.jobseeker_profile.rsa_certified_beneficiary is None
    assert job_seeker.jobseeker_profile.rsa_certification_checked_at is None


def test_zendesk_widget_not_registered_without_the_campaign_param(client):
    prescriber = PrescriberFactory()
    service = ServiceFactory(source__value="dora", lien_mobilisation=internal_mobilization_link())
    client.force_login(prescriber)

    response = client.get(
        reverse("insertion_views:orientation_select_job_seeker", kwargs={"service_uid": service.uid})
    )

    assertNotContains(response, "tarteaucitron.services.zendesk")


def test_zendesk_widget_registered_on_every_orientation_tunnel_page(client):
    """The Zendesk service must be registered on all the pages of the orientation tunnel."""
    prescriber = PrescriberFactory()
    job_seeker = JobSeekerFactory()
    JobSeekerAssignmentFactory(job_seeker=job_seeker, professional=prescriber)
    service = ServiceFactory(source__value="dora", lien_mobilisation=internal_mobilization_link())
    client.force_login(prescriber)

    needle = "tarteaucitron.services.zendesk"

    # The tunnel entry point, with the campaign param that enables the widget.
    select_job_seeker_url = reverse(
        "insertion_views:orientation_select_job_seeker",
        kwargs={"service_uid": service.uid},
        query={"mtm_campaign": "DORA"},
    )
    assertContains(client.get(select_job_seeker_url), needle)

    # Job seeker creation branch: search by email, then the two creation steps.
    response = client.get(
        reverse(
            "job_seekers_views:get_or_create_start",
            query={
                "tunnel": "orientation",
                "from_url": reverse("insertion_views:service_detail", kwargs={"service_uid": service.uid}),
                "service_uid": service.uid,
            },
        ),
        follow=True,
    )
    assertContains(response, needle)
    job_seeker_session_name = get_session_name(client.session, JobSeekerSessionKinds.GET_OR_CREATE)
    search_by_email_url = reverse(
        "job_seekers_views:search_by_email_for_sender",
        kwargs={"session_uuid": job_seeker_session_name},
    )
    response = client.post(search_by_email_url, data={"email": "not-a-known-user@example.com"}, follow=True)
    assert response.request["PATH_INFO"] == reverse(
        "job_seekers_views:create_job_seeker_step_1_for_orientation",
        kwargs={"session_uuid": job_seeker_session_name},
    )
    assertContains(response, needle)
    # Step 2 is only reachable once step 1 has been completed.
    response = client.post(
        reverse(
            "job_seekers_views:create_job_seeker_step_1_for_orientation",
            kwargs={"session_uuid": job_seeker_session_name},
        ),
        data={"first_name": "Michel", "last_name": "Durant", "birthdate": datetime.date(1978, 12, 20)},
        follow=True,
    )
    assert response.request["PATH_INFO"] == reverse(
        "job_seekers_views:create_job_seeker_step_2_for_orientation",
        kwargs={"session_uuid": job_seeker_session_name},
    )
    assertContains(response, needle)

    # Wizard branch: each step must be completed to reach the next one.
    client.post(select_job_seeker_url, data={"job_seeker": job_seeker.public_id}, follow=True)
    session_uuid = get_session_name(client.session, OrientationWizardView.expected_session_kind)

    def step_url(step):
        return reverse("insertion_views:orientation_steps", kwargs={"session_uuid": session_uuid, "step": step})

    assertContains(client.get(step_url(OrientationStep.CONFORMITY)), needle)
    client.post(step_url(OrientationStep.CONFORMITY), {"confirms_conditions": "on"})

    assertContains(client.get(step_url(OrientationStep.REFERENT)), needle)
    client.post(
        step_url(OrientationStep.REFERENT),
        {
            "referent_last_name": "Dupont",
            "referent_first_name": "Jean",
            "referent_phone": "0612345678",
            "referent_email": "jean@example.com",
        },
    )

    assertContains(client.get(step_url(OrientationStep.DOCUMENTS)), needle)
