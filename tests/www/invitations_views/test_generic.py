import random
import uuid
from functools import partial
from urllib.parse import quote, urlencode

import pytest
from django.conf import settings
from django.contrib import messages
from django.shortcuts import reverse
from django.urls import reverse_lazy
from django.utils.html import escape
from freezegun import freeze_time
from pytest_django.asserts import (
    assertContains,
    assertMessages,
    assertNotContains,
    assertRedirects,
    assertTemplateUsed,
)

from itou.invitations.models import EmployerInvitation, LaborInspectorInvitation, PrescriberWithOrgInvitation
from itou.prescribers.enums import PrescriberOrganizationKind
from itou.users.enums import KIND_EMPLOYER
from itou.users.models import User
from itou.utils import constants as global_constants
from itou.www.login.constants import ITOU_SESSION_LOGIN_EMAIL_KEY
from tests.companies.factories import CompanyFactory, CompanyMembershipFactory
from tests.institutions.factories import InstitutionFactory, InstitutionMembershipFactory
from tests.invitations.factories import (
    EmployerInvitationFactory,
    LaborInspectorInvitationFactory,
    PrescriberWithOrgInvitationFactory,
)
from tests.prescribers.factories import PrescriberMembershipFactory, PrescriberOrganizationFactory
from tests.users.factories import DEFAULT_PASSWORD, ItouStaffFactory, JobSeekerFactory, ProfessionalFactory
from tests.utils.testing import accept_legal_terms, answer_email_tracking_consent, assert_previous_step


NOT_MEMBER = "Cet ajout de collaborateurs concerne une structure dont vous ne faites pas ou plus partie."
NOTHING_SENT = "Aucun collaborateur n’a été ajouté."


def select_organization(client, organization):
    session = client.session
    session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY] = organization.organization_switch_key
    session.save()


def current_organization_key(client):
    return client.session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY]


class PrescriberMixin:
    org_factory = staticmethod(partial(PrescriberOrganizationFactory, kind=PrescriberOrganizationKind.CAP_EMPLOI))
    org_name = "organization"
    membership_factory = PrescriberMembershipFactory
    user_factory = ProfessionalFactory
    invitation_factory = PrescriberWithOrgInvitationFactory
    invitation_model = PrescriberWithOrgInvitation
    invitation_url = reverse_lazy("invitations_views:invite_prescriber_with_org")
    members_url = reverse_lazy("prescribers_views:members")


class CompanyMixin:
    org_factory = CompanyFactory
    membership_factory = CompanyMembershipFactory
    org_name = "company"
    user_factory = ProfessionalFactory
    invitation_factory = EmployerInvitationFactory
    invitation_model = EmployerInvitation
    invitation_url = reverse_lazy("invitations_views:invite_employer")
    members_url = reverse_lazy("companies_views:members")


class InstitutionMixin:
    org_factory = InstitutionFactory
    membership_factory = InstitutionMembershipFactory
    org_name = "institution"
    user_factory = ProfessionalFactory
    invitation_factory = LaborInspectorInvitationFactory
    invitation_model = LaborInspectorInvitation
    invitation_url = reverse_lazy("invitations_views:invite_labor_inspector")
    members_url = reverse_lazy("institutions_views:members")


