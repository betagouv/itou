import contextlib
import datetime
import json
import random
import re
import uuid
from functools import partial
from operator import attrgetter
from unittest import mock

import freezegun
import pytest
from dateutil.relativedelta import relativedelta
from django.contrib.gis.geos import Point
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from itoutils.django.testing import assertSnapshotQueries
from pytest_django.asserts import assertNumQueries, assertQuerySetEqual, assertRedirects

from itou.approvals.models import Approval
from itou.asp.models import AllocationDuration, Commune, Country, EducationLevel, RSAAllocation
from itou.cities.models import City
from itou.companies.enums import CompanyKind
from itou.prescribers.enums import PrescriberAuthorizationStatus
from itou.prescribers.models import PrescriberOrganization
from itou.users.enums import (
    ActionKind,
    AssignmentEndReason,
    IdentityCertificationAuthorities,
    IdentityProvider,
    JobSeekerAssignmentDisplayMode,
    LackOfNIRReason,
    LackOfPoleEmploiId,
    Title,
    UserKind,
)
from itou.users.models import IdentityCertification, JobSeekerAssignment, JobSeekerProfile, User
from itou.utils import triggers
from itou.utils.mocks.address_format import BAN_GEOCODING_API_RESULTS_MOCK
from itou.utils.urls import get_absolute_url
from tests.approvals.factories import ApprovalFactory
from tests.companies.factories import (
    CompanyFactory,
    CompanyMembershipFactory,
    ContractFactory,
    ProSupportReportFactory,
)
from tests.eligibility.factories import IAEEligibilityDiagnosisFactory
from tests.prescribers.factories import (
    PrescriberMembershipFactory,
    PrescriberOrganizationFactory,
)
from tests.users.factories import (
    DEFAULT_PASSWORD,
    ItouStaffFactory,
    JobSeekerAssignmentFactory,
    JobSeekerFactory,
    JobSeekerProfileFactory,
    PrescriberFactory,
    ProfessionalFactory,
    UserFactory,
    random_user_kind_factory,
)
from tests.utils.testing import email_tracking_consent_url, normalize_fields_history


ERROR_LOG_NOT_PROFESSIONAL = "We should not try to add a JobSeekerAssignment on user=%s"


class TestQuerySet:
    def test_with_advisors_count(self):
        job_seeker = JobSeekerFactory()

        professional = PrescriberFactory()
        professional2 = PrescriberFactory()

        # active assignments (2 advisors)
        JobSeekerAssignmentFactory(job_seeker=job_seeker, professional=professional)
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker, professional=professional, prescriber_organization=PrescriberOrganizationFactory()
        )
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional=professional,
            prescriber_organization=PrescriberOrganizationFactory(),
            assigned_to_unknown_advisor=True,
        )

        # old assignments (2 advisors)
        JobSeekerAssignmentFactory(job_seeker=job_seeker, professional=professional2, ended=True)
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional=professional2,
            prescriber_organization=PrescriberOrganizationFactory(),
            ended=True,
        )
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional=professional2,
            prescriber_organization=PrescriberOrganizationFactory(),
            assigned_to_unknown_advisor=True,
            ended=True,
        )

        assert User.objects.with_advisors_count(active=None).get(pk=job_seeker.pk).advisors_nb == 4
        assert User.objects.with_advisors_count(active=True).get(pk=job_seeker.pk).active_advisors_nb == 2
        assert User.objects.with_advisors_count(active=False).get(pk=job_seeker.pk).old_advisors_nb == 2

    @freezegun.freeze_time("2026-09-22")
    def test_has_contract_ending_soon(self):
        today = timezone.localdate()

        job_seeker = ContractFactory(
            start_date=today - datetime.timedelta(days=200), end_date=today + datetime.timedelta(days=20)
        ).job_seeker
        _job_seeker2 = ContractFactory(
            start_date=today - datetime.timedelta(days=200), end_date=today + datetime.timedelta(days=31)
        ).job_seeker
        _job_seeker3 = ContractFactory(
            start_date=today - datetime.timedelta(days=200), end_date=today - datetime.timedelta(days=1)
        ).job_seeker

        assertQuerySetEqual(User.objects.has_contract_ending_soon(), [job_seeker])

    @freezegun.freeze_time("2026-09-22")
    def test_with_contract_ending_soon(self):
        today = timezone.localdate()

        job_seeker = ContractFactory(
            start_date=today - datetime.timedelta(days=200), end_date=today + datetime.timedelta(days=20)
        ).job_seeker
        job_seeker2 = ContractFactory(
            start_date=today - datetime.timedelta(days=200), end_date=today + datetime.timedelta(days=31)
        ).job_seeker
        job_seeker3 = ContractFactory(
            start_date=today - datetime.timedelta(days=200), end_date=today - datetime.timedelta(days=1)
        ).job_seeker

        job_seekers_qs = User.objects.with_contract_ending_soon()
        assert job_seekers_qs.get(pk=job_seeker.pk).contract_ending_soon is True
        assert job_seekers_qs.get(pk=job_seeker2.pk).contract_ending_soon is False
        assert job_seekers_qs.get(pk=job_seeker3.pk).contract_ending_soon is False

    @freezegun.freeze_time("2026-09-22")
    def test_at_end_of_journey(self):
        company = CompanyFactory()
        today = timezone.localdate()
        two_years_ago = today - relativedelta(years=2)
        eighteen_months_ago = today - relativedelta(months=18)
        ten_days_ago = today - datetime.timedelta(days=10)
        five_days_ago = today - datetime.timedelta(days=5)
        yesterday = today - datetime.timedelta(days=1)
        in_ten_days = today + datetime.timedelta(days=10)
        in_thirty_days = today + datetime.timedelta(days=30)
        in_thirty_one_days = today + datetime.timedelta(days=31)
        in_three_months = today + relativedelta(months=3)

        def create_employee(contract_end_date, *, contract_company=company, **kwargs):
            return ApprovalFactory(
                with_jobapplication=True,
                with_jobapplication__to_company=contract_company,
                with_ongoing_contract=True,
                with_ongoing_contract__start_date=two_years_ago,
                with_ongoing_contract__end_date=contract_end_date,
                **kwargs,
            ).user

        job_seeker_with_contract_ending_soon = create_employee(in_thirty_days)
        # The PASS IAE is still valid on its last day.
        job_seeker_with_ended_contract = create_employee(yesterday, start_at=two_years_ago, end_at=today)
        job_seeker_with_contract_ended_long_ago = create_employee(eighteen_months_ago)
        # A contract with the SIAE ending soon counts, even if another one has started elsewhere.
        job_seeker_with_contract_ending_soon_hired_elsewhere = create_employee(in_ten_days)
        ContractFactory(
            job_seeker=job_seeker_with_contract_ending_soon_hired_elsewhere,
            start_date=five_days_ago,
            end_date=in_three_months,
        )
        # Not at the end of their journey.
        create_employee(in_thirty_one_days)
        create_employee(None)
        create_employee(ten_days_ago, start_at=two_years_ago, end_at=yesterday)
        ContractFactory(company=company, start_date=two_years_ago, end_date=ten_days_ago)
        job_seeker_with_contract_ending_soon_elsewhere = create_employee(
            in_ten_days, contract_company=CompanyFactory()
        )
        job_seeker_hired_elsewhere = create_employee(ten_days_ago)
        ContractFactory(job_seeker=job_seeker_hired_elsewhere, start_date=five_days_ago, end_date=in_three_months)
        job_seeker_hired_by_unknown_company = create_employee(ten_days_ago)
        ContractFactory(
            job_seeker=job_seeker_hired_by_unknown_company,
            company=None,
            start_date=five_days_ago,
            end_date=in_three_months,
        )

        assertQuerySetEqual(
            User.objects.at_end_of_journey(siae=company),
            [
                job_seeker_with_contract_ending_soon,
                job_seeker_with_contract_ending_soon_hired_elsewhere,
                job_seeker_with_ended_contract,
                job_seeker_with_contract_ended_long_ago,
            ],
            ordered=False,
        )
        # Without a SIAE, the contracts of every company count.
        assertQuerySetEqual(
            User.objects.at_end_of_journey(),
            [
                job_seeker_with_contract_ending_soon,
                job_seeker_with_contract_ending_soon_hired_elsewhere,
                job_seeker_with_ended_contract,
                job_seeker_with_contract_ended_long_ago,
                job_seeker_with_contract_ending_soon_elsewhere,
            ],
            ordered=False,
        )

    @freezegun.freeze_time("2026-09-22")
    def test_with_end_of_journey(self):
        company = CompanyFactory()
        today = timezone.localdate()
        two_years_ago = today - relativedelta(years=2)
        yesterday = today - datetime.timedelta(days=1)
        in_ten_days = today + datetime.timedelta(days=10)
        in_three_months = today + relativedelta(months=3)

        def create_employee(contract_end_date, *, contract_company=company):
            return ApprovalFactory(
                with_jobapplication=True,
                with_jobapplication__to_company=contract_company,
                with_ongoing_contract=True,
                with_ongoing_contract__start_date=two_years_ago,
                with_ongoing_contract__end_date=contract_end_date,
            ).user

        job_seeker_with_contract_ending_soon = create_employee(in_ten_days)
        job_seeker_with_ended_contract = create_employee(yesterday)
        job_seeker_with_ongoing_contract = create_employee(in_three_months)
        job_seeker_with_ended_contract_elsewhere = create_employee(yesterday, contract_company=CompanyFactory())

        job_seekers_qs = User.objects.with_end_of_journey(siae=company)
        job_seeker = job_seekers_qs.get(pk=job_seeker_with_contract_ending_soon.pk)
        assert job_seeker.contract_ending_soon is True
        assert job_seeker.last_contract_ended_with_valid_approval is False
        job_seeker = job_seekers_qs.get(pk=job_seeker_with_ended_contract.pk)
        assert job_seeker.contract_ending_soon is False
        assert job_seeker.last_contract_ended_with_valid_approval is True
        job_seeker = job_seekers_qs.get(pk=job_seeker_with_ongoing_contract.pk)
        assert job_seeker.contract_ending_soon is False
        assert job_seeker.last_contract_ended_with_valid_approval is False
        job_seeker = job_seekers_qs.get(pk=job_seeker_with_ended_contract_elsewhere.pk)
        assert job_seeker.last_contract_ended_with_valid_approval is False

        # Without a SIAE, the last contract of any company counts.
        job_seeker = User.objects.with_end_of_journey().get(pk=job_seeker_with_ended_contract_elsewhere.pk)
        assert job_seeker.last_contract_ended_with_valid_approval is True

    def test_with_last_contract_has_pro_support_report(self):
        report = ProSupportReportFactory()
        job_seeker_without_report = ContractFactory(company=report.company).job_seeker

        job_seekers_qs = User.objects.with_last_contract_has_pro_support_report(
            siae=report.company
        ).with_last_contract_end_date(siae=report.company)
        assert job_seekers_qs.get(pk=report.job_seeker_id).last_contract_has_pro_support_report is True
        assert job_seekers_qs.get(pk=report.job_seeker_id).last_contract_end_date == report.contract.end_date
        assert job_seekers_qs.get(pk=job_seeker_without_report.pk).last_contract_has_pro_support_report is False

        # A newer contract with another company does not change the SIAE last contract.
        ContractFactory(
            job_seeker=report.job_seeker, start_date=report.contract.start_date + datetime.timedelta(days=1)
        )
        assert job_seekers_qs.get(pk=report.job_seeker_id).last_contract_has_pro_support_report is True

        # A newer contract with the SIAE has no report yet.
        newer_contract = ContractFactory(
            job_seeker=report.job_seeker,
            company=report.company,
            start_date=report.contract.start_date + datetime.timedelta(days=2),
        )
        assert job_seekers_qs.get(pk=report.job_seeker_id).last_contract_has_pro_support_report is False
        assert job_seekers_qs.get(pk=report.job_seeker_id).last_contract_end_date == newer_contract.end_date

        ProSupportReportFactory(contract=newer_contract)
        assert job_seekers_qs.get(pk=report.job_seeker_id).last_contract_has_pro_support_report is True

        # A renewal postpones the end date of the contract: its report does not cover the new end date.
        newer_contract.end_date += relativedelta(months=6)
        newer_contract.save(update_fields=["end_date", "updated_at"])
        assert job_seekers_qs.get(pk=report.job_seeker_id).last_contract_has_pro_support_report is False

    def test_with_last_contract_pro_support_report_public_id(self):
        report = ProSupportReportFactory()
        job_seeker_without_report = ContractFactory(company=report.company).job_seeker

        job_seekers_qs = User.objects.with_last_contract_pro_support_report_public_id(siae=report.company)
        assert (
            job_seekers_qs.get(pk=report.job_seeker_id).last_contract_pro_support_report_public_id == report.public_id
        )
        assert job_seekers_qs.get(pk=job_seeker_without_report.pk).last_contract_pro_support_report_public_id is None

        # A renewal postpones the end date of the contract: its report does not cover the new end date.
        contract = report.contract
        contract.end_date += relativedelta(months=6)
        contract.save(update_fields=["end_date", "updated_at"])
        assert job_seekers_qs.get(pk=report.job_seeker_id).last_contract_pro_support_report_public_id is None

        # The renewal was cancelled after a report on the new end date.
        latest_report = ProSupportReportFactory(contract=contract)
        contract.end_date -= relativedelta(months=6)
        contract.save(update_fields=["end_date", "updated_at"])
        assert (
            job_seekers_qs.get(pk=report.job_seeker_id).last_contract_pro_support_report_public_id
            == latest_report.public_id
        )


