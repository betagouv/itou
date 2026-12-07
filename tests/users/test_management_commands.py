import datetime
import json
from unittest import mock

import httpx
import pytest
from allauth.account import models as allauth_models
from allauth.account.models import EmailAddress
from dateutil.relativedelta import relativedelta
from django.contrib.sessions.models import Session
from django.core.management import call_command
from django.template.defaultfilters import pluralize
from django.utils import timezone
from freezegun import freeze_time
from pytest_django.asserts import assertQuerySetEqual

import itou.utils.mocks.pole_emploi as pole_emploi_api_mocks
from itou.companies.enums import CompanyKind
from itou.eligibility.models import EligibilityDiagnosis
from itou.job_applications.models import JobApplication, JobApplicationState
from itou.prescribers.enums import PrescriberOrganizationKind
from itou.users.enums import AssignmentEndReason, IdentityCertificationAuthorities, IdentityProvider
from itou.users.models import NirModificationRequest, User
from itou.utils import triggers
from itou.utils.apis.enums import PEApiRechercheIndividuExitCode
from itou.utils.apis.pole_emploi import PoleEmploiAPIBadResponse
from itou.utils.brevo import BrevoListID
from tests.approvals.factories import ApprovalFactory
from tests.companies.factories import CompanyFactory, CompanyMembershipFactory
from tests.eligibility.factories import IAEEligibilityDiagnosisFactory
from tests.institutions.factories import InstitutionFactory, InstitutionMembershipFactory
from tests.job_applications.factories import JobApplicationFactory
from tests.prescribers.factories import (
    PrescriberMembershipFactory,
    PrescriberOrganizationFactory,
)
from tests.users.factories import JobSeekerAssignmentFactory, JobSeekerFactory, ProfessionalFactory
from tests.utils.testing import check_and_filter_out_advisory_lock_messages


class TestDeduplicateJobSeekersManagementCommands:
    """
    Test the deduplication of several users.

    This is temporary and should be deleted after the release of the NIR
    which should prevent duplication.
    """

    def test_deduplicate_job_seekers(self):
        """
        Easy case : among all the duplicates, only one has a PASS IAE.
        """

        # Attributes shared by all users.
        # Deduplication is based on these values.
        kwargs = {
            "job_seeker__jobseeker_profile__pole_emploi_id": "6666666B",
            "job_seeker__jobseeker_profile__birthdate": datetime.date(2002, 12, 12),
            "with_iae_eligibility_diagnosis": True,
        }

        # Create `user1`.
        job_app1 = JobApplicationFactory(
            sent_by_prescriber_alone=True, with_approval=True, job_seeker__jobseeker_profile__nir="", **kwargs
        )
        user1 = job_app1.job_seeker

        assert user1.jobseeker_profile.nir == ""
        assert 1 == user1.approvals.count()
        assert 1 == user1.job_applications.count()
        assert 1 == user1.eligibility_diagnoses.count()

        # Create `user2`.
        job_app2 = JobApplicationFactory(
            sent_by_prescriber_alone=True, job_seeker__jobseeker_profile__nir="", **kwargs
        )
        user2 = job_app2.job_seeker

        assert user2.jobseeker_profile.nir == ""
        assert 0 == user2.approvals.count()
        assert 1 == user2.job_applications.count()
        assert 1 == user2.eligibility_diagnoses.count()

        # Create `user3`.
        job_app3 = JobApplicationFactory(sent_by_prescriber_alone=True, **kwargs)
        user3 = job_app3.job_seeker
        expected_nir = user3.jobseeker_profile.nir

        assert user3.jobseeker_profile.nir
        assert 0 == user3.approvals.count()
        assert 1 == user3.job_applications.count()
        assert 1 == user3.eligibility_diagnoses.count()

        # Merge all users into `user1`.
        call_command("deduplicate_job_seekers", verbosity=0, no_xlsx=True, wet_run=True)

        # If only one NIR exists for all the duplicates, it should
        # be reassigned to the target account.
        user1.refresh_from_db()
        assert user1.jobseeker_profile.nir == expected_nir

        assert 3 == user1.job_applications.count()
        assert 3 == user1.eligibility_diagnoses.count()
        assert 1 == user1.approvals.count()

        assert 0 == User.objects.filter(email=user2.email).count()
        assert 0 == User.objects.filter(email=user3.email).count()

        assert 0 == JobApplication.objects.filter(job_seeker=user2).count()
        assert 0 == JobApplication.objects.filter(job_seeker=user3).count()

        assert 0 == EligibilityDiagnosis.objects.filter(job_seeker=user2).count()
        assert 0 == EligibilityDiagnosis.objects.filter(job_seeker=user3).count()

    def test_deduplicate_job_seekers_without_empty_sender_field(self):
        """
        Easy case: among all the duplicates, only one has a PASS IAE.
        Ensure that the `sender` field is never left empty.
        """

        # Attributes shared by all users.
        # Deduplication is based on these values.
        kwargs = {
            "job_seeker__jobseeker_profile__pole_emploi_id": "6666666B",
            "job_seeker__jobseeker_profile__birthdate": datetime.date(2002, 12, 12),
        }

        # Create `user1` through a job application sent by him.
        job_app1 = JobApplicationFactory(sent_by_job_seeker=True, job_seeker__jobseeker_profile__nir="", **kwargs)
        user1 = job_app1.job_seeker

        assert 1 == user1.job_applications.count()
        assert job_app1.sender == user1

        # Create `user2` through a job application sent by him.
        job_app2 = JobApplicationFactory(sent_by_job_seeker=True, job_seeker__jobseeker_profile__nir="", **kwargs)
        user2 = job_app2.job_seeker

        assert 1 == user2.job_applications.count()
        assert job_app2.sender == user2

        # Create `user3` through a job application sent by a prescriber.
        job_app3 = JobApplicationFactory(
            sent_by_prescriber_alone=True, job_seeker__jobseeker_profile__nir="", **kwargs
        )
        user3 = job_app3.job_seeker
        assert job_app3.sender != user3
        job_app3_sender = job_app3.sender  # The sender is a prescriber.

        # Ensure that `user1` will always be the target into which duplicates will be merged
        # by attaching a PASS IAE to him.
        assert 0 == user1.approvals.count()
        assert 0 == user2.approvals.count()
        assert 0 == user3.approvals.count()
        ApprovalFactory(user=user1)

        # Merge all users into `user1`.
        call_command("deduplicate_job_seekers", verbosity=0, no_xlsx=True, wet_run=True)

        assert 3 == user1.job_applications.count()

        job_app1.refresh_from_db()
        job_app2.refresh_from_db()
        job_app3.refresh_from_db()

        assert job_app1.sender == user1
        assert job_app2.sender == user1  # The sender must now be user1.
        assert job_app3.sender == job_app3_sender  # The sender must still be a prescriber.

        assert 0 == User.objects.filter(email=user2.email).count()
        assert 0 == User.objects.filter(email=user3.email).count()

        assert 0 == JobApplication.objects.filter(job_seeker=user2).count()
        assert 0 == JobApplication.objects.filter(job_seeker=user3).count()

        assert 0 == EligibilityDiagnosis.objects.filter(job_seeker=user2).count()
        assert 0 == EligibilityDiagnosis.objects.filter(job_seeker=user3).count()

    def test_hard_deduplicate_job_seekers(self):
        """
        Hard case : all the duplicates have their own Approval
        """

        # Attributes shared by all users.
        # Deduplication is based on these values.
        kwargs = {
            "job_seeker__jobseeker_profile__pole_emploi_id": "6666666B",
            "job_seeker__jobseeker_profile__birthdate": datetime.date(2002, 12, 12),
        }

        # Create `user1`.
        job_app1 = JobApplicationFactory(
            sent_by_prescriber_alone=True, with_approval=True, job_seeker__jobseeker_profile__nir="", **kwargs
        )
        user1 = job_app1.job_seeker

        # Create `user2` through a job application sent by him.
        job_app2 = JobApplicationFactory(
            sent_by_job_seeker=True,
            with_approval=True,
            job_seeker__jobseeker_profile__nir="",
            with_iae_eligibility_diagnosis=True,
            **kwargs,
        )
        user2 = job_app2.job_seeker

        # Launch command
        call_command("deduplicate_job_seekers", verbosity=0, no_xlsx=True, wet_run=True)

        # It doesn't crash but users haven't been merged
        assertQuerySetEqual(
            JobApplication.objects.values_list("job_seeker_id", flat=True), [user1.pk, user2.pk], ordered=False
        )


@freeze_time("2023-03-06 11:40:01")
def test_shorten_active_sessions():
    expired_session = Session.objects.create(
        session_key="expired",
        expire_date=datetime.datetime(2023, 3, 6, tzinfo=datetime.UTC),
    )
    almost_expired_session = Session.objects.create(
        session_key="almost_expired",
        expire_date=datetime.datetime(2023, 3, 6, 12, tzinfo=datetime.UTC),
    )
    Session.objects.create(
        session_key="active",
        expire_date=datetime.datetime(2023, 3, 7, tzinfo=datetime.UTC),
    )

    call_command("shorten_active_sessions")
    assert list(Session.objects.all().order_by("expire_date").values_list("session_key", "expire_date")) == [
        ("expired", expired_session.expire_date),
        ("almost_expired", almost_expired_session.expire_date),
        ("active", timezone.now() + relativedelta(hours=1)),
    ]


CONSENT_CATCH_UP_ERROR = (
    "Some email tracking consents may not have reached Brevo. Once the issue is fixed, run "
    "`send_users_to_brevo --wet-run --email-tracking-consent-days N`, with N covering every day since "
    "the last successful run."
)


