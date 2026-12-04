import datetime
from functools import partial

import pytest
from django.contrib import messages
from django.urls import reverse
from freezegun import freeze_time
from pytest_django.asserts import assertContains, assertMessages, assertNotContains, assertRedirects

from itou.companies.models import ProSupportReportRequest
from itou.users.enums import ActionKind
from itou.users.models import JobSeekerAssignment
from tests.approvals.factories import ApprovalFactory
from tests.companies.factories import (
    CompanyMembershipFactory,
    ContractFactory,
    ProSupportReportFactory,
    ProSupportReportRequestFactory,
)
from tests.prescribers.factories import PrescriberMembershipFactory
from tests.users.factories import EmployerFactory, JobSeekerAssignmentFactory, JobSeekerFactory, PrescriberFactory


def end_of_journey_contract(end_date=datetime.date(2026, 1, 25)):
    contract = ContractFactory(start_date=datetime.date(2025, 6, 1), end_date=end_date)
    ApprovalFactory(user=contract.job_seeker, start_at=contract.start_date, end_at=datetime.date(2026, 6, 1))
    return contract


def following_authorized_prescriber(job_seeker):
    prescriber = PrescriberFactory(membership__organization__authorized=True)
    JobSeekerAssignmentFactory(
        job_seeker=job_seeker,
        professional=prescriber,
        prescriber_organization=prescriber.prescriberorganization_set.get(),
    )
    return prescriber


def request_url(job_seeker):
    return reverse("job_seekers_views:request_pro_support_report", kwargs={"public_id": job_seeker.public_id})


def details_url(job_seeker):
    return reverse("job_seekers_views:details", kwargs={"public_id": job_seeker.public_id})