class TestManager:
    def test_get_duplicated_pole_emploi_ids(self):
        # Unique user.
        JobSeekerFactory(jobseeker_profile__pole_emploi_id="5555555A")

        # 2 users using the same `pole_emploi_id`.
        JobSeekerFactory(jobseeker_profile__pole_emploi_id="6666666B")
        JobSeekerFactory(jobseeker_profile__pole_emploi_id="6666666B")

        # 3 users using the same `pole_emploi_id`.
        JobSeekerFactory(jobseeker_profile__pole_emploi_id="7777777C")
        JobSeekerFactory(jobseeker_profile__pole_emploi_id="7777777C")
        JobSeekerFactory(jobseeker_profile__pole_emploi_id="7777777C")

        duplicated_pole_emploi_ids = User.objects.get_duplicated_pole_emploi_ids()

        expected_result = ["6666666B", "7777777C"]
        assertQuerySetEqual(duplicated_pole_emploi_ids, expected_result, ordered=False)

    def test_get_duplicates_by_pole_emploi_id(self):
        # 2 users using the same `pole_emploi_id` and different birthdates.
        JobSeekerFactory(
            jobseeker_profile__pole_emploi_id="6666666B", jobseeker_profile__birthdate=datetime.date(1988, 2, 2)
        )
        JobSeekerFactory(
            jobseeker_profile__pole_emploi_id="6666666B", jobseeker_profile__birthdate=datetime.date(2001, 12, 12)
        )

        # 2 users using the same `pole_emploi_id` and the same birthdates.
        user1 = JobSeekerFactory(
            jobseeker_profile__pole_emploi_id="7777777B", jobseeker_profile__birthdate=datetime.date(1988, 2, 2)
        )
        user2 = JobSeekerFactory(
            jobseeker_profile__pole_emploi_id="7777777B", jobseeker_profile__birthdate=datetime.date(1988, 2, 2)
        )

        # 3 users using the same `pole_emploi_id` and the same birthdates.
        user3 = JobSeekerFactory(
            jobseeker_profile__pole_emploi_id="8888888C", jobseeker_profile__birthdate=datetime.date(2002, 12, 12)
        )
        user4 = JobSeekerFactory(
            jobseeker_profile__pole_emploi_id="8888888C", jobseeker_profile__birthdate=datetime.date(2002, 12, 12)
        )
        user5 = JobSeekerFactory(
            jobseeker_profile__pole_emploi_id="8888888C", jobseeker_profile__birthdate=datetime.date(2002, 12, 12)
        )
        # + 1 user using the same `pole_emploi_id` but a different birthdate.
        JobSeekerFactory(
            jobseeker_profile__pole_emploi_id="8888888C", jobseeker_profile__birthdate=datetime.date(1978, 12, 20)
        )

        duplicated_users = User.objects.get_duplicates_by_pole_emploi_id()
        # sort sub lists in result
        for key in duplicated_users.keys():
            duplicated_users[key] = sorted(duplicated_users[key], key=attrgetter("pk"))

        expected_result = {
            "7777777B": [user1, user2],
            "8888888C": [user3, user4, user5],
        }
        assert duplicated_users == expected_result

    def test_search_by_full_name(self):
        user_1 = JobSeekerFactory(first_name="Jean-Paul", last_name="II")
        JobSeekerFactory(first_name="Jean-Michel", last_name="Relou")
        user_3 = JobSeekerFactory(first_name="Hélène", last_name="Dupont-Durant")

        assert User.objects.search_by_full_name("Jean").count() == 2
        assert User.objects.search_by_full_name("Je").count() == 2
        assert User.objects.search_by_full_name("paul").get() == user_1
        assert User.objects.search_by_full_name("Jean II").get() == user_1
        assert User.objects.search_by_full_name("helene").get() == user_3
        assert User.objects.search_by_full_name("helène").get() == user_3
        assert User.objects.search_by_full_name("DURANT").get() == user_3
        assert list(User.objects.search_by_full_name("")) == []
        assert list(User.objects.search_by_full_name("&")) == []
        assert User.objects.search_by_full_name("Paul &").get() == user_1
        assert User.objects.search_by_full_name("Paul & ").get() == user_1
        assert User.objects.search_by_full_name("Paul & Jean").get() == user_1

    def test_assigned_job_seeker_ids(self):
        """The main logic is in JobSeekerAssignment.objects.assigned_to, which is tested more thoroughly."""

        organization = PrescriberOrganizationFactory()
        prescriber = PrescriberMembershipFactory(organization=organization).user

        assignment_no_organization = JobSeekerAssignmentFactory(
            professional=prescriber, prescriber_organization=None, company=None
        )
        assignment_with_organization = JobSeekerAssignmentFactory(
            professional=prescriber, prescriber_organization=organization
        )
        assignment_coworker_organization = JobSeekerAssignmentFactory(prescriber_organization=organization)
        assertQuerySetEqual(
            User.objects.assigned_job_seeker_ids(prescriber, organization, from_all_coworkers=True),
            [
                assignment_no_organization.job_seeker.pk,
                assignment_with_organization.job_seeker.pk,
                assignment_coworker_organization.job_seeker.pk,
            ],
            ordered=False,
        )