class TestCommandSendUsersToBrevo:
    @pytest.fixture(autouse=True)
    def setup(self, settings, respx_mock, mocker):
        settings.BREVO_API_KEY = "BREVO_API_KEY"
        # The daily import and the consent update send several requests, each one but the first waits
        mocker.patch("itou.utils.brevo.time.sleep")
        self.import_mock = respx_mock.post(f"{settings.BREVO_API_URL}/contacts/import").mock(
            return_value=httpx.Response(202, json={"processId": 106})
        )

    def imports(self, *, update_existing_contacts=False):
        """Return the payloads of the daily import, or of the email tracking consent update."""
        payloads = [json.loads(call.request.content) for call in self.import_mock.calls]
        return [payload for payload in payloads if payload["updateExistingContacts"] is update_existing_contacts]

    @freeze_time("2023-05-01T23:30:00Z")
    def test_wet_run_siae(self, caplog, snapshot):
        for kind in set(CompanyKind) - set(CompanyKind.siae_kinds()):
            CompanyMembershipFactory(company__kind=kind, user__identity_provider=IdentityProvider.PRO_CONNECT)
        # Missing verified email and not using ProConnect
        CompanyMembershipFactory(company__kind=CompanyKind.EI, user__identity_provider=IdentityProvider.DJANGO)
        not_primary = CompanyMembershipFactory(
            company__kind=CompanyKind.EI, user__identity_provider=IdentityProvider.DJANGO
        ).user
        EmailAddress.objects.create(user=not_primary, email=not_primary.email, primary=False, verified=True)
        # Inactive memberships are ignored.
        CompanyMembershipFactory(user__with_verified_email=True, company__kind=CompanyKind.EI, is_active=False)
        # Inactive users are ignored.
        CompanyMembershipFactory(user__with_verified_email=True, user__is_active=False, company__kind=CompanyKind.EI)
        # New email not verified is ignored when not using ProConnect
        changed_email = CompanyMembershipFactory(
            user__with_verified_email=True,
            company__kind=CompanyKind.EI,
            user__identity_provider=IdentityProvider.DJANGO,
        ).user
        changed_email.email = "changed@mailinator.com"
        with triggers.fake_context():
            changed_email.save(update_fields=["email"])

        annie = ProfessionalFactory(
            first_name="Annie",
            last_name="Amma",
            email="annie.amma@mailinator.com",
            identity_provider=IdentityProvider.PRO_CONNECT,
            email_tracking_consent=True,
        )
        bob = ProfessionalFactory(
            first_name="Bob",
            last_name="Bailey",
            email="bob.bailey@mailinator.com",
            identity_provider=IdentityProvider.PRO_CONNECT,
        )
        cindy = ProfessionalFactory(
            first_name="Cindy",
            last_name="Cinnamon",
            email="cindy.cinnamon@mailinator.com",
            identity_provider=IdentityProvider.PRO_CONNECT,
        )
        dave = ProfessionalFactory(
            first_name="Dave",
            last_name="Doll",
            email="dave.doll@mailinator.com",
            identity_provider=IdentityProvider.PRO_CONNECT,
        )
        eve = ProfessionalFactory(
            first_name="Eve",
            last_name="Ebi",
            email="eve.ebi@mailinator.com",
            identity_provider=IdentityProvider.PRO_CONNECT,
        )
        CompanyMembershipFactory(user=annie, company__kind=CompanyKind.EI)
        CompanyMembershipFactory(user=bob, company__kind=CompanyKind.AI)
        CompanyMembershipFactory(user=cindy, company__kind=CompanyKind.ACI)
        CompanyMembershipFactory(user=dave, company__kind=CompanyKind.ETTI)
        CompanyMembershipFactory(user=eve, company__kind=CompanyKind.EITI)

        call_command("send_users_to_brevo", wet_run=True)

        assert self.imports() == [
            {
                "listIds": [BrevoListID.EMPLOYERS],
                "emailBlacklist": False,
                "smsBlacklist": False,
                "updateExistingContacts": False,
                "emptyContactsAttributes": False,
                "jsonBody": [
                    {
                        "email": "annie.amma@mailinator.com",
                        "attributes": {
                            "prenom": "Annie",
                            "nom": "AMMA",
                            "date_inscription": "2023-05-02",
                            "type": "employeur",
                            "_PIXEL_TRACKING_CONSENT": "Yes",
                        },
                    },
                    {
                        "email": "bob.bailey@mailinator.com",
                        "attributes": {
                            "prenom": "Bob",
                            "nom": "BAILEY",
                            "date_inscription": "2023-05-02",
                            "type": "employeur",
                            "_PIXEL_TRACKING_CONSENT": "No",
                        },
                    },
                    {
                        "email": "cindy.cinnamon@mailinator.com",
                        "attributes": {
                            "prenom": "Cindy",
                            "nom": "CINNAMON",
                            "date_inscription": "2023-05-02",
                            "type": "employeur",
                            "_PIXEL_TRACKING_CONSENT": "No",
                        },
                    },
                    {
                        "email": "dave.doll@mailinator.com",
                        "attributes": {
                            "prenom": "Dave",
                            "nom": "DOLL",
                            "date_inscription": "2023-05-02",
                            "type": "employeur",
                            "_PIXEL_TRACKING_CONSENT": "No",
                        },
                    },
                    {
                        "email": "eve.ebi@mailinator.com",
                        "attributes": {
                            "prenom": "Eve",
                            "nom": "EBI",
                            "date_inscription": "2023-05-02",
                            "type": "employeur",
                            "_PIXEL_TRACKING_CONSENT": "No",
                        },
                    },
                ],
            },
        ]
        assert caplog.record_tuples == snapshot(name="send_users_to_brevo_siae")

    @freeze_time("2023-05-02")
    def test_wet_run_prescribers(self, caplog, snapshot):
        pe = PrescriberOrganizationFactory(france_travail=True)
        other_org = PrescriberOrganizationFactory(kind=PrescriberOrganizationKind.ML, authorized=True)
        alice = ProfessionalFactory(
            first_name="Alice",
            last_name="Aamar",
            email="alice.aamar@mailinator.com",
        )
        PrescriberMembershipFactory(user=alice, organization=pe)
        justin = ProfessionalFactory(
            first_name="Justin",
            last_name="Wood",
            email="justin.wood@mailinator.com",
        )
        PrescriberMembershipFactory(user=justin, organization=other_org)

        for organization in [pe, other_org]:
            # Ignored, email is not the primary email.
            not_primary = PrescriberMembershipFactory(
                organization=organization, user__identity_provider=IdentityProvider.DJANGO
            ).user
            EmailAddress.objects.create(user=not_primary, email=not_primary.email, primary=False, verified=True)
            # Inactive users are ignored.
            PrescriberMembershipFactory(
                user__is_active=False, user__with_verified_email=True, organization=organization
            )
            # New email not verified is ignored when not using ProConnect
            changed_email = PrescriberMembershipFactory(
                user__with_verified_email=True,
                organization=organization,
                user__identity_provider=IdentityProvider.DJANGO,
            ).user
            changed_email.email = f"changed+{organization}@mailinator.com"
            with triggers.fake_context():
                changed_email.save(update_fields=["email"])

        call_command("send_users_to_brevo", wet_run=True)

        assert self.imports() == [
            {
                "listIds": [BrevoListID.PRESCRIBERS],
                "emailBlacklist": False,
                "smsBlacklist": False,
                "updateExistingContacts": False,
                "emptyContactsAttributes": False,
                "jsonBody": [
                    {
                        "email": "alice.aamar@mailinator.com",
                        "attributes": {
                            "prenom": "Alice",
                            "nom": "AAMAR",
                            "date_inscription": "2023-05-02",
                            "type": "prescripteur habilité",
                            "_PIXEL_TRACKING_CONSENT": "No",
                        },
                    },
                    {
                        "email": "justin.wood@mailinator.com",
                        "attributes": {
                            "prenom": "Justin",
                            "nom": "WOOD",
                            "date_inscription": "2023-05-02",
                            "type": "prescripteur habilité",
                            "_PIXEL_TRACKING_CONSENT": "No",
                        },
                    },
                ],
            },
        ]
        assert caplog.record_tuples == snapshot(name="send_users_to_brevo_prescribers")

    @freeze_time("2023-05-02")
    def test_wet_run_orienteurs(self, caplog, snapshot):
        # Prescribers without memberships are ignored
        ProfessionalFactory(
            first_name="Billy",
            last_name="Boo",
            email="billy.boo@mailinator.com",
        )
        sonny = ProfessionalFactory(
            first_name="Sonny",
            last_name="Sunder",
            email="sonny.sunder@mailinator.com",
        )
        # Inactive memberships are also ignored.
        PrescriberMembershipFactory(user=sonny, is_active=False)
        # Members of unauthorized organizations are orienteurs.
        timmy = ProfessionalFactory(
            first_name="Timmy",
            last_name="Timber",
            email="timmy.timber@mailinator.com",
        )
        PrescriberMembershipFactory(user=timmy, organization__kind=PrescriberOrganizationKind.OTHER)
        # Inactive users are ignored.
        ProfessionalFactory(
            with_verified_email=True,
            is_active=False,
            date_joined=datetime.datetime(2023, 1, 12, tzinfo=datetime.UTC),
        )
        # Ignored, email is not the primary email when not using ProConnect
        not_primary = ProfessionalFactory(identity_provider=IdentityProvider.DJANGO)
        EmailAddress.objects.create(user=not_primary, email=not_primary.email, primary=False, verified=True)
        # New email not verified is ignored.
        changed_email = ProfessionalFactory(with_verified_email=True, identity_provider=IdentityProvider.DJANGO)
        changed_email.email = "changed@mailinator.com"
        with triggers.fake_context():
            changed_email.save(update_fields=["email"])

        call_command("send_users_to_brevo", wet_run=True)

        assert self.imports() == [
            {
                "listIds": [BrevoListID.PRESCRIBERS],
                "emailBlacklist": False,
                "smsBlacklist": False,
                "updateExistingContacts": False,
                "emptyContactsAttributes": False,
                "jsonBody": [
                    {
                        "email": "timmy.timber@mailinator.com",
                        "attributes": {
                            "prenom": "Timmy",
                            "nom": "TIMBER",
                            "date_inscription": "2023-05-02",
                            "type": "orienteur",
                            "_PIXEL_TRACKING_CONSENT": "No",
                        },
                    },
                ],
            },
        ]
        assert caplog.record_tuples == snapshot(name="send_users_to_brevo_orienteurs")

    @freeze_time("2025-02-25")
    def test_wet_run_job_seekers(self, caplog, snapshot):
        billy = JobSeekerFactory(
            first_name="Billy",
            last_name="Boo",
            email="billy.boo@mailinator.com",
            with_ban_geoloc_address=True,
            with_verified_email=True,
        )
        JobSeekerFactory(
            first_name="Sonny",
            last_name="Sunder",
            email="sonny.sunder@mailinator.com",
            date_joined=datetime.datetime(2025, 1, 25, tzinfo=timezone.get_current_timezone()),
            with_verified_email=True,
        )
        JobSeekerFactory(
            first_name="Timmy",
            last_name="Timber",
            email="timmy.timber@mailinator.com",
            is_active=False,
            with_verified_email=True,
        )
        valery = JobSeekerFactory(
            first_name="Valery",
            last_name="Vanda",
            email="valery.vanda@mailinator.com",
            identity_provider=IdentityProvider.FT_CONNECT,
            with_ban_geoloc_address=True,
        )
        not_primary = JobSeekerFactory()
        EmailAddress.objects.create(user=not_primary, email=not_primary.email, primary=False, verified=True)
        not_verified = JobSeekerFactory()
        allauth_models.EmailAddress.objects.create(
            user=not_verified,
            email="new@mailinator.com",
            primary=True,
            verified=False,
        )

        call_command("send_users_to_brevo", wet_run=True)

        assert self.imports() == [
            {
                "listIds": [BrevoListID.CANDIDATS],
                "emailBlacklist": False,
                "smsBlacklist": False,
                "updateExistingContacts": False,
                "emptyContactsAttributes": False,
                "jsonBody": [
                    {
                        "email": "billy.boo@mailinator.com",
                        "attributes": {
                            "prenom": "Billy",
                            "nom": "BOO",
                            "date_inscription": "2025-02-25",
                            "departement": "67",
                            "id": billy.pk,
                            "_PIXEL_TRACKING_CONSENT": "No",
                        },
                    },
                    {
                        "email": "valery.vanda@mailinator.com",
                        "attributes": {
                            "prenom": "Valery",
                            "nom": "VANDA",
                            "date_inscription": "2025-02-25",
                            "departement": "67",
                            "id": valery.pk,
                            "_PIXEL_TRACKING_CONSENT": "No",
                        },
                    },
                ],
            },
        ]
        assert caplog.record_tuples == snapshot(name="send_users_to_brevo_job_seekers")

    @freeze_time("2025-02-25")
    def test_wet_run_stalled_job_seekers(self, caplog):
        long_ago = datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC)
        billy = JobSeekerFactory(
            first_name="Billy",
            last_name="Boo",
            email="billy.boo@mailinator.com",
            date_joined=long_ago,
            # Needed to fill the department field.
            with_ban_geoloc_address=True,
            with_verified_email=True,
            jobseeker_profile__is_stalled=True,
        )
        # Stalled and recently joined: sent once
        sonny = JobSeekerFactory(
            first_name="Sonny",
            last_name="Sunder",
            email="sonny.sunder@mailinator.com",
            with_ban_geoloc_address=True,
            with_verified_email=True,
            jobseeker_profile__is_stalled=True,
        )
        # Not stalled anymore: ignored
        JobSeekerFactory(
            date_joined=long_ago,
            with_verified_email=True,
            jobseeker_profile__is_stalled=True,
            jobseeker_profile__is_not_stalled_anymore=True,
        )
        # Not stalled: ignored
        JobSeekerFactory(date_joined=long_ago, with_verified_email=True)

        call_command("send_users_to_brevo", wet_run=True)

        assert "Job seekers count: 2" in caplog.messages
        assert self.imports() == [
            {
                "listIds": [BrevoListID.CANDIDATS],
                "emailBlacklist": False,
                "smsBlacklist": False,
                "updateExistingContacts": False,
                "emptyContactsAttributes": False,
                "jsonBody": [
                    {
                        "email": "billy.boo@mailinator.com",
                        "attributes": {
                            "prenom": "Billy",
                            "nom": "BOO",
                            "date_inscription": "2024-01-01",
                            "departement": "67",
                            "id": billy.pk,
                            "_PIXEL_TRACKING_CONSENT": "No",
                        },
                    },
                    {
                        "email": "sonny.sunder@mailinator.com",
                        "attributes": {
                            "prenom": "Sonny",
                            "nom": "SUNDER",
                            "date_inscription": "2025-02-25",
                            "departement": "67",
                            "id": sonny.pk,
                            "_PIXEL_TRACKING_CONSENT": "No",
                        },
                    },
                ],
            },
        ]

    @freeze_time("2025-06-25")
    def test_wet_run_autonomous_job_seekers_with_diagnosis_and_no_accepted_application(self, caplog):
        # Joined long ago, so that only the diagnosis can make them part of the import
        long_ago = datetime.datetime(2025, 1, 1, tzinfo=datetime.UTC)
        willy = IAEEligibilityDiagnosisFactory(
            job_seeker__first_name="Willy",
            job_seeker__last_name="Boo",
            job_seeker__email="willy.boo@mailinator.com",
            job_seeker__date_joined=long_ago,
            # Needed to fill the department field.
            job_seeker__with_ban_geoloc_address=True,
            job_seeker__with_verified_email=True,
            job_seeker__last_login=timezone.now(),
            from_prescriber=True,
        ).job_seeker
        # Diagnosis too old: ignored
        IAEEligibilityDiagnosisFactory(
            job_seeker__date_joined=long_ago,
            job_seeker__with_verified_email=True,
            job_seeker__last_login=timezone.now(),
            created_at=timezone.now() - datetime.timedelta(days=310),
            from_prescriber=True,
        )
        # Employer diagnosis: ignored
        IAEEligibilityDiagnosisFactory(
            job_seeker__date_joined=long_ago,
            job_seeker__with_verified_email=True,
            job_seeker__last_login=timezone.now(),
            from_employer=True,
        )
        # Recent diagnosis but an accepted application: ignored
        JobApplicationFactory(
            sent_by_prescriber_alone=True,
            state=JobApplicationState.ACCEPTED,
            job_seeker=IAEEligibilityDiagnosisFactory(
                job_seeker__date_joined=long_ago,
                job_seeker__with_verified_email=True,
                job_seeker__last_login=timezone.now(),
                from_prescriber=True,
            ).job_seeker,
        )
        # Job seeker is not autonomous: ignored
        IAEEligibilityDiagnosisFactory(
            job_seeker__date_joined=long_ago,
            job_seeker__with_verified_email=True,
            job_seeker__last_login=None,
            from_prescriber=True,
        )

        call_command("send_users_to_brevo", wet_run=True)

        assert "Job seekers count: 1" in caplog.messages
        # Employers and prescribers are created by the factories, ignore them.
        [job_seekers_import] = [payload for payload in self.imports() if payload["listIds"] == [BrevoListID.CANDIDATS]]
        assert job_seekers_import == {
            "listIds": [BrevoListID.CANDIDATS],
            "emailBlacklist": False,
            "smsBlacklist": False,
            "updateExistingContacts": False,
            "emptyContactsAttributes": False,
            "jsonBody": [
                {
                    "email": "willy.boo@mailinator.com",
                    "attributes": {
                        "prenom": "Willy",
                        "nom": "BOO",
                        "date_inscription": "2025-01-01",
                        "departement": "67",
                        "id": willy.pk,
                        "_PIXEL_TRACKING_CONSENT": "No",
                    },
                },
            ],
        }

    @freeze_time("2023-05-02")
    def test_wet_run_batch(self, caplog, mocker, snapshot):
        annie = ProfessionalFactory(
            first_name="Annie",
            last_name="Amma",
            email="annie.amma@mailinator.com",
        )
        bob = ProfessionalFactory(
            first_name="Bob",
            last_name="Bailey",
            email="bob.bailey@mailinator.com",
        )
        CompanyMembershipFactory(user=annie, company__kind=CompanyKind.EI)
        CompanyMembershipFactory(user=bob, company__kind=CompanyKind.AI)

        mocker.patch("itou.users.management.commands.send_users_to_brevo.BrevoClient.IMPORT_BATCH_SIZE", 1)

        call_command("send_users_to_brevo", wet_run=True)

        assert self.imports() == [
            {
                "listIds": [BrevoListID.EMPLOYERS],
                "emailBlacklist": False,
                "smsBlacklist": False,
                "updateExistingContacts": False,
                "emptyContactsAttributes": False,
                "jsonBody": [
                    {
                        "email": "annie.amma@mailinator.com",
                        "attributes": {
                            "prenom": "Annie",
                            "nom": "AMMA",
                            "date_inscription": "2023-05-02",
                            "type": "employeur",
                            "_PIXEL_TRACKING_CONSENT": "No",
                        },
                    },
                ],
            },
            {
                "listIds": [BrevoListID.EMPLOYERS],
                "emailBlacklist": False,
                "smsBlacklist": False,
                "updateExistingContacts": False,
                "emptyContactsAttributes": False,
                "jsonBody": [
                    {
                        "email": "bob.bailey@mailinator.com",
                        "attributes": {
                            "prenom": "Bob",
                            "nom": "BAILEY",
                            "date_inscription": "2023-05-02",
                            "type": "employeur",
                            "_PIXEL_TRACKING_CONSENT": "No",
                        },
                    },
                ],
            },
        ]
        assert caplog.record_tuples == snapshot(name="send_users_to_brevo_batch")

    @freeze_time("2023-05-02")
    def test_wet_run_errors(self, caplog, snapshot):
        annie = ProfessionalFactory(
            first_name="Annie",
            last_name="Amma",
            email="annie.amma@mailinator.com",
        )
        CompanyMembershipFactory(user=annie, company__kind=CompanyKind.EI)
        self.import_mock.mock(return_value=httpx.Response(400, json={}))

        call_command("send_users_to_brevo", wet_run=True)

        assert self.imports() == [
            {
                "listIds": [BrevoListID.EMPLOYERS],
                "emailBlacklist": False,
                "smsBlacklist": False,
                "updateExistingContacts": False,
                "emptyContactsAttributes": False,
                "jsonBody": [
                    {
                        "email": "annie.amma@mailinator.com",
                        "attributes": {
                            "prenom": "Annie",
                            "nom": "AMMA",
                            "date_inscription": "2023-05-02",
                            "type": "employeur",
                            "_PIXEL_TRACKING_CONSENT": "No",
                        },
                    },
                ],
            },
        ]
        assert caplog.record_tuples == snapshot(name="send_users_to_brevo_errors")

    @freeze_time("2025-02-25")
    def test_wet_run_email_tracking_consents_job_seekers(self, caplog):
        now = timezone.now()
        long_ago = datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC)
        # Not part of the daily import, sent all the same
        annie = JobSeekerFactory(
            first_name="Annie",
            last_name="Amma",
            email="annie.amma@mailinator.com",
            date_joined=long_ago,
            with_ban_geoloc_address=True,
            with_verified_email=True,
            email_tracking_consent=True,
            email_tracking_consent_updated_at=now - datetime.timedelta(days=1),
        )
        never_answered = JobSeekerFactory(with_verified_email=True, email_tracking_consent_updated_at=None)
        # Answered before the update window: already sent to Brevo
        JobSeekerFactory(
            date_joined=long_ago,
            with_verified_email=True,
            email_tracking_consent_updated_at=now - datetime.timedelta(days=3),
        )
        # Inactive users are ignored
        JobSeekerFactory(date_joined=long_ago, with_verified_email=True, is_active=False)
        # Email not verified, and no SSO to verify it: ignored
        JobSeekerFactory(date_joined=long_ago, identity_provider=IdentityProvider.DJANGO)
        # Part of the daily import too
        bob = JobSeekerFactory(
            first_name="Bob",
            last_name="Bailey",
            email="bob.bailey@mailinator.com",
            with_ban_geoloc_address=True,
            with_verified_email=True,
        )

        call_command("send_users_to_brevo", wet_run=True)

        assert "Job seekers with a recent email tracking consent answer count: 2" in caplog.messages
        assert self.imports(update_existing_contacts=True) == [
            {
                "listIds": [BrevoListID.CANDIDATS],
                "emailBlacklist": False,
                "smsBlacklist": False,
                "updateExistingContacts": True,
                "emptyContactsAttributes": False,
                "jsonBody": [
                    {
                        "email": "annie.amma@mailinator.com",
                        "attributes": {
                            "prenom": "Annie",
                            "nom": "AMMA",
                            "date_inscription": "2024-01-01",
                            "departement": "67",
                            "id": annie.pk,
                            "_PIXEL_TRACKING_CONSENT": "Yes",
                        },
                    },
                    {
                        "email": "bob.bailey@mailinator.com",
                        "attributes": {
                            "prenom": "Bob",
                            "nom": "BAILEY",
                            "date_inscription": "2025-02-25",
                            "departement": "67",
                            "id": bob.pk,
                            "_PIXEL_TRACKING_CONSENT": "No",
                        },
                    },
                ],
            },
        ]
        # Contacts created by the daily import get the consent attribute, only when the user answered
        [daily_import] = self.imports()
        attributes_by_email = {contact["email"]: contact["attributes"] for contact in daily_import["jsonBody"]}
        assert attributes_by_email[bob.email]["_PIXEL_TRACKING_CONSENT"] == "No"
        assert "_PIXEL_TRACKING_CONSENT" not in attributes_by_email[never_answered.email]

    @freeze_time("2025-02-25")
    def test_wet_run_email_tracking_consents_professionals(self, caplog, snapshot):
        CompanyMembershipFactory(
            user__email="employer@mailinator.com",
            user__email_tracking_consent=True,
            company__kind=CompanyKind.EI,
        )
        CompanyMembershipFactory(
            user__email="former.employer@mailinator.com",
            company__kind=CompanyKind.EI,
            is_active=False,
        )
        PrescriberMembershipFactory(
            user__email="former.prescriber@mailinator.com",
            organization__authorized=True,
            is_active=False,
        )
        PrescriberMembershipFactory(
            user__email="former.orienteur@mailinator.com",
            organization__kind=PrescriberOrganizationKind.OTHER,
            is_active=False,
        )
        # Former employer now in a prescriber organization: only sent to its list
        now_prescriber = PrescriberMembershipFactory(
            user__email="now.prescriber@mailinator.com",
            organization__authorized=True,
        ).user
        CompanyMembershipFactory(user=now_prescriber, company__kind=CompanyKind.EI, is_active=False)
        # Never SIAE or prescriber members, so never sent to Brevo: ignored
        InstitutionMembershipFactory()
        CompanyMembershipFactory(company__kind=CompanyKind.GEIQ)
        ProfessionalFactory()

        call_command("send_users_to_brevo", wet_run=True)

        assert [
            (
                payload["listIds"],
                [
                    (contact["email"], contact["attributes"]["type"], contact["attributes"]["_PIXEL_TRACKING_CONSENT"])
                    for contact in payload["jsonBody"]
                ],
            )
            for payload in self.imports(update_existing_contacts=True)
        ] == [
            ([BrevoListID.EMPLOYERS], [("employer@mailinator.com", "employeur", "Yes")]),
            ([BrevoListID.PRESCRIBERS], [("now.prescriber@mailinator.com", "prescripteur habilité", "No")]),
            ([BrevoListID.EMPLOYERS], [("former.employer@mailinator.com", "employeur", "No")]),
            ([BrevoListID.PRESCRIBERS], [("former.prescriber@mailinator.com", "prescripteur habilité", "No")]),
            ([BrevoListID.PRESCRIBERS], [("former.orienteur@mailinator.com", "orienteur", "No")]),
        ]
        assert caplog.record_tuples == snapshot(name="send_users_to_brevo_email_tracking_consents_professionals")

    @freeze_time("2025-02-25")
    def test_wet_run_email_tracking_consents_custom_window(self):
        now = timezone.now()
        long_ago = datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC)
        caught_up = JobSeekerFactory(
            date_joined=long_ago,
            with_verified_email=True,
            email_tracking_consent_updated_at=now - datetime.timedelta(days=6),
        )
        JobSeekerFactory(
            date_joined=long_ago,
            with_verified_email=True,
            email_tracking_consent_updated_at=now - datetime.timedelta(days=8),
        )

        call_command("send_users_to_brevo", wet_run=True, email_tracking_consent_days=7)

        [update] = self.imports(update_existing_contacts=True)
        assert [contact["email"] for contact in update["jsonBody"]] == [caught_up.email]

    @freeze_time("2025-02-25")
    def test_wet_run_email_tracking_consents_request_error(self, caplog, mocker):
        JobSeekerFactory(with_verified_email=True)
        self.import_mock.mock(side_effect=httpx.ConnectTimeout("Connection timed out"))
        mocker.patch("tenacity.nap.time.sleep")

        with pytest.raises(httpx.ConnectTimeout):
            call_command("send_users_to_brevo", wet_run=True)

        assert CONSENT_CATCH_UP_ERROR in caplog.messages

    @freeze_time("2025-02-25")
    def test_wet_run_email_tracking_consents_accepted(self, caplog):
        JobSeekerFactory(with_verified_email=True)

        call_command("send_users_to_brevo", wet_run=True)

        assert CONSENT_CATCH_UP_ERROR not in caplog.messages


