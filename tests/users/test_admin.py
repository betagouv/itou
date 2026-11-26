import random
from functools import partial

import pytest
from django.contrib import messages
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth import get_user
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse
from freezegun import freeze_time
from pytest_django.asserts import (
    assertContains,
    assertFormError,
    assertMessages,
    assertNotContains,
    assertQuerySetEqual,
    assertRedirects,
)

from itou.users import admin
from itou.users.enums import IdentityCertificationAuthorities, IdentityProvider
from itou.users.models import IdentityCertification, JobSeekerProfile, NirModificationRequest, User
from tests.users.factories import (
    UNUSABLE_PASSWORD,
    ItouStaffFactory,
    JobSeekerFactory,
    JobSeekerProfileFactory,
    ProfessionalFactory,
)
from tests.utils.testing import normalize_fields_history


NO_SUPPORTREMARK = {
    "utils-pksupportremark-content_type-object_id-TOTAL_FORMS": "1",
    "utils-pksupportremark-content_type-object_id-INITIAL_FORMS": "0",
    "utils-pksupportremark-content_type-object_id-MIN_NUM_FORMS": "0",
    "utils-pksupportremark-content_type-object_id-MAX_NUM_FORMS": "1",
    "utils-pksupportremark-content_type-object_id-0-remark": "",
    "utils-pksupportremark-content_type-object_id-0-id": "",
    "utils-pksupportremark-content_type-object_id-__prefix__-remark": "",
    "utils-pksupportremark-content_type-object_id-__prefix__-id": "",
}

USER_FORMSETS_PAYLOAD = {
    "approvals-TOTAL_FORMS": "0",
    "approvals-INITIAL_FORMS": "0",
    "approvals-MIN_NUM_FORMS": "0",
    "approvals-MAX_NUM_FORMS": "0",
    "emailaddress_set-TOTAL_FORMS": "0",
    "emailaddress_set-INITIAL_FORMS": "0",
    "emailaddress_set-MIN_NUM_FORMS": "0",
    "emailaddress_set-MAX_NUM_FORMS": "0",
    "eligibility_diagnoses-TOTAL_FORMS": "0",
    "eligibility_diagnoses-INITIAL_FORMS": "0",
    "eligibility_diagnoses-MIN_NUM_FORMS": "0",
    "eligibility_diagnoses-MAX_NUM_FORMS": "0",
    "contracts-INITIAL_FORMS": "0",
    "contracts-TOTAL_FORMS": "0",
    "contracts-TOTAL_MIN_NUM_FORMS": "0",
    "contracts-TOTAL_MAX_NUM_FORMS": "0",
    "geiq_eligibility_diagnoses-TOTAL_FORMS": "0",
    "geiq_eligibility_diagnoses-INITIAL_FORMS": "0",
    "geiq_eligibility_diagnoses-MIN_NUM_FORMS": "0",
    "geiq_eligibility_diagnoses-MAX_NUM_FORMS": "0",
    "job_applications-TOTAL_FORMS": "0",
    "job_applications-INITIAL_FORMS": "0",
    "job_applications-MIN_NUM_FORMS": "0",
    "job_applications-MAX_NUM_FORMS": "0",
    "orientations-TOTAL_FORMS": "0",
    "orientations-INITIAL_FORMS": "0",
    "orientations-MIN_NUM_FORMS": "0",
    "orientations-MAX_NUM_FORMS": "0",
} | NO_SUPPORTREMARK

USERS_USER_CHANGE_PAYLOAD = {
    "username": "username",
    "email": "test01@example.com",
    "last_login_0": "21/02/2025",
    "last_login_1": "09:46:54",
    "date_joined_0": "19/02/2025",
    "date_joined_1": "18:00:47",
    "initial-date_joined_0": "19/02/2025",
    "initial-date_joined_1": "18:00:47",
    "last_checked_at_0": "19/02/2025",
    "last_checked_at_1": "18:00:47",
    "initial-last_checked_at_0": "19/02/2025",
    "initial-last_checked_at_1": "18:00:47",
    "title": "",
    "phone": "",
    "address_line_1": "",
    "address_line_2": "",
    "post_code": "",
    "department": "",
    "city": "",
    "created_by": "",
    "_save": "Enregistrer",
} | USER_FORMSETS_PAYLOAD

