import pytest
from django.urls import reverse
from freezegun import freeze_time
from pytest_django.asserts import assertContains, assertNotContains, assertRedirects

from itou.common_apps.organizations.views import BaseMemberList
from itou.companies.enums import CompanyKind
from itou.utils.tokens import admin_request_token_generator
from tests.common_apps.organizations.tests import assert_set_admin_role_creation, assert_set_admin_role_removal
from tests.companies.factories import (
    CompanyFactory,
    CompanyMembershipFactory,
    CompanyWith2MembershipsFactory,
    EmployerFactory,
)
from tests.invitations.factories import EmployerInvitationFactory
from tests.users.factories import JobSeekerFactory, LaborInspectorFactory, PrescriberFactory, ProfessionalFactory
from tests.utils.testing import parse_response_to_soup, pretty_indented


class TestMembers:
    MORE_ADMIN_MSG = "Nous vous recommandons de nommer plusieurs administrateurs"

    @pytest.mark.parametrize(
        "factory,access",
        [
            [JobSeekerFactory, False],
            [EmployerFactory, True],
            [PrescriberFactory, False],
            [LaborInspectorFactory, False],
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
        response = client.get(reverse("companies_views:members"))
        if access:
            assert response.status_code == 200
        else:
            assert response.status_code == 403

    @freeze_time("2025-07-12 10:40")
    def test_members(self, client, snapshot, monkeypatch):
        monkeypatch.setattr("itou.common_apps.organizations.views.MAX_PENDING_INVITATION", 1)
        company = CompanyFactory(
            # snapshot includes financial_annex link only for iae kinds, always use an iae kind to prevent flaky test
            subject_to_iae_rules=True,
        )
        user = CompanyMembershipFactory(user__for_snapshot=True, company=company).user
        client.force_login(user)
        url = reverse("companies_views:members")
        response = client.get(url)
        assert (
            pretty_indented(
                parse_response_to_soup(
                    response, "#main", replace_in_attr=[("href", str(company.uid), "[UID of Organization]")]
                )
            )
            == snapshot
        )

        # Check invitation link, which carries the organization of the page
        invite_url = reverse("invitations_views:invite_employer", query={"organization": company.uid})
        assertContains(response, invite_url)

        EmployerInvitationFactory.create_batch(50, company=company)
        response = client.get(url)
        assertNotContains(response, invite_url)

    def test_members_pagination(self, client, monkeypatch):
        monkeypatch.setattr(BaseMemberList, "paginate_by", 1)
        company = CompanyFactory()
        CompanyMembershipFactory(company=company)
        user = company.members.first()
        client.force_login(user)
        url = reverse("companies_views:members")
        response = client.get(url)
        assertNotContains(response, url + "?page=1")

        CompanyMembershipFactory(company=company)
        response = client.get(url)
        assertContains(response, url + "?page=1")

    def test_active_members(self, client):
        company = CompanyFactory()
        active_member_active_user = CompanyMembershipFactory(company=company)
        active_member_inactive_user = CompanyMembershipFactory(company=company, user__is_active=False)
        inactive_member_active_user = CompanyMembershipFactory(company=company, is_active=False)
        inactive_member_inactive_user = CompanyMembershipFactory(
            company=company, is_active=False, user__is_active=False
        )

        client.force_login(active_member_active_user.user)
        url = reverse("companies_views:members")
        response = client.get(url)
        assert response.status_code == 200
        assert len(response.context["object_list"]) == 1
        assert active_member_active_user in response.context["object_list"]
        assert active_member_inactive_user not in response.context["object_list"]
        assert inactive_member_active_user not in response.context["object_list"]
        assert inactive_member_inactive_user not in response.context["object_list"]

    def test_members_admin_warning_one_user(self, client):
        company = CompanyFactory(with_membership=True)
        user = company.members.first()
        client.force_login(user)
        url = reverse("companies_views:members")
        response = client.get(url)
        assertNotContains(response, self.MORE_ADMIN_MSG)

    def test_members_admin_warning_two_users(self, client):
        company = CompanyWith2MembershipsFactory()
        user = company.members.first()
        client.force_login(user)
        url = reverse("companies_views:members")
        response = client.get(url)
        assertContains(response, self.MORE_ADMIN_MSG)

        # Set all users admins
        company.memberships.update(is_admin=True)
        response = client.get(url)
        assertNotContains(response, self.MORE_ADMIN_MSG)

    def test_members_admin_warning_many_users(self, client):
        company = CompanyWith2MembershipsFactory()
        CompanyMembershipFactory(company=company, user__is_active=False)
        CompanyMembershipFactory(company=company, is_admin=False, user__is_active=False)
        user = company.members.first()
        client.force_login(user)
        url = reverse("companies_views:members")
        response = client.get(url)
        assertContains(response, self.MORE_ADMIN_MSG)


class TestUserMembershipDeactivation:
    def test_self_deactivation(self, client):
        """
        A user, even if admin, can't self-deactivate
        (must be done by another admin)
        """
        company = CompanyFactory(with_membership=True)
        admin = company.members.filter(companymembership__is_admin=True).first()
        memberships = admin.companymembership_set.all()
        membership = memberships.first()

        client.force_login(admin)
        url = reverse("companies_views:deactivate_member", kwargs={"public_id": admin.public_id})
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
        company = CompanyFactory(name="Les petits paniers", email="petitspaniers@mailinator.com", kind=CompanyKind.EI)
        admin = CompanyMembershipFactory(company=company).user
        membership = CompanyMembershipFactory(company=company, is_admin=False, user__for_snapshot=True)
        guest = membership.user

        assert guest not in company.active_admin_members
        assert admin in company.active_admin_members

        received_invitation = EmployerInvitationFactory(email=guest.email, company=company)
        sent_invitation = EmployerInvitationFactory(sender=guest, company=company)
        sent_invitation_to_other = EmployerInvitationFactory(sender=guest)

        client.force_login(admin)
        url = reverse("companies_views:deactivate_member", kwargs={"public_id": guest.public_id})
        response = client.post(url)
        assert response.status_code == 302

        # User should be deactivated now
        membership.refresh_from_db()
        assert not membership.is_active
        assert admin == membership.updated_by
        assert membership.updated_at is not None
        assert f"Expired 1 invitations to companies.Company {company.pk} for user_id={guest.pk}." in caplog.messages
        assert f"Expired 1 invitations to companies.Company {company.pk} from user_id={guest.pk}." in caplog.messages
        assert (
            f"User {admin.pk} deactivated companies.CompanyMembership of organization_id={company.pk} "
            f"for user_id={guest.pk} is_admin=False."
        ) in caplog.messages

        # Check mailbox
        # User must have been notified of deactivation (we're human after all)
        assert len(mailoutbox) == 1
        email = mailoutbox[0]
        assert f"[TEST] [Désactivation] Vous n'êtes plus membre de {company.display_name}" == email.subject
        assert "Un administrateur vous a retiré d'une structure sur La plateforme de l’inclusion" in email.body
        assert email.to[0] == guest.email
        assert email.body == snapshot
        received_invitation.refresh_from_db()
        assert received_invitation.has_expired is True
        sent_invitation.refresh_from_db()
        assert sent_invitation.has_expired is True
        sent_invitation_to_other.refresh_from_db()
        assert sent_invitation_to_other.has_expired is False

    def test_deactivate_with_no_perms(self, client):
        """
        Non-admin user can't change memberships
        """
        company = CompanyWith2MembershipsFactory()
        guest = company.members.filter(companymembership__is_admin=False).first()
        client.force_login(guest)
        url = reverse("companies_views:deactivate_member", kwargs={"public_id": guest.public_id})
        response = client.post(url)
        assert response.status_code == 403

    def test_deactivate_user_from_another_organisation(self, client, mailoutbox):
        my_company = CompanyFactory()
        other_company = CompanyFactory()
        my_membership = CompanyMembershipFactory(company=my_company, is_admin=True)
        other_membership = CompanyMembershipFactory(company=other_company)

        client.force_login(my_membership.user)
        response = client.post(
            reverse(
                "companies_views:deactivate_member",
                kwargs={"public_id": other_membership.user.public_id},
            ),
        )

        assert response.status_code == 404
        other_membership.refresh_from_db()
        assert other_membership.is_active is True

    @pytest.mark.parametrize("method", ["get", "post"])
    def test_deactivate_inactive_member(self, client, method, mailoutbox):
        company = CompanyFactory()
        admin_membership = CompanyMembershipFactory(company=company, is_admin=True)
        guest_membership = CompanyMembershipFactory(company=company, is_active=False)

        client.force_login(admin_membership.user)
        request = getattr(client, method)
        response = request(
            reverse("companies_views:deactivate_member", kwargs={"public_id": guest_membership.user.public_id})
        )
        assert response.status_code == 404
        guest_membership.refresh_from_db()
        assert guest_membership.is_active is False
        assert mailoutbox == []

    @pytest.mark.parametrize("method", ["get", "post"])
    def test_deactivate_non_member(self, client, method, mailoutbox):
        company = CompanyFactory()
        admin_membership = CompanyMembershipFactory(company=company, is_admin=True)
        other_user = ProfessionalFactory()
        client.force_login(admin_membership.user)
        request = getattr(client, method)
        response = request(reverse("companies_views:deactivate_member", kwargs={"public_id": other_user.public_id}))
        assert response.status_code == 404
        assert mailoutbox == []

    def test_deactivate_admin(self, caplog, client, mailoutbox):
        company = CompanyFactory()
        admin_membership = CompanyMembershipFactory(company=company, is_admin=True)
        other_admin_membership = CompanyMembershipFactory(company=company, is_admin=True)
        other_admin = other_admin_membership.user
        invitation = EmployerInvitationFactory(email=other_admin.email, company=company)

        client.force_login(admin_membership.user)
        response = client.post(
            reverse("companies_views:deactivate_member", kwargs={"public_id": other_admin.public_id})
        )

        assertRedirects(response, reverse("companies_views:members"))
        other_admin_membership.refresh_from_db()
        assert other_admin_membership.is_active is False
        assert other_admin_membership.updated_by_id == admin_membership.user_id
        assert other_admin_membership.updated_at is not None
        assert (
            f"Expired 1 invitations to companies.Company {company.pk} for user_id={other_admin.pk}."
        ) in caplog.messages
        assert (
            f"Expired 0 invitations to companies.Company {company.pk} from user_id={other_admin.pk}."
        ) in caplog.messages
        assert (
            f"User {admin_membership.user_id} deactivated companies.CompanyMembership "
            f"of organization_id={company.pk} for user_id={other_admin.pk} is_admin=True."
        ) in caplog.messages
        [email] = mailoutbox
        assert f"[TEST] [Désactivation] Vous n'êtes plus membre de {company.display_name}" == email.subject
        assert "Un administrateur vous a retiré d'une structure sur La plateforme de l’inclusion" in email.body
        assert email.to == [other_admin_membership.user.email]
        invitation.refresh_from_db()
        assert invitation.has_expired is True

    def test_user_with_no_company_left(self, client):
        """
        Former employer with no membership left must not be able to log in.
        They are still "active" technically speaking, so if they
        are activated/invited again, they will be able to log in.
        """
        company = CompanyWith2MembershipsFactory()
        admin = company.members.filter(companymembership__is_admin=True).first()
        guest = company.members.filter(companymembership__is_admin=False).first()

        client.force_login(admin)
        url = reverse("companies_views:deactivate_member", kwargs={"public_id": guest.public_id})
        response = client.post(url)
        assert response.status_code == 302
        client.logout()

        client.force_login(guest)
        url = reverse("dashboard:index")
        response = client.get(url)

        # should be redirected to logout
        assertRedirects(response, reverse("logout:warning", kwargs={"kind": "no_organization"}))

    def test_structure_selector(self, client):
        """
        Check that a deactivated member can't access the structure
        from the dashboard selector
        """
        company_2 = CompanyFactory(with_membership=True)
        guest = company_2.members.first()

        company_1 = CompanyWith2MembershipsFactory()
        admin = company_1.members.first()
        company_1.members.add(guest)

        memberships = guest.companymembership_set.all()
        assert len(memberships) == 2

        # Admin remove guest from structure
        client.force_login(admin)
        url = reverse("companies_views:deactivate_member", kwargs={"public_id": guest.public_id})
        response = client.post(url)
        assert response.status_code == 302
        client.logout()

        # guest must be able to login
        client.force_login(guest)
        url = reverse("dashboard:index")
        response = client.get(url)

        # Wherever guest lands should give a 200 OK
        assert response.status_code == 200

        # Check response context, only one company should remain
        assert len(response.context["request"].organizations) == 1


class TestCompanyAdminMembersManagement:
    def test_add_admin(self, caplog, client, mailoutbox):
        """
        Check the ability for an admin to add another admin to the company
        """
        company = CompanyWith2MembershipsFactory()
        admin = company.members.filter(companymembership__is_admin=True).first()
        guest = company.members.filter(companymembership__is_admin=False).first()

        client.force_login(admin)
        url = reverse("companies_views:update_admin_role", kwargs={"action": "add", "public_id": guest.public_id})

        # Redirection to confirm page
        response = client.get(url)
        assert response.status_code == 200

        # Confirm action
        response = client.post(url)
        assert response.status_code == 302

        company.refresh_from_db()
        assert_set_admin_role_creation(guest, company, mailoutbox)

        assert (
            f"User {admin.pk} set admin role for companies.CompanyMembership of "
            f"organization_id={company.pk}: user_id={guest.pk} is_admin=True."
        ) in caplog.messages

    def test_remove_admin(self, caplog, client, mailoutbox):
        """
        Check the ability for an admin to remove another admin
        """
        company = CompanyWith2MembershipsFactory()
        admin = company.members.filter(companymembership__is_admin=True).first()
        guest = company.members.filter(companymembership__is_admin=False).first()

        membership = guest.companymembership_set.first()
        membership.is_admin = True
        membership.save()
        assert guest in company.active_admin_members

        client.force_login(admin)
        url = reverse("companies_views:update_admin_role", kwargs={"action": "remove", "public_id": guest.public_id})

        # Redirection to confirm page
        response = client.get(url)
        assert response.status_code == 200

        # Confirm action
        response = client.post(url)
        assert response.status_code == 302

        company.refresh_from_db()
        assert_set_admin_role_removal(guest, company, mailoutbox)

        assert (
            f"User {admin.pk} set admin role for companies.CompanyMembership of "
            f"organization_id={company.pk}: user_id={guest.pk} is_admin=False."
        ) in caplog.messages

    def test_admin_management_permissions(self, client):
        """
        Non-admin users can't update admin members
        """
        company = CompanyWith2MembershipsFactory()
        admin = company.members.filter(companymembership__is_admin=True).first()
        guest = company.members.filter(companymembership__is_admin=False).first()

        client.force_login(guest)
        url = reverse("companies_views:update_admin_role", kwargs={"action": "remove", "public_id": admin.public_id})

        # Redirection to confirm page
        response = client.get(url)
        assert response.status_code == 403

        # Confirm action
        response = client.post(url)
        assert response.status_code == 403

        # Add self as admin with no privilege
        url = reverse("companies_views:update_admin_role", kwargs={"action": "add", "public_id": guest.public_id})

        response = client.get(url)
        assert response.status_code == 403

        response = client.post(url)
        assert response.status_code == 403

    def test_suspicious_action(self, client):
        """
        Test "suspicious" actions: action code not registered for use (even if admin)
        """
        suspicious_action = "h4ckm3"
        company = CompanyWith2MembershipsFactory()
        admin = company.members.filter(companymembership__is_admin=True).first()
        guest = company.members.filter(companymembership__is_admin=False).first()

        client.force_login(guest)
        response = client.get(
            reverse(
                "companies_views:update_admin_role",
                kwargs={"action": suspicious_action, "public_id": admin.public_id},
            )
        )
        assert response.status_code == 400


class TestRequestAdminRole:
    URL = reverse("companies_views:request_admin_role")

    def test_banner_shown_when_no_admin_and_auth_email(self, client):
        membership = CompanyMembershipFactory(
            company__auth_email="contact@example.com",
            is_admin=False,
        )
        client.force_login(membership.user)
        response = client.get(reverse("companies_views:members"))
        assertContains(response, "aucun administrateur")
        assertContains(response, self.URL)

    def test_banner_not_shown_when_admin_exists(self, client):
        membership = CompanyMembershipFactory(
            company__auth_email="contact@example.com",
            is_admin=True,
        )
        client.force_login(membership.user)
        response = client.get(reverse("companies_views:members"))
        assertNotContains(response, self.URL)

    def test_banner_not_shown_without_auth_email(self, client):
        membership = CompanyMembershipFactory(
            company__auth_email="",
            is_admin=False,
        )
        client.force_login(membership.user)
        response = client.get(reverse("companies_views:members"))
        assertNotContains(response, self.URL)

    @freeze_time("2026-01-15")
    def test_post_sends_email_to_auth_email(self, client, mailoutbox, snapshot):
        membership = CompanyMembershipFactory(
            company__for_snapshot=True,
            company__pk=1000,
            user__for_snapshot=True,
            user__pk=1000,
            is_admin=False,
        )
        client.force_login(membership.user)
        response = client.post(self.URL)
        assertRedirects(response, reverse("companies_views:members"), fetch_redirect_response=False)
        assert len(mailoutbox) == 1
        [admin_request_email] = mailoutbox
        assert admin_request_email.subject == snapshot(name="admin_request email subject")
        assert admin_request_email.body == snapshot(name="admin_request email body")

    def test_post_forbidden_if_no_auth_email(self, client):
        membership = CompanyMembershipFactory(
            company__auth_email="",
            is_admin=False,
        )
        client.force_login(membership.user)
        response = client.post(self.URL)
        assert response.status_code == 403

    def test_post_forbidden_if_admin_already_exists(self, client):
        membership = CompanyMembershipFactory(
            company__auth_email="contact@example.com",
            is_admin=True,
        )
        client.force_login(membership.user)
        response = client.post(self.URL)
        assert response.status_code == 403

    def test_post_requires_employer(self, client):
        user = PrescriberFactory()
        client.force_login(user)
        response = client.post(self.URL)
        assert response.status_code == 403


class TestConfirmAdminRole:
    def _get_url(self, company, user):
        token = admin_request_token_generator.make_token(company, user)
        return reverse(
            "companies_views:confirm_admin_role",
            kwargs={"company_pk": company.pk, "token": token},
        )

    @freeze_time("2026-01-15")
    def test_promotes_user_to_admin(self, client, mailoutbox, snapshot):
        membership = CompanyMembershipFactory(
            company__for_snapshot=True,
            company__pk=1000,
            user__for_snapshot=True,
            is_admin=False,
        )
        client.force_login(membership.user)
        url = self._get_url(membership.company, membership.user)
        response = client.get(url)
        assertRedirects(response, reverse("dashboard:index"), fetch_redirect_response=False)
        membership.refresh_from_db()
        assert membership.is_admin
        assert len(mailoutbox) == 1
        [add_admin_email] = mailoutbox
        assert add_admin_email.subject == snapshot(name="add_admin email subject")
        assert add_admin_email.body == snapshot(name="add_admin email body")

    def test_invalid_token_rejected(self, client):
        membership = CompanyMembershipFactory(
            company__auth_email="contact@example.com",
            is_admin=False,
        )
        client.force_login(membership.user)
        url = reverse(
            "companies_views:confirm_admin_role",
            kwargs={"company_pk": membership.company.pk, "token": "bad-token"},
        )
        response = client.get(url)
        assertRedirects(response, reverse("dashboard:index"), fetch_redirect_response=False)
        membership.refresh_from_db()
        assert not membership.is_admin

    def test_token_invalidated_after_use(self, client, mailoutbox):
        membership = CompanyMembershipFactory(
            company__auth_email="contact@example.com",
            is_admin=False,
        )
        client.force_login(membership.user)
        url = self._get_url(membership.company, membership.user)

        client.get(url)
        membership.refresh_from_db()
        assert membership.is_admin
        email_count_after_first = len(mailoutbox)

        # Second use of the same token: already admin, token hash changes → rejected
        response = client.get(url)
        assertRedirects(response, reverse("dashboard:index"), fetch_redirect_response=False)
        assert len(mailoutbox) == email_count_after_first  # no additional email

    def test_unknown_company_returns_404(self, client):
        membership = CompanyMembershipFactory(
            company__auth_email="contact@example.com",
            is_admin=False,
        )
        client.force_login(membership.user)
        url = reverse(
            "companies_views:confirm_admin_role",
            kwargs={"company_pk": 99999999, "token": "any-token"},
        )
        response = client.get(url)
        assert response.status_code == 404

    def test_rejected_if_admin_already_exists(self, client, mailoutbox):
        existing_admin = CompanyMembershipFactory(
            company__auth_email="contact@example.com",
            is_admin=True,
        )
        requester = CompanyMembershipFactory(
            company=existing_admin.company,
            is_admin=False,
        )
        url = self._get_url(requester.company, requester.user)
        client.force_login(requester.user)
        response = client.get(url)
        assertRedirects(response, reverse("dashboard:index"), fetch_redirect_response=False)
        requester.refresh_from_db()
        assert not requester.is_admin
        assert len(mailoutbox) == 0
