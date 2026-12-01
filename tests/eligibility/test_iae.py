import datetime
import random
from functools import partial

import pytest
from dateutil.relativedelta import relativedelta
from django.utils import timezone
from freezegun import freeze_time
from pytest_django.asserts import assertQuerySetEqual

from itou.asp.models import AllocationDuration, EducationLevel
from itou.eligibility.enums import (
    CERTIFIABLE_ADMINISTRATIVE_CRITERIA_KINDS,
    AdministrativeCriteriaKind,
    AdministrativeCriteriaLevel,
    AuthorKind,
)
from itou.eligibility.models import AdministrativeCriteria, EligibilityDiagnosis
from itou.eligibility.models.geiq import GEIQAdministrativeCriteria
from itou.eligibility.models.iae import get_criteria_from_job_seeker
from itou.eligibility.tasks import certify_criterion_with_api_particulier
from itou.job_applications.models import JobApplication
from itou.users.enums import ActionKind, IdentityCertificationAuthorities
from itou.users.models import IdentityCertification, JobSeekerAssignment, JobSeekerProfile
from itou.utils.mocks.api_particulier import (
    RESPONSES,
    ResponseKind,
)
from itou.utils.types import InclusiveDateRange
from tests.approvals.factories import ApprovalFactory
from tests.companies.factories import CompanyFactory
from tests.eligibility.factories import (
    GEIQEligibilityDiagnosisFactory,
    IAEEligibilityDiagnosisFactory,
)
from tests.prescribers.factories import PrescriberOrganizationFactory
from tests.users.factories import JobSeekerFactory


class TestEligibilityDiagnosisQuerySet:
    """
    Test EligibilityDiagnosisQuerySet.
    """

    def test_valid(self):
        expected_num = 5
        IAEEligibilityDiagnosisFactory.create_batch(expected_num, from_prescriber=True)
        IAEEligibilityDiagnosisFactory.create_batch(expected_num, from_prescriber=True, expired=True)
        assert expected_num * 2 == EligibilityDiagnosis.objects.all().count()
        assert expected_num == EligibilityDiagnosis.objects.valid().count()

    def test_expired(self):
        expected_num = 3
        IAEEligibilityDiagnosisFactory.create_batch(expected_num, from_prescriber=True)
        IAEEligibilityDiagnosisFactory.create_batch(expected_num, from_prescriber=True, expired=True)
        assert expected_num * 2 == EligibilityDiagnosis.objects.all().count()
        assert expected_num == EligibilityDiagnosis.objects.expired().count()