class TestModel:
    def test_generate_unique_username(self):
        unique_username = User.generate_unique_username()
        assert unique_username == uuid.UUID(unique_username, version=4).hex

    def test_create_job_seeker_by_proxy(self, client, snapshot):
        proxy_user = ProfessionalFactory(for_snapshot=True)

        sent_emails = []

        def mock_send_email(self, **kwargs):
            sent_emails.append(self)

        user_data = {
            "email": "john@doe.com",
            "title": "M",
            "first_name": "John",
            "last_name": "Doe",
            "phone": "0610101010",
        }
        with mock.patch("django.core.mail.EmailMultiAlternatives.send", mock_send_email):
            user = User.create_job_seeker_by_proxy(
                proxy_user, acting_organization=PrescriberOrganizationFactory(for_snapshot=True), **user_data
            )

        assert user.kind == UserKind.JOB_SEEKER
        assert user.password is not None
        assert user.username is not None

        assert user.username == uuid.UUID(user.username, version=4).hex
        assert user.email == user_data["email"]
        assert user.first_name == user_data["first_name"]
        assert user.last_name == user_data["last_name"]
        assert user.phone == user_data["phone"]
        assert user.created_by == proxy_user
        assert user.last_login is None

        # An email is sent to the new user
        assert len(sent_emails) == 1
        assert sent_emails[0].to == [user.email]
        assert sent_emails[0].subject == "[TEST] Création de votre compte usager"

        # Get the token from the email for testing
        reset_url = get_absolute_url(
            reverse(
                "account_reset_password_from_key",
                kwargs={"uidb36": "1", "key": "key"},
            )
        )
        # http://localhost:8000/accounts/password/reset/key/([A-Za-z0-9]+(-[A-Za-z0-9]+)+)/
        pattern = re.sub("1-key/", r"([A-Za-z0-9]+(-[A-Za-z0-9]+)+)/", reset_url)
        password_change_url = re.search(pattern, sent_emails[0].body)[0]

        # Test the email content is valid
        assert re.sub(pattern, "[RESET PASSWORD LINK REMOVED]", sent_emails[0].body) == snapshot(
            name="email jobseeker created by proxy"
        )

        # Test the link can be used to reset password and login directly
        response = client.get(password_change_url)
        password_change_url_with_hidden_key = response.url
        post_data = {"password1": DEFAULT_PASSWORD, "password2": DEFAULT_PASSWORD}
        response = client.post(password_change_url_with_hidden_key, data=post_data)
        welcoming_tour_url = reverse("welcoming_tour:index")
        assertRedirects(response, welcoming_tour_url, fetch_redirect_response=False)
        assert user.has_verified_email
        # The proxy could not answer for the job seeker: they are asked when taking control of their account
        response = client.get(welcoming_tour_url)
        assertRedirects(response, email_tracking_consent_url(welcoming_tour_url), fetch_redirect_response=False)
        client.logout()

        # E-mail already exists, this should raise an error.
        with pytest.raises(ValidationError):
            User.create_job_seeker_by_proxy(proxy_user, **user_data)

    def test_clean_pole_emploi_fields(self):
        # Both fields cannot be empty.
        job_seeker = JobSeekerFactory(
            jobseeker_profile__pole_emploi_id="", jobseeker_profile__lack_of_pole_emploi_id_reason=""
        )
        cleaned_data = {
            "pole_emploi_id": job_seeker.jobseeker_profile.pole_emploi_id,
            "lack_of_pole_emploi_id_reason": job_seeker.jobseeker_profile.lack_of_pole_emploi_id_reason,
        }
        with pytest.raises(ValidationError):
            JobSeekerProfile.clean_pole_emploi_fields(cleaned_data)

        # If both fields are present at the same time, `pole_emploi_id` takes precedence.
        job_seeker = JobSeekerFactory(
            jobseeker_profile__pole_emploi_id="69970749",
            jobseeker_profile__lack_of_pole_emploi_id_reason=LackOfPoleEmploiId.REASON_FORGOTTEN,
        )
        cleaned_data = {
            "pole_emploi_id": job_seeker.jobseeker_profile.pole_emploi_id,
            "lack_of_pole_emploi_id_reason": job_seeker.jobseeker_profile.lack_of_pole_emploi_id_reason,
        }
        JobSeekerProfile.clean_pole_emploi_fields(cleaned_data)
        assert cleaned_data["pole_emploi_id"] == job_seeker.jobseeker_profile.pole_emploi_id
        assert cleaned_data["lack_of_pole_emploi_id_reason"] == ""

        # No exception should be raised for the following cases.

        job_seeker = JobSeekerFactory(
            jobseeker_profile__pole_emploi_id="62723349", jobseeker_profile__lack_of_pole_emploi_id_reason=""
        )
        cleaned_data = {
            "pole_emploi_id": job_seeker.jobseeker_profile.pole_emploi_id,
            "lack_of_pole_emploi_id_reason": job_seeker.jobseeker_profile.lack_of_pole_emploi_id_reason,
        }
        JobSeekerProfile.clean_pole_emploi_fields(cleaned_data)

        job_seeker = JobSeekerFactory(
            jobseeker_profile__pole_emploi_id="",
            jobseeker_profile__lack_of_pole_emploi_id_reason=LackOfPoleEmploiId.REASON_FORGOTTEN,
        )
        cleaned_data = {
            "pole_emploi_id": job_seeker.jobseeker_profile.pole_emploi_id,
            "lack_of_pole_emploi_id_reason": job_seeker.jobseeker_profile.lack_of_pole_emploi_id_reason,
        }
        JobSeekerProfile.clean_pole_emploi_fields(cleaned_data)

    def test_clean_doesnt_change_null_email(self):
        user = random_user_kind_factory(email=None)
        user.clean()
        # normalize_email should not set it to ""
        assert user.email is None

    def test_save_for_unique_email_on_create_and_update(self):
        """
        Ensure `email` is unique when using the save() method for creating or updating a User instance.
        """

        email = "juste@leblanc.com"
        JobSeekerFactory(email=email)

        # Creating a user with an existing email should raise an error.
        with pytest.raises(ValidationError):
            JobSeekerFactory(email=email)

        # Updating a user with an existing email should raise an error.
        user = JobSeekerFactory(email="francois@pignon.com")
        user.email = email
        with pytest.raises(ValidationError):
            user.save()

        # Make sure it's case insensitive.
        email = email.title()
        with pytest.raises(ValidationError):
            JobSeekerFactory(email=email)

    def test_is_handled_by_proxy(self):
        job_seeker = JobSeekerFactory()
        assert not job_seeker.is_handled_by_proxy

        prescriber = ProfessionalFactory()
        job_seeker = JobSeekerFactory(created_by=prescriber)
        assert job_seeker.is_handled_by_proxy

        # Job seeker activates his account. He is in control now!
        job_seeker.last_login = timezone.now()
        assert not job_seeker.is_handled_by_proxy

    def test_has_sso_provider(self):
        user = JobSeekerFactory()
        assert not user.has_sso_provider

        user = JobSeekerFactory(identity_provider=IdentityProvider.FRANCE_CONNECT)
        assert user.has_sso_provider

        user = JobSeekerFactory(identity_provider=IdentityProvider.FT_CONNECT)
        assert user.has_sso_provider

        user = ProfessionalFactory()
        assert user.has_sso_provider

        user = ProfessionalFactory(identity_provider=IdentityProvider.PRO_CONNECT)
        assert user.has_sso_provider

    def test_update_external_data_source_history_field(self):
        user = ProfessionalFactory()
        assert not user.external_data_source_history

        provider = IdentityProvider.FRANCE_CONNECT
        now = timezone.now()
        # Because external_data_source_history is a JSONField
        # dates are actually stored as strings in the database
        now_str = json.loads(DjangoJSONEncoder().encode(now))
        with mock.patch("django.utils.timezone.now", return_value=now):
            has_performed_update = user.update_external_data_source_history_field(
                provider=provider, field="first_name", value="Lola"
            )
        user.save()
        user.refresh_from_db()  # Retrieve object as stored in DB to get raw JSON values and avoid surprises.
        assert has_performed_update
        assert user.external_data_source_history == [
            {
                "field_name": "first_name",
                "value": "Lola",
                "source": provider.value,
                "created_at": now_str,
            }
        ]

        # Update history.
        with mock.patch("django.utils.timezone.now", return_value=now):
            has_performed_update = user.update_external_data_source_history_field(
                provider=provider, field="first_name", value="Jeanne"
            )
        user.save()
        user.refresh_from_db()
        assert has_performed_update
        assert user.external_data_source_history == [
            {
                "field_name": "first_name",
                "value": "Lola",
                "source": provider.value,
                "created_at": now_str,
            },
            {
                "field_name": "first_name",
                "value": "Jeanne",
                "source": provider.value,
                "created_at": now_str,
            },
        ]

        # Don't update the history if value is the same.
        has_performed_update = user.update_external_data_source_history_field(
            provider=provider, field="first_name", value="Jeanne"
        )
        user.save()
        user.refresh_from_db()
        assert not has_performed_update
        # NB: created_at would have changed if has_performed_update had been True since we did not use mock.patch \
        assert user.external_data_source_history == [
            {
                "field_name": "first_name",
                "value": "Lola",
                "source": provider.value,
                "created_at": now_str,
            },
            {
                "field_name": "first_name",
                "value": "Jeanne",
                "source": provider.value,
                "created_at": now_str,
            },
        ]

        # Allow storing empty values.
        with mock.patch("django.utils.timezone.now", return_value=now):
            has_performed_update = user.update_external_data_source_history_field(
                provider=provider, field="last_name", value=""
            )
        user.save()
        user.refresh_from_db()
        assert has_performed_update
        assert user.external_data_source_history == [
            {
                "field_name": "first_name",
                "value": "Lola",
                "source": provider.value,
                "created_at": now_str,
            },
            {
                "field_name": "first_name",
                "value": "Jeanne",
                "source": provider.value,
                "created_at": now_str,
            },
            {
                "field_name": "last_name",
                "value": "",
                "source": provider.value,
                "created_at": now_str,
            },
        ]

        # Allow replacing empty values.
        with mock.patch("django.utils.timezone.now", return_value=now):
            has_performed_update = user.update_external_data_source_history_field(
                provider=provider, field="last_name", value="Trombignard"
            )
        user.save()
        user.refresh_from_db()
        assert has_performed_update
        assert user.external_data_source_history == [
            {
                "field_name": "first_name",
                "value": "Lola",
                "source": provider.value,
                "created_at": now_str,
            },
            {
                "field_name": "first_name",
                "value": "Jeanne",
                "source": provider.value,
                "created_at": now_str,
            },
            {
                "field_name": "last_name",
                "value": "",
                "source": provider.value,
                "created_at": now_str,
            },
            {
                "field_name": "last_name",
                "value": "Trombignard",
                "source": provider.value,
                "created_at": now_str,
            },
        ]

    def test_is_account_creator(self):
        user = ProfessionalFactory()

        job_seeker = JobSeekerFactory(created_by=user)
        assert job_seeker.is_created_by(user)

        job_seeker = JobSeekerFactory()
        assert not job_seeker.is_created_by(user)

        job_seeker = JobSeekerFactory(created_by=ProfessionalFactory())
        assert not job_seeker.is_created_by(user)

    def test_has_verified_email(self):
        user = JobSeekerFactory()

        assert not user.has_verified_email
        address = user.emailaddress_set.create(email=user.email, verified=False)
        del user.has_verified_email
        assert not user.has_verified_email
        address.delete()

        user.emailaddress_set.create(email=user.email, verified=True)
        del user.has_verified_email
        assert user.has_verified_email

    def test_user_kind(self):
        non_staff_kinds = [UserKind.JOB_SEEKER, UserKind.PROFESSIONAL]

        for kind in non_staff_kinds:
            user = UserFactory(kind=kind, is_staff=True)
            assert not user.is_staff
        user = UserFactory(kind=UserKind.ITOU_STAFF, is_staff=False, email="test@inclusion.gouv.fr")
        assert user.is_staff

    def test_get_kind_display(self):
        job_seeker = JobSeekerFactory()
        assert "usager" == job_seeker.get_kind_display()

        professional = ProfessionalFactory()
        assert "professionnel" == professional.get_kind_display()

    def test_constraint_user_lack_of_nir_reason_or_nir(self):
        no_nir_profile = JobSeekerProfileFactory(nir="")
        # This works
        assert no_nir_profile.nir == ""
        no_nir_profile.lack_of_nir_reason = LackOfNIRReason.NO_NIR
        no_nir_profile.save()

        nir_profile = JobSeekerProfileFactory()
        # This doesn't
        assert nir_profile.nir
        nir_profile.lack_of_nir_reason = LackOfNIRReason.NO_NIR
        with pytest.raises(
            IntegrityError,
            match=".*jobseekerprofile_lack_of_nir_reason_or_nir.*",
        ):
            nir_profile.save()

    def test_get_full_name(self):
        assert JobSeekerFactory(first_name="CLÉMENT", last_name="Dupont").get_full_name() == "Clément DUPONT"
        assert (
            JobSeekerFactory(first_name="JEAN-FRANÇOIS", last_name="de Saint Exupéry").get_full_name()
            == "Jean-François DE SAINT EXUPÉRY"
        )
        assert (
            JobSeekerFactory(first_name=" marie aurore", last_name="maréchal").get_full_name()
            == "Marie Aurore MARÉCHAL"
        )

    @pytest.mark.parametrize(
        "first_name,last_name,expected",
        [
            ("Johan Sebastian", "Bach", "J***n S*******n B**h"),
            ("Max", "Weber", "M** W***r"),
            ("Charlemagne", "", "C*********e"),
            ("Salvador Felipe Jacinto", "Dalí y Domenech", "S******r F****e J*****o D**í Y D******h"),
            ("Harald", "Blue-tooth", "H****d B********h"),
            ("Llanfairpwllgwyngyllgogerychwyrndrobwllllantysiliogogogoch", "", "L**********h"),
            ("Max", "", "M**"),
            ("", "", ""),
        ],
    )
    def test_get_redacted_full_name(self, first_name, last_name, expected):
        user = JobSeekerFactory(first_name=first_name, last_name=last_name)
        assert user.get_redacted_full_name() == expected

    @pytest.mark.parametrize(
        "first_name,last_name,expected",
        [
            ("Johan Sebastian", "Bach", "Johan Sebastian B."),
            ("Max", "Weber", "Max W."),
            ("Charlemagne", "", "Charlemagne"),
            ("Salvador Felipe Jacinto", "Dalí y Domenech", "Salvador Felipe Jacinto D."),
            ("Harald", "Blue-tooth", "Harald B."),
            ("", "", ""),
            ("", "Dalí", ""),
        ],
    )
    def test_get_truncated_full_name(self, first_name, last_name, expected):
        user = JobSeekerFactory(first_name=first_name, last_name=last_name)
        assert user.get_truncated_full_name() == expected


