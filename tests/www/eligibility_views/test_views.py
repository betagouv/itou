from functools import partial

import pytest
from dateutil.relativedelta import relativedelta
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from pytest_django.asserts import (
    assertContains,
    assertNotContains,
    assertRedirects,
    assertTemplateNotUsed,
    assertTemplateUsed,
)

from itou.companies.enums import ProSupportReportBarrier
from itou.eligibility.enums import AdministrativeCriteriaKind
from itou.eligibility.models.iae import EligibilityDiagnosis
from itou.users.enums import BarriersStatementSource
from tests.approvals.factories import ApprovalFactory
from tests.eligibility.factories import IAEEligibilityDiagnosisFactory
from tests.users.factories import (
    BarriersStatementFactory,
    EmployerFactory,
    JobSeekerFactory,
    LaborInspectorFactory,
    PrescriberFactory,
)
from tests.utils.testing import parse_response_to_soup, pretty_indented


class TestUpdateEligibilityView:
    PREFILLED_TEMPLATE = "eligibility/includes/iae/criteria_filled_from_job_seeker.html"

    @pytest.mark.parametrize(
        "factory,status_code",
        [
            [partial(JobSeekerFactory, for_snapshot=True), 403],
            (partial(PrescriberFactory, membership__organization__authorized=True), 200),
            (partial(PrescriberFactory, membership__organization__authorized=False), 403),
            (EmployerFactory, 403),
            [LaborInspectorFactory, 403],
        ],
        ids=[
            "job_seeker",
            "authorized_prescriber",
            "prescriber",
            "employer",
            "labor_inspector",
        ],
    )
    def test_permissions(self, client, factory, status_code):
        user = factory()
        job_seeker = user if user.is_job_seeker else JobSeekerFactory()
        client.force_login(user)
        url = reverse(
            "eligibility_views:update_iae",
            kwargs={"job_seeker_public_id": job_seeker.public_id},
            query={"back_url": reverse("job_seekers_views:list")},
        )
        response = client.get(url)
        assert response.status_code == status_code

    def test_standalone_no_valid_eligibility_diagnosis(self, client, snapshot):
        prescriber = PrescriberFactory(membership__organization__authorized=True)
        job_seeker = JobSeekerFactory(for_snapshot=True)

        client.force_login(prescriber)

        # Without a eligibility diagnosis
        url = reverse(
            "eligibility_views:update_iae",
            kwargs={"job_seeker_public_id": job_seeker.public_id},
            query={"back_url": reverse("job_seekers_views:list")},
        )
        response = client.get(url)
        assertTemplateNotUsed(response, self.PREFILLED_TEMPLATE)
        assert pretty_indented(parse_response_to_soup(response, "#main")) == snapshot(name="0")

        # With an expired eligibility diagnosis
        IAEEligibilityDiagnosisFactory(job_seeker=job_seeker, from_prescriber=True, expired=True)
        response = client.get(url)
        assertTemplateNotUsed(response, self.PREFILLED_TEMPLATE)
        assert pretty_indented(parse_response_to_soup(response, "#main")) == snapshot(name="0")

        response = client.post(url, {"level_1_1": True})
        assertRedirects(
            response,
            reverse(
                "eligibility_views:update_barriers",
                kwargs={"job_seeker_public_id": job_seeker.public_id},
                query={"back_url": reverse("job_seekers_views:list")},
            ),
        )

        diag = EligibilityDiagnosis.objects.last_considered_valid(job_seeker=job_seeker, for_siae=None)
        assert diag.is_valid is True
        assert diag.expires_at == timezone.localdate() + relativedelta(months=6)

    def test_standalone_no_valid_eligibility_diagnosis_prefilled(self, client, snapshot):
        # If no valid diagnosis exists but the job seeker profile was updated recently,
        # the form should be prefilled with the criteria from the job seeker profile.
        prescriber = PrescriberFactory(membership__organization__authorized=True)
        job_seeker = JobSeekerFactory(for_snapshot=True, jobseeker_profile__isolated_parent=True)

        client.force_login(prescriber)

        # Without an eligibility diagnosis
        url = reverse(
            "eligibility_views:update_iae",
            kwargs={"job_seeker_public_id": job_seeker.public_id},
            query={"back_url": reverse("job_seekers_views:list")},
        )
        response = client.get(url)
        assertTemplateUsed(response, self.PREFILLED_TEMPLATE)
        assert pretty_indented(parse_response_to_soup(response, "#main")) == snapshot(name="prefilled form")

        # With an expired eligibility diagnosis
        IAEEligibilityDiagnosisFactory(job_seeker=job_seeker, from_prescriber=True, expired=True)
        response = client.get(url)
        assertTemplateUsed(response, self.PREFILLED_TEMPLATE)
        assert pretty_indented(parse_response_to_soup(response, "#main")) == snapshot(name="prefilled form")

        # Test when the job seeker profile was last checked more than 24 hours ago
        job_seeker.last_checked_at = timezone.now() - timezone.timedelta(hours=25)
        job_seeker.save(update_fields=["last_checked_at"])
        response = client.get(url)
        assertTemplateNotUsed(response, self.PREFILLED_TEMPLATE)

    @freeze_time("2025-03-22")
    def test_standalone_valid_eligibility_diagnosis(self, client, snapshot):
        prescriber = PrescriberFactory(membership__organization__authorized=True)
        job_seeker = JobSeekerFactory(for_snapshot=True)
        eligibility_diagnosis = IAEEligibilityDiagnosisFactory(
            job_seeker=job_seeker, from_prescriber=True, author_prescriber_organization__for_snapshot=True
        )

        client.force_login(prescriber)
        url = reverse(
            "eligibility_views:update_iae",
            kwargs={"job_seeker_public_id": job_seeker.public_id},
            query={"back_url": reverse("job_seekers_views:list")},
        )
        response = client.get(url)
        assert pretty_indented(parse_response_to_soup(response, "#main")) == snapshot

        # if "shrouded" is present then we don't update the eligibility diagnosis
        response = client.post(url, {"level_1_1": True, "shrouded": "whatever"})
        assertRedirects(
            response,
            reverse(
                "eligibility_views:update_barriers",
                kwargs={"job_seeker_public_id": eligibility_diagnosis.job_seeker.public_id},
                query={"back_url": reverse("job_seekers_views:list")},
            ),
        )
        assert [eligibility_diagnosis] == list(
            EligibilityDiagnosis.objects.for_job_seeker_and_siae(job_seeker=eligibility_diagnosis.job_seeker)
        )

        # If "shrouded" is NOT present then we update the eligibility diagnosis
        response = client.post(url, {"level_1_1": True})
        assertRedirects(
            response,
            reverse(
                "eligibility_views:update_barriers",
                kwargs={"job_seeker_public_id": eligibility_diagnosis.job_seeker.public_id},
                query={"back_url": reverse("job_seekers_views:list")},
            ),
        )
        new_eligibility_diagnosis = (
            EligibilityDiagnosis.objects.for_job_seeker_and_siae(job_seeker=eligibility_diagnosis.job_seeker)
            .order_by()
            .last()
        )
        assert new_eligibility_diagnosis != eligibility_diagnosis
        assert new_eligibility_diagnosis.author == prescriber

    def test_valid_approval(self, client):
        prescriber = PrescriberFactory(membership__organization__authorized=True)
        job_seeker = JobSeekerFactory(for_snapshot=True)
        ApprovalFactory(user=job_seeker)

        client.force_login(prescriber)
        url = reverse(
            "eligibility_views:update_iae",
            kwargs={"job_seeker_public_id": job_seeker.public_id},
            query={"back_url": reverse("job_seekers_views:list")},
        )
        response = client.get(url)
        assertRedirects(response, reverse("job_seekers_views:list"))


