import datetime
import random
from functools import partial

import pytest
from allauth.account.models import EmailAddress
from django.contrib import messages
from django.contrib.admin import helpers
from django.contrib.auth import get_user
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from itoutils.django.testing import assertSnapshotQueries
from pytest_django.asserts import assertContains, assertHTMLEqual, assertMessages, assertNotContains, assertRedirects

from itou.job_applications.enums import SenderKind
from itou.otp.models import ItouStaticDevice, ItouTOTPDevice
from itou.users.enums import UserKind
from itou.users.models import IdentityProvider, JobSeekerAssignment, User
from itou.utils.models import PkSupportRemark
from tests.cities.factories import create_city_saint_andre
from tests.companies.factories import CompanyFactory, CompanyMembershipFactory, ContractFactory
from tests.insertion.factories import OrientationFactory
from tests.institutions.factories import InstitutionMembershipFactory
from tests.job_applications.factories import JobApplicationFactory
from tests.otp.factories import ItouTOTPDeviceFactory
from tests.prescribers.factories import PrescriberMembershipFactory, PrescriberOrganizationFactory
from tests.users.factories import (
    ItouStaffFactory,
    JobSeekerAssignmentFactory,
    JobSeekerFactory,
    JobSeekerProfileFactory,
    ProfessionalFactory,
)
from tests.utils.testing import parse_response_to_soup


@pytest.mark.parametrize("kind", UserKind)
def test_add_user(client, kind):
    admin_user = ItouStaffFactory(is_superuser=True)
    user_email = "foo@mailinator.com" if kind != UserKind.ITOU_STAFF else "foo@inclusion.gouv.fr"
    client.force_login(admin_user)
    response = client.post(
        reverse("admin:users_user_add"),
        {
            "email": user_email,
            "first_name": "Prénom",
            "last_name": "Nom",
            "kind": kind,
            "utils-pksupportremark-content_type-object_id-INITIAL_FORMS": "0",
            "utils-pksupportremark-content_type-object_id-TOTAL_FORMS": "0",
        },
    )
    user = User.objects.get(email=user_email)
    assertRedirects(response, reverse("admin:users_user_change", kwargs={"object_id": user.pk}))
    assert user.kind == kind
    assert user.username  # should not be an empty string
    assert user.first_name == "Prénom"
    assert user.last_name == "Nom"
    if kind in [UserKind.PROFESSIONAL, UserKind.ITOU_STAFF]:
        assert user.identity_provider == IdentityProvider.PRO_CONNECT
    assert user.allow_next_sso_sub_update == user.is_itou_staff


def test_no_email_sent(client):
    user = JobSeekerFactory(identity_provider=IdentityProvider.FRANCE_CONNECT)

    # Typical admin user.
    admin_user = ItouStaffFactory(is_superuser=True)
    client.force_login(admin_user)
    now = timezone.now()
    naive_now = timezone.make_naive(now)
    response = client.post(
        reverse("admin:users_user_change", kwargs={"object_id": user.pk}),
        {
            "date_joined_0": naive_now.date(),
            "date_joined_1": naive_now.time(),
            "last_checked_at_0": naive_now.date(),
            "last_checked_at_1": naive_now.time(),
            # email was set by SSO.
            # kind can not be submitted in a change
            "emailaddress_set-INITIAL_FORMS": "0",
            "emailaddress_set-TOTAL_FORMS": "0",
            "eligibility_diagnoses-INITIAL_FORMS": "0",
            "eligibility_diagnoses-TOTAL_FORMS": "0",
            "contracts-INITIAL_FORMS": "0",
            "contracts-TOTAL_FORMS": "0",
            "geiq_eligibility_diagnoses-INITIAL_FORMS": "0",
            "geiq_eligibility_diagnoses-TOTAL_FORMS": "0",
            "approvals-INITIAL_FORMS": "0",
            "approvals-TOTAL_FORMS": "0",
            "job_applications-INITIAL_FORMS": "0",
            "job_applications-TOTAL_FORMS": "0",
            "orientations-INITIAL_FORMS": "0",
            "orientations-TOTAL_FORMS": "0",
            "utils-pksupportremark-content_type-object_id-INITIAL_FORMS": "0",
            "utils-pksupportremark-content_type-object_id-TOTAL_FORMS": "0",
            "_save": "Save",
        },
    )
    assertRedirects(response, reverse("admin:users_user_changelist"))
    user.refresh_from_db()
    assert user.kind == UserKind.JOB_SEEKER
    assert user.first_name == user.first_name
    assert user.last_name == user.last_name
    assert user.date_joined == now
    assert user.last_checked_at == now
    assert user.identity_provider == IdentityProvider.FRANCE_CONNECT


