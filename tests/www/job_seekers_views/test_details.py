import copy
import datetime
import itertools
import random
import uuid
from functools import partial

import pytest
from dateutil.relativedelta import relativedelta
from django.contrib.gis.geos import Point
from django.template import Context
from django.template.defaultfilters import urlencode as urlencode_filter
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from itoutils.django.testing import assertSnapshotQueries
from itoutils.urls import add_url_params
from pytest_django.asserts import (
    assertContains,
    assertInHTML,
    assertNotContains,
    assertNotInHTML,
    assertRedirects,
    assertTemplateNotUsed,
    assertTemplateUsed,
)

from itou.approvals.enums import ApprovalStatus, ProlongationRequestStatus
from itou.companies.enums import CompanyKind
from itou.eligibility.enums import AdministrativeCriteriaKind
from itou.geo.utils import coords_to_geometry
from itou.job_applications.enums import SenderKind
from itou.rdv_insertion.enums import MotifCategoryType
from itou.users.enums import ActionKind, AssignmentEndReason, JobSeekerAssignmentDisplayMode
from itou.users.models import JobSeekerAssignment
from itou.utils.mocks.rdv_insertion import RDV_INSERTION_USER_SEARCH_BODY
from itou.www.job_seekers_views.views import can_view_external_actions
from tests.approvals.factories import (
    ApprovalFactory,
    ProlongationFactory,
    ProlongationRequestFactory,
    SuspensionFactory,
)
from tests.companies.factories import (
    CompanyFactory,
    CompanyMembershipFactory,
    ContractFactory,
    ProSupportReportFactory,
)
from tests.eligibility.factories import GEIQEligibilityDiagnosisFactory, IAEEligibilityDiagnosisFactory
from tests.geo.factories import create_qpv
from tests.insertion.factories import OrientationFactory
from tests.job_applications.factories import JobApplicationFactory
from tests.prescribers.factories import PrescriberMembershipFactory, PrescriberOrganizationFactory
from tests.rdv_insertion.factories import ParticipationFactory
from tests.users.factories import (
    EmployerFactory,
    ItouStaffFactory,
    JobSeekerAssignmentFactory,
    JobSeekerFactory,
    LaborInspectorFactory,
    PrescriberFactory,
    ProfessionalFactory,
)
from tests.utils.htmx.testing import update_page_with_htmx
from tests.utils.testing import get_request, load_template, parse_response_to_soup, pretty_indented


@freeze_time("2024-08-14")
def test_apply_for_button_as_authorized_prescriber(client):
    authorized_prescriber = PrescriberMembershipFactory(organization__authorized=True).user

    job_application = JobApplicationFactory(
        sent_by_prescriber_alone=True,
        sender=authorized_prescriber,
        created_at=timezone.now() + datetime.timedelta(seconds=10),  # Most recent, stabilize ordering.
        job_seeker__with_mocked_address=True,
    )
    job_application_without_address = JobApplicationFactory(
        sent_by_prescriber_alone=True,
        sender=authorized_prescriber,
        created_at=timezone.now() + datetime.timedelta(seconds=10),  # Most recent, stabilize ordering.
    )
    client.force_login(authorized_prescriber)
    url = reverse("job_seekers_views:details", kwargs={"public_id": job_application.job_seeker.public_id})

    response = client.get(url)
    assertContains(
        response,
        (
            f'<a href="{reverse("search:employers_results")}'
            f'?job_seeker_public_id={job_application.job_seeker.public_id}&city={job_application.job_seeker.city_slug}"'
            'data-matomo-event="true" data-matomo-category="candidature" data-matomo-action="clic"'
            'data-matomo-option="postuler-pour-ce-candidat" class="btn btn-lg btn-primary btn-ico">'
            '<i class="ri-draft-line fw-medium" aria-hidden="true"></i>'
            "<span>Postuler pour cet usager</span>"
            "</a>"
        ),
        html=True,
    )

    # No address
    url = reverse(
        "job_seekers_views:details", kwargs={"public_id": job_application_without_address.job_seeker.public_id}
    )
    response = client.get(url)
    assertContains(
        response,
        (
            f'<a href="{reverse("search:employers_results")}'
            f'?job_seeker_public_id={job_application_without_address.job_seeker.public_id}" '
            'data-matomo-event="true" data-matomo-category="candidature" data-matomo-action="clic"'
            'data-matomo-option="postuler-pour-ce-candidat" class="btn btn-lg btn-primary btn-ico">'
            '<i class="ri-draft-line fw-medium" aria-hidden="true"></i>'
            "<span>Postuler pour cet usager</span>"
            "</a>"
        ),
        html=True,
    )


@freeze_time("2024-08-14")
def test_apply_for_button_as_unauthorized_prescriber(client):
    unauthorized_prescriber = PrescriberMembershipFactory(organization__authorized=False).user

    job_application = JobApplicationFactory(
        sent_by_prescriber_alone=True,
        sender=unauthorized_prescriber,
        created_at=timezone.now() + datetime.timedelta(seconds=10),  # Most recent, stabilize ordering.
        job_seeker__with_mocked_address=True,
    )
    client.force_login(unauthorized_prescriber)
    url = reverse("job_seekers_views:details", kwargs={"public_id": job_application.job_seeker.public_id})

    # User cannot view personal information
    url = reverse("job_seekers_views:details", kwargs={"public_id": job_application.job_seeker.public_id})
    client.force_login(unauthorized_prescriber)

    response = client.get(url)
    assertContains(
        response,
        (
            f'<a href="{reverse("search:employers_results")}'
            f'?job_seeker_public_id={job_application.job_seeker.public_id}"'
            'data-matomo-event="true" data-matomo-category="candidature" data-matomo-action="clic"'
            'data-matomo-option="postuler-pour-ce-candidat" class="btn btn-lg btn-primary btn-ico">'
            '<i class="ri-draft-line fw-medium" aria-hidden="true"></i>'
            "<span>Postuler pour cet usager</span>"
            "</a>"
        ),
        html=True,
    )


ACTION_EXPECTED_BADGE = (
    '<span class="badge badge-sm rounded-pill bg-warning-lighter text-warning">Action attendue</span>'
)


class BaseTestDetails:
    @staticmethod
    def get_details_url(job_seeker):
        return reverse("job_seekers_views:details", kwargs={"public_id": job_seeker.public_id})

    def get_new_details_url(self, job_seeker, *, tab=""):
        return reverse(
            "job_seekers_views:new_details",
            kwargs={"public_id": job_seeker.public_id},
            query={"tab": tab} if tab else {},
        )


