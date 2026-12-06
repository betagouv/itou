import random
from zoneinfo import ZoneInfo

import pytest
from django.conf import settings
from django.contrib import messages
from django.contrib.admin import helpers
from django.contrib.auth import get_user
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from itoutils.django.testing import assertSnapshotQueries
from pytest_django.asserts import assertContains, assertMessages, assertNotContains, assertNumQueries, assertRedirects

from itou.companies.enums import CompanyKind, CompanySource
from itou.companies.models import Company, CompanyMembership
from itou.users.models import User
from itou.utils.models import PkSupportRemark
from tests.common_apps.organizations.tests import (
    assert_set_admin_role_creation,
    assert_set_admin_role_removal,
)
from tests.companies.factories import CompanyFactory, JobDescriptionFactory, SiaeConventionFactory
from tests.invitations.factories import EmployerInvitationFactory
from tests.job_applications.factories import JobApplicationFactory
from tests.jobs.factories import create_test_romes_and_appellations
from tests.users.factories import ItouStaffFactory, ProfessionalFactory
from tests.utils.testing import (
    BASE_NUM_QUERIES,
    get_rows_from_streaming_response,
    parse_response_to_soup,
    pretty_indented,
)


class TestCompanyAdmin:
    def test_display_for_new_company(self, admin_client, snapshot):
        """Does not search approvals with company IS NULL"""
        with assertSnapshotQueries(snapshot(name="SQL queries")):
            response = admin_client.get(reverse("admin:companies_company_add"))
        response = parse_response_to_soup(response, selector=".field-approvals_list")
        assert pretty_indented(response) == snapshot(name="approvals list")

    def test_display_for_ea_eatt_company(self, admin_client):
        company = CompanyFactory(
            kind=random.choice([CompanyKind.EA, CompanyKind.EATT]), name="Ce n’est qu’un EA revoir"
        )

        list_url = reverse("admin:companies_company_changelist")
        change_url = reverse("admin:companies_company_change", args=[company.pk])
        response = admin_client.get(list_url)
        assertContains(response, change_url)

        response = admin_client.get(change_url)
        assertContains(response, "Ce n’est qu’un EA revoir")

    def test_allow_rdv_service_public_with_rdv_solidarites_id(self, admin_client):
        company = CompanyFactory(rdv_solidarites_id=1234)

        response = admin_client.post(
            reverse("admin:companies_company_change", args=[company.pk]),
            data={
                "name": company.name,
                "rdv_solidarites_id": company.rdv_solidarites_id,
                "allow_rdv_service_public": "on",
                "memberships-TOTAL_FORMS": "0",
                "memberships-INITIAL_FORMS": "0",
                "job_description_through-TOTAL_FORMS": "0",
                "job_description_through-INITIAL_FORMS": "0",
                "utils-pksupportremark-content_type-object_id-TOTAL_FORMS": 1,
                "utils-pksupportremark-content_type-object_id-INITIAL_FORMS": 0,
            },
        )
        assertContains(
            response,
            "La prise de RDV via RDV Service Public n’est pas possible pour une entreprise "
            "ayant un identifiant d’organisation RDV-Solidarités.",
        )
        company.refresh_from_db()
        assert company.allow_rdv_service_public is False

    def test_remove_last_admin_status(self, admin_client, mailoutbox):
        company = CompanyFactory(with_membership=True)
        membership = company.memberships.first()
        assert membership.is_admin

        change_url = reverse("admin:companies_company_change", args=[company.pk])
        response = admin_client.get(change_url)
        assert response.status_code == 200

        response = admin_client.post(
            change_url,
            data={
                "id": company.id,
                "siret": company.siret,
                "kind": company.kind,
                "name": company.name,
                "phone": company.phone,
                "email": company.email,
                "memberships-TOTAL_FORMS": "1",
                "memberships-INITIAL_FORMS": "1",
                "memberships-MIN_NUM_FORMS": "0",
                "memberships-MAX_NUM_FORMS": "1000",
                "memberships-0-id": membership.pk,
                "memberships-0-company": company.pk,
                "memberships-0-user": membership.user.pk,
                "memberships-0-is_active": "on",
                # memberships-0-is_admin is absent
                "job_description_through-TOTAL_FORMS": "0",
                "job_description_through-INITIAL_FORMS": "0",
                "utils-pksupportremark-content_type-object_id-TOTAL_FORMS": 1,
                "utils-pksupportremark-content_type-object_id-INITIAL_FORMS": 0,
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

        assert_set_admin_role_removal(membership.user, company, mailoutbox)

    def test_deactivate_admin(self, admin_client, caplog, mailoutbox):
        company = CompanyFactory(with_membership=True)
        membership = company.memberships.first()
        assert membership.is_admin

        change_url = reverse("admin:companies_company_change", args=[company.pk])
        response = admin_client.get(change_url)
        assert response.status_code == 200

        response = admin_client.post(
            change_url,
            data={
                "id": company.id,
                "siret": company.siret,
                "kind": company.kind,
                "name": company.name,
                "phone": company.phone,
                "email": company.email,
                "memberships-TOTAL_FORMS": "1",
                "memberships-INITIAL_FORMS": "1",
                "memberships-MIN_NUM_FORMS": "0",
                "memberships-MAX_NUM_FORMS": "1000",
                "memberships-0-id": membership.pk,
                "memberships-0-company": company.pk,
                "memberships-0-user": membership.user.pk,
                "memberships-0-is_admin": "on",
                # memberships-0-is_active is absent
                "job_description_through-TOTAL_FORMS": "0",
                "job_description_through-INITIAL_FORMS": "0",
                "utils-pksupportremark-content_type-object_id-TOTAL_FORMS": 1,
                "utils-pksupportremark-content_type-object_id-INITIAL_FORMS": 0,
                "_continue": "Enregistrer+et+continuer+les+modifications",
            },
        )
        assertRedirects(response, change_url, fetch_redirect_response=False)
        response = admin_client.get(change_url)

        assert membership.user not in company.active_admin_members
        [email] = mailoutbox
        assert f"[TEST] [Désactivation] Vous n'êtes plus membre de {company.display_name}" == email.subject
        assert "Un administrateur vous a retiré d'une structure" in email.body
        assert email.to == [membership.user.email]
        assert (
            f"User {get_user(admin_client).pk} deactivated companies.CompanyMembership "
            f"of organization_id={company.pk} for user_id={membership.user_id} is_admin=True."
        ) in caplog.messages

    def test_add_admin(self, admin_client, caplog, mailoutbox):
        company = CompanyFactory(with_membership=True)
        membership = company.memberships.first()
        professional = ProfessionalFactory()
        assert membership.is_admin

        change_url = reverse("admin:companies_company_change", args=[company.pk])
        response = admin_client.get(change_url)
        assert response.status_code == 200

        response = admin_client.post(
            change_url,
            data={
                "id": company.id,
                "siret": company.siret,
                "kind": company.kind,
                "name": company.name,
                "phone": company.phone,
                "email": company.email,
                "memberships-TOTAL_FORMS": "2",
                "memberships-INITIAL_FORMS": "1",
                "memberships-MIN_NUM_FORMS": "0",
                "memberships-MAX_NUM_FORMS": "1000",
                "memberships-0-id": membership.pk,
                "memberships-0-company": company.pk,
                "memberships-0-user": membership.user.pk,
                "memberships-0-is_admin": "on",
                "memberships-0-is_active": "on",
                "memberships-1-company": company.pk,
                "memberships-1-user": professional.pk,
                "memberships-1-is_admin": "on",
                "memberships-1-is_active": "on",
                "job_description_through-TOTAL_FORMS": "0",
                "job_description_through-INITIAL_FORMS": "0",
                "utils-pksupportremark-content_type-object_id-TOTAL_FORMS": 1,
                "utils-pksupportremark-content_type-object_id-INITIAL_FORMS": 0,
                "_continue": "Enregistrer+et+continuer+les+modifications",
            },
        )
        assertRedirects(response, change_url, fetch_redirect_response=False)
        response = admin_client.get(change_url)

        assert_set_admin_role_creation(professional, company, mailoutbox)
        assert (
            f"Creating companies.CompanyMembership of organization_id={company.pk} "
            f"for user_id={professional.pk} is_admin=True."
        ) in caplog.messages

    def test_reactivate_member(self, admin_client, caplog):
        company = CompanyFactory(with_membership=True)
        membership = company.memberships.first()
        admin_user = User.objects.get(pk=get_user(admin_client).pk)
        company.deactivate_membership(membership, updated_by=admin_user)
        change_url = reverse("admin:companies_company_change", args=[company.pk])

        response = admin_client.get(change_url)
        assertContains(response, membership.user.get_full_name())

        response = admin_client.post(
            change_url,
            data={
                "id": company.id,
                "siret": company.siret,
                "kind": company.kind,
                "name": company.name,
                "phone": company.phone,
                "email": company.email,
                "memberships-TOTAL_FORMS": "1",
                "memberships-INITIAL_FORMS": "1",
                "memberships-MIN_NUM_FORMS": "0",
                "memberships-MAX_NUM_FORMS": "1000",
                "memberships-0-id": membership.pk,
                "memberships-0-company": company.pk,
                "memberships-0-user": membership.user.pk,
                "memberships-0-is_active": "on",
                "job_description_through-TOTAL_FORMS": "0",
                "job_description_through-INITIAL_FORMS": "0",
                "utils-pksupportremark-content_type-object_id-TOTAL_FORMS": 1,
                "utils-pksupportremark-content_type-object_id-INITIAL_FORMS": 0,
                "_continue": "Enregistrer+et+continuer+les+modifications",
            },
        )
        assertRedirects(response, change_url)
        assert membership.user in company.members.all()
        assert (
            f"Reactivating companies.CompanyMembership of organization_id={company.pk} "
            f"for user_id={membership.user_id} is_admin=False." in caplog.messages
        )

    def test_add_membership_invalid_user(self, admin_client, caplog, mailoutbox):
        company = CompanyFactory()
        professional = ProfessionalFactory()

        payload = {
            "id": company.id,
            "siret": company.siret,
            "kind": company.kind,
            "name": company.name,
            "phone": company.phone,
            "email": company.email,
            "memberships-TOTAL_FORMS": "1",
            "memberships-INITIAL_FORMS": "0",
            "memberships-MIN_NUM_FORMS": "0",
            "memberships-MAX_NUM_FORMS": "1000",
            "memberships-0-company": company.pk,
            "memberships-0-user": "",  # to override
            "memberships-0-is_admin": "on",
            "memberships-0-is_active": "on",
            "job_description_through-TOTAL_FORMS": "0",
            "job_description_through-INITIAL_FORMS": "0",
            "utils-pksupportremark-content_type-object_id-TOTAL_FORMS": 1,
            "utils-pksupportremark-content_type-object_id-INITIAL_FORMS": 0,
            "_continue": "Enregistrer+et+continuer+les+modifications",
        }

        for bad_value in ["", professional.pk + 1]:
            payload["memberships-0-user"] = bad_value
            response = admin_client.post(
                reverse("admin:companies_company_change", args=[company.pk]),
                data=payload,
            )
            assert response.status_code == 200
            member_formset = [
                formset
                for formset in response.context["inline_admin_formsets"]
                if formset.opts.model._meta.model_name == "companymembership"
            ][0]
            assert member_formset.forms[0].errors["user"]
            assert company.members.count() == 0

        # Assert the same payload with a valid user works so that we know the previous loop is useful
        payload["memberships-0-user"] = professional.pk
        response = admin_client.post(
            reverse("admin:companies_company_change", args=[company.pk]),
            data=payload,
        )
        assert response.status_code == 302
        assert company.members.count() == 1


@freeze_time("2024-05-17T11:11:11+02:00")
def test_companies_export(admin_client, snapshot):
    company_1 = CompanyFactory(for_snapshot=True, created_by=ItouStaffFactory(for_snapshot=True))
    company_2 = CompanyFactory(for_snapshot=True, kind=CompanyKind.AI)

    with assertNumQueries(
        BASE_NUM_QUERIES
        + 1  # Load Django session
        + 1  # Load user
        + 2  # count companies in admin list
        + 1  # select companies and created_by relation
    ):
        response = admin_client.post(
            reverse("admin:companies_company_changelist"),
            {
                "action": "export",
                helpers.ACTION_CHECKBOX_NAME: [company_1.pk, company_2.pk],
            },
        )
        assert response.status_code == 200
        assert response["Content-Disposition"] == ('attachment; filename="entreprises_2024-05-17_11-11-11.xlsx"')
        assert get_rows_from_streaming_response(response) == snapshot


class TestTransferCompanyData:
    CHOOSE_TARGET_TEXT = "Choisissez l’entreprise cible :"

    def test_transfer_button(self, client):
        company = CompanyFactory()
        transfer_url = reverse("admin:transfer_company_data", kwargs={"from_org_pk": company.pk})

        # Basic staff users without write access don't see the button
        admin_user = ItouStaffFactory()
        perms = Permission.objects.filter(codename="view_company")
        admin_user.user_permissions.add(*perms)
        client.force_login(admin_user)
        response = client.get(reverse("admin:companies_company_change", kwargs={"object_id": company.pk}))
        assertNotContains(response, transfer_url)

        # With change permission, the button appears
        perms = Permission.objects.filter(codename="change_company")
        admin_user.user_permissions.add(*perms)
        response = client.get(reverse("admin:companies_company_change", kwargs={"object_id": company.pk}))
        assertContains(response, transfer_url)

    def test_transfer_without_change_permission(self, client):
        from_company = CompanyFactory()
        to_company = CompanyFactory()
        transfer_url_1 = reverse("admin:transfer_company_data", kwargs={"from_org_pk": from_company.pk})
        transfer_url_2 = reverse(
            "admin:transfer_company_data", kwargs={"from_org_pk": from_company.pk, "to_org_pk": to_company.pk}
        )

        admin_user = ItouStaffFactory()
        perms = Permission.objects.filter(codename="view_company")
        admin_user.user_permissions.add(*perms)
        client.force_login(admin_user)
        response = client.get(transfer_url_1)
        assert response.status_code == 403
        response = client.get(transfer_url_2)
        assert response.status_code == 403

    @freeze_time("2023-08-31 12:34:56")
    def test_transfer_data(self, admin_client, snapshot, caplog):
        job_application = JobApplicationFactory(sent_by_prescriber_alone=True, with_approval=True)

        from_company = job_application.to_company
        to_company = CompanyFactory()

        transfer_url_1 = reverse("admin:transfer_company_data", kwargs={"from_org_pk": from_company.pk})
        transfer_url_2 = reverse(
            "admin:transfer_company_data", kwargs={"from_org_pk": from_company.pk, "to_org_pk": to_company.pk}
        )
        response = admin_client.get(transfer_url_1)
        assertContains(response, self.CHOOSE_TARGET_TEXT, html=True)
        # Select same company
        response = admin_client.post(transfer_url_1, data={"to_org": from_company.pk})
        assertContains(response, "L’entreprise cible doit être différente de celle d’origine", html=True)
        # Select valid target
        response = admin_client.post(transfer_url_1, data={"to_org": to_company.pk})
        assertRedirects(response, transfer_url_2, fetch_redirect_response=False)

        response = admin_client.get(transfer_url_2)
        assertContains(response, "Choisissez les objets à transférer")
        assertContains(response, str(job_application))

        response = admin_client.post(transfer_url_2, data={"fields_to_transfer": ["job_applications_received"]})
        assertRedirects(response, reverse("admin:companies_company_change", kwargs={"object_id": from_company.pk}))

        job_application.refresh_from_db()
        assert job_application.to_company == to_company
        assertMessages(
            response,
            [
                messages.Message(
                    messages.INFO, f"Transfert effectué avec succès de l’entreprise {from_company} vers {to_company}."
                ),
            ],
        )
        company_content_type = ContentType.objects.get_for_model(Company)
        to_user_remark = PkSupportRemark.objects.filter(
            content_type=company_content_type, object_id=to_company.pk
        ).first()
        from_user_remark = PkSupportRemark.objects.filter(
            content_type=company_content_type, object_id=from_company.pk
        ).first()
        assert to_user_remark.remark == from_user_remark.remark
        remark = to_user_remark.remark
        assert "Transfert du 2023-08-31 12:34:56 effectué par" in remark
        assert "Candidatures reçues" in remark
        assert (
            f"staff user={get_user(admin_client).pk} transferred company={from_company.pk} to company={to_company.pk}"
            " with fields_to_transfer=['job_applications_received'], disable_from_org=False" in caplog.messages
        )

    @freeze_time("2023-08-31 12:34:56")
    def test_transfer_data_is_searchable_and_disable_from_company(self, admin_client, snapshot):
        job_application = JobApplicationFactory(sent_by_prescriber_alone=True, with_approval=True)

        from_company = job_application.to_company
        assert from_company.is_searchable
        assert not from_company.block_job_applications
        assert not from_company.job_applications_blocked_at
        assert from_company.memberships.filter(is_active=True).count() == 1
        EmployerInvitationFactory(company=from_company)

        to_company = CompanyFactory(is_searchable=False)

        transfer_url = reverse(
            "admin:transfer_company_data", kwargs={"from_org_pk": from_company.pk, "to_org_pk": to_company.pk}
        )

        response = admin_client.get(transfer_url)
        assertContains(response, "Choisissez les objets à transférer")
        assertContains(response, str(job_application))

        response = admin_client.post(
            transfer_url,
            data={
                "fields_to_transfer": ["job_applications_received", "invitations", "is_searchable"],
                "disable_from_org": True,
            },
        )
        assertRedirects(response, reverse("admin:companies_company_change", kwargs={"object_id": from_company.pk}))

        job_application.refresh_from_db()
        assert job_application.to_company == to_company
        assertMessages(
            response,
            [
                messages.Message(
                    messages.INFO, f"Transfert effectué avec succès de l’entreprise {from_company} vers {to_company}."
                ),
            ],
        )

        # Check that from_company has been properly disabled and that the memberships have been disabled
        from_company.refresh_from_db()
        assert not from_company.is_searchable
        assert from_company.block_job_applications
        assert from_company.job_applications_blocked_at
        assert from_company.memberships.filter(is_active=True).count() == 0

        # and to_company should now be searchable
        to_company.refresh_from_db()
        assert to_company.is_searchable

        # Check support remark
        company_content_type = ContentType.objects.get_for_model(Company)
        to_user_remark = PkSupportRemark.objects.filter(
            content_type=company_content_type, object_id=to_company.pk
        ).first()
        from_user_remark = PkSupportRemark.objects.filter(
            content_type=company_content_type, object_id=from_company.pk
        ).first()
        assert to_user_remark.remark == from_user_remark.remark
        remark = to_user_remark.remark
        assert "Transfert du 2023-08-31 12:34:56 effectué par" in remark
        assert "Candidatures reçues" in remark
        assert (
            f"Désactivation structure avec désactivation des membres:\n  * companies.Company[{from_company.pk}]"
            in remark
        )
        assert "Peut apparaître dans la recherche:\n  * is_searchable: False remplacé par True" in remark

    @pytest.mark.parametrize("field", {"is_admin", "is_active"})
    @pytest.mark.parametrize(
        "value_in_from_company,value_in_to_company,expected",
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
    def test_transfer_data_memberships(
        self, admin_client, field, value_in_from_company, value_in_to_company, expected
    ):
        user = ProfessionalFactory()
        default_args = {"user": user, "is_active": False, "is_admin": False}
        from_company = CompanyFactory(with_membership=False)
        if value_in_from_company is not None:
            CompanyMembership(company=from_company, **{**default_args, field: value_in_from_company}).save()

        to_company = CompanyFactory(with_membership=False)
        if value_in_to_company is not None:
            CompanyMembership(company=to_company, **{**default_args, field: value_in_to_company}).save()

        transfer_url = reverse(
            "admin:transfer_company_data", kwargs={"from_org_pk": from_company.pk, "to_org_pk": to_company.pk}
        )

        response = admin_client.get(transfer_url)
        assertContains(response, "Choisissez les objets à transférer")

        if value_in_from_company is not None:
            assertContains(response, str(CompanyMembership.include_inactive.get(company=from_company, user=user)))

            response = admin_client.post(
                transfer_url,
                data={"fields_to_transfer": ["memberships"], "disable_from_org": False},
            )
            assertRedirects(response, reverse("admin:companies_company_change", kwargs={"object_id": from_company.pk}))
            assertMessages(
                response,
                [
                    messages.Message(
                        messages.INFO,
                        f"Transfert effectué avec succès de l’entreprise {from_company} vers {to_company}.",
                    ),
                ],
            )

        from_company.refresh_from_db()
        to_company.refresh_from_db()

        if value_in_to_company is None or value_in_from_company is None:
            # Real transfer, membership in from_company is moved
            assert CompanyMembership.include_inactive.filter(company=from_company).count() == 0
        else:
            assert CompanyMembership.include_inactive.filter(company=from_company).count() == 1
        membership = CompanyMembership.include_inactive.get(company=to_company)
        assert getattr(membership, field) is expected


class TestJobDescriptionAdmin:
    TZ = ZoneInfo(settings.TIME_ZONE)

    def _format_date(self, dt):
        return dt.astimezone(self.TZ).date() if dt else ""

    def _format_time(self, dt):
        return dt.astimezone(self.TZ).time() if dt else ""

    def _get_job_description_post_data(self, job_description):
        post_data = {
            "appellation": job_description.appellation.pk,
            "company": job_description.company.pk,
            "created_at_0": self._format_date(job_description.created_at),
            "created_at_1": self._format_time(job_description.created_at),
            "initial-created_at_0": self._format_date(job_description.created_at),
            "initial-created_at_1": self._format_time(job_description.created_at),
            "last_employer_update_at_0": self._format_date(job_description.last_employer_update_at),
            "last_employer_update_at_1": self._format_time(job_description.last_employer_update_at),
            "custom_name": job_description.custom_name or "",
            "description": job_description.description or "",
            "ui_rank": job_description.ui_rank,
            "contract_type": job_description.contract_type,
            "other_contract_type": job_description.other_contract_type or "",
            "location": job_description.location.pk if job_description.location else "",
            "hours_per_week": job_description.hours_per_week or "",
            "open_positions": job_description.open_positions or "",
            "profile_description": job_description.profile_description or "",
            "market_context_description": job_description.market_context_description or "",
            "creation_source": job_description.creation_source,
            "_continue": "Enregistrer et continuer les modifications",
        }

        if job_description.is_resume_mandatory:
            post_data["is_resume_mandatory"] = "on"

        if job_description.is_qpv_mandatory:
            post_data["is_qpv_mandatory"] = "on"

        return post_data

    @pytest.mark.parametrize("is_active", [True, False])
    def test_edition_does_not_postpone_last_employer_update_at(self, is_active, admin_client):
        create_test_romes_and_appellations(("N1101", "N1105", "N1103", "N4105"))
        job_description = JobDescriptionFactory(is_active=is_active)
        last_employer_update_at = job_description.last_employer_update_at

        change_url = reverse("admin:companies_jobdescription_change", args=[job_description.pk])
        admin_client.post(change_url, data=self._get_job_description_post_data(job_description))

        job_description.refresh_from_db()
        assert job_description.last_employer_update_at == last_employer_update_at


class TestSiaeConventionAdmin:
    @staticmethod
    def post_convention(admin_client, convention, is_active):
        change_url = reverse("admin:companies_siaeconvention_change", args=[convention.pk])
        data = {
            "financial_annexes-TOTAL_FORMS": "0",
            "financial_annexes-INITIAL_FORMS": "0",
            "siaes-TOTAL_FORMS": "0",
            "siaes-INITIAL_FORMS": "0",
            "utils-pksupportremark-content_type-object_id-TOTAL_FORMS": "1",
            "utils-pksupportremark-content_type-object_id-INITIAL_FORMS": "0",
            "_continue": "Enregistrer+et+continuer+les+modifications",
        }
        if is_active:
            data["is_active"] = "on"
        response = admin_client.post(change_url, data=data)
        assertRedirects(response, change_url, fetch_redirect_response=False)
        return response

    def test_reactivation_makes_hidden_companies_searchable(self, admin_client):
        convention = SiaeConventionFactory(after_grace_period=True)
        hidden_company = CompanyFactory(convention=convention, kind=convention.kind, is_searchable=False)
        transfer_source = CompanyFactory(
            source=CompanySource.USER_CREATED,
            convention=convention,
            kind=convention.kind,
            is_searchable=False,
            block_job_applications=True,
        )

        response = self.post_convention(admin_client, convention, is_active=True)

        convention.refresh_from_db()
        assert convention.is_active is True
        assert convention.reactivated_at is not None
        hidden_company.refresh_from_db()
        assert hidden_company.is_searchable is True
        transfer_source.refresh_from_db()
        assert transfer_source.is_searchable is False
        assert [
            message.message
            for message in messages.get_messages(response.wsgi_request)
            if message.level == messages.INFO
        ] == ["1 structure de nouveau visible (masquée à la fin du délai de grâce)."]

    def test_reactivation_during_grace_period_keeps_hidden_company(self, admin_client):
        convention = SiaeConventionFactory(pending_grace_period=True)
        company = CompanyFactory(convention=convention, kind=convention.kind, is_searchable=False)

        response = self.post_convention(admin_client, convention, is_active=True)

        company.refresh_from_db()
        assert company.is_searchable is False
        assert [message.level for message in messages.get_messages(response.wsgi_request)] == [messages.SUCCESS]

    def test_deactivation_keeps_company_searchable_state(self, admin_client):
        convention = SiaeConventionFactory(
            is_active=True, deactivated_at=timezone.now() - timezone.timedelta(days=365)
        )
        searchable_company = CompanyFactory(convention=convention, kind=convention.kind)
        hidden_company = CompanyFactory(
            source=CompanySource.USER_CREATED, convention=convention, kind=convention.kind, is_searchable=False
        )

        self.post_convention(admin_client, convention, is_active=False)

        convention.refresh_from_db()
        assert convention.is_active is False
        searchable_company.refresh_from_db()
        assert searchable_company.is_searchable is True
        hidden_company.refresh_from_db()
        assert hidden_company.is_searchable is False
