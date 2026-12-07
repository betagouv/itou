from urllib.parse import quote

from dateutil.relativedelta import relativedelta
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from itoutils.urls import add_url_params
from pytest_django.asserts import assertContains, assertRedirects

from itou.companies.enums import CompanyKind
from itou.eligibility.models import EligibilityDiagnosis
from itou.job_applications.enums import SenderKind
from itou.job_applications.models import JobApplication, JobApplicationState
from itou.www.apply.views.submit_views import APPLY_SESSION_KIND
from tests.cities.factories import create_city_guerande
from tests.companies.factories import CompanyFactory, JobDescriptionFactory
from tests.job_applications.factories import JobApplicationFactory
from tests.users.factories import JobSeekerFactory, PrescriberFactory
from tests.utils.testing import get_session_name, parse_response_to_soup, pretty_indented


class TestApplyAsPrescriber:
    JOB_SEEKER_INPUT_MARKUP = '<input type="hidden" name="job_seeker_public_id" value="%s">'

    @freeze_time("2025-04-03 10:03")
    def test_apply_as_prescriber(self, client, snapshot):
        guerande = create_city_guerande()
        guerande_company = CompanyFactory(
            for_snapshot=True,
            romes=("N1101", "N1105"),
            department="44",
            coords=guerande.coords,
            post_code="44350",
            kind=CompanyKind.AI,
            with_membership=True,
            with_jobs=True,
        )
        JobDescriptionFactory(company=guerande_company, location=guerande)
        prescriber = PrescriberFactory(membership__organization__authorized=True)
        job_seeker = JobSeekerFactory(
            first_name="Alain",
            last_name="Zorro",
            public_id="11111111-2222-3333-4444-555566667777",
            jobseeker_profile__with_education_level_above_cap_bep=True,  # Avoid auto-filled criteria
            jobseeker_profile__birthdate=timezone.localdate() - relativedelta(years=30),  # Avoid auto-filled criteria
            created_by=prescriber,
            with_job_seeker_assignment=True,
        )
        # This is to have a job seeker in "Mes usagers" (job_seekers_views:list)
        JobApplicationFactory(sent_by_prescriber_alone=True, job_seeker=job_seeker, sender=prescriber)

        client.force_login(prescriber)

        # Entry point: job seekers list
        # ----------------------------------------------------------------------

        response = client.get(reverse("job_seekers_views:list"))
        next_url = f"{reverse('search:employers_results')}?job_seeker_public_id={job_seeker.public_id}"
        assertContains(
            response,
            f"""
            <a class="btn btn-sm btn-secondary btn-ico-only"
                data-bs-toggle="tooltip"
                data-bs-title="Postuler pour cet usager"
                data-matomo-event="true" data-matomo-category="candidature" data-matomo-action="clic"
                data-matomo-option="postuler-pour-ce-candidat"
                href="{next_url}">
                <i class="ri-draft-line" aria-label="Postuler pour ZORRO Alain">
                </i>
            </a>
            """,
            html=True,
        )

        # Alternative entry point: job seeker details
        # ----------------------------------------------------------------------

        response = client.get(reverse("job_seekers_views:details", kwargs={"public_id": job_seeker.public_id}))
        assertContains(
            response,
            (
                f"""
                <a href="{next_url}"
                    class="btn btn-lg btn-primary btn-ico"
                    data-matomo-event="true" data-matomo-category="candidature"
                    data-matomo-action="clic"
                    data-matomo-option="postuler-pour-ce-candidat">
                    <i class="ri-draft-line fw-medium" aria-hidden="true"></i>
                    <span>Postuler pour cet usager</span>
                </a>
                """
            ),
            html=True,
        )

        # Step search company
        # ----------------------------------------------------------------------

        response = client.get(add_url_params(next_url, {"city": guerande.slug}))
        assertContains(response, "Vous postulez actuellement pour ZORRO Alain")

        # Has link to company card with job_seeker public_id
        company_url_with_job_seeker_id = (
            f"{guerande_company.get_card_url()}?job_seeker_public_id={job_seeker.public_id}"
            f"&amp;back_url={quote(response.wsgi_request.get_full_path())}"
        )
        assertContains(
            response,
            company_url_with_job_seeker_id,
        )
        # Two hidden inputs: next to city input and next to structure select
        assertContains(response, self.JOB_SEEKER_INPUT_MARKUP % job_seeker.public_id, html=True, count=2)

        # Step apply to company
        # ----------------------------------------------------------------------

        apply_company_url = (
            reverse("apply:start", kwargs={"company_pk": guerande_company.pk})
            + f"?job_seeker_public_id={job_seeker.public_id}"
        )

        # Check previous applications if there are any
        previous_jobapp = JobApplicationFactory(
            job_seeker=job_seeker,
            to_company=guerande_company,
            sent_by_job_seeker=True,
        )
        response = client.get(apply_company_url)
        apply_session_name = get_session_name(client.session, APPLY_SESSION_KIND)

        next_url = reverse("apply:step_check_prev_applications", kwargs={"session_uuid": apply_session_name})
        assertRedirects(response, next_url)

        # Cannot continue if the job application was sent in the last 24 hours
        response = client.get(reverse("apply:application_jobs", kwargs={"session_uuid": apply_session_name}))
        assert response.status_code == 403

        previous_jobapp.created_at = timezone.now() - relativedelta(days=7)
        previous_jobapp.save()

        # Session needs to be recreated after it was deleted by trying to access the jobs view
        response = client.get(apply_company_url)
        new_apply_session_name = get_session_name(client.session, APPLY_SESSION_KIND)
        assert new_apply_session_name != apply_session_name

        next_url = reverse("apply:step_check_prev_applications", kwargs={"session_uuid": new_apply_session_name})
        assertRedirects(response, next_url)

        # Can still proceed if the job application was sent more than 24 hours ago
        response = client.get(reverse("apply:application_jobs", kwargs={"session_uuid": new_apply_session_name}))
        assert response.status_code == 200

        previous_jobapp.delete()

        response = client.get(apply_company_url, follow=True)
        apply_session_name = get_session_name(client.session, APPLY_SESSION_KIND, ignore=[new_apply_session_name])

        next_url = reverse("apply:application_jobs", kwargs={"session_uuid": apply_session_name})
        assertRedirects(response, next_url)

        # Step apply to job
        # ----------------------------------------------------------------------

        response = client.get(next_url)
        assert response.status_code == 200

        selected_job = guerande_company.job_description_through.first()
        response = client.post(next_url, data={"selected_jobs": [selected_job.pk]})

        assert client.session[apply_session_name] == {
            "company_pk": guerande_company.pk,
            "selected_jobs": [selected_job.pk],
            "reset_url": reverse("dashboard:index"),
            "job_seeker_public_id": job_seeker.public_id,
        }

        next_url = reverse("apply:application_iae_eligibility", kwargs={"session_uuid": apply_session_name})
        assertRedirects(response, next_url)

        # Step application's eligibility
        # ----------------------------------------------------------------------
        response = client.get(next_url)
        assert pretty_indented(
            parse_response_to_soup(
                response,
                "#main",
                replace_in_attr=[
                    ("href", apply_session_name, "[Session UUID]"),
                    ("href", f"/company/{guerande_company.pk}", "company/[PK of Company]"),
                ],
            )
        ) == snapshot(name="eligibility_step")

        # job seeker is getting RSA
        response = client.post(next_url, {"level_1_1": True})

        assert EligibilityDiagnosis.objects.has_considered_valid(job_seeker, for_siae=guerande_company)
        next_url = reverse("apply:application_barriers", kwargs={"session_uuid": apply_session_name})
        assertRedirects(response, next_url)

        # Peripheral barriers: none identified.
        response = client.post(next_url)

        next_url = reverse("apply:application_resume", kwargs={"session_uuid": apply_session_name})
        assertRedirects(response, next_url)

        # Step application's resume.
        # ----------------------------------------------------------------------

        response = client.get(next_url)
        assertContains(response, "Envoyer la candidature")

        response = client.post(
            next_url,
            data={
                "message": "Lorem ipsum dolor sit amet, consectetur adipiscing elit.",
            },
        )

        job_application = JobApplication.objects.get(sender=prescriber, to_company=guerande_company)
        assert job_application.job_seeker == job_seeker
        assert job_application.sender_kind == SenderKind.PRESCRIBER
        assert job_application.sender_company is None
        assert job_application.sender_prescriber_organization == prescriber.prescriberorganization_set.first()
        assert job_application.state == JobApplicationState.NEW
        assert job_application.message == "Lorem ipsum dolor sit amet, consectetur adipiscing elit."
        assert job_application.selected_jobs.get() == selected_job

        assert apply_session_name not in client.session

        next_url = reverse("apply:application_end", kwargs={"application_pk": job_application.pk})
        assertRedirects(response, next_url)

    def test_apply_as_prescriber_without_seeing_personal_info(self, client):
        guerande = create_city_guerande()
        guerande_company = CompanyFactory(
            romes=("N1101", "N1105"),
            department="44",
            coords=guerande.coords,
            post_code="44350",
            kind=CompanyKind.AI,
            with_membership=True,
            with_jobs=True,
        )
        JobDescriptionFactory(company=guerande_company, location=guerande)
        prescriber = PrescriberFactory(membership__organization__authorized=False)
        job_seeker = JobSeekerFactory(
            first_name="Alain",
            last_name="Zorro",
            public_id="11111111-2222-3333-4444-555566667777",
        )
        # This is to have a job seeker in "Mes usagers" (job_seekers_views:list)
        JobApplicationFactory(
            sent_by_prescriber_alone=True,
            job_seeker=job_seeker,
            sender=prescriber,
            with_job_seeker_assignment=True,
        )

        client.force_login(prescriber)

        # Entry point: job seekers list
        # ----------------------------------------------------------------------

        response = client.get(reverse("job_seekers_views:list"))
        next_url = f"{reverse('search:employers_results')}?job_seeker_public_id={job_seeker.public_id}"
        assertContains(response, "Z… A…")
        assertContains(
            response,
            f"""
            <a class="btn btn-sm btn-secondary btn-ico-only"
                data-bs-toggle="tooltip"
                data-bs-title="Postuler pour cet usager"
                data-matomo-event="true" data-matomo-category="candidature" data-matomo-action="clic"
                data-matomo-option="postuler-pour-ce-candidat"
                href="{next_url}">
                <i class="ri-draft-line" aria-label="Postuler pour Z… A…"></i>
            </a>
            """,
            html=True,
        )

        # Alternative entry point: job seeker details
        # ----------------------------------------------------------------------

        response = client.get(reverse("job_seekers_views:details", kwargs={"public_id": job_seeker.public_id}))
        assertContains(response, "Z… A…")
        assertContains(
            response,
            (
                f"""
                <a href="{next_url}"
                    class="btn btn-lg btn-primary btn-ico"
                    data-matomo-event="true" data-matomo-category="candidature" data-matomo-action="clic"
                    data-matomo-option="postuler-pour-ce-candidat">
                    <i class="ri-draft-line fw-medium" aria-hidden="true"></i>
                    <span>Postuler pour cet usager</span>
                </a>
                """
            ),
            html=True,
        )

        # Step search company
        # ----------------------------------------------------------------------

        response = client.get(add_url_params(next_url, {"city": guerande.slug}))
        assertContains(response, "Vous postulez actuellement pour Z… A…")

        # Has link to company card with job_seeker public_id
        company_url_with_job_seeker_id = (
            f"{guerande_company.get_card_url()}?job_seeker_public_id={job_seeker.public_id}"
            f"&amp;back_url={quote(response.wsgi_request.get_full_path())}"
        )
        assertContains(
            response,
            company_url_with_job_seeker_id,
        )
        # Two hidden inputs: next to city input and next to structure select
        assertContains(response, self.JOB_SEEKER_INPUT_MARKUP % job_seeker.public_id, html=True, count=2)

        # Step apply to company
        # ----------------------------------------------------------------------

        apply_company_url = (
            reverse("apply:start", kwargs={"company_pk": guerande_company.pk})
            + f"?job_seeker_public_id={job_seeker.public_id}"
        )

        # Check previous applications if there are any
        previous_jobapp = JobApplicationFactory(
            job_seeker=job_seeker,
            to_company=guerande_company,
            sent_by_job_seeker=True,
        )
        response = client.get(apply_company_url)
        apply_session_name = get_session_name(client.session, APPLY_SESSION_KIND)

        next_url = reverse("apply:step_check_prev_applications", kwargs={"session_uuid": apply_session_name})
        assertRedirects(response, next_url)

        # Cannot continue if the job application was sent in the last 24 hours
        response = client.get(reverse("apply:application_jobs", kwargs={"session_uuid": apply_session_name}))
        assert response.status_code == 403

        previous_jobapp.created_at = timezone.now() - relativedelta(days=7)
        previous_jobapp.save()

        # Session needs to be recreated after it was deleted by trying to access the jobs view
        response = client.get(apply_company_url)
        new_apply_session_name = get_session_name(client.session, APPLY_SESSION_KIND)
        assert new_apply_session_name != apply_session_name

        next_url = reverse("apply:step_check_prev_applications", kwargs={"session_uuid": new_apply_session_name})
        assertRedirects(response, next_url)

        # Can still proceed if the job application was sent more than 24 hours ago
        response = client.get(reverse("apply:application_jobs", kwargs={"session_uuid": new_apply_session_name}))
        assert response.status_code == 200

        previous_jobapp.delete()

        response = client.get(apply_company_url, follow=True)
        apply_session_name = get_session_name(client.session, APPLY_SESSION_KIND, ignore=[new_apply_session_name])

        next_url = reverse("apply:application_jobs", kwargs={"session_uuid": apply_session_name})
        assertRedirects(response, next_url)

        # Step apply to job
        # ----------------------------------------------------------------------

        response = client.get(next_url)
        assert response.status_code == 200

        selected_job = guerande_company.job_description_through.first()
        response = client.post(next_url, data={"selected_jobs": [selected_job.pk]})

        assert client.session[apply_session_name] == {
            "company_pk": guerande_company.pk,
            "selected_jobs": [selected_job.pk],
            "reset_url": reverse("dashboard:index"),
            "job_seeker_public_id": job_seeker.public_id,
        }

        next_url = reverse("apply:application_resume", kwargs={"session_uuid": apply_session_name})
        assertRedirects(response, next_url)

        # Step application's resume (eligibility step is skipped as the user is not a authorized prescriber)
        # ----------------------------------------------------------------------

        response = client.get(next_url)
        assertContains(response, "Envoyer la candidature")

        response = client.post(
            next_url,
            data={
                "message": "Lorem ipsum dolor sit amet, consectetur adipiscing elit.",
            },
        )

        job_application = JobApplication.objects.get(sender=prescriber, to_company=guerande_company)
        assert job_application.job_seeker == job_seeker
        assert job_application.sender_kind == SenderKind.PRESCRIBER
        assert job_application.sender_company is None
        assert job_application.sender_prescriber_organization == prescriber.prescriberorganization_set.first()
        assert job_application.state == JobApplicationState.NEW
        assert job_application.message == "Lorem ipsum dolor sit amet, consectetur adipiscing elit."
        assert job_application.selected_jobs.get() == selected_job

        assert apply_session_name not in client.session

        next_url = reverse("apply:application_end", kwargs={"application_pk": job_application.pk})
        assertRedirects(response, next_url)

    def test_cannot_apply_as_prescriber_with_incorrect_public_id(self, client):
        company = CompanyFactory(with_membership=True, with_jobs=True)
        job_description = JobDescriptionFactory(company=company)
        prescriber = PrescriberFactory(membership__organization__authorized=True)

        client.force_login(prescriber)

        # Step apply to company
        # ----------------------------------------------------------------------

        apply_company_url_incorrect_uuid = (
            reverse("apply:start", kwargs={"company_pk": company.pk}) + "?job_seeker_public_id=123"
        )
        response = client.get(apply_company_url_incorrect_uuid)
        assert response.status_code == 404

        # Step apply to job
        # ----------------------------------------------------------------------

        apply_job_description_url_incorrect_uuid = (
            reverse("apply:start", kwargs={"company_pk": company.pk})
            + f"?job_description_id={job_description.pk}&job_seeker_public_id=123"
        )

        response = client.get(apply_job_description_url_incorrect_uuid)
        assert response.status_code == 404