class TestJobTab(BaseTestDetails):
    @staticmethod
    def get_job_applications_url(job_seeker):
        return reverse("job_seekers_views:job_applications", kwargs={"public_id": job_seeker.public_id})

    @staticmethod
    def get_contracts_url(job_seeker):
        return reverse("job_seekers_views:contracts", kwargs={"public_id": job_seeker.public_id})

    def test_anonymous_user(self, client):
        job_seeker = JobSeekerFactory()
        url = self.get_details_url(job_seeker)
        response = client.get(url)
        assertRedirects(response, reverse("account_login") + f"?next={url}")

    def test_refused_access(self, client):
        job_seeker = JobSeekerFactory()
        url = self.get_details_url(job_seeker)

        for user in [job_seeker, LaborInspectorFactory()]:
            client.force_login(user)
            response = client.get(url)
            assert response.status_code == 403

    def test_not_a_job_seeker(self, client):
        not_a_job_seeker = random.choice([ProfessionalFactory, ItouStaffFactory])()
        client.force_login(PrescriberFactory())
        url = self.get_details_url(not_a_job_seeker)
        response = client.get(url)
        assert response.status_code == 404

    @freeze_time("2024-08-14")
    def test_with_approval_and_diagnosis_from_employer(self, client, snapshot):
        """
        Employer diagnosis is not displayed to prescriber.
        """
        job_seeker = JobSeekerFactory(for_snapshot=True)
        url = self.get_details_url(job_seeker)
        approval = ApprovalFactory(user=job_seeker, number="XXXXX1212345", with_diagnosis_from_employer=True)

        authorized_prescriber = PrescriberMembershipFactory(
            user__for_snapshot=True, organization__for_snapshot=True, organization__authorized=True
        ).user
        client.force_login(authorized_prescriber)
        with assertSnapshotQueries(snapshot(name="SQL queries")):
            response = client.get(url)
        soup = parse_response_to_soup(
            response,
            selector="#main",
            replace_in_attr=[
                ("href", f"/approvals/details/{approval.public_id}", "/approvals/details/[Public ID of Approval]"),
            ],
        )
        assert pretty_indented(soup) == snapshot(name="HTML page")

    @freeze_time("2024-08-14")
    def test_with_approval_and_diagnosis_from_prescriber(self, client, snapshot):
        job_seeker = JobSeekerFactory(for_snapshot=True)
        url = self.get_details_url(job_seeker)
        authorized_prescriber = PrescriberMembershipFactory(
            user__for_snapshot=True, organization__for_snapshot=True, organization__authorized=True
        ).user
        approval = ApprovalFactory(
            user=job_seeker,
            number="XXXXX1212345",
            eligibility_diagnosis__author=authorized_prescriber,
            eligibility_diagnosis__author_prescriber_organization=authorized_prescriber.prescriberorganization_set.first(),
            eligibility_diagnosis__with_job_seeker_assignment=True,
        )
        assignment = JobSeekerAssignment.objects.get(job_seeker=job_seeker)

        client.force_login(authorized_prescriber)
        with assertSnapshotQueries(snapshot(name="SQL queries")):
            response = client.get(url)
        soup = parse_response_to_soup(
            response,
            selector="#main",
            replace_in_attr=[
                ("href", f"/approvals/details/{approval.public_id}", "/approvals/details/[Public ID of Approval]"),
                (
                    "action",
                    f"/job-seekers/{job_seeker.public_id}/assignments/{assignment.pk}/archive",
                    f"/job-seekers/{job_seeker.public_id}/assignments/[JobSeekerAssignment PK]/archive",
                ),
                (
                    "id",
                    f"archive-assignment-{assignment.pk}-modal",
                    "archive-assignment-[JobSeekerAssignment PK]-modal",
                ),
                (
                    "data-bs-target",
                    f"archive-assignment-{assignment.pk}-modal",
                    "archive-assignment-[JobSeekerAssignment PK]-modal",
                ),
                (
                    "id",
                    f"archive-assignment-{assignment.pk}-modal-title",
                    "archive-assignment-[JobSeekerAssignment PK]-modal-title",
                ),
                (
                    "aria-labelledby",
                    f"archive-assignment-{assignment.pk}-modal-title",
                    "archive-assignment-[JobSeekerAssignment PK]-modal-title",
                ),
                (
                    "href",
                    f"/job-seekers/{job_seeker.public_id}/assignments/{assignment.pk}/edit",
                    f"/job-seekers/{job_seeker.public_id}/assignments/[JobSeekerAssignment PK]/edit",
                ),
            ],
        )
        assert pretty_indented(soup) == snapshot(name="HTML page")

    @freeze_time("2024-08-14")
    def test_with_expired_approval_and_diagnosis(self, client, snapshot):
        job_seeker = JobSeekerFactory(for_snapshot=True)
        url = self.get_details_url(job_seeker)
        authorized_prescriber = PrescriberMembershipFactory(
            user__for_snapshot=True, organization__for_snapshot=True, organization__authorized=True
        ).user
        approval = ApprovalFactory(
            user=job_seeker,
            number="XXXXX1212345",
            start_at="2022-01-01",
            end_at="2023-12-31",
            eligibility_diagnosis__author=authorized_prescriber,
            eligibility_diagnosis__author_prescriber_organization=authorized_prescriber.prescriberorganization_set.first(),
            eligibility_diagnosis__expired=True,
        )

        client.force_login(authorized_prescriber)
        with assertSnapshotQueries(snapshot(name="SQL queries")):
            response = client.get(url)
        soup = parse_response_to_soup(
            response,
            selector="#main",
            replace_in_attr=[
                ("href", f"/approvals/details/{approval.public_id}", "/approvals/details/[Public ID of Approval]"),
            ],
        )
        assert pretty_indented(soup) == snapshot(name="HTML page")

    @pytest.mark.parametrize("is_authorized", [True, False], ids=["authorized prescriber", "prescriber"])
    @freeze_time("2024-08-14")
    def test_job_application_tab(self, client, snapshot, is_authorized):
        prescriber_membership = PrescriberMembershipFactory(
            user__for_snapshot=True, organization__for_snapshot=True, organization__authorized=is_authorized
        )
        sent_by_trait = {"sent_by_authorized_prescriber": True} if is_authorized else {"sent_by_prescriber": True}
        job_application_from_prescriber = JobApplicationFactory(
            for_snapshot=True,
            sender_prescriber_organization=prescriber_membership.organization,
            sender=prescriber_membership.user,
            created_at=timezone.now() + datetime.timedelta(seconds=10),  # Most recent, stabilize ordering.
            with_iae_eligibility_diagnosis=True,
            with_job_seeker_assignment=True,
            **sent_by_trait,
        )
        company_membership = CompanyMembershipFactory(
            company__name="Mann Co.", user__first_name="Elsa", user__last_name="Pithiviers"
        )
        job_application_from_company = JobApplicationFactory(
            pk=uuid.UUID("11111111-1111-1111-1111-222222222222"),
            job_seeker=job_application_from_prescriber.job_seeker,
            to_company__name="Black Mesa",
            sent_by_employer=True,
            sender_company=company_membership.company,
            sender=company_membership.user,
        )
        job_application_from_job_seeker = JobApplicationFactory(
            pk=uuid.UUID("11111111-1111-1111-1111-333333333333"),
            job_seeker=job_application_from_prescriber.job_seeker,
            to_company__name="Aperture Science",
            sent_by_job_seeker=True,
            sender=job_application_from_prescriber.job_seeker,
            created_at=timezone.now() - datetime.timedelta(seconds=10),
        )
        client.force_login(prescriber_membership.user)
        url = self.get_job_applications_url(job_application_from_prescriber.job_seeker)

        with assertSnapshotQueries(snapshot(name="SQL queries")):
            response = client.get(url)
        soup = parse_response_to_soup(
            response,
            selector="#main",
            replace_in_attr=[
                (
                    "href",
                    f"/company/{job_application_from_prescriber.to_company.pk}/card",
                    "/company/[PK of Company]/card",
                ),
                (
                    "href",
                    f"/company/{job_application_from_company.to_company.pk}/card",
                    "/company/[PK of Company]/card",
                ),
                (
                    "href",
                    f"/company/{job_application_from_job_seeker.to_company.pk}/card",
                    "/company/[PK of Company]/card",
                ),
            ],
        )
        assert pretty_indented(soup) == snapshot(name="HTML")

    @freeze_time("2026-06-02")
    def test_job_application_tab_as_siae(self, client, snapshot):
        employer_membership = CompanyMembershipFactory(
            user__for_snapshot=True, company__for_snapshot=True, company__subject_to_iae_rules=True
        )
        job_application_autoprescription = JobApplicationFactory(
            for_snapshot=True,
            sent_by_prescriber_alone=True,
            to_company=employer_membership.company,
            created_at=timezone.now() + datetime.timedelta(seconds=10),  # Most recent, stabilize ordering.
            with_job_seeker_assignment=True,
        )
        job_application_from_prescriber = JobApplicationFactory(
            pk=uuid.UUID("11111111-1111-1111-1111-222222222222"),
            sent_by_prescriber_alone=True,
            job_seeker=job_application_autoprescription.job_seeker,
            to_company=employer_membership.company,
            sender__first_name="Elsa",
            sender__last_name="Pithiviers",
        )

        colleague = EmployerFactory(
            first_name="Gerard", last_name="Menvussa", membership__company=employer_membership.company
        )
        job_application_to_other_company = JobApplicationFactory(
            pk=uuid.UUID("11111111-1111-1111-1111-333333333333"),
            sent_by_employer=True,
            job_seeker=job_application_autoprescription.job_seeker,
            to_company__name="Mann Co.",
            sender_company=employer_membership.company,
            sender=colleague,
        )
        # External job applications are not visible for employers
        JobApplicationFactory(sent_by_job_seeker=True, job_seeker=job_application_autoprescription.job_seeker)

        client.force_login(employer_membership.user)
        url = self.get_job_applications_url(job_application_autoprescription.job_seeker)

        with assertSnapshotQueries(snapshot(name="SQL queries")):
            response = client.get(url)

        assert response.context["received_job_applications"] == [
            job_application_autoprescription,
            job_application_from_prescriber,
        ]
        assert response.context["sent_job_applications"] == [job_application_to_other_company]
        assertContains(response, "Candidatures envoyées")
        assertContains(response, "Candidatures reçues")
        soup = parse_response_to_soup(
            response,
            selector="#main",
            replace_in_attr=[
                (
                    "href",
                    f"/company/{job_application_autoprescription.to_company.pk}/card",
                    "/company/[PK of Company]/card",
                ),
                (
                    "href",
                    f"/company/{job_application_from_prescriber.to_company.pk}/card",
                    "/company/[PK of Company]/card",
                ),
                (
                    "href",
                    f"/company/{job_application_to_other_company.to_company.pk}/card",
                    "/company/[PK of Company]/card",
                ),
            ],
        )
        assert pretty_indented(soup) == snapshot(name="HTML")

    @freeze_time("2024-08-14")
    def test_job_application_tab_shows_external_application_to_authorized_prescriber(self, client, snapshot):
        prescriber_membership = PrescriberMembershipFactory(
            user__for_snapshot=True, organization__for_snapshot=True, organization__authorized=True
        )
        job_application_1 = JobApplicationFactory(
            for_snapshot=True,
            sent_by_authorized_prescriber=True,
            sender_prescriber_organization=prescriber_membership.organization,
            sender=prescriber_membership.user,
            created_at=timezone.now() + datetime.timedelta(seconds=10),  # Most recent, stabilize ordering.
            with_iae_eligibility_diagnosis=True,
            with_job_seeker_assignment=True,
        )
        # External job application (not from the prescriber's org).
        # Appears in the list, but without link to details.
        other_prescriber_membership = PrescriberMembershipFactory(
            organization__authorized=True,
            organization__name="L'Autre Organisation",
            user__first_name="Gerard",
            user__last_name="Menvussa",
        )
        job_application_2 = JobApplicationFactory(
            sent_by_prescriber=True,
            pk=uuid.UUID("11111111-1111-1111-1111-222222222222"),
            job_seeker=job_application_1.job_seeker,
            to_company__name="Autre Entreprise",
            sender_prescriber_organization=other_prescriber_membership.organization,
            sender=other_prescriber_membership.user,
            with_job_seeker_assignment=True,
        )
        client.force_login(prescriber_membership.user)
        url = self.get_job_applications_url(job_application_1.job_seeker)

        with assertSnapshotQueries(snapshot(name="SQL queries")):
            response = client.get(url)
        soup = parse_response_to_soup(
            response,
            selector="#main",
            replace_in_attr=[
                ("href", f"/company/{job_application_1.to_company.pk}/card", "/company/[PK of Company]/card"),
                ("href", f"/company/{job_application_2.to_company.pk}/card", "/company/[PK of Company]/card"),
            ],
        )
        assert pretty_indented(soup) == snapshot(name="HTML")

    @freeze_time("2025-08-07")
    @pytest.mark.parametrize(
        "user_factory,has_ongoing_contract",
        [
            (partial(PrescriberFactory, membership__organization__authorized=True), True),
            (partial(EmployerFactory, membership__company__subject_to_iae_rules=True), False),
            (
                partial(
                    EmployerFactory,
                    membership__company__kind=CompanyKind.EI,
                    membership__company__name="Hair Jordan",
                ),
                True,
            ),
        ],
        ids=["authorized prescriber", "siae without ongoing contract", "siae with ongoing contract"],
    )
    def test_contracts_for_authorized_prescriber_or_employer(
        self, client, snapshot, user_factory, has_ongoing_contract
    ):
        approval = ApprovalFactory(
            for_snapshot=True,
            start_at="2025-01-01",
            end_at="2026-12-31",
        )
        job_seeker = approval.user
        user = user_factory()

        # Not displayed contracts
        ContractFactory(start_date="2025-01-02")  # Contract on another job seeker
        ContractFactory(job_seeker=job_seeker, start_date="2024-12-01", end_date="2024-12-31")  # Before approval
        ContractFactory(job_seeker=job_seeker, start_date="2027-01-01", end_date="2027-06-30")  # After approval

        # Displayed contracts
        ContractFactory(
            company__name="Tif'any",
            job_seeker=job_seeker,
            start_date="2025-01-01",
            end_date="2025-08-07",
            company__kind=CompanyKind.EI,
        )  # Fully inside approval validity
        ContractFactory(
            company__name="Tralal’Hair",
            job_seeker=job_seeker,
            start_date="2025-02-01",
            end_date=None,
            company__kind=CompanyKind.EI,
        )  # start date inside approval validity
        ContractFactory(
            company__name="Faudra Tif Hair",
            job_seeker=job_seeker,
            start_date="2024-10-01",
            end_date="2025-01-10",
            company__kind=CompanyKind.EI,
        )  # end date inside approval validity
        ContractFactory(
            company__name="Inter Planet Hair",
            job_seeker=job_seeker,
            start_date="2024-10-01",
            end_date="2028-06-30",
            company__kind=CompanyKind.EI,
        )  # approval inside contract dates
        ContractFactory(
            company__name="Crini’Hair",
            job_seeker=job_seeker,
            start_date="2024-10-01",
            end_date=None,
            company__kind=CompanyKind.EI,
            company__convention__is_active=False,
        )  # approval inside contract dates, inactive company

        # An employer needs an ongoing contract with the job seeker to view their contracts
        if (company := user.company_set.first()) and has_ongoing_contract:
            ContractFactory(
                company=company,
                job_seeker=job_seeker,
                start_date="2024-10-01",
                end_date=None,
            )

        client.force_login(user)
        response = client.get(self.get_contracts_url(job_seeker))
        assert (
            pretty_indented(
                parse_response_to_soup(
                    response, "#main", replace_in_attr=[("href", str(approval.public_id), "[Public ID of Approval]")]
                )
            )
            == snapshot
        )

    @freeze_time("2026-11-04")
    @pytest.mark.parametrize(
        "user_factory",
        [
            partial(PrescriberFactory, membership__organization__authorized=True),
            partial(
                EmployerFactory,
                membership__company__kind=CompanyKind.EI,
                membership__company__name="Hair Jordan",
            ),
        ],
        ids=["authorized prescriber", "siae"],
    )
    def test_display_contracts_when_no_valid_approval(self, client, snapshot, user_factory):
        expired_approval = ApprovalFactory(
            for_snapshot=True,
            start_at="2024-01-01",
            end_at="2025-12-31",
        )
        job_seeker = expired_approval.user
        user = user_factory()

        # Not displayed contract (ended more than 2 years ago)
        ContractFactory(end_date="2024-11-03")

        # Displayed contracts
        ContractFactory(
            company__name="Tif'any",
            job_seeker=job_seeker,
            start_date="2025-01-01",
            end_date="2025-08-07",
            company__kind=CompanyKind.EI,
        )

        if company := user.company_set.first():
            ContractFactory(
                company=company,
                job_seeker=job_seeker,
                start_date="2025-02-01",
                end_date=None,
            )

        client.force_login(user)
        response = client.get(self.get_contracts_url(job_seeker))
        assert pretty_indented(parse_response_to_soup(response, "#main")) == snapshot

    def test_forbidden_contracts(self, client):
        job_seeker = JobSeekerFactory()
        for user, expected_status in [
            (job_seeker, 403),
            (LaborInspectorFactory(), 403),
            (PrescriberFactory(), 403),
            (PrescriberFactory(membership__organization__authorized=True), 200),
            (EmployerFactory(membership__company__subject_to_iae_rules=True), 200),
            (EmployerFactory(membership__company__not_subject_to_iae_rules=True), 403),
        ]:
            client.force_login(user)
            response = client.get(self.get_contracts_url(job_seeker))
            assert response.status_code == expected_status

    @pytest.mark.parametrize("approval_status", list(ApprovalStatus) + [None])
    @freeze_time("2026-12-01")
    def test_approval_display(self, snapshot, approval_status):
        approval, iae_eligibility_diagnosis = None, None
        if approval_status:
            approval = ApprovalFactory(with_status=approval_status, number="XXXXX1212345")
            iae_eligibility_diagnosis = approval.eligibility_diagnosis
        template = load_template("job_seekers_views/includes/job_tab.html")
        request = get_request(PrescriberFactory())
        rendered = template.render(
            Context(
                {
                    "request": request,
                    "ApprovalStatus": ApprovalStatus,
                    "approval_expires_soon": False,
                    "approval": approval,
                    "iae_eligibility_diagnosis": iae_eligibility_diagnosis,
                    "active_tab": "job",
                    "pending_prolongation_request": None,
                    "user_should_suspend_approval": False,
                    "user_should_prolong_approval": False,
                    "can_view_approval_details": False,
                    "can_view_contracts": False,
                    "latest_contract": None,
                    "received_job_applications": [],
                    "sent_job_applications": [],
                }
            )
        )
        assert pretty_indented(rendered) == snapshot

    @freeze_time("2026-12-01")
    @pytest.mark.parametrize("latest_contract_has_end_date", [True, False], ids=["with end date", "unknown end date"])
    @pytest.mark.parametrize("latest_contract_ended", [True, False], ids=["ended contract", "ongoing contract"])
    def test_contracts_display(self, snapshot, latest_contract_has_end_date, latest_contract_ended):
        job_seeker = JobSeekerFactory(for_snapshot=True)
        end_date = None
        if latest_contract_has_end_date:
            end_date = datetime.date(2026, 11, 28) if latest_contract_ended else datetime.date(2027, 1, 31)

        latest_contract = ContractFactory(
            job_seeker=job_seeker,
            start_date=datetime.date(2026, 1, 1),
            end_date=end_date,
            company__name="Tralal’Hair",
            company__kind=CompanyKind.EI,
            company__convention__is_active=False
            if latest_contract_ended and not latest_contract_has_end_date
            else True,
        )
        latest_contract.display_details = True
        ContractFactory(
            job_seeker=job_seeker,
            start_date="2025-03-17",
            end_date="2025-10-21",
            company__name="Faudra Tif Hair",
            company__kind=CompanyKind.EI,
        )
        ContractFactory(
            job_seeker=job_seeker,
            start_date="2024-06-07",
            end_date="2025-02-23",
            company__name="Inter Planet Hair",
            company__kind=CompanyKind.EI,
        )
        request = get_request(PrescriberFactory())
        template = load_template("job_seekers_views/includes/job_tab.html")
        rendered = template.render(
            Context(
                {
                    "request": request,
                    "active_tab": "job",
                    "approval": None,
                    "ApprovalStatus": ApprovalStatus,
                    "approval_expires_soon": False,
                    "can_view_approval_details": False,
                    "iae_eligibility_diagnosis": None,
                    "pending_prolongation_request": None,
                    "user_should_suspend_approval": False,
                    "user_should_prolong_approval": False,
                    "can_view_contracts": True,
                    "contracts": job_seeker.contracts.order_by("-start_date").all(),
                    "latest_contract": latest_contract,
                    "received_job_applications": [],
                    "sent_job_applications": [],
                }
            )
        )
        assert pretty_indented(rendered) == snapshot

    @freeze_time("2026-11-30")
    @pytest.mark.parametrize(
        "user_factory",
        [
            partial(
                PrescriberFactory,
                for_snapshot=True,
                membership__organization__for_snapshot=True,
            ),
            partial(
                PrescriberFactory,
                for_snapshot=True,
                membership__organization__for_snapshot=True,
                membership__organization__authorized=True,
            ),
            partial(
                EmployerFactory,
                for_snapshot=True,
                membership__company__for_snapshot=True,
                membership__company__subject_to_iae_rules=True,
            ),
            partial(
                EmployerFactory,
                for_snapshot=True,
                membership__company__for_snapshot=True,
                membership__company__kind=random.choice([CompanyKind.GEIQ, CompanyKind.OPCS]),
            ),
        ],
        ids=["prescriber", "authorized prescriber", "iae employer", "geiq or opcs"],
    )
    def test_tab(self, client, snapshot, user_factory):
        user = user_factory()
        job_seeker = JobSeekerFactory(for_snapshot=True)
        prescriber_organization = user.prescriberorganization_set.first()
        company = user.company_set.first()
        is_authorized_prescriber = bool(prescriber_organization and prescriber_organization.is_authorized)
        is_iae_employer = bool(company and company.is_subject_to_iae_rules)
        sender_kind = SenderKind.PRESCRIBER if prescriber_organization else SenderKind.EMPLOYER

        # PASS IAE and latest contract
        approval = ApprovalFactory(user=job_seeker, for_snapshot=True, start_at="2020-02-02", end_at="2026-12-31")
        extra_kwargs = (
            {"company": company}
            if company and is_iae_employer
            else {"company__name": "Aperture Science", "company__kind": CompanyKind.EI}
        )
        ContractFactory(
            job_seeker=job_seeker,
            start_date="2024-01-01",
            end_date="2026-12-31",
            **extra_kwargs,
        )

        # Job applications
        extra_kwargs = {
            "sender": user,
            "sender_prescriber_organization": prescriber_organization,
            "sender_company": company,
        }
        if sender_kind is SenderKind.PRESCRIBER:
            extra_kwargs |= (
                {"sent_by_authorized_prescriber": True} if is_authorized_prescriber else {"sent_by_prescriber": True}
            )
        else:
            extra_kwargs |= {"sent_by_another_employer": True}
        JobApplicationFactory(
            id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
            job_seeker=job_seeker,
            to_company__name="Buy n Large",
            to_company__kind=CompanyKind.EI,
            created_at=timezone.now() + datetime.timedelta(seconds=10),  # Most recent, stabilize ordering.
            with_job_seeker_assignment=True,  # allows authorized prescriber to view external job applications
            **extra_kwargs,
        )  # sent by user
        JobApplicationFactory(
            id=uuid.UUID("11111111-1111-1111-1111-222222222222"),
            job_seeker=job_seeker,
            sent_by_job_seeker=True,
            to_company__name="Lucky Aide",
            to_company__kind=CompanyKind.EI,
            created_at=timezone.now(),
        )  # sent by job seeker
        membership = CompanyMembershipFactory(
            user__first_name="Tripatou",
            user__last_name="Fouillipel",
            company__name="Wanagro",
            company__kind=CompanyKind.EI,
        )
        JobApplicationFactory(
            id=uuid.UUID("11111111-1111-1111-1111-333333333333"),
            job_seeker=job_seeker,
            sent_by_employer=True,
            to_company=membership.company,
            created_at=timezone.now() - datetime.timedelta(seconds=10),
        )  # autoprescription

        # Previous contracts
        ContractFactory(
            company__name="Tralal’Hair",
            job_seeker=job_seeker,
            start_date="2020-02-02",
            end_date="2022-10-10",
            company__kind=CompanyKind.EI,
        )
        ContractFactory(
            company__name="Faudra Tif Hair",
            job_seeker=job_seeker,
            start_date="2022-12-12",
            end_date="2023-09-09",
            company__kind=CompanyKind.EI,
        )

        client.force_login(user)
        with assertSnapshotQueries(snapshot(name="SQL queries")):
            response = client.get(self.get_new_details_url(job_seeker))
        assert (
            pretty_indented(
                parse_response_to_soup(
                    response,
                    selector="#job-tab",
                    replace_in_attr=[
                        (
                            "href",
                            f"/approvals/details/{approval.public_id}",
                            "/approvals/details/[Public ID of Approval]",
                        )
                    ],
                )
            )
            == snapshot
        )

    def test_pending_prolongation_request_alert(self, client, subtests):
        pending_prolongation_request = ProlongationRequestFactory()
        job_seeker = pending_prolongation_request.approval.user
        url = self.get_new_details_url(job_seeker)
        prolongation_request_url = reverse(
            "approvals:prolongation_request_show", kwargs={"prolongation_request_id": pending_prolongation_request.id}
        )
        alert_pending_prolongation_request = f"""
            <a href="{prolongation_request_url}?back_url={url}" class="btn btn-sm btn-primary">
                Traiter la demande
            </a>
        """
        specs = {
            "assigned authorized prescriber": (pending_prolongation_request.assigned_to, assertInHTML),
            "colleague of assigned authorized prescriber": (
                PrescriberFactory(membership__organization=pending_prolongation_request.prescriber_organization),
                assertInHTML,
            ),
            "other authorized prescriber": (
                PrescriberFactory(membership__organization__authorized=True),
                assertNotInHTML,
            ),
            "prescriber": (PrescriberFactory(), assertNotInHTML),
            "employer": (pending_prolongation_request.declared_by, assertNotInHTML),
        }

        for user_kind, (user, assert_function) in specs.items():
            with subtests.test(user_kind):
                client.force_login(user)
                response = client.get(url)
                assert_function(
                    alert_pending_prolongation_request, str(parse_response_to_soup(response, selector="#job-tab"))
                )
                assert_function(
                    ACTION_EXPECTED_BADGE, str(parse_response_to_soup(response, selector="#job-tab-title"))
                )

        pending_prolongation_request.grant(pending_prolongation_request.assigned_to)

        for user_kind, (user, _) in specs.items():
            with subtests.test(user_kind):
                client.force_login(user)
                response = client.get(url)
                assertNotInHTML(
                    alert_pending_prolongation_request, str(parse_response_to_soup(response, selector="#job-tab"))
                )
                assertNotInHTML(
                    ACTION_EXPECTED_BADGE, str(parse_response_to_soup(response, selector="#job-tab-title"))
                )

    @pytest.mark.parametrize("has_contract", [True, False])
    def test_should_suspend_approval_alert_when_no_ongoing_contract_and_approval_still_valid(
        self, client, subtests, has_contract
    ):
        now = timezone.localdate()
        approval = ApprovalFactory(start_at=now - relativedelta(years=1))
        job_seeker = approval.user
        # This job application only serves to allow the SIAE to suspend the approval
        job_application = JobApplicationFactory(
            sent_by_prescriber=True, job_seeker=job_seeker, to_company__subject_to_iae_rules=True, was_hired=True
        )
        contract = (
            ContractFactory(
                job_seeker=job_seeker,
                company=job_application.to_company,
                start_date=approval.start_at,
                end_date=now - relativedelta(days=1),
            )
            if has_contract
            else None
        )
        url = self.get_new_details_url(job_seeker)
        suspend_approval_url = reverse("approvals:suspend", kwargs={"approval_id": approval.id})
        alert_suspend_warning = f"""
            <a href="{suspend_approval_url}?back_url={url}" class="btn btn-sm btn-primary">
                Suspendre le PASS IAE
            </a>
        """
        specs = (
            {
                "ft prescriber allowed to suspend": (
                    JobSeekerAssignmentFactory(
                        job_seeker=job_seeker,
                        professional__membership__organization__france_travail=True,
                    ).professional,
                    assertInHTML,
                ),
                "authorized prescriber": (
                    PrescriberFactory(membership__organization__authorized=True),
                    assertNotInHTML,
                ),
                "prescriber": (PrescriberFactory(), assertNotInHTML),
                "other employer": (EmployerFactory(), assertNotInHTML),
            }
            | {"employer of job seeker": (EmployerFactory(membership__company=contract.company), assertInHTML)}
            if has_contract
            else {}
        )

        for user_kind, (user, assert_function) in specs.items():
            with subtests.test(user_kind):
                client.force_login(user)
                response = client.get(url)
                assert_function(alert_suspend_warning, str(parse_response_to_soup(response, selector="#job-tab")))
                assert_function(
                    ACTION_EXPECTED_BADGE, str(parse_response_to_soup(response, selector="#job-tab-title"))
                )

        SuspensionFactory(approval=approval)

        for user_kind, (user, _) in specs.items():
            with subtests.test(user_kind):
                client.force_login(user)
                response = client.get(url)
                assertNotInHTML(alert_suspend_warning, str(parse_response_to_soup(response, selector="#job-tab")))
                assertNotInHTML(
                    ACTION_EXPECTED_BADGE, str(parse_response_to_soup(response, selector="#job-tab-title"))
                )

    @pytest.mark.parametrize("has_recently_accepted_jobapp", [True, False])
    def test_should_suspend_approval_alert_when_no_contract_and_no_recently_accepted_jobapp(
        self, client, subtests, has_recently_accepted_jobapp
    ):
        now = timezone.localdate()
        approval = ApprovalFactory(start_at=now - relativedelta(years=1), end_at=now + relativedelta(years=1))
        job_seeker = approval.user
        accepted_jobapp = JobApplicationFactory(
            sent_by_prescriber=True, job_seeker=job_seeker, hiring_start_at=now, to_company__subject_to_iae_rules=True
        )
        accepted_at = now - relativedelta(days=10) if has_recently_accepted_jobapp else now - relativedelta(months=3)
        with freeze_time(accepted_at):
            accepted_jobapp.accept(user=EmployerFactory(membership__company=accepted_jobapp.to_company))
        url = self.get_new_details_url(job_seeker)
        suspend_approval_url = reverse("approvals:suspend", kwargs={"approval_id": approval.id})
        alert_suspend_warning = f"""
            <a href="{suspend_approval_url}?back_url={url}" class="btn btn-sm btn-primary">
                Suspendre le PASS IAE
            </a>
        """
        specs = {
            "ft prescriber allowed to suspend": (
                JobSeekerAssignmentFactory(
                    job_seeker=job_seeker,
                    professional__membership__organization__france_travail=True,
                ).professional,
                assertInHTML,
            ),
            "authorized prescriber": (
                PrescriberFactory(membership__organization__authorized=True),
                assertNotInHTML,
            ),
            "prescriber": (PrescriberFactory(), assertNotInHTML),
            "other employer": (EmployerFactory(), assertNotInHTML),
            "employer of job seeker": (
                EmployerFactory(membership__company=accepted_jobapp.to_company),
                assertInHTML,
            ),
        }

        if has_recently_accepted_jobapp:
            for user_kind, (user, _) in specs.items():
                with subtests.test(user_kind):
                    client.force_login(user)
                    response = client.get(url)
                    assertNotInHTML(alert_suspend_warning, str(parse_response_to_soup(response, selector="#job-tab")))
                    assertNotInHTML(
                        ACTION_EXPECTED_BADGE, str(parse_response_to_soup(response, selector="#job-tab-title"))
                    )
        else:
            for user_kind, (user, assert_function) in specs.items():
                with subtests.test(user_kind):
                    client.force_login(user)
                    response = client.get(url)
                    assert_function(alert_suspend_warning, str(parse_response_to_soup(response, selector="#job-tab")))
                    assert_function(
                        ACTION_EXPECTED_BADGE, str(parse_response_to_soup(response, selector="#job-tab-title"))
                    )

            SuspensionFactory(approval=approval)

            for user_kind, (user, _) in specs.items():
                with subtests.test(user_kind):
                    client.force_login(user)
                    response = client.get(url)
                    assertNotInHTML(alert_suspend_warning, str(parse_response_to_soup(response, selector="#job-tab")))
                    assertNotInHTML(
                        ACTION_EXPECTED_BADGE, str(parse_response_to_soup(response, selector="#job-tab-title"))
                    )

    def test_should_prolong_approval_alert_when_contract_ends_before_approval(self, client, subtests):
        now = timezone.localdate()
        approval = ApprovalFactory(start_at=now - relativedelta(days=720))
        job_seeker = approval.user
        contract = ContractFactory(job_seeker=job_seeker, end_date=approval.end_at + relativedelta(days=1))
        url = self.get_new_details_url(job_seeker)
        declare_prolongation_url = reverse("approvals:declare_prolongation", kwargs={"approval_id": approval.id})
        alert_prolongation_warning = f"""
            <a href="{declare_prolongation_url}?back_url={url}" class="btn btn-sm btn-primary">
                Déclarer une prolongation
            </a>
        """
        specs = {
            "authorized prescriber": (
                PrescriberFactory(membership__organization__authorized=True),
                assertNotInHTML,
            ),
            "prescriber": (PrescriberFactory(), assertNotInHTML),
            "employer of job seeker": (EmployerFactory(membership__company=contract.company), assertInHTML),
            "other employer": (EmployerFactory(), assertNotInHTML),
        }

        for user_kind, (user, assert_function) in specs.items():
            with subtests.test(user_kind):
                client.force_login(user)
                response = client.get(url)
                assert_function(alert_prolongation_warning, str(parse_response_to_soup(response, selector="#job-tab")))
                assert_function(
                    ACTION_EXPECTED_BADGE, str(parse_response_to_soup(response, selector="#job-tab-title"))
                )

        ProlongationFactory(approval=approval)

        for user_kind, (user, _) in specs.items():
            with subtests.test(user_kind):
                client.force_login(user)
                response = client.get(url)
                assertNotInHTML(alert_prolongation_warning, str(parse_response_to_soup(response, selector="#job-tab")))
                assertNotInHTML(
                    ACTION_EXPECTED_BADGE, str(parse_response_to_soup(response, selector="#job-tab-title"))
                )