class BaseTestSendInvitation:
    def setup_test(self, client):
        self.organization = self.org_factory()
        self.sender = self.membership_factory(**{self.org_name: self.organization}).user

        self.guest_data = {"first_name": "Léonie", "last_name": "Bathiat", "email": "leonie@example.com"}
        self.post_data = {
            "form-TOTAL_FORMS": "1",
            "form-INITIAL_FORMS": "0",
            "form-MIN_NUM_FORMS": "",
            "form-MAX_NUM_FORMS": "",
            "form-0-first_name": self.guest_data["first_name"],
            "form-0-last_name": self.guest_data["last_name"],
            "form-0-email": self.guest_data["email"],
        }
        client.force_login(self.sender)

    def assert_created_invitation(self):
        invitation = self.invitation_model.objects.get(**{self.org_name: self.organization})
        assert invitation.first_name == self.post_data["form-0-first_name"]
        assert invitation.last_name == self.post_data["form-0-last_name"]
        assert invitation.email == self.post_data["form-0-email"]
        assert getattr(invitation, self.org_name) == self.organization

    def assert_no_invitation(self, response, reason):
        assert not response.context["formset"].is_valid()
        assert response.context["formset"].errors[0]["email"][0] == reason
        assert not self.invitation_model.objects.exists()

    def test_previous_step_link(self, client):
        self.setup_test(client)
        response = client.get(self.invitation_url)
        assert_previous_step(response, self.members_url)

    @freeze_time("2025-04-10")
    def test_new_user(self, client, mailoutbox):
        self.setup_test(client)
        response = client.post(self.invitation_url, data=self.post_data, follow=True)
        assertRedirects(response, self.members_url)
        assertMessages(
            response,
            [
                messages.Message(
                    messages.SUCCESS,
                    (
                        "Collaborateur ajouté||Pour rejoindre votre organisation, il suffira à votre collaborateur "
                        "de cliquer sur le lien d'activation contenu dans l'e-mail avant le 24 avril 2025."
                    ),
                    extra_tags="toast",
                ),
            ],
        )
        self.assert_created_invitation()

        # Make sure an email has been sent to the invited person
        outbox_emails = [receiver for message in mailoutbox for receiver in message.to]
        assert self.post_data["form-0-email"] in outbox_emails

    def test_existing_user(self, client):
        self.setup_test(client)
        guest = self.user_factory()
        self.post_data["form-0-first_name"] = guest.first_name
        self.post_data["form-0-last_name"] = guest.last_name
        self.post_data["form-0-email"] = guest.email
        response = client.post(self.invitation_url, data=self.post_data, follow=True)
        assertRedirects(response, self.members_url)
        self.assert_created_invitation()

    def test_multiple_users(self, client):
        self.setup_test(client)
        guest = self.user_factory.build()
        self.post_data["form-TOTAL_FORMS"] = "2"
        self.post_data["form-1-first_name"] = guest.first_name
        self.post_data["form-1-last_name"] = guest.last_name
        self.post_data["form-1-email"] = self.post_data["form-0-email"]
        response = client.post(self.invitation_url, data=self.post_data, follow=True)
        assertContains(
            response,
            escape("Les collaborateurs doivent avoir des adresses e-mail différentes."),
        )
        assert self.invitation_model.objects.count() == 0

        self.post_data["form-1-email"] = guest.email
        client.post(self.invitation_url, data=self.post_data, follow=True)
        assert self.invitation_model.objects.count() == 2

    def test_former_member(self, client):
        """
        Admins can "deactivate" members of the organization (making the membership inactive).
        A deactivated member must be able to receive new invitations.
        """
        self.setup_test(client)
        # Invite user (part 1)
        guest = self.user_factory()
        self.post_data["form-0-first_name"] = guest.first_name
        self.post_data["form-0-last_name"] = guest.last_name
        self.post_data["form-0-email"] = guest.email
        response = client.post(self.invitation_url, data=self.post_data, follow=True)
        assertRedirects(response, self.members_url)
        self.assert_created_invitation()

        # Deactivate user
        membership = self.membership_factory(user=guest, **{self.org_name: self.organization})
        self.organization.deactivate_membership(membership, updated_by=self.organization.members.first())
        assert guest not in self.organization.active_members
        # Invite user (the revenge)
        response = client.post(self.invitation_url, data=self.post_data, follow=True)
        assertRedirects(response, self.members_url)
        assert self.invitation_model.objects.filter(**{self.org_name: self.organization}).count() == 2

    def test_two_institutions_invite_the_same_guest(self, client):
        self.setup_test(client)
        # institution 1 invites guest.
        client.post(self.invitation_url, data=self.post_data, follow=True)
        assert self.invitation_model.objects.count() == 1

        # institution 2 invites guest as well.
        organization_2 = self.org_factory()
        sender_2 = self.membership_factory(**{self.org_name: organization_2}).user
        client.force_login(sender_2)
        client.post(self.invitation_url, data=self.post_data)
        assert self.invitation_model.objects.count() == 2
        invitation = self.invitation_model.objects.get(**{self.org_name: organization_2})
        assert invitation.first_name == self.guest_data["first_name"]
        assert invitation.last_name == self.guest_data["last_name"]
        assert invitation.email == self.guest_data["email"]

    def test_too_many_invitations(self, client, monkeypatch):
        monkeypatch.setattr("itou.www.invitations_views.views.MAX_PENDING_INVITATION", 1)
        self.setup_test(client)
        self.invitation_factory(**{self.org_name: self.organization})
        response = client.get(self.invitation_url)
        assertRedirects(response, self.members_url)
        assertMessages(response, [messages.Message(messages.ERROR, "Vous ne pouvez pas avoir plus de 1 invitations.")])

    def test_limit_new_invitations(self, client, monkeypatch):
        monkeypatch.setattr("itou.www.invitations_views.views.MAX_PENDING_INVITATION", 1)
        self.setup_test(client)
        guest = self.user_factory.build()
        self.post_data["form-TOTAL_FORMS"] = "2"
        self.post_data["form-1-first_name"] = guest.first_name
        self.post_data["form-1-last_name"] = guest.last_name
        self.post_data["form-1-email"] = guest.email
        response = client.post(self.invitation_url, data=self.post_data, follow=True)
        assert response.status_code == 200
        assertContains(response, "Veuillez soumettre au plus 1 formulaire")
        assert self.invitation_model.objects.count() == 0

        self.post_data["form-TOTAL_FORMS"] = "1"
        del self.post_data["form-1-first_name"]
        del self.post_data["form-1-last_name"]
        del self.post_data["form-1-email"]
        response = client.post(self.invitation_url, data=self.post_data, follow=True)
        assertRedirects(response, self.members_url)
        assert self.invitation_model.objects.count() == 1

    def test_existing_user_has_bad_kind(self, client):
        self.setup_test(client)
        guest = random.choice([JobSeekerFactory, ItouStaffFactory])()
        post_data = {
            "form-TOTAL_FORMS": "1",
            "form-INITIAL_FORMS": "0",
            "form-MIN_NUM_FORMS": "",
            "form-MAX_NUM_FORMS": "",
            "form-0-first_name": guest.first_name,
            "form-0-last_name": guest.last_name,
            "form-0-email": guest.email,
        }

        response = client.post(self.invitation_url, data=post_data)
        assert response.status_code == 200
        self.assert_no_invitation(response, "Cet utilisateur n’est pas un professionnel.")

    def test_already_a_member(self, client):
        self.setup_test(client)
        # The invited user is already a member
        guest = self.user_factory()
        self.membership_factory(user=guest, **{self.org_name: self.organization})
        post_data = {
            "form-TOTAL_FORMS": "1",
            "form-INITIAL_FORMS": "0",
            "form-MIN_NUM_FORMS": "",
            "form-MAX_NUM_FORMS": "",
            "form-0-first_name": guest.first_name,
            "form-0-last_name": guest.last_name,
            "form-0-email": guest.email,
        }
        response = client.post(self.invitation_url, data=post_data)
        assert response.status_code == 200
        if self.org_name == "organization":
            self.assert_no_invitation(response, "Cette personne fait déjà partie de votre organisation.")
        else:
            self.assert_no_invitation(response, "Cette personne fait déjà partie de votre structure.")

    def test_form_is_posted_with_its_organization(self, client):
        self.setup_test(client)
        response = client.get(self.invitation_url)
        form_post_url = response.context["form_post_url"]
        assert form_post_url == f"{self.invitation_url}?{urlencode({'organization': self.organization.uid})}"

        response = client.post(form_post_url, data=self.post_data)
        assertRedirects(response, self.members_url, fetch_redirect_response=False)
        self.assert_created_invitation()

    def test_form_names_its_organization(self, client):
        self.setup_test(client)
        response = client.get(self.invitation_url)
        assertContains(
            response,
            escape(f"Les collaborateurs ajoutés rejoindront la structure « {self.organization.display_name} »."),
        )

    def test_requested_organization_is_not_the_current_one(self, client):
        self.setup_test(client)
        current_organization = self.membership_factory(user=self.sender).get_organization()
        select_organization(client, current_organization)
        url = f"{self.invitation_url}?{urlencode({**self.guest_data, 'organization': self.organization.uid})}"

        response = client.get(url)
        assertTemplateUsed(response, "invitations_views/switch_organization.html")
        assertContains(
            response,
            escape(
                f"Cet ajout de collaborateurs concerne la structure {self.organization.display_name}, "
                f"mais votre structure active est {current_organization.display_name}. "
                f"Connectez-vous à la structure {self.organization.display_name} pour continuer."
            ),
        )
        switch_url = reverse("dashboard:switch_organization")
        assertContains(response, f'action="{switch_url}?next_url={quote(url)}"')
        assertContains(response, f'value="{self.organization.organization_switch_key}"')
        assertNotContains(response, NOTHING_SENT)
        assert_previous_step(response, reverse("dashboard:index"))
        # No silent switch, which would change the organization of every other tab
        assert current_organization_key(client) == current_organization.organization_switch_key

        response = client.post(
            reverse("dashboard:switch_organization", query={"next_url": url}),
            {"organization_key": self.organization.organization_switch_key},
        )
        assertRedirects(response, url, fetch_redirect_response=False)
        response = client.get(url)
        assertTemplateUsed(response, "invitations_views/create.html")
        response = client.post(response.context["form_post_url"], data=self.post_data)
        assertRedirects(response, self.members_url, fetch_redirect_response=False)
        self.assert_created_invitation()
        assert not self.invitation_model.objects.filter(**{self.org_name: current_organization}).exists()

    def test_current_organization_changed_before_submission(self, client):
        self.setup_test(client)
        other_organization = self.membership_factory(user=self.sender).get_organization()
        select_organization(client, self.organization)
        response = client.get(self.invitation_url)
        form_post_url = response.context["form_post_url"]

        # Another organization is selected in another tab
        select_organization(client, other_organization)
        response = client.post(form_post_url, data=self.post_data)
        assert response.status_code == 200
        assertTemplateUsed(response, "invitations_views/switch_organization.html")
        assertContains(response, NOTHING_SENT)
        assert not self.invitation_model.objects.exists()
        assert current_organization_key(client) == other_organization.organization_switch_key

    def test_membership_lost_before_submission(self, client):
        self.setup_test(client)
        self.membership_factory(user=self.sender)
        select_organization(client, self.organization)
        response = client.get(self.invitation_url)
        form_post_url = response.context["form_post_url"]

        self.organization.memberships.filter(user=self.sender).update(is_active=False)
        response = client.post(form_post_url, data=self.post_data)
        assertRedirects(response, reverse("dashboard:index"), fetch_redirect_response=False)
        assertMessages(response, [messages.Message(messages.ERROR, NOT_MEMBER)])
        assert not self.invitation_model.objects.exists()

    @pytest.mark.parametrize("method", ["get", "post"])
    @pytest.mark.parametrize("requested", ["other_organization", "inactive_membership", "unknown", "malformed"])
    def test_requested_organization_without_membership(self, client, method, requested):
        self.setup_test(client)
        match requested:
            case "other_organization":
                organization_uid = self.membership_factory().get_organization().uid
            case "inactive_membership":
                organization_uid = self.membership_factory(user=self.sender, is_active=False).get_organization().uid
            case "unknown":
                organization_uid = uuid.uuid4()
            case "malformed":
                organization_uid = "invalid"
        url = f"{self.invitation_url}?{urlencode({'organization': organization_uid})}"

        response = client.get(url) if method == "get" else client.post(url, data=self.post_data)
        assertRedirects(response, reverse("dashboard:index"), fetch_redirect_response=False)
        assertMessages(response, [messages.Message(messages.ERROR, NOT_MEMBER)])
        assert not self.invitation_model.objects.exists()
        assert current_organization_key(client) == self.organization.organization_switch_key