JOBSEEKERPROFILE_FORMSETS_PAYLOAD = {
    "identity_certifications-TOTAL_FORMS": "0",
    "identity_certifications-INITIAL_FORMS": "0",
    "identity_certifications-MIN_NUM_FORMS": "0",
    "identity_certifications-MAX_NUM_FORMS": "0",
} | NO_SUPPORTREMARK


DEFAULT_ASP_UID_SENTINEL = object()


def base_profile_post_data(profile):
    return {
        "_continue": "Enregistrer+et+continuer+les+modifications",
        "user": profile.user.pk,
        "asp_uid": profile.asp_uid,
        "birthdate": profile.birthdate.isoformat(),
        "birth_place": "",
        "birth_country": "",
        "education_level": "",
        "nir": profile.nir,
        "lack_of_nir_reason": "",
        "pole_emploi_id": "",
        "lack_of_pole_emploi_id_reason": "",
        "pole_emploi_since": "",
        "unemployed_since": "",
        "has_rsa_allocation": "NON",
        "rsa_allocation_since": "",
        "ass_allocation_since": "",
        "aah_allocation_since": "",
        "are_allocation_since": "",
        "activity_bonus_since": "",
        "actor_met_for_business_creation": "",
        "mean_monthly_income_before_process": "",
        "eiti_contributions": "",
        "hexa_lane_number": "",
        "hexa_std_extension": "",
        "hexa_non_std_extension": "",
        "hexa_lane_name": "",
        "hexa_additional_address": "",
        **JOBSEEKERPROFILE_FORMSETS_PAYLOAD,
    }


def test_search(admin_client):
    user = JobSeekerFactory()
    other_user = JobSeekerFactory()

    response = admin_client.get(reverse("admin:users_user_changelist") + f"?q={user.public_id}")
    assertContains(response, user.email)
    assertNotContains(response, other_user.email)


def test_filter():
    ft_certified = JobSeekerFactory(first_name="FT", last_name="Certified")
    IdentityCertification.objects.create(
        certifier=IdentityCertificationAuthorities.API_FT_RECHERCHE_INDIVIDU_CERTIFIE,
        jobseeker_profile=ft_certified.jobseeker_profile,
    )
    api_particulier_certified = JobSeekerFactory(first_name="API Particulier", last_name="Certified")
    IdentityCertification.objects.create(
        certifier=IdentityCertificationAuthorities.API_PARTICULIER,
        jobseeker_profile=api_particulier_certified.jobseeker_profile,
    )
    not_certified = JobSeekerFactory(first_name="NOT", last_name="Certified")

    filter = admin.CertifierFilter(
        None,
        {"certifier": [IdentityCertificationAuthorities.API_FT_RECHERCHE_INDIVIDU_CERTIFIE]},
        JobSeekerProfile,
        admin.JobSeekerProfileAdmin,
    )
    profiles = filter.queryset(None, JobSeekerProfile.objects.all())
    assert list(profiles) == [ft_certified.jobseeker_profile]

    filter = admin.CertifierFilter(
        None,
        {"certifier": [IdentityCertificationAuthorities.API_PARTICULIER]},
        JobSeekerProfile,
        admin.JobSeekerProfileAdmin,
    )
    profiles = filter.queryset(None, JobSeekerProfile.objects.all())
    assert list(profiles) == [api_particulier_certified.jobseeker_profile]

    filter = admin.CertifierFilter(
        None,
        {"certifier": ["not_certified"]},
        JobSeekerProfile,
        admin.JobSeekerProfileAdmin,
    )
    profiles = filter.queryset(None, JobSeekerProfile.objects.all())
    assert list(profiles) == [not_certified.jobseeker_profile]

    filter = admin.CertifierFilter(
        None,
        {},
        JobSeekerProfile,
        admin.JobSeekerProfileAdmin,
    )
    profiles = filter.queryset(None, JobSeekerProfile.objects.all())
    assert set(profiles) == {
        ft_certified.jobseeker_profile,
        api_particulier_certified.jobseeker_profile,
        not_certified.jobseeker_profile,
    }


