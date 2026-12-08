import random
from datetime import timedelta

import pytest
from django.conf import settings
from django.contrib import messages
from django.contrib.admin import helpers
from django.contrib.auth import get_user
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from pytest_django.asserts import (
    assertContains,
    assertMessages,
    assertNotContains,
    assertQuerySetEqual,
    assertRedirects,
)

from itou.invitations.models import PrescriberWithOrgInvitation
from itou.prescribers.enums import (
    PrescriberAuthorizationLogSource,
    PrescriberAuthorizationStatus,
    PrescriberOrganizationCategory,
    PrescriberOrganizationKind,
    categories_for_kind,
    kinds_for_category,
)
from itou.prescribers.models import PrescriberAuthorizationLog, PrescriberMembership, PrescriberOrganization
from itou.users.models import User
from itou.utils.models import PkSupportRemark
from tests.common_apps.organizations.tests import assert_set_admin_role_creation, assert_set_admin_role_removal
from tests.companies.factories import CompanyFactory
from tests.institutions.factories import InstitutionFactory
from tests.invitations.factories import PrescriberWithOrgInvitationFactory
from tests.job_applications.factories import JobApplicationFactory
from tests.prescribers.factories import (
    PrescriberAuthorizationLogFactory,
    PrescriberMembershipFactory,
    PrescriberOrganizationFactory,
    PrescriberOrganizationWith2MembershipFactory,
)
from tests.users.factories import (
    ItouStaffFactory,
    JobSeekerFactory,
    LaborInspectorFactory,
    PrescriberFactory,
    ProfessionalFactory,
)


class TestPrescriberOrganizationQuerySet:
    def test_authorized_for_member_email(self):
        prescriber = PrescriberFactory(membership__organization__authorized=True)
        authorized_organization = prescriber.prescriberorganization_set.get()
        # The prescriber left this organization, where a coworker remains an active member.
        left_organization = PrescriberOrganizationFactory(authorized=True, with_membership=True)
        PrescriberMembershipFactory(user=prescriber, organization=left_organization, is_active=False)
        PrescriberMembershipFactory(user=prescriber, organization__authorized=False)
        inactive_prescriber = PrescriberFactory(membership__organization__authorized=True, is_active=False)

        assertQuerySetEqual(
            PrescriberOrganization.objects.authorized_for_member_email(prescriber.email.upper()),
            [authorized_organization],
        )
        assertQuerySetEqual(PrescriberOrganization.objects.authorized_for_member_email(inactive_prescriber.email), [])


class TestPrescriberOrganizationManager:
    def test_create_organization(self, django_capture_on_commit_callbacks, mailoutbox):
        """
        Test `create_organization`.
        """
        with django_capture_on_commit_callbacks(execute=True):
            PrescriberOrganization.objects.create_organization(
                {
                    "siret": "11122233300000",
                    "name": "Ma petite entreprise",
                    "authorization_status": PrescriberAuthorizationStatus.NOT_REQUIRED,
                },
            )
        assert 1 == PrescriberOrganization.objects.count()
        assert len(mailoutbox) == 0

        with django_capture_on_commit_callbacks(execute=True):
            org = PrescriberOrganization.objects.create_organization(
                {
                    "siret": "11122233300001",
                    "name": "Ma seconde entreprise",
                    "authorization_status": PrescriberAuthorizationStatus.NOT_SET,
                },
            )
        assert 2 == PrescriberOrganization.objects.count()
        assert len(mailoutbox) == 1
        assert str(org.pk) in mailoutbox[0].body

    def test_switch_kind_from_other_with_not_required_authorization(self, admin_client):
        org = PrescriberOrganizationFactory(
            kind=PrescriberOrganizationKind.OTHER, authorization_status=PrescriberAuthorizationStatus.NOT_REQUIRED
        )
        change_url = reverse("admin:prescribers_prescriberorganization_change", args=[org.pk])
        response = admin_client.get(change_url)
        assert response.status_code == 200
        response = admin_client.post(
            change_url,
            data={
                "siret": org.siret,
                "kind": random.choice(tuple(set(PrescriberOrganizationKind) - {PrescriberOrganizationKind.OTHER})),
                "name": org.name,
                "phone": org.phone,
                "email": org.email,
                "website": org.website,
                "code_safir_pole_emploi": org.code_safir_pole_emploi or "",
                "description": org.description,
                "memberships-TOTAL_FORMS": "0",
                "memberships-INITIAL_FORMS": "0",
                "utils-pksupportremark-content_type-object_id-TOTAL_FORMS": "1",
                "utils-pksupportremark-content_type-object_id-INITIAL_FORMS": "0",
                "authorization_logs-TOTAL_FORMS": "0",
                "authorization_logs-INITIAL_FORMS": "0",
                "_continue": "Enregistrer+et+continuer+les+modifications",
            },
        )
        assertRedirects(response, change_url)
        assertMessages(
            response,
            [
                messages.Message(
                    messages.WARNING,
                    (
                        "L'habilitation a été invalidée suite au changement de type de l'organisation ; "
                        "veuillez à présent valider ou refuser l'habilitation."
                    ),
                ),
                messages.Message(
                    messages.SUCCESS,
                    (
                        f'L’objet organisation « <a href="{change_url}">{org.name}</a> » a été modifié avec succès. '
                        "Vous pouvez l’éditer à nouveau ci-dessous."
                    ),
                ),
            ],
        )
        org.refresh_from_db()
        assert org.authorization_status == PrescriberAuthorizationStatus.NOT_SET

    def test_switch_kind_to_other(self, admin_client):
        org = PrescriberOrganizationFactory(
            kind=random.choice(tuple(set(PrescriberOrganizationKind) - {PrescriberOrganizationKind.OTHER}))
        )
        change_url = reverse("admin:prescribers_prescriberorganization_change", args=[org.pk])
        response = admin_client.get(change_url)
        assert response.status_code == 200
        response = admin_client.post(
            change_url,
            data={
                "siret": org.siret,
                "kind": PrescriberOrganizationKind.OTHER,
                "name": org.name,
                "phone": org.phone,
                "email": org.email,
                "website": org.website,
                "code_safir_pole_emploi": org.code_safir_pole_emploi or "",
                "description": org.description,
                "memberships-TOTAL_FORMS": "0",
                "memberships-INITIAL_FORMS": "0",
                "utils-pksupportremark-content_type-object_id-TOTAL_FORMS": "1",
                "utils-pksupportremark-content_type-object_id-INITIAL_FORMS": "0",
                "authorization_logs-TOTAL_FORMS": "0",
                "authorization_logs-INITIAL_FORMS": "0",
                "_continue": "Enregistrer+et+continuer+les+modifications",
            },
        )
        assertRedirects(response, change_url)
        assertMessages(
            response,
            [
                messages.Message(
                    messages.WARNING,
                    "L'habilitation n'est plus nécessaire pour ce type d'organisation.",
                ),
                messages.Message(
                    messages.SUCCESS,
                    (
                        f'L’objet organisation « <a href="{change_url}">{org.name}</a> » a été modifié avec succès. '
                        "Vous pouvez l’éditer à nouveau ci-dessous."
                    ),
                ),
            ],
        )
        org.refresh_from_db()
        assert org.authorization_status == PrescriberAuthorizationStatus.NOT_REQUIRED