class TestSendInstitutionInvitation(InstitutionMixin, BaseTestSendInvitation):
    pass


class TestSendPrescriberInvitation(PrescriberMixin, BaseTestSendInvitation):
    def test_new_user_with_prefill(self, client):
        self.setup_test(client)
        response = client.get(
            self.invitation_url, data={"first_name": "Emma", "last_name": "Watson", "email": "emma@example.com"}
        )
        # The form is prefilled with GET params (if valid)
        assertContains(response, "Emma")

    def test_requested_organization_of_another_kind(self, client):
        self.setup_test(client)
        company = CompanyMembershipFactory(user=self.sender).company
        select_organization(client, company)
        url = f"{self.invitation_url}?{urlencode({'organization': self.organization.uid})}"

        response = client.get(url)
        assertTemplateUsed(response, "invitations_views/switch_organization.html")
        # Not the members page of prescribers, forbidden while the company is active
        assert_previous_step(response, reverse("dashboard:index"))

        response = client.post(
            reverse("dashboard:switch_organization", query={"next_url": url}),
            {"organization_key": self.organization.organization_switch_key},
        )
        assertRedirects(response, url, fetch_redirect_response=False)
        response = client.get(url)
        response = client.post(response.context["form_post_url"], data=self.post_data)
        assertRedirects(response, self.members_url, fetch_redirect_response=False)
        self.assert_created_invitation()


