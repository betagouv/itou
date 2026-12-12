from functools import partial

import pytest
from django.urls import reverse
from freezegun import freeze_time
from pytest_django.asserts import assertContains, assertNotContains, assertRedirects

from itou.common_apps.organizations.views import BaseMemberList
from tests.invitations.factories import PrescriberWithOrgInvitationFactory
from tests.prescribers.factories import (
    PrescriberFactory,
    PrescriberMembershipFactory,
    PrescriberOrganizationFactory,
    PrescriberOrganizationWith2MembershipFactory,
)
from tests.users.factories import EmployerFactory, JobSeekerFactory, LaborInspectorFactory, ProfessionalFactory
from tests.utils.testing import parse_response_to_soup, pretty_indented


class TestMembers:
    MORE_ADMIN_MSG = "Nous vous recommandons de nommer plusieurs administrateurs"

    @pytest.mark.parametrize(
        "factory,access",
        [
            [JobSeekerFactory, False],
            [EmployerFactory, False],
            [PrescriberFactory, True],
            [LaborInspectorFactory, False],
        ],
        ids=["job_seeker", "employer", "prescriber", "labor_inspector"],
    )
    def test_permission(self, client, factory, access):
        user = factory()
        client.force_login(user)
        response = client.get(reverse("prescribers_views:members"))
        if access:
            assert response.status_code == 200
        else:
            assert response.status_code == 403

    @freeze_time("2025-07-12 10:40")
    def test_members(self, client, snapshot, monkeypatch):
        monkeypatch.setattr("itou.common_apps.organizations.views.MAX_PENDING_INVITATION", 1)
        organization = PrescriberOrganizationFactory()
        user = PrescriberMembershipFactory(user__for_snapshot=True, organization=organization).user
        client.force_login(user)
        url = reverse("prescribers_views:members")
        response = client.get(url)
        assert (
            pretty_indented(
                parse_response_to_soup(
                    response, "#main", replace_in_attr=[("href", str(organization.uid), "[UID of Organization]")]
                )
            )
            == snapshot
        )

        # Check invitation link, which carries the organization of the page
        invite_url = reverse("invitations_views:invite_prescriber_with_org", query={"organization": organization.uid})
        assertContains(response, invite_url)

        PrescriberWithOrgInvitationFactory(organization=organization)
        response = client.get(url)
        assertNotContains(response, invite_url)

    def test_members_pagination(self, client, monkeypatch):
        monkeypatch.setattr(BaseMemberList, "paginate_by", 1)
        organization = PrescriberOrganizationFactory()
        PrescriberMembershipFactory(organization=organization)
        user = organization.members.first()
        client.force_login(user)
        url = reverse("prescribers_views:members")
        response = client.get(url)
        assertNotContains(response, url + "?page=1")

        PrescriberMembershipFactory(organization=organization)
        response = client.get(url)
        assertContains(response, url + "?page=1")

    def test_active_members(self, client):
        organization = PrescriberOrganizationFactory()
        active_member_active_user = PrescriberMembershipFactory(organization=organization)
        active_member_inactive_user = PrescriberMembershipFactory(organization=organization, user__is_active=False)
        inactive_member_active_user = PrescriberMembershipFactory(organization=organization, is_active=False)
        inactive_member_inactive_user = PrescriberMembershipFactory(
            organization=organization, is_active=False, user__is_active=False
        )

        client.force_login(active_member_active_user.user)
        url = reverse("prescribers_views:members")
        response = client.get(url)
        assert response.status_code == 200
        assert len(response.context["object_list"]) == 1
        assert active_member_active_user in response.context["object_list"]
        assert active_member_inactive_user not in response.context["object_list"]
        assert inactive_member_active_user not in response.context["object_list"]
        assert inactive_member_inactive_user not in response.context["object_list"]

    def test_members_admin_warning_one_user(self, client):
        organization = PrescriberOrganizationFactory(with_membership=True)
        user = organization.members.first()
        client.force_login(user)
        url = reverse("prescribers_views:members")
        response = client.get(url)
        assertNotContains(response, self.MORE_ADMIN_MSG)

    def test_members_admin_warning_two_users(self, client):
        organization = PrescriberOrganizationWith2MembershipFactory()
        user = organization.members.first()
        client.force_login(user)
        url = reverse("prescribers_views:members")
        response = client.get(url)
        assertContains(response, self.MORE_ADMIN_MSG)

        # Set all users admins
        organization.memberships.update(is_admin=True)
        response = client.get(url)
        assertNotContains(response, self.MORE_ADMIN_MSG)

    def test_members_admin_warning_many_users(self, client):
        organization = PrescriberOrganizationWith2MembershipFactory()
        PrescriberMembershipFactory(organization=organization, user__is_active=False)
        PrescriberMembershipFactory(organization=organization, is_admin=False, user__is_active=False)
        user = organization.members.first()
        client.force_login(user)
        url = reverse("prescribers_views:members")
        response = client.get(url)
        assertContains(response, self.MORE_ADMIN_MSG)

    @pytest.mark.parametrize(
        "factory,assertion",
        [
            (partial(PrescriberOrganizationFactory, authorized=True, with_membership=True), assertContains),
            (partial(PrescriberOrganizationFactory, authorized=False, with_membership=True), assertNotContains),
        ],
    )
    def test_tab_bar(self, client, factory, assertion):
        TAB_MARKUP = f"""<a class="nav-link" href="{reverse("prescribers_views:overview")}" data-matomo-event="true"
                        data-matomo-category="prescribers" data-matomo-action="clic"
                        data-matomo-option="organisation-presentation">
                        Fiche de présentation</a>"""
        organization = factory()
        client.force_login(organization.members.first())
        response = client.get(reverse("prescribers_views:members"))
        assertion(response, TAB_MARKUP, html=True)