def test_hijack_button(client):
    user = JobSeekerFactory()
    hijack_url = reverse("hijack:acquire")

    # Basic staff users don't have access to the button
    admin_user = ItouStaffFactory()
    perms = Permission.objects.filter(codename__in=("change_user", "view_user"))
    admin_user.user_permissions.add(*perms)
    client.force_login(admin_user)
    response = client.get(reverse("admin:users_user_change", kwargs={"object_id": user.pk}))
    assertNotContains(response, hijack_url)

    # Superusers (and those matching has_hijack_perm) can
    admin_user.is_superuser = True
    admin_user.save(update_fields=("is_superuser",))
    response = client.get(reverse("admin:users_user_change", kwargs={"object_id": user.pk}))
    assertContains(response, hijack_url)


class TestTransferUserData:
    IMPOSSIBLE_TRANSFER_TEXT = "Transfert impossible: aucune donnée à transférer"
    CHOOSE_TARGET_TEXT = "Choisissez l'utilisateur cible :"

    def test_transfer_button(self, client):
        user = JobSeekerFactory()
        transfer_url = reverse("admin:transfer_user_data", kwargs={"from_user_pk": user.pk})

        # Basic staff users without write access don't see the button
        admin_user = ItouStaffFactory()
        perms = Permission.objects.filter(codename="view_user")
        admin_user.user_permissions.add(*perms)
        client.force_login(admin_user)
        response = client.get(reverse("admin:users_user_change", kwargs={"object_id": user.pk}))
        assertNotContains(response, transfer_url)

        # With the change permission, the button appears
        perms = Permission.objects.filter(codename="change_user")
        admin_user.user_permissions.add(*perms)
        response = client.get(reverse("admin:users_user_change", kwargs={"object_id": user.pk}))
        assertContains(response, transfer_url)

    def test_transfer_without_change_permission(self, client):
        from_user = JobSeekerFactory()
        to_user = JobSeekerFactory()
        transfer_url_1 = reverse("admin:transfer_user_data", kwargs={"from_user_pk": from_user.pk})
        transfer_url_2 = reverse(
            "admin:transfer_user_data", kwargs={"from_user_pk": from_user.pk, "to_user_pk": to_user.pk}
        )

        admin_user = ItouStaffFactory()
        perms = Permission.objects.filter(codename="view_user")
        admin_user.user_permissions.add(*perms)
        client.force_login(admin_user)
        response = client.get(transfer_url_1)
        assert response.status_code == 403
        response = client.get(transfer_url_2)
        assert response.status_code == 403

    def test_transfer_no_data_to_transfer(self, admin_client):
        user = JobSeekerFactory()
        transfer_url = reverse("admin:transfer_user_data", kwargs={"from_user_pk": user.pk})
        response = admin_client.get(transfer_url)
        assertContains(response, self.IMPOSSIBLE_TRANSFER_TEXT)
        assertNotContains(response, self.CHOOSE_TARGET_TEXT, html=True)

    @freeze_time("2023-08-31 12:34:56")
    def test_transfer_data(self, admin_client):
        job_application_1 = JobApplicationFactory(sent_by_prescriber_alone=True, with_approval=True)
        approval = job_application_1.approval

        from_user = job_application_1.job_seeker
        to_user = JobSeekerFactory()

        # Create another job application to check that one_job_seeker_per_approval doesn't raise during the transfer
        job_application_2 = JobApplicationFactory(
            sent_by_prescriber_alone=True,
            with_approval=True,
            job_seeker=from_user,
            approval=approval,
            # Time is frozen: without this, the -created_at ordering of the inconsistency checks would be a tie
            created_at=job_application_1.created_at - datetime.timedelta(days=1),
        )
        contract = ContractFactory(job_seeker=from_user)

        orientation = OrientationFactory(beneficiary=from_user)

        transfer_url_1 = reverse("admin:transfer_user_data", kwargs={"from_user_pk": from_user.pk})
        transfer_url_2 = reverse(
            "admin:transfer_user_data", kwargs={"from_user_pk": from_user.pk, "to_user_pk": to_user.pk}
        )
        response = admin_client.get(transfer_url_1)
        assertNotContains(response, self.IMPOSSIBLE_TRANSFER_TEXT)
        assertContains(response, self.CHOOSE_TARGET_TEXT, html=True)
        # Select same user
        response = admin_client.post(transfer_url_1, data={"to_user": from_user.pk})
        assertContains(response, "L'utilisateur cible doit être différent de celui d'origine", html=True)
        # Select valid target
        response = admin_client.post(transfer_url_1, data={"to_user": to_user.pk})
        assertRedirects(response, transfer_url_2, fetch_redirect_response=False)

        response = admin_client.get(transfer_url_2)
        assertContains(response, "Choisissez les objets à transférer")
        assertContains(response, str(job_application_1))
        assertContains(response, str(job_application_2))
        assertContains(response, str(approval))
        assertContains(response, str(orientation))
        assertContains(response, str(contract))

        response = admin_client.post(
            transfer_url_2, data={"fields_to_transfer": ["job_applications", "approvals", "orientations", "contracts"]}
        )
        assertRedirects(response, reverse("admin:users_user_change", kwargs={"object_id": from_user.pk}))

        job_application_1.refresh_from_db()
        approval.refresh_from_db()
        orientation.refresh_from_db()
        contract.refresh_from_db()
        assert job_application_1.job_seeker == to_user
        assert approval.user == to_user
        assert orientation.beneficiary == to_user
        assert contract.job_seeker == to_user
        assertMessages(
            response,
            [
                messages.Message(
                    messages.INFO, f"Transfert effectué avec succès de l'utilisateur {from_user} vers {to_user}."
                ),
                messages.Message(
                    messages.WARNING,
                    (
                        "3 objets incohérents: <ul>"
                        '<li class="warning">'
                        f'<a href="/admin/job_applications/jobapplication/{job_application_1.pk}/change/">'
                        f"candidature - {job_application_1.pk}"
                        "</a>: Candidature liée au diagnostic d&#x27;un autre usager</li>"
                        '<li class="warning">'
                        f'<a href="/admin/job_applications/jobapplication/{job_application_2.pk}/change/">'
                        f"candidature - {job_application_2.pk}"
                        "</a>: Candidature liée au diagnostic d&#x27;un autre usager</li>"
                        '<li class="warning">'
                        f'<a href="/admin/approvals/approval/{job_application_1.approval.pk}/change/">'
                        f"PASS IAE - {job_application_1.approval.pk}"
                        "</a>: PASS IAE lié au diagnostic d&#x27;un autre usager</li>"
                        "</ul>"
                    ),
                ),
            ],
        )
        user_content_type = ContentType.objects.get_for_model(User)
        to_user_remark = PkSupportRemark.objects.filter(content_type=user_content_type, object_id=to_user.pk).first()
        from_user_remark = PkSupportRemark.objects.filter(
            content_type=user_content_type, object_id=from_user.pk
        ).first()
        assert to_user_remark.remark == from_user_remark.remark
        remark = to_user_remark.remark
        assert "Transfert du 2023-08-31 12:34:56 effectué par" in remark
        assert "- CANDIDATURES" in remark
        assert "- PASS IAE" in remark
        assert "- ORIENTATIONS" in remark

    @pytest.mark.parametrize(
        "factory",
        [
            partial(JobApplicationFactory, sent_by_job_seeker=True),
            partial(JobApplicationFactory, sent_by_employer=True),
            partial(JobApplicationFactory, sent_by_prescriber=True),
        ],
    )
    def test_transfer_sender(self, admin_client, factory):
        job_application = factory()
        from_user = job_application.job_seeker
        to_user = JobSeekerFactory()
        sender = to_user if job_application.sender_kind == SenderKind.JOB_SEEKER else job_application.sender
        transfer_url = reverse(
            "admin:transfer_user_data", kwargs={"from_user_pk": from_user.pk, "to_user_pk": to_user.pk}
        )
        admin_client.post(transfer_url, data={"fields_to_transfer": ["job_applications"]})

        job_application.refresh_from_db()
        assert job_application.job_seeker == to_user
        assert job_application.sender == sender

    def test_transfer_assignments(self, admin_client):
        from_user = JobSeekerFactory()
        to_user = JobSeekerFactory()
        prescriber_organization = PrescriberOrganizationFactory()
        company = CompanyFactory()

        # assignment without collision risk
        assignment_1 = JobSeekerAssignmentFactory(job_seeker=from_user)

        # assignment with the same professional and organization: assignment_2 will be deleted and assignment_3 updated
        assignment_2 = JobSeekerAssignmentFactory(
            job_seeker=from_user, prescriber_organization=random.choice([prescriber_organization, None])
        )
        assignment_3 = JobSeekerAssignmentFactory(
            job_seeker=to_user,
            professional=assignment_2.professional,
            prescriber_organization=assignment_2.prescriber_organization,
        )
        # another assignment with the same job_seeker, professional, company (None here), this is to check whether the
        # filters return only 1 result.
        JobSeekerAssignmentFactory(
            job_seeker=to_user,
            professional=assignment_2.professional,
            prescriber_organization=PrescriberOrganizationFactory(),
        )

        # assignment with the same professional and company: assignment_4 will be deleted and assignment_5 updated
        assignment_4 = JobSeekerAssignmentFactory(job_seeker=from_user, company=random.choice([company, None]))
        assignment_5 = JobSeekerAssignmentFactory(
            job_seeker=to_user,
            professional=assignment_4.professional,
            company=assignment_4.company,
        )
        # another assignment with the same job_seeker, professional, prescriber_organization. This is to check whether
        # the filters return only 1 result.
        JobSeekerAssignmentFactory(
            job_seeker=to_user, professional=assignment_4.professional, company=CompanyFactory()
        )

        transfer_url = reverse(
            "admin:transfer_user_data", kwargs={"from_user_pk": from_user.pk, "to_user_pk": to_user.pk}
        )
        admin_client.post(transfer_url, data={"fields_to_transfer": ["job_seeker_assignments"]})

        assignment_1.refresh_from_db()
        assert assignment_1.job_seeker == to_user

        assert not JobSeekerAssignment.objects.filter(pk=assignment_2.pk).exists()

        updated_assignment_3 = JobSeekerAssignment.objects.get(pk=assignment_3.pk)
        assert updated_assignment_3.job_seeker == to_user
        assert updated_assignment_3.created_at == assignment_2.created_at  # oldest
        assert updated_assignment_3.updated_at == assignment_3.updated_at  # newest
        assert updated_assignment_3.last_action_kind == assignment_3.last_action_kind  # newest

        assert not JobSeekerAssignment.objects.filter(pk=assignment_4.pk).exists()

        updated_assignment_5 = JobSeekerAssignment.objects.get(pk=assignment_5.pk)
        assert updated_assignment_5.job_seeker == to_user
        assert updated_assignment_5.created_at == assignment_4.created_at  # oldest
        assert updated_assignment_5.updated_at == assignment_5.updated_at  # newest
        assert updated_assignment_5.last_action_kind == assignment_5.last_action_kind  # newest

        user_content_type = ContentType.objects.get_for_model(User)
        to_user_remark = PkSupportRemark.objects.filter(content_type=user_content_type, object_id=to_user.pk).first()
        remark = to_user_remark.remark
        assert "- AFFECTATIONS USAGERS" in remark