@freeze_time("2022-09-13")
def test_pe_certify_users(settings, respx_mock, caplog, snapshot):
    user = JobSeekerFactory(
        pk=424242,
        first_name="Yoder",
        last_name="Olson",
        jobseeker_profile__birthdate=datetime.date(1994, 2, 22),
        jobseeker_profile__nir="194022734304328",
    )
    settings.API_ESD = {
        "BASE_URL": "https://pe.fake",
        "AUTH_BASE_URL_PARTENAIRE": "https://auth.fr",
        "KEY": "foobar",
        "SECRET": "pe-secret",
    }
    respx_mock.post("https://auth.fr/connexion/oauth2/access_token?realm=%2Fpartenaire").respond(
        200, json={"token_type": "foo", "access_token": "batman", "expires_in": 3600}
    )

    # user not found at all
    respx_mock.post("https://pe.fake/rechercheindividucertifie/v1/rechercheIndividuCertifie").respond(
        200, json=pole_emploi_api_mocks.API_RECHERCHE_RESPONSE_ERROR
    )
    call_command("pe_certify_users", wet_run=True)
    assert caplog.messages[-1].startswith(
        "Management command itou.users.management.commands.pe_certify_users succeeded in "
    )
    assert check_and_filter_out_advisory_lock_messages(caplog.messages[:-1]) == snapshot()

    user.jobseeker_profile.refresh_from_db()
    assert user.jobseeker_profile.pe_last_certification_attempt_at == datetime.datetime(
        2022, 9, 13, 0, 0, tzinfo=datetime.UTC
    )
    assert user.jobseeker_profile.pe_obfuscated_nir is None

    # reset the jobseeker profile
    user.jobseeker_profile.pe_last_certification_attempt_at = None
    user.jobseeker_profile.save(update_fields=["pe_last_certification_attempt_at"])

    # user found immediately
    caplog.clear()
    respx_mock.post("https://pe.fake/rechercheindividucertifie/v1/rechercheIndividuCertifie").respond(
        200, json=pole_emploi_api_mocks.API_RECHERCHE_RESPONSE_KNOWN
    )
    call_command("pe_certify_users", wet_run=True)
    assert caplog.messages[-1].startswith(
        "Management command itou.users.management.commands.pe_certify_users succeeded in "
    )
    assert check_and_filter_out_advisory_lock_messages(caplog.messages[:-1]) == snapshot()

    user.jobseeker_profile.refresh_from_db()
    assert user.jobseeker_profile.pe_last_certification_attempt_at == datetime.datetime(
        2022, 9, 13, 0, 0, tzinfo=datetime.UTC
    )
    assert user.jobseeker_profile.pe_obfuscated_nir == "ruLuawDxNzERAFwxw6Na4V8A8UCXg6vXM_WKkx5j8UQ"
    assertQuerySetEqual(
        user.jobseeker_profile.identity_certifications.all(),
        [IdentityCertificationAuthorities.API_FT_RECHERCHE_INDIVIDU_CERTIFIE],
        transform=lambda certification: certification.certifier,
    )


