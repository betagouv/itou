import random
from datetime import date, datetime, timedelta
from functools import partial
from unittest import mock

import pytest
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from pytest_django.asserts import assertNumQueries, assertQuerySetEqual

from itou.companies.enums import (
    CompanyKind,
    CompanySource,
    ContractType,
    ProSupportReportRecipientSource,
    ProSupportReportSolution,
)
from itou.companies.models import Company, Contract, JobDescription, ProSupportReport, SiaeACIConvergencePHC
from itou.invitations.models import EmployerInvitation
from itou.job_applications.enums import JobApplicationState
from itou.job_applications.models import JobApplication, JobApplicationTransitionLog, JobApplicationWorkflow
from itou.utils import triggers
from tests.approvals.factories import ApprovalFactory
from tests.companies.factories import (
    CompanyFactory,
    CompanyMembershipFactory,
    CompanyWith2MembershipsFactory,
    ContractFactory,
    JobDescriptionFactory,
    ProSupportReportFactory,
    ProSupportReportRequestFactory,
    SiaeConventionFactory,
)
from tests.invitations.factories import EmployerInvitationFactory
from tests.job_applications.factories import JobApplicationFactory
from tests.jobs.factories import create_test_romes_and_appellations
from tests.prescribers.factories import PrescriberMembershipFactory, PrescriberOrganizationFactory
from tests.users.factories import JobSeekerAssignmentFactory, JobSeekerFactory, ProfessionalFactory
from tests.utils.testing import normalize_fields_history


class TestCompanyFactories:
    def test_company_with_membership_factory(self):
        company = CompanyFactory(with_membership=True)
        assert company.members.count() == 1
        user = company.members.get()
        assert company.has_admin(user)

    def test_siae_with_membership_and_jobs_factory(self):
        company = CompanyFactory(romes=("N1101", "N1105"), with_membership=True, with_jobs=True)
        assert company.jobs.count() == 2

    def test_siae_with_2_memberships_factory(self):
        company = CompanyWith2MembershipsFactory()
        assert company.members.count() == 2
        assert company.active_members.count() == 2
        assert company.active_admin_members.count() == 1
        admin_user = company.active_admin_members.get()
        assert company.has_admin(admin_user)
        all_users = list(company.members.all())
        assert len(all_users) == 2
        all_users.remove(admin_user)
        assert len(all_users) == 1
        regular_user = all_users[0]
        assert not company.has_admin(regular_user)

    def test_siae_with_4_memberships_factory(self):
        company = CompanyFactory()
        CompanyMembershipFactory(company=company)
        CompanyMembershipFactory(company=company, is_admin=False)
        CompanyMembershipFactory(company=company, user__is_active=False)
        CompanyMembershipFactory(company=company, is_admin=False, user__is_active=False)
        assert company.members.count() == 4
        assert company.active_members.count() == 2
        assert company.active_admin_members.count() == 1