class TestDiagnosisTab(BaseTestDetails):
    @staticmethod
    def get_orientations_url(job_seeker):
        return reverse("job_seekers_views:orientations", kwargs={"public_id": job_seeker.public_id})

    @freeze_time("2024-08-14")
    def test_single_iae_diag_from_prescriber(self, client, snapshot):
        job_seeker = JobSeekerFactory(for_snapshot=True)

        prescriber_membership = PrescriberMembershipFactory(
            user__for_snapshot=True, organization__for_snapshot=True, organization__authorized=True
        )

        IAEEligibilityDiagnosisFactory(
            job_seeker=job_seeker,
            from_prescriber=True,
            author_prescriber_organization=prescriber_membership.organization,
            author=prescriber_membership.user,
            criteria_kinds=[AdministrativeCriteriaKind.RSA, AdministrativeCriteriaKind.ZRR],
        )
        url = self.get_details_url(job_seeker)

        iae_employer = CompanyMembershipFactory(company__subject_to_iae_rules=True).user

        client.force_login(prescriber_membership.user)
        response = client.get(url)
        soup = parse_response_to_soup(response, selector="#main")
        assert pretty_indented(soup) == snapshot(name="snapshot with diag_and_update_eligibility")

        client.force_login(iae_employer)
        response = client.get(url)
        soup = parse_response_to_soup(response, selector="#main")
        assert pretty_indented(soup) == snapshot(name="snapshot with diag")

        non_iae_employer = CompanyMembershipFactory(company__not_subject_to_iae_rules=True).user

        client.force_login(non_iae_employer)
        response = client.get(url)
        soup = parse_response_to_soup(response, selector="#main")
        assert pretty_indented(soup) == snapshot(name="snapshot without diag")

    @freeze_time("2024-08-14")
    def test_single_geiq_diag_from_prescriber(self, client, snapshot):
        job_seeker = JobSeekerFactory(for_snapshot=True)

        prescriber_membership = PrescriberMembershipFactory(
            user__for_snapshot=True, organization__for_snapshot=True, organization__authorized=True
        )

        GEIQEligibilityDiagnosisFactory(
            job_seeker=job_seeker,
            from_prescriber=True,
            author_prescriber_organization=prescriber_membership.organization,
            author=prescriber_membership.user,
            criteria_kinds=[AdministrativeCriteriaKind.AAH, AdministrativeCriteriaKind.PM],
        )
        url = self.get_details_url(job_seeker)

        geiq_employer = CompanyMembershipFactory(company__kind=CompanyKind.GEIQ).user

        client.force_login(geiq_employer)
        response = client.get(url)
        soup = parse_response_to_soup(response, selector="#main")
        assert pretty_indented(soup) == snapshot(name="snapshot with diag and details")

        client.force_login(prescriber_membership.user)
        response = client.get(url)
        soup = parse_response_to_soup(response, selector="#main")
        assert pretty_indented(soup) == snapshot(name="snapshot with diag but without details")

        non_geiq_employer = CompanyMembershipFactory(company__subject_to_iae_rules=True).user
        client.force_login(non_geiq_employer)
        response = client.get(url)
        soup = parse_response_to_soup(response, selector="#main")
        assert pretty_indented(soup) == snapshot(name="snapshot without diag")

    @freeze_time("2024-08-14")
    def test_both_diag_from_prescriber(self, client, snapshot):
        job_seeker = JobSeekerFactory(for_snapshot=True)

        prescriber_membership = PrescriberMembershipFactory(
            user__for_snapshot=True, organization__for_snapshot=True, organization__authorized=True
        )

        GEIQEligibilityDiagnosisFactory(
            job_seeker=job_seeker,
            from_prescriber=True,
            author_prescriber_organization=prescriber_membership.organization,
            author=prescriber_membership.user,
        )
        IAEEligibilityDiagnosisFactory(
            job_seeker=job_seeker,
            from_prescriber=True,
            author_prescriber_organization=prescriber_membership.organization,
            author=prescriber_membership.user,
        )
        url = self.get_details_url(job_seeker)

        client.force_login(prescriber_membership.user)
        response = client.get(url)
        soup = parse_response_to_soup(response, selector="#main")
        assert pretty_indented(soup) == snapshot(name="snapshot with GEIQ & IAE diag")

    @freeze_time("2024-08-14")
    def test_both_diag_from_company(self, client, snapshot):
        job_seeker = JobSeekerFactory(for_snapshot=True)

        geiq_membership = CompanyMembershipFactory(
            company__kind=CompanyKind.GEIQ,
            company__for_snapshot=True,
            user__for_snapshot=True,
        )
        GEIQEligibilityDiagnosisFactory(
            job_seeker=job_seeker,
            from_employer=True,
            author_geiq=geiq_membership.company,
            author=geiq_membership.user,
        )
        iae_membership = CompanyMembershipFactory(
            company__subject_to_iae_rules=True,
            company__for_snapshot=True,
            user__for_snapshot=True,
            user__public_id=uuid.uuid4(),
            user__email="un@autre.email",
        )
        IAEEligibilityDiagnosisFactory(
            job_seeker=job_seeker,
            from_employer=True,
            author_siae=iae_membership.company,
            author=iae_membership.user,
        )
        url = self.get_details_url(job_seeker)

        authorized_prescriber = PrescriberMembershipFactory(organization__authorized=True).user
        client.force_login(authorized_prescriber)
        response = client.get(url)
        soup = parse_response_to_soup(response, selector="#main")
        assert pretty_indented(soup) == snapshot(name="snapshot with both diag")

        client.force_login(geiq_membership.user)
        response = client.get(url)
        soup = parse_response_to_soup(response, selector="#main")
        assert pretty_indented(soup) == snapshot(name="snapshot with GEIQ diag")

        client.force_login(iae_membership.user)
        response = client.get(url)
        soup = parse_response_to_soup(response, selector="#main")
        assert pretty_indented(soup) == snapshot(name="snapshot with IAE diag")

    def test_update_iae_eligibility_buttons(self, client):
        update_eligibility_str = "Mettre à jour son éligibilité IAE"
        validate_eligibility_str = "Valider son éligibilité IAE"

        authorized_prescriber = PrescriberFactory(membership__organization__authorized=True)
        unauthorized_prescriber = PrescriberFactory(membership__organization__authorized=False)

        job_seeker = JobSeekerFactory()
        url = self.get_details_url(job_seeker)

        # A unauthorized prescriber doesn't see the button
        client.force_login(unauthorized_prescriber)
        response = client.get(url)
        assertNotContains(response, update_eligibility_str)
        assertNotContains(response, validate_eligibility_str)

        # A authorized prescriber will the see the validate button as the jobseeker has no diagnostic
        client.force_login(authorized_prescriber)
        response = client.get(url)
        assertNotContains(response, update_eligibility_str)
        assertContains(response, validate_eligibility_str)

        # Same if the jobseeker has an old approval and diagnostic :
        ApprovalFactory(
            user=job_seeker,
            start_at=datetime.date(2021, 1, 1),
            eligibility_diagnosis__expired=True,
        )
        response = client.get(url)
        assertNotContains(response, update_eligibility_str)
        assertContains(response, validate_eligibility_str)

        # With a valid diagnostic, we see the update button
        IAEEligibilityDiagnosisFactory(job_seeker=job_seeker, from_prescriber=True)
        response = client.get(url)
        assertContains(response, update_eligibility_str)
        assertNotContains(response, validate_eligibility_str)

        # With a valid Approval, no link
        ApprovalFactory(user=job_seeker)
        response = client.get(url)
        assertNotContains(response, update_eligibility_str)
        assertNotContains(response, validate_eligibility_str)

    @freeze_time("2026-09-24")
    def test_end_of_contract_banner(self, client, snapshot):
        job_seeker = JobSeekerFactory(for_snapshot=True)
        prescriber = PrescriberFactory(membership__organization__authorized=True)
        today = timezone.localdate()
        a_year_ago = today - datetime.timedelta(days=365)
        ten_days_ago = today - datetime.timedelta(days=10)
        in_ten_days = today + datetime.timedelta(days=10)
        in_ninety_days = today + datetime.timedelta(days=90)
        ContractFactory(
            job_seeker=job_seeker,
            company__email="siae@test.local",
            start_date=a_year_ago,
            end_date=in_ten_days,
        )

        client.force_login(prescriber)

        response = client.get(self.get_details_url(job_seeker))
        assertTemplateUsed(response, "job_seekers_views/includes/end_of_contract_card_banner.html")
        assert pretty_indented(parse_response_to_soup(response, selector="#main")) == snapshot

        # Banner does not appear if the contract does not end soon
        job_seeker = ContractFactory(
            company__email="siae@test.local",
            start_date=a_year_ago,
            end_date=in_ninety_days,
        ).job_seeker
        response = client.get(self.get_details_url(job_seeker))
        assertTemplateNotUsed(response, "job_seekers_views/includes/end_of_contract_card_banner.html")

        # Banner does not appear if the contract has ended without a valid PASS IAE
        job_seeker = ContractFactory(
            job_seeker__first_name="Jean",
            job_seeker__last_name="Dupont",
            company__email="siae@test.local",
            start_date=a_year_ago,
            end_date=ten_days_ago,
        ).job_seeker
        response = client.get(self.get_details_url(job_seeker))
        assertTemplateNotUsed(response, "job_seekers_views/includes/end_of_contract_card_banner.html")

        # With a valid PASS IAE, a support report can still be requested
        ApprovalFactory(user=job_seeker, start_at=a_year_ago, end_at=in_ninety_days)
        response = client.get(self.get_details_url(job_seeker))
        assertContains(response, "Le contrat de travail de ce bénéficiaire a pris fin")
        assertContains(response, "Son contrat s’est terminé le 14/09/2026 et son PASS IAE est encore valide.")
        assertContains(response, "mailto:siae@test.local")
        assertContains(
            response,
            "Le%20contrat%20de%20travail%20d%E2%80%99insertion%20de%20Jean%20DUPONT%20a%20pris%20fin%20et%20son%20"
            "PASS%C2%A0IAE%20est%20encore%20valide.",
        )

    @freeze_time("2026-09-24")
    def test_can_see_end_of_contract_banner(self, client, subtests):
        prescriber = PrescriberFactory()
        authorized_prescriber = PrescriberFactory(membership__organization__authorized=True)
        siae_employer = EmployerFactory(membership__company__subject_to_iae_rules=True)
        other_employer = EmployerFactory(membership__company__not_subject_to_iae_rules=True)
        job_seeker = JobSeekerFactory()
        today = timezone.localdate()
        a_year_ago = today - datetime.timedelta(days=365)
        in_ten_days = today + datetime.timedelta(days=10)
        contract = ContractFactory(
            job_seeker=job_seeker,
            company=siae_employer.company_set.get(),
            start_date=a_year_ago,
            end_date=in_ten_days,
        )
        url = self.get_details_url(job_seeker)

        test_cases = {
            "prescriber": (prescriber, assertTemplateNotUsed),
            "authorized prescriber": (authorized_prescriber, assertTemplateUsed),
            "siae employer": (siae_employer, assertTemplateUsed),
            "other employer": (other_employer, assertTemplateNotUsed),
        }

        for test_label, (user, assert_function) in test_cases.items():
            with subtests.test(test_label):
                client.force_login(user)
                response = client.get(url)
                assert_function(response, "job_seekers_views/includes/end_of_contract_card_banner.html")

        # An SIAE employer can only see the banner if the ending contract is with their own company
        contract.company = CompanyFactory()
        contract.save()
        client.force_login(siae_employer)
        response = client.get(url)
        assertTemplateNotUsed(response, "job_seekers_views/includes/end_of_contract_card_banner.html")

    def test_forbidden_orientations(self, client):
        job_seeker = JobSeekerFactory()

        for user in [job_seeker, LaborInspectorFactory()]:
            client.force_login(user)
            response = client.get(self.get_orientations_url(job_seeker))
            assert response.status_code == 403

    def test_orientations_tab_access(self, client):
        job_seeker = JobSeekerFactory()
        url = self.get_orientations_url(job_seeker)

        client.force_login(job_seeker)
        response = client.get(url)
        assert response.status_code == 403

        user = random.choice([PrescriberFactory, EmployerFactory])()
        client.force_login(user)
        response = client.get(url)
        assert response.status_code == 200

    @pytest.mark.parametrize(
        "user_factory",
        [
            partial(PrescriberFactory, membership__organization__name="Presc. Org."),
            partial(
                PrescriberFactory,
                membership__organization__name="France Travail - CHATELLERAULT",
                membership__organization__authorized=True,
            ),
            partial(
                EmployerFactory,
                membership__company__name="Mann Co.",
                membership__company__subject_to_iae_rules=True,
            ),
        ],
        ids=["prescriber", "authorized prescriber", "employer"],
    )
    @freeze_time("2026-09-25")
    def test_orientations_tab(self, client, snapshot, user_factory):
        job_seeker = JobSeekerFactory(for_snapshot=True)
        user = user_factory()
        prescriber_organization = user.prescriberorganization_set.first()
        company = user.company_set.first()
        sender_kind = SenderKind.PRESCRIBER if prescriber_organization else SenderKind.EMPLOYER
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional=user,
            prescriber_organization=prescriber_organization,
            company=company,
            last_action_kind=ActionKind.APPLY,
        )
        now = timezone.now()
        _orientation_from_outside = OrientationFactory(
            pk=uuid.UUID("11111111-1111-1111-1111-333333333333"),
            beneficiary=job_seeker,
            service__name="Service 3",
            service__structure__name="Structure 3",
            sender__first_name="Ulrich",
            sender__last_name="Vasseur",
            sender_prescriber_organization__name="France Travail - CHASSENEUIL",
            created_at=now - relativedelta(days=3),
        )
        _orientation_by_self = OrientationFactory(
            pk=uuid.UUID("11111111-1111-1111-1111-111111111111"),
            beneficiary=job_seeker,
            service__name="Service 1",
            service__structure__name="Structure 1",
            sender__first_name="Pierre",
            sender__last_name="Dupont",
            sender_kind=sender_kind,
            sender_prescriber_organization=prescriber_organization,
            sender_company=company,
            created_at=now - relativedelta(days=1),
        )
        _orientation_by_colleague = OrientationFactory(
            pk=uuid.UUID("11111111-1111-1111-1111-222222222222"),
            beneficiary=job_seeker,
            service__name="Service 2",
            service__structure__name="Structure 2",
            sender__first_name="Coralie",
            sender__last_name="Martin",
            sender_kind=sender_kind,
            sender_prescriber_organization=prescriber_organization,
            sender_company=company,
            created_at=now - relativedelta(days=2),
        )

        client.force_login(user)
        response = client.get(self.get_orientations_url(job_seeker))
        assert pretty_indented(parse_response_to_soup(response, "#main")) == snapshot

    @freeze_time("2026-11-30")
    def test_tab(self, client, snapshot):
        now = timezone.now()
        job_seeker = JobSeekerFactory(for_snapshot=True)
        user = PrescriberFactory(
            membership__organization__for_snapshot=True, membership__organization__authorized=True, for_snapshot=True
        )
        prescriber_organization = user.prescriberorganization_set.get()
        ProSupportReportFactory(job_seeker=job_seeker, for_snapshot=True)
        membership = PrescriberMembershipFactory(
            user__first_name="Michelilène",
            user__last_name="Gribondu",
            organization__name="Autre org",
            organization__authorized=True,
        )
        IAEEligibilityDiagnosisFactory(
            from_prescriber=True,
            author=membership.user,
            author_prescriber_organization=membership.organization,
            job_seeker=job_seeker,
        )
        _orientation_by_self = OrientationFactory(
            pk=uuid.UUID("11111111-1111-1111-1111-111111111111"),
            beneficiary=job_seeker,
            service__name="Service 1",
            service__structure__name="Structure 1",
            sender=user,
            sender_prescriber_organization=prescriber_organization,
            created_at=now - relativedelta(days=1),
        )
        colleague = PrescriberMembershipFactory(
            user__first_name="Coralie", user__last_name="Martin", organization=prescriber_organization
        ).user
        _orientation_by_colleague = OrientationFactory(
            pk=uuid.UUID("11111111-1111-1111-1111-222222222222"),
            beneficiary=job_seeker,
            service__name="Service 2",
            service__structure__name="Structure 2",
            sender=colleague,
            sender_prescriber_organization=prescriber_organization,
            created_at=now - relativedelta(days=2),
        )
        _orientation_from_outside = OrientationFactory(
            pk=uuid.UUID("11111111-1111-1111-1111-333333333333"),
            beneficiary=job_seeker,
            service__name="Service 3",
            service__structure__name="Structure 3",
            sender__first_name="Ulrich",
            sender__last_name="Vasseur",
            sender_prescriber_organization__name="France Travail - CHASSENEUIL",
            created_at=now - relativedelta(days=3),
        )

        client.force_login(user)
        with assertSnapshotQueries(snapshot(name="SQL queries")):
            response = client.get(self.get_new_details_url(job_seeker, tab="diagnosis"))
        assert pretty_indented(parse_response_to_soup(response, selector="#diagnosis-tab")) == snapshot

    @pytest.mark.parametrize("user_kind", ["authorized prescriber", "prescriber", "employer"])
    def test_eligibility_diagnosis_alert(self, client, user_kind):
        job_seeker = JobSeekerFactory()
        match user_kind:
            case "authorized prescriber":
                user = PrescriberFactory(membership__organization__authorized=True)
            case "prescriber":
                user = PrescriberFactory()
            case _:
                user = EmployerFactory()
        url = self.get_new_details_url(job_seeker, tab="diagnosis")
        update_eligibility_url = reverse(
            "eligibility_views:update_iae", kwargs={"job_seeker_public_id": job_seeker.public_id}
        )
        find_authorized_prescriber_url = reverse("search:prescribers_results")
        valide_eligibility_btn = f"""
            <div class="col-12 col-md-auto mt-3 mt-md-0 d-flex align-items-center justify-content-center">
                <a href="{update_eligibility_url}?back_url={urlencode_filter(url)}" class="btn btn-ico btn-primary">
                    Valider l’éligibilité
                </a>
            </div>
        """
        find_authorized_prescriber_btn = f"""
            <div class="col-12 col-md-auto mt-3 mt-md-0 d-flex align-items-center justify-content-center">
                <a href="{find_authorized_prescriber_url}" class="btn btn-primary">
                    Trouver un prescripteur habilité
                </a>
            </div>
        """

        client.force_login(user)
        response = client.get(url)
        diagnosis_tab_soup = str(parse_response_to_soup(response, selector="#diagnosis-tab"))
        diagnosis_tab_title_soup = str(parse_response_to_soup(response, selector="#diagnosis-tab-title"))
        match user_kind:
            case "authorized prescriber":
                assertInHTML(valide_eligibility_btn, diagnosis_tab_soup)
                assertNotInHTML(find_authorized_prescriber_btn, diagnosis_tab_soup)
                assertInHTML(ACTION_EXPECTED_BADGE, diagnosis_tab_title_soup)
            case "prescriber":
                assertNotInHTML(valide_eligibility_btn, diagnosis_tab_soup)
                assertInHTML(find_authorized_prescriber_btn, diagnosis_tab_soup)
                assertNotInHTML(ACTION_EXPECTED_BADGE, diagnosis_tab_title_soup)
            case _:
                assertNotInHTML(valide_eligibility_btn, diagnosis_tab_soup)
                assertNotInHTML(find_authorized_prescriber_btn, diagnosis_tab_soup)
                assertNotInHTML(ACTION_EXPECTED_BADGE, diagnosis_tab_title_soup)

        IAEEligibilityDiagnosisFactory(from_prescriber=True, job_seeker=job_seeker)
        response = client.get(url)
        diagnosis_tab_soup = str(parse_response_to_soup(response, selector="#diagnosis-tab"))
        diagnosis_tab_title_soup = str(parse_response_to_soup(response, selector="#diagnosis-tab-title"))
        assertNotInHTML(valide_eligibility_btn, diagnosis_tab_soup)
        assertNotInHTML(find_authorized_prescriber_btn, diagnosis_tab_soup)
        assertNotInHTML(ACTION_EXPECTED_BADGE, diagnosis_tab_title_soup)

    @pytest.mark.parametrize(
        "user_kind", ["authorized prescriber", "prescriber", "iae employer of job seeker", "other employer"]
    )
    @pytest.mark.parametrize("contract_kind", ["ending soon", "ended recently"])
    @pytest.mark.parametrize("company_email", ["test+siae@inclusion.gouv.fr", ""])
    def test_pro_support_report_alert(self, client, user_kind, contract_kind, company_email):
        now = timezone.localdate()
        ONE_YEAR = relativedelta(years=1)
        TEN_DAYS = relativedelta(days=10)
        approval = ApprovalFactory(start_at=now - ONE_YEAR, end_at=now + ONE_YEAR)
        job_seeker = approval.user
        match contract_kind:
            case "ending soon":
                contract = ContractFactory(
                    job_seeker=job_seeker,
                    start_date=approval.start_at,
                    end_date=now + TEN_DAYS,
                    company__email=company_email,
                )
            case _:  # ended recently
                contract = ContractFactory(
                    job_seeker=job_seeker,
                    start_date=approval.start_at,
                    end_date=now - TEN_DAYS,
                    company__email=company_email,
                )
        match user_kind:
            case "authorized prescriber":
                user = PrescriberFactory(membership__organization__authorized=True)
            case "prescriber":
                user = PrescriberFactory()
            case "iae employer of job seeker":
                user = EmployerFactory(membership__company=contract.company)
            case _:
                user = EmployerFactory()
        # Only users with the permission to view reports can fill a report or ask for one.
        # Having an active assignment with the job seeker is a sufficient condition.
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            prescriber_organization=user.prescriberorganization_set.first(),
            company=user.company_set.first(),
        )
        url = self.get_new_details_url(job_seeker, tab="diagnosis")

        client.force_login(user)
        response = client.get(url)
        diagnosis_tab_title_soup = str(parse_response_to_soup(response, selector="#diagnosis-tab-title"))
        match user_kind:
            case "authorized prescriber":
                assertTemplateUsed(response, "job_seekers_views/includes/new_end_of_contract_card_banner.html")
                if company_email:
                    assertContains(response, "Demander un bilan d’accompagnement")
                else:
                    assertNotContains(response, "Demander un bilan d’accompagnement")
                assertNotInHTML(ACTION_EXPECTED_BADGE, diagnosis_tab_title_soup)
            case "prescriber":
                assertTemplateNotUsed(response, "job_seekers_views/includes/new_end_of_contract_card_banner.html")
                assertNotInHTML(ACTION_EXPECTED_BADGE, diagnosis_tab_title_soup)
            case "iae employer of job seeker":
                assertTemplateUsed(response, "job_seekers_views/includes/new_end_of_contract_card_banner.html")
                assertContains(response, "Remplir le bilan")
                assertInHTML(ACTION_EXPECTED_BADGE, diagnosis_tab_title_soup)
            case _:  # other employer
                assertTemplateNotUsed(response, "job_seekers_views/includes/new_end_of_contract_card_banner.html")
                assertNotInHTML(ACTION_EXPECTED_BADGE, diagnosis_tab_title_soup)

        ProSupportReportFactory(contract=contract)
        response = client.get(url)
        diagnosis_tab_title_soup = str(parse_response_to_soup(response, selector="#diagnosis-tab-title"))
        assertNotInHTML(ACTION_EXPECTED_BADGE, diagnosis_tab_title_soup)
        assertTemplateNotUsed(response, "job_seekers_views/includes/new_end_of_contract_card_banner.html")

    @freeze_time("2026-12-12")
    @pytest.mark.parametrize(
        "contract_factory",
        [
            pytest.param(
                partial(ContractFactory, end_date=datetime.date(2027, 2, 6)), id="contract does not end soon"
            ),
            pytest.param(
                partial(ContractFactory, end_date=datetime.date(2026, 12, 1)), id="contract ended without approval"
            ),
        ],
    )
    @pytest.mark.parametrize("user_kind", ["authorized prescriber", "employer"])
    def test_no_end_of_contract_banner_outside_end_of_journey(self, client, contract_factory, user_kind):
        # We create an eligibility diagnosis for the job seeker
        # so that the "action expected" badge doesn't show up.
        iae_diag = IAEEligibilityDiagnosisFactory(from_prescriber=True)
        job_seeker = iae_diag.job_seeker
        contract = contract_factory(job_seeker=job_seeker, start_date=datetime.date(2026, 1, 1))
        match user_kind:
            case "authorized prescriber":
                user = iae_diag.author
            case _:  # employer
                user = EmployerFactory(membership__company=contract.company)
        url = self.get_new_details_url(job_seeker, tab="diagnosis")

        client.force_login(user)

        response = client.get(url)
        assert not response.context["can_fill_report"]
        assert not response.context["can_ask_for_report"]
        assertTemplateNotUsed(response, "job_seekers_views/includes/end_of_contract_card_banner.html")
        diagnosis_tab_title_soup = str(parse_response_to_soup(response, selector="#diagnosis-tab-title"))
        assertNotInHTML(ACTION_EXPECTED_BADGE, diagnosis_tab_title_soup)