def test_get_fields_to_transfer_for_job_seekers():
    # Get list of fields pointing to the User models
    relation_fields = {field for field in User._meta.get_fields() if field.is_relation and not field.many_to_one}
    fields_to_ignore = {
        "approval",  # Approval.created_by
        "approval_manually_delivered",  # JobApplication.approval_manually_delivered_by
        "approval_manually_refused",  # JobApplication.approval_manually_refused_by
        "approvals_suspended_set",  # Suspension.created_by
        "assessmenttransitionlog",  # AssessmentTransitionLog.user
        "auth_token",  # rest_framework.authtoken.models.Token.user
        "authorization_status_set",  # PrescriberOrganization.authorization_updated_by
        "company",  # Company.members
        "created_assessments",  # Assessment.created_by
        "created_prescriber_organization_set",  # PrescriberOrganization.created_by
        "created_company_set",  # Siae.created_by
        "directory_profile",  # DirectoryProfile.user: only professionals can have one
        "final_reviewed_assessments",  # Assessment.final_reviewed_by
        "eligibilitydiagnosis",  # EligibilityDiagnosis.author
        "emailaddress",  # allauth.account.models.EmailAddress.user
        "geiqeligibilitydiagnosis",  # GEIQEligibilityDiagnosis.author
        "groups",  # django.contrib.auth.models.Group
        "institution",  # Institution.members
        "institution_invitations",  # LaborInspectorInvitation.sender
        "institutionmembership",  # InstitutionMembership.user
        "itoustaticdevice",  # ItouStaticDevice.user
        "itou_totp_devices",  # ItouTOTPDevice.user
        "job_applications_sent",  # JobApplication.sender, but might be replaced when transferring application
        # sent by the job seeker
        "jobapplication",  # JobApplication.transferred_by
        "jobapplicationcomment",  # JobApplicationComment.created_by
        "jobapplicationtransitionlog",  # JobApplicationTransitionLog.user
        "jobseeker_profile",  # JobSeekerProfile.user: the target already has one
        "logentry",  # django.contrib.admin.models.LogEntry.user
        "orientations_sent",  # Orientation.sender
        "prescriber_org_invitations",  # PrescriberWithOrgInvitation.sender
        "prescribermembership",  # PrescriberMembership.user
        "prescriberorganization",  # PrescriberOrganization.members
        "professional_assignments",  # JobSeekerAssignment.professional
        "prolongationrequest_processed",  # ProlongationRequest.processed_by
        "prolongationrequests_created",  # ProlongationRequest.created_by
        "prolongationrequests_declared",  # ProlongationRequest.declared_by
        "prolongationrequests_updated",  # ProlongationRequest.updated_by
        "prolongationrequests_assigned",  # ProlongationRequest.assigned_to
        "prolongations_created",  # Prolongation.created_by
        "prolongations_declared",  # Prolongation.declared_by
        "prolongations_updated",  # Prolongation.updated_by
        "prolongations_validated",  # Prolongation.validated_by
        "reactivated_siae_convention_set",  # SiaeConvention.reactivated_by
        "reviewed_assessments",  # Assessment.reviewed_by
        "saved_searches",  # SavedSearch.user
        "submitted_assessments",  # Assessment.submitted_by
        "company_invitations",  # EmployerInvitation.sender
        "companymembership",  # CompanyMembership.user
        "suspension",  # Suspension.updated_by
        "totpdevice",  # TOTPDevice.user
        "updated_institutionmembership_set",  # InstitutionMembership.updated_by
        "updated_prescribermembership_set",  # PrescriberMembership.updated_by
        "updated_companymembership_set",  # CompanyMembership.updated_by
        "user",  # User.created_by
        "user_permissions",  # django.contrib.auth.models.Permission
        "notification_settings",  # NotificationSettings.user
        "rdvi_invitation_requests",  # InvitationRequest.job_seeker
        "rdvi_participations",  # Participation.job_seeker
        "rdvi_appointments",  # Appointment.company
    }
    fields_to_transfer = {f.name for f in admin.get_fields_to_transfer_for_job_seekers()}
    # Check that all fields have been accounted for
    # If this test fails:
    # - either a new relation has been added
    #   (and the dev must decide if it needs to be transferred or ignored in the transfer)
    # - either an existing relation has been dropped (and the relation can be removed from the relevant list)
    assert not fields_to_transfer & fields_to_ignore, fields_to_transfer & fields_to_ignore
    assert {f.name for f in relation_fields} == fields_to_transfer | fields_to_ignore