class TestCompanyModel:
    def test_accept_survey_url(self):
        company = CompanyFactory(kind=CompanyKind.EI, department="57")
        url = company.accept_survey_url
        assert url.startswith(f"{settings.TALLY_URL}/r/")
        assert f"id_siae={company.pk}" in url
        assert "type_siae=Entreprise+d%27insertion" in url
        assert "region=Grand+Est" in url
        assert "departement=57" in url

        # Ensure that the URL does not break when there is no department.
        company = CompanyFactory(kind=CompanyKind.AI, department="")
        assert url.startswith(f"{settings.TALLY_URL}/r/")
        url = company.accept_survey_url
        assert f"id_siae={company.pk}" in url
        assert "type_siae=Association+interm%C3%A9diaire" in url
        assert "region=" in url
        assert "departement=" in url

    def test_siren_and_nic(self):
        company = CompanyFactory(siret="12345678900001")
        assert company.siren == "123456789"
        assert company.siret_nic == "00001"

    def test_is_subject_to_iae_rules(self):
        company = CompanyFactory(kind=CompanyKind.GEIQ)
        assert not company.is_subject_to_iae_rules

        company = CompanyFactory(kind=CompanyKind.EI)
        assert company.is_subject_to_iae_rules

    def test_should_have_convention(self):
        company = CompanyFactory(kind=CompanyKind.GEIQ)
        assert not company.should_have_convention

        company = CompanyFactory(kind=CompanyKind.EI)
        assert company.should_have_convention

    def test_has_members(self):
        company_1 = CompanyFactory()
        company_2 = CompanyFactory(with_membership=True)

        assert not company_1.has_members
        assert company_2.has_members

    def test_has_member(self):
        company_1 = CompanyFactory(with_membership=True)
        company_2 = CompanyFactory(with_membership=True)

        user1 = company_1.members.get()
        user2 = company_2.members.get()

        assert company_1.has_member(user1)
        assert not company_1.has_member(user2)

        assert company_2.has_member(user2)
        assert not company_2.has_member(user1)

    def test_active_members(self):
        company = CompanyWith2MembershipsFactory(membership2__is_active=False)
        active_user_with_active_membership = company.members.first()
        active_user_with_inactive_membership = company.members.last()
        inactive_user_with_active_membership = CompanyMembershipFactory(company=company, user__is_active=False)

        assert active_user_with_active_membership in company.active_members
        assert active_user_with_inactive_membership not in company.active_members
        assert inactive_user_with_active_membership not in company.active_members

        # Deactivate a membership
        active_user_with_active_membership.is_active = False
        active_user_with_active_membership.save()

        assert active_user_with_active_membership not in company.active_members

    def test_active_admin_members(self):
        """
        Test that if a user is admin of siae_1 and regular user
        of siae_2 he is not considered as admin of siae_2.
        """
        company_1 = CompanyFactory(with_membership=True)
        company_1_admin_user = company_1.members.first()
        company_2 = CompanyFactory(with_membership=True)
        company_2.members.add(company_1_admin_user)

        assert company_1_admin_user in company_1.active_admin_members
        assert company_1_admin_user not in company_2.active_admin_members

    def test_has_admin(self):
        company_1 = CompanyWith2MembershipsFactory()
        company_1_admin_user = company_1.active_admin_members.get()
        company_1_regular_user = company_1.active_members.exclude(pk=company_1_admin_user.pk).get()
        company_2 = CompanyWith2MembershipsFactory(membership2__user=company_1_admin_user)

        assert company_1.has_member(company_1_admin_user)
        assert company_1.has_admin(company_1_admin_user)

        assert company_1.has_member(company_1_regular_user)
        assert not company_1.has_admin(company_1_regular_user)

        assert company_2.has_member(company_1_admin_user)
        assert not company_2.has_admin(company_1_admin_user)

    def test_new_signup_activation_email_to_official_contact(self, django_capture_on_commit_callbacks, mailoutbox):
        company = CompanyFactory(with_membership=True)
        token = company.get_token()
        with mock.patch("itou.utils.tokens.CompanySignupTokenGenerator.make_token", return_value=token):
            message = company.new_signup_activation_email_to_official_contact()
            with django_capture_on_commit_callbacks(execute=True):
                message.send()

            assert len(mailoutbox) == 1
            email = mailoutbox[0]
            assert "Un nouvel utilisateur souhaite rejoindre votre structure" in email.subject
            assert "Ouvrez le lien suivant pour procéder à l'inscription" in email.body
            assert company.signup_magic_link in email.body
            assert company.display_name in email.body
            assert company.siret in email.body
            assert company.kind in email.body
            assert company.auth_email in email.body
            assert company.email not in email.body
            assert email.from_email == settings.DEFAULT_FROM_EMAIL
            assert len(email.to) == 1
            assert email.to[0] == company.auth_email

    def test_activate_your_account_email(self):
        company = CompanyFactory(with_membership=True)
        with pytest.raises(ValidationError):
            company.activate_your_account_email()

        company = CompanyFactory(auth_email="")
        with pytest.raises(ValidationError):
            company.activate_your_account_email()

        company = CompanyFactory()
        email = company.activate_your_account_email()
        assert email.to == [company.auth_email]
        assert company.kind in email.subject
        assert company.name in email.subject
        assert company.kind in email.body
        assert company.siret in email.body
        assert reverse("signup:company_select") in email.body

    def test_deactivation_queryset_methods(self):
        company = CompanyFactory(subject_to_iae_rules=True)
        assert Company.objects.count() == 1
        assert Company.objects.active().count() == 1
        assert Company.objects.active_or_in_grace_period().count() == 1
        company.delete()
        assert Company.objects.count() == 0

        company = CompanyFactory(subject_to_iae_rules=True, convention__pending_grace_period=True)
        assert Company.objects.count() == 1
        assert Company.objects.active().count() == 0
        assert Company.objects.active_or_in_grace_period().count() == 1
        company.delete()
        assert Company.objects.count() == 0

        company = CompanyFactory(subject_to_iae_rules=True, convention__after_grace_period=True)
        assert Company.objects.count() == 1
        assert Company.objects.active().count() == 0
        assert Company.objects.active_or_in_grace_period().count() == 0
        company.delete()
        assert Company.objects.count() == 0

        company = CompanyFactory(kind=CompanyKind.OPCS, is_searchable=False)
        assert Company.objects.count() == 1
        assert Company.objects.active().count() == 0
        assert Company.objects.active_or_in_grace_period().count() == 0
        company.is_searchable = True
        company.save()
        assert Company.objects.count() == 1
        assert Company.objects.active().count() == 1
        assert Company.objects.active_or_in_grace_period().count() == 1
        company.delete()
        assert Company.objects.count() == 0

    def test_active_member_with_many_memberships(self):
        company_1 = CompanyWith2MembershipsFactory(membership2__is_active=False)
        user = company_1.members.filter(companymembership__is_admin=False).first()
        company_2 = CompanyWith2MembershipsFactory()
        company_2.members.add(user)

        assert user not in company_1.active_members
        assert company_1.members.count() == 2
        assert company_1.active_members.count() == 1
        assert user not in company_1.active_members
        assert company_2.members.count() == 3
        assert company_2.active_members.count() == 3

    def test_is_opcs(self):
        company = CompanyFactory(kind=CompanyKind.ACI)
        assert not company.is_opcs
        company.kind = CompanyKind.OPCS
        assert company.is_opcs

    def test_add_or_activate_membership(self, caplog):
        company = CompanyFactory()
        assert 0 == company.members.count()
        admin_user = ProfessionalFactory()
        company.add_or_activate_membership(admin_user)
        membership = company.memberships.get()
        assert membership.is_admin is True
        assert membership.is_active is True
        assert (
            f"Expired 0 invitations to companies.Company {company.pk} for user_id={admin_user.pk}." in caplog.messages
        )
        assert (
            f"Creating companies.CompanyMembership of organization_id={company.pk} "
            f"for user_id={admin_user.pk} is_admin=True."
        ) in caplog.messages

        other_user = ProfessionalFactory()
        invit1, invit2 = EmployerInvitationFactory.create_batch(
            2, email=other_user.email, company=company, sender=admin_user
        )
        invit_expired = EmployerInvitationFactory(
            email=other_user.email,
            company=company,
            sender=admin_user,
            sent_at=timezone.now() - timedelta(days=365),
        )
        invit_other = EmployerInvitationFactory(email=other_user.email)
        company.add_or_activate_membership(other_user)
        assert 2 == company.memberships.count()
        membership = company.memberships.get(user=other_user)
        assert membership.is_admin is False
        assert membership.is_active is True
        assert (
            f"Expired 2 invitations to companies.Company {company.pk} for user_id={other_user.pk}." in caplog.messages
        )
        assert (
            f"Creating companies.CompanyMembership of organization_id={company.pk} "
            f"for user_id={other_user.pk} is_admin=False."
        ) in caplog.messages
        assertQuerySetEqual(
            EmployerInvitation.objects.all(),
            [
                (invit1.pk, company.pk, admin_user.pk, other_user.email, 0),
                (invit2.pk, company.pk, admin_user.pk, other_user.email, 0),
                (invit_expired.pk, company.pk, admin_user.pk, other_user.email, 14),
                (invit_other.pk, invit_other.company_id, invit_other.sender_id, other_user.email, 14),
            ],
            transform=lambda x: (
                x.pk,
                x.company_id,
                x.sender_id,
                x.email,
                x.validity_days,
            ),
            ordered=False,
        )

        company.memberships.filter(user=other_user).update(is_active=False, is_admin=True)
        invit = EmployerInvitationFactory(email=other_user.email, company=company, sender=admin_user)
        before_joining_again = timezone.now()
        company.add_or_activate_membership(other_user)
        membership = company.memberships.get(user=other_user)
        assert membership.is_admin is False
        assert membership.is_active is True
        assert membership.joined_at > before_joining_again
        assert (
            f"Expired 1 invitations to companies.Company {company.pk} for user_id={other_user.pk}." in caplog.messages
        )
        assert (
            f"Reactivating companies.CompanyMembership of organization_id={company.pk} "
            f"for user_id={other_user.pk} is_admin=False."
        ) in caplog.messages
        invit.refresh_from_db()
        assert invit.has_expired is True

        non_professional = JobSeekerFactory()
        with pytest.raises(ValidationError):
            company.add_or_activate_membership(non_professional)

    def test_siret_from_asp_source(self):
        company = CompanyFactory(subject_to_iae_rules=True, with_membership=True, source=CompanySource.ASP)
        antenna = CompanyFactory(
            subject_to_iae_rules=True,
            with_membership=True,
            convention=company.convention,
            source=CompanySource.USER_CREATED,
        )

        assert company.siret != antenna.siret
        assert antenna.siret_from_asp_source() == company.siret

    @freeze_time("2025-06-06")
    def test_has_job_descriptions_not_updated_recently(self):
        OLD_DATE = timezone.now() - timedelta(days=61)
        RECENT_DATE = timezone.now() - timedelta(days=59)
        create_test_romes_and_appellations(("N1101", "N1105", "N1103", "N4105"))

        # No job description nor open spontaneous application
        company = CompanyFactory(spontaneous_applications_open_since=None)
        assert company.has_job_descriptions_not_updated_recently() is False

        # Spontaneous application recently updated
        company.spontaneous_applications_open_since = RECENT_DATE
        company.save()
        assert company.has_job_descriptions_not_updated_recently() is False

        # Spontaneous application updated a long time ago (>= 60 days)
        company.spontaneous_applications_open_since = OLD_DATE
        company.save()
        assert company.has_job_descriptions_not_updated_recently() is True

        # Recently updated job application
        company = CompanyFactory(spontaneous_applications_open_since=None)
        JobDescriptionFactory(company=company, created_at=RECENT_DATE, last_employer_update_at=RECENT_DATE)
        assert company.has_job_descriptions_not_updated_recently() is False

        # Job application updated a long time ago (>= 60 days)
        company = CompanyFactory(spontaneous_applications_open_since=None)
        JobDescriptionFactory(company=company, created_at=OLD_DATE, last_employer_update_at=OLD_DATE)
        assert company.has_job_descriptions_not_updated_recently() is True

        # Job application updated a long time ago (>= 60 days) but EA/EATT: no banner
        company = CompanyFactory(
            spontaneous_applications_open_since=None, kind=random.choice([CompanyKind.EA, CompanyKind.EATT])
        )
        JobDescriptionFactory(company=company, created_at=OLD_DATE, last_employer_update_at=OLD_DATE)
        assert company.has_job_descriptions_not_updated_recently() is False

    def test_siret_constraint(self):
        company = CompanyFactory()
        assert company.siret
        company.siret = company.siret[:-1]
        with (
            triggers.fake_context(),
            transaction.atomic(),
            pytest.raises(IntegrityError, match=r".*company_siret_regex.*"),
        ):
            company.save()