class TestSendCompanyInvitation(CompanyMixin, BaseTestSendInvitation):
    pass


class BaseTestAcceptInvitation:
    def assert_invitation_is_accepted(self, response, user, invitation, mailoutbox, *, messages_response=None):
        """Make sure that the invitation has been accepted and the user is now a member.

        When the flow goes through the legal terms acceptance page, messages are consumed there. In that case
        pass the intermediate response (the one rendered on the legal-terms page) as ``messages_response`` so
        that the message assertions are run against the right response object.
        """
        if messages_response is None:
            messages_response = response
        user.refresh_from_db()
        invitation.refresh_from_db()
        assert user.is_professional

        assert invitation.accepted_at
        organization = getattr(invitation, self.org_name)
        assert organization.members.count() == 2

        # Make sure there's a welcome message.
        assertContains(
            messages_response,
            escape(f"Vous êtes désormais membre de l'organisation {organization.display_name}."),
        )

        # A confirmation e-mail is sent to the invitation sender.
        assert len(mailoutbox) == 1
        assert len(mailoutbox[0].to) == 1
        assert invitation.sender.email == mailoutbox[0].to[0]

        # Assert the user sees his new organization dashboard.
        assert response.wsgi_request.user == user
        assert response.wsgi_request.current_organization == organization

    def test_existing_user(self, client, mailoutbox):
        user = self.user_factory(has_completed_welcoming_tour=True)
        invitation = self.invitation_factory(email=user.email)
        client.force_login(user)

        response = client.get(invitation.acceptance_link, follow=True)
        assertRedirects(response, reverse("dashboard:index"))
        # /invitations/<uuid>/join_xxxx then /dashboard
        assert len(response.redirect_chain) == 2
        self.assert_invitation_is_accepted(response, user, invitation, mailoutbox)

    def test_existing_user__different_email_case(self, client, mailoutbox):
        user = self.user_factory(has_completed_welcoming_tour=True)
        invitation = self.invitation_factory(email=user.email.upper())
        client.force_login(user)

        response = client.get(invitation.acceptance_link, follow=True)
        assertRedirects(response, reverse("dashboard:index"))
        self.assert_invitation_is_accepted(response, user, invitation, mailoutbox)

    def test_existing_user__belongs_to_another_organization(self, client, mailoutbox):
        user = self.membership_factory(user__has_completed_welcoming_tour=True).user
        invitation = self.invitation_factory(email=user.email)
        client.force_login(user)

        response = client.get(invitation.acceptance_link, follow=True)
        assertRedirects(response, reverse("dashboard:index"))
        self.assert_invitation_is_accepted(response, user, invitation, mailoutbox)
        if self.org_name == "organization":
            assert user.prescriberorganization_set.count() == 2
        elif self.org_name == "company":
            assert user.company_set.count() == 2
        else:
            assert user.institution_set.count() == 2

    def test_existing_user__login_with_django(self, client, mailoutbox):
        user = self.user_factory(
            with_verified_email=True,
            has_completed_welcoming_tour=True,
            identity_provider="DJANGO",
        )
        invitation = self.invitation_factory(email=user.email)

        response = client.get(invitation.acceptance_link, follow=True)
        login_url = reverse(
            "login:existing_user",
            query={"next": invitation.acceptance_url_for_existing_user},
        )
        assertRedirects(response, login_url)
        assert client.session[ITOU_SESSION_LOGIN_EMAIL_KEY] == user.email
        assert not invitation.accepted_at

        response = client.post(
            response.wsgi_request.get_full_path(),
            data={"login": user.email, "password": DEFAULT_PASSWORD},
            follow=True,
        )
        assert response.context["user"].is_authenticated
        assertRedirects(response, reverse("dashboard:activate_pro_connect_account"))
        self.assert_invitation_is_accepted(response, user, invitation, mailoutbox)

    def test_auto_accept_invitation__django_login(self, client, mailoutbox):
        # The user's invitations are automatically accepted at login
        user = self.user_factory(
            with_verified_email=True,
            has_completed_welcoming_tour=True,
            identity_provider="DJANGO",
        )
        invitation = self.invitation_factory(email=user.email)

        session = client.session
        session[ITOU_SESSION_LOGIN_EMAIL_KEY] = user.email
        session.save()
        login_url = reverse("login:existing_user")
        form_data = {
            "login": user.email,
            "password": DEFAULT_PASSWORD,
        }
        response = client.post(login_url, data=form_data, follow=True)
        assertRedirects(response, reverse("dashboard:activate_pro_connect_account"))
        self.assert_invitation_is_accepted(response, user, invitation, mailoutbox)

    def test_existing_user_has_bad_kind(self, client):
        user = random.choice([JobSeekerFactory, ItouStaffFactory])()
        invitation = self.invitation_factory(email=user.email)

        client.force_login(user)
        response = client.get(invitation.acceptance_link, follow=True)
        assert response.status_code == 403
        invitation.refresh_from_db()
        assert not invitation.accepted_at

    def test_connected_user_is_not_the_invited_user(self, client):
        invitation = self.invitation_factory()
        user = self.membership_factory().user
        client.force_login(user)
        response = client.get(invitation.acceptance_link, follow=True)
        assertRedirects(response, reverse("account_logout"))
        invitation.refresh_from_db()
        assert not invitation.accepted_at
        assertContains(response, escape("Un utilisateur est déjà connecté."))

    def test_expired_invitation_with_new_user(self, client):
        invitation = self.invitation_factory(expired=True)

        # User wants to join our website but it's too late!
        response = client.get(invitation.acceptance_link, follow=True)
        assertContains(response, "Lien d'activation expiré", html=True)
        assertContains(response, escape("Ce lien n'est plus valide."))

    def test_expired_invitation_with_existing_user(self, client):
        user = self.user_factory()
        invitation = self.invitation_factory(expired=True, email=user.email)

        # GET or POST in this case
        response = client.get(invitation.acceptance_link, follow=True)
        assertContains(response, escape("Ce lien n'est plus valide."))

        client.force_login(user)
        # Try to bypass the first check by directly reaching the join endpoint
        response = client.get(invitation.acceptance_url_for_existing_user, follow=True)
        # The 2 views return the same error message
        assertContains(response, escape("Ce lien n'est plus valide."))

    def test_non_existent_invitation(self, client):
        invitation = self.invitation_factory(first_name="Léonie", last_name="Bathiat", email="leonie@bathiat.com")
        url = invitation.acceptance_link
        invitation.delete()
        response = client.get(url, follow=True)
        assert response.status_code == 404

    def test_already_accepted_invitation(self, client):
        invitation = self.invitation_factory(accepted=True)
        response = client.get(invitation.acceptance_link, follow=True)
        assertContains(response, "Lien d'activation déjà accepté", html=True)

    def test_new_user__ProConnect_signup(self, client, mailoutbox, pro_connect):
        invitation = self.invitation_factory(email=pro_connect.oidc_userinfo["email"])
        response = client.get(invitation.acceptance_link, follow=True)
        pro_connect.assertContainsButton(response)

        # We don't put the full path with the FQDN in the parameters
        previous_url = invitation.acceptance_link.split(settings.ITOU_FQDN)[1]
        next_url = invitation.acceptance_url_for_existing_user
        params = {
            "user_email": invitation.email,
            "channel": "invitation",
            "previous_url": previous_url,
            "next_url": next_url,
        }
        url = escape(f"{pro_connect.authorize_url}?{urlencode(params)}")
        assertContains(response, url + '"')

        response = pro_connect.mock_oauth_dance(
            client,
            user_email=invitation.email,
            channel="invitation",
            previous_url=previous_url,
            next_url=next_url,
        )
        terms_page_response = client.get(response.url, follow=True)
        response = accept_legal_terms(client, terms_page_response)
        response = answer_email_tracking_consent(client, response)
        redirect_url = (
            reverse("dashboard:index") if self.org_name == "institution" else reverse("welcoming_tour:index")
        )
        assertRedirects(response, redirect_url)

        user = User.objects.get(email=invitation.email)
        self.assert_invitation_is_accepted(
            response, user, invitation, mailoutbox, messages_response=terms_page_response
        )

    def test_auto_accept_invitation__ProConnect_login(self, client, mailoutbox, pro_connect):
        # The user's invitations are automatically accepted at login
        invitation = self.invitation_factory(email=pro_connect.oidc_userinfo["email"])

        response = pro_connect.mock_oauth_dance(
            client,
            user_email=invitation.email,
        )
        assertRedirects(response, reverse("welcoming_tour:index"), fetch_redirect_response=False)
        terms_page_response = client.get(response.url, follow=True)
        response = accept_legal_terms(client, terms_page_response)

        user = User.objects.get(email=invitation.email)
        self.assert_invitation_is_accepted(
            response, user, invitation, mailoutbox, messages_response=terms_page_response
        )

    def test_existing_user__login_with_ProConnect(self, client, mailoutbox, pro_connect):
        invitation = self.invitation_factory(email=pro_connect.oidc_userinfo["email"])
        user = self.user_factory(
            username=pro_connect.oidc_userinfo["sub"],
            email=pro_connect.oidc_userinfo["email"],
            has_completed_welcoming_tour=True,
        )
        response = client.get(invitation.acceptance_link, follow=True)

        login_url = reverse(
            "login:existing_user",
            query={"next": invitation.acceptance_url_for_existing_user},
        )
        assertRedirects(response, login_url)
        assert client.session[ITOU_SESSION_LOGIN_EMAIL_KEY] == user.email
        assert not invitation.accepted_at

        next_url = invitation.acceptance_url_for_existing_user
        params = {
            "previous_url": login_url,
            "user_email": user.email,
            "next_url": next_url,
        }
        url = escape(f"{pro_connect.authorize_url}?{urlencode(params)}")
        assertContains(response, url + '"')

        response = pro_connect.mock_oauth_dance(
            client,
            user_email=user.email,
            channel="invitation",
            previous_url=login_url,
            next_url=next_url,
        )
        response = client.get(response.url, follow=True)
        assertRedirects(response, reverse("dashboard:index"))

        assert response.context["user"].is_authenticated
        self.assert_invitation_is_accepted(response, user, invitation, mailoutbox)

    def test_new_user__ProConnect_signup__wrong_email(self, client, pro_connect):
        invitation = self.invitation_factory()
        response = client.get(invitation.acceptance_link, follow=True)
        pro_connect.assertContainsButton(response)

        # We don't put the full path with the FQDN in the parameters
        previous_url = invitation.acceptance_link.split(settings.ITOU_FQDN)[1]
        next_url = invitation.acceptance_url_for_existing_user
        params = {
            "user_email": invitation.email,
            "channel": "invitation",
            "previous_url": previous_url,
            "next_url": next_url,
        }
        url = escape(f"{pro_connect.authorize_url}?{urlencode(params)}")
        assertContains(response, url + '"')

        url = reverse("dashboard:index")
        response = pro_connect.mock_oauth_dance(
            client,
            # the login hint is different from the email used to create the SSO account
            user_email=invitation.email,
            channel="invitation",
            previous_url=previous_url,
            next_url=next_url,
            expected_failure=True,
        )
        # After logout, the SSO redirects to previous_url (see redirect_url param in expected_redirect_url)
        response = client.get(previous_url, follow=True)
        # Signup should have failed : as the email used in ProConnect isn't the one from the invitation
        assertMessages(
            response,
            [
                messages.Message(
                    messages.ERROR,
                    "L’adresse e-mail que vous avez utilisée pour vous connecter avec "
                    f"{pro_connect.identity_provider.label} (michel@lestontons.fr) ne correspond pas à "
                    f"l’adresse e-mail de l’invitation ({invitation.email}).",
                )
            ],
        )
        assert response.wsgi_request.get_full_path() == previous_url
        assert not User.objects.filter(email=invitation.email).exists()