def test_staff_cannot_create_superuser_email(client):
    """If staff can create (missing) superuser email address, then
    staff can takeover a superuser account by first creating its email
    (in case he has none in the EmailAddress model) and do a password
    reset.

    Hopefully the superuser has 2FA and this takeover is not that easy.
    """
    client.force_login(ItouStaffFactory(is_superuser=False, group="itou-admin"))
    superuser = ItouStaffFactory(is_superuser=True)
    assert not superuser.emailaddress_set.count()
    response = client.post(
        reverse("admin:account_emailaddress_add"),
        {"user": superuser.pk, "email": "malveillant@example.com", "verified": "on", "primary": "on"}
        | NO_SUPPORTREMARK,
    )
    assertContains(response, "Vous n’êtes pas autorisé·e à créer ou modifier l’adresse e-mail de cet utilisateur.")
    assert not superuser.emailaddress_set.exists()


def test_staff_can_change_user_email(client):
    client.force_login(ItouStaffFactory(is_superuser=False, group="itou-admin"))

    professional = ProfessionalFactory(with_verified_email=True)
    professional_email = professional.emailaddress_set.get()

    # Nice support helps professional updating its email:
    new_address = "new.prof.email@inclusion.gouv.fr"
    client.post(
        reverse("admin:account_emailaddress_change", kwargs={"object_id": professional_email.pk}),
        {"user": professional.pk, "email": new_address, "verified": "on", "primary": "on"} | NO_SUPPORTREMARK,
    )
    assert professional.emailaddress_set.get().email == new_address


@pytest.mark.parametrize("target_is_superuser", [True, False])
def test_staff_cannot_change_other_staff_email(client, target_is_superuser):
    """It seems not legit for a staff to change some other staff email address.

    In case a staff account is compromised, a bad actor could try to
    escalate by compromising another staff account that has more
    rights by changing the target account email and initiating a
    password reset.

    It's actually not that easy thanks to 2FA.
    """
    client.force_login(ItouStaffFactory(is_superuser=False, group="itou-admin"))
    target = ItouStaffFactory(is_superuser=target_is_superuser, with_verified_email=True)
    target_email = target.emailaddress_set.get()

    # bad_actor tries to change superuser email via the admin interface:
    bad_actor = "malveillant@example.com"
    response = client.post(
        reverse("admin:account_emailaddress_change", kwargs={"object_id": target_email.pk}),
        {"user": target.pk, "email": bad_actor, "verified": "on", "primary": "on"} | NO_SUPPORTREMARK,
    )
    assert response.status_code == 403
    emails_after = {emailaddress.email for emailaddress in target.emailaddress_set.all()}
    assert bad_actor not in emails_after


@pytest.mark.parametrize("target_is_superuser", [True, False])
def test_staff_cannot_delete_other_staff_email(client, target_is_superuser):
    """See test_staff_cannot_change_other_staff_email.

    Deleting and re-creating an email would be a way to change it so
    we block that too.
    """
    client.force_login(ItouStaffFactory(is_superuser=False, group="itou-admin"))
    target = ItouStaffFactory(is_superuser=target_is_superuser, with_verified_email=True)
    target_email = target.emailaddress_set.get()

    emails_before = {emailaddress.email for emailaddress in target.emailaddress_set.all()}
    response = client.post(
        reverse("admin:account_emailaddress_delete", kwargs={"object_id": target_email.pk}), {"post": "yes"}
    )
    assert response.status_code == 403
    emails_after = {emailaddress.email for emailaddress in target.emailaddress_set.all()}
    assert emails_before == emails_after


def test_change_email(admin_client, caplog):
    user = JobSeekerFactory(with_verified_email=True)
    response = admin_client.post(
        reverse("admin:users_user_change", kwargs={"object_id": user.pk}),
        USERS_USER_CHANGE_PAYLOAD | {"username": user.username, "email": "new@mailinator.com"},
    )
    assertRedirects(response, reverse("admin:users_user_changelist"))
    assert f"Deleted 1 EmailAddress for user pk={user.pk}." in caplog.messages
    assert f"Created primary, verified EmailAddress for user pk={user.pk}." in caplog.messages
    user.refresh_from_db()
    assert user.email == "new@mailinator.com"
    assertQuerySetEqual(
        user.emailaddress_set.all(),
        [(user.pk, "new@mailinator.com", True, True)],
        transform=lambda emailaddress: (
            emailaddress.user_id,
            emailaddress.email,
            emailaddress.primary,
            emailaddress.verified,
        ),
    )