class TestCompanyQuerySet:
    def test_with_count_recent_received_job_applications(self):
        company = CompanyFactory()
        model = JobApplicationFactory._meta.model
        old_date = timezone.now() - timedelta(weeks=model.WEEKS_BEFORE_CONSIDERED_OLD, days=1)
        JobApplicationFactory(sent_by_prescriber_alone=True, to_company=company, created_at=old_date)

        expected = 3
        for _ in range(expected):
            JobApplicationFactory(sent_by_prescriber_alone=True, to_company=company)

        result = Company.objects.with_count_recent_received_job_apps().get(pk=company.pk)

        assert expected == result.count_recent_received_job_apps

    def test_with_computed_job_app_score(self):
        company = CompanyFactory(with_jobs=True, romes=("N1101", "N1105", "N1103", "N4105"))
        company.job_description_through.first()
        JobApplicationFactory(sent_by_prescriber_alone=True, to_company=company)
        JobApplicationFactory(sent_by_prescriber_alone=True, to_company=company)

        assert company.spontaneous_applications_open_since is not None
        expected_score = company.job_applications_received.count() / (1 + company.job_description_through.count())
        result = Company.objects.with_computed_job_app_score().get(pk=company.pk)

        active_job_descriptions = (
            Company.objects.with_count_active_job_descriptions().get(pk=company.pk).count_active_job_descriptions
        )
        assert active_job_descriptions == 4
        recent_job_apps = (
            Company.objects.with_count_recent_received_job_apps().get(pk=company.pk).count_recent_received_job_apps
        )
        assert recent_job_apps == 2
        assert expected_score == result.computed_job_app_score
        assert result.computed_job_app_score == 2 / 5

    def test_with_computed_job_app_score_no_job_opening(self):
        # No job opening means closed spontaneous applications and no active job description.
        # See `with_computed_job_app_score`.
        company = CompanyFactory(spontaneous_applications_open_since=None)
        JobApplicationFactory(sent_by_prescriber_alone=True, to_company=company)
        JobApplicationFactory(sent_by_prescriber_alone=True, to_company=company)

        expected_score = 2.0
        result = Company.objects.with_computed_job_app_score().get(pk=company.pk)

        assert expected_score == result.computed_job_app_score

    def test_with_count_active_job_descriptions(self):
        company = CompanyFactory(with_jobs=True, romes=("N1101", "N1105", "N1103", "N4105"))
        job_descriptions = company.job_description_through.all()[:3]
        for job_description in job_descriptions:
            job_description.is_active = False
        JobDescription.objects.bulk_update(job_descriptions, ["is_active"])
        result = Company.objects.with_count_active_job_descriptions().get(pk=company.pk)

        assert 1 == result.count_active_job_descriptions

    def test_with_has_active_members(self):
        company = CompanyFactory(with_membership=True)
        result = Company.objects.with_has_active_members().get(pk=company.pk)
        assert result.has_active_members

        # Deactivate members
        company = Company.objects.last()
        assert company.members.count() == 1
        membership = company.memberships.first()
        membership.is_active = False
        membership.save()

        result = Company.objects.with_has_active_members().get(pk=company.pk)
        assert not result.has_active_members

    def test_can_have_prior_action(self):
        company = CompanyFactory(not_geiq_kind=True)
        assert company.can_have_prior_action is False
        geiq = CompanyFactory(kind=CompanyKind.GEIQ)
        assert geiq.can_have_prior_action is True