@freeze_time("2022-09-13")
def test_pe_certify_users_dry_run(settings, respx_mock, caplog, snapshot):
    user = JobSeekerFactory(
        pk=424242,
        first_name="Yoder",
        last_name="Olson",
        jobseeker_profile__birthdate=datetime.date(1994, 2, 22),
        jobseeker_profile__nir="194022734304328",
    )
    settings.API_ESD = {
        "BASE_URL": "https://pe.fake",
        "AUTH_BASE_URL_PARTENAIRE": "https://auth.fr",
        "KEY": "foobar",
        "SECRET": "pe-secret",
    }
    respx_mock.post("https://auth.fr/connexion/oauth2/access_token?realm=%2Fpartenaire").respond(
        200, json={"token_type": "foo", "access_token": "batman", "expires_in": 3600}
    )

    # user found immediately
    respx_mock.post("https://pe.fake/rechercheindividucertifie/v1/rechercheIndividuCertifie").respond(
        200, json=pole_emploi_api_mocks.API_RECHERCHE_RESPONSE_KNOWN
    )
    call_command("pe_certify_users")
    assert caplog.messages[-1].startswith(
        "Management command itou.users.management.commands.pe_certify_users succeeded in "
    )
    assert check_and_filter_out_advisory_lock_messages(caplog.messages[:-1]) == snapshot()

    user.jobseeker_profile.refresh_from_db()
    assert user.jobseeker_profile.pe_last_certification_attempt_at is None
    assert user.jobseeker_profile.pe_obfuscated_nir is None
    assert user.jobseeker_profile.identity_certifications.all().count() == 0