@pytest.mark.parametrize("email_initially_none", [True, False])
def test_change_other_fields_with_empty_email(admin_client, email_initially_none):
    # The phone field is not important, it could any other field
    # but changing a user should be possible despite its missing email
    NEW_PHONE = "0123456789"
    email_kwargs = {"email": None} if email_initially_none else {}
    user = JobSeekerFactory(phone="", **email_kwargs)
    response = admin_client.post(
        reverse("admin:users_user_change", kwargs={"object_id": user.pk}),
        {
            "username": user.username,
            "email": "",
            "last_login_0": "21/02/2025",
            "last_login_1": "09:46:54",
            "date_joined_0": "19/02/2025",
            "date_joined_1": "18:00:47",
            "initial-date_joined_0": "19/02/2025",
            "initial-date_joined_1": "18:00:47",
            "last_checked_at_0": "19/02/2025",
            "last_checked_at_1": "18:00:47",
            "initial-last_checked_at_0": "19/02/2025",
            "initial-last_checked_at_1": "18:00:47",
            "title": "",
            "phone": NEW_PHONE,
            "address_line_1": "",
            "address_line_2": "",
            "post_code": "",
            "department": "",
            "city": "",
            "created_by": "",
            "_save": "Enregistrer",
            **USER_FORMSETS_PAYLOAD,
        },
    )
    if email_initially_none:
        assertRedirects(response, reverse("admin:users_user_changelist"))
        user.refresh_from_db()
        assert user.email is None
        assert user.phone == NEW_PHONE
    else:
        # You cannot empty the email field
        assert response.status_code == 200
        assertFormError(response.context["adminform"], "email", "Ce champ est obligatoire.")
        user.refresh_from_db()
        assert user.email is not None
        assert user.phone != NEW_PHONE


@freeze_time("2025-06-16")
def test_external_data_source_history(admin_client):
    user = JobSeekerFactory()
    user.is_pe_jobseeker = True
    user.update_external_data_source_history_field(IdentityProvider.FRANCE_CONNECT, "is_pe_jobseeker", True)
    user.save()
    response = admin_client.get(reverse("admin:users_user_change", kwargs={"object_id": user.pk}))
    code = (
        "<pre><code>[{'created_at': '2025-06-16T00:00:00Z', 'field_name': 'is_pe_jobseeker',"
        " 'source': 'FC', 'value': True}]</code></pre>"
    )
    assertContains(response, code, html=True)


@pytest.mark.parametrize(
    "submitted_asp_uid, expected_asp_uid, expects_error",
    [
        ("57d76450cd919cc770d1fe9d2ca0f7", "57d76450cd919cc770d1fe9d2ca0f7", False),
        ("", DEFAULT_ASP_UID_SENTINEL, False),
        ("57D76450CD919CC770D1FE9D2CA0F7", "57d76450cd919cc770d1fe9d2ca0f7", False),
        ("000000001", "000000000000000000000000000000", True),
        (
            "e53ff9a0-2e52-46b2-bda1-76083b",
            "000000000000000000000000000000",
            True,
        ),
    ],
    ids=[
        "valid",
        "expects_reset",
        "uppercase",
        "too_short",
        "not_hexadecimal",
    ],
)
def test_change_asp_uid(admin_client, submitted_asp_uid, expected_asp_uid, expects_error):
    # force user_id to get a deterministic asp_uid
    profile = JobSeekerProfileFactory(asp_uid="000000000000000000000000000000")
    if expected_asp_uid is DEFAULT_ASP_UID_SENTINEL:
        expected_asp_uid = profile._default_asp_uid()
    response = admin_client.post(
        reverse("admin:users_jobseekerprofile_change", kwargs={"object_id": profile.pk}),
        {
            "_continue": "Enregistrer+et+continuer+les+modifications",
            "user": profile.user.pk,
            "asp_uid": submitted_asp_uid,
            "birthdate": profile.birthdate.isoformat(),
            "birth_place": "",
            "birth_country": "",
            "education_level": "",
            "nir": profile.nir,
            "lack_of_nir_reason": "",
            "pole_emploi_id": "",
            "lack_of_pole_emploi_id_reason": "",
            "pole_emploi_since": "",
            "unemployed_since": "",
            "has_rsa_allocation": "NON",
            "rsa_allocation_since": "",
            "ass_allocation_since": "",
            "aah_allocation_since": "",
            "are_allocation_since": "",
            "activity_bonus_since": "",
            "actor_met_for_business_creation": "",
            "mean_monthly_income_before_process": "",
            "eiti_contributions": "",
            "hexa_lane_number": "",
            "hexa_std_extension": "",
            "hexa_non_std_extension": "",
            "hexa_lane_name": "",
            "hexa_additional_address": "",
            **JOBSEEKERPROFILE_FORMSETS_PAYLOAD,
        },
    )
    profile.refresh_from_db()
    assert profile.asp_uid == expected_asp_uid
    if expects_error:
        assertContains(
            response, "L'ID unique envoyé à l'ASP doit être composé de 30 caractères hexadécimaux.", html=True
        )
        return
    assert normalize_fields_history(profile.fields_history) == [
        {
            "_context": {"request_id": "[REQUEST ID]", "user": get_user(admin_client).pk},
            "_timestamp": "[TIMESTAMP]",
            "before": {"asp_uid": "000000000000000000000000000000"},
            "after": {"asp_uid": expected_asp_uid},
        }
    ]