class TestJobDescriptionQuerySet:
    def test_with_annotation_is_unpopular(self):
        company = CompanyFactory(with_jobs=True)
        job_seeker = JobSeekerFactory()  # We don't care if it's always the same
        siae_job_descriptions = company.job_description_through.all()
        popular_threshold = JobDescription.UNPOPULAR_THRESHOLD + 1

        # Test attribute presence
        siae_job_description = JobDescription.objects.with_annotation_is_unpopular().first()
        assert hasattr(siae_job_description, "is_unpopular")

        # Test unpopular job description
        unpopular_job_description = siae_job_descriptions[0]
        JobApplicationFactory.create_batch(
            popular_threshold - 1,
            sent_by_prescriber_alone=True,
            to_company=company,
            selected_jobs=[unpopular_job_description],
            job_seeker=job_seeker,
        )

        assert JobDescription.objects.with_annotation_is_unpopular().get(pk=unpopular_job_description.pk).is_unpopular

        # Test old job applications do not count towards popularity
        JobApplicationFactory.create_batch(
            popular_threshold,
            sent_by_prescriber_alone=True,
            to_company=company,
            selected_jobs=[unpopular_job_description],
            job_seeker=job_seeker,
            created_at=timezone.now() - timezone.timedelta(weeks=JobApplication.WEEKS_BEFORE_CONSIDERED_OLD, days=1),
        )

        assert JobDescription.objects.with_annotation_is_unpopular().get(pk=unpopular_job_description.pk).is_unpopular

        # Test popular job description
        popular_job_description = siae_job_descriptions[1]
        JobApplicationFactory.create_batch(
            popular_threshold,
            sent_by_prescriber_alone=True,
            to_company=company,
            selected_jobs=[popular_job_description],
            job_seeker=job_seeker,
        )

        assert (
            not JobDescription.objects.with_annotation_is_unpopular().get(pk=popular_job_description.pk).is_unpopular
        )

    def test_with_job_applications_count(self):
        company = CompanyFactory(with_jobs=True)
        job_description = company.job_description_through.first()
        JobApplicationFactory(sent_by_prescriber_alone=True, to_company=company, selected_jobs=[job_description])
        siae_job_description = JobDescription.objects.with_job_applications_count().get(pk=job_description.pk)
        assert hasattr(siae_job_description, "job_applications_count")
        assert siae_job_description.job_applications_count == 1

    def test_is_active(self):
        create_test_romes_and_appellations(("N1101", "N1105", "N1103", "N4105"))
        company = CompanyFactory(kind=CompanyKind.EI, convention=None)
        job = JobDescriptionFactory(company=company, is_active=False)
        assert JobDescription.objects.active().count() == 0
        job.is_active = True
        job.save(update_fields=["is_active", "updated_at"])
        assert JobDescription.objects.active().count() == 0
        company.kind = CompanyKind.GEIQ
        company.save(update_fields=["kind", "updated_at"])
        assert JobDescription.objects.active().count() == 1