@freeze_time("2026-01-15")
class TestRequestProSupportReport:
    @pytest.mark.parametrize(
        "end_date",
        [datetime.date(2026, 1, 25), datetime.date(2026, 1, 5)],
        ids=["contract_ending_soon", "contract_ended"],
    )
    @pytest.mark.parametrize(
        "followed_by_colleague", [False, True], ids=["followed_by_sender", "followed_by_colleague"]
    )
    def test_request(self, client, mailoutbox, end_date, followed_by_colleague):
        contract = end_of_journey_contract(end_date)
        admins = {CompanyMembershipFactory(company=contract.company, is_admin=True).user for _ in range(2)}
        prescriber = PrescriberFactory(membership__organization__authorized=True)
        organization = prescriber.prescriberorganization_set.get()
        JobSeekerAssignmentFactory(
            job_seeker=contract.job_seeker,
            professional=PrescriberMembershipFactory(organization=organization).user
            if followed_by_colleague
            else prescriber,
            prescriber_organization=organization,
        )
        client.force_login(prescriber)

        # Back to the card, which keeps its own way back to the list.
        card_url = reverse(
            "job_seekers_views:details",
            kwargs={"public_id": contract.job_seeker.public_id},
            query={"back_url": reverse("job_seekers_views:list", query={"end_of_journey": "on"})},
        )
        response = client.post(request_url(contract.job_seeker), query_params={"back_url": card_url})
        assertRedirects(response, card_url, fetch_redirect_response=False)
        assertMessages(
            response,
            [
                messages.Message(
                    messages.SUCCESS,
                    f"Demande envoyée||Demande de bilan envoyée à {contract.company.display_name}.",
                    extra_tags="toast",
                )
            ],
        )
        report_request = ProSupportReportRequest.objects.get()
        assert report_request.sender == prescriber
        assert report_request.sender_prescriber_organization == organization
        assert report_request.contract == contract
        assert report_request.contract_end_date == end_date
        # Each contact of the SIAE receives the request.
        assert sorted(email.to for email in mailoutbox) == sorted([admin.email] for admin in admins)
        # The request is a support action of the sender.
        assignment = JobSeekerAssignment.objects.get(professional=prescriber)
        assert assignment.last_action_kind == ActionKind.REQUEST_REPORT
        assert assignment.last_action_at == datetime.datetime(2026, 1, 15, tzinfo=datetime.UTC)

    @pytest.mark.parametrize(
        "days_after_contract_end_date,expected_requests_count",
        [(0, 1), (10, 1), (-10, 2)],
        ids=["same_end_date", "contract_end_date_brought_forward", "contract_renewed"],
    )
    def test_request_once_per_end_date(
        self, client, mailoutbox, days_after_contract_end_date, expected_requests_count
    ):
        contract = end_of_journey_contract()
        CompanyMembershipFactory(company=contract.company, is_admin=True)
        ProSupportReportRequestFactory(
            contract=contract,
            contract_end_date=contract.end_date + datetime.timedelta(days=days_after_contract_end_date),
        )
        # Whoever the authorized prescriber.
        client.force_login(following_authorized_prescriber(contract.job_seeker))

        response = client.post(request_url(contract.job_seeker))
        assertRedirects(response, details_url(contract.job_seeker), fetch_redirect_response=False)
        assert ProSupportReportRequest.objects.count() == expected_requests_count
        assert len(mailoutbox) == expected_requests_count - 1

    def test_request_after_renewal_of_a_contract_with_report(self, client, mailoutbox):
        contract = end_of_journey_contract()
        CompanyMembershipFactory(company=contract.company, is_admin=True)
        ProSupportReportFactory(contract=contract, contract_end_date=contract.end_date - datetime.timedelta(days=30))
        client.force_login(following_authorized_prescriber(contract.job_seeker))

        response = client.post(request_url(contract.job_seeker))
        assertRedirects(response, details_url(contract.job_seeker), fetch_redirect_response=False)
        assert ProSupportReportRequest.objects.get().contract_end_date == contract.end_date
        assert len(mailoutbox) == 1

    def test_request_after_a_request_on_a_previous_contract(self, client, mailoutbox):
        previous_contract = end_of_journey_contract(datetime.date(2026, 1, 5))
        ProSupportReportRequestFactory(contract=previous_contract, contract_end_date=previous_contract.end_date)
        # Hired by another SIAE since.
        contract = ContractFactory(
            job_seeker=previous_contract.job_seeker,
            start_date=datetime.date(2026, 1, 6),
            end_date=datetime.date(2026, 1, 25),
        )
        CompanyMembershipFactory(company=contract.company, is_admin=True)
        client.force_login(following_authorized_prescriber(contract.job_seeker))

        response = client.post(request_url(contract.job_seeker))
        assertRedirects(response, details_url(contract.job_seeker), fetch_redirect_response=False)
        assert ProSupportReportRequest.objects.filter(contract=contract).exists()
        assert len(mailoutbox) == 1

    @pytest.mark.parametrize(
        "contract_kwargs,with_contact,with_report",
        [
            pytest.param({}, False, False, id="no_contact"),
            pytest.param({}, True, True, id="report_filled"),
            pytest.param({"end_date": datetime.date(2026, 6, 1)}, True, False, id="not_at_end_of_journey"),
        ],
    )
    def test_not_found(self, client, mailoutbox, contract_kwargs, with_contact, with_report):
        contract = end_of_journey_contract(**contract_kwargs)
        if with_contact:
            CompanyMembershipFactory(company=contract.company, is_admin=True)
        if with_report:
            ProSupportReportFactory(contract=contract)
        client.force_login(following_authorized_prescriber(contract.job_seeker))

        response = client.post(request_url(contract.job_seeker))
        assert response.status_code == 404
        assert not ProSupportReportRequest.objects.exists()
        assert mailoutbox == []

    @pytest.mark.parametrize(
        "other_contract_end_date",
        [None, datetime.date(2026, 6, 1)],
        ids=["without_end_date", "ending_later"],
    )
    def test_not_found_when_another_contract_ends_later(self, client, mailoutbox, other_contract_end_date):
        contract = end_of_journey_contract()
        CompanyMembershipFactory(company=contract.company, is_admin=True)
        ContractFactory(
            job_seeker=contract.job_seeker, start_date=datetime.date(2026, 1, 10), end_date=other_contract_end_date
        )
        client.force_login(following_authorized_prescriber(contract.job_seeker))

        response = client.post(request_url(contract.job_seeker))
        assert response.status_code == 404
        assert not ProSupportReportRequest.objects.exists()
        assert mailoutbox == []

    def test_not_found_when_the_organization_does_not_follow_the_job_seeker(self, client, mailoutbox):
        contract = end_of_journey_contract()
        CompanyMembershipFactory(company=contract.company, is_admin=True)
        client.force_login(PrescriberFactory(membership__organization__authorized=True))

        response = client.post(request_url(contract.job_seeker))
        assert response.status_code == 404
        assert not ProSupportReportRequest.objects.exists()
        assert mailoutbox == []

    @pytest.mark.parametrize(
        "user_factory",
        [
            PrescriberFactory,
            partial(EmployerFactory, membership__company__subject_to_iae_rules=True),
            JobSeekerFactory,
        ],
        ids=["prescriber", "employer", "job_seeker"],
    )
    def test_access(self, client, user_factory):
        contract = end_of_journey_contract()
        CompanyMembershipFactory(company=contract.company, is_admin=True)
        client.force_login(user_factory())

        response = client.post(request_url(contract.job_seeker))
        assert response.status_code == 403
        assert not ProSupportReportRequest.objects.exists()