def test_nir_modification_request_changelist(admin_client):
    job_seekers = JobSeekerFactory.create_batch(2)
    nir_modification_requests = [
        NirModificationRequest(jobseeker_profile=job_seeker.jobseeker_profile, requested_by=ProfessionalFactory())
        for job_seeker in job_seekers
    ]
    NirModificationRequest.objects.bulk_create(nir_modification_requests)

    url = reverse("admin:users_nirmodificationrequest_changelist")
    response = admin_client.get(url)
    for nir_modification_request in nir_modification_requests:
        assertContains(response, nir_modification_request.jobseeker_profile.user.get_full_name())
        assertContains(response, nir_modification_request.requested_by.get_full_name())


def test_nir_modification_request_display_requested_by_kind(admin_client):
    job_seeker = JobSeekerFactory()
    (requested_by, display_kind) = random.choice([(job_seeker, "usager"), (ProfessionalFactory(), "professionnel")])
    nir_modification_request = NirModificationRequest.objects.create(
        jobseeker_profile=job_seeker.jobseeker_profile, requested_by=requested_by
    )

    url = reverse("admin:users_nirmodificationrequest_change", args=[nir_modification_request.pk])
    response = admin_client.get(url)
    assertContains(response, f'<div class="readonly">{display_kind}</div>')


def test_change_display_with_pii(admin_client):
    job_seeker = JobSeekerFactory()
    response = admin_client.get(reverse("admin:users_user_change", kwargs={"object_id": job_seeker.pk}))
    assertContains(response, f"<h2>{job_seeker.display_with_pii}</h2>")
    response = admin_client.get(
        reverse("admin:users_jobseekerprofile_change", kwargs={"object_id": job_seeker.jobseeker_profile.pk})
    )
    assertContains(response, f"<h2>{job_seeker.display_with_pii}</h2>")


@pytest.mark.parametrize(
    "initial_birth_name,initial_last_name,expected_last_name",
    [
        ("Birth", "Birth", "New Birth"),
        ("Birth", "Usage", "Usage"),
        ("", "Usage", "Usage"),
        ("", "NEW BIRTH", "New Birth"),
    ],
)
def test_change_birth_name(
    admin_client,
    initial_birth_name,
    initial_last_name,
    expected_last_name,
):
    profile = JobSeekerFactory(
        last_name=initial_last_name,
        jobseeker_profile__birth_name=initial_birth_name,
    ).jobseeker_profile
    url = reverse("admin:users_jobseekerprofile_change", kwargs={"object_id": profile.pk})
    post_data = base_profile_post_data(profile) | {"birth_name": "New Birth"}
    admin_client.post(url, post_data)
    profile.refresh_from_db()
    profile.user.refresh_from_db()
    assert profile.birth_name == "New Birth"
    assert profile.user.last_name == expected_last_name