def test_app_model_change_url(admin_client):
    user = JobSeekerFactory()
    # Check that the page does not crash
    response = admin_client.get(reverse("admin:users_user_change", kwargs={"object_id": user.pk}))
    assert response.status_code == 200
    response = admin_client.get(
        reverse("admin:users_jobseekerprofile_change", kwargs={"object_id": user.jobseeker_profile.pk})
    )
    assert response.status_code == 200


def test_num_queries(admin_client, snapshot):
    prescriber = ProfessionalFactory()
    sent_job_application1 = JobApplicationFactory(
        sent_by_prescriber_alone=True,
        sender=prescriber,
    )
    JobApplicationFactory(
        sent_by_prescriber_alone=True,
        job_seeker=sent_job_application1.job_seeker,
        sender=prescriber,
    )
    with assertSnapshotQueries(snapshot):
        response = admin_client.get(reverse("admin:users_user_change", kwargs={"object_id": prescriber.pk}))
    assert response.status_code == 200


def test_check_inconsistency_check(admin_client):
    job_seeker = JobSeekerFactory()

    response = admin_client.post(
        reverse("admin:users_user_changelist"),
        {
            "action": "check_inconsistencies",
            helpers.ACTION_CHECKBOX_NAME: [job_seeker.pk],
        },
        follow=True,
    )
    assertContains(response, "Aucune incohérence trouvée")

    inconsistent_job_app = JobApplicationFactory(
        sent_by_prescriber_alone=True,
        with_approval=True,
        approval__user=job_seeker,
    )
    response = admin_client.post(
        reverse("admin:users_user_changelist"),
        {
            "action": "check_inconsistencies",
            helpers.ACTION_CHECKBOX_NAME: [inconsistent_job_app.job_seeker.pk],
        },
        follow=True,
    )
    assertMessages(
        response,
        [
            messages.Message(
                messages.WARNING,
                (
                    '1 objet incohérent: <ul><li class="warning">'
                    f'<a href="/admin/job_applications/jobapplication/{inconsistent_job_app.pk}/change/">'
                    f"candidature - {inconsistent_job_app.pk}"
                    "</a>: Candidature liée au PASS IAE d&#x27;un autre usager"
                    "</li></ul>"
                ),
            )
        ],
    )