@freeze_time("2026-01-15")
class TestRequestButtonOnJobSeekerCard:
    BANNER_TITLE = "Ce bénéficiaire arrive en fin de contrat de travail"
    NO_CONTACT_TOOLTIP = "Vous ne pouvez pas demander de bilan\xa0: nous n’avons pas de contact pour cette structure."

    def test_button(self, client):
        contract = end_of_journey_contract()
        CompanyMembershipFactory(company=contract.company, is_admin=True)
        client.force_login(following_authorized_prescriber(contract.job_seeker))

        response = client.get(details_url(contract.job_seeker))
        assertContains(response, self.BANNER_TITLE)
        form_url = f"{request_url(contract.job_seeker)}?back_url={details_url(contract.job_seeker)}"
        assertContains(response, f'action="{form_url}"')
        assertNotContains(response, self.NO_CONTACT_TOOLTIP)

    def test_no_banner_when_the_organization_does_not_follow_the_job_seeker(self, client):
        contract = end_of_journey_contract()
        CompanyMembershipFactory(company=contract.company, is_admin=True)
        client.force_login(PrescriberFactory(membership__organization__authorized=True))

        response = client.get(details_url(contract.job_seeker))
        assertNotContains(response, self.BANNER_TITLE)
        assertNotContains(response, request_url(contract.job_seeker))

    @pytest.mark.parametrize(
        "other_contract_end_date",
        [None, datetime.date(2026, 6, 1)],
        ids=["without_end_date", "ending_later"],
    )
    def test_no_banner_when_another_contract_ends_later(self, client, other_contract_end_date):
        contract = end_of_journey_contract()
        CompanyMembershipFactory(company=contract.company, is_admin=True)
        ContractFactory(
            job_seeker=contract.job_seeker, start_date=datetime.date(2026, 1, 10), end_date=other_contract_end_date
        )
        client.force_login(following_authorized_prescriber(contract.job_seeker))

        response = client.get(details_url(contract.job_seeker))
        assertNotContains(response, self.BANNER_TITLE)
        assertNotContains(response, request_url(contract.job_seeker))

    def test_button_without_contact(self, client):
        contract = end_of_journey_contract()
        client.force_login(following_authorized_prescriber(contract.job_seeker))

        response = client.get(details_url(contract.job_seeker))
        assertContains(response, self.NO_CONTACT_TOOLTIP)
        assertNotContains(response, request_url(contract.job_seeker))

    @pytest.mark.parametrize(
        "days_after_contract_end_date,request_sent",
        [(0, True), (10, True), (-10, False)],
        ids=["same_end_date", "contract_end_date_brought_forward", "contract_renewed"],
    )
    def test_request_sent(self, client, days_after_contract_end_date, request_sent):
        contract = end_of_journey_contract()
        CompanyMembershipFactory(company=contract.company, is_admin=True)
        ProSupportReportRequestFactory(
            contract=contract,
            contract_end_date=contract.end_date + datetime.timedelta(days=days_after_contract_end_date),
            created_at=datetime.datetime(2026, 1, 10, 12, tzinfo=datetime.UTC),
        )
        # Whoever the authorized prescriber.
        client.force_login(following_authorized_prescriber(contract.job_seeker))

        response = client.get(details_url(contract.job_seeker))
        assertContains(response, "Demande envoyée le 10/01/2026", count=int(request_sent))
        assertContains(response, request_url(contract.job_seeker), count=int(not request_sent))