class TestCompanyContractType:
    def test_choices_for_siae(self):
        # Test only for GEIQ as the logic is the same for other Siae kind.
        expected = [
            ("APPRENTICESHIP", "Contrat d'apprentissage"),
            ("PROFESSIONAL_TRAINING", "Contrat de professionalisation"),
            ("OTHER", "Autre type de contrat"),
        ]
        result = ContractType.choices_for_company(company=CompanyFactory(kind=CompanyKind.GEIQ))
        assert result == expected

        # For any ACI
        expected = [
            ("FIXED_TERM_I", "CDD insertion"),
            ("FIXED_TERM_USAGE", "CDD d'usage"),
            ("TEMPORARY", "Contrat de mission intérimaire"),
            ("PROFESSIONAL_TRAINING", "Contrat de professionalisation"),
            ("OTHER", "Autre type de contrat"),
        ]
        result = ContractType.choices_for_company(company=CompanyFactory(kind=CompanyKind.ACI))
        assert result == expected

        # For an ACI from Convergence France
        expected = [
            ("FIXED_TERM_I", "CDD insertion"),
            ("FIXED_TERM_USAGE", "CDD d'usage"),
            ("TEMPORARY", "Contrat de mission intérimaire"),
            ("PROFESSIONAL_TRAINING", "Contrat de professionalisation"),
            ("FIXED_TERM_I_PHC", "CDD-I PHC"),
            ("FIXED_TERM_I_CVG", "CDD-I CVG"),
            ("OTHER", "Autre type de contrat"),
        ]
        company = CompanyFactory(kind=CompanyKind.ACI)
        SiaeACIConvergencePHC.objects.create(siret=company.siret)
        result = ContractType.choices_for_company(company=company)
        assert result == expected

    def test_choices_for_siae_new_siae_kind(self):
        """
        A new SIAE kind has been added but it does not require specific contract types.
        This method should return all contracts except those for ACI from Convergence France.
        """
        expected = ContractType.choices

        expected.remove(("FIXED_TERM_I_PHC", "CDD-I PHC"))
        expected.remove(("FIXED_TERM_I_CVG", "CDD-I CVG"))
        result = ContractType.choices_for_company(company=CompanyFactory(kind="NEW"))
        assert result == expected


@freeze_time("2020-06-21T08:29:34")
def test_jobdescription_is_active_field_history():
    create_test_romes_and_appellations(("N1101", "N1105", "N1103", "N4105"))
    job = JobDescriptionFactory(is_active=False)
    # trigger the first .from_db() call and populate _old_is_active.
    # please note that .refresh_from_db() would call .from_db() but _old_is_active
    # would not be populated since the instances in memory would be different.
    job = JobDescription.objects.get(pk=job.pk)
    assert job._old_is_active is False
    assert job.field_history == []

    # modify the field
    job.is_active = True
    job.save(update_fields=["is_active", "updated_at"])
    job = JobDescription.objects.get(pk=job.pk)
    assert job.field_history == [
        {
            "field": "is_active",
            "from": False,
            "to": True,
            "at": "2020-06-21T08:29:34Z",
        }
    ]

    # non-modifying "change"
    job.is_active = True
    job.save(update_fields=["is_active", "updated_at"])
    job = JobDescription.objects.get(pk=job.pk)
    assert job.field_history == [
        {
            "field": "is_active",
            "from": False,
            "to": True,
            "at": "2020-06-21T08:29:34Z",
        }
    ]

    # modify again
    job.is_active = False
    job.save()
    job = JobDescription.objects.get(pk=job.pk)
    assert job.field_history == [
        {
            "field": "is_active",
            "from": False,
            "to": True,
            "at": "2020-06-21T08:29:34Z",
        },
        {
            "field": "is_active",
            "from": True,
            "to": False,
            "at": "2020-06-21T08:29:34Z",
        },
    ]


def test_company_siret_field_history():
    company = CompanyFactory(siret="00000000000000")
    assert company.fields_history == []

    company.siret = "00000000000001"
    with triggers.fake_context():
        company.save()
    company.refresh_from_db()
    assert normalize_fields_history(company.fields_history) == [
        {
            "before": {"siret": "00000000000000"},
            "after": {
                "siret": "00000000000001",
            },
            "_timestamp": "[TIMESTAMP]",
            "_context": {"fake_context": True},
        }
    ]
    assert datetime.fromisoformat(company.fields_history[-1]["_timestamp"]).timestamp() == pytest.approx(
        datetime.now().timestamp()
    )

    company.siret = "00000000000002"
    with triggers.fake_context(company=company.pk):
        company.save()
    company.refresh_from_db()
    assert normalize_fields_history(company.fields_history) == [
        {
            "before": {"siret": "00000000000000"},
            "after": {"siret": "00000000000001"},
            "_timestamp": "[TIMESTAMP]",
            "_context": {"fake_context": True},
        },
        {
            "before": {"siret": "00000000000001"},
            "after": {"siret": "00000000000002"},
            "_timestamp": "[TIMESTAMP]",
            "_context": {"fake_context": True, "company": company.pk},
        },
    ]
    assert datetime.fromisoformat(company.fields_history[-1]["_timestamp"]).timestamp() == pytest.approx(
        datetime.now().timestamp()
    )


class TestSiaeConventionModel:
    def test_siret_constraint(self):
        convention = SiaeConventionFactory()
        assert convention.siret_signature
        convention.siret_signature = convention.siret_signature[:-1]
        with pytest.raises(IntegrityError, match=r".*convention_siret_signature_regex.*"):
            convention.save()