class TestPrescriberOrganizationModel:
    def test_accept_survey_url(self):
        org = PrescriberOrganizationFactory(kind=PrescriberOrganizationKind.FT, department="57")
        url = org.accept_survey_url
        assert url.startswith(f"{settings.TALLY_URL}/r/")
        assert f"idorganisation={org.pk}" in url
        assert "region=Grand+Est" in url
        assert "departement=57" in url

        # Ensure that the URL does not break when there is no department.
        org = PrescriberOrganizationFactory(kind=PrescriberOrganizationKind.CAP_EMPLOI, department="")
        url = org.accept_survey_url
        assert url.startswith(f"{settings.TALLY_URL}/r/")
        assert f"idorganisation={org.pk}" in url
        assert "region=" in url
        assert "departement=" in url

    def test_clean_siret(self):
        """
        Test that a SIRET number is required only for non-PE organizations.
        """
        org = PrescriberOrganizationFactory.build(siret="", kind=PrescriberOrganizationKind.FT)
        org.clean_siret()
        with pytest.raises(ValidationError):
            org = PrescriberOrganizationFactory.build(siret="", kind=PrescriberOrganizationKind.CAP_EMPLOI)
            org.clean_siret()

    def test_clean_code_safir_pole_emploi(self):
        """
        Test that a code SAFIR can only be set for PE agencies.
        """
        org = PrescriberOrganizationFactory.build(code_safir_pole_emploi="12345", kind=PrescriberOrganizationKind.FT)
        org.clean_code_safir_pole_emploi()
        with pytest.raises(ValidationError):
            org = PrescriberOrganizationFactory.build(
                code_safir_pole_emploi="12345", kind=PrescriberOrganizationKind.CAP_EMPLOI
            )
            org.clean_code_safir_pole_emploi()

    def test_requires_authorization_proof(self):
        org = PrescriberOrganizationFactory(
            kind=PrescriberOrganizationKind.OTHER,
            authorization_status=PrescriberAuthorizationStatus.NOT_SET,
        )
        assert org.has_pending_authorization()
        assert org.requires_authorization_proof()

        org = PrescriberOrganizationFactory(
            kind=PrescriberOrganizationKind.CAP_EMPLOI,
            authorization_status=PrescriberAuthorizationStatus.NOT_SET,
        )
        assert org.has_pending_authorization()
        assert not org.requires_authorization_proof()

    def test_active_admin_members(self):
        """
        Test that if a user is admin of org_1 and regular user
        of org2 he is not considered as admin of org_2.
        """
        org_1 = PrescriberOrganizationFactory(with_membership=True)
        org_1_admin_user = org_1.members.first()
        org_2 = PrescriberOrganizationFactory(with_membership=True)
        org_2.members.add(org_1_admin_user)

        assert org_1_admin_user in org_1.active_admin_members
        assert org_1_admin_user not in org_2.active_admin_members

    def test_active_members(self):
        org = PrescriberOrganizationWith2MembershipFactory(membership2__is_active=False)
        active_user_with_active_membership = org.members.first()
        active_user_with_inactive_membership = org.members.last()
        inactive_user_with_active_membership = PrescriberMembershipFactory(organization=org, user__is_active=False)

        assert active_user_with_active_membership in org.active_members
        assert active_user_with_inactive_membership not in org.active_members
        assert inactive_user_with_active_membership not in org.active_members

        # Deactivate a membership
        active_user_with_active_membership.is_active = False
        active_user_with_active_membership.save()

        assert active_user_with_active_membership not in org.active_members

    def test_add_or_activate_membership(self, caplog):
        org = PrescriberOrganizationFactory()
        assert 0 == org.members.count()
        admin_user = ProfessionalFactory()
        org.add_or_activate_membership(admin_user)
        membership = org.memberships.get()
        assert membership.is_admin is True
        assert membership.is_active is True
        assert (
            f"Expired 0 invitations to prescribers.PrescriberOrganization {org.pk} for user_id={admin_user.pk}."
        ) in caplog.messages
        assert (
            f"Creating prescribers.PrescriberMembership of organization_id={org.pk} "
            f"for user_id={admin_user.pk} is_admin=True."
        ) in caplog.messages

        other_user = ProfessionalFactory()
        invit1, invit2 = PrescriberWithOrgInvitationFactory.create_batch(
            2, email=other_user.email, organization=org, sender=admin_user
        )
        invit_expired = PrescriberWithOrgInvitationFactory(
            email=other_user.email,
            organization=org,
            sender=admin_user,
            sent_at=timezone.now() - timedelta(days=365),
        )
        invit_other = PrescriberWithOrgInvitationFactory(email=other_user.email)
        org.add_or_activate_membership(other_user)
        assert 2 == org.memberships.count()
        membership = org.memberships.get(user=other_user)
        assert membership.is_admin is False
        assert membership.is_active is True
        assert (
            f"Expired 2 invitations to prescribers.PrescriberOrganization {org.pk} for user_id={other_user.pk}."
        ) in caplog.messages
        assert (
            f"Creating prescribers.PrescriberMembership of organization_id={org.pk} "
            f"for user_id={other_user.pk} is_admin=False."
        ) in caplog.messages
        assertQuerySetEqual(
            PrescriberWithOrgInvitation.objects.all(),
            [
                (invit1.pk, org.pk, admin_user.pk, other_user.email, 0),
                (invit2.pk, org.pk, admin_user.pk, other_user.email, 0),
                (invit_expired.pk, org.pk, admin_user.pk, other_user.email, 14),
                (invit_other.pk, invit_other.organization_id, invit_other.sender_id, other_user.email, 14),
            ],
            transform=lambda x: (
                x.pk,
                x.organization_id,
                x.sender_id,
                x.email,
                x.validity_days,
            ),
            ordered=False,
        )

        org.memberships.filter(user=other_user).update(is_active=False, is_admin=True)
        invit = PrescriberWithOrgInvitationFactory(email=other_user.email, organization=org, sender=admin_user)
        before_joining_again = timezone.now()
        org.add_or_activate_membership(other_user)
        membership = org.memberships.get(user=other_user)
        assert membership.is_active is True
        assert membership.is_admin is False
        assert membership.joined_at > before_joining_again
        assert (
            f"Expired 1 invitations to prescribers.PrescriberOrganization {org.pk} for user_id={other_user.pk}."
        ) in caplog.messages
        assert (
            f"Reactivating prescribers.PrescriberMembership of organization_id={org.pk} "
            f"for user_id={other_user.pk} is_admin=False."
        ) in caplog.messages
        invit.refresh_from_db()
        assert invit.has_expired is True

        non_professional = JobSeekerFactory()
        with pytest.raises(ValidationError):
            org.add_or_activate_membership(non_professional)

    def test_unique_siret_per_kind(self):
        # Duplicate SIRET numbers are authorized for organizations with `OTHER` kind
        org = PrescriberOrganizationFactory(kind=PrescriberOrganizationKind.OTHER)
        PrescriberOrganizationFactory(siret=org.siret, kind=PrescriberOrganizationKind.OTHER)

        # Same kind, but one organization doesn't have a SIRET
        org = PrescriberOrganizationFactory(kind=PrescriberOrganizationKind.ML)
        PrescriberOrganizationFactory(siret=None, kind=PrescriberOrganizationKind.ML)

        # Same SIRET, but different kind
        PrescriberOrganizationFactory(siret=org.siret, kind=PrescriberOrganizationKind.EPIDE)

        # Same SIRET and same kind (other than `OTHER`)
        with pytest.raises(IntegrityError, match="unique_siret_per_kind"):
            PrescriberOrganizationFactory(siret=org.siret, kind=org.kind)


class TestPrescriberOrganizationAuthorization:
    VALIDATED_SUBJECT = "L'habilitation de votre organisation est vérifiée !"
    REFUSED_SUBJECT = "L'habilitation de votre organisation n'a pas pu être validée."

    @pytest.mark.parametrize(
        "source,user_factory,log_org_field",
        [
            (PrescriberAuthorizationLogSource.ADMIN, ItouStaffFactory, None),
            (
                PrescriberAuthorizationLogSource.PROFESSIONAL,
                PrescriberFactory,
                "user_prescriber_organization",
            ),
            (
                PrescriberAuthorizationLogSource.PROFESSIONAL,
                LaborInspectorFactory,
                "user_institution",
            ),
        ],
        ids=["itou_staff", "prescriber", "institutional"],
    )
    @pytest.mark.parametrize("method", ["accept_authorization", "refuse_authorization"])
    def test_log(self, method, source, user_factory, log_org_field):
        org = PrescriberOrganizationFactory(
            kind=PrescriberOrganizationKind.PLIE,
            authorization_status=PrescriberAuthorizationStatus.NOT_SET,
        )
        user = user_factory()
        user_org = None
        if user_factory == PrescriberFactory:
            user_org = user.prescriberorganization_set.last()
        elif user_factory == LaborInspectorFactory:
            user_org = user.institution_set.last()

        getattr(org, method)(user, source=source, user_organization=user_org)

        log = PrescriberAuthorizationLog.objects.get()
        assert log.organization == org
        assert log.user == user
        assert log.source == source
        # The log keeps the kind the authorization was asked for, even if a refusal changes the org kind
        assert log.authorization_kind == PrescriberOrganizationKind.PLIE
        assert log.new_status == (
            PrescriberAuthorizationStatus.VALIDATED
            if method == "accept_authorization"
            else PrescriberAuthorizationStatus.REFUSED
        )
        log.user_prescriber_organization = user_org if log_org_field == "user_prescriber_organization" else None
        log.user_institution = user_org if log_org_field == "user_institution" else None

    @pytest.mark.parametrize("method", ["accept_authorization", "refuse_authorization"])
    def test_bad_user_organization(self, method, django_capture_on_commit_callbacks, mailoutbox):
        org = PrescriberOrganizationFactory(
            kind=PrescriberOrganizationKind.PLIE,
            authorization_status=PrescriberAuthorizationStatus.NOT_SET,
        )
        with (
            django_capture_on_commit_callbacks(execute=True),
            pytest.raises(ValueError, match="Bad user_organization value"),
        ):
            getattr(org, method)(
                PrescriberFactory(),
                source=PrescriberAuthorizationLogSource.PROFESSIONAL,
                user_organization=CompanyFactory(),
            )
        org.refresh_from_db()
        assert org.authorization_status == PrescriberAuthorizationStatus.NOT_SET
        assert org.kind == PrescriberOrganizationKind.PLIE
        assert not PrescriberAuthorizationLog.objects.exists()
        assert mailoutbox == []

    def test_accept_authorization(self, django_capture_on_commit_callbacks, mailoutbox):
        org = PrescriberOrganizationFactory(with_pending_authorization=True, with_membership=True)
        with django_capture_on_commit_callbacks(execute=True):
            org.accept_authorization(ItouStaffFactory(), source=PrescriberAuthorizationLogSource.ADMIN)

        org.refresh_from_db()
        assert org.authorization_status == PrescriberAuthorizationStatus.VALIDATED
        assert org.is_authorized
        [email] = mailoutbox
        assert email.subject == f"[TEST] {self.VALIDATED_SUBJECT}"
        assert email.to == [org.active_members.get().email]

    @pytest.mark.parametrize(
        "kind,expected_is_brsa",
        [(PrescriberOrganizationKind.ODC, True), (PrescriberOrganizationKind.PLIE, False)],
    )
    def test_accept_authorization_is_brsa(self, kind, expected_is_brsa):
        org = PrescriberOrganizationFactory(kind=kind)
        assert org.is_brsa is False

        org.accept_authorization(ItouStaffFactory(), source=PrescriberAuthorizationLogSource.ADMIN)

        org.refresh_from_db()
        assert org.authorization_status == PrescriberAuthorizationStatus.VALIDATED
        assert org.is_authorized
        assert org.is_brsa is expected_is_brsa

    @pytest.mark.parametrize(
        "status", [PrescriberAuthorizationStatus.NOT_SET, PrescriberAuthorizationStatus.VALIDATED]
    )
    def test_refuse_authorization(self, status, django_capture_on_commit_callbacks, mailoutbox):
        org = PrescriberOrganizationFactory(authorized=True, authorization_status=status, with_membership=True)
        with django_capture_on_commit_callbacks(execute=True):
            org.refuse_authorization(ItouStaffFactory(), source=PrescriberAuthorizationLogSource.ADMIN)

        org.refresh_from_db()
        assert org.authorization_status == PrescriberAuthorizationStatus.REFUSED
        assert not org.is_authorized
        assert org.kind == PrescriberOrganizationKind.OTHER
        [email] = mailoutbox
        assert email.subject == f"[TEST] {self.REFUSED_SUBJECT}"
        assert email.to == [org.active_members.get().email]

    @pytest.mark.parametrize(
        "kind,status",
        [
            (PrescriberOrganizationKind.PLIE, PrescriberAuthorizationStatus.NOT_SET),
            (PrescriberOrganizationKind.ODC, PrescriberAuthorizationStatus.NOT_SET),
            # A validated ODC has is_brsa=True, which must be reset
            (PrescriberOrganizationKind.ODC, PrescriberAuthorizationStatus.VALIDATED),
        ],
        ids=["PLIE_pending", "ODC_pending", "ODC_validated"],
    )
    def test_refuse_authorization_is_brsa(self, kind, status):
        org = PrescriberOrganizationFactory(kind=kind, authorization_status=status)

        org.refuse_authorization(ItouStaffFactory(), source=PrescriberAuthorizationLogSource.ADMIN)

        org.refresh_from_db()
        assert org.authorization_status == PrescriberAuthorizationStatus.REFUSED
        assert not org.is_authorized
        assert org.kind == PrescriberOrganizationKind.OTHER
        assert org.is_brsa is False