class TestJobSeekerProfileModel:
    def setup_method(self):
        self.user = JobSeekerFactory(
            with_address=True,
            address_line_1=BAN_GEOCODING_API_RESULTS_MOCK[0]["address_line_1"],
            jobseeker_profile__education_level=random.choice(EducationLevel.values),
            jobseeker_profile__pole_emploi_since=AllocationDuration.MORE_THAN_24_MONTHS,
            born_outside_france=True,
        )
        self.profile = self.user.jobseeker_profile

    def test_job_seeker_details(self):
        self.user.title = None
        with pytest.raises(ValidationError):
            self.profile.clean_model()

        self.profile.user.title = Title.M

        # Won't raise exception
        self.profile.clean_model()

    @pytest.mark.usefixtures("mock_get_geocoding_data")
    def test_update_hexa_address(self):
        """
        Check creation of an HEXA address from job seeker address
        """
        self.profile.user.title = Title.M
        self.profile.update_hexa_address()
        self.profile.clean_model()

    @pytest.mark.usefixtures("mock_get_geocoding_data")
    def test_job_seeker_hexa_address_complete(self):
        # Nothing to validate if no address is given
        self.profile._clean_job_seeker_hexa_address()

        # If any field of the hexa address is filled
        # the whole address must be valid
        self.profile.hexa_lane_name = "Privet Drive"
        with pytest.raises(ValidationError):
            self.profile._clean_job_seeker_hexa_address()

        self.profile.hexa_lane_number = "4"
        with pytest.raises(ValidationError):
            self.profile._clean_job_seeker_hexa_address()

        self.profile.hexa_lane_type = "RUE"
        with pytest.raises(ValidationError):
            self.profile._clean_job_seeker_hexa_address()

        self.profile.hexa_post_code = "12345"
        with pytest.raises(ValidationError):
            self.profile._clean_job_seeker_hexa_address()

        # address should be complete now
        self.profile.hexa_commune = Commune.objects.order_by("?").first()
        self.profile._clean_job_seeker_hexa_address()

    @pytest.mark.usefixtures("mock_get_geocoding_data")
    def test_job_seeker_hexa_address_with_unknown_lane_type(self):
        self.profile._clean_job_seeker_hexa_address()
        user = self.profile.user
        user.address_line_1 = "8 la boutrie - caillot"
        user.address_line_2 = "saint hilaire de loulay"
        user.post_code = "85600"
        self.profile.update_hexa_address()

        # undefined lane type should fallback to "Lieu-Dit" (LD) as lane type
        assert "LD" == self.profile.hexa_lane_type

    @mock.patch("itou.common_apps.address.format.get_geocoding_data")
    def test_job_seeker_hexa_address_with_not_referenced_insee_code(self, get_geocoding_data_mock):
        get_geocoding_data_mock.return_value = {
            "additional_address": "",
            "city": "Paris",
            "insee_code": "75056",
            "lane": "Paris",
            "lane_type": "LD",
            "non_std_extension": "",
            "number": "",
            "post_code": "75001",
        }
        with pytest.raises(ValidationError, match="Le code INSEE 75056 n'est pas référencé par l'ASP"):
            self.profile.update_hexa_address()

    @mock.patch("itou.common_apps.address.format.get_geocoding_data")
    def test_job_seeker_hexa_address_when_the_ban_does_not_return_a_postal_code(self, get_geocoding_data_mock):
        City.objects.create(
            name="Saint-Martin",
            slug="saint-martin-978",
            department="978",
            coords=Point(-63.0619, 18.0859),
            post_codes=["97150"],
            code_insee="97801",
        )

        get_geocoding_data_mock.return_value = {
            "additional_address": "",
            "city": "Saint-Martin",
            "insee_code": "97801",
            "lane": "Queen Parrot Fish",
            "lane_type": "IMP",
            "non_std_extension": "",
            "number": "",
            "post_code": None,
        }
        self.profile.update_hexa_address()
        self.profile.refresh_from_db()
        assert self.profile.hexa_post_code == "97150"

    def test_job_seeker_details_complete(self):
        self.profile.user.title = None

        # No user title provided
        with pytest.raises(ValidationError):
            self.profile._clean_job_seeker_details()

        self.profile.user.title = Title.M

        # No education level provided
        self.profile.education_level = None
        with pytest.raises(ValidationError):
            self.profile._clean_job_seeker_details()

        self.profile.education_level = "00"
        self.profile._clean_job_seeker_details()

        # No birth country provided
        self.profile.birth_country = None
        with pytest.raises(ValidationError):
            self.profile._clean_job_seeker_details()

    @pytest.mark.parametrize(
        "birthdate,expected_age",
        [
            (None, None),
            (datetime.date(2005, 12, 31), 20),
            (datetime.date(2006, 1, 1), 20),
            (datetime.date(2006, 1, 2), 19),
        ],
    )
    def test_age(self, birthdate, expected_age):
        job_seeker = JobSeekerFactory(jobseeker_profile__birthdate=birthdate)
        with freezegun.freeze_time(datetime.date(2026, 1, 1)):
            assert job_seeker.jobseeker_profile.age == expected_age

    def test_job_seeker_previous_employer(self):
        """
        Check coherence of the `is_employed` field,
        and a fix about unchecked / badly checkedfield on ASP process side (`salarieEnEmploi`)
        """
        # Needed for model validation
        self.profile.user.title = Title.M
        self.profile.education_level = "00"

        self.profile.unemployed_since = AllocationDuration.MORE_THAN_24_MONTHS
        assert not self.profile.is_employed

        self.profile.unemployed_since = None
        assert self.profile.is_employed

    @pytest.mark.parametrize(
        "factory_kwargs",
        [
            {"born_in_france": True, "jobseeker_profile__birth_place": None},
            {"born_outside_france": True, "with_birth_place": True},
            {"jobseeker_profile__birth_country": None, "with_birth_place": True},
        ],
    )
    def test_valid_birth_place_and_country_constraint(self, factory_kwargs):
        profile = JobSeekerFactory().jobseeker_profile
        profile_values = JobSeekerFactory.build(**factory_kwargs).jobseeker_profile
        with (
            triggers.fake_context(),
            pytest.raises(
                IntegrityError,
                match='new row for relation ".*" violates check constraint "jobseekerprofile_birth_country_and_place"',
            ),
            transaction.atomic(),
        ):
            # Use update query to bypass model validation
            JobSeekerProfile.objects.filter(pk=profile.pk).update(
                birth_place=profile_values.birth_place,
                birth_country=profile_values.birth_country,
            )

    @pytest.mark.parametrize(
        "factory_kwargs, expect_error",
        [
            ({"has_rsa_allocation": "", "rsa_allocation_since": ""}, False),
            (
                {
                    "has_rsa_allocation": RSAAllocation.YES_WITHOUT_MARKUP,
                    "rsa_allocation_since": AllocationDuration.LESS_THAN_6_MONTHS,
                },
                False,
            ),
            (
                {
                    "has_rsa_allocation": RSAAllocation.NO,
                    "rsa_allocation_since": "",
                },
                False,
            ),
            (
                {
                    "has_rsa_allocation": RSAAllocation.YES_WITHOUT_MARKUP,
                    "rsa_allocation_since": "",
                },
                True,
            ),
            (
                {
                    "has_rsa_allocation": RSAAllocation.NO,
                    "rsa_allocation_since": AllocationDuration.MORE_THAN_24_MONTHS,
                },
                True,
            ),
            (
                {
                    "has_rsa_allocation": "",
                    "rsa_allocation_since": AllocationDuration.FROM_12_TO_23_MONTHS,
                },
                True,
            ),
        ],
    )
    def test_rsa_constraint(self, factory_kwargs, expect_error):
        ctxt = (
            pytest.raises(
                IntegrityError,
                match=(
                    'new row for relation ".*" violates check constraint "jobseekerprofile_rsa_allocation_consistency"'
                ),
            )
            if expect_error
            else contextlib.nullcontext()
        )
        profile = JobSeekerProfileFactory()
        with ctxt:
            JobSeekerProfile.objects.filter(pk=profile.pk).update(**factory_kwargs)