class TestEligibilityDiagnosisManager:
    def setup_method(self):
        self.job_seeker = JobSeekerFactory(jobseeker_profile__with_pole_emploi_id=True)

    def test_no_diagnosis(self):
        has_considered_valid = EligibilityDiagnosis.objects.has_considered_valid(job_seeker=self.job_seeker)
        last_considered_valid = EligibilityDiagnosis.objects.last_considered_valid(job_seeker=self.job_seeker)
        last_expired = EligibilityDiagnosis.objects.last_expired(job_seeker=self.job_seeker)
        last_for_job_seeker = EligibilityDiagnosis.objects.last_for_job_seeker(job_seeker=self.job_seeker)
        assert last_considered_valid is None
        assert last_expired is None
        assert not has_considered_valid
        assert last_for_job_seeker is None

    def test_itou_diagnosis(self):
        diagnosis = IAEEligibilityDiagnosisFactory(from_prescriber=True, job_seeker=self.job_seeker)
        has_considered_valid = EligibilityDiagnosis.objects.has_considered_valid(job_seeker=diagnosis.job_seeker)
        last_considered_valid = EligibilityDiagnosis.objects.last_considered_valid(job_seeker=diagnosis.job_seeker)
        last_expired = EligibilityDiagnosis.objects.last_expired(job_seeker=diagnosis.job_seeker)
        last_for_job_seeker = EligibilityDiagnosis.objects.last_for_job_seeker(job_seeker=diagnosis.job_seeker)
        assert last_considered_valid == diagnosis
        assert last_expired is None
        assert has_considered_valid
        assert last_for_job_seeker == diagnosis

    def test_expired_diagnosis(self):
        expired_diagnosis = IAEEligibilityDiagnosisFactory(
            from_prescriber=True, job_seeker=self.job_seeker, expired=True
        )
        has_considered_valid = EligibilityDiagnosis.objects.has_considered_valid(
            job_seeker=expired_diagnosis.job_seeker
        )
        last_considered_valid = EligibilityDiagnosis.objects.last_considered_valid(
            job_seeker=expired_diagnosis.job_seeker
        )
        last_expired = EligibilityDiagnosis.objects.last_expired(job_seeker=expired_diagnosis.job_seeker)
        last_for_job_seeker = EligibilityDiagnosis.objects.last_for_job_seeker(job_seeker=expired_diagnosis.job_seeker)
        assert not has_considered_valid
        assert last_considered_valid is None
        assert last_expired is not None
        assert last_for_job_seeker == expired_diagnosis

    def test_expired_diagnosis_with_ongoing_approval(self):
        expired_diagnosis = IAEEligibilityDiagnosisFactory(
            from_prescriber=True, job_seeker=self.job_seeker, expired=True
        )
        ApprovalFactory(user=expired_diagnosis.job_seeker, eligibility_diagnosis=expired_diagnosis)
        has_considered_valid = EligibilityDiagnosis.objects.has_considered_valid(
            job_seeker=expired_diagnosis.job_seeker
        )
        last_considered_valid = EligibilityDiagnosis.objects.last_considered_valid(
            job_seeker=expired_diagnosis.job_seeker
        )
        last_expired = EligibilityDiagnosis.objects.last_expired(job_seeker=expired_diagnosis.job_seeker)
        last_for_job_seeker = EligibilityDiagnosis.objects.last_for_job_seeker(job_seeker=expired_diagnosis.job_seeker)
        assert has_considered_valid
        assert last_considered_valid == expired_diagnosis
        assert last_expired is None
        assert last_for_job_seeker == expired_diagnosis

    def test_diagnosis_by_siae(self):
        company_1 = CompanyFactory(with_membership=True)
        company_2 = CompanyFactory(with_membership=True)
        diagnosis = IAEEligibilityDiagnosisFactory(
            from_employer=True, author_siae=company_1, job_seeker=self.job_seeker
        )
        # From `company_1` perspective.
        has_considered_valid = EligibilityDiagnosis.objects.has_considered_valid(
            job_seeker=diagnosis.job_seeker, for_siae=company_1
        )
        last_considered_valid = EligibilityDiagnosis.objects.last_considered_valid(
            job_seeker=diagnosis.job_seeker, for_siae=company_1
        )
        last_expired = EligibilityDiagnosis.objects.last_expired(job_seeker=diagnosis.job_seeker, for_siae=company_1)
        assert has_considered_valid
        assert last_considered_valid == diagnosis
        assert last_expired is None
        # From `company_2` perspective.
        has_considered_valid = EligibilityDiagnosis.objects.has_considered_valid(
            job_seeker=diagnosis.job_seeker, for_siae=company_2
        )
        last_considered_valid = EligibilityDiagnosis.objects.last_considered_valid(
            job_seeker=diagnosis.job_seeker, for_siae=company_2
        )
        last_expired = EligibilityDiagnosis.objects.last_expired(job_seeker=diagnosis.job_seeker, for_siae=company_2)
        assert not has_considered_valid
        assert last_considered_valid is None
        assert last_expired is None
        # From job seeker perspective.
        last_for_job_seeker = EligibilityDiagnosis.objects.last_for_job_seeker(job_seeker=diagnosis.job_seeker)
        assert last_for_job_seeker is None
        # With an ongoing approval.
        approval = ApprovalFactory(user=self.job_seeker, eligibility_diagnosis=diagnosis, with_jobapplication=True)
        last_for_job_seeker = EligibilityDiagnosis.objects.last_for_job_seeker(job_seeker=diagnosis.job_seeker)
        assert last_for_job_seeker == diagnosis
        # A diagnosis and a PASS but they are not related.
        approval.delete()
        JobApplication.objects.all().delete()
        approval = ApprovalFactory(user=self.job_seeker)
        last_for_job_seeker = EligibilityDiagnosis.objects.last_for_job_seeker(job_seeker=diagnosis.job_seeker)
        assert last_for_job_seeker != diagnosis  # (the returned diagnosis is the one that lead to a PASS).

    def test_diagnosis_by_prescriber(self):
        company = CompanyFactory(with_membership=True)
        prescriber_diagnosis = IAEEligibilityDiagnosisFactory(from_prescriber=True, job_seeker=self.job_seeker)
        # From siae perspective.
        has_considered_valid = EligibilityDiagnosis.objects.has_considered_valid(
            job_seeker=prescriber_diagnosis.job_seeker, for_siae=company
        )
        last_considered_valid = EligibilityDiagnosis.objects.last_considered_valid(
            job_seeker=prescriber_diagnosis.job_seeker, for_siae=company
        )
        last_expired = EligibilityDiagnosis.objects.last_expired(
            job_seeker=prescriber_diagnosis.job_seeker, for_siae=company
        )
        assert has_considered_valid
        assert last_considered_valid == prescriber_diagnosis
        assert last_expired is None
        # From job seeker perspective.
        last_for_job_seeker = EligibilityDiagnosis.objects.last_for_job_seeker(
            job_seeker=prescriber_diagnosis.job_seeker
        )
        assert last_for_job_seeker == prescriber_diagnosis

    def test_diagnosis_both_siae_and_prescriber(self):
        company = CompanyFactory(with_membership=True)
        prescriber_diagnosis = IAEEligibilityDiagnosisFactory(from_prescriber=True, job_seeker=self.job_seeker)
        # From `siae` perspective.
        has_considered_valid = EligibilityDiagnosis.objects.has_considered_valid(
            job_seeker=self.job_seeker, for_siae=company
        )
        last_considered_valid = EligibilityDiagnosis.objects.last_considered_valid(
            job_seeker=self.job_seeker, for_siae=company
        )
        last_expired = EligibilityDiagnosis.objects.last_expired(job_seeker=self.job_seeker, for_siae=company)
        assert has_considered_valid
        # A diagnosis made by a prescriber takes precedence.
        assert last_considered_valid == prescriber_diagnosis
        assert last_expired is None
        # From job seeker perspective.
        last_for_job_seeker = EligibilityDiagnosis.objects.last_for_job_seeker(job_seeker=self.job_seeker)
        assert last_for_job_seeker == prescriber_diagnosis

    def test_expired_diagnosis_by_another_siae(self):
        company_1 = CompanyFactory(with_membership=True)
        company_2 = CompanyFactory(with_membership=True)
        expired_diagnosis = IAEEligibilityDiagnosisFactory(
            job_seeker=self.job_seeker,
            from_employer=True,
            author_siae=company_1,
            expired=True,
        )
        # From `siae` perspective.
        last_expired = EligibilityDiagnosis.objects.last_expired(job_seeker=self.job_seeker, for_siae=company_1)
        assert last_expired == expired_diagnosis
        last_expired = EligibilityDiagnosis.objects.last_expired(job_seeker=self.job_seeker, for_siae=company_2)
        assert last_expired is None

    def test_diagnosis_one_valid_other_expired(self):
        IAEEligibilityDiagnosisFactory(from_prescriber=True, job_seeker=self.job_seeker, expired=True)
        valid_diagnosis = IAEEligibilityDiagnosisFactory(from_prescriber=True, job_seeker=self.job_seeker)
        last_expired = EligibilityDiagnosis.objects.last_expired(job_seeker=self.job_seeker)
        last_considered_valid = EligibilityDiagnosis.objects.last_considered_valid(job_seeker=self.job_seeker)
        last_for_job_seeker = EligibilityDiagnosis.objects.last_for_job_seeker(job_seeker=self.job_seeker)
        # When has a valid diagnosis, `last_expired` return None
        assert last_considered_valid is not None
        assert last_expired is None
        assert last_for_job_seeker == valid_diagnosis

    def test_diagnosis_one_valid_other_expired_same_siae(self):
        company = CompanyFactory(with_membership=True)
        IAEEligibilityDiagnosisFactory(
            job_seeker=self.job_seeker,
            author_siae=company,
            from_employer=True,
            expired=True,
        )
        new_diag = IAEEligibilityDiagnosisFactory(
            job_seeker=self.job_seeker,
            author_siae=company,
            from_employer=True,
        )
        # An approval causes the system to ignore expires_at.
        ApprovalFactory(user=self.job_seeker, eligibility_diagnosis=new_diag)
        last_considered_valid = EligibilityDiagnosis.objects.last_considered_valid(
            job_seeker=self.job_seeker, for_siae=company
        )
        assert last_considered_valid == new_diag

    def test_diagnosis_expired_uses_the_most_recent(self):
        date_6m = (
            timezone.localtime()
            - relativedelta(months=EligibilityDiagnosis.EXPIRATION_DELAY_MONTHS)
            - relativedelta(day=1)
        )
        date_12m = date_6m - relativedelta(months=6)
        expired_diagnosis_old = IAEEligibilityDiagnosisFactory(
            from_prescriber=True, job_seeker=self.job_seeker, created_at=date_12m
        )
        last_expired = EligibilityDiagnosis.objects.last_expired(job_seeker=self.job_seeker)
        last_for_job_seeker = EligibilityDiagnosis.objects.last_for_job_seeker(job_seeker=self.job_seeker)
        assert last_expired == expired_diagnosis_old
        assert last_for_job_seeker == expired_diagnosis_old
        expired_diagnosis_last = IAEEligibilityDiagnosisFactory(
            from_prescriber=True, job_seeker=self.job_seeker, created_at=date_6m
        )
        last_expired = EligibilityDiagnosis.objects.last_expired(job_seeker=self.job_seeker)
        last_for_job_seeker = EligibilityDiagnosis.objects.last_for_job_seeker(job_seeker=self.job_seeker)
        assert last_expired == expired_diagnosis_last
        assert last_for_job_seeker == expired_diagnosis_last