class TestAssignmentsTab(BaseTestDetails):
    @staticmethod
    def get_advisors_url(job_seeker):
        return reverse("job_seekers_views:advisors", kwargs={"public_id": job_seeker.public_id})

    @staticmethod
    def get_appointments_url(job_seeker):
        return reverse("job_seekers_views:appointments", kwargs={"public_id": job_seeker.public_id})

    def test_forbidden_advisors(self, client):
        job_seeker = JobSeekerFactory()
        url = reverse("job_seekers_views:advisors", kwargs={"public_id": job_seeker.public_id})

        for user in [job_seeker, LaborInspectorFactory()]:
            client.force_login(user)
            response = client.get(url)
            assert response.status_code == 403

    def test_advisors_tab_access(self, client):
        job_seeker = JobSeekerFactory()
        url = self.get_details_url(job_seeker)
        advisors_tab_url = self.get_advisors_url(job_seeker)

        client.force_login(job_seeker)
        response = client.get(advisors_tab_url)
        assert response.status_code == 403

        user = random.choice([PrescriberFactory, EmployerFactory])()
        JobSeekerAssignmentFactory(job_seeker=job_seeker, professional=user)
        client.force_login(user)
        response = client.get(url)
        response = client.get(advisors_tab_url)
        assert response.status_code == 200

    def test_advisors_tab(self, client, snapshot):
        job_seeker = JobSeekerFactory(for_snapshot=True)
        url = self.get_advisors_url(job_seeker)
        user = PrescriberFactory(
            membership__organization__for_snapshot=True,
            for_snapshot=True,
        )
        assignment = JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional=user,
            last_action_kind=ActionKind.APPLY,
            created_at=datetime.datetime(2025, 11, 12, 11, tzinfo=datetime.UTC),
            last_action_at=datetime.datetime(2026, 1, 3, 11, tzinfo=datetime.UTC),
        )

        client.force_login(user)

        response = client.get(url)
        assert pretty_indented(
            parse_response_to_soup(
                response,
                "#main",
                replace_in_attr=[
                    (
                        "href",
                        f"/job-seekers/display/{assignment.pk}",
                        "/job-seekers/display/[JobSeekerAssignment PK]",
                    ),
                    (
                        "hx-post",
                        f"/job-seekers/display/{assignment.pk}",
                        "/job-seekers/display/[JobSeekerAssignment PK]",
                    ),
                    (
                        "id",
                        str(assignment.pk),
                        "[JobSeekerAssignment PK]",
                    ),
                    (
                        "action",
                        f"/job-seekers/{job_seeker.public_id}/assignments/{assignment.pk}/archive",
                        f"/job-seekers/{job_seeker.public_id}/assignments/[JobSeekerAssignment PK]/archive",
                    ),
                    (
                        "id",
                        f"archive-assignment-{assignment.pk}-modal",
                        "archive-assignment-[JobSeekerAssignment PK]-modal",
                    ),
                    (
                        "data-bs-target",
                        f"archive-assignment-{assignment.pk}-modal",
                        "archive-assignment-[JobSeekerAssignment PK]-modal",
                    ),
                    (
                        "id",
                        f"archive-assignment-{assignment.pk}-modal-title",
                        "archive-assignment-[JobSeekerAssignment PK]-modal-title",
                    ),
                    (
                        "aria-labelledby",
                        f"archive-assignment-{assignment.pk}-modal-title",
                        "archive-assignment-[JobSeekerAssignment PK]-modal-title",
                    ),
                    (
                        "href",
                        f"/job-seekers/{job_seeker.public_id}/assignments/{assignment.pk}/edit",
                        f"/job-seekers/{job_seeker.public_id}/assignments/[JobSeekerAssignment PK]/edit",
                    ),
                ],
            )
        ) == snapshot(name="active_only")

        assignment.ended_at = datetime.datetime(2026, 3, 23, 11, tzinfo=datetime.UTC)
        assignment.end_reason = AssignmentEndReason.MANUAL
        assignment.save()
        response = client.get(url)
        assert pretty_indented(
            parse_response_to_soup(
                response,
                "#main",
                replace_in_attr=[
                    (
                        "href",
                        f"/job-seekers/display/{assignment.pk}",
                        "/job-seekers/display/[JobSeekerAssignment PK]",
                    ),
                    (
                        "hx-post",
                        f"/job-seekers/display/{assignment.pk}",
                        "/job-seekers/display/[JobSeekerAssignment PK]",
                    ),
                    (
                        "id",
                        str(assignment.pk),
                        "[JobSeekerAssignment PK]",
                    ),
                    (
                        "href",
                        f"/job-seekers/{job_seeker.public_id}/assignments/{assignment.pk}/edit",
                        f"/job-seekers/{job_seeker.public_id}/assignments/[JobSeekerAssignment PK]/edit",
                    ),
                ],
            )
        ) == snapshot(name="inactive_only")

    @pytest.mark.parametrize("display_mode", JobSeekerAssignmentDisplayMode)
    @freeze_time("2026-08-08")
    def test_assignment_display(self, snapshot, display_mode):
        assignment = JobSeekerAssignmentFactory(
            job_seeker__for_snapshot=True,
            display_mode=display_mode,
            professional__for_snapshot=True,
            last_action_kind=ActionKind.APPLY,
        )
        request = get_request(ProfessionalFactory())

        template = load_template("job_seekers_views/includes/advisor.html")
        rendered = template.render(Context({"assignment": assignment, "request": request}))
        rendered = rendered.replace(
            f"/job-seekers/display/{assignment.pk}",
            "/job-seekers/display/[JobSeekerAssignment PK]",
        )
        rendered = rendered.replace(
            f"card-{assignment.pk}",
            "card-[JobSeekerAssignment PK]",
        )
        rendered = rendered.replace(
            f"email-{assignment.pk}",
            "email-[JobSeekerAssignment PK]",
        )
        rendered = rendered.replace(
            f"phone-{assignment.pk}",
            "phone-[JobSeekerAssignment PK]",
        )
        if assignment.organization:
            rendered = rendered.replace(
                assignment.organization.display_name,
                "[Org display name]",
            )
        assert pretty_indented(rendered) == snapshot

    @pytest.mark.parametrize("action_kind", ActionKind)
    @freeze_time("2026-08-08")
    def test_assignment_display_actions(self, snapshot, action_kind):
        assignment = JobSeekerAssignmentFactory(
            job_seeker__for_snapshot=True,
            display_mode=JobSeekerAssignmentDisplayMode.ACTIVE_WITH_ORG_AND_MEMBERSHIP,  # pick one arbitrarily
            professional__for_snapshot=True,
            last_action_kind=action_kind,
        )
        request = get_request(PrescriberFactory())

        template = load_template("job_seekers_views/includes/advisor.html")
        rendered = template.render(Context({"assignment": assignment, "request": request}))
        rendered = rendered.replace(
            f"/job-seekers/display/{assignment.pk}",
            "/job-seekers/display/[JobSeekerAssignment PK]",
        )
        rendered = rendered.replace(
            f"card-{assignment.pk}",
            "card-[JobSeekerAssignment PK]",
        )
        rendered = rendered.replace(
            f"email-{assignment.pk}",
            "email-[JobSeekerAssignment PK]",
        )
        rendered = rendered.replace(
            f"phone-{assignment.pk}",
            "phone-[JobSeekerAssignment PK]",
        )
        if assignment.organization:
            rendered = rendered.replace(
                assignment.organization.display_name,
                "[Org display name]",
            )
        assert pretty_indented(rendered) == snapshot

    def test_oneself_assignment_display(self, client):
        assignment = JobSeekerAssignmentFactory(
            job_seeker__for_snapshot=True,
            professional__for_snapshot=True,
            display_mode=JobSeekerAssignmentDisplayMode.ACTIVE_WITH_ORG_AND_MEMBERSHIP,
        )
        badge = '<span class="badge badge-xs rounded-pill bg-info-lighter text-info">C’est vous</span>'
        url = self.get_advisors_url(assignment.job_seeker)

        client.force_login(assignment.professional)
        response = client.get(url)
        assertContains(response, badge, html=True)

        client.force_login(PrescriberFactory())
        response = client.get(url)
        assertNotContains(response, badge, html=True)

    def test_assignment_duration(self):
        assignment = JobSeekerAssignmentFactory(
            job_seeker__for_snapshot=True,
            professional__for_snapshot=True,
            last_action_kind=ActionKind.APPLY,
            created_at=datetime.datetime(2025, 12, 1, 11, tzinfo=datetime.UTC),
        )
        ongoing_str = "Depuis le 01/12/2025"
        ended_str = "Du 01/12/2025 au 02/03/2026"

        request = get_request(PrescriberFactory())
        template = load_template("job_seekers_views/includes/advisor.html")
        rendered = template.render(Context({"assignment": assignment, "request": request}))
        assert ongoing_str in rendered
        assert ended_str not in rendered

        assignment.ended_at = datetime.datetime(2026, 3, 2, 11, tzinfo=datetime.UTC)
        rendered = template.render(Context({"assignment": assignment, "request": request}))
        assert ongoing_str not in rendered
        assert ended_str in rendered

    def test_advisors_tab_buttons_displayed(self, client):
        assignment = JobSeekerAssignmentFactory()
        user = PrescriberFactory()
        organization = user.prescriberorganization_set.get()
        url = self.get_advisors_url(assignment.job_seeker)
        archive_assignment_btn = f"""
            <button type="button" class="btn btn-ico btn-outline-primary w-100 w-md-auto"
                  data-bs-toggle="modal" data-bs-target="#archive-assignment-{assignment.pk}-modal">
                <i class="ri-stop-circle-line ri-lg" aria-hidden="true"></i>
                <span>Terminer mon accompagnement</span>
            </button>
        """
        edit_assignment_url = (
            reverse(
                "job_seekers_views:edit_assignment",
                kwargs={"public_id": assignment.job_seeker.public_id, "assignment_pk": assignment.pk},
            )
            + f"?back_url={url}"
        )
        edit_assignment_btn = f"""
            <a class="btn btn-ico btn-outline-primary w-100 w-md-auto" href={edit_assignment_url}
                  data-matomo-event="true" data-matomo-category="accompagnateur"
                  data-matomo-action="clic" data-matomo-option="modifier-accompagnement">
                <i class="ri-pencil-line ri-lg" aria-hidden="true"></i>
                <span>Modifier mon accompagnement</span>
            </a>
        """
        fill_assignment_reason_btn = f"""
            <a href={edit_assignment_url} data-matomo-event="true" data-matomo-category="accompagnateur"
                  data-matomo-action="clic" data-matomo-option="renseigner-motif-accompagnement">
                Préciser le motif de mon accompagnement
            </a>
        """
        switch_organization_btn = "Me connecter à cette structure"
        not_a_member_warning = (
            "Vous ne faites plus partie de cette structure. Vous ne pouvez plus modifier cet accompagnement."
        )

        # Assignment with different user
        client.force_login(user)
        response = client.get(url)
        assertNotContains(response, archive_assignment_btn, html=True)
        assertNotContains(response, edit_assignment_btn, html=True)
        assertNotContains(response, fill_assignment_reason_btn, html=True)
        assertNotContains(response, switch_organization_btn)
        assertNotContains(response, not_a_member_warning)

        # Assignment with no organization
        assignment.professional = user
        assignment.save()
        response = client.get(url)
        assertContains(response, archive_assignment_btn, html=True)
        assertContains(response, edit_assignment_btn, html=True)
        assertContains(response, fill_assignment_reason_btn, html=True)
        assertNotContains(response, switch_organization_btn)
        assertNotContains(response, not_a_member_warning)

        # Assignment with organization user is not a member of
        assignment.prescriber_organization = PrescriberOrganizationFactory()
        assignment.save()
        response = client.get(url)
        assertNotContains(response, archive_assignment_btn, html=True)
        assertNotContains(response, edit_assignment_btn, html=True)
        assertNotContains(response, fill_assignment_reason_btn, html=True)
        assertNotContains(response, switch_organization_btn)
        assertContains(response, not_a_member_warning)

        # Assignment with different organization
        assignment.prescriber_organization = PrescriberOrganizationFactory(with_membership=True, membership__user=user)
        assignment.save()
        response = client.get(url)
        assertNotContains(response, archive_assignment_btn, html=True)
        assertNotContains(response, edit_assignment_btn, html=True)
        assertNotContains(response, fill_assignment_reason_btn, html=True)
        assertContains(response, switch_organization_btn)
        assertNotContains(response, not_a_member_warning)

        # Assignment with same organization
        assignment.prescriber_organization = organization
        assignment.save()
        response = client.get(url)
        assertContains(response, archive_assignment_btn, html=True)
        assertContains(response, edit_assignment_btn, html=True)
        assertContains(response, fill_assignment_reason_btn, html=True)
        assertNotContains(response, switch_organization_btn)
        assertNotContains(response, not_a_member_warning)

        # Archived assignment
        assignment.ended_at = timezone.now()
        assignment.end_reason = AssignmentEndReason.AUTOMATIC
        assignment.save()
        response = client.get(url)
        assertNotContains(response, archive_assignment_btn, html=True)
        assertContains(response, edit_assignment_btn, html=True)
        assertContains(response, fill_assignment_reason_btn, html=True)
        assertNotContains(response, switch_organization_btn)
        assertNotContains(response, not_a_member_warning)

        # Assignment with reason
        assignment.reason = "iae"
        assignment.save()
        response = client.get(url)
        assertNotContains(response, archive_assignment_btn, html=True)
        assertContains(response, edit_assignment_btn, html=True)
        assertNotContains(response, fill_assignment_reason_btn, html=True)
        assertNotContains(response, switch_organization_btn)
        assertNotContains(response, not_a_member_warning)

    RDVI_SEARCH_URL = "https://rdv-insertion.fake/api/plateforme_inclusion/users/search"

    @pytest.fixture(autouse=True)
    def rdvi_settings(self, settings):
        settings.RDV_INSERTION_PLATEFORME_INCLUSION_API_BASE_URL = (
            "https://rdv-insertion.fake/api/plateforme_inclusion/"
        )
        settings.RDV_INSERTION_PLATEFORME_INCLUSION_API_TOKEN = "S3cr3t!"

    @pytest.fixture
    def job_seeker(self):
        return JobSeekerFactory(
            for_snapshot=True, jobseeker_profile__nir=RDV_INSERTION_USER_SEARCH_BODY["user"]["nir"]
        )

    @pytest.fixture
    def prescriber(self, job_seeker):
        """An authorized prescriber who recently applied for the job seeker."""
        membership = PrescriberMembershipFactory(
            user__for_snapshot=True, organization__for_snapshot=True, organization__authorized=True
        )
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional=membership.user,
            prescriber_organization=membership.organization,
            last_action_kind=ActionKind.APPLY,
        )
        return membership.user

    @freeze_time("2026-10-01")
    def test_appointments(self, client, snapshot, respx_mock, job_seeker, prescriber):
        respx_mock.post(self.RDVI_SEARCH_URL).respond(200, json=RDV_INSERTION_USER_SEARCH_BODY)
        ParticipationFactory(for_snapshot=True, job_seeker=job_seeker)
        client.force_login(prescriber)

        response = client.get(self.get_appointments_url(job_seeker))
        assert pretty_indented(parse_response_to_soup(response, selector="#main")) == snapshot

    def test_appointment_without_lieu(self, client, respx_mock, job_seeker, prescriber):
        body = copy.deepcopy(RDV_INSERTION_USER_SEARCH_BODY)
        rdv = body["user"]["follow_ups"][0]["participations"][0]["rdv"]
        rdv["lieu"] = None
        rdv["address"] = "1 place de la Mairie 26000 Valence"
        respx_mock.post(self.RDVI_SEARCH_URL).respond(200, json=body)
        client.force_login(prescriber)

        response = client.get(
            reverse(
                "job_seekers_views:appointment_details",
                kwargs={"public_id": job_seeker.public_id, "rdv_insertion_id": rdv["id"]},
            )
        )
        assertContains(response, '<span class="d-block">1 place de la Mairie 26000 Valence</span>', html=True)
        assertNotContains(response, "Maison départementale de Valence")

    def test_agent_is_current_user(self, client, respx_mock, job_seeker, prescriber):
        body = copy.deepcopy(RDV_INSERTION_USER_SEARCH_BODY)
        body["user"]["follow_ups"][0]["participations"][0]["rdv"]["agents"][0]["email"] = prescriber.email
        respx_mock.post(self.RDVI_SEARCH_URL).respond(200, json=body)
        client.force_login(prescriber)

        response = client.get(self.get_appointments_url(job_seeker))
        assertContains(response, "C’est vous")

    @freeze_time("2026-10-01")
    def test_appointment_details(self, client, snapshot, respx_mock, job_seeker, prescriber):
        respx_mock.post(self.RDVI_SEARCH_URL).respond(200, json=RDV_INSERTION_USER_SEARCH_BODY)
        client.force_login(prescriber)

        response = client.get(
            reverse(
                "job_seekers_views:appointment_details",
                kwargs={"public_id": job_seeker.public_id, "rdv_insertion_id": 1},
            )
        )
        assert pretty_indented(parse_response_to_soup(response, selector="#main")) == snapshot

    def test_stored_appointment_details(self, client, respx_mock, job_seeker):
        membership = CompanyMembershipFactory()
        participation = ParticipationFactory(job_seeker=job_seeker, appointment__company=membership.company)
        client.force_login(membership.user)

        response = client.get(
            reverse(
                "job_seekers_views:appointment_details",
                kwargs={
                    "public_id": job_seeker.public_id,
                    "rdv_insertion_id": participation.appointment.rdv_insertion_id,
                },
            )
        )
        assertContains(response, "Suite à une candidature")
        # Not stored by the invitation experiment
        assertContains(
            response, '<li><small>Modalité</small><i class="text-disabled">Non renseignée</i></li>', html=True
        )
        assertContains(
            response, '<li><small>Pris par</small><i class="text-disabled">Non renseigné</i></li>', html=True
        )
        assertContains(
            response,
            f"""
            <div>
                <span>{membership.company.display_name}</span>
                <i class="d-block text-disabled h3 fw-normal">Non renseigné</i>
            </div>
            """,
            html=True,
        )

    def test_appointment_details_not_visible(self, client, respx_mock, job_seeker):
        # Organized by another company
        participation = ParticipationFactory(job_seeker=job_seeker)
        client.force_login(CompanyMembershipFactory().user)

        response = client.get(
            reverse(
                "job_seekers_views:appointment_details",
                kwargs={
                    "public_id": job_seeker.public_id,
                    "rdv_insertion_id": participation.appointment.rdv_insertion_id,
                },
            )
        )
        assert response.status_code == 404

    @pytest.mark.parametrize("motif_category_type", [MotifCategoryType.SIAE, MotifCategoryType.AUTRE])
    def test_only_rsa_appointments_from_api(self, client, respx_mock, job_seeker, prescriber, motif_category_type):
        body = copy.deepcopy(RDV_INSERTION_USER_SEARCH_BODY)
        body["user"]["follow_ups"][0]["motif_category"]["motif_category_type"] = motif_category_type
        respx_mock.post(self.RDVI_SEARCH_URL).respond(200, json=body)
        client.force_login(prescriber)

        response = client.get(self.get_appointments_url(job_seeker))
        assertContains(response, "Aucun rendez-vous à afficher.")

    def test_unexpected_appointment_data(self, client, respx_mock, job_seeker, prescriber, caplog):
        body = copy.deepcopy(RDV_INSERTION_USER_SEARCH_BODY)
        body["user"]["follow_ups"][0]["participations"][0]["rdv"]["motif"]["location_type"] = "teleportation"
        respx_mock.post(self.RDVI_SEARCH_URL).respond(200, json=body)
        client.force_login(prescriber)

        response = client.get(self.get_details_url(job_seeker))
        assert response.status_code == 200
        assert "Unexpected rdv-insertion data" in caplog.messages

    def test_tab_only_shown_with_appointments(self, client, respx_mock, job_seeker, prescriber):
        respx_mock.post(self.RDVI_SEARCH_URL).respond(404, json={"errors": ["Aucun usager ne correspond à ce NIR"]})
        client.force_login(prescriber)
        details_url = self.get_details_url(job_seeker)
        appointments_url = self.get_appointments_url(job_seeker)

        assertNotContains(client.get(details_url), appointments_url)
        assertContains(client.get(appointments_url), "Aucun rendez-vous à afficher.")

        ParticipationFactory(job_seeker=job_seeker)
        assertContains(client.get(details_url), appointments_url)

    def test_employer_only_sees_its_company_appointments(self, client, respx_mock, job_seeker):
        # No route: rdv-insertion must not be called for employers
        membership = CompanyMembershipFactory()
        ParticipationFactory(
            job_seeker=job_seeker, appointment__company=membership.company, appointment__reason="Entretien chez nous"
        )
        ParticipationFactory(job_seeker=job_seeker, appointment__reason="Entretien ailleurs")
        client.force_login(membership.user)

        response = client.get(self.get_appointments_url(job_seeker))
        assertContains(response, "Entretien chez nous")
        assertNotContains(response, "Entretien ailleurs")

    @pytest.mark.parametrize("authorized", [True, False])
    def test_prescriber_without_recent_link(self, client, respx_mock, job_seeker, authorized):
        # No route: rdv-insertion must not be called for someone who can't see the appointments
        ParticipationFactory(job_seeker=job_seeker)
        client.force_login(PrescriberFactory(membership__organization__authorized=authorized))
        details_url = self.get_details_url(job_seeker)
        appointments_url = self.get_appointments_url(job_seeker)

        assertNotContains(client.get(details_url), appointments_url)
        assertContains(client.get(appointments_url), "Aucun rendez-vous à afficher.")

    @freeze_time("2026-11-30")
    def test_tab(self, client, snapshot):
        now = timezone.now()
        job_seeker = JobSeekerFactory(for_snapshot=True)
        user = PrescriberFactory(
            membership__organization__for_snapshot=True, membership__organization__authorized=True, for_snapshot=True
        )
        prescriber_organization = user.prescriberorganization_set.get()
        assignment_1 = JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional=user,
            prescriber_organization=prescriber_organization,
            created_at=now - relativedelta(months=6),
            last_action_at=now - relativedelta(days=7),
            last_action_kind=ActionKind.APPLY,
        )
        assignment_2 = JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional__first_name="Jilanion",
            professional__last_name="Qoui",
            created_at=now - relativedelta(months=8),
            last_action_at=now - relativedelta(days=30),
            last_action_kind=ActionKind.APPLY,
        )
        assignment_3 = JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional__first_name="Eugegène",
            professional__last_name="Frindu",
            created_at=now - relativedelta(months=10),
            ended_at=now - relativedelta(months=1),
            end_reason=AssignmentEndReason.MANUAL,
            last_action_at=now - relativedelta(days=7),
            last_action_kind=ActionKind.APPLY,
        )
        ParticipationFactory(for_snapshot=True, job_seeker=job_seeker)

        client.force_login(user)
        with assertSnapshotQueries(snapshot(name="SQL queries")):
            response = client.get(self.get_new_details_url(job_seeker, tab="assignments"))
        assert (
            pretty_indented(
                parse_response_to_soup(
                    response,
                    selector="#assignments-tab",
                    replace_in_attr=itertools.chain(
                        *(
                            [
                                (
                                    "href",
                                    f"/job-seekers/display/{assignment.pk}",
                                    "/job-seekers/display/[JobSeekerAssignment PK]",
                                ),
                                (
                                    "hx-post",
                                    f"/job-seekers/display/{assignment.pk}",
                                    "/job-seekers/display/[JobSeekerAssignment PK]",
                                ),
                                (
                                    "id",
                                    str(assignment.pk),
                                    "[JobSeekerAssignment PK]",
                                ),
                                (
                                    "action",
                                    f"/job-seekers/{job_seeker.public_id}/assignments/{assignment.pk}/archive",
                                    (
                                        f"/job-seekers/{job_seeker.public_id}"
                                        "/assignments/[JobSeekerAssignment PK]/archive"
                                    ),
                                ),
                                (
                                    "id",
                                    f"archive-assignment-{assignment.pk}-modal",
                                    "archive-assignment-[JobSeekerAssignment PK]-modal",
                                ),
                                (
                                    "data-bs-target",
                                    f"archive-assignment-{assignment.pk}-modal",
                                    "archive-assignment-[JobSeekerAssignment PK]-modal",
                                ),
                                (
                                    "id",
                                    f"archive-assignment-{assignment.pk}-modal-title",
                                    "archive-assignment-[JobSeekerAssignment PK]-modal-title",
                                ),
                                (
                                    "aria-labelledby",
                                    f"archive-assignment-{assignment.pk}-modal-title",
                                    "archive-assignment-[JobSeekerAssignment PK]-modal-title",
                                ),
                                (
                                    "href",
                                    f"/job-seekers/{job_seeker.public_id}/assignments/{assignment.pk}/edit",
                                    (f"/job-seekers/{job_seeker.public_id}/assignments/[JobSeekerAssignment PK]/edit"),
                                ),
                            ]
                            for assignment in [assignment_1, assignment_2, assignment_3]
                        ),
                    ),
                )
            )
            == snapshot
        )