def user_with_approval_in_waiting_period():
    user = JobSeekerFactory()
    end_at = timezone.localdate() - relativedelta(days=30)
    start_at = end_at - datetime.timedelta(days=Approval.DEFAULT_APPROVAL_DAYS)
    # diagnosis.created_at is a datetime, approval.start_at is a date
    diagnosis_created_at = timezone.now() - datetime.timedelta(days=Approval.DEFAULT_APPROVAL_DAYS)
    approval = ApprovalFactory(
        user=user,
        start_at=start_at,
        end_at=end_at,
        eligibility_diagnosis__created_at=diagnosis_created_at,
    )
    assert approval.is_in_waiting_period
    assert not approval.eligibility_diagnosis.is_valid
    return user


class TestLatestApproval:
    def test_status_without_approval(self):
        user = JobSeekerFactory()
        assert not user.has_valid_approval
        assert not user.has_latest_approval_in_waiting_period
        assert user.latest_approval is None

    def test_status_with_valid_approval(self):
        user = JobSeekerFactory()
        approval = ApprovalFactory(user=user, start_at=timezone.localdate() - relativedelta(days=1))
        assert user.has_valid_approval
        assert not user.has_latest_approval_in_waiting_period
        assert user.latest_approval == approval

    def test_status_approval_in_waiting_period(self):
        user = user_with_approval_in_waiting_period()
        assert not user.has_valid_approval
        assert user.has_latest_approval_in_waiting_period
        assert user.latest_approval == user.latest_approval

    def test_status_approval_with_elapsed_waiting_period(self):
        user = JobSeekerFactory()
        end_at = timezone.localdate() - relativedelta(years=3)
        start_at = end_at - relativedelta(years=2)
        ApprovalFactory(user=user, start_at=start_at, end_at=end_at)
        assert not user.has_valid_approval
        assert not user.has_latest_approval_in_waiting_period
        assert user.latest_approval is None

    def test_new_approval_blocked_by_waiting_period(self):
        user = user_with_approval_in_waiting_period()

        # note (fv):
        # I had some doubts about the validity and/or the comments of some tests below.
        # After a quick meeting, comments and tests are now aligned with business expectations.
        # One point was not correctly tested: the absence of a *valid* eligibility diagnosis
        # made by an authorized prescriber in the waiting period.
        # If such a diagnosis exists when approval is in waiting period, it *can't* be renewed.
        # However, SIAE can still approve job applications for the job seeker
        # without an approval in this specific case.
        # => aligned with code

        # Waiting period cannot be bypassed for SIAE if no prescriber
        # and there is no valid eligibility diagnosis this in period
        assert user.new_approval_blocked_by_waiting_period(
            siae=CompanyFactory(kind=CompanyKind.ETTI), sender_prescriber_organization=None
        )

        # Waiting period cannot be bypassed for SIAE if unauthorized prescriber
        # and there is no valid eligibility diagnosis this in period
        assert user.new_approval_blocked_by_waiting_period(
            siae=CompanyFactory(kind=CompanyKind.ETTI),
            sender_prescriber_organization=PrescriberOrganizationFactory(),
        )

        # Waiting period is bypassed for SIAE if authorized prescriber.
        assert not user.new_approval_blocked_by_waiting_period(
            siae=CompanyFactory(kind=CompanyKind.ETTI),
            sender_prescriber_organization=PrescriberOrganizationFactory(authorized=True),
        )

        # Waiting period is bypassed for GEIQ even if no prescriber.
        assert not user.new_approval_blocked_by_waiting_period(
            siae=CompanyFactory(kind=CompanyKind.GEIQ), sender_prescriber_organization=None
        )

        # Waiting period is bypassed for GEIQ even if unauthorized prescriber.
        assert not user.new_approval_blocked_by_waiting_period(
            siae=CompanyFactory(kind=CompanyKind.GEIQ),
            sender_prescriber_organization=PrescriberOrganizationFactory(),
        )

        # Waiting period is bypassed if a valid diagnosis made by an authorized prescriber exists.
        diag = IAEEligibilityDiagnosisFactory(from_prescriber=True, job_seeker=user)
        assert not user.new_approval_blocked_by_waiting_period(
            siae=CompanyFactory(kind=CompanyKind.ETTI),
            sender_prescriber_organization=None,
        )
        diag.delete()

        # Waiting period cannot be bypassed if a valid diagnosis exists
        # but was not made by an authorized prescriber.
        diag = IAEEligibilityDiagnosisFactory(job_seeker=user, from_employer=True)
        assert user.new_approval_blocked_by_waiting_period(
            siae=CompanyFactory(kind=CompanyKind.ETTI),
            sender_prescriber_organization=None,
        )


class TestLastAssignment:
    def test_no_last_assignment(self):
        job_seeker = JobSeekerFactory()
        assert job_seeker.last_assignment is None

    def test_last_assignment(self):
        job_seeker = JobSeekerFactory()

        updated_at = datetime.datetime(2026, 1, 1, 1, 1, 11, tzinfo=datetime.UTC)
        job_seeker_assignment_1 = JobSeekerAssignmentFactory(job_seeker=job_seeker, updated_at=updated_at)
        assert job_seeker.last_assignment == job_seeker_assignment_1

        updated_at = datetime.datetime(2026, 4, 21, 12, 12, 11, tzinfo=datetime.UTC)
        job_seeker_assignment_2 = JobSeekerAssignmentFactory(updated_at=updated_at, job_seeker=job_seeker)

        del job_seeker.last_assignment  # clear cache to retrieve accurate value
        assert job_seeker.last_assignment == job_seeker_assignment_2

    def test_advisor(self):
        assignment = JobSeekerAssignmentFactory()
        assert assignment.advisor == assignment.professional

        assignment_with_unknown_advisor = JobSeekerAssignmentFactory(
            assigned_to_unknown_advisor=True, company=CompanyFactory()
        )
        assert assignment_with_unknown_advisor.advisor is None


@pytest.mark.parametrize("initial_asp_uid", ("000000000000000000000000000000", ""))
@override_settings(SECRET_KEY="test")
def test_job_seeker_profile_asp_uid(initial_asp_uid):
    profile = JobSeekerProfileFactory(user__pk=42, asp_uid=initial_asp_uid)
    assert profile.asp_uid == initial_asp_uid or "08b4e9f755a688b554a6487d96d2a0"