class TestAcceptInstitutionInvitation(InstitutionMixin, BaseTestAcceptInvitation):
    pass


class TestAcceptPrescriberInvitation(PrescriberMixin, BaseTestAcceptInvitation):
    pass


class TestAcceptCompanyInvitation(CompanyMixin, BaseTestAcceptInvitation):
    def test_existing_user__already_belongs_to_another_inactive_company(self, client, mailoutbox):
        """
        An inactive SIAE user (i.e. attached to a single inactive SIAE)
        can only be ressucitated by being invited to a new SIAE.
        We test here that this is indeed possible.
        """
        user = CompanyMembershipFactory(company__convention__is_active=False).user
        invitation = EmployerInvitationFactory(email=user.email)
        client.force_login(user)
        response = client.get(invitation.acceptance_link, follow=True)
        assertRedirects(response, reverse("welcoming_tour:index"))
        self.assert_invitation_is_accepted(response, user, invitation, mailoutbox)
        assert user.company_set.count() == 2

    def test_inactive_siae(self, client):
        company = CompanyFactory(convention__is_active=False, with_membership=True, subject_to_iae_rules=True)
        invitation = EmployerInvitationFactory(company=company)
        user = ProfessionalFactory(email=invitation.email)
        client.force_login(user)
        join_url = reverse(
            "invitations_views:join", kwargs={"invitation_type": KIND_EMPLOYER, "invitation_id": invitation.id}
        )
        response = client.get(join_url, follow=True)
        assertContains(response, escape("Ce lien n'est plus valide."))


def test_job_seeker_no_access(client, subtests):
    client.force_login(JobSeekerFactory())
    organization = PrescriberOrganizationFactory()

    for view_name in [
        "invitations_views:invite_labor_inspector",
        "invitations_views:invite_prescriber_with_org",
        "invitations_views:invite_employer",
    ]:
        for query in [None, {"organization": organization.uid}]:
            with subtests.test(view_name, query=query):
                response = client.get(reverse(view_name, query=query))
                assert response.status_code == 403