class TestSiaeACIConvergencePHCModel:
    def test_siret_constraint(self):

        instance = SiaeACIConvergencePHC.objects.create(siret=CompanyFactory.build().siret)
        assert instance.siret
        instance.siret = instance.siret[:-1]
        with pytest.raises(IntegrityError, match=r".*aci_cvg_phc_siret.*"):
            instance.save()


class TestContractQuerySet:
    def test_ongoing(self):
        # These contracts are no longer running according to ASP data
        ContractFactory(end_date=None, company__convention__is_active=False)
        ContractFactory(end_date=timezone.localdate() - timedelta(days=1))

        contract_end_date_in_future = ContractFactory(end_date=timezone.localdate() + timedelta(days=1))
        contract_end_date_today = ContractFactory(end_date=timezone.localdate())
        contract_no_end_date_active_siae = ContractFactory(end_date=None)

        assertQuerySetEqual(
            Contract.objects.ongoing(),
            [contract_end_date_in_future, contract_end_date_today, contract_no_end_date_active_siae],
            ordered=False,
        )

    @pytest.mark.parametrize(
        "today",
        [date(2026, 11, 10), date(2027, 1, 12)],
        ids=["same_year", "new_year"],
    )
    def test_in_monthly_recap(self, today):
        first_day_of_month = today.replace(day=1)
        last_day_of_month = first_day_of_month + relativedelta(months=1, days=-1)
        first_day_of_last_month = first_day_of_month - relativedelta(months=1)
        last_day_of_last_month = first_day_of_month - timedelta(days=1)
        yesterday = today - timedelta(days=1)
        two_years_ago = today - relativedelta(years=2)
        three_years_ago = today - relativedelta(years=3)
        expired_approval = {"start_at": two_years_ago, "end_at": yesterday}

        def make_contract(end_date, **approval_kwargs):
            return ContractFactory(
                job_seeker=ApprovalFactory(**approval_kwargs).user, start_date=two_years_ago, end_date=end_date
            )

        with freeze_time(today):
            contract_ending_this_month = make_contract(last_day_of_month)
            # Unlike an ended contract, it needs no valid approval.
            contract_ending_today_with_expired_approval = make_contract(today, **expired_approval)
            contract_ending_this_month_before_hiring_elsewhere = make_contract(last_day_of_month)
            ContractFactory(
                job_seeker=contract_ending_this_month_before_hiring_elsewhere.job_seeker,
                start_date=yesterday,
                end_date=None,
            )
            # Or a renewal not declared to the ASP yet.
            contract_ended_last_month = make_contract(first_day_of_last_month)
            # Ended before the recap is sent: it needs a valid approval as well.
            contract_ended_this_month = make_contract(first_day_of_month)
            last_contract_ended_last_month = make_contract(last_day_of_last_month)
            ContractFactory(
                job_seeker=last_contract_ended_last_month.job_seeker,
                start_date=three_years_ago,
                end_date=last_day_of_last_month,
            )
            # Not in the recap.
            make_contract(last_day_of_month + timedelta(days=1))  # Or a renewal declared to the ASP.
            make_contract(first_day_of_last_month - timedelta(days=1))
            make_contract(None)
            make_contract(first_day_of_month, **expired_approval)
            contract_ended_before_hiring_elsewhere = make_contract(last_day_of_last_month)
            ContractFactory(
                job_seeker=contract_ended_before_hiring_elsewhere.job_seeker, start_date=yesterday, end_date=None
            )
            contract_ending_this_month_before_new_contract = make_contract(last_day_of_month)
            ContractFactory(
                job_seeker=contract_ending_this_month_before_new_contract.job_seeker,
                company=contract_ending_this_month_before_new_contract.company,
                start_date=yesterday,
                end_date=None,
            )
            ContractFactory(job_seeker=None, end_date=last_day_of_month)

            assertQuerySetEqual(
                Contract.objects.in_monthly_recap(),
                [
                    contract_ending_this_month,
                    contract_ending_today_with_expired_approval,
                    contract_ending_this_month_before_hiring_elsewhere,
                    contract_ended_last_month,
                    contract_ended_this_month,
                    last_contract_ended_last_month,
                ],
                ordered=False,
            )


class TestContractModel:
    def test_has_ended(self):
        # Ongoing contracts
        contract_no_enddate_active_siae = ContractFactory(end_date=None)
        contract_enddate_in_future = ContractFactory(end_date=timezone.localdate() + timedelta(days=1))
        contract_enddate_today = ContractFactory(end_date=timezone.localdate() + timedelta(days=1))
        contract_enddate_in_future_inactive_siae = ContractFactory(
            end_date=timezone.localdate() + timedelta(days=1), company__convention__is_active=False
        )

        assert not contract_no_enddate_active_siae.has_ended
        assert not contract_enddate_in_future.has_ended
        assert not contract_enddate_today.has_ended
        assert not contract_enddate_in_future_inactive_siae.has_ended

        # Ended contracts
        contract_no_enddate_inactive_siae = ContractFactory(end_date=None, company__convention__is_active=False)
        contract_no_enddate_deleted_siae = ContractFactory(end_date=None, company=None)
        contract_enddate_in_past = ContractFactory(end_date=timezone.localdate() - timedelta(days=1))

        assert contract_no_enddate_inactive_siae.has_ended
        assert contract_no_enddate_deleted_siae.has_ended
        assert contract_enddate_in_past.has_ended