def test_search_fields(admin_client):
    list_url = reverse("admin:users_jobseekerprofile_changelist")
    job_seeker1 = JobSeekerFactory(
        first_name="Jean Michel",
        last_name="Dupont",
        email="jean.michel@example.com",
        jobseeker_profile__nir="190031398700953",
    )
    url_1 = reverse("admin:users_jobseekerprofile_change", kwargs={"object_id": job_seeker1.jobseeker_profile.pk})
    job_seeker2 = JobSeekerFactory(
        first_name="Pierre François",
        last_name="Martin",
        email="pierre.francois@example.com",
        jobseeker_profile__nir="",
    )
    url_2 = reverse("admin:users_jobseekerprofile_change", kwargs={"object_id": job_seeker2.jobseeker_profile.pk})

    # Nothing to hide
    response = admin_client.get(list_url)
    assertContains(response, url_1)
    assertContains(response, url_2)

    # Search by ASP uid
    response = admin_client.get(list_url, {"q": job_seeker1.jobseeker_profile.asp_uid})
    assertContains(response, url_1)
    assertNotContains(response, url_2)

    # Search by pk
    response = admin_client.get(list_url, {"q": job_seeker2.jobseeker_profile.pk})
    assertNotContains(response, url_1)
    assertContains(response, url_2)

    # Search by NIR
    response = admin_client.get(list_url, {"q": job_seeker1.jobseeker_profile.nir})
    assertContains(response, url_1)
    assertNotContains(response, url_2)

    # Search on email
    response = admin_client.get(list_url, {"q": "michel@example"})
    assertContains(response, url_1)
    assertNotContains(response, url_2)

    # Search on first_name
    response = admin_client.get(list_url, {"q": "françois"})
    assertNotContains(response, url_1)
    assertContains(response, url_2)

    # Search on last_name
    response = admin_client.get(list_url, {"q": "martin"})
    assertNotContains(response, url_1)
    assertContains(response, url_2)


