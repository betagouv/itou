import pytest
from django.urls import reverse
from pytest_django.asserts import assertContains, assertNotContains

from itou.job_applications.enums import JobApplicationState
from tests.job_applications.factories import JobApplicationFactory


APPOINTMENTS_TAB_ID = ' id="appointments-tab"'
RDV_SERVICE_PUBLIC_TAB_MATOMO_OPTION = ' data-matomo-option="appointments-rdv-service-public"'
RDV_INSERTION_TAB_MATOMO_OPTION = ' data-matomo-option="appointments"'
RDV_INSERTION_INVITATIONS_ID = ' id="rdvi-invitation-requests"'
NO_EMAIL_TOOLTIP_TITLE = (
    ' data-bs-title="Vous ne pouvez pas proposer de rendez-vous : le candidat n’a pas d’adresse e-mail."'
)


class TestProposeAppointmentButton:
    @staticmethod
    def details_url(job_application):
        return reverse("apply:details_for_company", kwargs={"job_application_id": job_application.pk})

    @staticmethod
    def propose_form_action(job_application):
        url = reverse("rdv_service_public:propose_appointment", kwargs={"job_application_id": job_application.pk})
        return f' action="{url}"'

    @pytest.mark.parametrize("state", [JobApplicationState.NEW, JobApplicationState.ACCEPTED])
    def test_buttons(self, client, state):
        job_application = JobApplicationFactory(
            to_company__allow_rdv_service_public=True,
            sent_by_authorized_prescriber=True,
            state=state,
        )
        client.force_login(job_application.to_company.members.get())

        response = client.get(self.details_url(job_application))
        assertContains(response, APPOINTMENTS_TAB_ID)
        assertContains(response, RDV_SERVICE_PUBLIC_TAB_MATOMO_OPTION)
        assertNotContains(response, RDV_INSERTION_TAB_MATOMO_OPTION)
        # In the actions bar and in the appointments tab
        assertContains(response, self.propose_form_action(job_application), count=2)
        assertContains(
            response, "Cette candidature vous intéresse ? Proposez un entretien ou une réunion d’information."
        )
        assertNotContains(response, RDV_INSERTION_INVITATIONS_ID)

    def test_job_seeker_without_email(self, client):
        job_application = JobApplicationFactory(
            to_company__allow_rdv_service_public=True,
            sent_by_authorized_prescriber=True,
            job_seeker__email=None,
        )
        client.force_login(job_application.to_company.members.get())

        response = client.get(self.details_url(job_application))
        assertNotContains(response, self.propose_form_action(job_application))
        assertContains(response, NO_EMAIL_TOOLTIP_TITLE, count=2)

    def test_company_not_allowed(self, client):
        job_application = JobApplicationFactory(sent_by_authorized_prescriber=True)
        client.force_login(job_application.to_company.members.get())

        response = client.get(self.details_url(job_application))
        assertNotContains(response, APPOINTMENTS_TAB_ID)
        assertNotContains(response, self.propose_form_action(job_application))

    def test_rdv_insertion_experiment(self, client):
        job_application = JobApplicationFactory(
            to_company__rdv_solidarites_id=1234,
            sent_by_authorized_prescriber=True,
        )
        client.force_login(job_application.to_company.members.get())

        response = client.get(self.details_url(job_application))
        assertContains(response, RDV_INSERTION_INVITATIONS_ID)
        assertContains(response, RDV_INSERTION_TAB_MATOMO_OPTION)
        assertNotContains(response, RDV_SERVICE_PUBLIC_TAB_MATOMO_OPTION)
        assertNotContains(response, self.propose_form_action(job_application))