@freeze_time("2022-09-13")
def test_pe_certify_users_with_swap_with_different_last_name(settings, respx_mock, caplog, snapshot):
    user = JobSeekerFactory(
        pk=424243,
        first_name="Balthazar",
        last_name="KeepMeUnchanged",
        jobseeker_profile__birth_name="Durand",
        jobseeker_profile__birthdate=datetime.date(1987, 6, 21),
        jobseeker_profile__nir="187062112345678",
    )
    settings.API_ESD = {
        "BASE_URL": "https://pe.fake",
        "AUTH_BASE_URL_PARTENAIRE": "https://auth.fr",
        "KEY": "foobar",
        "SECRET": "pe-secret",
    }
    respx_mock.post("https://auth.fr/connexion/oauth2/access_token?realm=%2Fpartenaire").respond(
        200, json={"token_type": "foo", "access_token": "batman", "expires_in": 3600}
    )
    respx_mock.post(
        "https://pe.fake/rechercheindividucertifie/v1/rechercheIndividuCertifie",
        json={
            "dateNaissance": "1987-06-21",
            "nirCertifie": "1870621123456",
            "nomNaissance": "DURAND",
            "prenom": "BALTHAZAR",
        },
    ).respond(200, json=pole_emploi_api_mocks.API_RECHERCHE_RESPONSE_ERROR)
    respx_mock.post(
        "https://pe.fake/rechercheindividucertifie/v1/rechercheIndividuCertifie",
        json={
            "dateNaissance": "1987-06-21",
            "nirCertifie": "1870621123456",
            "nomNaissance": "BALTHAZAR",
            "prenom": "DURAND",
        },
    ).respond(200, json=pole_emploi_api_mocks.API_RECHERCHE_RESPONSE_KNOWN)
    call_command("pe_certify_users", wet_run=True)
    assert caplog.messages[-1].startswith(
        "Management command itou.users.management.commands.pe_certify_users succeeded in "
    )
    assert check_and_filter_out_advisory_lock_messages(caplog.messages[:-1]) == snapshot()
    user.jobseeker_profile.refresh_from_db()
    assert user.jobseeker_profile.pe_last_certification_attempt_at == datetime.datetime(
        2022, 9, 13, 0, 0, tzinfo=datetime.UTC
    )
    assert user.jobseeker_profile.pe_obfuscated_nir == "ruLuawDxNzERAFwxw6Na4V8A8UCXg6vXM_WKkx5j8UQ"
    assertQuerySetEqual(
        user.jobseeker_profile.identity_certifications.all(),
        [IdentityCertificationAuthorities.API_FT_RECHERCHE_INDIVIDU_CERTIFIE],
        transform=lambda certification: certification.certifier,
    )

    user.refresh_from_db()
    assert user.first_name == "Durand"
    assert user.last_name == "KeepMeUnchanged"
    user.jobseeker_profile.refresh_from_db()
    assert user.jobseeker_profile.birth_name == "Balthazar"


@freeze_time("2022-09-13")
def test_pe_certify_users_with_swap_with_same_last_name(settings, respx_mock, caplog, snapshot):
    user = JobSeekerFactory(
        pk=424243,
        first_name="Balthazar",
        last_name="Simon",
        jobseeker_profile__birth_name="Simon",
        jobseeker_profile__birthdate=datetime.date(1987, 6, 21),
        jobseeker_profile__nir="187062112345678",
    )
    settings.API_ESD = {
        "BASE_URL": "https://pe.fake",
        "AUTH_BASE_URL_PARTENAIRE": "https://auth.fr",
        "KEY": "foobar",
        "SECRET": "pe-secret",
    }
    respx_mock.post("https://auth.fr/connexion/oauth2/access_token?realm=%2Fpartenaire").respond(
        200, json={"token_type": "foo", "access_token": "batman", "expires_in": 3600}
    )
    respx_mock.post(
        "https://pe.fake/rechercheindividucertifie/v1/rechercheIndividuCertifie",
        json={
            "dateNaissance": "1987-06-21",
            "nirCertifie": "1870621123456",
            "nomNaissance": "SIMON",
            "prenom": "BALTHAZAR",
        },
    ).respond(200, json=pole_emploi_api_mocks.API_RECHERCHE_RESPONSE_ERROR)
    respx_mock.post(
        "https://pe.fake/rechercheindividucertifie/v1/rechercheIndividuCertifie",
        json={
            "dateNaissance": "1987-06-21",
            "nirCertifie": "1870621123456",
            "nomNaissance": "BALTHAZAR",
            "prenom": "SIMON",
        },
    ).respond(200, json=pole_emploi_api_mocks.API_RECHERCHE_RESPONSE_KNOWN)
    call_command("pe_certify_users", wet_run=True)
    assert caplog.messages[-1].startswith(
        "Management command itou.users.management.commands.pe_certify_users succeeded in "
    )
    assert caplog.messages[:-1] == snapshot()
    user.jobseeker_profile.refresh_from_db()
    assert user.jobseeker_profile.pe_last_certification_attempt_at == datetime.datetime(
        2022, 9, 13, 0, 0, tzinfo=datetime.UTC
    )
    assert user.jobseeker_profile.pe_obfuscated_nir == "ruLuawDxNzERAFwxw6Na4V8A8UCXg6vXM_WKkx5j8UQ"
    assertQuerySetEqual(
        user.jobseeker_profile.identity_certifications.all(),
        [IdentityCertificationAuthorities.API_FT_RECHERCHE_INDIVIDU_CERTIFIE],
        transform=lambda certification: certification.certifier,
    )

    user.refresh_from_db()
    assert user.first_name == "Simon"
    assert user.last_name == "Balthazar"
    user.jobseeker_profile.refresh_from_db()
    assert user.jobseeker_profile.birth_name == "Balthazar"


@freeze_time("2022-09-13")
def test_pe_certify_users_with_swap_without_initial_birth_name(settings, respx_mock, caplog, snapshot):
    user = JobSeekerFactory(
        pk=424243,
        first_name="Balthazar",
        last_name="Simon",
        jobseeker_profile__birth_name="",
        jobseeker_profile__birthdate=datetime.date(1987, 6, 21),
        jobseeker_profile__nir="187062112345678",
    )
    settings.API_ESD = {
        "BASE_URL": "https://pe.fake",
        "AUTH_BASE_URL_PARTENAIRE": "https://auth.fr",
        "KEY": "foobar",
        "SECRET": "pe-secret",
    }
    respx_mock.post("https://auth.fr/connexion/oauth2/access_token?realm=%2Fpartenaire").respond(
        200, json={"token_type": "foo", "access_token": "batman", "expires_in": 3600}
    )
    respx_mock.post(
        "https://pe.fake/rechercheindividucertifie/v1/rechercheIndividuCertifie",
        json={
            "dateNaissance": "1987-06-21",
            "nirCertifie": "1870621123456",
            "nomNaissance": "SIMON",
            "prenom": "BALTHAZAR",
        },
    ).respond(200, json=pole_emploi_api_mocks.API_RECHERCHE_RESPONSE_ERROR)
    respx_mock.post(
        "https://pe.fake/rechercheindividucertifie/v1/rechercheIndividuCertifie",
        json={
            "dateNaissance": "1987-06-21",
            "nirCertifie": "1870621123456",
            "nomNaissance": "BALTHAZAR",
            "prenom": "SIMON",
        },
    ).respond(200, json=pole_emploi_api_mocks.API_RECHERCHE_RESPONSE_KNOWN)
    call_command("pe_certify_users", wet_run=True)
    assert caplog.messages[-1].startswith(
        "Management command itou.users.management.commands.pe_certify_users succeeded in "
    )
    assert caplog.messages[:-1] == snapshot()
    user.jobseeker_profile.refresh_from_db()
    assert user.jobseeker_profile.pe_last_certification_attempt_at == datetime.datetime(
        2022, 9, 13, 0, 0, tzinfo=datetime.UTC
    )
    assert user.jobseeker_profile.pe_obfuscated_nir == "ruLuawDxNzERAFwxw6Na4V8A8UCXg6vXM_WKkx5j8UQ"
    assertQuerySetEqual(
        user.jobseeker_profile.identity_certifications.all(),
        [IdentityCertificationAuthorities.API_FT_RECHERCHE_INDIVIDU_CERTIFIE],
        transform=lambda certification: certification.certifier,
    )

    user.refresh_from_db()
    assert user.first_name == "Simon"
    assert user.last_name == "Balthazar"
    user.jobseeker_profile.refresh_from_db()
    assert user.jobseeker_profile.birth_name == "Balthazar"