def test_job_seeker_profile_asp_uid_field_history():
    profile = JobSeekerProfileFactory(asp_uid="000000000000000000000000000000")
    assert profile.fields_history == []

    profile.asp_uid = "000000000000000000000000000001"
    with triggers.fake_context():
        profile.save()
    assert normalize_fields_history(profile.fields_history) == [
        {
            "before": {"asp_uid": "000000000000000000000000000000"},
            "after": {"asp_uid": "000000000000000000000000000001"},
            "_timestamp": "[TIMESTAMP]",
            "_context": {"fake_context": True},
        }
    ]
    assert datetime.datetime.fromisoformat(profile.fields_history[-1]["_timestamp"]).timestamp() == pytest.approx(
        datetime.datetime.now().timestamp()
    )

    profile.asp_uid = "000000000000000000000000000002"
    with triggers.fake_context(profile=profile.pk):
        profile.save()
    assert normalize_fields_history(profile.fields_history) == [
        {
            "before": {"asp_uid": "000000000000000000000000000000"},
            "after": {"asp_uid": "000000000000000000000000000001"},
            "_timestamp": "[TIMESTAMP]",
            "_context": {"fake_context": True},
        },
        {
            "before": {"asp_uid": "000000000000000000000000000001"},
            "after": {"asp_uid": "000000000000000000000000000002"},
            "_timestamp": "[TIMESTAMP]",
            "_context": {"fake_context": True, "profile": profile.pk},
        },
    ]
    assert datetime.datetime.fromisoformat(profile.fields_history[-1]["_timestamp"]).timestamp() == pytest.approx(
        datetime.datetime.now().timestamp()
    )


@pytest.mark.parametrize(
    "obj_attr,field,value",
    [
        pytest.param("jobseeker_profile", "asp_uid", "000000000000000000000000000002", id="asp_uid"),
        pytest.param("jobseeker_profile", "birthdate", datetime.date(2000, 1, 1), id="birthdate"),
        pytest.param("jobseeker_profile", "birth_country_id", "BAHAMAS", id="birth_country"),
        pytest.param("jobseeker_profile", "birth_place_id", "STRASBOURG", id="birth_place"),
        pytest.param("jobseeker_profile", "is_not_stalled_anymore", False, id="is_not_stalled_anymore"),
        pytest.param("jobseeker_profile", "nir", "123456789012311", id="nir"),
        pytest.param("jobseeker_profile", "pole_emploi_id", "12345678944", id="pole_emploi_id"),
        pytest.param(None, "first_name", "Dolorès", id="first_name"),
        pytest.param(None, "last_name", "Madrigal", id="last_name"),
        pytest.param(None, "title", "MME", id="title"),
        pytest.param(None, "email", "hush@madrigal.com", id="email"),
        pytest.param(None, "phone", "0612345678", id="phone"),
        pytest.param(None, "address_line_1", "Calle del encanto", id="address_line_1"),
        pytest.param(None, "address_line_2", "Finca Madrigal", id="address_line_2"),
        pytest.param(None, "post_code", "34570", id="post_code"),
        pytest.param(None, "city", "Montarnaud", id="city"),
        pytest.param(None, "email_tracking_consent", True, id="email_tracking_consent"),
        pytest.param(
            None,
            "email_tracking_consent_updated_at",
            datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
            id="email_tracking_consent_updated_at",
        ),
    ],
)
def test_user_and_job_seeker_profile_field_history(obj_attr, field, value):
    """
    Light version of `test_job_seeker_profile_asp_uid_field_history`
    that only check if keys are present because the whole
    system is already tested.
    Also, types of monitored fields are different, making testing their value
    not that obvious.
    """
    factory_kwargs = {}
    match field:
        case "birth_country_id":
            value = Country.objects.get(name=value).pk
        case "birth_place_id":
            factory_kwargs["born_in_france"] = True
            value = Commune.objects.current().get(name=value).pk
        case "title":
            # JobSeekerFactory.title being random, force its value
            # to ensure a change is made.
            factory_kwargs["title"] = "M"

    obj = JobSeekerFactory(**factory_kwargs)
    if obj_attr:
        obj = getattr(obj, obj_attr)
    assert obj.fields_history == []

    setattr(obj, field, value)
    with triggers.fake_context():
        obj.save(update_fields=[field])
    assert field in obj.fields_history[0]["after"].keys()


@pytest.mark.parametrize(
    "factory",
    [
        JobSeekerFactory,
        ProfessionalFactory,
        ProfessionalFactory,
        ProfessionalFactory,
    ],
)
def test_user_not_is_staff_nor_superuser(factory):
    factory()

    # Avoid crashing the database connection because of the IntegrityError
    with transaction.atomic():
        with pytest.raises(IntegrityError):
            User.objects.update(is_staff=True)

    # Avoid crashing the database connection because of the IntegrityError
    with transaction.atomic():
        with pytest.raises(IntegrityError):
            User.objects.update(is_superuser=True)


def test_staff_user():
    ItouStaffFactory(is_superuser=True)

    User.objects.update(is_superuser=False)

    # Avoid crashing the database connection because of the IntegrityError
    with transaction.atomic():
        with pytest.raises(IntegrityError):
            User.objects.update(is_staff=False)


def test_user_invalid_kind():
    with pytest.raises(
        ValidationError,
        match="Le type d’utilisateur est incorrect.",
    ):
        UserFactory(kind="")


def test_user_disallowed_empty_email():
    with pytest.raises(
        ValidationError,
        match="L’email ne doit pas être vide.",
    ):
        random_user_kind_factory(email="")


@pytest.mark.parametrize(
    "user_kind,profile_expected",
    [(UserKind.JOB_SEEKER, True), (UserKind.PROFESSIONAL, False)],
)
def test_save_creates_a_job_seeker_profile(user_kind, profile_expected):
    user = User(kind=user_kind)
    user.save()
    assert hasattr(user, "jobseeker_profile") == profile_expected


@freezegun.freeze_time("2022-08-10")
def test_save_erases_ft_fields_if_details_change():
    UserFactory(
        email="foobar@truc.com",
        kind=UserKind.JOB_SEEKER,
    )

    # trigger the .from_db() method, otherwise the factory would not...
    user = User.objects.get(email="foobar@truc.com")

    def reset_profile():
        user.jobseeker_profile.pe_last_certification_attempt_at = timezone.now()
        user.jobseeker_profile.pe_obfuscated_nir = "XXX_1234567890123_YYY"
        user.jobseeker_profile.save(update_fields=["pe_obfuscated_nir", "pe_last_certification_attempt_at"])
        IdentityCertification.objects.upsert_certifications(
            [
                IdentityCertification(
                    certifier=IdentityCertificationAuthorities.API_FT_RECHERCHE_INDIVIDU_CERTIFIE,
                    jobseeker_profile=user.jobseeker_profile,
                )
            ]
        )

    reset_profile()
    profile = JobSeekerProfile.objects.get(user__email="foobar@truc.com")
    profile.nir = "1234567890123"
    with triggers.fake_context():
        profile.save()
    profile.refresh_from_db()
    assert profile.pe_obfuscated_nir is None
    assert profile.pe_last_certification_attempt_at is None
    assertQuerySetEqual(profile.identity_certifications.all(), [])

    reset_profile()
    user = User.objects.get(email="foobar@truc.com")
    user.jobseeker_profile.birthdate = datetime.date(2018, 8, 22)
    with triggers.fake_context():
        user.jobseeker_profile.save()
    user.jobseeker_profile.refresh_from_db()
    assert user.jobseeker_profile.pe_obfuscated_nir is None
    assert user.jobseeker_profile.pe_last_certification_attempt_at is None
    assertQuerySetEqual(profile.identity_certifications.all(), [])

    reset_profile()
    user = User.objects.get(email="foobar@truc.com")
    user.first_name = "Wazzzzaaaa"
    with triggers.fake_context():
        user.save()
    user.jobseeker_profile.refresh_from_db()
    assert user.jobseeker_profile.pe_obfuscated_nir is None
    assert user.jobseeker_profile.pe_last_certification_attempt_at is None
    assertQuerySetEqual(profile.identity_certifications.all(), [])

    reset_profile()
    user = User.objects.get(email="foobar@truc.com")
    user.last_name = "Heyyyyyyyyy"
    with triggers.fake_context():
        user.save()
    user.jobseeker_profile.refresh_from_db()
    assert user.jobseeker_profile.pe_obfuscated_nir is None
    assert user.jobseeker_profile.pe_last_certification_attempt_at is None
    assertQuerySetEqual(profile.identity_certifications.all(), [])

    reset_profile()
    # then reload the user, and don't change anything in the monitored fields
    user = User.objects.get(email="foobar@truc.com")
    user.first_name = "Wazzzzaaaa"
    user.last_name = "Heyyyyyyyyy"
    user.email = "brutal@toto.at"  # change the email though
    with triggers.fake_context():
        user.save()
    user.jobseeker_profile.birthdate = datetime.date(2018, 8, 22)
    user.jobseeker_profile.nir = "1234567890123"
    user.jobseeker_profile.save()
    assert user.jobseeker_profile.pe_obfuscated_nir == "XXX_1234567890123_YYY"
    assert user.jobseeker_profile.pe_last_certification_attempt_at == datetime.datetime(
        2022, 8, 10, 0, 0, 0, 0, tzinfo=datetime.UTC
    )
    assertQuerySetEqual(
        profile.identity_certifications.values_list("certifier", flat=True),
        [IdentityCertificationAuthorities.API_FT_RECHERCHE_INDIVIDU_CERTIFIE],
    )


@pytest.mark.parametrize("user_active", [False, True])
@pytest.mark.parametrize("membership_active", [False, True])
@pytest.mark.parametrize("organization_authorized", [False, True])
def test_is_prescriber_with_authorized_org_memberships(user_active, membership_active, organization_authorized):
    prescriber = ProfessionalFactory(is_active=user_active)
    PrescriberMembershipFactory(
        is_active=membership_active, user=prescriber, organization__authorized=organization_authorized
    )
    assert prescriber.is_prescriber_with_authorized_org_memberships is all(
        [user_active, membership_active, organization_authorized]
    )


def test_user_first_login(client):
    user = JobSeekerFactory()
    assert user.last_login is None
    assert user.first_login is None

    client.force_login(user)
    user.refresh_from_db()
    assert user.last_login is not None
    assert user.first_login == user.last_login
    initial_first_login = user.first_login

    client.force_login(user)
    user.refresh_from_db()
    assert user.last_login != initial_first_login
    assert user.first_login == initial_first_login