class TestPrescriberOrganizationAdmin:
    ACCEPT_BUTTON_LABEL = "Valider l'habilitation"
    REFUSE_BUTTON_LABEL = "Refuser l'habilitation"
    ACCEPT_AFTER_REFUSAL_BUTTON_LABEL = "Annuler le refus et valider l'habilitation"
    FORMSETS_PAYLOAD = {
        "memberships-TOTAL_FORMS": 0,
        "memberships-INITIAL_FORMS": 0,
        "utils-pksupportremark-content_type-object_id-TOTAL_FORMS": 1,
        "utils-pksupportremark-content_type-object_id-INITIAL_FORMS": 0,
        "authorization_logs-TOTAL_FORMS": 0,
        "authorization_logs-INITIAL_FORMS": 0,
    }

    def _get_post_data(self, prescriber_organization):
        return {
            "id": prescriber_organization.pk,
            "post_code": prescriber_organization.post_code,
            "department": prescriber_organization.department,
            "kind": prescriber_organization.kind,
            "name": prescriber_organization.name,
            "siret": prescriber_organization.siret,
            "is_brsa": prescriber_organization.is_brsa,
            **self.FORMSETS_PAYLOAD,
        }

    @pytest.fixture(autouse=True)
    def setup_method(self):
        # super user
        self.superuser = ItouStaffFactory(is_superuser=True)

        # staff user with permissions
        self.user = ItouStaffFactory()
        content_type = ContentType.objects.get_for_model(PrescriberOrganization)
        permission = Permission.objects.get(content_type=content_type, codename="change_prescriberorganization")
        self.user.user_permissions.add(permission)

    def test_refuse_prescriber_habilitation_by_superuser(self, client):
        client.force_login(self.superuser)

        prescriber_organization = PrescriberOrganizationFactory(
            authorized=True,
            siret="83987278500010",
            department="14",
            post_code="14000",
        )

        url = reverse("admin:prescribers_prescriberorganization_change", args=[prescriber_organization.pk])
        response = client.get(url)
        assertContains(response, self.REFUSE_BUTTON_LABEL)

        post_data = self._get_post_data(prescriber_organization)
        post_data["_authorization_action_refuse"] = "Refuser+l'habilitation"

        response = client.post(url, data=post_data)
        assert response.status_code == 302

        updated_prescriber_organization = PrescriberOrganization.objects.get(pk=prescriber_organization.pk)
        assert not updated_prescriber_organization.is_authorized
        assert updated_prescriber_organization.kind == PrescriberOrganizationKind.OTHER
        assert updated_prescriber_organization.authorization_status == PrescriberAuthorizationStatus.REFUSED
        log = PrescriberAuthorizationLog.objects.get()
        assert log.user == self.superuser
        assert log.organization == prescriber_organization
        assert log.user_prescriber_organization is None
        assert log.user_institution is None
        assert log.authorization_kind == prescriber_organization.kind
        assert log.new_status == PrescriberAuthorizationStatus.REFUSED

    def test_refuse_prescriber_habilitation_pending_status(self, client):
        client.force_login(self.user)

        prescriber_organization = PrescriberOrganizationFactory(
            with_pending_authorization=True,
            siret="83987278500010",
            department="14",
            post_code="14000",
        )

        url = reverse("admin:prescribers_prescriberorganization_change", args=[prescriber_organization.pk])
        response = client.get(url)
        assertContains(response, self.REFUSE_BUTTON_LABEL)

        post_data = self._get_post_data(prescriber_organization)
        post_data["_authorization_action_refuse"] = "Refuser+l'habilitation"

        response = client.post(url, data=post_data)
        assert response.status_code == 302

        updated_prescriber_organization = PrescriberOrganization.objects.get(pk=prescriber_organization.pk)
        assert not updated_prescriber_organization.is_authorized
        assert updated_prescriber_organization.kind == PrescriberOrganizationKind.OTHER
        assert updated_prescriber_organization.authorization_status == PrescriberAuthorizationStatus.REFUSED
        log = PrescriberAuthorizationLog.objects.get()
        assert log.user == self.user
        assert log.organization == prescriber_organization
        assert log.user_prescriber_organization is None
        assert log.user_institution is None
        assert log.authorization_kind == prescriber_organization.kind
        assert log.new_status == PrescriberAuthorizationStatus.REFUSED

    def test_refuse_prescriber_habilitation_not_pending_status(self, client):
        client.force_login(self.user)

        prescriber_organization = PrescriberOrganizationFactory(
            authorized=True,
            siret="83987278500010",
            department="14",
            post_code="14000",
        )

        url = reverse("admin:prescribers_prescriberorganization_change", args=[prescriber_organization.pk])
        response = client.get(url)
        assertNotContains(response, self.REFUSE_BUTTON_LABEL)

        post_data = self._get_post_data(prescriber_organization)
        post_data["_authorization_action_refuse"] = "Refuser+l'habilitation"

        response = client.post(url, data=post_data)
        assert response.status_code == 403

        updated_prescriber_organization = PrescriberOrganization.objects.get(pk=prescriber_organization.pk)
        assert updated_prescriber_organization.is_authorized == prescriber_organization.is_authorized
        assert updated_prescriber_organization.kind == prescriber_organization.kind
        assert updated_prescriber_organization.authorization_status == prescriber_organization.authorization_status
        assert not PrescriberAuthorizationLog.objects.exists()

    def test_accept_prescriber_habilitation_by_superuser(self, client):
        client.force_login(self.superuser)

        prescriber_organization = PrescriberOrganizationFactory(
            authorized=True,
            siret="83987278500010",
            department="14",
            post_code="14000",
        )

        url = reverse("admin:prescribers_prescriberorganization_change", args=[prescriber_organization.pk])
        response = client.get(url)
        assertContains(response, self.ACCEPT_BUTTON_LABEL)

        post_data = self._get_post_data(prescriber_organization)
        post_data["_authorization_action_validate"] = "Valider+l'habilitation"

        response = client.post(url, data=post_data)
        assert response.status_code == 302

        updated_prescriber_organization = PrescriberOrganization.objects.get(pk=prescriber_organization.pk)
        assert updated_prescriber_organization.is_authorized
        assert updated_prescriber_organization.kind == prescriber_organization.kind
        assert updated_prescriber_organization.authorization_status == PrescriberAuthorizationStatus.VALIDATED
        log = PrescriberAuthorizationLog.objects.get()
        assert log.user == self.superuser
        assert log.organization == prescriber_organization
        assert log.user_prescriber_organization is None
        assert log.user_institution is None
        assert log.authorization_kind == prescriber_organization.kind
        assert log.new_status == PrescriberAuthorizationStatus.VALIDATED

    def test_accept_prescriber_habilitation_pending_status(self, client):
        client.force_login(self.user)

        prescriber_organization = PrescriberOrganizationFactory(
            authorized=True,
            siret="83987278500010",
            department="14",
            post_code="14000",
            authorization_status=PrescriberAuthorizationStatus.NOT_SET,
        )

        url = reverse("admin:prescribers_prescriberorganization_change", args=[prescriber_organization.pk])
        response = client.get(url)
        assertContains(response, self.ACCEPT_BUTTON_LABEL)

        post_data = self._get_post_data(prescriber_organization)
        post_data["_authorization_action_validate"] = "Valider+l'habilitation"

        response = client.post(url, data=post_data)
        assert response.status_code == 302

        updated_prescriber_organization = PrescriberOrganization.objects.get(pk=prescriber_organization.pk)
        assert updated_prescriber_organization.is_authorized
        assert updated_prescriber_organization.kind == prescriber_organization.kind
        assert updated_prescriber_organization.authorization_status == PrescriberAuthorizationStatus.VALIDATED
        log = PrescriberAuthorizationLog.objects.get()
        assert log.user == self.user
        assert log.organization == prescriber_organization
        assert log.user_prescriber_organization is None
        assert log.user_institution is None
        assert log.authorization_kind == prescriber_organization.kind
        assert log.new_status == PrescriberAuthorizationStatus.VALIDATED

    def test_accept_prescriber_habilitation_refused_status(self, client):
        client.force_login(self.user)

        prescriber_organization = PrescriberOrganizationFactory(
            authorized=True,
            siret="83987278500010",
            department="14",
            post_code="14000",
            authorization_status=PrescriberAuthorizationStatus.REFUSED,
        )

        url = reverse("admin:prescribers_prescriberorganization_change", args=[prescriber_organization.pk])
        response = client.get(url)
        assertContains(response, self.ACCEPT_AFTER_REFUSAL_BUTTON_LABEL)

        post_data = self._get_post_data(prescriber_organization)
        post_data["_authorization_action_validate"] = "Valider+l'habilitation"

        response = client.post(url, data=post_data)
        assert response.status_code == 302

        updated_prescriber_organization = PrescriberOrganization.objects.get(pk=prescriber_organization.pk)
        assert updated_prescriber_organization.is_authorized
        assert updated_prescriber_organization.kind == prescriber_organization.kind
        assert updated_prescriber_organization.authorization_status == PrescriberAuthorizationStatus.VALIDATED
        log = PrescriberAuthorizationLog.objects.get()
        assert log.user == self.user
        assert log.organization == prescriber_organization
        assert log.user_prescriber_organization is None
        assert log.user_institution is None
        assert log.authorization_kind == prescriber_organization.kind
        assert log.new_status == PrescriberAuthorizationStatus.VALIDATED

    def test_accept_prescriber_habilitation_other_status(self, client):
        client.force_login(self.user)

        prescriber_organization = PrescriberOrganizationFactory(
            authorized=True,
            siret="83987278500010",
            department="14",
            post_code="14000",
        )

        url = reverse("admin:prescribers_prescriberorganization_change", args=[prescriber_organization.pk])
        response = client.get(url)
        assert response.status_code == 200

        post_data = self._get_post_data(prescriber_organization)
        post_data["_authorization_action_refuse"] = "Refuser+l'habilitation"

        response = client.post(url, data=post_data)
        assert response.status_code == 403

        updated_prescriber_organization = PrescriberOrganization.objects.get(pk=prescriber_organization.pk)
        assert updated_prescriber_organization.is_authorized == prescriber_organization.is_authorized
        assert updated_prescriber_organization.kind == prescriber_organization.kind
        assert updated_prescriber_organization.authorization_status == prescriber_organization.authorization_status
        assert not PrescriberAuthorizationLog.objects.exists()

    def test_prescriber_habilitation_readonly_user(self, client):
        ro_user = ItouStaffFactory()
        content_type = ContentType.objects.get_for_model(PrescriberOrganization)
        permission = Permission.objects.get(content_type=content_type, codename="view_prescriberorganization")
        ro_user.user_permissions.add(permission)
        client.force_login(ro_user)

        prescriber_organization = PrescriberOrganizationFactory(
            siret="83987278500010",
            department="14",
            post_code="14000",
            with_pending_authorization=True,
        )

        url = reverse("admin:prescribers_prescriberorganization_change", args=[prescriber_organization.pk])
        response = client.get(url)
        assertNotContains(response, self.ACCEPT_BUTTON_LABEL)
        assertNotContains(response, self.REFUSE_BUTTON_LABEL)
        assertNotContains(response, self.ACCEPT_AFTER_REFUSAL_BUTTON_LABEL)

        prescriber_organization.authorization_status = PrescriberAuthorizationStatus.REFUSED
        prescriber_organization.save()

        url = reverse("admin:prescribers_prescriberorganization_change", args=[prescriber_organization.pk])
        response = client.get(url)
        assertNotContains(response, self.ACCEPT_BUTTON_LABEL)
        assertNotContains(response, self.REFUSE_BUTTON_LABEL)
        assertNotContains(response, self.ACCEPT_AFTER_REFUSAL_BUTTON_LABEL)

    def test_accept_prescriber_habilitation_odc_to_is_brsa(self, client):
        client.force_login(self.user)

        prescriber_organization = PrescriberOrganizationFactory(
            siret="83987278500010",
            department="14",
            post_code="14000",
            authorization_status=PrescriberAuthorizationStatus.NOT_SET,
            kind=PrescriberOrganizationKind.ODC,
            is_brsa=False,
        )

        url = reverse("admin:prescribers_prescriberorganization_change", args=[prescriber_organization.pk])
        response = client.get(url)
        assertContains(response, self.ACCEPT_BUTTON_LABEL)

        assert not prescriber_organization.is_brsa

        post_data = self._get_post_data(prescriber_organization)
        post_data["_authorization_action_validate"] = "Valider+l'habilitation"

        response = client.post(url, data=post_data)
        assert response.status_code == 302

        updated_prescriber_organization = PrescriberOrganization.objects.get(pk=prescriber_organization.pk)
        assert updated_prescriber_organization.is_authorized
        assert updated_prescriber_organization.kind == prescriber_organization.kind
        assert updated_prescriber_organization.authorization_status == PrescriberAuthorizationStatus.VALIDATED
        log = PrescriberAuthorizationLog.objects.get()
        assert log.user == self.user
        assert log.organization == prescriber_organization
        assert log.user_prescriber_organization is None
        assert log.user_institution is None
        assert log.authorization_kind == prescriber_organization.kind
        assert log.new_status == PrescriberAuthorizationStatus.VALIDATED
        assert updated_prescriber_organization.is_brsa

    def test_prevent_prescriber_habilitation_organization_type_other(self, client):
        client.force_login(self.user)

        prescriber_organization = PrescriberOrganizationFactory(
            siret="83987278500010",
            department="14",
            post_code="14000",
            authorization_status=PrescriberAuthorizationStatus.NOT_SET,
            kind=PrescriberOrganizationKind.OTHER,
        )

        url = reverse("admin:prescribers_prescriberorganization_change", args=[prescriber_organization.pk])
        response = client.get(url)
        assertContains(response, self.ACCEPT_BUTTON_LABEL)

        post_data = self._get_post_data(prescriber_organization)
        post_data["_authorization_action_validate"] = "Valider+l'habilitation"

        # cannot validate an organization typed "Other"
        response = client.post(url, data=post_data)
        assert response.status_code == 302
        assertMessages(
            response,
            [
                messages.Message(
                    messages.ERROR,
                    "Avant d’habiliter cette organisation, vous devez sélectionner un type différent de « Autre ».",
                )
            ],
        )

        updated_prescriber_organization = PrescriberOrganization.objects.get(pk=prescriber_organization.pk)
        assert updated_prescriber_organization.authorization_status == PrescriberAuthorizationStatus.NOT_SET
        assert not PrescriberAuthorizationLog.objects.exists()

        # can validate it with changed type
        post_data["kind"] = PrescriberOrganizationKind.FT
        response = client.post(url, data=post_data)

        assert response.status_code == 302
        updated_prescriber_organization = PrescriberOrganization.objects.get(pk=prescriber_organization.pk)
        assert updated_prescriber_organization.is_authorized
        assert updated_prescriber_organization.kind == PrescriberOrganizationKind.FT
        assert updated_prescriber_organization.authorization_status == PrescriberAuthorizationStatus.VALIDATED
        log = PrescriberAuthorizationLog.objects.get()
        assert log.user == self.user
        assert log.organization == prescriber_organization
        assert log.user_prescriber_organization is None
        assert log.user_institution is None
        assert log.authorization_kind == PrescriberOrganizationKind.FT
        assert log.new_status == PrescriberAuthorizationStatus.VALIDATED

    def test_prevent_setting_prescriber_organization_to_other_once_accepted(self, client):
        client.force_login(self.user)

        prescriber_organization = PrescriberOrganizationFactory(
            authorized=True,
            siret="83987278500010",
            department="14",
            post_code="14000",
        )

        url = reverse("admin:prescribers_prescriberorganization_change", args=[prescriber_organization.pk])
        post_data = {
            "id": prescriber_organization.pk,
            "siret": prescriber_organization.siret,
            "post_code": prescriber_organization.post_code,
            "department": prescriber_organization.department,
            "kind": PrescriberOrganizationKind.OTHER,
            "name": prescriber_organization.name,
            **self.FORMSETS_PAYLOAD,
        }

        response = client.post(url, data=post_data)
        assert response.status_code == 200
        expected_msg = "Cette organisation a été habilitée. Vous devez sélectionner un type différent de « Autre »."
        assert len(response.context["errors"]) == 1
        assert response.context["errors"][0] == [expected_msg]

    def test_duplicate_siret_filter(self, client):
        client.force_login(self.user)

        # Organizations with `OTHER` kind and duplicated SIRET
        organization = PrescriberOrganizationFactory(siret="10000000000000", kind=PrescriberOrganizationKind.OTHER)
        organization_2 = PrescriberOrganizationFactory(siret="10000000000000", kind=organization.kind)
        organization_3 = PrescriberOrganizationFactory(siret="11000000000000", kind=PrescriberOrganizationKind.OTHER)
        organization_4 = PrescriberOrganizationFactory(siret="11000000000000", kind=PrescriberOrganizationKind.OTHER)

        # Organization with kind different from `OTHER`
        organization_5 = PrescriberOrganizationFactory(kind=PrescriberOrganizationKind.ML)

        # Organization with kind different from `OTHER` and duplicated SIRET
        organization_6 = PrescriberOrganizationFactory(siret="10000000000000", kind=PrescriberOrganizationKind.ML)
        organization_7 = PrescriberOrganizationFactory(siret="11000000000000", kind=PrescriberOrganizationKind.ML)

        response = client.get(reverse("admin:prescribers_prescriberorganization_changelist"))
        assertQuerySetEqual(
            response.context["cl"].result_list,
            [
                organization_7,
                organization_6,
                organization_5,
                organization_4,
                organization_3,
                organization_2,
                organization,
            ],
        )  # default ordering is by reverse pk

        response = client.get(
            reverse("admin:prescribers_prescriberorganization_changelist", query={"duplicate_organizations": "yes"})
        )
        assertQuerySetEqual(
            response.context["cl"].result_list,
            [
                organization_2,
                organization,
                organization_4,
                organization_3,
            ],
        )  # ordering is done by SIRET and reverse pk

    def test_transfer_button(self, client):
        organization = PrescriberOrganizationFactory()
        transfer_url = reverse("admin:transfer_prescriberorg_data", kwargs={"from_org_pk": organization.pk})

        # Basic staff users without write access don't see the button
        admin_user = ItouStaffFactory()
        perms = Permission.objects.filter(codename="view_prescriberorganization")
        admin_user.user_permissions.add(*perms)
        client.force_login(admin_user)
        response = client.get(
            reverse("admin:prescribers_prescriberorganization_change", kwargs={"object_id": organization.pk})
        )
        assertNotContains(response, transfer_url)

        # With change permission, the button appears
        perms = Permission.objects.filter(codename="change_prescriberorganization")
        admin_user.user_permissions.add(*perms)
        response = client.get(
            reverse("admin:prescribers_prescriberorganization_change", kwargs={"object_id": organization.pk})
        )
        assertContains(response, transfer_url)

    def test_transfer_without_change_permission(self, client):
        from_org = PrescriberOrganizationFactory()
        to_org = PrescriberOrganizationFactory()
        transfer_url_1 = reverse("admin:transfer_prescriberorg_data", kwargs={"from_org_pk": from_org.pk})
        transfer_url_2 = reverse(
            "admin:transfer_prescriberorg_data", kwargs={"from_org_pk": from_org.pk, "to_org_pk": to_org.pk}
        )

        admin_user = ItouStaffFactory()
        perms = Permission.objects.filter(codename="view_prescriberorganization")
        admin_user.user_permissions.add(*perms)
        client.force_login(admin_user)
        response = client.get(transfer_url_1)
        assert response.status_code == 403
        response = client.get(transfer_url_2)
        assert response.status_code == 403

    @freeze_time("2023-08-31 12:34:56")
    def test_transfer_data(self, admin_client, snapshot, caplog):
        job_application = JobApplicationFactory(sent_by_prescriber=True, with_approval=True)

        from_org = job_application.sender_prescriber_organization
        to_org = PrescriberOrganizationFactory()

        transfer_url_1 = reverse("admin:transfer_prescriberorg_data", kwargs={"from_org_pk": from_org.pk})
        transfer_url_2 = reverse(
            "admin:transfer_prescriberorg_data", kwargs={"from_org_pk": from_org.pk, "to_org_pk": to_org.pk}
        )
        response = admin_client.get(transfer_url_1)
        assertContains(response, "Choisissez l’organisation prescriptrice cible :", html=True)
        # Select same prescriber organization
        response = admin_client.post(transfer_url_1, data={"to_org": from_org.pk})
        assertContains(
            response, "L’organisation prescriptrice cible doit être différente de celle d’origine", html=True
        )
        # Select valid target
        response = admin_client.post(transfer_url_1, data={"to_org": to_org.pk})
        assertRedirects(response, transfer_url_2, fetch_redirect_response=False)

        response = admin_client.get(transfer_url_2)
        assertContains(response, "Choisissez les objets à transférer")
        assertContains(response, str(job_application))

        response = admin_client.post(transfer_url_2, data={"fields_to_transfer": ["job_applications_sent", "name"]})
        assertRedirects(
            response, reverse("admin:prescribers_prescriberorganization_change", kwargs={"object_id": from_org.pk})
        )

        job_application.refresh_from_db()
        assert job_application.sender_prescriber_organization == to_org
        assert PrescriberOrganization.objects.get(pk=to_org.pk).name == from_org.name
        assertMessages(
            response,
            [
                messages.Message(
                    messages.INFO,
                    "Transfert effectué avec succès de l’organisation prescriptrice "
                    f"{from_org} vers {to_org} (désormais {from_org}).",
                ),
            ],
        )
        prescriberorg_content_type = ContentType.objects.get_for_model(PrescriberOrganization)
        to_user_remark = PkSupportRemark.objects.filter(
            content_type=prescriberorg_content_type, object_id=to_org.pk
        ).first()
        from_user_remark = PkSupportRemark.objects.filter(
            content_type=prescriberorg_content_type, object_id=from_org.pk
        ).first()
        assert to_user_remark.remark == from_user_remark.remark
        remark = to_user_remark.remark
        assert "Transfert du 2023-08-31 12:34:56 effectué par" in remark
        assert "Candidatures envoyées" in remark
        assert (
            f"staff user={get_user(admin_client).pk} transferred prescriberorganization={from_org.pk} "
            f"to prescriberorganization={to_org.pk} with fields_to_transfer=['job_applications_sent', 'name'], "
            "disable_from_org=False" in caplog.messages
        )

    @freeze_time("2023-08-31 12:34:56")
    def test_transfer_data_is_searchable_and_disable_from_org(self, admin_client, snapshot):
        job_application = JobApplicationFactory(sent_by_prescriber=True, with_approval=True)

        from_org = job_application.sender_prescriber_organization
        assert from_org.is_searchable
        assert from_org.memberships.filter(is_active=True).count() == 1
        PrescriberWithOrgInvitationFactory(organization=from_org)

        to_org = PrescriberOrganizationFactory(is_searchable=False)

        transfer_url = reverse(
            "admin:transfer_prescriberorg_data", kwargs={"from_org_pk": from_org.pk, "to_org_pk": to_org.pk}
        )

        response = admin_client.get(transfer_url)
        assertContains(response, "Choisissez les objets à transférer")
        assertContains(response, str(job_application))

        response = admin_client.post(
            transfer_url,
            data={
                "fields_to_transfer": ["job_applications_sent", "invitations", "is_searchable"],
                "disable_from_org": True,
            },
        )
        assertRedirects(
            response, reverse("admin:prescribers_prescriberorganization_change", kwargs={"object_id": from_org.pk})
        )

        job_application.refresh_from_db()
        assert job_application.sender_prescriber_organization == to_org
        assertMessages(
            response,
            [
                messages.Message(
                    messages.INFO,
                    f"Transfert effectué avec succès de l’organisation prescriptrice {from_org} vers {to_org}.",
                ),
            ],
        )

        # Check that from_org has been properly disabled and that the memberships have been disabled
        from_org.refresh_from_db()
        assert not from_org.is_searchable
        assert from_org.memberships.filter(is_active=True).count() == 0

        # and to_org should now be searchable
        to_org.refresh_from_db()
        assert to_org.is_searchable

        # Check support remark
        prescriberorg_content_type = ContentType.objects.get_for_model(PrescriberOrganization)
        to_user_remark = PkSupportRemark.objects.filter(
            content_type=prescriberorg_content_type, object_id=to_org.pk
        ).first()
        from_user_remark = PkSupportRemark.objects.filter(
            content_type=prescriberorg_content_type, object_id=from_org.pk
        ).first()
        assert to_user_remark.remark == from_user_remark.remark
        remark = to_user_remark.remark
        assert "Transfert du 2023-08-31 12:34:56 effectué par" in remark
        assert "Candidatures envoyées" in remark
        assert (
            "Désactivation structure avec désactivation des membres:\n  "
            f"* prescribers.PrescriberOrganization[{from_org.pk}]" in remark
        )
        assert "Peut apparaître dans la recherche:\n  * is_searchable: False remplacé par True" in remark

    @pytest.mark.parametrize("field", {"is_admin", "is_active"})
    @pytest.mark.parametrize(
        "value_in_from_org,value_in_to_org,expected",
        [
            (None, False, False),
            (False, None, False),
            (None, True, True),
            (True, None, True),
            (False, False, False),
            (True, False, True),
            (False, True, True),
            (True, True, True),
        ],
    )
    def test_transfer_data_memberships(self, admin_client, field, value_in_from_org, value_in_to_org, expected):
        user = ProfessionalFactory()
        default_args = {"user": user, "is_active": False, "is_admin": False}
        from_org = PrescriberOrganizationFactory(with_membership=False)
        if value_in_from_org is not None:
            PrescriberMembership(organization=from_org, **{**default_args, field: value_in_from_org}).save()

        to_org = PrescriberOrganizationFactory(with_membership=False)
        if value_in_to_org is not None:
            PrescriberMembership(organization=to_org, **{**default_args, field: value_in_to_org}).save()

        transfer_url = reverse(
            "admin:transfer_prescriberorg_data", kwargs={"from_org_pk": from_org.pk, "to_org_pk": to_org.pk}
        )

        response = admin_client.get(transfer_url)
        assertContains(response, "Choisissez les objets à transférer")

        if value_in_from_org is not None:
            assertContains(response, str(PrescriberMembership.include_inactive.get(organization=from_org, user=user)))

            response = admin_client.post(
                transfer_url,
                data={"fields_to_transfer": ["memberships"], "disable_from_org": False},
            )
            assertRedirects(
                response, reverse("admin:prescribers_prescriberorganization_change", kwargs={"object_id": from_org.pk})
            )
            assertMessages(
                response,
                [
                    messages.Message(
                        messages.INFO,
                        f"Transfert effectué avec succès de l’organisation prescriptrice {from_org} vers {to_org}.",
                    ),
                ],
            )

        from_org.refresh_from_db()
        to_org.refresh_from_db()

        if value_in_to_org is None or value_in_from_org is None:
            # Real transfer, membership in from_org is moved
            assert PrescriberMembership.include_inactive.filter(organization=from_org).count() == 0
        else:
            assert PrescriberMembership.include_inactive.filter(organization=from_org).count() == 1
        membership = PrescriberMembership.include_inactive.get(organization=to_org)
        assert getattr(membership, field) is expected

    def test_check_inconsistency_check(self, admin_client):
        consistant_authorized_prescriber_org = PrescriberOrganizationFactory(
            authorized=True, with_authorization_log=True
        )
        consistant_unauthorized_prescriber_org = PrescriberOrganizationFactory(
            authorization_status=PrescriberAuthorizationStatus.REFUSED, with_authorization_log=True
        )
        consistant_pending_prescriber_org = PrescriberOrganizationFactory(with_pending_authorization=True)

        response = admin_client.post(
            reverse("admin:prescribers_prescriberorganization_changelist"),
            {
                "action": "check_inconsistencies",
                helpers.ACTION_CHECKBOX_NAME: [
                    consistant_authorized_prescriber_org.pk,
                    consistant_unauthorized_prescriber_org.pk,
                    consistant_pending_prescriber_org.pk,
                ],
            },
            follow=True,
        )
        assertContains(response, "Aucune incohérence trouvée")

        inconsistant_org = PrescriberOrganizationFactory(authorized=True)
        inconsistant_no_log_org = PrescriberOrganizationFactory(authorized=True)
        PrescriberAuthorizationLogFactory(
            organization=inconsistant_no_log_org,
            new_status=PrescriberAuthorizationStatus.REFUSED,
            authorization_kind=inconsistant_no_log_org.kind,
        )

        response = admin_client.post(
            reverse("admin:prescribers_prescriberorganization_changelist"),
            {
                "action": "check_inconsistencies",
                helpers.ACTION_CHECKBOX_NAME: [
                    consistant_authorized_prescriber_org.pk,
                    consistant_unauthorized_prescriber_org.pk,
                    consistant_pending_prescriber_org.pk,
                    inconsistant_org.pk,
                    inconsistant_no_log_org.pk,
                ],
            },
            follow=True,
        )
        assertMessages(
            response,
            [
                messages.Message(
                    messages.WARNING,
                    (
                        "2 objets incohérents: <ul>"
                        '<li class="warning">'
                        f'<a href="/admin/prescribers/prescriberorganization/{inconsistant_no_log_org.pk}/change/">'
                        f"organisation - {inconsistant_no_log_org.pk}"
                        "</a>: Status d&#x27;habilitation incorrect</li>"
                        '<li class="warning">'
                        f'<a href="/admin/prescribers/prescriberorganization/{inconsistant_org.pk}/change/">'
                        f"organisation - {inconsistant_org.pk}"
                        "</a>: Status d&#x27;habilitation incorrect</li>"
                        "</ul>"
                    ),
                )
            ],
        )