class TestInformationsTab(BaseTestDetails):
    @pytest.mark.parametrize("is_in_qpv,assertion", [(True, assertContains), (False, assertNotContains)])
    def test_address_qpv(self, client, is_in_qpv, assertion):
        create_qpv("QP075019")
        job_seeker = JobSeekerFactory(
            for_snapshot=True,
            geocoding_score=1,
            coords=coords_to_geometry("48.85592", "2.41299") if is_in_qpv else Point(0, 0),
        )
        qpv_markup = '<span class="badge badge-sm rounded-pill bg-success text-white">QPV</span>'
        url = self.get_details_url(job_seeker)

        authorized_prescriber = PrescriberMembershipFactory(organization__authorized=True).user
        client.force_login(authorized_prescriber)
        response = client.get(url)
        assertion(response, qpv_markup, html=True)

    def test_tab(self, client, snapshot):
        job_seeker = JobSeekerFactory(for_snapshot=True)
        user = PrescriberFactory(
            membership__organization__for_snapshot=True, membership__organization__authorized=True, for_snapshot=True
        )

        client.force_login(user)
        response = client.get(self.get_new_details_url(job_seeker, tab="informations"))
        assert pretty_indented(parse_response_to_soup(response, selector="#informations-tab")) == snapshot


class TestNavBar:
    @pytest.fixture
    def job_seeker(self):
        return JobSeekerFactory(for_snapshot=True)

    def get_details_url(self, job_seeker):
        return reverse("job_seekers_views:new_details", kwargs={"public_id": job_seeker.public_id})

    @freeze_time("2026-11-30")
    def test_job_tab_title_contract(self, client, snapshot, job_seeker, subtests):
        specs = {
            "siae_with_ongoing_contract": ContractFactory(
                job_seeker=job_seeker, start_date="2026-01-01", end_date="2026-12-31", company__with_membership=True
            ).company,
            "siae_with_finished_contract": ContractFactory(
                job_seeker=job_seeker, start_date="2026-01-01", end_date="2026-11-01", company__with_membership=True
            ).company,
            "siae_without_contract": CompanyFactory(subject_to_iae_rules=True, with_membership=True),
            "geiq_or_opcs": CompanyFactory(not_subject_to_iae_rules=True, with_membership=True),
            "authorized_prescriber_org": PrescriberOrganizationFactory(authorized=True, with_membership=True),
            "prescriber_org": PrescriberOrganizationFactory(with_membership=True),
        }

        for organization_kind, organization in specs.items():
            with subtests.test(organization_kind):
                user = organization.members.get()
                client.force_login(user)
                response = client.get(self.get_details_url(job_seeker))
                assert pretty_indented(parse_response_to_soup(response, selector="#job-tab-title")) == snapshot(
                    name=organization_kind
                )

    @freeze_time("2026-11-30")
    @pytest.mark.parametrize("approval_exists", [True, False])
    @pytest.mark.parametrize("hiring_in_future", [True, False])
    def test_job_tab_title_no_contract_with_hiring_planned(
        self, client, snapshot, job_seeker, approval_exists, hiring_in_future
    ):
        if approval_exists:
            ApprovalFactory(user=job_seeker, start_at="2026-01-01", end_at="2027-12-31")
        else:
            IAEEligibilityDiagnosisFactory(from_prescriber=True, job_seeker=job_seeker)
        job_application = JobApplicationFactory(
            sent_by_prescriber=True, job_seeker=job_seeker, to_company__subject_to_iae_rules=True
        )
        if hiring_in_future:
            job_application.hiring_start_at = datetime.date(2026, 12, 1)
        else:
            job_application.hiring_start_at = datetime.date(2026, 11, 29)
        job_application.accept(user=EmployerFactory(membership__company=job_application.to_company))
        user = PrescriberFactory(membership__organization__authorized=True)

        client.force_login(user)
        response = client.get(self.get_details_url(job_seeker))
        assert pretty_indented(parse_response_to_soup(response, selector="#job-tab-title")) == snapshot

    @freeze_time("2026-11-30")
    @pytest.mark.parametrize(
        "approval_factory",
        [
            partial(ApprovalFactory, start_at="2025-01-01", end_at="2026-12-31"),
            partial(ApprovalFactory, start_at="2024-10-31", end_at="2026-11-01"),
            None,
        ],
        ids=["ongoing approval", "expired approval", "no approval"],
    )
    def test_job_tab_title_approval(self, client, snapshot, job_seeker, approval_factory):
        if approval_factory:
            approval_factory(user=job_seeker)
        user = PrescriberFactory()

        client.force_login(user)
        response = client.get(self.get_details_url(job_seeker))
        assert pretty_indented(parse_response_to_soup(response, selector="#job-tab-title")) == snapshot

    @freeze_time("2026-11-30")
    @pytest.mark.parametrize(
        "eligibility_diagnosis_factory",
        [
            partial(IAEEligibilityDiagnosisFactory, from_prescriber=True),
            partial(IAEEligibilityDiagnosisFactory, from_prescriber=True, expired=True),
            None,
        ],
        ids=["valid iae eligibility diagnosis", "expired iae eligibility diagnosis", "no iae eligibility diagnosis"],
    )
    def test_diagnosis_tab_title_eligibility(self, client, snapshot, job_seeker, eligibility_diagnosis_factory):
        if eligibility_diagnosis_factory:
            eligibility_diagnosis_factory(job_seeker=job_seeker)
        user = PrescriberFactory()

        client.force_login(user)
        response = client.get(self.get_details_url(job_seeker))
        assert pretty_indented(parse_response_to_soup(response, selector="#diagnosis-tab-title")) == snapshot

    @freeze_time("2026-11-30")
    @pytest.mark.parametrize(
        "contract_factory,assert_function",
        [
            (partial(ContractFactory, end_date=datetime.date(2025, 1, 1)), assertNotContains),
            (partial(ContractFactory, end_date=datetime.date(2026, 11, 1)), assertContains),
            (partial(ContractFactory, end_date=datetime.date(2026, 12, 11)), assertContains),
        ],
        ids=["old contract", "contract recently ended", "contract ending soon"],
    )
    def test_diagnosis_tab_title_show_pro_support_report_filled(self, client, contract_factory, assert_function):
        job_seeker = ApprovalFactory(start_at=datetime.date(2026, 1, 1)).user
        contract = contract_factory(job_seeker=job_seeker)
        user = PrescriberFactory(membership__organization__authorized=True)
        # User needs to be an advisor to view the report
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker, professional=user, prescriber_organization=user.prescriberorganization_set.get()
        )
        filled_report_str = "Bilan d’accompagnement complété le 30/11/2026"

        client.force_login(user)
        response = client.get(self.get_details_url(job_seeker))
        assertNotContains(response, filled_report_str)

        ProSupportReportFactory(contract=contract)

        response = client.get(self.get_details_url(job_seeker))
        assert_function(response, filled_report_str)

    @freeze_time("2026-11-30")
    def test_assignments_tab_title(self, client, snapshot, job_seeker):
        # Active assignments
        JobSeekerAssignmentFactory(job_seeker=job_seeker)
        JobSeekerAssignmentFactory(job_seeker=job_seeker)
        # Inactive assignment (should not be counted)
        JobSeekerAssignmentFactory(job_seeker=job_seeker, ended=True)
        user = PrescriberFactory()

        client.force_login(user)
        response = client.get(self.get_details_url(job_seeker))
        assert pretty_indented(parse_response_to_soup(response, selector="#assignments-tab-title")) == snapshot

    @freeze_time("2026-11-30")
    @pytest.mark.parametrize(
        "user_factory",
        [PrescriberFactory, partial(PrescriberFactory, membership__organization__authorized=True), EmployerFactory],
        ids=["prescriber", "authorized prescriber", "employer"],
    )
    @pytest.mark.parametrize("with_phone", [True, False])
    def test_informations_tab_title(self, client, snapshot, user_factory, with_phone):
        job_seeker = JobSeekerFactory(email="test@inclusion.gouv.fr", phone="0600000006" if with_phone else "")
        user = user_factory()

        client.force_login(user)
        response = client.get(self.get_details_url(job_seeker))
        assert pretty_indented(parse_response_to_soup(response, selector="#informations-tab-title")) == snapshot