class TestEligibilityDiagnosisModel:
    @freeze_time("2024-12-03")
    def test_create_diagnosis_employer(self):
        job_seeker = JobSeekerFactory()
        company = CompanyFactory(with_membership=True)
        user = company.members.first()

        diagnosis = EligibilityDiagnosis.create_diagnosis(job_seeker, author=user, author_siae=company)

        assert diagnosis.job_seeker == job_seeker
        assert diagnosis.author == user
        assert diagnosis.author_kind == AuthorKind.EMPLOYER
        assert diagnosis.author_siae == company
        assert diagnosis.author_prescriber_organization is None
        assert diagnosis.administrative_criteria.count() == 0
        assert diagnosis.expires_at == datetime.date(2025, 3, 5)

        # Check JobSeekerAssignment
        # ----------------------------------------------------------------------
        assignment = JobSeekerAssignment.objects.get()
        assert assignment.job_seeker == job_seeker
        assert assignment.professional == user
        assert assignment.prescriber_organization is None
        assert assignment.company == company
        assert assignment.last_action_kind == ActionKind.IAE_ELIGIBILITY

    @freeze_time("2024-12-03")
    def test_create_diagnosis_prescriber(self):
        job_seeker = JobSeekerFactory()
        organization = PrescriberOrganizationFactory(with_membership=True)
        prescriber = organization.members.first()

        diagnosis = EligibilityDiagnosis.create_diagnosis(
            job_seeker,
            author=prescriber,
            author_prescriber_organization=organization,
        )

        assert diagnosis.job_seeker == job_seeker
        assert diagnosis.author == prescriber
        assert diagnosis.author_kind == AuthorKind.PRESCRIBER
        assert diagnosis.author_siae is None
        assert diagnosis.author_prescriber_organization == organization
        assert diagnosis.administrative_criteria.count() == 0
        assert diagnosis.expires_at == datetime.date(2025, 6, 3)

        # Check JobSeekerAssignment
        # ----------------------------------------------------------------------
        assignment = JobSeekerAssignment.objects.get()
        assert assignment.job_seeker == job_seeker
        assert assignment.professional == prescriber
        assert assignment.prescriber_organization == organization
        assert assignment.last_action_kind == ActionKind.IAE_ELIGIBILITY

    def test_create_diagnosis_with_administrative_criteria(self):
        job_seeker = JobSeekerFactory()
        prescriber_organization = PrescriberOrganizationFactory(authorized=True, with_membership=True)
        user = prescriber_organization.members.first()

        level1 = AdministrativeCriteriaLevel.LEVEL_1
        level2 = AdministrativeCriteriaLevel.LEVEL_2
        criteria1 = AdministrativeCriteria.objects.get(level=level1, kind=AdministrativeCriteriaKind.RSA)
        criteria2 = AdministrativeCriteria.objects.get(level=level2, kind=AdministrativeCriteriaKind.CAP_BEP)
        criteria3 = AdministrativeCriteria.objects.get(level=level2, kind=AdministrativeCriteriaKind.SENIOR)

        diagnosis = EligibilityDiagnosis.create_diagnosis(
            job_seeker,
            author=user,
            author_prescriber_organization=prescriber_organization,
            administrative_criteria=[criteria1, criteria2, criteria3],
        )

        assert diagnosis.job_seeker == job_seeker
        assert diagnosis.author == user
        assert diagnosis.author_kind == AuthorKind.PRESCRIBER
        assert diagnosis.author_siae is None
        assert diagnosis.author_prescriber_organization == prescriber_organization

        administrative_criteria = diagnosis.administrative_criteria.all()
        assert 3 == administrative_criteria.count()
        assert criteria1 in administrative_criteria
        assert criteria2 in administrative_criteria
        assert criteria3 in administrative_criteria

    @freeze_time("2024-12-03")
    def test_update_diagnosis(self):
        # Only prescribers can update a diagnosis
        prescriber_organization = PrescriberOrganizationFactory(with_membership=True)
        assert not JobSeekerAssignment.objects.exists()

        current_diagnosis = IAEEligibilityDiagnosisFactory(from_prescriber=True)
        new_diagnosis = EligibilityDiagnosis.update_diagnosis(
            current_diagnosis,
            author=prescriber_organization.members.first(),
            author_prescriber_organization=prescriber_organization,
            administrative_criteria=[],
        )
        current_diagnosis.refresh_from_db()

        # Some information should be copied...
        assert new_diagnosis.job_seeker == current_diagnosis.job_seeker
        # ... or updated.
        assert new_diagnosis.author == prescriber_organization.members.first()
        assert new_diagnosis.author_kind == AuthorKind.PRESCRIBER
        assert new_diagnosis.author_siae is None
        assert new_diagnosis.author_prescriber_organization == prescriber_organization
        assert new_diagnosis.administrative_criteria.count() == 0
        assert new_diagnosis.expires_at == datetime.date(2025, 6, 3)

        # And the old diagnosis should now be expired (thus considered invalid)
        assert current_diagnosis.expires_at == timezone.localdate(new_diagnosis.created_at)
        assert not current_diagnosis.is_valid
        assert new_diagnosis.is_valid

        # Check JobSeekerAssignment
        # ----------------------------------------------------------------------
        assignment = JobSeekerAssignment.objects.get()
        assert assignment.job_seeker == new_diagnosis.job_seeker
        assert assignment.professional == new_diagnosis.author
        assert assignment.prescriber_organization == prescriber_organization
        assert assignment.last_action_kind == ActionKind.IAE_ELIGIBILITY

    def test_is_valid(self):
        # Valid diagnosis.
        diagnosis = IAEEligibilityDiagnosisFactory(from_prescriber=True)
        assert diagnosis.is_valid

        # Expired diagnosis.
        diagnosis = IAEEligibilityDiagnosisFactory(from_prescriber=True, expired=True)
        assert not diagnosis.is_valid

    def test_is_considered_valid(self):
        # Valid diagnosis.
        diagnosis = IAEEligibilityDiagnosisFactory(from_prescriber=True)
        assert diagnosis.is_considered_valid

        # Expired diagnosis.
        diagnosis = IAEEligibilityDiagnosisFactory(from_prescriber=True, expired=True)
        assert not diagnosis.is_considered_valid

        # Expired diagnosis but ongoing PASS IAE, not associated to the diagnosis.
        diagnosis = IAEEligibilityDiagnosisFactory(from_prescriber=True, expired=True)
        approval = ApprovalFactory(user=diagnosis.job_seeker)
        assert diagnosis.is_considered_valid is False

        # Expired diagnosis but ongoing PASS IAE, associated to the diagnosis.
        approval.eligibility_diagnosis = diagnosis
        approval.save()
        assert diagnosis.is_considered_valid