@pytest.mark.parametrize("organization_kind", PrescriberOrganizationKind)
def test_organization_kind_to_PE_typologie_prescripteur(organization_kind):
    # If you add a new value to PrescriberOrganizationKind:
    # can this kind be sent to PoleEmploi or should it be considered as "sensitive" ?
    # Cf PE_SENSITIVE_PRESCRIBER_KINDS variable
    EXPECTED_TYPOLOGIE = {
        PrescriberOrganizationKind.AFPA: "AFPA",
        PrescriberOrganizationKind.ASE: "Autre",
        PrescriberOrganizationKind.CAARUD: "Autre",
        PrescriberOrganizationKind.CADA: "CADA",
        PrescriberOrganizationKind.CAF: "CAF",
        PrescriberOrganizationKind.CAP_EMPLOI: "CAP_EMPLOI",
        PrescriberOrganizationKind.CAVA: "CAVA",
        PrescriberOrganizationKind.CCAS: "CCAS",
        PrescriberOrganizationKind.CHRS: "CHRS",
        PrescriberOrganizationKind.CHU: "CHU",
        PrescriberOrganizationKind.CIDFF: "Autre",
        PrescriberOrganizationKind.CPH: "CPH",
        PrescriberOrganizationKind.CSAPA: "Autre",
        PrescriberOrganizationKind.DEPT: "DEPT",
        PrescriberOrganizationKind.E2C: "E2C",
        PrescriberOrganizationKind.EPIDE: "EPIDE",
        PrescriberOrganizationKind.HUDA: "HUDA",
        PrescriberOrganizationKind.ML: "ML",
        PrescriberOrganizationKind.MSA: "MSA",
        PrescriberOrganizationKind.OACAS: "OACAS",
        PrescriberOrganizationKind.OCASF: "OCASF",
        PrescriberOrganizationKind.ODC: "ODC",
        PrescriberOrganizationKind.OIL: "OIL",
        PrescriberOrganizationKind.OHPD: "OHPD",
        PrescriberOrganizationKind.OTHER: "Autre",
        PrescriberOrganizationKind.FT: "PE",
        PrescriberOrganizationKind.PENSION: "Autre",
        PrescriberOrganizationKind.PIJ_BIJ: "PIJ_BIJ",
        PrescriberOrganizationKind.PJJ: "Autre",
        PrescriberOrganizationKind.PLIE: "PLIE",
        PrescriberOrganizationKind.PREVENTION: "Autre",
        PrescriberOrganizationKind.RS_FJT: "RS_FJT",
        PrescriberOrganizationKind.SPIP: "Autre",
    }
    assert organization_kind.to_PE_typologie_prescripteur() == EXPECTED_TYPOLOGIE[organization_kind]