class TestProSupportReportQuerySet:
    @pytest.mark.parametrize(
        "days_after_contract_end_date,expected",
        [(0, True), (10, True), (-10, False)],
        ids=["same_end_date", "contract_end_date_brought_forward", "contract_renewed"],
    )
    def test_covering_contract_end_date(self, days_after_contract_end_date, expected):
        contract = ContractFactory(end_date=timezone.localdate())
        report = ProSupportReportFactory(
            contract=contract, contract_end_date=contract.end_date + timedelta(days=days_after_contract_end_date)
        )
        assert ProSupportReport.objects.covering_contract_end_date().filter(pk=report.pk).exists() is expected


class TestProSupportReport:
    @pytest.mark.parametrize(
        "kwargs,constraint",
        [
            pytest.param(
                {"solution": ProSupportReportSolution.TRAINING},
                "prosupportreport_solution_or_orientation",
                id="solution_and_orientation",
            ),
            pytest.param(
                {"orientation": ""}, "prosupportreport_solution_or_orientation", id="no_solution_nor_orientation"
            ),
            pytest.param({"autonomy": 6}, "prosupportreport_autonomy_range", id="autonomy_out_of_range"),
        ],
    )
    def test_constraints(self, kwargs, constraint):
        with pytest.raises(IntegrityError, match=constraint):
            ProSupportReportFactory(**kwargs)

    def test_get_job_seeker_prescriber_assignment_to_notify(self):
        report = ProSupportReportFactory()
        membership = PrescriberMembershipFactory(organization__authorized=True)
        assignment = JobSeekerAssignmentFactory(
            job_seeker=report.job_seeker, professional=membership.user, prescriber_organization=membership.organization
        )
        assert report.get_job_seeker_prescriber_assignment_to_notify() == assignment

    def test_get_job_seeker_prescriber_assignment_to_notify_without_one(self):
        assert ProSupportReportFactory().get_job_seeker_prescriber_assignment_to_notify() is None

    def test_notify_prescriber(self, django_capture_on_commit_callbacks, mailoutbox):
        report = ProSupportReportFactory()
        membership = PrescriberMembershipFactory(organization__authorized=True)

        with django_capture_on_commit_callbacks(execute=True):
            report.notify_prescriber(membership.user, membership.organization, ProSupportReportRecipientSource.CHOSEN)
        assert [email.to for email in mailoutbox] == [[membership.user.email]]
        report.refresh_from_db()
        assert report.notified_prescriber == membership.user
        assert report.notified_prescriber_organization == membership.organization
        assert report.notified_prescriber_source == ProSupportReportRecipientSource.CHOSEN

    def test_unique_per_contract_end_date(self):
        report = ProSupportReportFactory()
        ProSupportReportFactory(
            contract=report.contract, contract_end_date=report.contract_end_date + timedelta(days=1)
        )
        with pytest.raises(IntegrityError, match="prosupportreport_contract_end_date_unique"):
            ProSupportReportFactory(contract=report.contract, contract_end_date=report.contract_end_date)


class TestProSupportReportRequest:
    def test_unique_per_contract_end_date(self):
        report_request = ProSupportReportRequestFactory()
        ProSupportReportRequestFactory(
            contract=report_request.contract, contract_end_date=report_request.contract_end_date + timedelta(days=1)
        )
        with pytest.raises(IntegrityError, match="prosupportreportrequest_contract_end_date_unique"):
            ProSupportReportRequestFactory(
                contract=report_request.contract, contract_end_date=report_request.contract_end_date
            )