class TestApplyAsCompany:
    """As an employer, I can apply for a job seeker in another company"""

    def test_apply_as_company(self, client):
        guerande = create_city_guerande()
        guerande_company = CompanyFactory(
            romes=("N1101", "N1105"),
            department="44",
            coords=guerande.coords,
            post_code="44350",
            kind=CompanyKind.ETTI,
            with_membership=True,
            with_jobs=True,
        )
        other_company = CompanyFactory(
            romes=("N1101", "N1105"),
            department="44",
            coords=guerande.coords,
            post_code="44350",
            kind=CompanyKind.ETTI,
            with_membership=True,
            with_jobs=True,
        )
        JobDescriptionFactory(company=other_company, location=guerande)
        employer = guerande_company.members.first()
        job_seeker = JobSeekerFactory(
            first_name="Alain",
            last_name="Zorro",
            public_id="11111111-2222-3333-4444-555566667777",
        )

        client.force_login(employer)

        # Entry point: job seeker details
        # ----------------------------------------------------------------------

        response = client.get(reverse("job_seekers_views:details", kwargs={"public_id": job_seeker.public_id}))
        next_url = f"{reverse('search:employers_results')}?job_seeker_public_id={job_seeker.public_id}"
        assertContains(
            response,
            (
                f"""
                <a href="{next_url}"
                    class="btn btn-lg btn-primary btn-ico"
                    data-matomo-event="true" data-matomo-category="candidature" data-matomo-action="clic"
                    data-matomo-option="postuler-pour-ce-candidat">
                    <i class="ri-draft-line fw-medium" aria-hidden="true"></i>
                    <span>Postuler pour cet usager</span>
                </a>
                """
            ),
            html=True,
        )

        # Step search company
        # ----------------------------------------------------------------------

        response = client.get(add_url_params(next_url, {"city": guerande.slug}))
        assertContains(response, "Vous postulez actuellement pour ZORRO Alain")

        # Has link to company card with job_seeker public_id
        company_url_with_job_seeker_id = (
            f"{other_company.get_card_url()}?job_seeker_public_id={job_seeker.public_id}"
            f"&amp;back_url={quote(response.wsgi_request.get_full_path())}"
        )
        assertContains(
            response,
            company_url_with_job_seeker_id,
        )

        # Step apply to company
        # ----------------------------------------------------------------------

        apply_company_url = (
            reverse("apply:start", kwargs={"company_pk": other_company.pk})
            + f"?job_seeker_public_id={job_seeker.public_id}"
        )

        # Check previous applications if there are any
        previous_jobapp = JobApplicationFactory(
            job_seeker=job_seeker,
            to_company=other_company,
            sent_by_job_seeker=True,
        )
        response = client.get(apply_company_url)
        apply_session_name = get_session_name(client.session, APPLY_SESSION_KIND)

        next_url = reverse("apply:step_check_prev_applications", kwargs={"session_uuid": apply_session_name})
        assertRedirects(response, next_url)

        # Cannot continue if the job application was sent in the last 24 hours
        response = client.get(reverse("apply:application_jobs", kwargs={"session_uuid": apply_session_name}))
        assert response.status_code == 403

        previous_jobapp.created_at = timezone.now() - relativedelta(days=7)
        previous_jobapp.save()

        # Session needs to be recreated after it was deleted by trying to access the jobs view
        response = client.get(apply_company_url)
        new_apply_session_name = get_session_name(client.session, APPLY_SESSION_KIND)
        assert new_apply_session_name != apply_session_name

        next_url = reverse("apply:step_check_prev_applications", kwargs={"session_uuid": new_apply_session_name})
        assertRedirects(response, next_url)

        # Can still proceed if the job application was sent more than 24 hours ago
        response = client.get(reverse("apply:application_jobs", kwargs={"session_uuid": new_apply_session_name}))
        assert response.status_code == 200

        previous_jobapp.delete()

        response = client.get(apply_company_url, follow=True)
        apply_session_name = get_session_name(client.session, APPLY_SESSION_KIND, ignore=[new_apply_session_name])

        next_url = reverse("apply:application_jobs", kwargs={"session_uuid": apply_session_name})
        assertRedirects(response, next_url)

        # Step application's jobs.
        # ----------------------------------------------------------------------

        response = client.get(next_url)
        assert response.status_code == 200

        selected_job = other_company.job_description_through.first()
        response = client.post(next_url, data={"selected_jobs": [selected_job.pk]})

        assert client.session[apply_session_name] == {
            "company_pk": other_company.pk,
            "selected_jobs": [selected_job.pk],
            "reset_url": reverse("dashboard:index"),
            "job_seeker_public_id": job_seeker.public_id,
        }

        next_url = reverse("apply:application_resume", kwargs={"session_uuid": apply_session_name})
        assertRedirects(response, next_url)

        # Step application's resume (eligibility step is skipped as the user is not a authorized prescriber)
        # ----------------------------------------------------------------------

        response = client.get(next_url)

        response = client.post(
            next_url,
            data={
                "message": "Lorem ipsum dolor sit amet, consectetur adipiscing elit.",
            },
        )

        job_application = JobApplication.objects.get(sender=employer, to_company=other_company)
        assert job_application.job_seeker == job_seeker
        assert job_application.sender_kind == SenderKind.EMPLOYER
        assert job_application.sender_company == guerande_company
        assert job_application.sender_prescriber_organization is None
        assert job_application.state == JobApplicationState.NEW
        assert job_application.message == "Lorem ipsum dolor sit amet, consectetur adipiscing elit."
        assert job_application.selected_jobs.get() == selected_job

        assert apply_session_name not in client.session

        next_url = reverse("apply:application_end", kwargs={"application_pk": job_application.pk})
        assertRedirects(response, next_url)

    def test_cannot_apply_as_company_with_incorrect_public_id(self, client):
        company = CompanyFactory(with_membership=True, with_jobs=True)
        other_company = CompanyFactory(with_membership=True, with_jobs=True)
        employer = company.members.first()
        job_description = JobDescriptionFactory(company=other_company)

        client.force_login(employer)

        # Step apply to company
        # ----------------------------------------------------------------------

        apply_company_url_incorrect_uuid = (
            reverse("apply:start", kwargs={"company_pk": other_company.pk}) + "?job_seeker_public_id=123"
        )
        response = client.get(apply_company_url_incorrect_uuid)
        assert response.status_code == 404

        # Step apply to job
        # ----------------------------------------------------------------------

        apply_job_description_url_incorrect_uuid = (
            reverse("apply:start", kwargs={"company_pk": other_company.pk})
            + f"?job_description_id={job_description.pk}&job_seeker_public_id=123"
        )

        response = client.get(apply_job_description_url_incorrect_uuid)
        assert response.status_code == 404