def test_profile_check_inconsistency_check(admin_client):
    profile = JobSeekerProfileFactory()

    response = admin_client.post(
        reverse("admin:users_jobseekerprofile_changelist"),
        {
            "action": "check_inconsistencies",
            helpers.ACTION_CHECKBOX_NAME: [profile.pk],
        },
        follow=True,
    )
    assertContains(response, "Aucune incohérence trouvée")

    inconsistent_profile = JobSeekerProfileFactory(user=ProfessionalFactory())

    response = admin_client.post(
        reverse("admin:users_jobseekerprofile_changelist"),
        {
            "action": "check_inconsistencies",
            helpers.ACTION_CHECKBOX_NAME: [inconsistent_profile.pk],
        },
        follow=True,
    )
    assertMessages(
        response,
        [
            messages.Message(
                messages.WARNING,
                (
                    '1 objet incohérent: <ul><li class="warning">'
                    f'<a href="/admin/users/jobseekerprofile/{inconsistent_profile.pk}/change/">'
                    f"profil demandeur d&#x27;emploi - {inconsistent_profile.pk}"
                    "</a>: Profil lié à un utilisateur non-usager"
                    "</li></ul>"
                ),
            )
        ],
    )


group_permissions_markup = (
    '<select name="groups" data-context="available-source" id="id_groups" '
    'multiple class="selectfilter" data-field-name="groupes" data-is-stacked="0">'
)