class TestAdministrativeCriteriaModel:
    def test_levels_queryset(self):
        level1_criterion = AdministrativeCriteria.objects.filter(level=AdministrativeCriteriaLevel.LEVEL_1).first()
        level2_criterion = AdministrativeCriteria.objects.filter(level=AdministrativeCriteriaLevel.LEVEL_2).first()

        qs = AdministrativeCriteria.objects.level1()
        assert level1_criterion in qs
        assert level2_criterion not in qs

        qs = AdministrativeCriteria.objects.level2()
        assert level2_criterion in qs
        assert level1_criterion not in qs

    def test_key_property(self):
        criterion_level_1 = AdministrativeCriteria.objects.filter(level=AdministrativeCriteriaLevel.LEVEL_1).first()
        assert criterion_level_1.key == f"level_{criterion_level_1.level}_{criterion_level_1.pk}"

        criterion_level_2 = AdministrativeCriteria.objects.filter(level=AdministrativeCriteriaLevel.LEVEL_2).first()
        assert criterion_level_2.key == f"level_{criterion_level_2.level}_{criterion_level_2.pk}"


@pytest.mark.parametrize(
    "AdministrativeCriteriaClass",
    [
        pytest.param(AdministrativeCriteria, id="test_certifiable_iae"),
        pytest.param(GEIQAdministrativeCriteria, id="test_certifiable_geiq"),
    ],
)
def test_certifiable(AdministrativeCriteriaClass):
    for criterion in AdministrativeCriteriaClass.objects.all():
        assert AdministrativeCriteriaKind(criterion.kind)

    certifiable_criteria = AdministrativeCriteriaClass.objects.filter(
        kind__in=CERTIFIABLE_ADMINISTRATIVE_CRITERIA_KINDS
    )
    not_certifiable_criteria = AdministrativeCriteriaClass.objects.exclude(
        kind__in=CERTIFIABLE_ADMINISTRATIVE_CRITERIA_KINDS
    ).all()

    for criterion in certifiable_criteria:
        assert criterion in AdministrativeCriteriaClass.objects.certifiable()
        assert criterion.is_certifiable

    for criterion in not_certifiable_criteria:
        assert criterion in not_certifiable_criteria
        assert not criterion.is_certifiable