def test_validated_odc_is_brsa_constraint():
    organization = PrescriberOrganizationFactory(
        kind=PrescriberOrganizationKind.ODC,
        authorized=True,
    )
    assert organization.is_brsa
    with pytest.raises(IntegrityError):
        PrescriberOrganization.objects.filter(pk=organization.pk).update(is_brsa=False)


def test_prevent_validated_authorization_if_other_constraint():
    organization = PrescriberOrganizationFactory(kind=PrescriberOrganizationKind.OTHER)
    with pytest.raises(IntegrityError):
        PrescriberOrganization.objects.filter(pk=organization.pk).update(
            authorization_status=PrescriberAuthorizationStatus.VALIDATED
        )


def test_siret_constraint():
    organization = PrescriberOrganizationFactory()
    assert organization.siret
    valid_siret = organization.siret

    # Check that None value is still authorized
    organization.siret = None
    organization.save()

    organization.siret = valid_siret[:-1]
    with pytest.raises(IntegrityError, match=r".*prescriber_organization_siret_regex.*"):
        organization.save()


def test_prevent_not_required_authorization_unless_other_constraint():
    organization = PrescriberOrganizationFactory(
        kind=PrescriberOrganizationKind.OTHER, authorization_status=PrescriberAuthorizationStatus.NOT_REQUIRED
    )
    with pytest.raises(IntegrityError, match=r".*prevent_not_required_authorization_unless_other.*"):
        PrescriberOrganization.objects.filter(pk=organization.pk).update(
            kind=random.choice(tuple(set(PrescriberOrganizationKind) - {PrescriberOrganizationKind.OTHER}))
        )