class TestBarriersStep:
    def _eligibility_url(self, job_seeker):
        return reverse(
            "eligibility_views:update_iae",
            kwargs={"job_seeker_public_id": job_seeker.public_id},
            query={"back_url": reverse("job_seekers_views:list")},
        )

    def _barriers_url(self, job_seeker):
        return reverse(
            "eligibility_views:update_barriers",
            kwargs={"job_seeker_public_id": job_seeker.public_id},
            query={"back_url": reverse("job_seekers_views:list")},
        )

    def _checked_barriers(self, response):
        soup = parse_response_to_soup(response, "#main")
        return [checkbox["value"] for checkbox in soup.select("input[name=barriers][checked]")]

    @pytest.mark.parametrize(
        "factory,status_code",
        [
            (partial(PrescriberFactory, membership__organization__authorized=True), 200),
            (partial(PrescriberFactory, membership__organization__authorized=False), 403),
            (EmployerFactory, 403),
        ],
        ids=["authorized_prescriber", "prescriber", "employer"],
    )
    def test_permissions(self, client, factory, status_code):
        client.force_login(factory())
        response = client.get(self._barriers_url(JobSeekerFactory()))
        assert response.status_code == status_code

    def test_follows_the_criteria(self, client):
        prescriber = PrescriberFactory(membership__organization__authorized=True)
        job_seeker = JobSeekerFactory()
        client.force_login(prescriber)

        response = client.post(self._eligibility_url(job_seeker), {"level_1_1": True})
        assertRedirects(response, self._barriers_url(job_seeker))

        response = client.get(self._barriers_url(job_seeker))
        assertContains(response, "L’usager a-t-il des freins périphériques identifiés ?")
        assertNotContains(response, "Freins précochés")
        # Level 1 criterion 1 is « Bénéficiaire du RSA ».
        assert self._checked_barriers(response) == [ProSupportReportBarrier.FINANCIAL]
        help_text = parse_response_to_soup(response, "#id_barriers_3-helptext").get_text(strip=True)
        assert help_text == "Présélectionné d’après les critères d’éligibilité\u00a0: Bénéficiaire du RSA."

        response = client.post(
            self._barriers_url(job_seeker),
            {"barriers": [ProSupportReportBarrier.FINANCIAL, ProSupportReportBarrier.HEALTH]},
        )
        assertRedirects(response, reverse("job_seekers_views:list"))
        statement = job_seeker.barriers_statements.get()
        assert statement.barriers == [ProSupportReportBarrier.FINANCIAL, ProSupportReportBarrier.HEALTH]
        assert statement.source == BarriersStatementSource.IAE_ELIGIBILITY
        assert statement.author == prescriber
        assert statement.author_prescriber_organization == prescriber.prescribermembership_set.get().organization
        assert statement.author_company is None

    @freeze_time("2026-11-12")
    def test_prefilled_with_creation_statement_and_criteria(self, client):
        prescriber = PrescriberFactory(membership__organization__authorized=True)
        job_seeker = JobSeekerFactory()
        IAEEligibilityDiagnosisFactory(
            job_seeker=job_seeker,
            from_prescriber=True,
            criteria_kinds=[AdministrativeCriteriaKind.PM],
        )
        creation_statement = BarriersStatementFactory(
            job_seeker=job_seeker,
            barriers=[ProSupportReportBarrier.DIGITAL],
            source=BarriersStatementSource.JOB_SEEKER_CREATION,
        )
        client.force_login(prescriber)
        url = self._barriers_url(job_seeker)

        response = client.get(url)
        assert self._checked_barriers(response) == [ProSupportReportBarrier.MOBILITY, ProSupportReportBarrier.DIGITAL]
        assertContains(
            response, "Freins précochés d’après la déclaration du 12/11/2026, lors de la création du compte usager"
        )
        assertContains(response, "Présélectionné d’après les critères d’éligibilité : Problème de mobilité.")

        # The suggestion is kept: a new statement, which prevails.
        barriers = [ProSupportReportBarrier.MOBILITY, ProSupportReportBarrier.DIGITAL]
        response = client.post(url, {"barriers": barriers})
        assertRedirects(response, reverse("job_seekers_views:list"))
        eligibility_statement = job_seeker.barriers_statements.first()
        assert eligibility_statement != creation_statement
        assert eligibility_statement.barriers == barriers
        assert eligibility_statement.suggested_barriers == [ProSupportReportBarrier.MOBILITY]
        assert eligibility_statement.source == BarriersStatementSource.IAE_ELIGIBILITY

        # Unchanged answer: no new statement.
        response = client.post(url, {"barriers": barriers})
        assertRedirects(response, reverse("job_seekers_views:list"))
        assert job_seeker.barriers_statements.count() == 2

        # No barrier anymore: a new statement, which prevails.
        response = client.post(url)
        assertRedirects(response, reverse("job_seekers_views:list"))
        assert job_seeker.barriers_statements.first().barriers == []

        response = client.get(url)
        assertContains(response, "Aucun frein n’avait été identifié le 12/11/2026")

    def test_invalid_barrier(self, client):
        prescriber = PrescriberFactory(membership__organization__authorized=True)
        job_seeker = JobSeekerFactory()
        client.force_login(prescriber)

        response = client.post(self._barriers_url(job_seeker), {"barriers": ["UNKNOWN"]})
        assert response.status_code == 200
        assert not job_seeker.barriers_statements.exists()

    def test_suggestion_already_made_is_not_ticked_again(self, client):
        prescriber = PrescriberFactory(membership__organization__authorized=True)
        job_seeker = JobSeekerFactory()
        IAEEligibilityDiagnosisFactory(
            job_seeker=job_seeker,
            from_prescriber=True,
            criteria_kinds=[AdministrativeCriteriaKind.RSA, AdministrativeCriteriaKind.PM],
        )
        # Financial was suggested at the account creation (RSA), and unticked.
        BarriersStatementFactory(job_seeker=job_seeker, barriers=[], suggested_barriers=["FINANCIAL"])
        client.force_login(prescriber)
        url = self._barriers_url(job_seeker)

        response = client.get(url)
        # Only the new suggestion (mobility) is ticked, with its reason.
        assert self._checked_barriers(response) == [ProSupportReportBarrier.MOBILITY]
        assertContains(response, "Présélectionné d’après les critères d’éligibilité\u00a0: Problème de mobilité.")
        assertNotContains(response, "Bénéficiaire du RSA.")

        # Unticking the new suggestion still records it, so that it is not made again.
        response = client.post(url)
        assertRedirects(response, reverse("job_seekers_views:list"))
        latest = job_seeker.barriers_statements.first()
        assert latest.barriers == []
        assert latest.suggested_barriers == ["FINANCIAL", "MOBILITY"]

        response = client.get(url)
        assert self._checked_barriers(response) == []
        assertNotContains(response, "Présélectionné")

        # Nothing changed: no new statement.
        client.post(url)
        assert job_seeker.barriers_statements.count() == 2

    def test_missing_back_url(self, client):
        client.force_login(PrescriberFactory(membership__organization__authorized=True))
        job_seeker = JobSeekerFactory()
        url = reverse("eligibility_views:update_barriers", kwargs={"job_seeker_public_id": job_seeker.public_id})
        response = client.post(url)
        assertRedirects(response, reverse("job_seekers_views:details", kwargs={"public_id": job_seeker.public_id}))