@pytest.mark.usefixtures("api_particulier_settings")
@pytest.mark.parametrize(
    "EligibilityDiagnosisFactory", [IAEEligibilityDiagnosisFactory, GEIQEligibilityDiagnosisFactory]
)
@pytest.mark.parametrize("criteria_kind", AdministrativeCriteriaKind.certifiable_by_api_particulier())
@freeze_time("2024-09-12")
def test_certify_criterion(mocker, EligibilityDiagnosisFactory, criteria_kind):
    mocker.patch(
        "itou.utils.apis.api_particulier._request",
        return_value=RESPONSES[criteria_kind][ResponseKind.CERTIFIED]["json"],
    )
    job_seeker = JobSeekerFactory(born_in_france=True)
    eligibility_diagnosis = EligibilityDiagnosisFactory(
        job_seeker=job_seeker, certifiable=True, criteria_kinds=[criteria_kind]
    )
    criterion = eligibility_diagnosis.selected_administrative_criteria.get()
    certify_criterion_with_api_particulier(criterion)

    SelectedAdministrativeCriteria = eligibility_diagnosis.administrative_criteria.through
    criterion = SelectedAdministrativeCriteria.objects.get(
        administrative_criteria__kind=criteria_kind,
        eligibility_diagnosis=eligibility_diagnosis,
    )
    assert criterion.certified_at == timezone.now()
    assert criterion.data_returned_by_api == RESPONSES[criteria_kind][ResponseKind.CERTIFIED]["json"]
    assert criterion.certification_period == InclusiveDateRange(datetime.date(2024, 8, 1))
    certification = IdentityCertification.objects.get(jobseeker_profile=job_seeker.jobseeker_profile)
    assert certification.certifier == IdentityCertificationAuthorities.API_PARTICULIER
    with freeze_time("2025-10-15"):
        certify_criterion_with_api_particulier(criterion)
    updated_certification = IdentityCertification.objects.get(jobseeker_profile=job_seeker.jobseeker_profile)
    assert updated_certification.certifier == IdentityCertificationAuthorities.API_PARTICULIER
    assert updated_certification.certified_at > certification.certified_at