def test_change_birth_information(admin_client):
    profile = JobSeekerFactory(born_in_france=True, with_birth_place=True).jobseeker_profile

    response = admin_client.post(
        reverse("admin:users_jobseekerprofile_change", kwargs={"object_id": profile.pk}),
        {
            "_continue": "Enregistrer+et+continuer+les+modifications",
            "user": profile.user.pk,
            "asp_uid": profile.asp_uid,
            "birthdate": profile.birthdate,
            "birth_place": profile.birth_place.pk,
            "birth_country": "",
            "education_level": "",
            "nir": "",
            "lack_of_nir_reason": "",
            "pole_emploi_id": "",
            "lack_of_pole_emploi_id_reason": "",
            "pole_emploi_since": "",
            "unemployed_since": "",
            "has_rsa_allocation": "NON",
            "rsa_allocation_since": "",
            "ass_allocation_since": "",
            "aah_allocation_since": "",
            "are_allocation_since": "",
            "activity_bonus_since": "",
            "actor_met_for_business_creation": "",
            "mean_monthly_income_before_process": "",
            "eiti_contributions": "",
            "hexa_lane_number": "",
            "hexa_std_extension": "",
            "hexa_non_std_extension": "",
            "hexa_lane_name": "",
            "hexa_additional_address": "",
            **JOBSEEKERPROFILE_FORMSETS_PAYLOAD,
        },
    )
    assertContains(
        response, "La commune de naissance doit être spécifiée si et seulement si le pays de naissance est la France."
    )


def _user_list(users):
    def _user_info(user):
        last_login = user.last_login.strftime("%d/%m/%Y") if user.last_login else "jamais connecté"
        return (
            f"<br>- {user.email or 'N/A'} (PK : {user.pk}, {user.get_kind_display()}, "
            f"dernière connexion : {last_login})"
        )

    return "\n".join(_user_info(user) for user in sorted(users, key=lambda user: (user.email or "", user.pk)))


@pytest.mark.parametrize(
    "factory,should_reset",
    [
        (JobSeekerFactory, True),
        (partial(JobSeekerFactory, password=UNUSABLE_PASSWORD), False),
        (partial(JobSeekerFactory, identity_provider=IdentityProvider.FRANCE_CONNECT), False),
        (partial(ProfessionalFactory, identity_provider=IdentityProvider.DJANGO), True),
        (ProfessionalFactory, False),
    ],
    ids=[
        "job_seeker_with_django",
        "job_seeker_with_django_but_unusable_password",
        "job_seeker_with_franceconnect",
        "professional_with_django",
        "professional_with_proconnect",
    ],
)
def test_disable_password_auth(admin_client, mailoutbox, factory, should_reset):
    user = factory()

    response = admin_client.post(
        reverse("admin:users_user_changelist"),
        {
            "action": "disable_password_auth",
            "select_across": "0",
            "index": "0",
            "_selected_action": [user.pk],
        },
    )
    assert response.status_code == 302
    user.refresh_from_db()

    if should_reset:
        assert not user.has_usable_password()
        log_entry = LogEntry.objects.get(object_id=str(user.pk), action_flag=CHANGE)
        assert log_entry.change_message == "Désactivation de l’authentification par mot de passe"
        assert log_entry.user_id == get_user(admin_client).pk
        [email] = mailoutbox
        assert email.to == [user.email]
        assert "[TEST] Désactivation de votre mot de passe" in email.subject
        assert reverse("account_reset_password") in email.body
        assertMessages(
            response,
            [
                messages.Message(
                    messages.SUCCESS,
                    f"Désactivation de l’authentification par mot de passe pour 1 utilisateur :{_user_list([user])}",
                ),
            ],
        )
    else:
        assert not LogEntry.objects.filter(action_flag=CHANGE, object_id=str(user.pk)).exists()
        assert len(mailoutbox) == 0
        assertMessages(
            response,
            [
                messages.Message(
                    messages.WARNING,
                    f"Impossible de désactiver l’authentification par mot de passe pour 1 utilisateur :"
                    f"{_user_list([user])}"
                    "<br><i>(Fournisseur d’identité non-Django ou mot de passe déjà inutilisable)</i>",
                ),
            ],
        )