def test_pe_certify_users_retry():
    new_user = JobSeekerFactory(
        jobseeker_profile__birth_name="Smith1",
        jobseeker_profile__pe_last_certification_attempt_at=None,
    )
    old_failure = JobSeekerFactory(
        jobseeker_profile__birth_name="Smith2",
        jobseeker_profile__pe_last_certification_attempt_at=timezone.now() - datetime.timedelta(days=90),
    )
    really_old_failure = JobSeekerFactory(
        jobseeker_profile__birth_name="",
        jobseeker_profile__pe_last_certification_attempt_at=timezone.now() - datetime.timedelta(days=900),
    )
    JobSeekerFactory(
        jobseeker_profile__birth_name="Smith4",
        jobseeker_profile__pe_last_certification_attempt_at=timezone.now() - datetime.timedelta(seconds=90),
    )  # recent failure that should not be called
    with mock.patch(
        "itou.utils.apis.pole_emploi.PoleEmploiRoyaumePartenaireApiClient.recherche_individu_certifie",
        side_effect=PoleEmploiAPIBadResponse(
            response_code=PEApiRechercheIndividuExitCode.R010,
            response_data=pole_emploi_api_mocks.API_RECHERCHE_RESPONSE_ERROR,
        ),
    ) as recherche:
        call_command("pe_certify_users", wet_run=True)

    def recherche_call(user, swap):
        birth_name = user.jobseeker_profile.birth_name or user.last_name
        return mock.call(
            first_name=user.first_name if not swap else birth_name,
            birth_name=birth_name if not swap else user.first_name,
            birthdate=user.jobseeker_profile.birthdate,
            nir=user.jobseeker_profile.nir,
        )

    assert recherche.mock_calls == [
        recherche_call(new_user, swap=False),
        recherche_call(new_user, swap=True),
        recherche_call(really_old_failure, swap=False),
        recherche_call(really_old_failure, swap=True),
        recherche_call(old_failure, swap=False),
        recherche_call(old_failure, swap=True),
    ]


