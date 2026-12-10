import pytest
from django.urls import reverse
from freezegun import freeze_time
from pytest_django.asserts import assertContains, assertNotContains, assertRedirects

from itou.common_apps.organizations.views import BaseMemberList
from itou.institutions.enums import InstitutionKind
from itou.institutions.models import Institution
from tests.common_apps.organizations.tests import assert_set_admin_role_creation, assert_set_admin_role_removal
from tests.institutions.factories import (
    InstitutionFactory,
    InstitutionMembershipFactory,
    InstitutionWith2MembershipFactory,
    LaborInspectorFactory,
)
from tests.invitations.factories import LaborInspectorInvitationFactory
from tests.users.factories import EmployerFactory, JobSeekerFactory, PrescriberFactory, ProfessionalFactory
from tests.utils.testing import parse_response_to_soup, pretty_indented


class TestMembers:
    MORE_ADMIN_MSG = "Nous vous recommandons de nommer plusieurs administrateurs"

    @pytest.mark.parametrize(
        "factory,access",
        [
            [JobSeekerFactory, False],
            [EmployerFactory, False],
            [PrescriberFactory, False],
            [LaborInspectorFactory, True],
        ],
        ids=[
            "job_seeker",
            "employer",
            "prescriber",
            "labor_inspector",
        ],
    )
    def test_permission(self, client, factory, access):
        user = factory()
        client.force_login(user)
        response = client.get(reverse("institutions_views:members"))
        if access:
            assert response.status_code == 200
        else:
            assert response.status_code == 403

    @freeze_time("2025-07-12 10:40")
    def test_members(self, client, snapshot, monkeypatch):
        monkeypatch.setattr("itou.common_apps.organizations.views.MAX_PENDING_INVITATION", 1)
        institution = InstitutionFactory()
        user = InstitutionMembershipFactory(user__for_snapshot=True, institution=institution).user
        client.force_login(user)
        url = reverse("institutions_views:members")
        response = client.get(url)
        assert (
            pretty_indented(
                parse_response_to_soup(
                    response, "#main", replace_in_attr=[("href", str(institution.uid), "[UID of Organization]")]
                )
            )
            == snapshot
        )

        # Check invitation link, which carries the organization of the page
        invite_url = reverse("invitations_views:invite_labor_inspector", query={"organization": institution.uid})
        assertContains(response, invite_url)

        LaborInspectorInvitationFactory(institution=institution)
        response = client.get(url)
        assertNotContains(response, invite_url)

    def test_members_pagination(self, client, monkeypatch):
        monkeypatch.setattr(BaseMemberList, "paginate_by", 1)
        institution = InstitutionFactory()
        InstitutionMembershipFactory(institution=institution)
        user = institution.members.first()
        client.force_login(user)
        url = reverse("institutions_views:members")
        response = client.get(url)
        assertNotContains(response, url + "?page=1")

        InstitutionMembershipFactory(institution=institution)
        response = client.get(url)
        assertContains(response, url + "?page=1")

    def test_active_members(self, client):
        institution = InstitutionFactory()
        active_member_active_user = InstitutionMembershipFactory(institution=institution)
        active_member_inactive_user = InstitutionMembershipFactory(institution=institution, user__is_active=False)
        inactive_member_active_user = InstitutionMembershipFactory(institution=institution, is_active=False)
        inactive_member_inactive_user = InstitutionMembershipFactory(
            institution=institution, is_active=False, user__is_active=False
        )

        client.force_login(active_member_active_user.user)
        url = reverse("institutions_views:members")
        response = client.get(url)
        assert response.status_code == 200
        assert len(response.context["object_list"]) == 1
        assert active_member_active_user in response.context["object_list"]
        assert active_member_inactive_user not in response.context["object_list"]
        assert inactive_member_active_user not in response.context["object_list"]
        assert inactive_member_inactive_user not in response.context["object_list"]

    def test_members_admin_warning_one_user(self, client):
        institution = InstitutionFactory(with_membership=True)
        user = institution.members.first()
        client.force_login(user)
        url = reverse("institutions_views:members")
        response = client.get(url)
        assertNotContains(response, self.MORE_ADMIN_MSG)

    def test_members_admin_warning_two_users(self, client):
        institution = InstitutionWith2MembershipFactory()
        user = institution.members.first()
        client.force_login(user)
        url = reverse("institutions_views:members")
        response = client.get(url)
        assertContains(response, self.MORE_ADMIN_MSG)

        # Set all users admins
        institution.memberships.update(is_admin=True)
        response = client.get(url)
        assertNotContains(response, self.MORE_ADMIN_MSG)

    def test_members_admin_warning_many_users(self, client):
        institution = InstitutionWith2MembershipFactory()
        InstitutionMembershipFactory(institution=institution, user__is_active=False)
        InstitutionMembershipFactory(institution=institution, is_admin=False, user__is_active=False)
        user = institution.members.first()
        client.force_login(user)
        url = reverse("institutions_views:members")
        response = client.get(url)
        assertContains(response, self.MORE_ADMIN_MSG)

    def test_add_admin(self, caplog, client, mailoutbox):
        """
        Check the ability for an admin to add another admin to the company
        """
        institution = InstitutionWith2MembershipFactory()
        admin = institution.members.filter(institutionmembership__is_admin=True).first()
        guest = institution.members.filter(institutionmembership__is_admin=False).first()

        client.force_login(admin)
        url = reverse("institutions_views:update_admin_role", kwargs={"action": "add", "public_id": guest.public_id})

        # Redirection to confirm page
        response = client.get(url)
        assert response.status_code == 200

        # Confirm action
        response = client.post(url)
        assert response.status_code == 302

        institution.refresh_from_db()
        assert_set_admin_role_creation(guest, institution, mailoutbox)

        assert (
            f"User {admin.pk} set admin role for institutions.InstitutionMembership of "
            f"organization_id={institution.pk}: user_id={guest.pk} is_admin=True."
        ) in caplog.messages

    def test_deactivate_user(self, caplog, client, mailoutbox, snapshot):
        institution = InstitutionFactory(name="DDETS 14")
        admin_membership = InstitutionMembershipFactory(institution=institution, is_admin=True)
        guest_membership = InstitutionMembershipFactory(
            institution=institution,
            is_admin=False,
            user__for_snapshot=True,
        )
        guest = guest_membership.user

        received_invitation = LaborInspectorInvitationFactory(email=guest.email, institution=institution)
        sent_invitation = LaborInspectorInvitationFactory(sender=guest, institution=institution)
        sent_invitation_to_other = LaborInspectorInvitationFactory(sender=guest)

        client.force_login(admin_membership.user)
        url = reverse("institutions_views:deactivate_member", kwargs={"public_id": guest.public_id})
        response = client.post(url)
        assert response.status_code == 302

        # User should be deactivated now
        guest_membership.refresh_from_db()
        assert guest_membership.is_active is False
        assert admin_membership.user_id == guest_membership.updated_by_id
        assert guest_membership.updated_at is not None
        assert (
            f"Expired 1 invitations to institutions.Institution {institution.pk} for user_id={guest.pk}."
        ) in caplog.messages
        assert (
            f"Expired 1 invitations to institutions.Institution {institution.pk} from user_id={guest.pk}."
        ) in caplog.messages
        assert (
            f"User {admin_membership.user_id} deactivated institutions.InstitutionMembership "
            f"of organization_id={institution.pk} for user_id={guest.pk} is_admin=False."
        ) in caplog.messages

        # User must have been notified of deactivation (we're human after all)
        [email] = mailoutbox
        assert f"[TEST] [Désactivation] Vous n'êtes plus membre de {institution.display_name}" == email.subject
        assert "Un administrateur vous a retiré d'une structure sur La plateforme de l’inclusion" in email.body
        assert email.to == [guest_membership.user.email]
        assert email.body == snapshot
        received_invitation.refresh_from_db()
        assert received_invitation.has_expired is True
        sent_invitation.refresh_from_db()
        assert sent_invitation.has_expired is True
        sent_invitation_to_other.refresh_from_db()
        assert sent_invitation_to_other.has_expired is False

    def test_deactivate_user_from_another_organisation(self, client, mailoutbox):
        my_institution = InstitutionFactory()
        other_institution = InstitutionFactory()
        my_membership = InstitutionMembershipFactory(institution=my_institution, is_admin=True)
        other_membership = InstitutionMembershipFactory(institution=other_institution)

        client.force_login(my_membership.user)
        response = client.post(
            reverse(
                "institutions_views:deactivate_member",
                kwargs={"public_id": other_membership.user.public_id},
            ),
        )

        assert response.status_code == 404
        other_membership.refresh_from_db()
        assert other_membership.is_active is True

    @pytest.mark.parametrize("method", ["get", "post"])
    def test_deactivate_inactive_member(self, client, method, mailoutbox):
        institution = InstitutionFactory()
        admin_membership = InstitutionMembershipFactory(institution=institution, is_admin=True)
        guest_membership = InstitutionMembershipFactory(institution=institution, is_active=False)

        client.force_login(admin_membership.user)
        request = getattr(client, method)
        response = request(
            reverse("institutions_views:deactivate_member", kwargs={"public_id": guest_membership.user.public_id})
        )
        assert response.status_code == 404
        guest_membership.refresh_from_db()
        assert guest_membership.is_active is False
        assert mailoutbox == []

    @pytest.mark.parametrize("method", ["get", "post"])
    def test_deactivate_non_member(self, client, method, mailoutbox):
        institution = InstitutionFactory()
        admin_membership = InstitutionMembershipFactory(institution=institution, is_admin=True)
        other_user = ProfessionalFactory()
        client.force_login(admin_membership.user)
        request = getattr(client, method)
        response = request(reverse("institutions_views:deactivate_member", kwargs={"public_id": other_user.public_id}))
        assert response.status_code == 404
        assert mailoutbox == []

    def test_deactivate_admin(self, caplog, client, mailoutbox):
        institution = InstitutionFactory()
        admin_membership = InstitutionMembershipFactory(institution=institution, is_admin=True)
        other_admin_membership = InstitutionMembershipFactory(institution=institution, is_admin=True)
        other_admin = other_admin_membership.user
        invitation = LaborInspectorInvitationFactory(email=other_admin.email, institution=institution)

        client.force_login(admin_membership.user)
        response = client.post(
            reverse("institutions_views:deactivate_member", kwargs={"public_id": other_admin.public_id})
        )

        assertRedirects(response, reverse("institutions_views:members"))
        other_admin_membership.refresh_from_db()
        assert other_admin_membership.is_active is False
        assert other_admin_membership.updated_by_id == admin_membership.user_id
        assert other_admin_membership.updated_at is not None
        assert (
            f"Expired 1 invitations to institutions.Institution {institution.pk} for user_id={other_admin.pk}."
        ) in caplog.messages
        assert (
            f"Expired 0 invitations to institutions.Institution {institution.pk} from user_id={other_admin.pk}."
        ) in caplog.messages
        assert (
            f"User {admin_membership.user_id} deactivated institutions.InstitutionMembership "
            f"of organization_id={institution.pk} for user_id={other_admin.pk} is_admin=True."
        ) in caplog.messages
        [email] = mailoutbox
        assert f"[TEST] [Désactivation] Vous n'êtes plus membre de {institution.display_name}" == email.subject
        assert "Un administrateur vous a retiré d'une structure sur La plateforme de l’inclusion" in email.body
        assert email.to == [other_admin_membership.user.email]
        invitation.refresh_from_db()
        assert invitation.has_expired is True

    def test_remove_admin(self, caplog, client, mailoutbox):
        """
        Check the ability for an admin to remove another admin
        """
        institution = InstitutionWith2MembershipFactory()
        admin = institution.members.filter(institutionmembership__is_admin=True).first()
        guest = institution.members.filter(institutionmembership__is_admin=False).first()

        membership = guest.institutionmembership_set.first()
        membership.is_admin = True
        membership.save()
        assert guest in institution.active_admin_members

        client.force_login(admin)
        url = reverse(
            "institutions_views:update_admin_role", kwargs={"action": "remove", "public_id": guest.public_id}
        )

        # Redirection to confirm page
        response = client.get(url)
        assert response.status_code == 200

        # Confirm action
        response = client.post(url)
        assert response.status_code == 302

        institution.refresh_from_db()
        assert_set_admin_role_removal(guest, institution, mailoutbox)

        assert (
            f"User {admin.pk} set admin role for institutions.InstitutionMembership of "
            f"organization_id={institution.pk}: user_id={guest.pk} is_admin=False."
        ) in caplog.messages

    def test_suspicious_action(self, client):
        suspicious_action = "h4ckm3"
        institution = InstitutionFactory()
        admin_membership = InstitutionMembershipFactory(institution=institution, is_admin=True)
        client.force_login(admin_membership.user)

        response = client.get(
            reverse(
                "institutions_views:update_admin_role",
                kwargs={"action": suspicious_action, "public_id": admin_membership.user.public_id},
            )
        )
        assert response.status_code == 400