class TestContractGetCompanyContacts:
    @staticmethod
    def make_job_application(contract, *acceptances, state=JobApplicationState.ACCEPTED):
        job_application = JobApplicationFactory(
            job_seeker=contract.job_seeker,
            to_company=contract.company,
            state=state,
            sent_by_job_seeker=True,
        )
        for accepted_by, accepted_at in acceptances:
            JobApplicationTransitionLog.objects.create(
                job_application=job_application,
                transition=JobApplicationWorkflow.TRANSITION_ACCEPT,
                to_state=JobApplicationState.ACCEPTED,
                user=accepted_by,
                timestamp=accepted_at,
            )

    def test_most_recent_advisor_still_member(self):
        contract = ContractFactory()
        now = timezone.now()
        yesterday = now - timedelta(days=1)
        five_days_ago = now - timedelta(days=5)
        ten_days_ago = now - timedelta(days=10)
        twenty_days_ago = now - timedelta(days=20)
        make_member = partial(CompanyMembershipFactory, company=contract.company, is_admin=False)
        make_assignment = partial(JobSeekerAssignmentFactory, job_seeker=contract.job_seeker, company=contract.company)
        CompanyMembershipFactory(company=contract.company, is_admin=True)
        self.make_job_application(contract, (make_member().user, now))

        # Created in the middle so that the order comes neither from the primary key nor from updated_at.
        make_assignment(professional=make_member().user, last_action_at=ten_days_ago)
        most_recent_advisor = make_member().user
        make_assignment(professional=most_recent_advisor, last_action_at=five_days_ago)
        make_assignment(professional=make_member().user, last_action_at=twenty_days_ago)
        make_assignment(professional=make_member(is_active=False).user, last_action_at=yesterday)

        assert Contract.objects.get_company_contacts() == {contract.pk: {most_recent_advisor}}

    @pytest.mark.parametrize(
        "membership_kwargs, assignment_kwargs",
        [
            pytest.param({}, {"ended": True}, id="ended_assignment"),
            pytest.param({}, {"assigned_to_unknown_advisor": True}, id="unknown_advisor"),
            pytest.param({"user__is_active": False}, {}, id="deactivated_user"),
        ],
    )
    def test_unusable_advisor(self, membership_kwargs, assignment_kwargs):
        contract = ContractFactory()
        admin = CompanyMembershipFactory(company=contract.company, is_admin=True).user
        JobSeekerAssignmentFactory(
            job_seeker=contract.job_seeker,
            company=contract.company,
            professional=CompanyMembershipFactory(company=contract.company, is_admin=False, **membership_kwargs).user,
            **assignment_kwargs,
        )

        assert Contract.objects.get_company_contacts() == {contract.pk: {admin}}

    @pytest.mark.parametrize(
        "organization_field, organization_factory",
        [
            pytest.param("company", CompanyFactory, id="other_company"),
            pytest.param(
                "prescriber_organization",
                partial(PrescriberOrganizationFactory, authorized=True),
                id="authorized_prescriber",
            ),
        ],
    )
    def test_advisor_from_another_organization(self, organization_field, organization_factory):
        contract = ContractFactory()
        admin = CompanyMembershipFactory(company=contract.company, is_admin=True).user
        JobSeekerAssignmentFactory(
            job_seeker=contract.job_seeker,
            professional=CompanyMembershipFactory(company=contract.company, is_admin=False).user,
            **{organization_field: organization_factory()},
        )

        assert Contract.objects.get_company_contacts() == {contract.pk: {admin}}

    def test_several_contracts(self):
        now = timezone.now()
        company = CompanyFactory()
        admin = CompanyMembershipFactory(company=company, is_admin=True).user
        contract_with_advisor, contract_with_accepted_application, contract_without_contact = (
            ContractFactory.create_batch(3, company=company)
        )
        # The same employees in other companies.
        other_contract_with_advisor = ContractFactory(job_seeker=contract_with_advisor.job_seeker)
        other_contract_with_accepted_application = ContractFactory(
            job_seeker=contract_with_accepted_application.job_seeker
        )
        expected_contacts = {contract_without_contact.pk: {admin}}
        for contract in [contract_with_advisor, other_contract_with_advisor]:
            advisor = CompanyMembershipFactory(company=contract.company, is_admin=False).user
            JobSeekerAssignmentFactory(job_seeker=contract.job_seeker, company=contract.company, professional=advisor)
            expected_contacts[contract.pk] = {advisor}
        for contract in [contract_with_accepted_application, other_contract_with_accepted_application]:
            accepted_by = CompanyMembershipFactory(company=contract.company, is_admin=False).user
            self.make_job_application(contract, (accepted_by, now))
            expected_contacts[contract.pk] = {accepted_by}

        with assertNumQueries(4):  # contracts, memberships, assignments, acceptances
            assert Contract.objects.get_company_contacts() == expected_contacts

    def test_last_job_application_accepted_by(self):
        contract = ContractFactory()
        now = timezone.now()
        five_days_ago = now - timedelta(days=5)
        ten_days_ago = now - timedelta(days=10)
        make_member = partial(CompanyMembershipFactory, company=contract.company, is_admin=False)
        CompanyMembershipFactory(company=contract.company, is_admin=True)
        last_accepted_by = make_member().user

        # Accepted twice: created first so that the order cannot come from the primary key.
        self.make_job_application(contract, (last_accepted_by, five_days_ago), (make_member().user, ten_days_ago))
        self.make_job_application(contract, (make_member().user, ten_days_ago))
        # More recent, but no longer accepted.
        self.make_job_application(contract, (make_member().user, now), state=JobApplicationState.CANCELLED)

        assert Contract.objects.get_company_contacts() == {contract.pk: {last_accepted_by}}

    def test_last_job_application_accepted_by_former_member(self):
        contract = ContractFactory()
        now = timezone.now()
        five_days_ago = now - timedelta(days=5)
        ten_days_ago = now - timedelta(days=10)
        admin = CompanyMembershipFactory(company=contract.company, is_admin=True).user
        former_member = CompanyMembershipFactory(company=contract.company, is_admin=False, is_active=False).user

        self.make_job_application(contract, (former_member, five_days_ago))
        # Still a member, but this is not the last job application.
        still_member = CompanyMembershipFactory(company=contract.company, is_admin=False).user
        self.make_job_application(contract, (still_member, ten_days_ago))

        assert Contract.objects.get_company_contacts() == {contract.pk: {admin}}

    @pytest.mark.parametrize(
        "assignment_kwargs",
        [
            pytest.param({"ended": True}, id="ended_assignment"),
            pytest.param({"assigned_to_unknown_advisor": True}, id="unknown_advisor"),
        ],
    )
    def test_last_job_application_accepted_by_unusable_advisor(self, assignment_kwargs):
        contract = ContractFactory()
        CompanyMembershipFactory(company=contract.company, is_admin=True)
        accepted_by = CompanyMembershipFactory(company=contract.company, is_admin=False).user
        self.make_job_application(contract, (accepted_by, timezone.now()))
        # Accepting a job application also assigns the job seeker to the professional who accepted it.
        JobSeekerAssignmentFactory(
            job_seeker=contract.job_seeker, company=contract.company, professional=accepted_by, **assignment_kwargs
        )

        assert Contract.objects.get_company_contacts() == {contract.pk: {accepted_by}}

    def test_administrators(self):
        contract = ContractFactory()
        admins = {CompanyMembershipFactory(company=contract.company, is_admin=True).user for _ in range(2)}
        CompanyMembershipFactory(company=contract.company, is_admin=False)
        CompanyMembershipFactory(company=contract.company, is_admin=True, is_active=False)

        assert Contract.objects.get_company_contacts() == {contract.pk: admins}

    def test_no_contact(self):
        contract = ContractFactory()
        CompanyMembershipFactory(company=contract.company, is_admin=False)

        assert Contract.objects.get_company_contacts() == {contract.pk: set()}