class TestSendCheckAuthorizedMembersEmailManagementCommand:
    @pytest.fixture(autouse=True)
    def setup_method(self):
        with freeze_time("2024-05-30"):
            self.employer_1 = CompanyMembershipFactory(
                user__for_snapshot=True,
                user__email="employer1@test.local",
                company__name="Company 1",
            )
            self.prescriber_1 = PrescriberMembershipFactory(
                user__for_snapshot=True,
                organization__name="Organization 1",
                organization__created_at=timezone.now() - relativedelta(months=3),
            )
            self.labor_inspector_1 = InstitutionMembershipFactory(
                user__for_snapshot=True,
                institution__name="Institution 1",
                institution__created_at=timezone.now() - relativedelta(months=3, days=-1),
            )

            yield

    def process_output(self, caplog_messages):
        caplog_messages = check_and_filter_out_advisory_lock_messages(caplog_messages)
        assert caplog_messages[-1].startswith(
            "Management command itou.users.management.commands.send_check_authorized_members_email succeeded in "
        )
        return caplog_messages[:-1]

    def test_send_check_authorized_members_email_management_command_not_enough_members(
        self, django_capture_on_commit_callbacks, mailoutbox, caplog
    ):
        # Nothing to do (only one member per organization)
        with django_capture_on_commit_callbacks(execute=True):
            call_command("send_check_authorized_members_email")
        assert len(mailoutbox) == 0
        assert self.process_output(caplog.messages) == [
            "Processing 0 companies",
            "Processing 0 prescriber organizations",
            "Processing 0 institutions",
        ]

    def test_send_check_authorized_members_email_management_command_created_at(
        self, django_capture_on_commit_callbacks, mailoutbox, caplog
    ):
        employer_2 = CompanyMembershipFactory(company=self.employer_1.company)
        prescriber_2 = PrescriberMembershipFactory(organization=self.prescriber_1.organization)
        labor_inspector_2 = InstitutionMembershipFactory(institution=self.labor_inspector_1.institution)

        # Should send 2 notifications to the 2 prescribers
        # Employer's company has been created today
        # Labor inspector's institution has been created less than 3 months ago
        with django_capture_on_commit_callbacks(execute=True):
            call_command("send_check_authorized_members_email")
        assert self.process_output(caplog.messages) == [
            "Processing 0 companies",
            "Processing 1 prescriber organizations",
            f"Sent reminder notification to user {self.prescriber_1.user_id} "
            f"for prescriber organization {self.prescriber_1.organization_id}",
            f"Sent reminder notification to user {prescriber_2.user_id} "
            f"for prescriber organization {prescriber_2.organization_id}",
            "Processing 0 institutions",
        ]
        assert len(mailoutbox) == 2

        # Subsequent calls should not send other notifications
        caplog.clear()
        with django_capture_on_commit_callbacks(execute=True):
            call_command("send_check_authorized_members_email")
        assert self.process_output(caplog.messages) == [
            "Processing 0 companies",
            "Processing 0 prescriber organizations",
            "Processing 0 institutions",
        ]
        assert len(mailoutbox) == 2

        # Update company and institution creation dates far in the past
        caplog.clear()
        self.employer_1.company.created_at -= relativedelta(months=5)
        self.employer_1.company.save(update_fields=["created_at", "updated_at"])
        self.labor_inspector_1.institution.created_at -= relativedelta(months=5)
        self.labor_inspector_1.institution.save(update_fields=["created_at", "updated_at"])
        with django_capture_on_commit_callbacks(execute=True):
            call_command("send_check_authorized_members_email")
        assert self.process_output(caplog.messages) == [
            "Processing 1 companies",
            f"Sent reminder notification to user {self.employer_1.user_id} for company {self.employer_1.company_id}",
            f"Sent reminder notification to user {employer_2.user_id} for company {employer_2.company_id}",
            "Processing 0 prescriber organizations",
            "Processing 1 institutions",
            (
                f"Sent reminder notification to user {self.labor_inspector_1.user_id} "
                f"for institution {self.labor_inspector_1.institution_id}"
            ),
            (
                f"Sent reminder notification to user {labor_inspector_2.user_id} "
                f"for institution {labor_inspector_2.institution_id}"
            ),
        ]
        assert len(mailoutbox) == 6

    def test_send_check_authorized_members_email_management_command_active_members_email_reminder_last_sent_at(
        self, django_capture_on_commit_callbacks, mailoutbox, caplog
    ):
        employer_2 = CompanyMembershipFactory(company=self.employer_1.company)
        prescriber_2 = PrescriberMembershipFactory(organization=self.prescriber_1.organization)
        labor_inspector_2 = InstitutionMembershipFactory(institution=self.labor_inspector_1.institution)

        # Set created_at and active_members_email_reminder_last_sent_at
        NOW = timezone.now()
        self.employer_1.company.created_at = NOW - relativedelta(months=6)
        self.employer_1.company.active_members_email_reminder_last_sent_at = NOW - relativedelta(months=3)
        self.employer_1.company.save(
            update_fields=["created_at", "active_members_email_reminder_last_sent_at", "updated_at"]
        )
        self.prescriber_1.organization.created_at = NOW - relativedelta(months=6, days=-1)
        self.prescriber_1.organization.active_members_email_reminder_last_sent_at = NOW - relativedelta(
            months=3, days=-1
        )
        self.prescriber_1.organization.save(
            update_fields=["created_at", "active_members_email_reminder_last_sent_at", "updated_at"]
        )
        self.labor_inspector_1.institution.created_at = NOW - relativedelta(months=6, days=1)
        self.labor_inspector_1.institution.active_members_email_reminder_last_sent_at = NOW - relativedelta(
            months=3, days=1
        )
        self.labor_inspector_1.institution.save(
            update_fields=["created_at", "active_members_email_reminder_last_sent_at", "updated_at"]
        )

        # Should send 4 notifications to the 2 employers and the 2 labor inspectors
        with django_capture_on_commit_callbacks(execute=True):
            call_command("send_check_authorized_members_email")
        assert self.process_output(caplog.messages) == [
            "Processing 1 companies",
            f"Sent reminder notification to user {self.employer_1.user_id} for company {self.employer_1.company_id}",
            f"Sent reminder notification to user {employer_2.user_id} for company {employer_2.company_id}",
            "Processing 0 prescriber organizations",
            "Processing 1 institutions",
            (
                f"Sent reminder notification to user {self.labor_inspector_1.user_id} "
                f"for institution {self.labor_inspector_1.institution_id}"
            ),
            (
                f"Sent reminder notification to user {labor_inspector_2.user_id} "
                f"for institution {labor_inspector_2.institution_id}"
            ),
        ]
        assert len(mailoutbox) == 4

        # Subsequent calls should not send other notifications
        caplog.clear()
        with django_capture_on_commit_callbacks(execute=True):
            call_command("send_check_authorized_members_email")
        assert self.process_output(caplog.messages) == [
            "Processing 0 companies",
            "Processing 0 prescriber organizations",
            "Processing 0 institutions",
        ]
        assert len(mailoutbox) == 4

        # Update prescriber organization creation date enough in the past
        # Should not send any notification: only active_members_email_reminder_last_sent_at must be considered
        caplog.clear()
        self.prescriber_1.organization.created_at -= relativedelta(days=1)
        self.prescriber_1.organization.save(update_fields=["created_at", "updated_at"])
        with django_capture_on_commit_callbacks(execute=True):
            call_command("send_check_authorized_members_email")
        assert self.process_output(caplog.messages) == [
            "Processing 0 companies",
            "Processing 0 prescriber organizations",
            "Processing 0 institutions",
        ]
        assert len(mailoutbox) == 4

        # Update prescriber organization last sent reminder date enough in the past
        # Should now send notification to prescribers
        caplog.clear()
        self.prescriber_1.organization.active_members_email_reminder_last_sent_at -= relativedelta(days=1)
        self.prescriber_1.organization.save(update_fields=["active_members_email_reminder_last_sent_at", "updated_at"])
        with django_capture_on_commit_callbacks(execute=True):
            call_command("send_check_authorized_members_email")
        assert self.process_output(caplog.messages) == [
            "Processing 0 companies",
            "Processing 1 prescriber organizations",
            (
                f"Sent reminder notification to user {self.prescriber_1.user_id} "
                f"for prescriber organization {self.prescriber_1.organization_id}"
            ),
            (
                f"Sent reminder notification to user {prescriber_2.user_id} "
                f"for prescriber organization {prescriber_2.organization_id}"
            ),
            "Processing 0 institutions",
        ]
        assert len(mailoutbox) == 6

    def test_check_authorized_members_email_content_two_admins(
        self, django_capture_on_commit_callbacks, snapshot, mailoutbox
    ):
        PrescriberMembershipFactory(organization=self.prescriber_1.organization)

        # Should send 2 notifications to the 2 prescribers
        with django_capture_on_commit_callbacks(execute=True):
            call_command("send_check_authorized_members_email")
        assert len(mailoutbox) == 2
        assert (
            mailoutbox[0].subject
            == "[TEST] Rappel sécurité : vérifiez la liste des membres de l’organisation Organization 1"
        )
        assert mailoutbox[0].body == snapshot

    def test_check_authorized_members_email_content_one_admin(
        self, django_capture_on_commit_callbacks, snapshot, mailoutbox
    ):
        PrescriberMembershipFactory(organization=self.prescriber_1.organization, is_admin=False)

        # Should send 1 notification to the only one admin prescriber
        with django_capture_on_commit_callbacks(execute=True):
            call_command("send_check_authorized_members_email")
        assert len(mailoutbox) == 1
        assert (
            mailoutbox[0].subject
            == "[TEST] Rappel sécurité : vérifiez la liste des membres de l’organisation Organization 1"
        )
        assert mailoutbox[0].body == snapshot

    def test_check_authorized_members_email_content_members_link(
        self, django_capture_on_commit_callbacks, snapshot, mailoutbox
    ):
        CompanyMembershipFactory(company=self.employer_1.company, is_admin=False)
        PrescriberMembershipFactory(organization=self.prescriber_1.organization, is_admin=False)
        InstitutionMembershipFactory(institution=self.labor_inspector_1.institution, is_admin=False)
        self.employer_1.company.created_at -= relativedelta(months=3)
        self.employer_1.company.save(update_fields=["created_at", "updated_at"])
        self.labor_inspector_1.institution.created_at -= relativedelta(days=1)
        self.labor_inspector_1.institution.save(update_fields=["created_at", "updated_at"])

        with django_capture_on_commit_callbacks(execute=True):
            call_command("send_check_authorized_members_email")
        assert len(mailoutbox) == 3
        assert mailoutbox[0].body == snapshot(name="company")
        assert mailoutbox[1].body == snapshot(name="prescriber_organization")
        assert mailoutbox[2].body == snapshot(name="institution")

    def test_check_authorized_members_with_users_admins_of_multiple_organizations(
        self, django_capture_on_commit_callbacks, mailoutbox
    ):
        CompanyMembershipFactory(company=self.employer_1.company, is_admin=False)
        PrescriberMembershipFactory(organization=self.prescriber_1.organization, is_admin=False)
        InstitutionMembershipFactory(institution=self.labor_inspector_1.institution, is_admin=False)
        self.employer_1.company.created_at -= relativedelta(months=3)
        self.employer_1.company.save(update_fields=["created_at", "updated_at"])
        self.labor_inspector_1.institution.created_at -= relativedelta(days=1)
        self.labor_inspector_1.institution.save(update_fields=["created_at", "updated_at"])

        # Create other organizations with same users
        DT_3_MONTHS_AGO = timezone.now() - relativedelta(months=3)
        other_employer = CompanyMembershipFactory(
            user=self.employer_1.user, company__name="Company 2", company__created_at=DT_3_MONTHS_AGO
        )
        CompanyMembershipFactory(company=other_employer.company, is_admin=False)
        other_prescriber = PrescriberMembershipFactory(
            user=self.prescriber_1.user, organization__name="Organization 2", organization__created_at=DT_3_MONTHS_AGO
        )
        PrescriberMembershipFactory(organization=other_prescriber.organization, is_admin=False)
        other_labor_inspector = InstitutionMembershipFactory(
            user=self.labor_inspector_1.user,
            institution__name="Institution 2",
            institution__created_at=DT_3_MONTHS_AGO,
        )
        InstitutionMembershipFactory(institution=other_labor_inspector.institution, is_admin=False)

        with django_capture_on_commit_callbacks(execute=True):
            call_command("send_check_authorized_members_email")
        assert len(mailoutbox) == 6
        expected_organization_names = [
            "Company 1",
            "Company 2",
            "Organization 1",
            "Organization 2",
            "Institution 1",
            "Institution 2",
        ]
        for idx, expected_organization_name in enumerate(expected_organization_names):
            assert mailoutbox[idx].subject == (
                "[TEST] Rappel sécurité : "
                f"vérifiez la liste des membres de l’organisation {expected_organization_name}"
            )

    def test_check_authorized_members_with_disabled_admin_companies(
        self, django_capture_on_commit_callbacks, mailoutbox
    ):
        self.employer_1.company.created_at -= relativedelta(months=3)
        self.employer_1.company.save(update_fields=["created_at", "updated_at"])

        # Create other company the user was once a member of
        DT_3_MONTHS_AGO = timezone.now() - relativedelta(months=3)
        company_2 = CompanyFactory(name="Company 2", created_at=DT_3_MONTHS_AGO)
        CompanyMembershipFactory(company=company_2, user=self.employer_1.user, is_admin=False, is_active=False)

        # Add an admin to both companies
        other_admin = ProfessionalFactory()
        admin_membership_1 = CompanyMembershipFactory(user=other_admin, company=self.employer_1.company)
        admin_membership_2 = CompanyMembershipFactory(user=other_admin, company=company_2)

        # Add another active user so that both companies have 2 or more active users
        other_active_member = ProfessionalFactory()
        CompanyMembershipFactory(user=other_active_member, company=self.employer_1.company, is_admin=False)
        CompanyMembershipFactory(user=other_active_member, company=company_2, is_admin=False)

        # an inactive user with active membership and admin (that's bad)
        inactive_admin = ProfessionalFactory(is_active=False)
        CompanyMembershipFactory(user=inactive_admin, company=self.employer_1.company)
        CompanyMembershipFactory(user=inactive_admin, company=company_2)

        with django_capture_on_commit_callbacks(execute=True):
            call_command("send_check_authorized_members_email")
        assert len(mailoutbox) == 3
        expected_memberships = [self.employer_1, admin_membership_1, admin_membership_2]
        for idx, expected_membership in enumerate(expected_memberships):
            assert mailoutbox[idx].subject == (
                "[TEST] Rappel sécurité : "
                f"vérifiez la liste des membres de l’organisation {expected_membership.company.name}"
            )
            assert mailoutbox[idx].to == [expected_membership.user.email]

    def test_check_authorized_members_with_disabled_admin_organizations(
        self, django_capture_on_commit_callbacks, mailoutbox
    ):
        self.prescriber_1.organization.created_at -= relativedelta(months=3)
        self.prescriber_1.organization.save(update_fields=["created_at", "updated_at"])

        # Create other organization the user was once a member of
        DT_3_MONTHS_AGO = timezone.now() - relativedelta(months=3)
        organization_2 = PrescriberOrganizationFactory(name="Organization 2", created_at=DT_3_MONTHS_AGO)
        PrescriberMembershipFactory(
            organization=organization_2, user=self.prescriber_1.user, is_admin=False, is_active=False
        )

        # Add an admin to both organizations
        other_admin = ProfessionalFactory()
        admin_membership_1 = PrescriberMembershipFactory(user=other_admin, organization=self.prescriber_1.organization)
        admin_membership_2 = PrescriberMembershipFactory(user=other_admin, organization=organization_2)

        # Add another active user so that both organizations have 2 or more active users
        other_active_member = ProfessionalFactory()
        PrescriberMembershipFactory(
            user=other_active_member, organization=self.prescriber_1.organization, is_admin=False
        )
        PrescriberMembershipFactory(user=other_active_member, organization=organization_2, is_admin=False)

        # an inactive user with active membership and admin (that's bad)
        inactive_admin = ProfessionalFactory(is_active=False)
        PrescriberMembershipFactory(user=inactive_admin, organization=self.prescriber_1.organization)
        PrescriberMembershipFactory(user=inactive_admin, organization=organization_2)

        with django_capture_on_commit_callbacks(execute=True):
            call_command("send_check_authorized_members_email")
        assert len(mailoutbox) == 3
        expected_memberships = [self.prescriber_1, admin_membership_1, admin_membership_2]
        for idx, expected_membership in enumerate(expected_memberships):
            assert mailoutbox[idx].subject == (
                "[TEST] Rappel sécurité : "
                f"vérifiez la liste des membres de l’organisation {expected_membership.organization.name}"
            )
            assert mailoutbox[idx].to == [expected_membership.user.email]

    def test_check_authorized_members_with_disabled_admin_institution(
        self, django_capture_on_commit_callbacks, mailoutbox
    ):
        self.labor_inspector_1.institution.created_at -= relativedelta(months=3)
        self.labor_inspector_1.institution.save(update_fields=["created_at", "updated_at"])

        # Create other institution the user was once a member of
        DT_3_MONTHS_AGO = timezone.now() - relativedelta(months=3)
        institution_2 = InstitutionFactory(name="Institution 2", created_at=DT_3_MONTHS_AGO)
        InstitutionMembershipFactory(
            institution=institution_2, user=self.labor_inspector_1.user, is_admin=False, is_active=False
        )

        # Add an admin to both institutions
        other_admin = ProfessionalFactory()
        admin_membership_1 = InstitutionMembershipFactory(
            user=other_admin, institution=self.labor_inspector_1.institution
        )
        admin_membership_2 = InstitutionMembershipFactory(user=other_admin, institution=institution_2)

        # Add another active user so that both institutions have 2 or more active users
        other_active_member = ProfessionalFactory()
        InstitutionMembershipFactory(
            user=other_active_member, institution=self.labor_inspector_1.institution, is_admin=False
        )
        InstitutionMembershipFactory(user=other_active_member, institution=institution_2, is_admin=False)

        # an inactive user with active membership and admin (that's bad)
        inactive_admin = ProfessionalFactory(is_active=False)
        InstitutionMembershipFactory(user=inactive_admin, institution=self.labor_inspector_1.institution)
        InstitutionMembershipFactory(user=inactive_admin, institution=institution_2)

        with django_capture_on_commit_callbacks(execute=True):
            call_command("send_check_authorized_members_email")
        assert len(mailoutbox) == 3
        expected_memberships = [self.labor_inspector_1, admin_membership_1, admin_membership_2]
        for idx, expected_membership in enumerate(expected_memberships):
            assert mailoutbox[idx].subject == (
                "[TEST] Rappel sécurité : "
                f"vérifiez la liste des membres de l’organisation {expected_membership.institution.name}"
            )
            assert mailoutbox[idx].to == [expected_membership.user.email]