def test_remove_last_admin_status(admin_client, mailoutbox):
    organization = PrescriberOrganizationFactory(with_membership=True)
    membership = organization.memberships.first()
    assert membership.is_admin

    change_url = reverse("admin:prescribers_prescriberorganization_change", args=[organization.pk])
    response = admin_client.get(change_url)
    assert response.status_code == 200

    response = admin_client.post(
        change_url,
        data={
            "id": organization.id,
            "siret": organization.siret,
            "kind": organization.kind.value,
            "name": organization.name,
            "phone": organization.phone,
            "email": organization.email,
            "code_safir_poleAemploi": "",
            "description": organization.description,
            "address_line_1": organization.address_line_1,
            "address_line_2": organization.address_line_2,
            "post_code": organization.post_code,
            "city": organization.city,
            "department": organization.department,
            "coords": "",
            "memberships-TOTAL_FORMS": "1",
            "memberships-INITIAL_FORMS": "1",
            "memberships-MIN_NUM_FORMS": "0",
            "memberships-MAX_NUM_FORMS": "1000",
            "memberships-0-id": membership.pk,
            "memberships-0-organization": organization.pk,
            "memberships-0-user": membership.user.pk,
            "memberships-0-is_active": "on",
            # memberships-0-is_admin is absent
            "utils-pksupportremark-content_type-object_id-TOTAL_FORMS": 1,
            "utils-pksupportremark-content_type-object_id-INITIAL_FORMS": 0,
            "authorization_logs-TOTAL_FORMS": 0,
            "authorization_logs-INITIAL_FORMS": 0,
            "_continue": "Enregistrer+et+continuer+les+modifications",
        },
    )
    assertRedirects(response, change_url, fetch_redirect_response=False)
    response = admin_client.get(change_url)
    assertContains(
        response,
        (
            "Vous venez de supprimer le dernier administrateur de la structure. "
            "Les membres restants risquent de solliciter le support."
        ),
    )

    assert_set_admin_role_removal(membership.user, organization, mailoutbox)


