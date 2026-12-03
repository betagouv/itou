import random
from datetime import datetime, timedelta
from unittest import mock

import pytest
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from pytest_django.asserts import assertQuerySetEqual

from itou.companies.enums import (
    CompanyKind,
    CompanySource,
    ContractType,
    ProSupportReportRecipientSource,
    ProSupportReportSolution,
)
from itou.companies.models import Company, Contract, JobDescription, ProSupportReport, SiaeACIConvergencePHC
from itou.invitations.models import EmployerInvitation
from itou.job_applications.models import JobApplication
from itou.utils import triggers
from tests.companies.factories import (
    CompanyFactory,
    CompanyMembershipFactory,
    CompanyWith2MembershipsFactory,
    ContractFactory,
    JobDescriptionFactory,
    ProSupportReportFactory,
    SiaeConventionFactory,
)
from tests.invitations.factories import EmployerInvitationFactory
from tests.job_applications.factories import JobApplicationFactory
from tests.jobs.factories import create_test_romes_and_appellations
from tests.prescribers.factories import PrescriberMembershipFactory, PrescriberOrganizationFactory
from tests.users.factories import JobSeekerAssignmentFactory, JobSeekerFactory, PrescriberFactory, ProfessionalFactory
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

    def test_get_introduction_contact(self):
        report = ProSupportReportFactory(author__membership__is_admin=False)
        assert report.get_introduction_contact() == report.author

        author_membership = report.author.companymembership_set.get()
        author_membership.is_active = False
        author_membership.save(update_fields=["is_active", "updated_at"])
        now = timezone.now()
        CompanyMembershipFactory(company=report.company, is_admin=False, user__last_login=now)
        CompanyMembershipFactory(company=report.company, user__last_login=None)
        CompanyMembershipFactory(company=report.company, user__last_login=now - timedelta(days=2))
        admin = CompanyMembershipFactory(company=report.company, user__last_login=now - timedelta(days=1)).user
        report = ProSupportReport.objects.get(pk=report.pk)  # author_has_left is cached
        assert report.get_introduction_contact() == admin

    def test_get_introduction_contact_once_the_email_is_sent(self):
        report = ProSupportReportFactory(author__membership=False, introduction_email_sent_at=timezone.now())
        report.introduction_email_recipient = report.author
        # The author left after receiving the email, an admin would be chosen today.
        CompanyMembershipFactory(company=report.company)
        assert report.get_introduction_contact() == report.author

    @pytest.mark.parametrize(
        "sent,days_from_sending_to_forward,expected",
        [(False, None, True), (True, None, False), (True, -5, False), (True, 5, True)],
        ids=["not_sent", "sent", "forwarded_before_sending", "forwarded_after_sending"],
    )
    def test_can_send_introduction_email(self, sent, days_from_sending_to_forward, expected):
        sent_at = timezone.now()
        report = ProSupportReport(
            introduction_email_sent_at=sent_at if sent else None,
            forwarded_at=(
                None
                if days_from_sending_to_forward is None
                else sent_at + timedelta(days=days_from_sending_to_forward)
            ),
        )
        assert report.can_send_introduction_email is expected

    def test_get_introduction_contact_after_a_forward(self):
        report = ProSupportReportFactory(
            author__membership=False,
            introduction_email_sent_at=timezone.now() - timedelta(days=1),
            forwarded_at=timezone.now(),
        )
        report.introduction_email_recipient = report.author
        admin = CompanyMembershipFactory(company=report.company).user
        # The coworker who receives the report gets in touch with the contact chosen today.
        assert report.get_introduction_contact() == admin

    def test_get_introduction_contact_without_admin(self):
        report = ProSupportReportFactory(author__membership=False)
        CompanyMembershipFactory(company=report.company, is_admin=False)
        assert report.get_introduction_contact() is None

    def test_get_introduction_contact_without_company(self):
        assert ProSupportReportFactory(company=None).get_introduction_contact() is None

    @freeze_time("2026-01-15 10:00")
    def test_introduction_email(self, snapshot):
        report = ProSupportReportFactory(
            for_snapshot=True, contract__job_seeker__first_name="Salomé", contract__job_seeker__last_name="Salarié"
        )
        prescriber = PrescriberFactory(for_snapshot=True, membership=False)
        email = report.introduction_email(report.author, prescriber, PrescriberOrganizationFactory(for_snapshot=True))

        assert email.to == [report.author.email]
        assert email.cc == [prescriber.email]
        assert email.reply_to == [prescriber.email]
        assert email.subject == snapshot(name="subject")
        assert email.body == snapshot(name="body")
        # The job seeker's name is only visible once logged in.
        assert "Salomé" not in email.subject + email.body
        assert "Salarié" not in email.subject + email.body

    @pytest.mark.parametrize(
        "author_phone,company_phone,expected_phone_line",
        [
            ("06 12 34 56 78", "04 94 98 76 54", "Téléphone\xa0: 06 12 34 56 78\n"),
            ("", "04 94 98 76 54", "Téléphone de la structure\xa0: 04 94 98 76 54\n"),
            ("", "", ""),
        ],
        ids=["author_phone", "company_phone", "no_phone"],
    )
    def test_introduction_email_contact_phone(self, author_phone, company_phone, expected_phone_line):
        report = ProSupportReportFactory(author__phone=author_phone, contract__company__phone=company_phone)
        email = report.introduction_email(report.author, PrescriberFactory(), PrescriberOrganizationFactory())
        assert (
            f"**{report.author.get_full_name()}**, {report.company.display_name}\n"
            f"{expected_phone_line}Adresse e-mail\xa0: {report.author.email}"
        ) in email.body

    def test_introduction_email_when_the_author_left(self):
        report = ProSupportReportFactory(author__membership=False)
        admin = CompanyMembershipFactory(company=report.company).user
        prescriber = PrescriberFactory()
        email = report.introduction_email(admin, prescriber, PrescriberOrganizationFactory())

        assert email.to == [admin.email]
        assert email.reply_to == [prescriber.email]
        assert email.subject.endswith("souhaite échanger avec vous sur un bilan de votre structure")
        assert f"par {report.author.get_full_name()}, qui a quitté votre structure" in email.body
        assert f"**{admin.get_full_name()}**, {report.company.display_name}" in email.body
        assert "vous pouvez lui transférer ce message" in email.body

    def test_organization_forward_email(self, snapshot):
        report = ProSupportReportFactory(
            for_snapshot=True,
            contract__job_seeker__first_name="Salomé",
            contract__job_seeker__last_name="Salarié",
            notified_prescriber_organization=PrescriberOrganizationFactory(for_snapshot=True),
        )
        prescriber = PrescriberFactory(for_snapshot=True, membership=False)
        email = report.organization_forward_email(prescriber)

        assert email.to == [report.notified_prescriber_organization.email]
        assert email.reply_to == [prescriber.email]
        assert email.subject == snapshot(name="subject")
        assert email.body == snapshot(name="body")
        # The job seeker's name is only visible once logged in.
        assert "Salomé" not in email.subject + email.body
        assert "Salarié" not in email.subject + email.body

    @freeze_time("2026-01-15 10:00")
    def test_notify_read(self, django_capture_on_commit_callbacks, mailoutbox, snapshot):
        report = ProSupportReportFactory(
            for_snapshot=True,
            contract__job_seeker__for_snapshot=True,
            contract__job_seeker__first_name="Salomé",
            contract__job_seeker__last_name="Salarié",
        )
        organization = PrescriberOrganizationFactory(for_snapshot=True, authorized=True)
        report.notified_prescriber = PrescriberFactory(for_snapshot=True, membership__organization=organization)
        JobSeekerAssignmentFactory(
            job_seeker=report.job_seeker, professional=report.notified_prescriber, prescriber_organization=organization
        )

        with django_capture_on_commit_callbacks(execute=True):
            report.notify_read(report.author)
        [email] = mailoutbox
        assert email.to == [report.author.email]
        assert email.subject == snapshot(name="subject")
        assert email.body == snapshot(name="body")
        # The job seeker's name is only visible once logged in.
        assert "Salomé" not in email.subject + email.body
        assert "Salarié" not in email.subject + email.body

    def test_notify_read_when_the_author_left(self, django_capture_on_commit_callbacks, mailoutbox):
        report = ProSupportReportFactory(author__membership=False, notified_prescriber=PrescriberFactory())
        JobSeekerAssignmentFactory(
            job_seeker=report.job_seeker,
            professional=report.notified_prescriber,
            prescriber_organization=PrescriberOrganizationFactory(authorized=True),
        )
        admin = CompanyMembershipFactory(company=report.company).user

        with django_capture_on_commit_callbacks(execute=True):
            report.notify_read(admin)
        [email] = mailoutbox
        assert email.to == [admin.email]
        assert email.subject.endswith("a consulté un bilan d’accompagnement de votre structure")
        assert f"par {report.author.get_full_name()}.\n" in email.body
        assert "vous pouvez lui transférer ce message" in email.body

    def test_notify_read_once_the_organization_lost_its_authorization(
        self, django_capture_on_commit_callbacks, mailoutbox
    ):
        report = ProSupportReportFactory(notified_prescriber=PrescriberFactory())
        organization = PrescriberOrganizationFactory()
        JobSeekerAssignmentFactory(
            job_seeker=report.job_seeker, professional=report.notified_prescriber, prescriber_organization=organization
        )

        with django_capture_on_commit_callbacks(execute=True):
            report.notify_read(report.author)
        [email] = mailoutbox
        assert f"{report.notified_prescriber.get_full_name()} a consulté le bilan" in email.body
        assert organization.display_name not in email.body