@pytest.mark.parametrize(
    "EligibilityDiagnosisFactory",
    [
        pytest.param(
            partial(IAEEligibilityDiagnosisFactory, from_employer=True),
            id="test_selected_administrative_criteria_certify_iae",
        ),
        pytest.param(
            partial(GEIQEligibilityDiagnosisFactory, from_employer=True),
            id="test_selected_administrative_criteria_certify_geiq",
        ),
    ],
)
def test_certify_criterion_missing_info(respx_mock, EligibilityDiagnosisFactory):
    RSA_ENDPOINT = "https://fake-api-particulier.com/v3/dss/revenu_solidarite_active/identite"
    respx_mock.get(RSA_ENDPOINT).mock(side_effect=Exception)
    job_seeker = JobSeekerFactory()  # Missing data.
    eligibility_diagnosis = EligibilityDiagnosisFactory(
        job_seeker=job_seeker,
        certifiable=True,
        criteria_kinds=[AdministrativeCriteriaKind.RSA],
    )
    criterion = eligibility_diagnosis.selected_administrative_criteria.get()
    certify_criterion_with_api_particulier(criterion)
    assert len(respx_mock.calls) == 0
    jobseeker_profile = JobSeekerProfile.objects.get(pk=job_seeker.jobseeker_profile)
    assertQuerySetEqual(jobseeker_profile.identity_certifications.all(), [])