def test_deactivate_admin(admin_client, caplog, mailoutbox):
    organization = PrescriberOrganizationFactory(with_membership=True)
    membership = organization.memberships.first()
    assert membership.is_admin

    change_url = reverse("admin:prescribers_prescriberorganization_change", args=[organization.pk])
    response = admin_client.get(change_url)
    assert response.status_code == 200

    response = admin_client.post(
        change_url,
        data={
            "id": organization.id,
            "siret": organization.siret,
            "kind": organization.kind.value,
            "name": organization.name,
            "phone": organization.phone,
            "email": organization.email,
            "code_safir_poleAemploi": "",
            "description": organization.description,
            "address_line_1": organization.address_line_1,
            "address_line_2": organization.address_line_2,
            "post_code": organization.post_code,
            "city": organization.city,
            "department": organization.department,
            "coords": "",
            "memberships-TOTAL_FORMS": "1",
            "memberships-INITIAL_FORMS": "1",
            "memberships-MIN_NUM_FORMS": "0",
            "memberships-MAX_NUM_FORMS": "1000",
            "memberships-0-id": membership.pk,
            "memberships-0-organization": organization.pk,
            "memberships-0-user": membership.user.pk,
            "memberships-0-is_admin": "on",
            # memberships-0-is_active is absent
            "utils-pksupportremark-content_type-object_id-TOTAL_FORMS": 1,
            "utils-pksupportremark-content_type-object_id-INITIAL_FORMS": 0,
            "authorization_logs-TOTAL_FORMS": 0,
            "authorization_logs-INITIAL_FORMS": 0,
            "_continue": "Enregistrer+et+continuer+les+modifications",
        },
    )
    assertRedirects(response, change_url, fetch_redirect_response=False)
    response = admin_client.get(change_url)

    assert membership.user not in organization.active_admin_members
    [email] = mailoutbox
    assert f"[TEST] [Désactivation] Vous n'êtes plus membre de {organization.display_name}" == email.subject
    assert "Un administrateur vous a retiré d'une structure" in email.body
    assert email.to == [membership.user.email]
    assert (
        f"User {get_user(admin_client).pk} deactivated prescribers.PrescriberMembership "
        f"of organization_id={organization.pk} for user_id={membership.user_id} is_admin=True."
    ) in caplog.messages


def test_add_admin(admin_client, caplog, mailoutbox):
    organization = PrescriberOrganizationFactory(with_membership=True)
    membership = organization.memberships.first()
    prescriber = ProfessionalFactory()
    assert membership.is_admin

    change_url = reverse("admin:prescribers_prescriberorganization_change", args=[organization.pk])
    response = admin_client.get(change_url)
    assert response.status_code == 200

    response = admin_client.post(
        change_url,
        data={
            "id": organization.id,
            "siret": organization.siret,
            "kind": organization.kind.value,
            "name": organization.name,
            "phone": organization.phone,
            "email": organization.email,
            "code_safir_poleAemploi": "",
            "description": organization.description,
            "address_line_1": organization.address_line_1,
            "address_line_2": organization.address_line_2,
            "post_code": organization.post_code,
            "city": organization.city,
            "department": organization.department,
            "coords": "",
            "memberships-TOTAL_FORMS": "2",
            "memberships-INITIAL_FORMS": "1",
            "memberships-MIN_NUM_FORMS": "0",
            "memberships-MAX_NUM_FORMS": "1000",
            "memberships-0-id": membership.pk,
            "memberships-0-organization": organization.pk,
            "memberships-0-user": membership.user.pk,
            "memberships-0-is_admin": "on",
            "memberships-0-is_active": "on",
            "memberships-1-organization": organization.pk,
            "memberships-1-user": prescriber.pk,
            "memberships-1-is_admin": "on",
            "memberships-1-is_active": "on",
            "utils-pksupportremark-content_type-object_id-TOTAL_FORMS": 1,
            "utils-pksupportremark-content_type-object_id-INITIAL_FORMS": 0,
            "authorization_logs-TOTAL_FORMS": 0,
            "authorization_logs-INITIAL_FORMS": 0,
            "_continue": "Enregistrer+et+continuer+les+modifications",
        },
    )
    assertRedirects(response, change_url, fetch_redirect_response=False)
    response = admin_client.get(change_url)

    assert_set_admin_role_creation(prescriber, organization, mailoutbox)
    assert (
        f"Creating prescribers.PrescriberMembership of organization_id={organization.pk} "
        f"for user_id={prescriber.pk} is_admin=True."
    ) in caplog.messages


def test_admin_too_many_memberships(admin_client, mocker):
    organization = PrescriberOrganizationWith2MembershipFactory()

    change_url = reverse("admin:prescribers_prescriberorganization_change", args=[organization.pk])
    response = admin_client.get(change_url)
    membership_form_field_id = '"id_memberships-0-user"'
    assertContains(response, membership_form_field_id)

    mocker.patch("itou.prescribers.admin.PrescriberOrganizationMembersInline.MEMBERSHIP_RO_LIMIT", 1)
    response = admin_client.get(change_url)
    assertNotContains(response, membership_form_field_id)


def test_reactivate_member(admin_client, caplog):
    organization = PrescriberOrganizationFactory(with_membership=True)
    membership = organization.memberships.first()
    admin_user = User.objects.get(pk=get_user(admin_client).pk)
    organization.deactivate_membership(membership, updated_by=admin_user)
    change_url = reverse("admin:prescribers_prescriberorganization_change", args=[organization.pk])

    response = admin_client.get(change_url)
    assertContains(response, membership.user.get_full_name())

    response = admin_client.post(
        change_url,
        data={
            "id": organization.id,
            "siret": organization.siret,
            "kind": organization.kind.value,
            "name": organization.name,
            "phone": organization.phone,
            "email": organization.email,
            "code_safir_poleAemploi": "",
            "description": organization.description,
            "address_line_1": organization.address_line_1,
            "address_line_2": organization.address_line_2,
            "post_code": organization.post_code,
            "city": organization.city,
            "department": organization.department,
            "coords": "",
            "memberships-TOTAL_FORMS": "1",
            "memberships-INITIAL_FORMS": "1",
            "memberships-MIN_NUM_FORMS": "0",
            "memberships-MAX_NUM_FORMS": "1000",
            "memberships-0-id": membership.pk,
            "memberships-0-organization": organization.pk,
            "memberships-0-user": membership.user.pk,
            "memberships-0-is_active": "on",
            "utils-pksupportremark-content_type-object_id-TOTAL_FORMS": 1,
            "utils-pksupportremark-content_type-object_id-INITIAL_FORMS": 0,
            "authorization_logs-TOTAL_FORMS": 0,
            "authorization_logs-INITIAL_FORMS": 0,
            "_continue": "Enregistrer+et+continuer+les+modifications",
        },
    )
    assertRedirects(response, change_url)
    assert membership.user in organization.members.all()
    assert (
        f"Reactivating prescribers.PrescriberMembership of organization_id={organization.pk} "
        f"for user_id={membership.user_id} is_admin=False." in caplog.messages
    )