class TestLastAdvisor:
    def test_display_last_advisor(self, client):
        job_application = JobApplicationFactory(
            sent_by_prescriber=True, sender__first_name="Paula", sender__last_name="Prescriber"
        )
        prescriber = job_application.sender
        job_seeker = job_application.job_seeker
        assignment = JobSeekerAssignmentFactory(
            job_seeker=job_seeker, professional__first_name="Adam", professional__last_name="Advisor"
        )
        advisor = assignment.advisor
        url = reverse("apply:details_for_prescriber", kwargs={"job_application_id": job_application.pk})

        client.force_login(prescriber)

        response = client.get(url)
        assertContains(response, advisor.get_full_name())
        assertContains(response, prescriber.get_full_name(), count=3)

        prescriber_assignment = JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional=prescriber,
            last_action_at=assignment.last_action_at - datetime.timedelta(days=7),
        )

        response = client.get(url)
        assertContains(response, advisor.get_full_name())
        assertContains(response, prescriber.get_full_name(), count=3)

        prescriber_assignment.last_action_at = timezone.now()
        prescriber_assignment.save()

        response = client.get(url)
        assertNotContains(response, advisor.get_full_name())
        assertContains(response, prescriber.get_full_name(), count=4)

    @freeze_time("2026-06-30")
    def test_display_advisor_contact_info(self, client, snapshot):
        prescriber_organization = PrescriberOrganizationFactory(for_snapshot=True)
        prescriber = PrescriberMembershipFactory(
            user__public_id="788bc466-3747-4cdb-aafc-80c888d6b69d",
            user__first_name="Pierre",
            user__last_name="Dubois",
            user__email="pierre.dubois@test.local",
            user__phone="0606060606",
            organization=prescriber_organization,
        ).user
        job_application = JobApplicationFactory(
            sent_by_prescriber=True, sender=prescriber, sender_prescriber_organization=prescriber_organization
        )
        job_seeker = job_application.job_seeker
        assignment = JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional__public_id="77f56f7f-8c45-469a-88c4-5748d497329d",
            professional__first_name="Marie",
            professional__last_name="Laforêt",
            professional__email="marie.laforet@test.local",
            professional__phone="0707070707",
            created_at=timezone.now() - datetime.timedelta(days=7),
            last_action_at=timezone.now() - datetime.timedelta(days=7),
        )
        url = reverse("apply:details_for_prescriber", kwargs={"job_application_id": job_application.pk})
        client.force_login(prescriber)

        display_phone_url = reverse("job_seekers_views:display_advisor_contact_info", args=(assignment.pk, "phone"))
        display_email_url = reverse("job_seekers_views:display_advisor_contact_info", args=(assignment.pk, "email"))

        response = client.get(url)
        assertContains(response, display_phone_url)
        assertContains(response, display_email_url)

        simulated_page = parse_response_to_soup(
            response,
            selector=f"#last-advisor-{job_seeker.public_id}",
            replace_in_attr=[
                ("id", str(job_seeker.public_id), "[JobSeeker PublicID]"),
                ("href", str(job_seeker.public_id), "[JobSeeker PublicID]"),
                ("href", str(job_application.pk), "[JobApplication PK]"),
            ],
        )

        response = client.post(display_phone_url)
        assertContains(response, assignment.professional.phone)
        update_page_with_htmx(simulated_page, f"#phone-{assignment.pk}", response)

        response = client.post(display_email_url)
        assertContains(response, assignment.professional.email)
        update_page_with_htmx(simulated_page, f"#email-{assignment.pk}", response)

        assert pretty_indented(simulated_page) == snapshot

    def test_display_advisor_contact_info_with_button(self, client, snapshot):
        prescriber_organization = PrescriberOrganizationFactory(for_snapshot=True)
        prescriber = PrescriberMembershipFactory(
            user__public_id="788bc466-3747-4cdb-aafc-80c888d6b69d",
            user__first_name="Pierre",
            user__last_name="Dubois",
            user__email="pierre.dubois@test.local",
            user__phone="0606060606",
            organization=prescriber_organization,
        ).user
        job_application = JobApplicationFactory(
            sent_by_prescriber=True, sender=prescriber, sender_prescriber_organization=prescriber_organization
        )
        job_seeker = job_application.job_seeker
        assignment = JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional__public_id="77f56f7f-8c45-469a-88c4-5748d497329d",
            professional__first_name="Marie",
            professional__last_name="Laforêt",
            professional__email="marie.laforet@test.local",
            professional__phone="0707070707",
            created_at=timezone.now() - datetime.timedelta(days=7),
            last_action_at=timezone.now() - datetime.timedelta(days=7),
        )

        client.force_login(prescriber)
        display_phone_url = reverse("job_seekers_views:display_advisor_contact_info", args=(assignment.pk, "phone"))
        response = client.post(add_url_params(display_phone_url, {"with_button": True}))
        assert pretty_indented(parse_response_to_soup(response)) == snapshot

    @freeze_time("2026-06-30")
    def test_display_advisor_organization_contact_info(self, client, snapshot):
        job_application = JobApplicationFactory(sent_by_prescriber=True)
        prescriber = job_application.sender
        job_seeker = job_application.job_seeker
        assignment = JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional__public_id="77f56f7f-8c45-469a-88c4-5748d497329d",
            professional__first_name="Marie",
            professional__last_name="Laforêt",
            professional__email="marie.laforet@test.local",
            professional__phone="0707070707",
            professional__is_active=False,
            company=CompanyFactory(for_snapshot=True),
            created_at=timezone.now() - datetime.timedelta(days=7),
            last_action_at=timezone.now() - datetime.timedelta(days=7),
        )
        url = reverse("apply:details_for_prescriber", kwargs={"job_application_id": job_application.pk})
        client.force_login(prescriber)

        display_phone_url = reverse(
            "job_seekers_views:display_advisor_contact_info", args=(assignment.pk, "org_phone")
        )
        display_email_url = reverse(
            "job_seekers_views:display_advisor_contact_info", args=(assignment.pk, "org_email")
        )

        response = client.get(url)
        assertContains(response, display_phone_url)
        assertContains(response, display_email_url)

        simulated_page = parse_response_to_soup(
            response,
            selector=f"#last-advisor-{job_seeker.public_id}",
            replace_in_attr=[
                ("id", str(job_seeker.public_id), "[JobSeeker PublicID]"),
                ("href", str(job_seeker.public_id), "[JobSeeker PublicID]"),
                ("href", str(job_application.pk), "[JobApplication PK]"),
            ],
        )

        response = client.post(display_phone_url)
        assertContains(response, assignment.company.phone)
        update_page_with_htmx(simulated_page, f"#org_phone-{assignment.pk}", response)

        response = client.post(display_email_url)
        assertContains(response, assignment.company.email)
        update_page_with_htmx(simulated_page, f"#org_email-{assignment.pk}", response)

        assert pretty_indented(simulated_page) == snapshot

    @freeze_time("2026-06-30")
    def test_display_advisor_contact_info_as_job_seeker(self, client, snapshot):
        job_application = JobApplicationFactory(for_snapshot=True, sent_by_prescriber=True)
        job_seeker = job_application.job_seeker
        assignment = JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional__public_id="77f56f7f-8c45-469a-88c4-5748d497329d",
            professional__first_name="Marie",
            professional__last_name="Laforêt",
            professional__email="marie.laforet@test.local",
            professional__phone="0707070707",
        )
        url = reverse("apply:details_for_jobseeker", kwargs={"job_application_id": job_application.id})
        display_phone_url = reverse("job_seekers_views:display_advisor_contact_info", args=(assignment.pk, "phone"))
        display_email_url = reverse("job_seekers_views:display_advisor_contact_info", args=(assignment.pk, "email"))

        client.force_login(job_seeker)
        response = client.get(url)

        assertContains(response, display_phone_url)
        assertContains(response, display_email_url)

        simulated_page = parse_response_to_soup(response, selector=f"#last-advisor-{job_seeker.public_id}")

        response = client.post(display_phone_url)
        assertContains(response, assignment.professional.phone)
        update_page_with_htmx(simulated_page, f"#phone-{assignment.pk}", response)

        response = client.post(display_email_url)
        assertContains(response, assignment.professional.email)
        update_page_with_htmx(simulated_page, f"#email-{assignment.pk}", response)

        assert pretty_indented(simulated_page) == snapshot

    @pytest.mark.parametrize("mode", ["email", "phone", "org_email", "org_phone"])
    def test_display_advisor_contact_job_seeker_is_restricted(self, client, mode):
        job_seeker = JobSeekerFactory()
        another_assignment = JobSeekerAssignmentFactory()

        client.force_login(job_seeker)
        url = reverse(
            "job_seekers_views:display_advisor_contact_info",
            args=(another_assignment.pk, mode),
        )
        response = client.post(url)
        assert response.status_code == 404

    @pytest.mark.parametrize("display_mode", JobSeekerAssignmentDisplayMode)
    @freeze_time("2026-08-08")
    def test_last_assignment_display(self, snapshot, display_mode):
        assignment = JobSeekerAssignmentFactory(
            job_seeker__for_snapshot=True,
            display_mode=display_mode,
            professional__for_snapshot=True,
            last_action_kind=ActionKind.APPLY,
        )
        request = get_request(PrescriberFactory())

        template = load_template("job_seekers_views/includes/last_advisor.html")
        rendered = template.render(
            Context(
                {
                    "job_seeker": assignment.job_seeker,
                    "last_user_assignment": assignment,
                    "request": request,
                    "csrf_token": "CSRF_TOKEN",
                }
            )
        )
        rendered = rendered.replace(
            f"/job-seekers/display/{assignment.pk}",
            "/job-seekers/display/[JobSeekerAssignment PK]",
        )
        rendered = rendered.replace(
            f"email-{assignment.pk}",
            "email-[JobSeekerAssignment PK]",
        )
        rendered = rendered.replace(
            f"phone-{assignment.pk}",
            "phone-[JobSeekerAssignment PK]",
        )
        if assignment.organization:
            rendered = rendered.replace(
                assignment.organization.display_name,
                "[Org display name]",
            )
        assert pretty_indented(rendered) == snapshot

    def test_oneself_assignment_display(self, client):
        job_application = JobApplicationFactory(sent_by_prescriber=True)
        job_seeker = job_application.job_seeker
        prescriber_and_advisor = job_application.sender
        job_application2 = JobApplicationFactory(sent_by_prescriber=True, job_seeker=job_seeker)
        prescriber = job_application2.sender
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional=prescriber_and_advisor,
            display_mode=JobSeekerAssignmentDisplayMode.ACTIVE_WITH_ORG_AND_MEMBERSHIP,
        )
        badge = '<span class="badge badge-xs rounded-pill bg-info-light text-info">c’est vous</span>'
        url = reverse("apply:details_for_prescriber", kwargs={"job_application_id": job_application.pk})

        client.force_login(prescriber_and_advisor)
        response = client.get(url)
        assertContains(response, badge, html=True)

        url = reverse("apply:details_for_prescriber", kwargs={"job_application_id": job_application2.pk})

        client.force_login(prescriber)
        response = client.get(url)
        assertNotContains(response, badge, html=True)

    def test_assignment_duration(self):
        assignment = JobSeekerAssignmentFactory(
            job_seeker__for_snapshot=True,
            professional__for_snapshot=True,
            last_action_kind=ActionKind.APPLY,
            created_at=datetime.datetime(2025, 12, 1, 11, tzinfo=datetime.UTC),
        )
        ongoing_str = "Depuis le 01/12/2025"
        ended_str = "Du 01/12/2025 au 02/03/2026"

        request = get_request(PrescriberFactory())
        template = load_template("job_seekers_views/includes/last_advisor.html")
        rendered = template.render(
            Context(
                {
                    "job_seeker": assignment.job_seeker,
                    "last_user_assignment": assignment,
                    "request": request,
                    "csrf_token": "CSRF_TOKEN",
                }
            )
        )
        assert ongoing_str in rendered
        assert ended_str not in rendered

        assignment.ended_at = datetime.datetime(2026, 3, 2, 11, tzinfo=datetime.UTC)
        assignment.end_reason = "MANUAL"
        assignment.save()
        del assignment.job_seeker.last_assignment  # Cleat cached property
        rendered = template.render(
            Context(
                {
                    "job_seeker": assignment.job_seeker,
                    "last_user_assignment": assignment,
                    "request": request,
                    "csrf_token": "CSRF_TOKEN",
                }
            )
        )
        assert ongoing_str not in rendered
        assert ended_str in rendered

    def test_buttons_displayed(self, client):
        assignment = JobSeekerAssignmentFactory()
        job_seeker = assignment.job_seeker
        job_application = JobApplicationFactory(sent_by_prescriber=True, job_seeker=job_seeker)
        user = job_application.sender
        organization = user.prescriberorganization_set.get()
        url = reverse("apply:details_for_prescriber", kwargs={"job_application_id": job_application.pk})
        archive_assignment_btn = f"""
            <button type="button" class="btn btn-ico btn-outline-primary w-100 mt-3"
                  data-bs-toggle="modal" data-bs-target="#archive-assignment-{assignment.pk}-modal">
                <i class="ri-stop-circle-line ri-lg" aria-hidden="true"></i>
                <span>Terminer mon accompagnement</span>
            </button>
        """
        create_assignment_url = (
            reverse("job_seekers_views:create_assignment", kwargs={"public_id": job_seeker.public_id})
            + f"?back_url={url}"
        )
        create_assignment_btn = f"""
            <a href="{create_assignment_url}" class="btn-link" data-matomo-event="true"
                  data-matomo-category="accompagnateur" data-matomo-action="clic"
                  data-matomo-option="ajouter-accompagnement">
                Ajoutez votre intervention
            </a>
        """
        no_previous_assignment_text = "Vous intervenez sur le parcours de cet usager ?"
        previous_assignment_text = "Vous intervenez de nouveau sur le parcours de cet usager ?"
        edit_assignment_url = (
            reverse(
                "job_seekers_views:edit_assignment",
                kwargs={"public_id": job_seeker.public_id, "assignment_pk": assignment.pk},
            )
            + f"?back_url={url}"
        )
        edit_assignment_btn = f"""
            <a class="btn btn-ico btn-outline-primary w-100 mt-3" href={edit_assignment_url}
                  data-matomo-event="true" data-matomo-category="accompagnateur"
                  data-matomo-action="clic" data-matomo-option="modifier-accompagnement">
                <i class="ri-pencil-line ri-lg" aria-hidden="true"></i>
                <span>Modifier mon accompagnement</span>
            </a>
        """

        client.force_login(user)

        # Last advisor exists but is not the user
        response = client.get(url)
        assertNotContains(response, archive_assignment_btn, html=True)
        assertContains(response, create_assignment_btn, html=True)
        assertContains(response, no_previous_assignment_text)
        assertNotContains(response, edit_assignment_btn, html=True)

        # User is last advisor with no organization
        assignment.professional = user
        assignment.save()
        response = client.get(url)
        assertContains(response, archive_assignment_btn, html=True)
        assertContains(response, create_assignment_btn, html=True)
        assertContains(response, no_previous_assignment_text)
        assertContains(response, edit_assignment_btn, html=True)

        # User is last advisor with different organization
        assignment.prescriber_organization = PrescriberOrganizationFactory()
        assignment.save()
        response = client.get(url)
        assertNotContains(response, archive_assignment_btn, html=True)
        assertContains(response, create_assignment_btn, html=True)
        assertContains(response, no_previous_assignment_text)
        assertNotContains(response, edit_assignment_btn, html=True)

        # User is last advisor with same organization
        assignment.prescriber_organization = organization
        assignment.save()
        response = client.get(url)
        assertContains(response, archive_assignment_btn, html=True)
        assertNotContains(response, create_assignment_btn, html=True)
        assertContains(response, edit_assignment_btn, html=True)

        # User is last advisor but assignment has ended
        assignment.ended_at = timezone.now()
        assignment.end_reason = AssignmentEndReason.AUTOMATIC
        assignment.save()
        response = client.get(url)
        assertNotContains(response, archive_assignment_btn, html=True)
        assertContains(response, create_assignment_btn, html=True)
        assertContains(response, previous_assignment_text)
        assertNotContains(response, edit_assignment_btn, html=True)

        # No assignment
        assignment.delete()
        response = client.get(url)
        assertNotContains(response, archive_assignment_btn, html=True)
        assertContains(response, create_assignment_btn, html=True)
        assertContains(response, no_previous_assignment_text)
        assertNotContains(response, edit_assignment_btn, html=True)


