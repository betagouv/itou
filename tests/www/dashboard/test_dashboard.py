import random
from datetime import date, timedelta
from functools import partial

import pytest
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from itoutils.django.testing import assertSnapshotQueries
from pytest_django.asserts import assertContains, assertNotContains, assertRedirects

from itou.approvals.models import Approval
from itou.companies.enums import CompanyKind
from itou.eligibility.enums import CERTIFIABLE_ADMINISTRATIVE_CRITERIA_KINDS, AdministrativeCriteriaKind
from itou.eligibility.models.geiq import GEIQAdministrativeCriteria, GEIQEligibilityDiagnosis
from itou.employee_record.enums import Status
from itou.institutions.enums import InstitutionKind
from itou.job_applications.enums import JobApplicationState
from itou.prescribers.enums import PrescriberAuthorizationStatus, PrescriberOrganizationKind
from itou.prescribers.models import PrescriberOrganization
from itou.siae_evaluations import enums as evaluation_enums
from itou.siae_evaluations.constants import CAMPAIGN_VIEWABLE_DURATION
from itou.siae_evaluations.models import Sanctions
from itou.users.enums import Title
from itou.utils import constants as global_constants, triggers
from itou.utils.models import InclusiveDateRange
from itou.utils.templatetags.format_filters import format_approval_number, format_siret
from tests.approvals.factories import ApprovalFactory, ProlongationRequestFactory
from tests.companies.factories import (
    CompanyFactory,
    CompanyMembershipFactory,
    ContractFactory,
    ProSupportReportFactory,
)
from tests.eligibility.factories import GEIQEligibilityDiagnosisFactory, IAEEligibilityDiagnosisFactory
from tests.employee_record.factories import EmployeeRecordFactory
from tests.institutions.factories import InstitutionFactory, InstitutionMembershipFactory, LaborInspectorFactory
from tests.job_applications.factories import JobApplicationFactory
from tests.prescribers import factories as prescribers_factories
from tests.prescribers.factories import PrescriberMembershipFactory
from tests.siae_evaluations.factories import (
    EvaluatedAdministrativeCriteriaFactory,
    EvaluatedJobApplicationFactory,
    EvaluatedSiaeFactory,
    EvaluationCampaignFactory,
)
from tests.users.factories import (
    EmployerFactory,
    ItouStaffFactory,
    JobSeekerAssignmentFactory,
    JobSeekerFactory,
    PrescriberFactory,
    ProfessionalFactory,
)
from tests.utils.testing import parse_response_to_soup, pretty_indented
from tests.www.professionals_views.test_authorizations import (
    ddets_iae_user,
    dept_user,
    get_ddets_iae_fixtures,
    get_dept_fixtures,
)


DISABLED_NIR = 'disabled aria-describedby="id_nir_helptext" id="id_nir"'


@pytest.fixture
def administrative_criteria_annex_1():
    return GEIQAdministrativeCriteria.objects.get(pk=19)