def test_prescriber_kinds_are_alphabetically_sorted():
    assert PrescriberOrganizationKind.choices == sorted(
        PrescriberOrganizationKind.choices,
        key=lambda c: (
            c[0] == PrescriberOrganizationKind.OTHER,  # OTHER kind should be last
            c[1].lower(),
        ),
    )


def test_kinds_for_category():
    assert kinds_for_category(PrescriberOrganizationCategory.FRANCE_TRAVAIL) == [PrescriberOrganizationKind.FT]
    assert set(kinds_for_category(PrescriberOrganizationCategory.JEUNESSE)) == {
        PrescriberOrganizationKind.ML,
        PrescriberOrganizationKind.E2C,
        PrescriberOrganizationKind.EPIDE,
        PrescriberOrganizationKind.PIJ_BIJ,
        PrescriberOrganizationKind.PJJ,
        PrescriberOrganizationKind.ASE,
        PrescriberOrganizationKind.PREVENTION,
        PrescriberOrganizationKind.RS_FJT,
    }
    assert set(kinds_for_category(PrescriberOrganizationCategory.HANDICAP)) == {
        PrescriberOrganizationKind.CAP_EMPLOI,
        PrescriberOrganizationKind.CAVA,
        PrescriberOrganizationKind.OACAS,
    }
    assert set(kinds_for_category(PrescriberOrganizationCategory.SOCIAL)) == {
        PrescriberOrganizationKind.CCAS,
        PrescriberOrganizationKind.DEPT,
        PrescriberOrganizationKind.ODC,
        PrescriberOrganizationKind.PLIE,
        PrescriberOrganizationKind.CIDFF,
        PrescriberOrganizationKind.CAF,
        PrescriberOrganizationKind.MSA,
    }
    assert set(kinds_for_category(PrescriberOrganizationCategory.HEBERGEMENT)) == {
        PrescriberOrganizationKind.CHRS,
        PrescriberOrganizationKind.CHU,
        PrescriberOrganizationKind.CADA,
        PrescriberOrganizationKind.HUDA,
        PrescriberOrganizationKind.CPH,
        PrescriberOrganizationKind.RS_FJT,
    }
    assert set(kinds_for_category(PrescriberOrganizationCategory.JUSTICE)) == {
        PrescriberOrganizationKind.SPIP,
        PrescriberOrganizationKind.PJJ,
    }


def test_kind_can_belong_to_several_categories():
    assert set(categories_for_kind(PrescriberOrganizationKind.RS_FJT)) == {
        PrescriberOrganizationCategory.JEUNESSE,
        PrescriberOrganizationCategory.HEBERGEMENT,
    }
    assert set(categories_for_kind(PrescriberOrganizationKind.PJJ)) == {
        PrescriberOrganizationCategory.JEUNESSE,
        PrescriberOrganizationCategory.JUSTICE,
    }
    assert categories_for_kind(PrescriberOrganizationKind.AFPA) == []
    assert categories_for_kind(PrescriberOrganizationKind.OTHER) == []


class TestPrescriberAuthorizationLogModel:
    def test_constraint_user_prescriber_organization_and_user_institution_not_both_set(self):
        PrescriberAuthorizationLogFactory(
            source=PrescriberAuthorizationLogSource.PROFESSIONAL,
            user=ProfessionalFactory(),
            authorization_kind=PrescriberOrganizationKind.PLIE,
            user_institution=InstitutionFactory(),
        )
        PrescriberAuthorizationLogFactory(
            source=PrescriberAuthorizationLogSource.PROFESSIONAL,
            user=ProfessionalFactory(),
            authorization_kind=PrescriberOrganizationKind.PLIE,
            user_prescriber_organization=PrescriberOrganizationFactory(),
        )
        with pytest.raises(IntegrityError, match="user_prescriber_organization_and_user_institution_not_both_set"):
            PrescriberAuthorizationLogFactory(
                source=PrescriberAuthorizationLogSource.PROFESSIONAL,
                user=ProfessionalFactory(),
                authorization_kind=PrescriberOrganizationKind.PLIE,
                user_prescriber_organization=PrescriberOrganizationFactory(),
                user_institution=InstitutionFactory(),
            )

    @pytest.mark.parametrize(
        "status", [PrescriberAuthorizationStatus.NOT_REQUIRED, PrescriberAuthorizationStatus.NOT_SET, ""]
    )
    def test_constraint_prescriber_authorization_log_new_status_invalid(self, status):
        with pytest.raises(IntegrityError, match="prescriber_authorization_log_new_status_invalid"):
            PrescriberAuthorizationLogFactory(new_status=status)

    @pytest.mark.parametrize("kind", [PrescriberOrganizationKind.OTHER, ""])
    def test_constraint_prescriber_authorization_log_authorization_kind_invalid(self, kind):
        with pytest.raises(IntegrityError, match="prescriber_authorization_log_authorization_kind_invalid"):
            PrescriberAuthorizationLogFactory(authorization_kind=kind)

    def test_constraint_prescriber_authorization_log_authorization_kind_invalid_legacy_source(self):
        PrescriberAuthorizationLogFactory(
            authorization_kind="",
            source=PrescriberAuthorizationLogSource.LEGACY,
            user=None,
        )
        with pytest.raises(IntegrityError, match="prescriber_authorization_log_authorization_kind_invalid"):
            PrescriberAuthorizationLogFactory(
                authorization_kind=PrescriberOrganizationKind.OTHER,
                source=PrescriberAuthorizationLogSource.LEGACY,
                user=None,
            )

    @pytest.mark.parametrize(
        "source",
        [
            PrescriberAuthorizationLogSource.ADMIN,
            PrescriberAuthorizationLogSource.PROFESSIONAL,
            PrescriberAuthorizationLogSource.FT_SYNC,
        ],
    )
    def test_constraint_prescriber_authorization_log_source_user_consistency(self, source):
        if source == PrescriberAuthorizationLogSource.FT_SYNC:
            correct_user_value, bad_user_value = None, ProfessionalFactory()
        else:
            correct_user_value, bad_user_value = ProfessionalFactory(), None
        PrescriberAuthorizationLogFactory(
            source=source,
            user=correct_user_value,
            user_institution=InstitutionFactory() if source == PrescriberAuthorizationLogSource.PROFESSIONAL else None,
        )
        with pytest.raises(IntegrityError, match="prescriber_authorization_log_source_user_consistency"):
            PrescriberAuthorizationLogFactory(
                source=source,
                user=bad_user_value,
            )

    def test_constraint_prescriber_authorization_log_source_legacy(self):
        PrescriberAuthorizationLogFactory(
            source=PrescriberAuthorizationLogSource.LEGACY,
            user=None,
        )
        PrescriberAuthorizationLogFactory(
            source=PrescriberAuthorizationLogSource.LEGACY,
            user=ItouStaffFactory(),
        )

    def test_constraint_prescriber_authorization_log_user_org_consistency_professional(self):
        PrescriberAuthorizationLogFactory(
            source=PrescriberAuthorizationLogSource.PROFESSIONAL,
            user=ProfessionalFactory(),
            user_prescriber_organization=PrescriberOrganizationFactory(),
        )
        PrescriberAuthorizationLogFactory(
            source=PrescriberAuthorizationLogSource.PROFESSIONAL,
            user=ProfessionalFactory(),
            user_institution=InstitutionFactory(),
        )
        with pytest.raises(IntegrityError, match="prescriber_authorization_log_user_org_consistency"):
            PrescriberAuthorizationLogFactory(
                source=PrescriberAuthorizationLogSource.PROFESSIONAL,
                user=ProfessionalFactory(),
            )

    @pytest.mark.parametrize(
        "source", [PrescriberAuthorizationLogSource.ADMIN, PrescriberAuthorizationLogSource.FT_SYNC]
    )
    def test_constraint_prescriber_authorization_log_user_org_consistency(self, source):
        PrescriberAuthorizationLogFactory(
            source=source,
            user=ItouStaffFactory() if source == PrescriberAuthorizationLogSource.ADMIN else None,
        )
        with pytest.raises(IntegrityError, match="prescriber_authorization_log_user_org_consistency"):
            PrescriberAuthorizationLogFactory(
                source=source,
                user=ItouStaffFactory() if source == PrescriberAuthorizationLogSource.ADMIN else None,
                user_institution=InstitutionFactory(),
            )

    def test_constraint_prescriber_authorization_log_has_source(self):
        with pytest.raises(IntegrityError, match="prescriber_authorization_log_has_source"):
            PrescriberAuthorizationLogFactory(
                source="",
                authorization_kind=PrescriberOrganizationKind.PLIE,
                user_prescriber_organization=PrescriberOrganizationFactory(),
            )