user_permissions_markup = (
    '<select name="user_permissions" data-context="available-source" '
    'id="id_user_permissions" multiple class="selectfilter" data-field-name="permissions de l’utilisateur" '
    'data-is-stacked="0">'
)


@pytest.mark.parametrize(
    "superuser,assertion",
    [
        (False, assertNotContains),
        (True, assertContains),
    ],
)
def test_change_hides_permission_section_on_regular_users(client, superuser, assertion):
    viewed = JobSeekerFactory()
    user = ItouStaffFactory(is_superuser=superuser, is_staff=True)
    if not superuser:
        perms = Permission.objects.filter(codename__in=("change_user", "view_user"))
        user.user_permissions.add(*perms)
    client.force_login(user)
    response = client.get(reverse("admin:users_user_change", kwargs={"object_id": viewed.pk}))
    assertion(
        response,
        '<input type="checkbox" name="is_superuser" aria-describedby="id_is_superuser_helptext" id="id_is_superuser">',
    )
    assertNotContains(response, group_permissions_markup)
    assertNotContains(response, user_permissions_markup)


@pytest.mark.parametrize(
    "factory,expected",
    [
        (partial(JobSeekerFactory, email_tracking_consent_updated_at=None), "En attente de réponse"),
        (partial(JobSeekerFactory, email_tracking_consent=True), "Accepté"),
        (partial(ProfessionalFactory, email_tracking_consent=False), "Refusé"),
        (ItouStaffFactory, "-"),
    ],
)
def test_change_shows_email_tracking_consent_status(admin_client, factory, expected):
    viewed = factory()
    response = admin_client.get(reverse("admin:users_user_change", kwargs={"object_id": viewed.pk}))
    [status] = parse_response_to_soup(response, ".field-email_tracking_consent_status").select(".readonly")
    assert status.get_text(strip=True) == expected


def test_change_does_not_allow_editing_email_tracking_consent(admin_client):
    viewed = JobSeekerFactory()
    response = admin_client.get(reverse("admin:users_user_change", kwargs={"object_id": viewed.pk}))
    form_fields = response.context["adminform"].form.fields
    assert "email_tracking_consent" not in form_fields
    assert "email_tracking_consent_updated_at" not in form_fields
    assertNotContains(response, 'name="email_tracking_consent')


def test_change_shows_permission_section_on_staff_users(client):
    viewed = ItouStaffFactory(is_staff=True)
    user = ItouStaffFactory(is_superuser=True, is_staff=True)
    client.force_login(user)
    response = client.get(reverse("admin:users_user_change", kwargs={"object_id": viewed.pk}))
    assertContains(response, "Permissions")
    assertContains(response, group_permissions_markup)
    assertContains(response, user_permissions_markup)


def test_bizdev_only_sees_professionals(client):
    bizdev = ItouStaffFactory(is_staff=True, group="bizdev")
    professional = ProfessionalFactory()
    job_seeker = JobSeekerFactory()
    staff = ItouStaffFactory(is_staff=True)
    client.force_login(bizdev)

    response = client.get(reverse("admin:users_user_changelist"))
    assert list(response.context["cl"].result_list) == [professional]

    response = client.get(reverse("admin:users_user_change", kwargs={"object_id": professional.pk}))
    assert response.status_code == 200
    for user in (job_seeker, staff):
        response = client.get(reverse("admin:users_user_change", kwargs={"object_id": user.pk}))
        assertRedirects(response, reverse("admin:index"))


def test_bizdev_with_another_view_user_permission_sees_everyone(client):
    bizdev = ItouStaffFactory(is_staff=True, group="bizdev")
    bizdev.groups.add(Group.objects.get(name="itou-admin"))
    professional = ProfessionalFactory()
    job_seeker = JobSeekerFactory()
    client.force_login(bizdev)

    response = client.get(reverse("admin:users_user_changelist"))
    assert set(response.context["cl"].result_list) == {bizdev, professional, job_seeker}