class TestApplyAsJobSeeker:
    def test_cannot_apply_as_job_seeker_for_someone_else(self, client):
        company = CompanyFactory(with_membership=True, with_jobs=True)
        job_description = JobDescriptionFactory(company=company)
        job_seeker = JobSeekerFactory()
        other_job_seeker = JobSeekerFactory()

        client.force_login(job_seeker)

        def _check_job_seeker_info_url(session_uuid):
            return reverse("job_seekers_views:check_job_seeker_info", kwargs={"session_uuid": session_uuid})

        # Step apply to company
        # ----------------------------------------------------------------------

        apply_company_url_other_uuid = (
            reverse("apply:start", kwargs={"company_pk": company.pk})
            + f"?job_seeker_public_id={other_job_seeker.public_id}"
        )
        response = client.get(apply_company_url_other_uuid, follow=True)
        apply_session_name = get_session_name(client.session, APPLY_SESSION_KIND)
        assert "job_seeker_public_id" not in client.session[apply_session_name]
        assert response.request["PATH_INFO"] == _check_job_seeker_info_url(apply_session_name)
        assert response.status_code == 200
        assert response.context["user"] == job_seeker

        # Step apply to job
        # ----------------------------------------------------------------------

        apply_job_description_url_other_uuid = (
            reverse("apply:start", kwargs={"company_pk": company.pk})
            + f"?job_description_id={job_description.pk}&job_seeker_public_id={other_job_seeker.public_id}"
        )

        response = client.get(apply_job_description_url_other_uuid, follow=True)
        other_apply_session_name = get_session_name(client.session, APPLY_SESSION_KIND, ignore=[apply_session_name])
        assert "job_seeker_public_id" not in client.session[apply_session_name]
        assert response.request["PATH_INFO"] == _check_job_seeker_info_url(other_apply_session_name)
        assert response.status_code == 200
        assert response.context["user"] == job_seeker