class TestJobSeekerAssignment:
    @pytest.mark.parametrize(
        "prescriber_organization_factory,company_factory",
        [(PrescriberOrganizationFactory, None), (None, CompanyFactory), (None, None)],
    )
    def test_str(self, prescriber_organization_factory, company_factory):
        organization_id = prescriber_organization_factory().pk if prescriber_organization_factory else None
        company_id = company_factory().pk if company_factory else None
        assignment = JobSeekerAssignmentFactory(prescriber_organization_id=organization_id, company_id=company_id)
        assert str(assignment) == (
            f"Affectation de JobSeeker pk={assignment.job_seeker.pk} à "
            f"professional={assignment.professional.pk}, prescriber_organization={organization_id}, "
            f"company={company_id}"
        )

    @pytest.mark.parametrize("factory", [lambda: None, ProfessionalFactory, ItouStaffFactory])
    def test_upsert_only_on_job_seeker(self, factory):
        not_a_job_seeker = factory()
        prescriber = ProfessionalFactory()

        with pytest.raises(AssertionError):
            JobSeekerAssignment.objects.upsert_assignment(
                not_a_job_seeker, prescriber, None, random.choice(ActionKind.values)
            )

    @pytest.mark.parametrize("factory", [JobSeekerFactory, ItouStaffFactory])
    def test_upsert_only_for_professional(self, factory, caplog):
        not_a_professional = factory()
        job_seeker = JobSeekerFactory()

        JobSeekerAssignment.objects.upsert_assignment(
            job_seeker, not_a_professional, None, random.choice(ActionKind.values)
        )
        assert caplog.messages[0] == ERROR_LOG_NOT_PROFESSIONAL % not_a_professional.pk

    def test_upsert_professional_and_organization(self):
        job_seeker = JobSeekerFactory()
        professional = random.choice(
            [
                # FIXME
                ProfessionalFactory(),
                ProfessionalFactory(),
                ProfessionalFactory(),  # irrealistic case but technically possible
            ]
        )

        # organization is not mandatory
        JobSeekerAssignment.objects.upsert_assignment(job_seeker, professional, None, random.choice(ActionKind.values))

        # professional is mandatory
        with pytest.raises(AssertionError):
            JobSeekerAssignment.objects.upsert_assignment(job_seeker, None, None, random.choice(ActionKind.values))

    def test_upsert_new_assignment(self):
        old_assignment = JobSeekerAssignmentFactory(ended=True)
        JobSeekerAssignment.objects.upsert_assignment(
            old_assignment.job_seeker,
            old_assignment.professional,
            old_assignment.organization,
            random.choice(ActionKind.values),
        )
        JobSeekerAssignment.objects.count() == 2

    def test_unique_constraint(self):
        professional = ProfessionalFactory()
        organization = PrescriberOrganizationFactory()
        assignment = JobSeekerAssignmentFactory(professional=professional, prescriber_organization=organization)

        # upsert_assignment updates the existing assignment
        JobSeekerAssignment.objects.upsert_assignment(
            assignment.job_seeker, professional, organization, random.choice(ActionKind.values)
        )

        # no error with another value for prescriber_organization
        JobSeekerAssignmentFactory(
            job_seeker=assignment.job_seeker, professional=professional, prescriber_organization=None
        )

        def create_new_assignment_same_actors():
            JobSeekerAssignmentFactory(
                job_seeker=assignment.job_seeker, professional=professional, prescriber_organization=organization
            )

        # End the assignment
        assignment.ended_at = timezone.now()
        assignment.end_reason = AssignmentEndReason.MANUAL
        assignment.save()

        # We can make a new assingment
        create_new_assignment_same_actors()

        # Forbid another ongoing assignment with the same actors
        with pytest.raises(IntegrityError):
            create_new_assignment_same_actors()

    def test_constraint_company_and_prescriber_organization(self):
        job_seeker = JobSeekerFactory()
        professional = ProfessionalFactory()
        prescriber_organization = PrescriberOrganizationFactory()
        company = CompanyFactory()

        with pytest.raises(IntegrityError):
            JobSeekerAssignment(
                job_seeker=job_seeker,
                professional=professional,
                prescriber_organization=prescriber_organization,
                company=company,
                last_action_kind=random.choice(ActionKind.values),
            ).save()

    def test_constraint_unknown_advisor_without_organization_or_company(self):
        job_seeker = JobSeekerFactory()
        professional = ProfessionalFactory()

        with pytest.raises(IntegrityError):
            JobSeekerAssignment(
                job_seeker=job_seeker,
                professional=professional,
                prescriber_organization=None,
                company=None,
                last_action_kind=random.choice(ActionKind.values),
                assigned_to_unknown_advisor=True,
            ).save()

    @pytest.mark.parametrize(
        "with_prescriber_organization, with_company", [(True, False), (False, True), (False, False)]
    )
    def test_assign_job_seeker(self, with_prescriber_organization, with_company, snapshot):
        job_seeker = JobSeekerFactory()
        professional = ProfessionalFactory()
        prescriber_organization = PrescriberOrganizationFactory() if with_prescriber_organization else None
        company = CompanyFactory() if with_company else None
        organization = prescriber_organization or company or None

        # Creation
        with freezegun.freeze_time("2025-11-14 12:00:01"):
            with assertSnapshotQueries(snapshot(name="assignment creation sql queries")):
                JobSeekerAssignment.objects.upsert_assignment(
                    job_seeker, professional, organization, ActionKind.CREATE
                )
        assignment = JobSeekerAssignment.objects.get()
        assert assignment.job_seeker == job_seeker
        assert assignment.professional == professional
        assert assignment.prescriber_organization == prescriber_organization
        assert assignment.company == company
        assert assignment.last_action_kind == ActionKind.CREATE
        assert assignment.last_action_at == datetime.datetime(2025, 11, 14, 12, 0, 1, tzinfo=datetime.UTC)

        # Update
        with freezegun.freeze_time("2025-11-15 18:00:01"):
            with assertSnapshotQueries(snapshot(name="assignment update sql queries")):
                JobSeekerAssignment.objects.upsert_assignment(job_seeker, professional, organization, ActionKind.APPLY)
        assignment = JobSeekerAssignment.objects.get()
        assert assignment.job_seeker == job_seeker
        assert assignment.professional == professional
        assert assignment.prescriber_organization == prescriber_organization
        assert assignment.company == company
        assert assignment.last_action_kind == ActionKind.APPLY
        assert assignment.last_action_at == datetime.datetime(2025, 11, 15, 18, 0, 1, tzinfo=datetime.UTC)

    @pytest.mark.parametrize(
        "organization_factory,membership_factory",
        [
            (PrescriberOrganizationFactory, lambda org: partial(PrescriberMembershipFactory, organization=org)),
            (CompanyFactory, lambda company: partial(CompanyMembershipFactory, company=company)),
        ],
        ids=["assigned_to_pro_with_prescriber_organization", "assigned_to_pro_with_company"],
    )
    def test_assigned_to(self, organization_factory, membership_factory):
        organization = organization_factory()
        is_prescriber_organization = isinstance(organization, PrescriberOrganization)
        is_company = not is_prescriber_organization
        prescriber_organization = is_prescriber_organization and organization or None
        company = is_company and organization or None
        prescriber = membership_factory(organization)().user

        # From the prescriber as a member of no organization
        assignment_no_organization = JobSeekerAssignmentFactory(
            professional=prescriber, prescriber_organization=None, company=None
        )

        # From the prescriber as a member of the organization
        assignment_with_organization = JobSeekerAssignmentFactory(
            professional=prescriber, prescriber_organization=prescriber_organization, company=company
        )

        # From the prescriber as a member of another organization or company. We won't display those
        JobSeekerAssignmentFactory(professional=prescriber, prescriber_organization=PrescriberOrganizationFactory())
        JobSeekerAssignmentFactory(professional=prescriber, company=CompanyFactory())

        assignment_coworker_organization = JobSeekerAssignmentFactory(
            prescriber_organization=prescriber_organization, company=company
        )

        archived_assignment_no_organization = JobSeekerAssignmentFactory(professional=prescriber, ended=True)
        archived_assignment_with_organization = JobSeekerAssignmentFactory(
            professional=prescriber,
            prescriber_organization=prescriber_organization,
            company=company,
            ended=True,
        )
        archived_coworker_assignment = JobSeekerAssignmentFactory(
            prescriber_organization=prescriber_organization,
            company=company,
            ended=True,
        )

        assertQuerySetEqual(
            JobSeekerAssignment.objects.assigned_to(prescriber, organization=None),
            [assignment_no_organization, archived_assignment_no_organization],
            ordered=False,
        )

        # NB: Nothing changes as there's no organization
        assertQuerySetEqual(
            JobSeekerAssignment.objects.assigned_to(prescriber, organization=None, from_all_coworkers=True),
            [assignment_no_organization, archived_assignment_no_organization],
            ordered=False,
        )

        assertQuerySetEqual(
            JobSeekerAssignment.objects.assigned_to(prescriber, organization=organization),
            [
                assignment_no_organization,
                assignment_with_organization,
                archived_assignment_no_organization,
                archived_assignment_with_organization,
            ],
            ordered=False,
        )

        assertQuerySetEqual(
            JobSeekerAssignment.objects.assigned_to(prescriber, organization=organization, from_all_coworkers=True),
            [
                assignment_no_organization,
                assignment_with_organization,
                assignment_coworker_organization,
                archived_assignment_no_organization,
                archived_assignment_with_organization,
                archived_coworker_assignment,
            ],
            ordered=False,
        )

        assertQuerySetEqual(
            JobSeekerAssignment.objects.assigned_to(prescriber, organization=organization, archived=False),
            [assignment_no_organization, assignment_with_organization],
            ordered=False,
        )

        assertQuerySetEqual(
            JobSeekerAssignment.objects.assigned_to(
                prescriber, organization=organization, from_all_coworkers=True, archived=False
            ),
            [assignment_no_organization, assignment_with_organization, assignment_coworker_organization],
            ordered=False,
        )

        assertQuerySetEqual(
            JobSeekerAssignment.objects.assigned_to(prescriber, organization=organization, archived=True),
            [archived_assignment_no_organization, archived_assignment_with_organization],
            ordered=False,
        )

        assertQuerySetEqual(
            JobSeekerAssignment.objects.assigned_to(
                prescriber, organization=organization, from_all_coworkers=True, archived=True
            ),
            [archived_assignment_no_organization, archived_assignment_with_organization, archived_coworker_assignment],
            ordered=False,
        )

        # Make sure a job seeker isn't picked up as long as they have at least one active assignment
        JobSeekerAssignmentFactory(
            job_seeker=archived_coworker_assignment.job_seeker,
            prescriber_organization=prescriber_organization,
            company=company,
        )

        assertQuerySetEqual(
            JobSeekerAssignment.objects.assigned_to(
                prescriber, organization=organization, from_all_coworkers=True, archived=True
            ),
            [archived_assignment_no_organization, archived_assignment_with_organization],
            ordered=False,
        )

    def test_get_authorized_prescriber_assignments(self):
        now = timezone.now()
        last_week = now - datetime.timedelta(days=7)
        last_month = now - datetime.timedelta(days=30)
        job_seeker = JobSeekerFactory()
        other_job_seeker = JobSeekerFactory()

        # Created first so that the order cannot come from the primary key.
        membership = PrescriberMembershipFactory(organization__authorized=True)
        latest = JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional=membership.user,
            prescriber_organization=membership.organization,
            last_action_at=last_week,
            ended=True,
        )
        membership = PrescriberMembershipFactory(organization__authorized=True)
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional=membership.user,
            prescriber_organization=membership.organization,
            last_action_at=last_month,
        )
        other_latest = JobSeekerAssignmentFactory(
            job_seeker=other_job_seeker,
            professional=membership.user,
            prescriber_organization=membership.organization,
            last_action_at=last_month,
        )
        # More recent, but not an authorized prescriber.
        membership = PrescriberMembershipFactory(
            organization__authorization_status=PrescriberAuthorizationStatus.NOT_REQUIRED
        )
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional=membership.user,
            prescriber_organization=membership.organization,
            last_action_at=now,
        )
        membership = CompanyMembershipFactory()
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker, professional=membership.user, company=membership.company, last_action_at=now
        )
        job_seeker_without_assignment = JobSeekerFactory()

        with assertNumQueries(1):
            assignments = JobSeekerAssignment.objects.get_authorized_prescriber_assignments(
                [job_seeker.pk, other_job_seeker.pk, job_seeker_without_assignment.pk]
            )
            assert {
                job_seeker_id: (assignment.professional, assignment.prescriber_organization)
                for job_seeker_id, assignment in assignments.items()
            } == {
                job_seeker.pk: (latest.professional, latest.prescriber_organization),
                other_job_seeker.pk: (other_latest.professional, other_latest.prescriber_organization),
            }

    @pytest.mark.parametrize(
        "authorization_status",
        [
            PrescriberAuthorizationStatus.NOT_SET,
            PrescriberAuthorizationStatus.REFUSED,
        ],
        ids=str,
    )
    def test_get_authorized_prescriber_assignments_unauthorized_organization(self, authorization_status):
        membership = PrescriberMembershipFactory(organization__authorized=True)
        assignment = JobSeekerAssignmentFactory(
            professional=membership.user, prescriber_organization=membership.organization
        )
        assert JobSeekerAssignment.objects.get_authorized_prescriber_assignments([assignment.job_seeker_id]) == {
            assignment.job_seeker_id: assignment
        }

        # The authorization is no longer validated after the assignment.
        membership.organization.authorization_status = authorization_status
        membership.organization.save()
        assert JobSeekerAssignment.objects.get_authorized_prescriber_assignments([assignment.job_seeker_id]) == {}

    @pytest.mark.parametrize("deactivated", ["membership", "user"], ids=["left_organization", "deactivated_user"])
    def test_get_authorized_prescriber_assignments_inactive_member(self, deactivated):
        now = timezone.now()
        last_month = now - datetime.timedelta(days=30)
        job_seeker = JobSeekerFactory()
        membership = PrescriberMembershipFactory(organization__authorized=True)
        previous = JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional=membership.user,
            prescriber_organization=membership.organization,
            last_action_at=last_month,
        )
        membership = PrescriberMembershipFactory(organization__authorized=True)
        latest = JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional=membership.user,
            prescriber_organization=membership.organization,
            last_action_at=now,
        )
        inactive = membership if deactivated == "membership" else membership.user

        inactive.is_active = False
        inactive.save()
        assert JobSeekerAssignment.objects.get_authorized_prescriber_assignments([job_seeker.pk]) == {
            job_seeker.pk: previous
        }

        inactive.is_active = True
        inactive.save()
        assert JobSeekerAssignment.objects.get_authorized_prescriber_assignments([job_seeker.pk]) == {
            job_seeker.pk: latest
        }

    def test_get_authorized_prescriber_assignments_member_of_another_organization(self):
        now = timezone.now()
        last_month = now - datetime.timedelta(days=30)
        job_seeker = JobSeekerFactory()
        membership = PrescriberMembershipFactory(organization__authorized=True)
        other_organization_assignment = JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional=membership.user,
            prescriber_organization=membership.organization,
            last_action_at=last_month,
        )
        left_organization = PrescriberOrganizationFactory(authorized=True)
        PrescriberMembershipFactory(user=membership.user, organization=left_organization, is_active=False)
        # A coworker still active in the organization the prescriber left.
        PrescriberMembershipFactory(organization=left_organization)
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional=membership.user,
            prescriber_organization=left_organization,
            last_action_at=now,
        )

        assert JobSeekerAssignment.objects.get_authorized_prescriber_assignments([job_seeker.pk]) == {
            job_seeker.pk: other_organization_assignment
        }

    def test_is_still_member(self):
        # No organization
        assert JobSeekerAssignmentFactory().is_still_member is False

        # A company with no membership
        assignment = JobSeekerAssignmentFactory(company=CompanyFactory())
        assert assignment.is_still_member is False

        # With an active company membership
        del assignment.is_still_member  # clear cached property
        membership = CompanyMembershipFactory(company=assignment.company, user=assignment.professional)
        assert assignment.is_still_member is True

        # If the company membership is inactive
        membership.is_active = False
        membership.save()
        del assignment.is_still_member  # clear cached property
        assert assignment.is_still_member is False

        # An organization with no membership
        assignment = JobSeekerAssignmentFactory(prescriber_organization=PrescriberOrganizationFactory())
        assert assignment.is_still_member is False

        # With an active prescriber membership
        del assignment.is_still_member  # clear cached property
        membership = PrescriberMembershipFactory(
            organization=assignment.prescriber_organization, user=assignment.professional
        )
        assert assignment.is_still_member is True

        # If the prescriber membership is inactive
        membership.is_active = False
        membership.save()
        del assignment.is_still_member  # clear cached property
        assert assignment.is_still_member is False

    def test_display_mode(self):
        # No org
        assignment = JobSeekerAssignmentFactory()
        assert assignment.display_mode == JobSeekerAssignmentDisplayMode.ACTIVE_NO_ORG

        # No org and inactive
        assignment = JobSeekerAssignmentFactory(professional__is_active=False)
        assert assignment.display_mode == JobSeekerAssignmentDisplayMode.INACTIVE_NO_ORG

        # With a company and no membership
        assignment = JobSeekerAssignmentFactory(company=CompanyFactory())
        assignment.is_still_member = False
        assert assignment.display_mode == JobSeekerAssignmentDisplayMode.ACTIVE_WITH_ORG_NO_MEMBERSHIP

        # With a company membership
        assignment.is_still_member = True
        assert assignment.display_mode == JobSeekerAssignmentDisplayMode.ACTIVE_WITH_ORG_AND_MEMBERSHIP

        # Inactive with a company
        assignment = JobSeekerAssignmentFactory(company=CompanyFactory(), professional__is_active=False)
        assert assignment.display_mode == JobSeekerAssignmentDisplayMode.INACTIVE_WITH_ORG

        # With a prescriber organization and no membership
        assignment = JobSeekerAssignmentFactory(prescriber_organization=PrescriberOrganizationFactory())
        assignment.is_still_member = False
        assert assignment.display_mode == JobSeekerAssignmentDisplayMode.ACTIVE_WITH_ORG_NO_MEMBERSHIP

        # with a prescriber membership
        assignment.is_still_member = True
        assert assignment.display_mode == JobSeekerAssignmentDisplayMode.ACTIVE_WITH_ORG_AND_MEMBERSHIP

        # Inactive with a prescriber organization
        assignment = JobSeekerAssignmentFactory(
            prescriber_organization=PrescriberOrganizationFactory(), professional__is_active=False
        )
        assert assignment.display_mode == JobSeekerAssignmentDisplayMode.INACTIVE_WITH_ORG

        # With a company but assigned to a unknown user
        assignment = JobSeekerAssignmentFactory(company=CompanyFactory(), assigned_to_unknown_advisor=True)
        assert assignment.display_mode == JobSeekerAssignmentDisplayMode.UNKNOWN_ADVISOR

        # With a prescriber organization but assigned to a unknown user
        assignment = JobSeekerAssignmentFactory(
            prescriber_organization=PrescriberOrganizationFactory(), assigned_to_unknown_advisor=True
        )
        assert assignment.display_mode == JobSeekerAssignmentDisplayMode.UNKNOWN_ADVISOR