def test_disable_password_auth_mixed_batch(admin_client, mailoutbox):
    job_seeker_django = JobSeekerFactory()
    job_seeker_fc = JobSeekerFactory(identity_provider=IdentityProvider.FRANCE_CONNECT)
    professional_django = ProfessionalFactory(identity_provider=IdentityProvider.DJANGO)
    professional_pc = ProfessionalFactory()

    all_users = [job_seeker_django, job_seeker_fc, professional_django, professional_pc]
    expected_updated = {job_seeker_django, professional_django}
    expected_skipped = {job_seeker_fc, professional_pc}
    passwords_before = {user.pk: user.password for user in expected_skipped}

    response = admin_client.post(
        reverse("admin:users_user_changelist"),
        {
            "action": "disable_password_auth",
            "select_across": "0",
            "index": "0",
            "_selected_action": [u.pk for u in all_users],
        },
    )
    assert response.status_code == 302

    for user in all_users:
        user.refresh_from_db()

    for user in expected_updated:
        assert not user.has_usable_password()
        assert LogEntry.objects.filter(action_flag=CHANGE, object_id=str(user.pk)).exists()
    for user in expected_skipped:
        assert user.password == passwords_before[user.pk]
        assert not LogEntry.objects.filter(action_flag=CHANGE, object_id=str(user.pk)).exists()

    assert len(mailoutbox) == len(expected_updated)
    assert {email.to[0] for email in mailoutbox} == {u.email for u in expected_updated}

    assertMessages(
        response,
        [
            messages.Message(
                messages.SUCCESS,
                "Désactivation de l’authentification par mot de passe pour "
                f"2 utilisateurs :{_user_list(expected_updated)}",
            ),
            messages.Message(
                messages.WARNING,
                "Impossible de désactiver l’authentification par mot de passe pour "
                f"2 utilisateurs :{_user_list(expected_skipped)}"
                "<br><i>(Fournisseur d’identité non-Django ou mot de passe déjà inutilisable)</i>",
            ),
        ],
    )


@pytest.mark.parametrize("with_permission", [True, False])
def test_disable_password_auth_permission(client, with_permission):
    job_seeker = JobSeekerFactory()
    user = ItouStaffFactory()
    content_type = ContentType.objects.get_for_model(User)
    disable_permission = Permission.objects.get(content_type=content_type, codename="disable_password_auth")
    read_permission = Permission.objects.get(content_type=content_type, codename="view_user")
    user.user_permissions.add(read_permission)
    if with_permission:
        user.user_permissions.add(disable_permission)

    client.force_login(user)

    response = client.post(
        reverse("admin:users_user_changelist"),
        {
            "action": "disable_password_auth",
            "select_across": "0",
            "index": "0",
            "_selected_action": [job_seeker.pk],
        },
    )
    assert response.status_code == 302
    job_seeker.refresh_from_db()
    if with_permission:
        assertMessages(
            response,
            [
                messages.Message(
                    messages.SUCCESS,
                    (
                        "Désactivation de l’authentification par mot de passe pour 1 utilisateur :<br>- "
                        f"{job_seeker.email} (PK : {job_seeker.pk}, usager, dernière connexion : jamais connecté)"
                    ),
                ),
            ],
        )
        assert not job_seeker.has_usable_password()
    else:
        assertMessages(response, [messages.Message(level=messages.WARNING, message="Aucune action sélectionnée.")])
        assert job_seeker.has_usable_password()


def test_staff_cannot_change_other_staff_email_from_user_admin(client):
    """The User admin is another way to change a staff email: on save,
    ItouUserAdmin.save_model replaces all its EmailAddress with a
    primary and verified one, enabling a password reset.
    """
    client.force_login(ItouStaffFactory(is_superuser=False, group="itou-admin"))
    other_staff = ItouStaffFactory(is_superuser=False, with_verified_email=True)
    original_email = other_staff.email
    client.post(
        reverse("admin:users_user_change", kwargs={"object_id": other_staff.pk}),
        USERS_USER_CHANGE_PAYLOAD | {"username": other_staff.username, "email": "malveillant@inclusion.gouv.fr"},
    )
    other_staff.refresh_from_db()
    assert other_staff.email == original_email
    assert {emailaddress.email for emailaddress in other_staff.emailaddress_set.all()} == {original_email}


def test_staff_cannot_set_other_staff_password(client):
    client.force_login(ItouStaffFactory(is_superuser=False, group="itou-admin"))
    other_staff = ItouStaffFactory(is_superuser=False)

    new_password = "Mot-de-passe-choisi-par-l-attaquant-1"
    response = client.post(
        reverse("admin:auth_user_password_change", args=(other_staff.pk,)),
        {"password1": new_password, "password2": new_password, "usable_password": "true"},
    )
    assert response.status_code == 403
    other_staff.refresh_from_db()
    assert not other_staff.check_password(new_password)