class TestDashboardView:
    SUSPEND_TEXT = "Demander une suspension de PASS IAE"
    HIRE_LINK_LABEL = "Déclarer une embauche"
    DORA_LABEL = "DORA"
    DORA_CARD_MSG = "Consultez l’offre de service de vos partenaires"
    MON_RECAP_DISCOVER_LABEL = "Découvrir le carnet Mon Récap"
    MON_RECAP_ORDER_LABEL = "Commander des carnets Mon Récap pour vos usagers"

    @staticmethod
    def apply_start_url(company):
        return reverse("apply:start", kwargs={"company_pk": company.pk})

    @staticmethod
    def apply_start_hire_url(company):
        return reverse("apply:start_hire", kwargs={"company_pk": company.pk})

    def test_dashboard(self, client, snapshot):
        company = CompanyFactory(with_membership=True)
        user = company.members.first()
        client.force_login(user)

        url = reverse("dashboard:index")
        response = client.get(url)
        assert response.status_code == 200
        cities_search = parse_response_to_soup(response, selector="form[method=get]")
        assert pretty_indented(cities_search) == snapshot

    def test_dashboard_for_job_seeker(self, client, snapshot):
        user = JobSeekerFactory(for_snapshot=True)
        client.force_login(user)

        response = client.get(reverse("dashboard:index"))
        # Job seeker may copy his ID
        assert pretty_indented(parse_response_to_soup(response, selector=".c-title__main")) == snapshot

    def test_user_with_inactive_company_can_still_login_during_grace_period(self, client):
        company = CompanyFactory(
            with_membership=True, convention__pending_grace_period=True, subject_to_iae_rules=True
        )
        user = ProfessionalFactory()
        company.members.add(user)
        client.force_login(user)

        url = reverse("dashboard:index")
        response = client.get(url)
        assert response.status_code == 200

    def test_user_with_inactive_company_cannot_login_after_grace_period(self, client):
        company = CompanyFactory(with_membership=True, convention__after_grace_period=True, subject_to_iae_rules=True)
        user = ProfessionalFactory()
        company.members.add(user)
        client.force_login(user)

        url = reverse("dashboard:index")
        response = client.get(url)
        assertRedirects(response, reverse("logout:warning", kwargs={"kind": "no_organization"}))

    def test_dashboard_eiti(self, client):
        company = CompanyFactory(kind=CompanyKind.EITI, with_membership=True)
        user = company.members.first()
        client.force_login(user)

        url = reverse("dashboard:index")
        response = client.get(url)
        assertContains(response, format_siret(company.siret))

    def test_dashboard_for_prescriber(self, client):
        prescriber_organization = prescribers_factories.PrescriberOrganizationFactory(with_membership=True)
        client.force_login(prescriber_organization.members.first())

        response = client.get(reverse("dashboard:index"))
        assertContains(response, format_siret(prescriber_organization.siret))

    def test_dashboard_for_authorized_prescriber(self, client):
        prescriber_organization = prescribers_factories.PrescriberOrganizationFactory(
            authorized=True, with_membership=True
        )
        client.force_login(prescriber_organization.members.first())

        response = client.get(reverse("dashboard:index"))
        assertContains(response, format_siret(prescriber_organization.siret))
        assertContains(response, "Usagers accompagnés")

    def test_dashboard_displays_asp_badge(self, client):
        WARNING_CLASS = "bg-warning"
        company = CompanyFactory(kind=CompanyKind.EI, with_membership=True)
        other_company = CompanyFactory(kind=CompanyKind.ETTI, with_membership=True)
        last_company = CompanyFactory(kind=CompanyKind.ETTI, with_membership=True)

        user = company.members.first()
        user.company_set.add(other_company)
        user.company_set.add(last_company)

        client.force_login(user)

        url = reverse("dashboard:index")
        response = client.get(url)
        assertContains(response, "Fiches salarié ASP")
        assertNotContains(response, WARNING_CLASS)
        assert response.context["num_rejected_employee_records"] == 0

        # create rejected job applications
        EmployeeRecordFactory(job_application__to_company=company, status=Status.REJECTED)
        EmployeeRecordFactory(job_application__to_company=company, status=Status.REJECTED)
        EmployeeRecordFactory(job_application__to_company=company, status=Status.MODIFICATION_REJECTED)

        EmployeeRecordFactory(job_application__to_company=other_company, status=Status.REJECTED)
        EmployeeRecordFactory(job_application__to_company=other_company, status=Status.MODIFICATION_REJECTED)

        session = client.session

        # select the first company's in the session
        session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY] = company.organization_switch_key
        session.save()
        response = client.get(url)
        assertContains(response, WARNING_CLASS)
        assert response.context["num_rejected_employee_records"] == 3

        # select the second company's in the session
        session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY] = other_company.organization_switch_key
        session.save()
        response = client.get(url)
        assertContains(response, WARNING_CLASS)
        assert response.context["num_rejected_employee_records"] == 2

        # select the third company's in the session
        session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY] = last_company.organization_switch_key
        session.save()
        response = client.get(url)
        assert response.status_code == 200
        assert response.context["num_rejected_employee_records"] == 0

    @freeze_time("2026-01-15")
    def test_dashboard_pro_support_report_to_fill_count_for_employer(self, client):
        company = CompanyFactory(with_membership=True, subject_to_iae_rules=True)
        employer = company.members.first()
        client.force_login(employer)
        today = timezone.localdate()
        six_months_ago = today - relativedelta(months=6)
        twenty_days_ago = today - timedelta(days=20)
        in_twenty_days = today + timedelta(days=20)
        url = reverse("dashboard:index")
        badge_selector = f"a[href$='{reverse('job_seekers_views:list_organization')}?end_of_journey=on'] + .badge"

        # No employee at the end of their journey yet: the entry is shown without a badge.
        response = client.get(url)
        assertContains(response, "Fins de contrats")
        assert response.context["pro_support_report_to_fill_count"] == 0

        def create_employee(contract_end_date, *, contract_company=company):
            job_seeker = ApprovalFactory(
                with_jobapplication=True,
                with_jobapplication__to_company=contract_company,
                with_ongoing_contract=True,
                with_ongoing_contract__start_date=six_months_ago,
                with_ongoing_contract__end_date=contract_end_date,
            ).user
            JobSeekerAssignmentFactory(job_seeker=job_seeker, professional=employer, company=company)
            return job_seeker

        job_seeker_with_contract_ending_soon = create_employee(in_twenty_days)
        job_seeker_with_ended_contract = create_employee(twenty_days_ago)
        # A contract with another SIAE must not be counted.
        create_employee(in_twenty_days, contract_company=CompanyFactory())

        response = client.get(url)
        assert response.context["pro_support_report_to_fill_count"] == 2

        # A filled report is no longer counted.
        ProSupportReportFactory(contract=job_seeker_with_contract_ending_soon.contracts.get())
        response = client.get(url)
        assert response.context["pro_support_report_to_fill_count"] == 1
        assert parse_response_to_soup(response, badge_selector).text == "1"

        # Every report is filled: the badge disappears, the entry stays.
        ProSupportReportFactory(contract=job_seeker_with_ended_contract.contracts.get())
        response = client.get(url)
        assert response.context["pro_support_report_to_fill_count"] == 0
        assertContains(response, "Fins de contrats")
        assert parse_response_to_soup(response).select(badge_selector) == []

    @freeze_time("2026-01-15")
    def test_dashboard_end_of_journey_count_for_prescriber(self, client):
        organization = prescribers_factories.PrescriberOrganizationFactory(authorized=True, with_membership=True)
        prescriber = organization.members.first()
        client.force_login(prescriber)
        today = date(2026, 1, 15)
        url = reverse("dashboard:index")

        # Archived assignments should not be accounted for
        archived_assignment = JobSeekerAssignmentFactory(
            professional=prescriber, prescriber_organization=organization, ended=True
        )
        ContractFactory(
            job_seeker=archived_assignment.job_seeker,
            start_date=today - timedelta(days=200),
            end_date=today + timedelta(days=20),
        )

        # No contract ending soon yet: the entry is shown without a badge.
        response = client.get(url)
        assertContains(response, "Fins de contrats")
        assert response.context["end_of_journey_count"] == 0

        # A job seeker followed by the prescriber, whose contract ends in 20 days, is counted whatever the SIAE.
        job_seeker = JobSeekerAssignmentFactory(
            professional=prescriber, prescriber_organization=organization
        ).job_seeker
        ContractFactory(
            job_seeker=job_seeker,
            start_date=today - timedelta(days=200),
            end_date=today + timedelta(days=20),
        )
        # A contract ending later is not counted.
        other_job_seeker = JobSeekerAssignmentFactory(
            professional=prescriber, prescriber_organization=organization
        ).job_seeker
        ContractFactory(
            job_seeker=other_job_seeker,
            start_date=today - timedelta(days=200),
            end_date=today + timedelta(days=90),
        )

        # An ended contract is counted while the PASS IAE is still valid.
        job_seeker_with_ended_contract = ApprovalFactory(
            with_jobapplication=True,
            with_ongoing_contract=True,
            with_ongoing_contract__start_date=today - timedelta(days=200),
            with_ongoing_contract__end_date=today - timedelta(days=20),
        ).user
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker_with_ended_contract, professional=prescriber, prescriber_organization=organization
        )
        job_seeker_with_expired_approval = ApprovalFactory(
            with_jobapplication=True,
            with_ongoing_contract=True,
            with_ongoing_contract__start_date=today - timedelta(days=200),
            with_ongoing_contract__end_date=today - timedelta(days=20),
            start_at=today - timedelta(days=730),
            end_at=today - timedelta(days=10),
        ).user
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker_with_expired_approval, professional=prescriber, prescriber_organization=organization
        )

        response = client.get(url)
        assert response.context["end_of_journey_count"] == 2

        # The dashboard counter matches the filtered "Mes accompagnements" list results.
        list_response = client.get(reverse("job_seekers_views:list"), {"end_of_journey": "on"})
        assert set(list_response.context["page_obj"].object_list) == {job_seeker, job_seeker_with_ended_contract}

        # An unauthorized prescriber gets neither the entry nor the counter.
        organization.authorization_status = PrescriberAuthorizationStatus.NOT_SET
        organization.save()
        response = client.get(url)
        assertNotContains(response, "Fins de contrats")
        assert response.context["end_of_journey_count"] is None

    def test_dashboard_applications_to_process(self, client):
        non_geiq_url = reverse("apply:list_for_siae") + "?states=new&amp;states=processing"
        geiq_url = non_geiq_url + "&amp;states=prior_to_hire"

        # Not a GEIQ
        user = CompanyFactory(kind=CompanyKind.ACI, with_membership=True).members.first()
        client.force_login(user)
        response = client.get(reverse("dashboard:index"))
        assertContains(response, non_geiq_url)
        assertNotContains(response, geiq_url)

        # GEIQ
        user = CompanyFactory(kind=CompanyKind.GEIQ, with_membership=True).members.first()
        client.force_login(user)
        response = client.get(reverse("dashboard:index"))

        assertContains(response, geiq_url)

    def test_dashboard_applications_count(self, client):
        company = CompanyFactory(with_membership=True, subject_to_iae_rules=True)
        JobApplicationFactory(sent_by_prescriber_alone=True, to_company=company)
        JobApplicationFactory(sent_by_prescriber_alone=True, to_company=company, archived_at=timezone.now())
        JobApplicationFactory(sent_by_prescriber_alone=True, to_company=company, state=JobApplicationState.POSTPONED)
        JobApplicationFactory(
            sent_by_prescriber_alone=True,
            to_company=company,
            state=JobApplicationState.POSTPONED,
            archived_at=timezone.now(),
        )
        JobApplicationFactory(sent_by_prescriber_alone=True, to_company=company, state=JobApplicationState.POOL)
        JobApplicationFactory(
            sent_by_prescriber_alone=True,
            to_company=company,
            state=JobApplicationState.POOL,
            archived_at=timezone.now(),
        )
        client.force_login(company.members.get())
        response = client.get(reverse("dashboard:index"))
        todo_url = reverse("apply:list_for_siae") + "?states=new&amp;states=processing"
        postponed_url = reverse("apply:list_for_siae") + "?states=postponed"
        pool_url = reverse("apply:list_for_siae") + "?states=pool"
        assertContains(
            response,
            # Archived job application is ignored.
            f"""
            <li class="d-flex justify-content-between align-items-center mb-3">
                <a href="{todo_url}"
                   class="btn-link btn-ico"
                   data-matomo-event="true"
                   data-matomo-category="employeurs"
                   data-matomo-action="clic"
                   data-matomo-option="voir-liste-candidatures-À traiter">
                    <i class="ri-notification-4-line ri-lg fw-normal" aria-hidden="true"></i>
                    <span>À traiter</span>
                </a>
                <span class="badge rounded-pill badge-xs bg-info-lighter text-info">1</span>
            </li>
            """,
            html=True,
            count=1,
        )
        assertContains(
            response,
            # Archived job application is ignored.
            f"""
            <li class="d-flex justify-content-between align-items-center mb-3">
                <a href="{postponed_url}"
                   class="btn-link btn-ico"
                   data-matomo-event="true"
                   data-matomo-category="employeurs"
                   data-matomo-action="clic"
                   data-matomo-option="voir-liste-candidatures-En attente">
                    <i class="ri-time-line ri-lg fw-normal" aria-hidden="true"></i>
                    <span>En attente</span>
                </a>
                <span class="badge rounded-pill badge-xs bg-info-lighter text-info">1</span>
            </li>
            """,
            html=True,
            count=1,
        )
        assertContains(
            response,
            # Archived job application is ignored.
            f"""
            <li class="d-flex justify-content-between align-items-center mb-3">
                <a href="{pool_url}"
                   class="btn-link btn-ico"
                   data-matomo-event="true"
                   data-matomo-category="employeurs"
                   data-matomo-action="clic"
                   data-matomo-option="voir-liste-candidatures-Vivier">
                    <i class="ri-folder-user-line ri-lg fw-normal" aria-hidden="true"></i>
                    <span>Vivier</span>
                </a>
                <span class="badge rounded-pill badge-xs bg-info-lighter text-info">1</span>
            </li>
            """,
            html=True,
            count=1,
        )

    def test_dashboard_job_postings(self, client, subtests):
        for kind in [
            CompanyKind.AI,
            CompanyKind.EI,
            CompanyKind.EITI,
            CompanyKind.ACI,
            CompanyKind.ETTI,
            CompanyKind.GEIQ,
        ]:
            with subtests.test(f"should display when company_kind={kind}"):
                company = CompanyFactory(kind=kind, with_membership=True)
                user = company.members.first()
                client.force_login(user)

                response = client.get(reverse("dashboard:index"))
                assertContains(response, self.HIRE_LINK_LABEL)

        with subtests.test(f"should not display when company_kind={CompanyKind.OPCS}"):
            company = CompanyFactory(kind=CompanyKind.OPCS, with_membership=True)
            user = company.members.first()
            client.force_login(user)

            response = client.get(reverse("dashboard:index"))
            assertNotContains(response, self.HIRE_LINK_LABEL)

    def test_dashboard_job_applications(self, client, subtests):
        APPLICATION_SAVE_LABEL = "Enregistrer une candidature"
        display_kinds = [
            CompanyKind.AI,
            CompanyKind.EI,
            CompanyKind.EITI,
            CompanyKind.ACI,
            CompanyKind.ETTI,
            CompanyKind.GEIQ,
        ]
        for kind in display_kinds:
            with subtests.test(f"should display when company_kind={kind}"):
                company = CompanyFactory(kind=kind, with_membership=True)
                user = company.members.first()
                client.force_login(user)

                response = client.get(reverse("dashboard:index"))
                assertContains(response, APPLICATION_SAVE_LABEL)
                assertContains(response, self.apply_start_url(company))
                assertContains(response, self.HIRE_LINK_LABEL)
                assertContains(response, self.apply_start_hire_url(company))

        # EA and EATT employers no longer have an active organization, so they can't reach the dashboard
        for kind in set(CompanyKind) - set(display_kinds) - {CompanyKind.EA, CompanyKind.EATT}:
            with subtests.test(f"should not display when company_kind={kind}"):
                company = CompanyFactory(kind=kind, with_membership=True)
                user = company.members.first()
                client.force_login(user)
                response = client.get(reverse("dashboard:index"))
                assertNotContains(response, APPLICATION_SAVE_LABEL)
                assertNotContains(response, self.apply_start_url(company))
                assertNotContains(response, self.HIRE_LINK_LABEL)
                assertNotContains(response, self.apply_start_hire_url(company))

    def test_dashboard_agreements_with_suspension_sanction(self, client):
        company = CompanyFactory(subject_to_iae_rules=True, with_membership=True)
        Sanctions.objects.create(
            evaluated_siae=EvaluatedSiaeFactory(siae=company),
            suspension_dates=InclusiveDateRange(timezone.localdate() - relativedelta(days=1)),
        )

        user = company.members.first()
        client.force_login(user)

        response = client.get(reverse("dashboard:index"))
        # Check that "Déclarer une embauche" is here, but not its matching link
        assertContains(response, self.HIRE_LINK_LABEL)
        assertNotContains(response, self.apply_start_url(company))
        # Check that the button tooltip is there
        assertContains(
            response,
            "Vous ne pouvez pas déclarer d'embauche suite aux mesures prises dans le cadre du contrôle a posteriori",
        )

    def test_dashboard_siae_evaluations_institution_access(self, client):
        IN_PROGRESS_LINK = "Campagne en cours"
        membershipfactory = InstitutionMembershipFactory()
        user = membershipfactory.user
        institution = membershipfactory.institution
        client.force_login(user)
        evaluation_campaign_label = "Contrôle a posteriori"
        sample_selection_url = reverse("siae_evaluations_views:samples_selection")

        response = client.get(reverse("dashboard:index"))
        assertNotContains(response, evaluation_campaign_label)
        assertNotContains(response, sample_selection_url)

        evaluation_campaign = EvaluationCampaignFactory(institution=institution)
        response = client.get(reverse("dashboard:index"))
        assertContains(response, evaluation_campaign_label)
        assertContains(response, IN_PROGRESS_LINK)
        assertContains(response, sample_selection_url)
        evaluated_siae_list_url = reverse(
            "siae_evaluations_views:institution_evaluated_siae_list",
            kwargs={"evaluation_campaign_pk": evaluation_campaign.pk},
        )
        assertNotContains(response, evaluated_siae_list_url)

        evaluation_campaign.evaluations_asked_at = timezone.now()
        evaluation_campaign.save(update_fields=["evaluations_asked_at"])
        evaluated_siae = EvaluatedSiaeFactory(
            evaluation_campaign=evaluation_campaign,
            complete=True,
            # Did not submit proofs for job application → refused.
            job_app__complete=False,
        )
        # Accepted, ignored throughout the test.
        EvaluatedSiaeFactory(evaluation_campaign=evaluation_campaign, complete=True)
        response = client.get(reverse("dashboard:index"))
        assertContains(response, evaluation_campaign_label)
        assertNotContains(response, sample_selection_url)
        assertContains(response, IN_PROGRESS_LINK)
        assertContains(response, evaluated_siae_list_url)

        evaluation_campaign.ended_at = timezone.now()
        evaluation_campaign.save(update_fields=["ended_at"])
        assert evaluated_siae.state == "REFUSED"
        response = client.get(reverse("dashboard:index"))
        assertContains(response, evaluation_campaign_label)
        assertContains(response, IN_PROGRESS_LINK)
        assertContains(response, evaluated_siae_list_url)
        assertNotContains(response, sample_selection_url)

        evaluation_campaign.ended_at = timezone.now() - timedelta(days=182)
        evaluation_campaign.save(update_fields=["ended_at"])
        response = client.get(reverse("dashboard:index"))
        assertNotContains(response, IN_PROGRESS_LINK)
        assertNotContains(response, sample_selection_url)
        assertContains(response, evaluated_siae_list_url)

        evaluation_campaign.ended_at = timezone.now() - CAMPAIGN_VIEWABLE_DURATION
        evaluation_campaign.save(update_fields=["ended_at"])
        response = client.get(reverse("dashboard:index"))
        assertNotContains(response, IN_PROGRESS_LINK)
        assertNotContains(response, evaluation_campaign_label)
        assertNotContains(response, sample_selection_url)
        assertNotContains(response, evaluated_siae_list_url)

    def test_dashboard_siae_evaluation_campaign_notifications(self, client, snapshot):
        membership = CompanyMembershipFactory(company__evaluable_kind=True)
        # Unique institution to avoid constraints failures
        evaluating_institution = InstitutionFactory(kind=InstitutionKind.DDETS_IAE)
        evaluated_siae_with_final_decision = EvaluatedSiaeFactory(
            evaluation_campaign__name="Final decision reached",
            evaluation_campaign__institution=evaluating_institution,
            complete=True,
            job_app__criteria__review_state=evaluation_enums.EvaluatedJobApplicationsState.REFUSED_2,
            siae=membership.company,
            notified_at=timezone.now(),
            notification_reason=evaluation_enums.EvaluatedSiaeNotificationReason.INVALID_PROOF,
            notification_text="A envoyé une photo de son chat. Séparé de son chat pendant une journée.",
        )
        in_progress_name = "In progress"
        evaluated_siae = EvaluatedSiaeFactory(
            evaluation_campaign__name=in_progress_name,
            evaluation_campaign__institution=evaluating_institution,
            siae=membership.company,
            evaluation_campaign__evaluations_asked_at=timezone.now(),
        )
        # Add jb applications and criteria to check for 1+N
        evaluated_job_app_1 = EvaluatedJobApplicationFactory(evaluated_siae=evaluated_siae)
        EvaluatedAdministrativeCriteriaFactory(evaluated_job_application=evaluated_job_app_1)
        EvaluatedAdministrativeCriteriaFactory(evaluated_job_application=evaluated_job_app_1)
        evaluated_job_app_2 = EvaluatedJobApplicationFactory(evaluated_siae=evaluated_siae)
        EvaluatedAdministrativeCriteriaFactory(evaluated_job_application=evaluated_job_app_2)
        EvaluatedAdministrativeCriteriaFactory(evaluated_job_application=evaluated_job_app_2)
        not_notified_name = "Not notified"
        EvaluatedSiaeFactory(
            evaluation_campaign__name=not_notified_name,
            evaluation_campaign__institution=evaluating_institution,
            complete=True,
            job_app__criteria__review_state=evaluation_enums.EvaluatedJobApplicationsState.REFUSED_2,
            siae=membership.company,
        )
        just_closed_name = "Just closed"
        evaluated_siae_campaign_closed = EvaluatedSiaeFactory(
            evaluation_campaign__name=just_closed_name,
            evaluation_campaign__institution=evaluating_institution,
            complete=True,
            siae=membership.company,
            evaluation_campaign__ended_at=timezone.now() - relativedelta(days=4),
            notified_at=timezone.now(),
            notification_reason=evaluation_enums.EvaluatedSiaeNotificationReason.MISSING_PROOF,
            notification_text="Journée de formation.",
        )
        # Long closed.
        long_closed_name = "Long closed"
        EvaluatedSiaeFactory(
            evaluation_campaign__name=long_closed_name,
            evaluation_campaign__institution=evaluating_institution,
            complete=True,
            siae=membership.company,
            evaluation_campaign__ended_at=timezone.now() - CAMPAIGN_VIEWABLE_DURATION,
            notified_at=timezone.now(),
            notification_reason=evaluation_enums.EvaluatedSiaeNotificationReason.INVALID_PROOF,
            notification_text="A envoyé une photo de son chat.",
        )

        client.force_login(membership.user)
        with assertSnapshotQueries(snapshot(name="view queries")):
            response = client.get(reverse("dashboard:index"))
        assertContains(
            response,
            """
            <div class="p-3 p-lg-4">
                <span class="h4 mb-0">Contrôle a posteriori</span>
            </div>
            """,
            html=True,
            count=1,
        )
        assertContains(
            response,
            f"""
            <a href="/siae_evaluation/evaluated_siae_sanction/{evaluated_siae_with_final_decision.pk}/"
             class="btn-link btn-ico">
                <i class="ri-file-copy-2-line ri-lg fw-normal" aria-hidden="true"></i>
                <span>Final decision reached</span>
            </a>
            """,
            html=True,
            count=1,
        )
        assertContains(
            response,
            f"""
            <a href="/siae_evaluation/evaluated_siae_sanction/{evaluated_siae_campaign_closed.pk}/"
             class="btn-link btn-ico">
                <i class="ri-file-copy-2-line ri-lg fw-normal" aria-hidden="true"></i>
                <span>{just_closed_name}</span>
            </a>
            """,
            html=True,
            count=1,
        )
        assertNotContains(response, long_closed_name)
        assertNotContains(response, not_notified_name)
        assertNotContains(response, in_progress_name)

    def test_dashboard_siae_evaluations_siae_access(self, client):
        # preset for incoming new pages
        company = CompanyFactory(with_membership=True)
        user = company.members.first()
        client.force_login(user)

        evaluation_campaign_label = "Contrôle a posteriori"
        response = client.get(reverse("dashboard:index"))
        assertNotContains(response, evaluation_campaign_label)

        fake_now = timezone.now()
        evaluated_siae = EvaluatedSiaeFactory(siae=company, evaluation_campaign__evaluations_asked_at=fake_now)
        response = client.get(reverse("dashboard:index"))
        assertContains(response, evaluation_campaign_label)
        TODO_BADGE = (
            '<span class="badge badge-xs rounded-pill bg-warning-lighter text-warning">'
            '<i class="ri-error-warning-line" aria-hidden="true"></i>'
            "Action à faire</span>"
        )
        assertContains(
            response,
            reverse(
                "siae_evaluations_views:siae_job_applications_list",
                kwargs={"evaluated_siae_pk": evaluated_siae.pk},
            ),
        )
        assertContains(response, TODO_BADGE, html=True)

        # Check that the badge disappears when frozen
        evaluated_siae.evaluation_campaign.freeze(timezone.now())
        response = client.get(reverse("dashboard:index"))
        assertContains(
            response,
            reverse(
                "siae_evaluations_views:siae_job_applications_list",
                kwargs={"evaluated_siae_pk": evaluated_siae.pk},
            ),
        )
        assertNotContains(response, TODO_BADGE, html=True)

        # Unfreeze but submit
        evaluated_siae.submission_freezed_at = None
        evaluated_siae.save(update_fields=("submission_freezed_at",))
        evaluated_job_application = EvaluatedJobApplicationFactory(evaluated_siae=evaluated_siae)
        EvaluatedAdministrativeCriteriaFactory(
            evaluated_job_application=evaluated_job_application,
            submitted_at=timezone.now(),
        )
        response = client.get(reverse("dashboard:index"))
        assertNotContains(response, TODO_BADGE, html=True)

    def test_dora_card_is_not_shown_for_job_seeker(self, client):
        user = JobSeekerFactory(with_address=True)
        client.force_login(user)

        response = client.get(reverse("dashboard:index"))
        assertNotContains(response, self.DORA_LABEL)

    def test_dora_card_is_shown_for_employer(self, client):
        company = CompanyFactory(with_membership=True)
        client.force_login(company.members.first())

        response = client.get(reverse("dashboard:index"))
        assertContains(response, self.DORA_LABEL)
        assertContains(response, "Référencer vos services")
        assertContains(response, "Suggérer un service partenaire")

    def test_dora_card_is_shown_for_prescriber(self, client):
        prescriber_organization = prescribers_factories.PrescriberOrganizationFactory(with_membership=True)
        client.force_login(prescriber_organization.members.first())

        response = client.get(reverse("dashboard:index"))
        assertContains(response, self.DORA_LABEL)
        assertContains(response, "Référencer vos services")
        assertContains(response, "Suggérer un service partenaire")

    def test_mon_recap_card_is_not_shown_for_job_seeker(self, client):
        user = JobSeekerFactory(with_address=True)
        client.force_login(user)

        response = client.get(reverse("dashboard:index"))
        assertNotContains(response, self.MON_RECAP_DISCOVER_LABEL)
        assertNotContains(response, self.MON_RECAP_ORDER_LABEL)

    def test_mon_recap_card_is_shown_for_employer(self, client, settings):
        company = CompanyFactory(with_membership=True)
        client.force_login(company.members.first())

        response = client.get(reverse("dashboard:index"))
        assertContains(response, self.MON_RECAP_DISCOVER_LABEL)
        assertContains(response, self.MON_RECAP_ORDER_LABEL)
        assertContains(response, f"{settings.MON_RECAP_WWW_BASE_URL}/commander-carnets/")

    def test_mon_recap_card_is_shown_for_prescriber(self, client, settings):
        prescriber_organization = prescribers_factories.PrescriberOrganizationFactory(with_membership=True)
        client.force_login(prescriber_organization.members.first())

        response = client.get(reverse("dashboard:index"))
        assertContains(response, self.MON_RECAP_DISCOVER_LABEL)
        assertContains(response, self.MON_RECAP_ORDER_LABEL)
        assertContains(response, f"{settings.MON_RECAP_WWW_BASE_URL}/commander-carnets/")

    def test_diagoriente_info_is_shown_in_sidebar_for_job_seeker(self, client):
        user = JobSeekerFactory(with_address=True)
        client.force_login(user)

        response = client.get(reverse("dashboard:index"))
        assertContains(response, "Vous n’avez pas encore de CV ?")
        assertContains(response, "Créez-en un grâce à notre partenaire Diagoriente.")
        assertContains(
            response,
            "https://diagoriente.fr/services/plateforme?utm_source=emploi-inclusion-candidat",
        )

    def test_dashboard_prescriber_suspend_link(self, client):
        user = JobSeekerFactory(with_address=True)
        client.force_login(user)
        response = client.get(reverse("dashboard:index"))
        assertNotContains(response, self.SUSPEND_TEXT)

        company = CompanyFactory(with_membership=True)
        user = company.members.first()
        client.force_login(user)
        response = client.get(reverse("dashboard:index"))
        assertNotContains(response, self.SUSPEND_TEXT)

        membershipfactory = InstitutionMembershipFactory()
        user = membershipfactory.user
        client.force_login(user)
        response = client.get(reverse("dashboard:index"))
        assertNotContains(response, self.SUSPEND_TEXT)

        prescriber_org = prescribers_factories.PrescriberOrganizationFactory(
            kind=PrescriberOrganizationKind.CAP_EMPLOI, with_membership=True
        )
        prescriber = prescriber_org.members.first()
        client.force_login(prescriber)
        response = client.get(reverse("dashboard:index"))
        assertNotContains(response, self.SUSPEND_TEXT)

        prescriber_org_ft = prescribers_factories.PrescriberOrganizationFactory(
            authorized=True, kind=PrescriberOrganizationKind.FT, with_membership=True
        )
        prescriber_fr = prescriber_org_ft.members.first()
        client.force_login(prescriber_fr)
        response = client.get(reverse("dashboard:index"))
        assertContains(response, self.SUSPEND_TEXT)

    @freeze_time("2022-09-15")
    def test_jobseeker_approval_card(self, client, snapshot):
        WAITING_PERIOD_WITH_VALID_DIAGNOSIS = (
            "Votre PASS IAE a expiré depuis moins de 2 ans mais un prescripteur habilité a réalisé un nouveau "
            "diagnostic d’éligibilité IAE."
        )
        WAITING_PERIOD_WITHOUT_DIAGNOSIS = (
            "Pour en obtenir un nouveau et retravailler dans une structure d’insertion, un prescripteur habilité doit "
            "réaliser un nouveau diagnostic d’éligibilité (France Travail, Mission Locale, Cap Emploi…)."
        )
        HOW_TO_GET_PASS = (
            "Pour obtenir un PASS IAE, vous devez avoir un diagnostic d’éligibilité à l’IAE valide et avoir une "
            "candidature acceptée dans une SIAE (Structure d’insertion par l’activité économique)."
        )
        NUMBER_LABEL = "Numéro de PASS IAE"

        user = JobSeekerFactory(with_address=True)
        client.force_login(user)
        url = reverse("dashboard:index")
        response = client.get(url)
        assertContains(response, "PASS IAE inexistant")
        assertContains(response, HOW_TO_GET_PASS, html=True)
        assertNotContains(response, NUMBER_LABEL)
        assertNotContains(response, WAITING_PERIOD_WITHOUT_DIAGNOSIS, html=True)
        assertNotContains(response, WAITING_PERIOD_WITH_VALID_DIAGNOSIS, html=True)

        approval = ApprovalFactory(user=user, start_at=date(2022, 6, 21), end_at=date(2022, 12, 6))
        with assertSnapshotQueries(snapshot(name="job seeker with approval queries")):
            response = client.get(url)
        assertContains(response, NUMBER_LABEL)
        assertContains(response, format_approval_number(approval))
        assertContains(response, "<small>Date de début</small><strong>21/06/2022</strong>", html=True)
        assertContains(response, "<strong>06/12/2022</strong>")  # Date de fin prévisionnelle
        assertContains(
            response,
            """
            <a href="https://aide.emplois.inclusion.beta.gouv.fr/hc/fr/articles/14733528375185--PASS-IAE-Comment-%C3%A7a-marche"
                class="btn-link has-external-link"
                target="_blank">
                Comment est calculée cette durée ?</a>
            """,
            html=True,
        )  # Durée de validité
        assertNotContains(response, WAITING_PERIOD_WITHOUT_DIAGNOSIS, html=True)
        assertNotContains(response, WAITING_PERIOD_WITH_VALID_DIAGNOSIS, html=True)

        with freeze_time(approval.end_at + timedelta(days=400)):
            client.force_login(user)
            # The approval is now in the waiting period
            # Make sure the diag is expired
            [diag] = user.eligibility_diagnoses.all()
            assert not diag.is_valid
            response = client.get(url)
            assertContains(response, "Numéro de PASS IAE")
            assertContains(response, format_approval_number(approval))
            assertContains(response, WAITING_PERIOD_WITHOUT_DIAGNOSIS, html=True)
            assertNotContains(response, WAITING_PERIOD_WITH_VALID_DIAGNOSIS, html=True)

            # Make sure the diag is still valid
            diag.expires_at = timezone.localdate() + timedelta(days=1)
            diag.save(update_fields=("expires_at", "updated_at"))
            assert diag.is_valid
            response = client.get(url)
            assertContains(response, "Numéro de PASS IAE")
            assertContains(response, format_approval_number(approval))
            assertNotContains(response, WAITING_PERIOD_WITHOUT_DIAGNOSIS, html=True)
            assertContains(response, WAITING_PERIOD_WITH_VALID_DIAGNOSIS, html=True)

    @freeze_time("2025-05-19")
    def test_jobseeker_iae_eligibility_diagnosis(self, client):
        DIAG_TITLE = "Éligibilité à l'IAE"
        DIAG_BADGE = """<span class="badge badge-sm float-end rounded-pill bg-success-lighter text-success">
            <i class="ri-check-line" aria-hidden="true"></i>Éligible à l’IAE</span>"""
        VALIDATED_CRITERIA = """<p class="fs-sm text-success">Critères validés le
            %(date)s par %(author)s (%(org)s).</p>"""
        NO_DIAG_TEXT = "Veuillez vous rapprocher d’un prescripteur habilité pour vérifier votre éligibilité à l’IAE."
        NO_DIAG_BADGE = """<span class="badge badge-sm float-end rounded-pill bg-accent-02-lighter text-primary">
            <i class="ri-error-warning-line" aria-hidden="true"></i>Éligibilité IAE à valider</span>"""
        EXPIRED_DIAG_TEXT = (
            "Votre diagnostic d’éligibilité IAE a expiré le %s. Pour en savoir plus, veuillez vous rapprocher "
            "d’un prescripteur habilité."
        )

        user = JobSeekerFactory(with_address=True)
        client.force_login(user)
        url = reverse("dashboard:index")

        # No diagnosis
        response = client.get(url)
        assertContains(response, DIAG_TITLE, html=True, count=1)
        assertNotContains(response, DIAG_BADGE, html=True)
        assertContains(response, NO_DIAG_TEXT, html=True, count=1)
        assertContains(response, NO_DIAG_BADGE, html=True, count=1)

        # A diagnosis from an employer, without approval yet
        diagnosis = IAEEligibilityDiagnosisFactory(
            from_employer=True,
            job_seeker=user,
            criteria_kinds=[random.choice(list(CERTIFIABLE_ADMINISTRATIVE_CRITERIA_KINDS))],
        )
        response = client.get(url)
        assertContains(response, DIAG_TITLE, html=True, count=1)
        assertNotContains(response, DIAG_BADGE, html=True)
        assertContains(response, NO_DIAG_TEXT, html=True, count=1)
        assertContains(response, NO_DIAG_BADGE, html=True, count=1)

        # A diagnosis from an employer with an approval and a job application
        JobApplicationFactory(
            sent_by_prescriber_alone=True,
            with_approval=True,
            job_seeker=user,
            to_company=diagnosis.author_siae,
            eligibility_diagnosis=diagnosis,
        )
        response = client.get(url)
        assertContains(response, DIAG_TITLE, html=True, count=1)
        assertContains(response, DIAG_BADGE, html=True, count=1)
        assertContains(
            response,
            VALIDATED_CRITERIA
            % {
                "date": "19/05/2025",
                "author": diagnosis.author.get_full_name(),
                "org": diagnosis.author_siae.display_name,
            },
            html=True,
            count=1,
        )
        assertNotContains(response, NO_DIAG_TEXT, html=True)
        assertNotContains(response, NO_DIAG_BADGE, html=True)

        # An expired diagnosis from an employer with a valid approval and a job application
        with freeze_time(diagnosis.expires_at + timedelta(days=1)):
            client.force_login(user)
            response = client.get(url)
            assertContains(response, DIAG_TITLE, html=True, count=1)
            assertContains(response, DIAG_BADGE, html=True, count=1)
            assertContains(
                response,
                VALIDATED_CRITERIA
                % {
                    "date": "19/05/2025",
                    "author": diagnosis.author.get_full_name(),
                    "org": diagnosis.author_siae.display_name,
                },
                html=True,
                count=1,
            )
            assertNotContains(response, NO_DIAG_TEXT, html=True)
            assertNotContains(response, NO_DIAG_BADGE, html=True)

        # An expired diagnosis with an expired approval
        approval = Approval.objects.first()
        with freeze_time(approval.end_at + timedelta(days=1)):
            client.force_login(user)
            response = client.get(url)
            assertContains(response, DIAG_TITLE, html=True, count=1)
            assertNotContains(response, DIAG_BADGE, html=True)
            assertContains(response, EXPIRED_DIAG_TEXT % "19/11/2025", html=True, count=1)
            assertContains(response, NO_DIAG_BADGE, html=True, count=1)

        # A diagnosis from an authorized prescriber, takes precedence over the
        # employer's diagnosis, even if it is older.
        prescriber_diagnosis = IAEEligibilityDiagnosisFactory(
            from_prescriber=True, job_seeker=user, created_at=timezone.now() - relativedelta(days=2)
        )
        response = client.get(url)
        assertContains(response, DIAG_TITLE, html=True, count=1)
        assertContains(response, DIAG_BADGE, html=True, count=1)
        assertContains(
            response,
            VALIDATED_CRITERIA
            % {
                "date": "17/05/2025",
                "author": prescriber_diagnosis.author.get_full_name(),
                "org": prescriber_diagnosis.author_prescriber_organization.display_name,
            },
            html=True,
            count=1,
        )
        assertNotContains(response, NO_DIAG_TEXT, html=True)
        assertNotContains(response, NO_DIAG_BADGE, html=True)

    @freeze_time("2025-05-19")
    def test_jobseeker_geiq_eligibility_diagnosis(self, client, administrative_criteria_annex_1):
        DIAG_TITLE = "Éligibilité public prioritaire GEIQ"
        DIAG_BADGE = """<span class="badge badge-sm float-end rounded-pill bg-success-lighter text-success">
            <i class="ri-check-line" aria-hidden="true"></i>Éligibilité GEIQ confirmée</span>"""
        DIAG_EXPIRATION = "<strong>du %s au %s</strong>"
        VALIDATED_ELIGIBILITY = (
            """<p class="fs-sm text-success">Éligibilité GEIQ confirmée par %(author)s (%(structure)s).</p>"""
        )
        EXPIRED_DIAG_BADGE = """<span class="badge badge-sm float-end rounded-pill bg-accent-02-lighter text-primary">
            <i class="ri-error-warning-line" aria-hidden="true"></i>Éligibilité GEIQ non confirmée</span>"""
        EXPIRED_DIAG_EXPIRATION = "<strong>du %s au %s</strong>"

        user = JobSeekerFactory(with_address=True)
        client.force_login(user)
        url = reverse("dashboard:index")

        # No diagnosis
        response = client.get(url)
        assertNotContains(response, DIAG_TITLE)
        assertNotContains(response, DIAG_BADGE, html=True)

        # A diagnosis from an employer without criteria (hence without allowance)
        diagnosis = GEIQEligibilityDiagnosisFactory(
            from_employer=True,
            job_seeker=user,
        )
        response = client.get(url)
        assertNotContains(response, DIAG_TITLE)
        assertNotContains(response, DIAG_BADGE, html=True)
        assertNotContains(
            response,
            VALIDATED_ELIGIBILITY
            % {"author": diagnosis.author.get_full_name(), "structure": diagnosis.author_structure.display_name},
            html=True,
        )

        # A diagnosis from an employer with criteria (hence with allowance)
        GEIQEligibilityDiagnosis.update_eligibility_diagnosis(
            diagnosis,
            diagnosis.author,
            diagnosis.author_geiq,
            [administrative_criteria_annex_1],
        )
        response = client.get(url)
        assertContains(response, DIAG_TITLE, count=1)
        assertContains(response, DIAG_BADGE, html=True, count=1)
        assertContains(
            response,
            VALIDATED_ELIGIBILITY
            % {"author": diagnosis.author.get_full_name(), "structure": diagnosis.author_structure.display_name},
            html=True,
            count=1,
        )
        assertContains(
            response,
            DIAG_EXPIRATION % ("19/05/2025", "19/11/2025"),
            html=True,
            count=1,
        )

        # An expired diagnosis from an employer with criteria (hence with allowance)
        with freeze_time(diagnosis.expires_at + timedelta(days=1)):
            client.force_login(user)
            response = client.get(url)
            assertContains(response, DIAG_TITLE, count=1)
            assertContains(response, EXPIRED_DIAG_BADGE, html=True, count=1)
            assertContains(
                response,
                VALIDATED_ELIGIBILITY
                % {"author": diagnosis.author.get_full_name(), "structure": diagnosis.author_structure.display_name},
                html=True,
                count=1,
            )
            assertContains(
                response,
                EXPIRED_DIAG_EXPIRATION % ("19/05/2025", "19/11/2025"),
                html=True,
                count=1,
            )

    @freeze_time("2025-05-19")
    def test_jobseeker_iae_eligibility_diagnoses(self, client, snapshot):
        user = JobSeekerFactory(with_address=True)
        client.force_login(user)
        url = reverse("dashboard:index")

        # An IAE diagnosis from a prescriber
        IAEEligibilityDiagnosisFactory(
            from_prescriber=True,
            author=ProfessionalFactory(for_snapshot=True),
            author_prescriber_organization__for_snapshot=True,
            job_seeker=user,
            criteria_kinds=[
                AdministrativeCriteriaKind.RSA,
                AdministrativeCriteriaKind.AAH,
                AdministrativeCriteriaKind.PM,
            ],
        )
        response = client.get(url)
        assert pretty_indented(parse_response_to_soup(response, selector="#iae-eligibility-diagnosis")) == snapshot

    @freeze_time("2025-05-19")
    def test_jobseeker_geiq_eligibility_diagnoses(self, client, snapshot):
        user = JobSeekerFactory(with_address=True)
        client.force_login(user)
        url = reverse("dashboard:index")

        # A GEIQ diagnosis from an employer with criteria (hence with allowance)
        GEIQEligibilityDiagnosisFactory(
            from_employer=True,
            author=ProfessionalFactory(for_snapshot=True),
            author_geiq__for_snapshot=True,
            job_seeker=user,
            criteria_kinds=[
                AdministrativeCriteriaKind.RSA,
                AdministrativeCriteriaKind.ASE,
                AdministrativeCriteriaKind.QPV,
            ],
        )
        response = client.get(url)
        assert pretty_indented(parse_response_to_soup(response, selector="#geiq-eligibility-diagnosis")) == snapshot

    def test_prescriber_with_authorization_pending_warning_message(self, client, subtests):
        prescriber_org = prescribers_factories.PrescriberOrganizationFactory(
            with_pending_authorization=True,
            with_membership=True,
        )

        prescriber = prescriber_org.members.first()
        client.force_login(prescriber)

        mapping = {
            PrescriberOrganizationKind.OHPD: "votre DDETS",
            PrescriberOrganizationKind.ODC: "le service social du Conseil départemental",
        }

        for kind in PrescriberOrganizationKind:
            with subtests.test(kind=kind):
                prescriber_org.kind = kind
                prescriber_org.save()
                response = client.get(reverse("dashboard:index"))
                display_name = mapping.get(kind, "notre équipe")
                assertContains(response, f"est en cours de vérification par {display_name}.")

    @override_settings(TALLY_URL="http://tally.fake")
    def test_prescriber_other_kind_with_authorization_pending_dashboard_must_contain_tally_link(self, client):
        prescriber_org = prescribers_factories.PrescriberOrganizationFactory(
            kind=PrescriberOrganizationKind.OTHER,
            with_pending_authorization=True,
            with_membership=True,
        )

        prescriber = prescriber_org.members.first()
        client.force_login(prescriber)
        response = client.get(reverse("dashboard:index"))

        assertContains(
            response,
            f"http://tally.fake/r/wgDzz1?"
            f"idprescriber={prescriber_org.pk}"
            f"&iduser={prescriber.pk}"
            f"&source={settings.ITOU_ENVIRONMENT}",
        )

    @pytest.mark.parametrize(
        "field,data",
        [
            pytest.param("title", Title.M, id="title"),
            pytest.param("first_name", "John", id="first_name"),
            pytest.param("last_name", "Doe", id="last_name"),
            pytest.param("address_line_1", "1 rue du bac", id="address_line_1"),
            pytest.param("post_code", "59140", id="post_code"),
            pytest.param("city", "Dunkerque", id="city"),
        ],
    )
    def test_job_seeker_without_required_field_redirected(self, client, field, data):
        empty_field = {field: ""}
        user = JobSeekerFactory(with_address=True, **empty_field)
        client.force_login(user)

        response = client.get(reverse("dashboard:index"))
        assertRedirects(response, reverse("dashboard:edit_user_info"))

        setattr(user, field, data)
        with triggers.fake_context():
            user.save(update_fields=(field,))

        response = client.get(reverse("dashboard:index"))
        assert response.status_code == 200

    def test_staff_users(self, client, snapshot):
        # Not superuser, not in itou-admin
        staff_user = ItouStaffFactory()
        client.force_login(staff_user)
        response = client.get(reverse("dashboard:index"))
        assert pretty_indented(parse_response_to_soup(response, ".s-section")) == snapshot(name="partial")

        call_command("sync_group_and_perms")
        staff_user.groups.add(Group.objects.get(name="itou-admin"))
        response = client.get(reverse("dashboard:index"))
        assert pretty_indented(parse_response_to_soup(response, ".s-section")) == snapshot(name="full")

        staff_user.is_superuser = True
        staff_user.save()
        staff_user.groups.clear()
        response = client.get(reverse("dashboard:index"))
        assert pretty_indented(parse_response_to_soup(response, ".s-section")) == snapshot(name="full")

    def test_prescriber_pending_authorizations_count(self, client):
        user = dept_user()
        client.force_login(user)
        badge = '<span class="badge rounded-pill badge-xs bg-info-lighter text-info">{}</span>'

        get_dept_fixtures()  # 1 pending ODC in the department
        response = client.get(reverse("dashboard:index"))
        assertContains(response, badge.format(1), html=True)

        PrescriberOrganization.objects.filter(
            authorization_status=PrescriberAuthorizationStatus.NOT_SET, kind=PrescriberOrganizationKind.ODC
        ).update(authorization_status=PrescriberAuthorizationStatus.VALIDATED, is_brsa=True)
        response = client.get(reverse("dashboard:index"))
        assertContains(response, reverse("professionals_views:authorizations_list"))
        assertNotContains(response, "bg-info-lighter text-info")

    def test_institutional_pending_authorizations_count(self, client):
        user = ddets_iae_user()
        client.force_login(user)
        badge = '<span class="badge rounded-pill badge-xs bg-info-lighter text-info">{}</span>'

        get_ddets_iae_fixtures()  # 1 pending OHPD in the department
        response = client.get(reverse("dashboard:index"))
        assertContains(response, badge.format(1), html=True)

        PrescriberOrganization.objects.filter(
            authorization_status=PrescriberAuthorizationStatus.NOT_SET, kind=PrescriberOrganizationKind.OHPD
        ).update(authorization_status=PrescriberAuthorizationStatus.VALIDATED)
        response = client.get(reverse("dashboard:index"))
        assertContains(response, reverse("professionals_views:authorizations_list"))
        assertNotContains(response, "bg-info-lighter text-info")