class TestUserMembershipDeactivation:
    def test_self_deactivation(self, client):
        """
        A user, even if admin, can't self-deactivate
        (must be done by another admin)
        """
        organization = PrescriberOrganizationFactory(with_membership=True)
        admin = organization.members.filter(prescribermembership__is_admin=True).first()
        memberships = admin.prescribermembership_set.all()
        membership = memberships.first()

        client.force_login(admin)
        url = reverse("prescribers_views:deactivate_member", kwargs={"public_id": admin.public_id})
        response = client.post(url)
        assert response.status_code == 403

        # Trying to change self membership is not allowed
        # but does not raise an error (does nothing)
        membership.refresh_from_db()
        assert membership.is_active

    def test_deactivate_user(self, caplog, client, mailoutbox, snapshot):
        """
        Standard use case of user deactivation.
        Everything should be fine ...
        """
        organization = PrescriberOrganizationFactory(name="Mission locale", email="ml@mailinator.com")
        admin = PrescriberMembershipFactory(organization=organization).user
        membership = PrescriberMembershipFactory(organization=organization, is_admin=False, user__for_snapshot=True)
        guest = membership.user

        received_invitation = PrescriberWithOrgInvitationFactory(email=guest.email, organization=organization)
        sent_invitation = PrescriberWithOrgInvitationFactory(sender=guest, organization=organization)
        sent_invitation_to_other = PrescriberWithOrgInvitationFactory(sender=guest)

        client.force_login(admin)
        url = reverse("prescribers_views:deactivate_member", kwargs={"public_id": guest.public_id})
        response = client.post(url)
        assert response.status_code == 302

        # User should be deactivated now
        membership.refresh_from_db()
        assert not membership.is_active
        assert admin == membership.updated_by
        assert membership.updated_at is not None
        assert (
            f"Expired 1 invitations to prescribers.PrescriberOrganization {organization.pk} for user_id={guest.pk}."
            in caplog.messages
        )
        assert (
            f"Expired 1 invitations to prescribers.PrescriberOrganization {organization.pk} from user_id={guest.pk}."
            in caplog.messages
        )
        assert (
            f"User {admin.pk} deactivated prescribers.PrescriberMembership of organization_id={organization.pk} "
            f"for user_id={guest.pk} is_admin=False."
        ) in caplog.messages

        # Check mailbox
        # User must have been notified of deactivation (we're human after all)
        assert len(mailoutbox) == 1
        email = mailoutbox[0]
        assert f"[TEST] [Désactivation] Vous n'êtes plus membre de {organization.display_name}" == email.subject
        assert "Un administrateur vous a retiré d'une structure sur La plateforme de l’inclusion" in email.body
        assert email.to[0] == guest.email
        assert email.body == snapshot
        received_invitation.refresh_from_db()
        assert received_invitation.has_expired is True
        sent_invitation.refresh_from_db()
        assert sent_invitation.has_expired is True
        sent_invitation_to_other.refresh_from_db()
        assert sent_invitation_to_other.has_expired is False

    def test_deactivate_user_from_another_organisation(self, client, mailoutbox):
        my_organization = PrescriberOrganizationFactory()
        other_organization = PrescriberOrganizationFactory()
        my_membership = PrescriberMembershipFactory(organization=my_organization, is_admin=True)
        other_membership = PrescriberMembershipFactory(organization=other_organization)

        client.force_login(my_membership.user)
        response = client.post(
            reverse(
                "prescribers_views:deactivate_member",
                kwargs={"public_id": other_membership.user.public_id},
            ),
        )

        assert response.status_code == 404
        other_membership.refresh_from_db()
        assert other_membership.is_active is True
        assert mailoutbox == []

    def test_deactivate_with_no_perms(self, client):
        """
        Non-admin user can't change memberships
        """
        organization = PrescriberOrganizationFactory(with_membership=True)
        guest = ProfessionalFactory()
        organization.members.add(guest)

        client.force_login(guest)
        url = reverse("prescribers_views:deactivate_member", kwargs={"public_id": guest.public_id})
        response = client.post(url)
        assert response.status_code == 403

    @pytest.mark.parametrize("method", ["get", "post"])
    def test_deactivate_inactive_member(self, client, method, mailoutbox):
        organization = PrescriberOrganizationFactory()
        admin_membership = PrescriberMembershipFactory(organization=organization, is_admin=True)
        guest_membership = PrescriberMembershipFactory(organization=organization, is_active=False)

        client.force_login(admin_membership.user)
        request = getattr(client, method)
        response = request(
            reverse("prescribers_views:deactivate_member", kwargs={"public_id": guest_membership.user.public_id})
        )
        assert response.status_code == 404
        guest_membership.refresh_from_db()
        assert guest_membership.is_active is False
        assert mailoutbox == []

    @pytest.mark.parametrize("method", ["get", "post"])
    def test_deactivate_non_member(self, client, method, mailoutbox):
        organization = PrescriberOrganizationFactory()
        admin_membership = PrescriberMembershipFactory(organization=organization, is_admin=True)
        other_user = ProfessionalFactory()
        client.force_login(admin_membership.user)
        request = getattr(client, method)
        response = request(reverse("prescribers_views:deactivate_member", kwargs={"public_id": other_user.public_id}))
        assert response.status_code == 404
        assert mailoutbox == []

    def test_deactivate_admin(self, caplog, client, mailoutbox):
        organization = PrescriberOrganizationFactory()
        admin_membership = PrescriberMembershipFactory(organization=organization, is_admin=True)
        other_admin_membership = PrescriberMembershipFactory(organization=organization, is_admin=True)
        other_admin = other_admin_membership.user
        invitation = PrescriberWithOrgInvitationFactory(email=other_admin.email, organization=organization)

        client.force_login(admin_membership.user)
        response = client.post(
            reverse("prescribers_views:deactivate_member", kwargs={"public_id": other_admin.public_id})
        )

        assertRedirects(response, reverse("prescribers_views:members"))
        other_admin_membership.refresh_from_db()
        assert other_admin_membership.is_active is False
        assert other_admin_membership.updated_by_id == admin_membership.user_id
        assert other_admin_membership.updated_at is not None
        assert (
            f"Expired 1 invitations to prescribers.PrescriberOrganization {organization.pk} "
            f"for user_id={other_admin.pk}."
        ) in caplog.messages
        assert (
            f"Expired 0 invitations to prescribers.PrescriberOrganization {organization.pk} "
            f"from user_id={other_admin.pk}."
        ) in caplog.messages
        assert (
            f"User {admin_membership.user_id} deactivated prescribers.PrescriberMembership "
            f"of organization_id={organization.pk} for user_id={other_admin.pk} is_admin=True."
        ) in caplog.messages
        [email] = mailoutbox
        assert f"[TEST] [Désactivation] Vous n'êtes plus membre de {organization.display_name}" == email.subject
        assert "Un administrateur vous a retiré d'une structure sur La plateforme de l’inclusion" in email.body
        assert email.to == [other_admin_membership.user.email]
        invitation.refresh_from_db()
        assert invitation.has_expired is True

    def test_structure_selector(self, client):
        """
        Check that a deactivated member can't access the structure
        from dashboard selector
        """
        organization2 = PrescriberOrganizationFactory(with_membership=True)
        guest = organization2.members.first()

        organization1 = PrescriberOrganizationFactory(with_membership=True)
        admin = organization1.members.first()
        organization1.members.add(guest)

        memberships = guest.prescribermembership_set.all()
        assert len(memberships) == 2

        # Admin remove guest from structure
        client.force_login(admin)
        url = reverse("prescribers_views:deactivate_member", kwargs={"public_id": guest.public_id})
        response = client.post(url)
        assert response.status_code == 302
        client.logout()

        # guest must be able to login
        client.force_login(guest)
        url = reverse("dashboard:index")
        response = client.get(url)

        # Wherever guest lands should give a 200 OK
        assert response.status_code == 200

        # Check response context, only one prescriber organization should remain
        assert len(response.context["request"].organizations) == 1