class TestOrganizationListView:
    @pytest.mark.parametrize(
        "user_factory",
        [
            pytest.param(JobSeekerFactory, id="JobSeeker"),
            pytest.param(EmployerFactory, id="Employer"),
            pytest.param(PrescriberFactory, id="Prescriber"),
        ],
    )
    def test_permission(self, client, user_factory):
        client.force_login(user_factory())
        response = client.get(reverse("institutions_views:organizations_list"))
        assert response.status_code == 403

    def test_institutional_permission(self, client):
        user = LaborInspectorFactory()
        institution = Institution.objects.get()
        client.force_login(user)

        for kind in InstitutionKind:
            institution.kind = kind
            institution.save()
            response = client.get(reverse("institutions_views:organizations_list"))

            if kind in [InstitutionKind.DREETS_IAE, InstitutionKind.DDETS_IAE]:
                assert response.status_code == 200, f"kind={kind} should grant access to organizations_list"
            else:
                assert response.status_code == 403, f"kind={kind} should not grant access to organizations_list"

    def test_nav_entry(self, client):
        MENU_STR = "Territoire"
        user = LaborInspectorFactory()
        institution = Institution.objects.get()
        client.force_login(user)

        for kind in InstitutionKind:
            institution.kind = kind
            institution.save()
            response = client.get(reverse("dashboard:index"))

            if kind in [InstitutionKind.DREETS_IAE, InstitutionKind.DDETS_IAE]:
                assertContains(response, MENU_STR)
                assertContains(response, reverse("institutions_views:organizations_list"))
            else:
                assertNotContains(response, MENU_STR)
                assertNotContains(response, reverse("institutions_views:organizations_list"))

    def test_view(self, client, snapshot):
        user = LaborInspectorFactory(
            for_snapshot=True,
            membership__institution__department="01",
            membership__institution__name="DDETS 01",
        )
        client.force_login(user)
        response = client.get(reverse("institutions_views:organizations_list"))

        assert pretty_indented(parse_response_to_soup(response, "#main")) == snapshot