@freeze_time("2024-09-12T00:00:00Z")
@pytest.mark.usefixtures("api_particulier_settings")
@pytest.mark.parametrize(
    "EligibilityDiagnosisFactory",
    [
        pytest.param(partial(IAEEligibilityDiagnosisFactory, from_employer=True), id="iae"),
        pytest.param(partial(GEIQEligibilityDiagnosisFactory, from_employer=True), id="geiq"),
    ],
)
@pytest.mark.parametrize(
    "identity_certifiers,expected,response_status,response",
    [
        pytest.param(
            [IdentityCertificationAuthorities.API_PARTICULIER],
            {
                "certification_period": InclusiveDateRange(datetime.date(2024, 8, 1)),
                "certified_at": datetime.datetime(2024, 9, 12, tzinfo=datetime.UTC),
                "data_returned_by_api": RESPONSES[AdministrativeCriteriaKind.RSA][ResponseKind.CERTIFIED]["json"],
            },
            RESPONSES[AdministrativeCriteriaKind.RSA][ResponseKind.CERTIFIED]["status_code"],
            RESPONSES[AdministrativeCriteriaKind.RSA][ResponseKind.CERTIFIED]["json"],
            id="certified",
        ),
        pytest.param(
            [IdentityCertificationAuthorities.API_PARTICULIER],
            {
                "certification_period": InclusiveDateRange(empty=True),
                "certified_at": datetime.datetime(2024, 9, 12, tzinfo=datetime.UTC),
                "data_returned_by_api": RESPONSES[AdministrativeCriteriaKind.RSA][ResponseKind.NOT_CERTIFIED]["json"],
            },
            RESPONSES[AdministrativeCriteriaKind.RSA][ResponseKind.NOT_CERTIFIED]["status_code"],
            RESPONSES[AdministrativeCriteriaKind.RSA][ResponseKind.NOT_CERTIFIED]["json"],
            id="not-certified",
        ),
        pytest.param(
            [IdentityCertificationAuthorities.API_PARTICULIER],
            {
                "certification_period": InclusiveDateRange(empty=True),
                "certified_at": datetime.datetime(2024, 9, 12, tzinfo=datetime.UTC),
                "data_returned_by_api": RESPONSES[AdministrativeCriteriaKind.RSA][ResponseKind.NOT_FOUND]["json"],
            },
            RESPONSES[AdministrativeCriteriaKind.RSA][ResponseKind.NOT_FOUND]["status_code"],
            RESPONSES[AdministrativeCriteriaKind.RSA][ResponseKind.NOT_FOUND]["json"],
            id="not-found",
        ),
        pytest.param(
            [],
            {
                "certification_period": None,
                "certified_at": datetime.datetime(2024, 9, 12, tzinfo=datetime.UTC),
                "data_returned_by_api": RESPONSES[AdministrativeCriteriaKind.RSA][ResponseKind.UNPROCESSABLE_CONTENT][
                    "json"
                ],
            },
            RESPONSES[AdministrativeCriteriaKind.RSA][ResponseKind.UNPROCESSABLE_CONTENT]["status_code"],
            RESPONSES[AdministrativeCriteriaKind.RSA][ResponseKind.UNPROCESSABLE_CONTENT]["json"],
            id="unprocessable-content",
        ),
    ],
)
def test_selected_administrative_criteria_certified(
    expected, identity_certifiers, response, response_status, respx_mock, EligibilityDiagnosisFactory
):
    eligibility_diagnosis = EligibilityDiagnosisFactory(
        certifiable=True,
        criteria_kinds=[AdministrativeCriteriaKind.AAH],
    )
    criterion = eligibility_diagnosis.selected_administrative_criteria.get()
    respx_mock.get("https://fake-api-particulier.com/v3/dss/allocation_adulte_handicape/identite").respond(
        response_status, json=response
    )

    certify_criterion_with_api_particulier(criterion)

    SelectedAdministrativeCriteria = eligibility_diagnosis.administrative_criteria.through
    criterion = SelectedAdministrativeCriteria.objects.filter(
        administrative_criteria__kind=AdministrativeCriteriaKind.AAH,
        eligibility_diagnosis=eligibility_diagnosis,
    ).get()
    for attrname, value in expected.items():
        assert getattr(criterion, attrname) == value
    assert len(respx_mock.calls) == 1
    jobseeker_profile = JobSeekerProfile.objects.get(pk=eligibility_diagnosis.job_seeker.jobseeker_profile)
    assertQuerySetEqual(
        jobseeker_profile.identity_certifications.all(),
        identity_certifiers,
        transform=lambda certification: certification.certifier,
    )


def test_is_from_employer():
    diagnosis = GEIQEligibilityDiagnosisFactory(from_employer=True)
    assert diagnosis.is_from_employer

    diagnosis = GEIQEligibilityDiagnosisFactory(from_prescriber=True)
    assert not diagnosis.is_from_employer

    diagnosis = IAEEligibilityDiagnosisFactory(from_employer=True)
    assert diagnosis.is_from_employer

    diagnosis = IAEEligibilityDiagnosisFactory(from_prescriber=True)
    assert not diagnosis.is_from_employer