class TestCanViewExternalAction(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.job_seeker = JobSeekerFactory()
        cls.authorized_prescriber = PrescriberFactory(
            membership__organization__authorized=True,
        )

    def test_only_authorized_prescriber_can_view_external_actions(self):
        request = get_request(ProfessionalFactory())
        assert not can_view_external_actions(self.job_seeker, request)

    def test_authorized_prescriber_can_view_external_actions_if_approval_exists(self):
        org = self.authorized_prescriber.prescribermembership_set.get().organization
        request = get_request(self.authorized_prescriber)

        # No approval => not authorized
        assert not can_view_external_actions(self.job_seeker, request)

        # Approval by another organization => not authorized
        approval = ApprovalFactory(user=self.job_seeker)
        assert not can_view_external_actions(self.job_seeker, request)

        # Approval by the prescriber organization => authorized
        approval.eligibility_diagnosis.author_prescriber_organization = org
        approval.eligibility_diagnosis.save()
        assert can_view_external_actions(self.job_seeker, request)

    def test_authorized_prescriber_can_view_external_actions_if_recently_assigned(self):
        org = self.authorized_prescriber.prescribermembership_set.get().organization
        request = get_request(self.authorized_prescriber)

        # No application => not authorized
        assert not can_view_external_actions(self.job_seeker, request)

        # Only application is by another organization => not authorized
        _another_org_application = JobApplicationFactory(
            job_seeker=self.job_seeker,
            sent_by_authorized_prescriber=True,
            with_job_seeker_assignment=True,
        )
        assert not can_view_external_actions(self.job_seeker, request)

        # Own application, but too old => not authorized
        _too_old_application = JobApplicationFactory(
            job_seeker=self.job_seeker,
            sent_by_authorized_prescriber=True,
            sender_prescriber_organization=org,
            created_at=timezone.localtime() - datetime.timedelta(days=500),
            with_job_seeker_assignment=True,
        )
        assert not can_view_external_actions(self.job_seeker, request)

        # Own application is recent enough => authorized
        recent_application = JobApplicationFactory(
            job_seeker=self.job_seeker,
            sent_by_authorized_prescriber=True,
            sender_prescriber_organization=org,
            created_at=timezone.localtime() - datetime.timedelta(days=1),
        )
        assignment = JobSeekerAssignment.objects.filter(
            prescriber_organization=org,
        ).get()
        assignment.last_action_at = recent_application.created_at
        assignment.save()
        assert can_view_external_actions(self.job_seeker, request)

    def test_authorized_prescriber_can_view_external_actions_if_recently_prolonged(self):
        approval = ApprovalFactory(user=self.job_seeker)
        org = self.authorized_prescriber.prescribermembership_set.get().organization
        request = get_request(self.authorized_prescriber)

        # No prolongation => not authorized
        assert not can_view_external_actions(self.job_seeker, request)

        # Prolongation by another organization => not authorized
        p = ProlongationRequestFactory(approval=approval)
        assert not can_view_external_actions(self.job_seeker, request)
        p.delete()  # prolongation model has non-overlapping constraints

        # Prolongation by the same org, but too old => not authorized
        p = ProlongationRequestFactory(
            approval=approval,
            prescriber_organization=org,
            created_at=timezone.localtime() - datetime.timedelta(days=500),
        )
        assert not can_view_external_actions(self.job_seeker, request)
        p.delete()  # prolongation model has non-overlapping constraints

        # Recent prolongation by the same or => authorized
        ProlongationRequestFactory(
            status=ProlongationRequestStatus.GRANTED,
            approval=approval,
            prescriber_organization=org,
            created_at=timezone.localtime() - datetime.timedelta(days=1),
        )
        assert can_view_external_actions(self.job_seeker, request)