def test_membership_inline_includes_inactive(admin_client):
    organization = PrescriberOrganizationFactory()
    membership = PrescriberMembershipFactory(organization=organization, is_active=False, is_admin=False)

    response = admin_client.get(reverse("admin:users_user_change", kwargs={"object_id": membership.user_id}))
    assert response.status_code == 200
    soup = parse_response_to_soup(response, "#prescribermembership_set-0")
    [is_active_cell] = soup.select("td.field-is_active")
    assertHTMLEqual(
        """
        <td class="field-is_active">
        <p><img src="/static/admin/img/icon-no.svg" alt="False"></p>
        </td>
        """,
        str(is_active_cell),
    )


class TestJobSeekerAssignments:
    ASSIGNMENT_LIST_LINK = "Liste des affectations usager"

    def test_job_seeker_assignments_search(self, admin_client):
        assignment = JobSeekerAssignmentFactory(
            for_snapshot=True, prescriber_organization=PrescriberOrganizationFactory(for_snapshot=True)
        )

        for search in [
            assignment.job_seeker.email,
            assignment.job_seeker.last_name,
            assignment.professional.email,
            assignment.prescriber_organization.name,
        ]:
            response = admin_client.get(reverse("admin:users_jobseekerassignment_changelist", query={"q": search}))
            assert list(response.context["cl"].result_list) == [assignment]

        search = "nothing should match now"
        response = admin_client.get(reverse("admin:users_jobseekerprofile_changelist", query={"q": search}))
        assert list(response.context["cl"].result_list) == []

    def test_job_seeker_assignment_organization_name(self, admin_client):
        JobSeekerAssignmentFactory(
            prescriber_organization=PrescriberOrganizationFactory(
                name="Organisme d'orientation dans un but d'insertion par l'activité économique"
            )
        )
        JobSeekerAssignmentFactory(
            company=CompanyFactory(name="Entreprise proposant des services effectués par des personnes en IAE")
        )

        response = admin_client.get(reverse("admin:users_jobseekerassignment_changelist"))
        assertContains(response, "Organisme d'orientation dans … (org. prescr.)", html=True)
        assertContains(response, "Entreprise proposant des serv… (entr.)", html=True)

    def test_job_seeker_assignments_link_in_user_admin(self, admin_client):
        job_seeker = JobSeekerFactory()
        expected_url = reverse("admin:users_jobseekerassignment_changelist", query={"job_seeker": job_seeker.pk})
        response = admin_client.get(reverse("admin:users_user_change", args=(job_seeker.pk,)))
        assertNotContains(response, self.ASSIGNMENT_LIST_LINK)
        assertNotContains(response, expected_url)

        JobSeekerAssignmentFactory.create_batch(2, job_seeker=job_seeker)
        response = admin_client.get(reverse("admin:users_user_change", args=(job_seeker.pk,)))
        assertContains(response, self.ASSIGNMENT_LIST_LINK + " (2)")
        assertContains(response, expected_url)

        assert admin_client.get(expected_url).status_code == 200

    def test_professional_assignments_link_in_user_admin(self, admin_client):
        professional = ProfessionalFactory()
        expected_url = reverse("admin:users_jobseekerassignment_changelist", query={"professional": professional.pk})
        response = admin_client.get(reverse("admin:users_user_change", args=(professional.pk,)))
        assertNotContains(response, self.ASSIGNMENT_LIST_LINK)
        assertNotContains(response, expected_url)

        JobSeekerAssignmentFactory.create_batch(2, professional=professional)
        response = admin_client.get(reverse("admin:users_user_change", args=(professional.pk,)))
        assertContains(response, self.ASSIGNMENT_LIST_LINK + " (2)")
        assertContains(response, expected_url)

        assert admin_client.get(expected_url).status_code == 200