def test_get_criteria_from_job_seeker():
    kind_to_criterion = {c.kind: c for c in AdministrativeCriteria.objects.all()}
    job_seeker = JobSeekerFactory.build()
    profile = job_seeker.jobseeker_profile

    profile.rsa_allocation_since = random.choice(AllocationDuration.values)
    assert kind_to_criterion[AdministrativeCriteriaKind.RSA] in get_criteria_from_job_seeker(job_seeker)
    profile.rsa_allocation_since = None
    assert kind_to_criterion[AdministrativeCriteriaKind.RSA] not in get_criteria_from_job_seeker(job_seeker)

    profile.ass_allocation_since = random.choice(AllocationDuration.values)
    assert kind_to_criterion[AdministrativeCriteriaKind.ASS] in get_criteria_from_job_seeker(job_seeker)
    profile.ass_allocation_since = None
    assert kind_to_criterion[AdministrativeCriteriaKind.ASS] not in get_criteria_from_job_seeker(job_seeker)

    profile.aah_allocation_since = random.choice(AllocationDuration.values)
    assert kind_to_criterion[AdministrativeCriteriaKind.AAH] in get_criteria_from_job_seeker(job_seeker)
    profile.aah_allocation_since = None
    assert kind_to_criterion[AdministrativeCriteriaKind.AAH] not in get_criteria_from_job_seeker(job_seeker)

    expected_cap_bep_levels = {
        EducationLevel.NON_CERTIFYING_QUALICATIONS,
        EducationLevel.NO_SCHOOLING,
        EducationLevel.BEP_OR_CAP_LEVEL,
        EducationLevel.BEP_OR_CAP_DIPLOMA,
        EducationLevel.NO_SCHOOLING_BEYOND_MANDATORY,
    }

    profile.education_level = random.choice(list(expected_cap_bep_levels))
    assert kind_to_criterion[AdministrativeCriteriaKind.CAP_BEP] in get_criteria_from_job_seeker(job_seeker)
    profile.education_level = random.choice(list(set(EducationLevel.values) - expected_cap_bep_levels | {None}))
    assert kind_to_criterion[AdministrativeCriteriaKind.CAP_BEP] not in get_criteria_from_job_seeker(job_seeker)

    profile.pole_emploi_since = AllocationDuration.MORE_THAN_24_MONTHS
    criteria = get_criteria_from_job_seeker(job_seeker)
    assert kind_to_criterion[AdministrativeCriteriaKind.DETLD] in criteria
    assert kind_to_criterion[AdministrativeCriteriaKind.DELD] not in criteria  # If DETLD is present, no need for DELD
    profile.pole_emploi_since = AllocationDuration.FROM_12_TO_23_MONTHS
    criteria = get_criteria_from_job_seeker(job_seeker)
    assert kind_to_criterion[AdministrativeCriteriaKind.DETLD] not in criteria
    assert kind_to_criterion[AdministrativeCriteriaKind.DELD] in criteria
    profile.pole_emploi_since = random.choice(
        [AllocationDuration.FROM_6_TO_11_MONTHS, AllocationDuration.LESS_THAN_6_MONTHS, None]
    )
    criteria = get_criteria_from_job_seeker(job_seeker)
    assert kind_to_criterion[AdministrativeCriteriaKind.DETLD] not in criteria
    assert kind_to_criterion[AdministrativeCriteriaKind.DELD] not in criteria

    profile.birthdate = datetime.date.today() - relativedelta(years=50)
    criteria = get_criteria_from_job_seeker(job_seeker)
    assert kind_to_criterion[AdministrativeCriteriaKind.SENIOR] in criteria
    assert kind_to_criterion[AdministrativeCriteriaKind.JEUNE] not in criteria
    profile.birthdate = datetime.date.today() - relativedelta(years=50) + datetime.timedelta(days=1)
    criteria = get_criteria_from_job_seeker(job_seeker)
    assert kind_to_criterion[AdministrativeCriteriaKind.SENIOR] not in criteria
    assert kind_to_criterion[AdministrativeCriteriaKind.JEUNE] not in criteria
    profile.birthdate = datetime.date.today() - relativedelta(years=26)
    criteria = get_criteria_from_job_seeker(job_seeker)
    assert kind_to_criterion[AdministrativeCriteriaKind.SENIOR] not in criteria
    assert kind_to_criterion[AdministrativeCriteriaKind.JEUNE] not in criteria
    profile.birthdate = datetime.date.today() - relativedelta(years=26) + datetime.timedelta(days=1)
    criteria = get_criteria_from_job_seeker(job_seeker)
    assert kind_to_criterion[AdministrativeCriteriaKind.SENIOR] not in criteria
    assert kind_to_criterion[AdministrativeCriteriaKind.JEUNE] in criteria

    for criterion_kind, boolean_field in [
        (AdministrativeCriteriaKind.ASE, "ase_exit"),
        (
            AdministrativeCriteriaKind.DETENTION_MJ,
            "detention_exit_or_ppsmj",
        ),
        (
            AdministrativeCriteriaKind.FLE,
            "low_level_in_french",
        ),
        (
            AdministrativeCriteriaKind.PI,
            "isolated_parent",
        ),
        (
            AdministrativeCriteriaKind.PM,
            "mobility_issue",
        ),
        (
            AdministrativeCriteriaKind.PSH_PR,
            "housing_issue",
        ),
        (
            AdministrativeCriteriaKind.REF_DA,
            "refugee",
        ),
        (
            AdministrativeCriteriaKind.TH,
            "rqth_employee",
        ),
    ]:
        setattr(profile, boolean_field, True)
        assert kind_to_criterion[criterion_kind] in get_criteria_from_job_seeker(job_seeker)
        setattr(profile, boolean_field, False)
        assert kind_to_criterion[criterion_kind] not in get_criteria_from_job_seeker(job_seeker)

    assert not job_seeker.zrr_city_name
    assert kind_to_criterion[AdministrativeCriteriaKind.ZRR] not in get_criteria_from_job_seeker(job_seeker)
    job_seeker = JobSeekerFactory(with_city_in_zrr=True)
    assert kind_to_criterion[AdministrativeCriteriaKind.ZRR] in get_criteria_from_job_seeker(job_seeker)
    job_seeker = JobSeekerFactory(with_city_partially_in_zrr=True)
    assert kind_to_criterion[AdministrativeCriteriaKind.ZRR] not in get_criteria_from_job_seeker(job_seeker)

    assert not job_seeker.address_in_qpv
    assert kind_to_criterion[AdministrativeCriteriaKind.QPV] not in get_criteria_from_job_seeker(job_seeker)
    job_seeker = JobSeekerFactory(with_address_in_qpv=True)
    assert kind_to_criterion[AdministrativeCriteriaKind.QPV] in get_criteria_from_job_seeker(job_seeker)