@pytest.mark.parametrize("is_after_cutoff", [True, False])
def test_delete_old_nir_modification_requests(is_after_cutoff, caplog):
    job_seeker = JobSeekerFactory()
    now = timezone.now()
    processed_at = (now - datetime.timedelta(182)) if is_after_cutoff else (now - datetime.timedelta(181))
    NirModificationRequest.objects.create(
        jobseeker_profile=job_seeker.jobseeker_profile,
        requested_by=job_seeker,
        processed_at=processed_at,
    )
    del_count = 1 if is_after_cutoff else 0
    call_command("delete_old_nir_modification_requests", wet_run=False)
    assert caplog.messages[3] == f"Deleted {del_count} NIR modification request{pluralize(del_count)}"
    assert NirModificationRequest.objects.count() == 1

    caplog.clear()
    call_command("delete_old_nir_modification_requests", wet_run=True)
    assert caplog.messages[2] == f"Deleted {del_count} NIR modification request{pluralize(del_count)}"
    assert NirModificationRequest.objects.count() == 1 - del_count


class TestAutoAttributeCompanyAdmins:
    def test_no_member(self, django_capture_on_commit_callbacks, mailoutbox, caplog):
        CompanyFactory(auth_email="")
        with django_capture_on_commit_callbacks(execute=True):
            call_command("auto_attribute_company_admins")
        assert "Processing 0 companies" in caplog.messages
        assert mailoutbox == []

    def test_already_has_admin(self, django_capture_on_commit_callbacks, mailoutbox, caplog):
        CompanyMembershipFactory(company__auth_email="", is_admin=True)
        with django_capture_on_commit_callbacks(execute=True):
            call_command("auto_attribute_company_admins")
        assert "Processing 0 companies" in caplog.messages
        assert mailoutbox == []

    def test_skips_company_with_auth_email(self, django_capture_on_commit_callbacks, mailoutbox, caplog):
        CompanyMembershipFactory(company__auth_email="contact@example.com", is_admin=False)
        with django_capture_on_commit_callbacks(execute=True):
            call_command("auto_attribute_company_admins")
        assert "Processing 0 companies" in caplog.messages
        assert mailoutbox == []

    def test_skips_inactive_company(self, django_capture_on_commit_callbacks, mailoutbox, caplog):
        membership = CompanyMembershipFactory(
            company__auth_email="",
            company__subject_to_iae_rules=True,
            company__convention__after_grace_period=True,
            is_admin=False,
        )
        with django_capture_on_commit_callbacks(execute=True):
            call_command("auto_attribute_company_admins")

        membership.refresh_from_db()
        assert not membership.is_admin
        assert mailoutbox == []

    def test_promotes_single_member(self, django_capture_on_commit_callbacks, mailoutbox, caplog):
        membership = CompanyMembershipFactory(
            company__auth_email="",
            is_admin=False,
            user__last_login=timezone.now(),
        )
        with django_capture_on_commit_callbacks(execute=True):
            call_command("auto_attribute_company_admins")

        membership.refresh_from_db()
        assert membership.is_admin
        assert len(mailoutbox) == 1
        assert membership.user.email in mailoutbox[0].to
        assert membership.company.name in mailoutbox[0].subject

    def test_promotes_two_most_recently_logged_in(self, django_capture_on_commit_callbacks, mailoutbox, caplog):
        company = CompanyFactory(auth_email="")
        now = timezone.now()

        oldest = CompanyMembershipFactory(
            company=company,
            is_admin=False,
            user__last_login=now - datetime.timedelta(days=30),
        )
        recent = CompanyMembershipFactory(
            company=company,
            is_admin=False,
            user__last_login=now - datetime.timedelta(days=1),
        )
        most_recent = CompanyMembershipFactory(
            company=company,
            is_admin=False,
            user__last_login=now,
        )

        with django_capture_on_commit_callbacks(execute=True):
            call_command("auto_attribute_company_admins")

        oldest.refresh_from_db()
        recent.refresh_from_db()
        most_recent.refresh_from_db()

        assert not oldest.is_admin
        assert recent.is_admin
        assert most_recent.is_admin
        assert len(mailoutbox) == 2
        promoted_emails = {m.to[0] for m in mailoutbox}
        assert recent.user.email in promoted_emails
        assert most_recent.user.email in promoted_emails

    def test_idempotent(self, django_capture_on_commit_callbacks, mailoutbox, caplog):
        CompanyMembershipFactory(
            company__auth_email="",
            is_admin=False,
            user__last_login=timezone.now(),
        )
        with django_capture_on_commit_callbacks(execute=True):
            call_command("auto_attribute_company_admins")
        assert len(mailoutbox) == 1

        with django_capture_on_commit_callbacks(execute=True):
            call_command("auto_attribute_company_admins")
        assert len(mailoutbox) == 1

    def test_null_last_login_members_are_excluded(self, django_capture_on_commit_callbacks, mailoutbox, caplog):
        company = CompanyFactory(auth_email="")
        now = timezone.now()

        no_login = CompanyMembershipFactory(
            company=company,
            is_admin=False,
            user__last_login=None,
        )
        recent = CompanyMembershipFactory(
            company=company,
            is_admin=False,
            user__last_login=now - datetime.timedelta(days=1),
        )
        most_recent = CompanyMembershipFactory(
            company=company,
            is_admin=False,
            user__last_login=now,
        )

        with django_capture_on_commit_callbacks(execute=True):
            call_command("auto_attribute_company_admins")

        no_login.refresh_from_db()
        recent.refresh_from_db()
        most_recent.refresh_from_db()

        assert not no_login.is_admin
        assert recent.is_admin
        assert most_recent.is_admin
        assert len(mailoutbox) == 2
        assert mailoutbox[0].to == [most_recent.user.email]
        assert mailoutbox[1].to == [recent.user.email]

    def test_skips_members_without_last_login(self, django_capture_on_commit_callbacks, mailoutbox, caplog):
        membership = CompanyMembershipFactory(
            company__auth_email="",
            is_admin=False,
            user__last_login=None,
        )
        with django_capture_on_commit_callbacks(execute=True):
            call_command("auto_attribute_company_admins")

        membership.refresh_from_db()
        assert not membership.is_admin
        assert "Processing 0 companies" in caplog.messages
        assert mailoutbox == []

    def test_email_content(self, django_capture_on_commit_callbacks, mailoutbox, snapshot):
        CompanyMembershipFactory(
            company__for_snapshot=True,
            company__auth_email="",
            user__for_snapshot=True,
            user__last_login=timezone.now(),
            is_admin=False,
        )
        with django_capture_on_commit_callbacks(execute=True):
            call_command("auto_attribute_company_admins")

        assert len(mailoutbox) == 1
        email = mailoutbox[0]
        assert email.subject == snapshot(name="auto_admin_attribution email subject")
        assert email.body == snapshot(name="auto_admin_attribution email body")


@freeze_time("2025-03-25")
def test_archive_old_assignments_command():
    old_assignment = JobSeekerAssignmentFactory(updated_at=datetime.datetime(2023, 3, 24, tzinfo=datetime.UTC))
    active_assignment = JobSeekerAssignmentFactory()
    old_ended_at = datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC)
    ended_assignment = JobSeekerAssignmentFactory(
        ended_at=old_ended_at,
        end_reason=AssignmentEndReason.MANUAL,
    )
    call_command("archive_old_assignments")

    old_assignment.refresh_from_db()
    assert old_assignment.ended_at == timezone.now()
    assert old_assignment.end_reason == AssignmentEndReason.AUTOMATIC

    active_assignment.refresh_from_db()
    assert active_assignment.ended_at is None
    assert active_assignment.end_reason is None

    ended_assignment.refresh_from_db()
    assert ended_assignment.ended_at == old_ended_at
    assert ended_assignment.end_reason == AssignmentEndReason.MANUAL