@pytest.mark.parametrize(
    "factory,assertion",
    [
        pytest.param(partial(JobSeekerFactory, with_address=True), assertNotContains, id="JobSeeker"),
        pytest.param(EmployerFactory, assertNotContains, id="Employer"),
        pytest.param(LaborInspectorFactory, assertNotContains, id="LaborInspector"),
        pytest.param(
            partial(PrescriberFactory, membership__organization__authorized=False),
            assertNotContains,
            id="PrescriberWithOrganization",
        ),
        pytest.param(
            partial(PrescriberFactory, membership__organization__authorized=True),
            assertContains,
            id="AuthorizedPrescriber",
        ),
    ],
)
def test_prolongation_requests_access(client, factory, assertion):
    client.force_login(factory())
    response = client.get(reverse("dashboard:index"))
    assertion(response, "Prolongations de PASS IAE")
    assertion(response, reverse("approvals:prolongation_requests_list"))


def test_prolongation_requests_badge(client):
    prescriber = PrescriberFactory(membership__organization__authorized=True)
    ProlongationRequestFactory.create_batch(3, prescriber_organization=prescriber.prescriberorganization_set.first())

    client.force_login(prescriber)
    soup = parse_response_to_soup(
        client.get(reverse("dashboard:index")),
        f"""a[href^='{reverse("approvals:prolongation_requests_list")}'] + .badge""",
    )
    assert soup.text == "3"


def test_stalled_job_seekers_box(client):
    prescriber = PrescriberMembershipFactory(organization__authorized=True).user
    client.force_login(prescriber)
    JobApplicationFactory(
        sent_by_prescriber_alone=True,
        sender=prescriber,
        job_seeker__jobseeker_profile__is_stalled=True,
        with_job_seeker_assignment=True,
    )
    JobApplicationFactory(
        sent_by_prescriber_alone=True,
        sender=prescriber,
        job_seeker__jobseeker_profile__is_stalled=True,
        job_seeker__jobseeker_profile__is_not_stalled_anymore=True,
        with_job_seeker_assignment=True,
    )
    JobApplicationFactory(sent_by_prescriber_alone=True, sender=prescriber, with_job_seeker_assignment=True)

    response = client.get(reverse("dashboard:index"))
    assert response.context["stalled_job_seekers_count"] == 1
    assertContains(response, "<span>Usager sans solution</span>", count=1)