class TestDeactivateView:
    def test_deactivate_button(self, client):
        user = random.choice([ProfessionalFactory, JobSeekerFactory])()
        deactivate_url = reverse("admin:deactivate_user", kwargs={"user_pk": user.pk})

        # Basic staff users without write access don't see the button
        admin_user = ItouStaffFactory()
        perms = Permission.objects.filter(codename="view_user")
        admin_user.user_permissions.add(*perms)
        client.force_login(admin_user)
        response = client.get(reverse("admin:users_user_change", kwargs={"object_id": user.pk}))
        assertNotContains(response, deactivate_url)

        # With the change permission, the button appears
        perms = Permission.objects.filter(codename="change_user")
        admin_user.user_permissions.add(*perms)
        response = client.get(reverse("admin:users_user_change", kwargs={"object_id": user.pk}))
        assertContains(response, deactivate_url)

        # But if the user is already inactive, it doesn't appear
        user.is_active = False
        user.save(update_fields=("is_active",))
        response = client.get(reverse("admin:users_user_change", kwargs={"object_id": user.pk}))
        assertNotContains(response, deactivate_url)

    def test_deactivate_without_change_permission(self, client):
        user = random.choice([ProfessionalFactory, JobSeekerFactory])()
        deactivate_url = reverse("admin:deactivate_user", kwargs={"user_pk": user.pk})
        admin_user = ItouStaffFactory()
        perms = Permission.objects.filter(codename="view_user")
        admin_user.user_permissions.add(*perms)
        client.force_login(admin_user)
        response = client.post(deactivate_url)
        assert response.status_code == 403

    def test_deactivate_inactive_user(self, admin_client):
        user = random.choice([ProfessionalFactory, JobSeekerFactory])(is_active=False)
        deactivate_url = reverse("admin:deactivate_user", kwargs={"user_pk": user.pk})
        response = admin_client.post(deactivate_url)
        assert response.status_code == 404

    @freeze_time("2023-08-31 12:34:56")
    def test_deactivate_user(self, admin_client, caplog):
        city = create_city_saint_andre()
        user = random.choice([ProfessionalFactory, JobSeekerFactory])(
            username="0e8bee68-6c4b-48bb-850c-0dea09915d94",
            email="user@example.com",
            with_password=True,
            phone="0606060606",
            address_line_1="8 rue du moulin",
            address_line_2="Apt 4B",
            post_code=city.post_codes[0],
            city=city.name,
            coords=city.coords,
            insee_city=city,
        )
        EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)
        EmailAddress.objects.create(user=user, email="secondary@example.com", primary=False, verified=True)
        ItouTOTPDeviceFactory(user=user)
        ItouStaticDevice.objects.create(user=user, name="static")
        if user.is_professional:
            memberships = [
                CompanyMembershipFactory(user=user),
                PrescriberMembershipFactory(user=user),
                InstitutionMembershipFactory(user=user),
            ]
            assignment_without_organization = JobSeekerAssignmentFactory(professional=user)
            assignment_with_organization = JobSeekerAssignmentFactory(
                professional=user, prescriber_organization=memberships[1].organization
            )
        else:
            memberships = []

        response = admin_client.post(reverse("admin:deactivate_user", kwargs={"user_pk": user.pk}))
        assertRedirects(response, reverse("admin:users_user_change", kwargs={"object_id": user.pk}))

        admin_user = get_user(admin_client)
        user.refresh_from_db()
        assert user.is_active is False
        assert user.username == f"old_{user.pk}_0e8bee68-6c4b-48bb-850c-0dea09915d94"
        assert user.email is None
        assert not user.has_usable_password()
        assert user.phone == ""
        assert user.address_line_1 == ""
        assert user.address_line_2 == ""
        assert user.post_code == ""
        assert user.city == ""
        assert user.coords is None
        assert user.insee_city is None
        assert not EmailAddress.objects.filter(user=user).exists()
        assert not ItouTOTPDevice.objects.filter(user=user).exists()
        assert not ItouStaticDevice.objects.filter(user=user).exists()
        for membership in memberships:
            membership.refresh_from_db()
            assert membership.is_active is False
            assert membership.updated_by == admin_user
        if user.is_professional:
            assert not JobSeekerAssignment.objects.filter(pk=assignment_without_organization.pk).exists()
            assert JobSeekerAssignment.objects.filter(pk=assignment_with_organization.pk).exists()

        assert f"user={user.pk} deactivated" in caplog.text
        assertMessages(
            response,
            [
                messages.Message(messages.SUCCESS, f"Désactivation de l'utilisateur {user} effectuée."),
            ],
        )
        user_content_type = ContentType.objects.get_for_model(User)
        user_remark = PkSupportRemark.objects.filter(content_type=user_content_type, object_id=user.pk).first()
        assert f"2023-08-31 ({admin_user.get_full_name()}): Désactivation de l’utilisateur" in user_remark.remark
