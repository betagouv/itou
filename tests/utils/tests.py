import datetime
import decimal
import functools
import importlib
import json
import random
import uuid
from datetime import date
from unittest import mock

import faker
import pytest
from bs4 import BeautifulSoup
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.contrib.admin import site
from django.contrib.auth.models import AnonymousUser, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models
from django.http import HttpResponse
from django.template import Context, Template
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from faker import Faker as fk
from freezegun import freeze_time
from pytest_django.asserts import assertContains, assertNotContains, assertNumQueries, assertRedirects

import itou.utils.json
import itou.utils.session
from itou.approvals.enums import ApprovalStatus
from itou.approvals.models import Suspension
from itou.asp.models import Commune
from itou.cities.models import City
from itou.common_apps.address.departments import DEPARTMENTS, department_from_postcode
from itou.companies.enums import CompanyKind
from itou.companies.models import Company, CompanyMembership
from itou.emails.utils import redact_email_address
from itou.job_applications.enums import JobApplicationState
from itou.otp.middleware import OtpMiddleware
from itou.prescribers.enums import PrescriberOrganizationKind
from itou.users.enums import UserKind
from itou.users.models import User
from itou.utils import constants as global_constants, pagination
from itou.utils.admin import add_support_remark_to_obj, bulk_add_support_remark_to_objs
from itou.utils.models import PkSupportRemark, UUIDSupportRemark
from itou.utils.password_validation import CnilCompositionPasswordValidator
from itou.utils.perms.middleware import ItouCurrentOrganizationMiddleware
from itou.utils.sync import DiffItem, DiffItemKind, yield_sync_diff
from itou.utils.templatetags import badges, dict_filters, format_filters, job_seekers
from itou.utils.templatetags.datetime_filters import duration, naturaldate
from itou.utils.tokens import CompanySignupTokenGenerator
from itou.utils.urls import (
    get_absolute_url,
    get_external_link_markup,
    get_safe_url,
    get_tally_form_url,
    get_url_param_value,
)
from itou.utils.validators import (
    alphanumeric,
    validate_af_number,
    validate_birthdate,
    validate_code_safir,
    validate_france_travail_id_new_format,
    validate_html,
    validate_naf,
    validate_nir,
    validate_ntt,
    validate_pole_emploi_id,
    validate_post_code,
    validate_siren,
    validate_siret,
)
from tests.approvals.factories import ApprovalFactory, SuspensionFactory
from tests.communications.factories import AnnouncementCampaignFactory
from tests.companies.factories import CompanyFactory, CompanyMembershipFactory
from tests.institutions.factories import (
    InstitutionFactory,
    InstitutionMembershipFactory,
)
from tests.job_applications.factories import JobApplicationFactory
from tests.otp.factories import ItouTOTPDeviceFactory
from tests.prescribers.factories import PrescriberMembershipFactory, PrescriberOrganizationFactory
from tests.users.factories import (
    ItouStaffFactory,
    JobSeekerFactory,
    ProfessionalFactory,
    random_pro_user_factory,
    random_user_kind_factory,
)
from tests.utils.testing import (
    create_fake_postcode,
    get_request,
    get_response_for_middlewaremixin,
    parse_response_to_soup,
    pretty_indented,
)


@pytest.fixture
def mocked_get_response_for_middlewaremixin(mocker):
    return mocker.Mock(wraps=get_response_for_middlewaremixin)


class TestItouCurrentOrganizationMiddleware:
    def _get_request(self, user):
        request = get_request(user, with_perms_middleware=False)
        # `ItouCurrentOrganizationMiddleware` uses `User.is_verified`,
        # which is set by needs `OtpMiddleware`
        OtpMiddleware(get_response_for_middlewaremixin)(request)
        return request

    def test_anonymous_user(self, mocked_get_response_for_middlewaremixin):
        request = self._get_request(AnonymousUser())
        with assertNumQueries(0):
            ItouCurrentOrganizationMiddleware(mocked_get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 1

    def test_job_seeker(self, mocked_get_response_for_middlewaremixin):
        request = self._get_request(JobSeekerFactory())
        with assertNumQueries(0):
            ItouCurrentOrganizationMiddleware(mocked_get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 1
        assert request.session.is_empty()

    def test_employer(self, mocked_get_response_for_middlewaremixin):
        company = CompanyMembershipFactory().company
        request = self._get_request(company.members.first())
        with assertNumQueries(
            3  # Retrieve user memberships
            + 1  # Check if siaes are active or in grace period
        ):
            ItouCurrentOrganizationMiddleware(mocked_get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 1
        # Session updated
        assert (
            request.session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY] == company.organization_switch_key
        )
        # Check new request attributes
        assert request.current_organization == company
        assert request.organizations == [company]
        assert request.is_current_organization_admin
        assert not request.from_authorized_prescriber

    def test_siae_no_member(self, mocked_get_response_for_middlewaremixin):
        request = self._get_request(ProfessionalFactory())
        with assertNumQueries(3):  # Retrieve user memberships
            response = ItouCurrentOrganizationMiddleware(get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 0
        assertRedirects(
            response,
            reverse("logout:warning", kwargs={"kind": "no_organization"}),
            fetch_redirect_response=False,
        )
        # Session untouched
        assert request.session.is_empty()

    def test_employer_multiple_memberships(self, mocked_get_response_for_middlewaremixin):
        company_1 = CompanyMembershipFactory(company__name="1", company__kind=CompanyKind.EI).company
        employer = company_1.members.first()
        company_2 = CompanyFactory(name="2", kind=CompanyKind.EI)
        company_2.members.add(employer)
        request = self._get_request(employer)

        with assertNumQueries(
            3  # Retrieve user memberships
            + 1  # Check if siaes are active or in grace period
        ):
            ItouCurrentOrganizationMiddleware(mocked_get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 1
        # Session updated
        assert (
            request.session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY]
            == company_1.organization_switch_key
        )
        # Check new request attributes
        assert request.current_organization == company_1
        assert request.organizations == [company_1, company_2]
        assert request.is_current_organization_admin
        assert not request.from_authorized_prescriber

    def test_employer_multiple_memberships_and_one_active(self, mocked_get_response_for_middlewaremixin):
        company_1 = CompanyMembershipFactory(company__name="1", company__kind=CompanyKind.EI).company
        employer = company_1.members.first()
        company_2 = CompanyFactory(name="2", kind=CompanyKind.EI)
        company_2.members.add(employer)
        request = self._get_request(employer)

        request.session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY] = company_2.organization_switch_key
        request.session.save()
        with assertNumQueries(
            3  # Retrieve user memberships
            + 1  # Check if siaes are active or in grace period
        ):
            ItouCurrentOrganizationMiddleware(mocked_get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 1
        # Session updated
        assert (
            request.session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY]
            == company_2.organization_switch_key
        )
        # Check new request attributes
        assert request.current_organization == company_2
        assert request.organizations == [company_1, company_2]
        assert not request.is_current_organization_admin
        assert not request.from_authorized_prescriber

    def test_employer_of_inactive_siae(self, mocked_get_response_for_middlewaremixin):
        request = self._get_request(
            CompanyMembershipFactory(company__subject_to_iae_rules=True, company__convention=None).user
        )
        with assertNumQueries(
            3  # Retrieve user memberships
            + 1  # Check if siaes are active or in grace period
        ):
            response = ItouCurrentOrganizationMiddleware(mocked_get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 0
        assertRedirects(
            response,
            reverse("logout:warning", kwargs={"kind": "no_organization"}),
            fetch_redirect_response=False,
        )
        # Session untouched
        assert request.session.is_empty()

    def test_employer_of_siae_in_grace_period(self, mocked_get_response_for_middlewaremixin):
        company = CompanyFactory(subject_to_iae_rules=True, convention__pending_grace_period=True)
        request = self._get_request(CompanyMembershipFactory(company=company).user)
        with assertNumQueries(
            3  # Retrieve user memberships
            + 1  # Check if siaes are active or in grace period
        ):
            ItouCurrentOrganizationMiddleware(mocked_get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 1
        # Session updated
        assert (
            request.session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY] == company.organization_switch_key
        )
        # Check new request attributes
        assert request.current_organization == company
        assert request.organizations == [company]
        assert request.is_current_organization_admin
        assert not request.from_authorized_prescriber

    def test_employer_of_siae_in_grace_period_and_active_siae(self, mocked_get_response_for_middlewaremixin):
        company = CompanyFactory(name="1", subject_to_iae_rules=True, convention__pending_grace_period=True)
        request = self._get_request(CompanyMembershipFactory(company=company).user)
        # OPCS ensures that the siae is active (since it is not subject to eligibility) and also that
        # the ordering based on kind will put it in second position for request.organizations
        active_company = CompanyMembershipFactory(
            user=request.user, company__kind=CompanyKind.OPCS, company__name="2"
        ).company
        with assertNumQueries(
            3  # Retrieve user memberships
            + 1  # Check if siaes are active or in grace period
        ):
            ItouCurrentOrganizationMiddleware(mocked_get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 1
        # Session updated
        assert (
            request.session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY]
            == active_company.organization_switch_key
        )
        # Check new request attributes
        assert request.current_organization == active_company
        assert request.organizations == [company, active_company]
        assert request.is_current_organization_admin
        assert not request.from_authorized_prescriber

    def test_prescriber_no_organization(self, mocked_get_response_for_middlewaremixin):
        request = self._get_request(ProfessionalFactory())
        with assertNumQueries(3):  # retrieve user memberships
            response = ItouCurrentOrganizationMiddleware(mocked_get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 0
        assertRedirects(
            response,
            reverse("logout:warning", kwargs={"kind": "no_organization"}),
            fetch_redirect_response=False,
        )
        # Session untouched
        assert request.session.is_empty()

    def test_prescriber_with_organization(self, mocked_get_response_for_middlewaremixin):
        organization = PrescriberOrganizationFactory(with_membership=True)
        request = self._get_request(organization.members.first())
        with assertNumQueries(3):  # retrieve user memberships
            ItouCurrentOrganizationMiddleware(mocked_get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 1
        # Session updated
        assert (
            request.session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY]
            == organization.organization_switch_key
        )
        # Check new request attributes
        assert request.current_organization == organization
        assert request.organizations == [organization]
        assert request.is_current_organization_admin
        assert not request.from_authorized_prescriber

    def test_prescriber_with_authorized_organization(self, mocked_get_response_for_middlewaremixin):
        organization = PrescriberOrganizationFactory(authorized=True, with_membership=True)
        request = self._get_request(organization.members.first())
        with assertNumQueries(3):  # retrieve user memberships
            ItouCurrentOrganizationMiddleware(mocked_get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 1
        # Session updated
        assert (
            request.session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY]
            == organization.organization_switch_key
        )
        # Check new request attributes
        assert request.current_organization == organization
        assert request.organizations == [organization]
        assert request.is_current_organization_admin
        assert request.from_authorized_prescriber

    def test_prescriber_with_multiple_memberships(self, mocked_get_response_for_middlewaremixin):
        organization1 = PrescriberOrganizationFactory(name="1", with_membership=True)
        prescriber = organization1.members.first()
        organization2 = PrescriberOrganizationFactory(name="2")
        organization2.members.add(prescriber)
        request = self._get_request(prescriber)
        with assertNumQueries(3):  # retrieve user memberships
            ItouCurrentOrganizationMiddleware(mocked_get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 1
        # Session updated
        assert (
            request.session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY]
            == organization1.organization_switch_key
        )
        # Check new request attributes
        assert request.current_organization == organization1
        assert request.organizations == [organization1, organization2]
        assert request.is_current_organization_admin
        assert not request.from_authorized_prescriber

    def test_prescriber_with_multiple_memberships_and_one_active(self, mocked_get_response_for_middlewaremixin):
        organization1 = PrescriberOrganizationFactory(name="1", with_membership=True)
        prescriber = organization1.members.first()
        organization2 = PrescriberOrganizationFactory(name="2")
        organization2.members.add(prescriber)
        request = self._get_request(prescriber)
        request.session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY] = organization2.organization_switch_key
        request.session.save()
        with assertNumQueries(3):  # retrieve user memberships
            ItouCurrentOrganizationMiddleware(mocked_get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 1
        # Session updated
        assert (
            request.session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY]
            == organization2.organization_switch_key
        )
        # Check new request attributes
        assert request.current_organization == organization2
        assert request.organizations == [organization1, organization2]
        assert not request.is_current_organization_admin
        assert not request.from_authorized_prescriber

    def test_prescriber_wrong_org_in_session(self, mocked_get_response_for_middlewaremixin):
        request = self._get_request(ProfessionalFactory())
        organization = PrescriberOrganizationFactory()
        request.session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY] = organization.organization_switch_key
        request.session.save()
        with assertNumQueries(3):  # retrieve user memberships
            response = ItouCurrentOrganizationMiddleware(mocked_get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 0
        assertRedirects(
            response,
            reverse("logout:warning", kwargs={"kind": "no_organization"}),
            fetch_redirect_response=False,
        )
        assert global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY not in request.session

    def test_prescriber_wrong_org_in_session_with_other_org(self, mocked_get_response_for_middlewaremixin):
        prescriber = ProfessionalFactory()
        request = self._get_request(prescriber)
        bad_organization = PrescriberOrganizationFactory()
        organization = PrescriberMembershipFactory(user=prescriber).organization

        request.session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY] = (
            bad_organization.organization_switch_key
        )
        request.session.save()
        with assertNumQueries(3):  # retrieve user memberships
            ItouCurrentOrganizationMiddleware(mocked_get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 1
        assert (
            request.session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY]
            == organization.organization_switch_key
        )

    def test_ft_prescriber_with_no_ft_organization(self, mocked_get_response_for_middlewaremixin):
        request = self._get_request(ProfessionalFactory(email="prenom.nom@francetravail.fr"))
        PrescriberOrganizationFactory(kind=PrescriberOrganizationKind.AFPA)
        with assertNumQueries(3):  # retrieve user memberships
            response = ItouCurrentOrganizationMiddleware(mocked_get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 0
        assertRedirects(
            response,
            reverse("logout:warning", kwargs={"kind": "ft_no_ft_organization"}),
            fetch_redirect_response=False,
        )
        # Session untouched
        assert request.session.is_empty()
        # Check new request attributes
        assert request.current_organization is None
        assert request.organizations == []
        assert not request.is_current_organization_admin
        assert not request.from_authorized_prescriber

    def test_labor_inspector_admin_member(self, mocked_get_response_for_middlewaremixin):
        institution = InstitutionFactory(with_membership=True)
        request = self._get_request(institution.members.first())
        with assertNumQueries(3):  # retrieve user memberships
            ItouCurrentOrganizationMiddleware(mocked_get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 1
        # Session updated
        assert (
            request.session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY]
            == institution.organization_switch_key
        )
        # Check new request attributes
        assert request.current_organization == institution
        assert request.organizations == [institution]
        assert request.is_current_organization_admin
        assert not request.from_authorized_prescriber

    def test_labor_inspector_member_of_2_institutions(self, mocked_get_response_for_middlewaremixin):
        institution1 = InstitutionFactory(name="1", department="01", with_membership=True)
        labor_inspector = institution1.members.first()
        institution2 = InstitutionMembershipFactory(
            is_admin=False, user=labor_inspector, institution__name="2", institution__department="02"
        ).institution
        request = self._get_request(labor_inspector)
        request.session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY] = institution2.organization_switch_key
        request.session.save()
        with assertNumQueries(3):  # retrieve user memberships
            ItouCurrentOrganizationMiddleware(mocked_get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 1
        # Session untouched
        assert (
            request.session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY]
            == institution2.organization_switch_key
        )
        # Check new request attributes
        assert request.current_organization == institution2
        assert request.organizations == [institution1, institution2]
        assert not request.is_current_organization_admin
        assert not request.from_authorized_prescriber

    def test_labor_inspector_no_member(self, mocked_get_response_for_middlewaremixin):
        request = self._get_request(ProfessionalFactory())
        with assertNumQueries(3):  # retrieve user memberships
            response = ItouCurrentOrganizationMiddleware(mocked_get_response_for_middlewaremixin)(request)
        assert mocked_get_response_for_middlewaremixin.call_count == 0
        assertRedirects(
            response,
            reverse("logout:warning", kwargs={"kind": "no_organization"}),
            fetch_redirect_response=False,
        )
        # Session untouched
        assert request.session.is_empty()
        # Check new request attributes
        assert request.current_organization is None
        assert request.organizations == []
        assert not request.is_current_organization_admin
        assert not request.from_authorized_prescriber


def test_logout_as_siae_multiple_memberships(client):
    company_1 = CompanyFactory(name="1st siae", with_membership=True)
    user = company_1.members.first()
    assert company_1.has_admin(user)

    company_2 = CompanyFactory(name="2nd siae")
    company_2.members.add(user)
    assert not company_2.has_admin(user)

    client.force_login(user)
    # Select the 1st SIAE as current one
    session = client.session
    session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY] = company_1.organization_switch_key
    session.save()

    response = client.get(reverse("account_logout"))
    assert (
        client.session.get(global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY) == company_1.organization_switch_key
    )
    # The dropdown to switch to the 2nd SIAE is available on logout screen
    assertContains(response, company_2.name)


def test_logout_as_labor_inspector_multiple_institutions(client):
    institution1 = InstitutionFactory(name="1st institution", department="01", with_membership=True)
    user = institution1.members.first()
    institution2 = InstitutionFactory(name="2nd institution", department="02")
    institution2.members.add(user)

    client.force_login(user)
    # Select the 1st institution as current
    session = client.session
    session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY] = institution1.organization_switch_key
    session.save()

    response = client.get(reverse("account_logout"))
    # The dropdown to switch to the 2nd SIAE is available on logout screen
    assertContains(response, institution2.name)


class TestUtilsValidators:
    def test_validate_alphanumeric(self):
        with pytest.raises(ValidationError):
            alphanumeric("1245a_89871")
        alphanumeric("6201Z")

    def test_validate_code_safir(self):
        with pytest.raises(ValidationError):
            validate_code_safir("1a3v5")
        with pytest.raises(ValidationError):
            validate_code_safir("123456")
        alphanumeric("12345")

    def test_validate_naf(self):
        with pytest.raises(ValidationError):
            validate_naf("1")
        with pytest.raises(ValidationError):
            validate_naf("12254")
        with pytest.raises(ValidationError):
            validate_naf("abcde")
        with pytest.raises(ValidationError):
            validate_naf("1245789871")
        validate_naf("6201Z")

    def test_validate_siren(self):
        with pytest.raises(ValidationError):
            validate_siren("12000015")
        with pytest.raises(ValidationError):
            validate_siren("1200001531")
        with pytest.raises(ValidationError):
            validate_siren("12000015a")
        with pytest.raises(ValidationError):
            validate_siren("azertyqwe")
        validate_siren("120000153")

    def test_validate_siret(self):
        with pytest.raises(ValidationError):
            validate_siret("1200001530001")
        with pytest.raises(ValidationError):
            validate_siret("120000153000111")
        with pytest.raises(ValidationError):
            validate_siret("1200001530001a")
        with pytest.raises(ValidationError):
            validate_siret("azertyqwerty")
        validate_siret("12000015300011")

    def test_validate_post_code(self):
        with pytest.raises(ValidationError):
            validate_post_code("")
        with pytest.raises(ValidationError):
            validate_post_code("1234")
        with pytest.raises(ValidationError):
            validate_post_code("123456")
        with pytest.raises(ValidationError):
            validate_post_code("1234X")
        validate_post_code("12345")

    def test_validate_pole_emploi_id(self):
        with pytest.raises(ValidationError, match="Le format de l’identifiant France Travail est invalide."):
            validate_pole_emploi_id("A2345678")
        with pytest.raises(ValidationError, match="Le format de l’identifiant France Travail est invalide."):
            validate_pole_emploi_id("1234")
        with pytest.raises(ValidationError, match="Le format de l’identifiant France Travail est invalide."):
            validate_pole_emploi_id("123412345654")
        with pytest.raises(ValidationError, match="Le format de l’identifiant France Travail est invalide."):
            validate_pole_emploi_id("A234567E")
        with pytest.raises(
            ValidationError, match="L’identifiant France Travail ne doit pas contenir de caractères spéciaux."
        ):
            validate_pole_emploi_id("1234567È")
        validate_pole_emploi_id("12345678")
        validate_pole_emploi_id("1234567E")

    def test_validate_france_travail_id_new_format(self):
        message = "L'identifiant France Travail doit être composé de 11 chiffres."
        # Only the 11-digit "national" format is accepted, the 8-char legacy
        # format used by `validate_pole_emploi_id` is rejected on purpose
        validate_france_travail_id_new_format("12345678901")
        with pytest.raises(ValidationError, match=message):
            validate_france_travail_id_new_format("1234567890")  # too short
        with pytest.raises(ValidationError, match=message):
            validate_france_travail_id_new_format("123456789012")  # too long
        with pytest.raises(ValidationError, match=message):
            validate_france_travail_id_new_format("1234567890A")  # contains a letter
        with pytest.raises(ValidationError, match=message):
            validate_france_travail_id_new_format("1234567E")  # legacy 8-char format is no longer valid here

    def test_validate_birthdate(self):
        # Min.
        min_date = timezone.localdate() - relativedelta(years=100)
        with pytest.raises(ValidationError):
            validate_birthdate(min_date - datetime.timedelta(days=1))
        validate_birthdate(min_date)
        # Max.
        max_date = timezone.localdate() - relativedelta(years=16)
        with pytest.raises(ValidationError):
            validate_birthdate(max_date + datetime.timedelta(days=1))
        with pytest.raises(ValidationError):
            validate_birthdate(max_date + datetime.timedelta(days=365))
        with pytest.raises(ValidationError):
            validate_birthdate(max_date)
        validate_birthdate(max_date - datetime.timedelta(days=3600))

    def test_validate_nir(self):
        # Valid number
        validate_nir("141068078200557")
        # Corse-du-Sud in lower case.
        validate_nir("141062a78200555")
        # Haute-Corse
        validate_nir("141062B78200582")
        # Valid number with fictitious month
        validate_nir("141208078200587")
        # Valid number starting with 3
        validate_nir("341068078200554")
        with pytest.raises(ValidationError):
            validate_nir("123456789")
        with pytest.raises(ValidationError):
            validate_nir("141068078200557123")
        # Should start with 1, 2, 3, 4, 7, 8.
        with pytest.raises(ValidationError):
            validate_nir("941208078200575")
        # Third group should be between 0 and 12.
        with pytest.raises(ValidationError):
            validate_nir("141208078200557")
        # Last group should validate the first 13 characters.
        with pytest.raises(ValidationError):
            validate_nir("141068078200520")

    def test_validate_ntt(self):
        # Valid number
        validate_ntt("112345678901")
        validate_ntt("1123456789JohnDoe")
        with pytest.raises(ValidationError):
            validate_ntt("1" * 10)  # Too short
        with pytest.raises(ValidationError):
            validate_ntt("1" * 41)  # Too long
        with pytest.raises(ValidationError):
            validate_ntt(f"{random.randint(3, 9)}12345678901")  # Should start with 1 or 2
        with pytest.raises(ValidationError):
            validate_ntt("123456aBc01")  # Letters in SIREN part

    def test_validate_af_number(self):
        # Dubious values.
        with pytest.raises(ValidationError):
            validate_af_number("")
        with pytest.raises(ValidationError):
            validate_af_number(None)

        # Missing or incorrect suffix (should be A0M0 or alike).
        with pytest.raises(ValidationError):
            validate_af_number("ACI063170007")
        with pytest.raises(ValidationError):
            validate_af_number("ACI063170007Z1Z1")

        # Missing digit.
        with pytest.raises(ValidationError):
            validate_af_number("EI08018002A1M1")
        with pytest.raises(ValidationError):
            validate_af_number("AI08816001A1M1")

        # Correct values.
        validate_af_number("ACI063170007A0M0")
        validate_af_number("ACI063170007A0M1")
        validate_af_number("ACI063170007A1M1")
        validate_af_number("EI080180002A1M1")
        validate_af_number("EI59V182019A1M1")
        validate_af_number("AI088160001A1M1")
        validate_af_number("ETTI080180002A1M1")
        validate_af_number("ETTI59L181001A1M1")

    def test_validate_html(self):
        validate_html("<h1>I'm valid!</h1>")
        with pytest.raises(ValidationError):
            validate_html("<div>Oops! Someone forgot to close me...")

        with pytest.raises(ValidationError):
            validate_html("<script>$('.green');</script>")


class TestUtilsTemplateTags:
    def test_url_add_query(self):
        """Test `url_add_query` template tag."""

        base_url = "https://emplois.inclusion.beta.gouv.fr"
        # Full URL.
        context = {"url": f"{base_url}/siae/search?distance=100&city=aubervilliers-93&page=55&page=1"}
        template = Template("{% load url_add_query %}{% url_add_query url page=2 %}")
        out = template.render(Context(context))
        expected = f"{base_url}/siae/search?distance=100&amp;city=aubervilliers-93&amp;page=2"
        assert out == expected

        # Relative URL.
        context = {"url": "/siae/search?distance=50&city=metz-57"}
        template = Template("{% load url_add_query %}{% url_add_query url page=22 %}")
        out = template.render(Context(context))
        expected = "/siae/search?distance=50&amp;city=metz-57&amp;page=22"
        assert out == expected

        # Empty URL.
        context = {"url": ""}
        template = Template("{% load url_add_query %}{% url_add_query url page=1 %}")
        out = template.render(Context(context))
        expected = "?page=1"
        assert out == expected

        # Empty or None parameters
        context = {"url": "/company/10/card"}
        template_empty = Template("{% load url_add_query %}{% url_add_query url job_seeker=job_seeker|default:'' %}")
        out_empty = template_empty.render(Context(context))
        template_none = Template("{% load url_add_query %}{% url_add_query url job_seeker=job_seeker|default:None %}")
        out_none = template_none.render(Context(context))
        expected = "/company/10/card"
        assert out_empty == expected
        assert out_none == expected

    def test_redirection_url(self):
        base_url = reverse("dashboard:index")
        redirect_field_value = reverse("search:home")

        # Redirection value.
        context = {"redirect_field_value": redirect_field_value}
        template = Template(
            """
            {% load redirection_fields %}
            {% url "dashboard:index" %}{% redirection_url value=redirect_field_value %}
        """
        )
        out = template.render(Context(context)).strip()
        expected = base_url + f"?next={redirect_field_value}"
        assert out == expected

        # No redirection value.
        template = Template(
            """
            {% load redirection_fields %}
            {% url "dashboard:index" %}{% redirection_url value=redirect_field_value|default:"" %}
        """
        )
        out = template.render(Context()).strip()
        expected = base_url
        assert out == expected

    def test_redirection_input_field(self):
        name = "next"
        value = reverse("search:home")
        template = Template(
            """
            {% load redirection_fields %}
            {% redirection_input_field value=redirect_field_value %}
            """
        )
        context = {"redirect_field_value": value}
        out = template.render(Context(context)).strip()
        expected = f'<input type="hidden" name="{name}" value="{value}">'
        assert out == expected

    def test_redirection_input_field_escapes_value(self):
        value = '<script>alert("XSS");</script>'
        context = {"redirect_field_value": value}
        template = Template(
            """
            {% load redirection_fields %}
            {% redirection_input_field value=redirect_field_value %}
            """
        )
        out = template.render(Context(context)).strip()
        expected = '<input type="hidden" name="next" value="&lt;script&gt;alert(&quot;XSS&quot;);&lt;/script&gt;">'
        assert out == expected

    def test_redirection_input_field_no_redirection(self):
        template = Template(
            """
            {% load redirection_fields %}
            {% redirection_input_field value=redirect_field_value|default:"" %}
            """
        )
        assert template.render(Context({})).strip() == ""

    def test_pluralizefr(self):
        """Test `pluralizefr` template tag."""
        template = Template("{% load str_filters %}résultat{{ counter|pluralizefr }}")
        out = template.render(Context({"counter": 0}))
        assert out == "résultat"
        out = template.render(Context({"counter": 1}))
        assert out == "résultat"
        out = template.render(Context({"counter": 10}))
        assert out == "résultats"

        template = Template('{% load str_filters %}hibou{{ counter|pluralizefr:"x" }}')
        out = template.render(Context({"counter": 0}))
        assert out == "hibou"
        out = template.render(Context({"counter": 1}))
        assert out == "hibou"
        out = template.render(Context({"counter": 10}))
        assert out == "hiboux"

        template = Template('{% load str_filters %}{{ counter|pluralizefr:"grand hibou,grands hiboux" }}')
        out = template.render(Context({"counter": 0}))
        assert out == "grand hibou"
        out = template.render(Context({"counter": 1}))
        assert out == "grand hibou"
        out = template.render(Context({"counter": 10}))
        assert out == "grands hiboux"

    def test_mask_unless(self):
        template = Template("""{% load str_filters %}{{ value|mask_unless:predicate }}""")

        assert template.render(Context({"value": "Firstname Lastname", "predicate": True})) == "Firstname Lastname"
        assert template.render(Context({"value": "Firstname Lastname", "predicate": False})) == "F… L…"
        assert template.render(Context({"value": "Firstname Middlename Lastname", "predicate": False})) == "F… M… L…"
        assert (
            template.render(Context({"value": "Firstname Middlename Lastname1-Lastname2", "predicate": False}))
            == "F… M… L…"
        )
        assert (
            template.render(Context({"value": " Firstname  Middlename   Lastname ", "predicate": False})) == "F… M… L…"
        )
        assert (
            template.render(Context({"value": "\tFirstname\t\tMiddlename\tLastname\t\t", "predicate": False}))
            == "F… M… L…"
        )

    def test_shorten(self):
        text = (
            "Lorem ipsum dolor sit amet, consectetur adipiscing elit, "
            "sed do eiusmod tempor incididunt ut labore et dolore magna aliqua."
        )
        template = Template("""{% load str_filters %}{{ value|shorten:length }}""")

        assert template.render(Context({"value": text, "length": 25})) == "Lorem ipsum dolor sit …"
        assert (
            template.render(Context({"value": text, "length": 60}))
            == "Lorem ipsum dolor sit amet, consectetur adipiscing elit, …"
        )
        assert template.render(Context({"value": text, "length": len(text)})) == text

    def test_tally_url_custom_template_tag(self, settings):
        settings.TALLY_URL = "https://foobar"
        test_id = 1234
        context = {
            "test_id": test_id,
        }
        template = Template("{% load support %}url:{% tally_form_url 'abcde' pk=test_id hard='coded'%}")
        out = template.render(Context(context))

        assert f"url:{get_tally_form_url('abcde', pk=test_id, hard='coded')}" == out

    def test_default_if_invalid(self):
        template = Template("""{% load default_if_invalid %}{{ value|default_if_invalid:default }}""")
        assert template.render(Context({"value": "foo", "default": "bar"})) == "foo"
        assert template.render(Context({"value": None, "default": "bar"})) == "None"
        assert template.render(Context({"value": False, "default": "bar"})) == "False"

        assert template.render(Context({"default": "bar"})) == "bar"
        assert template.render(Context({"value": "", "default": "bar"})) == "bar"


class TestUtilsTemplateFilters:
    def test_format_phone(self):
        """Test `format_phone` template filter."""
        assert format_filters.format_phone("") == ""
        assert format_filters.format_phone("0102030405") == "01 02 03 04 05"
        assert format_filters.format_phone("+33612345678") == "06 12 34 56 78"
        assert format_filters.format_phone("+33 6 12 34 56 78") == "06 12 34 56 78"

    def test_get_dict_item(self):
        """Test `get_dict_item` template filter."""
        my_dict = {"key1": "value1", "key2": "value2"}
        assert dict_filters.get_dict_item(my_dict, "key1") == "value1"
        assert dict_filters.get_dict_item(my_dict, "key2") == "value2"

    def test_format_siret(self):
        # Don't format invalid SIRET
        assert format_filters.format_siret("1234") == "1234"
        assert format_filters.format_siret(None) == "None"
        # SIREN
        assert format_filters.format_siret("123456789") == "123 456 789"
        # SIRET
        assert format_filters.format_siret("12345678912345") == "123 456 789 12345"

    def test_format_nir(self, subtests):
        test_cases = [
            (
                "141068078200557",
                '<span>1</span><span class="ms-1">41</span><span class="ms-1">06</span>'
                '<span class="ms-1">80</span><span class="ms-1">782</span><span class="ms-1">005</span>'
                '<span class="ms-1">57</span>',
            ),
            (
                " 1 41 06 80 782 005 57",
                '<span>1</span><span class="ms-1">41</span><span class="ms-1">06</span>'
                '<span class="ms-1">80</span><span class="ms-1">782</span><span class="ms-1">005</span>'
                '<span class="ms-1">57</span>',
            ),
            ("", ""),
            ("12345678910", "12345678910"),
            (
                " 4 41 06 80 782 005 04",
                '<span>4</span><span class="ms-1">41</span><span class="ms-1">06</span>'
                '<span class="ms-1">80</span><span class="ms-1">782</span><span class="ms-1">005</span>'
                '<span class="ms-1">04</span>',
            ),
            (
                "741068078200548",
                '<span>7</span><span class="ms-1">41</span><span class="ms-1">06</span>'
                '<span class="ms-1">80</span><span class="ms-1">782</span><span class="ms-1">005</span>'
                '<span class="ms-1">48</span>',
            ),
        ]
        for nir, expected in test_cases:
            with subtests.test(nir):
                assert format_filters.format_nir(nir) == expected

    def test_format_approval_number(self, subtests):
        test_cases = [
            ("", ""),
            ("XXXXX3500001", '<span>XXXXX</span><span class="ms-1">35</span><span class="ms-1">00001</span>'),
            # Actual formatting does not really matter, just verify it does not crash.
            ("foo", '<span>foo</span><span class="ms-1"></span><span class="ms-1"></span>'),
        ]
        for number, expected in test_cases:
            with subtests.test(number):
                assert format_filters.format_approval_number(number) == expected

    @pytest.mark.parametrize(
        "value,non_filled_text,expected",
        [
            (42, None, "<strong>42</strong>"),
            ("Martine", None, "<strong>Martine</strong>"),
            ("", None, '<i class="text-disabled">Non renseigné</i>'),
            (None, None, '<i class="text-disabled">Non renseigné</i>'),
            (0, None, "<strong>0</strong>"),
            ("", "Non disponible", '<i class="text-disabled">Non disponible</i>'),
            (None, "Non disponible", '<i class="text-disabled">Non disponible</i>'),
        ],
    )
    def test_strong_or_disabled_non_filled(self, value, non_filled_text, expected):
        kwargs = {"non_filled_text": non_filled_text} if non_filled_text is not None else {}
        assert format_filters.strong_or_disabled_non_filled(value, **kwargs) == expected


class TestUtilsUrls:
    def test_get_safe_url(self):
        """Test `urls.get_safe_url()`."""

        request = RequestFactory().get("/?next=/siae/search%3Fdistance%3D100%26city%3Dstrasbourg-67")
        url = get_safe_url(request, "next")
        expected = "/siae/search?distance=100&city=strasbourg-67"
        assert url == expected

        request = RequestFactory().post("/", data={"next": "/siae/search?distance=100&city=strasbourg-67"})
        url = get_safe_url(request, "next")
        expected = "/siae/search?distance=100&city=strasbourg-67"
        assert url == expected

        request = RequestFactory().get("/?next=https://evil.com/siae/search")
        url = get_safe_url(request, "next")
        expected = None
        assert url == expected

        request = RequestFactory().post("/", data={"next": "https://evil.com"})
        url = get_safe_url(request, "next", fallback_url="/fallback")
        expected = "/fallback"
        assert url == expected

        request = RequestFactory().post("/", data={"next": "/\t\n//example.com"})
        url = get_safe_url(request, "next")
        expected = "/%09%0A//example.com"
        assert url == expected

    def test_get_absolute_url(self):
        url = get_absolute_url()
        assert f"{settings.ITOU_PROTOCOL}://{settings.ITOU_FQDN}/" == url

        # With path
        path = "awesome/team/"
        url = get_absolute_url(path)
        assert f"{settings.ITOU_PROTOCOL}://{settings.ITOU_FQDN}/{path}" == url

        # Escape first slash
        path = "/awesome/team/"
        url = get_absolute_url(path)
        assert f"{settings.ITOU_PROTOCOL}://{settings.ITOU_FQDN}/awesome/team/" == url

    def test_get_external_link_markup(self):
        url = "https://emplois.inclusion.beta.gouv.fr"
        text = "Lien vers une ressource externe"
        expected = (
            f'<a href="{url}" rel="noopener" target="_blank" class="has-external-link" '
            f'aria-label="Ouverture dans un nouvel onglet">{text}</a>'
        )
        assert get_external_link_markup(url=url, text=text) == expected


@pytest.mark.parametrize(
    "url,expected_value",
    [
        ("https://domain.com/hey_there?channel=map_conseiller", "map_conseiller"),
        ("https://domain.com/hey_there?channel=", ""),
        ("https://domain.com/hey_there", None),
        ("https://[::1/", None),
        ("that-is-not-a-url", None),
        ("12345", None),
    ],
)
def test_get_url_param_value(url, expected_value):
    assert get_url_param_value(url, "channel") == expected_value


class MockedCompanySignupTokenGenerator(CompanySignupTokenGenerator):
    def __init__(self, now):
        self._now_val = now

    def _now(self):
        return self._now_val


class TestCompanySignupTokenGenerator:
    def test_make_token(self):
        company = CompanyFactory()
        p0 = CompanySignupTokenGenerator()
        tk1 = p0.make_token(company)
        assert p0.check_token(tk1, company=company) is True

    def test_10265(self):
        """
        The token generated for a siae created in the same request
        will work correctly.
        """
        company = CompanyFactory(email="itou@example.com")
        siae_reload = Company.objects.get(email="itou@example.com")
        p0 = MockedCompanySignupTokenGenerator(datetime.datetime.now())
        tk1 = p0.make_token(company)
        tk2 = p0.make_token(siae_reload)
        assert tk1 == tk2

    def test_timeout(self):
        """The token is valid after n seconds, but no greater."""
        # Uses a mocked version of CompanySignupTokenGenerator so we can change
        # the value of 'now'.
        company = CompanyFactory()
        p0 = CompanySignupTokenGenerator()
        tk1 = p0.make_token(company)
        p1 = MockedCompanySignupTokenGenerator(
            datetime.datetime.now() + datetime.timedelta(seconds=(CompanySignupTokenGenerator.timeout - 1))
        )
        assert p1.check_token(tk1, company=company) is True
        p2 = MockedCompanySignupTokenGenerator(
            datetime.datetime.now() + datetime.timedelta(seconds=(CompanySignupTokenGenerator.timeout + 1))
        )
        assert p2.check_token(tk1, company=company) is False

    def test_check_token_with_nonexistent_token_and_user(self):
        company = CompanyFactory()
        p0 = CompanySignupTokenGenerator()
        tk1 = p0.make_token(company)
        assert p0.check_token(tk1, company=None) is False
        assert p0.check_token(None, company=company) is False
        assert p0.check_token(tk1, company=company) is True

    def test_any_new_signup_invalidates_past_token(self):
        """
        Tokens are based on siae.members.count() so that
        any new signup invalidates past tokens.
        """
        company = CompanyFactory()
        p0 = CompanySignupTokenGenerator()
        tk1 = p0.make_token(company)
        assert p0.check_token(tk1, company=company) is True
        user = User(kind=UserKind.PROFESSIONAL)
        user.save()
        membership = CompanyMembership()
        membership.user = user
        membership.company = company
        membership.save()
        assert p0.check_token(tk1, company=company) is False


class TestCnilCompositionPasswordValidator:
    def test_validate(self):
        # Good passwords.

        # lower + upper + special char
        assert CnilCompositionPasswordValidator().validate("!*pAssWOrD") is None
        # lower + upper + digit
        assert CnilCompositionPasswordValidator().validate("MYp4ssW0rD") is None
        # lower + upper + digit + special char
        assert CnilCompositionPasswordValidator().validate("M+p4ssW0rD") is None

        # Wrong passwords.

        expected_error = CnilCompositionPasswordValidator.HELP_MSG

        with pytest.raises(ValidationError) as error:
            # Only lower + upper
            CnilCompositionPasswordValidator().validate("MYpAssWOrD")
        assert error.value.messages == [expected_error]
        assert error.value.error_list[0].code == "cnil_composition"

        with pytest.raises(ValidationError) as error:
            # Only lower + digit
            CnilCompositionPasswordValidator().validate("myp4ssw0rd")
        assert error.value.messages == [expected_error]
        assert error.value.error_list[0].code == "cnil_composition"

    def test_help_text(self):
        assert CnilCompositionPasswordValidator().get_help_text() == CnilCompositionPasswordValidator.HELP_MSG


def test_add_support_remark_to_suspension(client):
    today = timezone.localdate()
    job_app = JobApplicationFactory(sent_by_prescriber_alone=True, with_approval=True)
    approval = job_app.approval

    suspension = SuspensionFactory(
        approval=approval,
        start_at=today,
        end_at=today + relativedelta(months=2),
        reason=Suspension.Reason.BROKEN_CONTRACT.value,
    )

    url = reverse("admin:approvals_suspension_change", args=[suspension.pk])

    # Not enough perms.
    user = ProfessionalFactory()
    client.force_login(user)
    response = client.get(url)
    assert response.status_code == 302

    # Add needed perms
    user = ItouStaffFactory()
    client.force_login(user)
    suspension_content_type = ContentType.objects.get_for_model(Suspension)
    permission = Permission.objects.get(content_type=suspension_content_type, codename="change_suspension")
    user.user_permissions.add(permission)
    remark_content_type = ContentType.objects.get_for_model(PkSupportRemark)
    permission = Permission.objects.get(content_type=remark_content_type, codename="view_pksupportremark")
    user.user_permissions.add(permission)
    permission = Permission.objects.get(content_type=remark_content_type, codename="add_pksupportremark")
    user.user_permissions.add(permission)

    # With good perms.
    response = client.get(url)
    assert response.status_code == 200

    fake = fk(locale="fr_FR")
    fake_remark = fake.sentence()

    # Get initial data for suspension form. Empty (i.e. `None`) foreign keys cannot be encoded as POST data.
    post_data = {key: value for key, value in response.context["adminform"].form.initial.items() if value is not None}

    # Compose manually dict for remark inlines fields because context doesn't provide it easily
    post_data.update(
        {
            "utils-pksupportremark-content_type-object_id-TOTAL_FORMS": "1",
            "utils-pksupportremark-content_type-object_id-INITIAL_FORMS": "0",
            "utils-pksupportremark-content_type-object_id-MIN_NUM_FORMS": "0",
            "utils-pksupportremark-content_type-object_id-MAX_NUM_FORMS": "1",
            "utils-pksupportremark-content_type-object_id-0-remark": fake_remark,
            "utils-pksupportremark-content_type-object_id-0-id": "",
            "utils-pksupportremark-content_type-object_id-__prefix__-remark": "",
            "utils-pksupportremark-content_type-object_id-__prefix__-id": "",
            "_save": "Enregistrer",
        }
    )
    client.post(url, data=post_data)

    # Is the remark created ?
    remark = PkSupportRemark.objects.filter(content_type=suspension_content_type, object_id=suspension.pk).first()
    assert remark.remark == fake_remark

    # Is the remark displayed in admin change form ?
    response = client.get(url)
    assertContains(response, escape(fake_remark))


class TestSessionNamespace:
    def _get_session_store(self):
        return importlib.import_module(settings.SESSION_ENGINE).SessionStore()

    def test_magic_method(self):
        session = self._get_session_store()
        ns_name = faker.Faker().word()

        # __contains__ + __repr__
        for value_to_test in [{}, [], (), set()]:
            ns = itou.utils.session.SessionNamespace.create(session, "test_session", value_to_test)
            session[f"{ns_name}_session_kind"] = "test_session"
            assert "unknown" not in ns
            assert repr(ns) == f"<SessionNamespace({value_to_test!r})>"

        for value_to_test in [{"value": "42"}, ["value"], ("value",), {"value"}]:
            ns = itou.utils.session.SessionNamespace.create(session, "test_session", value_to_test)
            session[f"{ns_name}_session_kind"] = "test_session"
            assert "value" in ns
            assert repr(ns) == f"<SessionNamespace({value_to_test!r})>"

    def test_api_method(self):
        session = self._get_session_store()
        ns = itou.utils.session.SessionNamespace.create(session, "test_session", {"key": "value"})
        assert ns.name in session
        assert session[ns.name] == {"key": "value"}

        # .get()
        assert ns.get("key") == "value"
        assert ns.get("not_existing_key", None) is None
        assert ns.get("not_existing_key") is ns.NOT_SET
        assert not ns.get("not_existing_key")

        # .set()
        ns.set("key2", "value2")
        assert ns.get("key2") == "value2"
        assert session[ns.name] == {"key": "value", "key2": "value2"}

        # .update()
        ns.update({"key3": "value3"})
        assert ns.get("key3") == "value3"
        assert session[ns.name] == {"key": "value", "key2": "value2", "key3": "value3"}

        ns.update({"key": "other_value"})
        assert ns.get("key") == "other_value"
        assert session[ns.name] == {"key": "other_value", "key2": "value2", "key3": "value3"}

        # .as_dict()
        assert ns.as_dict() == {"key": "other_value", "key2": "value2", "key3": "value3"}

        # .delete()
        ns.delete()
        assert ns.name not in session

    def test_class_method(self):
        session = self._get_session_store()

        # .create_namespace()
        ns = itou.utils.session.SessionNamespace.create(session, "test_session", {})
        assert isinstance(ns, itou.utils.session.SessionNamespace)
        assert str(uuid.UUID(ns.name)) == ns.name
        assert session[ns.name] == {}
        assert ns.name in session

        # .create_namespace() with data
        ns = itou.utils.session.SessionNamespace.create(
            session,
            "test_session",
            data={"content": "a nice content"},
        )
        assert isinstance(ns, itou.utils.session.SessionNamespace)
        assert str(uuid.UUID(ns.name)) == ns.name
        assert ns.name in session
        assert session[ns.name] == {"content": "a nice content"}

    def test_load_polluted_session(self):
        session = self._get_session_store()
        ns = itou.utils.session.SessionNamespace.create(session, "test_session_kind", {})
        with pytest.raises(itou.utils.session.SessionNamespaceInvalidKind):
            itou.utils.session.SessionNamespace(session, "other_session_kind", ns.name)


class TestJSON:
    SYMMETRIC_CONVERSION = [
        (None, "null"),
        (False, "false"),
        (True, "true"),
        (42, "42"),
        (3.14, "3.14"),
        ("value", '"value"'),
        ([1, "2", None, True, False], '[1, "2", null, true, false]'),
        ({"key": "value"}, '{"key": "value"}'),
        (datetime.time(), '{"__type__": "datetime.time", "value": "00:00:00"}'),
        (datetime.date(2001, 1, 1), '{"__type__": "datetime.date", "value": "2001-01-01"}'),
        (datetime.datetime(2001, 1, 1), '{"__type__": "datetime.datetime", "value": "2001-01-01T00:00:00"}'),
        (
            datetime.datetime(2001, 1, 1, tzinfo=datetime.UTC),
            '{"__type__": "datetime.datetime", "value": "2001-01-01T00:00:00+00:00"}',
        ),
        (datetime.timedelta(), '{"__type__": "datetime.timedelta", "value": "P0DT00H00M00S"}'),
        (decimal.Decimal("-inf"), '{"__type__": "decimal.Decimal", "value": "-Infinity"}'),
        (
            uuid.UUID("fc8495d2-a7ea-44d9-b858-b88413a6f849"),
            '{"__type__": "uuid.UUID", "value": "fc8495d2-a7ea-44d9-b858-b88413a6f849"}',
        ),
    ]

    ASYMMETRIC_CONVERSION = [
        ((1, "2", None, True, False), '[1, "2", null, true, false]', [1, "2", None, True, False]),
    ]

    def test_encoder(self):
        dumps = functools.partial(json.dumps, cls=itou.utils.json.JSONEncoder)

        for obj, expected in self.SYMMETRIC_CONVERSION:
            assert dumps(obj) == expected

        for obj, expected, *_ in self.ASYMMETRIC_CONVERSION:
            assert dumps(obj) == expected

        model_object = JobSeekerFactory()
        assert dumps(model_object) == str(model_object.pk)

    def test_decode(self):
        loads = functools.partial(json.loads, cls=itou.utils.json.JSONDecoder)

        for expected, s in self.SYMMETRIC_CONVERSION:
            assert loads(s) == expected

        for *_, s, expected in self.ASYMMETRIC_CONVERSION:
            assert loads(s) == expected


class TestPaginator:
    def test_paginator_unique_page(self):
        object_list = range(10)
        paginator = pagination.ItouPaginator(object_list, 10)
        page = paginator.get_page(1)
        assert not page.display_pager

    def test_paginator_multiple_pages(self):
        object_list = range(100)
        paginator = pagination.ItouPaginator(object_list, 5)
        page = paginator.get_page(10)
        assert page.display_pager
        assert page.pages_to_display == range(5, 16)

    def test_pager_unique_page(self):
        object_list = range(10)
        pager = pagination.pager(object_list, 10)
        assert not pager.display_pager

    def test_pager_multiple_pages(self):
        object_list = range(100)
        pager = pagination.pager(object_list, 10, items_per_page=5)
        assert pager.display_pager
        assert pager.pages_to_display == range(5, 16)

    @pytest.mark.parametrize(
        "number,expected",
        [
            (2, 2),
            ("2", 2),
            (None, 1),
            ("abc", 1),
            (3.14, 1),
            (0, 4),
            (5, 4),
            (999, 4),
        ],
    )
    def test_paginator_lenient_page(self, number, expected):
        paginator = pagination.ItouPaginator(range(20), 5)
        assert paginator.page(number).number == expected

    def test_paginator_lenient_page_empty(self):
        paginator = pagination.ItouPaginator([], 5)
        assert paginator.page(3).number == 1


def test_yield_sync_diff():
    # NOTE(vperron): not ideal, since I'm using models from a different Django app.
    # But I'm not sure that for such a simple utility function, I should really create a model
    # dedicated to it in the tests... at least lazy import it to avoid circular imports for the
    # longest possible time. Also choose a very simple model.
    from itou.jobs.models import Rome

    # test trivial case
    items = list(
        yield_sync_diff(
            [],
            "key",
            Rome.objects.all(),
            "code",
            [("label", "name")],
        )
    )
    assert items == [
        DiffItem(
            key=None,
            kind=DiffItemKind.SUMMARY,
            label="count=0 label=Rome had the same key in collection and queryset",
            raw=None,
            db_obj=None,
        ),
        DiffItem(
            key=None, kind=DiffItemKind.SUMMARY, label="count=0 label=Rome added by collection", raw=None, db_obj=None
        ),
        DiffItem(
            key=None,
            kind=DiffItemKind.SUMMARY,
            label="count=0 label=Rome removed by collection",
            raw=None,
            db_obj=None,
        ),
    ]

    first_rome = Rome(code="FOO", name="Petit papa noel")
    first_rome.save()
    Rome(code="BAR", name="contenu inchangé").save()
    item_to_remove = Rome(code="BAZ", name="Vas-y francky")
    item_to_remove.save()
    items = list(
        yield_sync_diff(
            [
                {"key": "HELLO", "label": "nouvel objet stylé !"},
                {"key": "BAR", "label": "contenu inchangé"},
                {"key": "FOO", "label": "quand tu descendras du ciel..."},
            ],
            "key",
            Rome.objects.all(),
            "code",
            [("label", "name")],
        )
    )
    assert [d.kind for d in items] == [
        DiffItemKind.SUMMARY,
        DiffItemKind.EDITION,
        DiffItemKind.SUMMARY,
        DiffItemKind.ADDITION,
        DiffItemKind.SUMMARY,
        DiffItemKind.DELETION,
    ]
    assert [d.label for d in items] == [
        "count=2 label=Rome had the same key in collection and queryset",
        # only one item actually changed
        "\tCHANGED name=Petit papa noel changed to value=quand tu descendras du ciel...",
        "count=1 label=Rome added by collection",
        '\tADDED {"key": "HELLO", "label": "nouvel objet stylé !"}',
        "count=1 label=Rome removed by collection",
        "\tREMOVED Vas-y francky (BAZ)",
    ]
    assert [d.key for d in items] == [None, "FOO", None, "HELLO", None, "BAZ"]
    assert [d.raw for d in items] == [
        None,
        {"key": "FOO", "label": "quand tu descendras du ciel..."},
        None,
        {"key": "HELLO", "label": "nouvel objet stylé !"},
        None,
        None,
    ]
    assert [d.db_obj for d in items] == [None, first_rome, None, None, None, item_to_remove]

    # check lambda and detailed keys
    lines = [
        diff_item.label
        for diff_item in yield_sync_diff(
            [
                {"key": "HELLO", "label": "nouvel objet stylé !"},
                {"key": "BAR", "label": "contenu inchangé"},
                {"key": "FOO", "label": "quand tu descendras du ciel..."},
            ],
            "key",
            Rome.objects.all(),
            "code",
            [],  # no compared detailed keys
        )
    ]
    assert lines == [
        "count=2 label=Rome had the same key in collection and queryset",
        # in this mode we get a line for every item having the same ID, even if the content did not change
        "\tCHANGED item key=BAR",
        "\tCHANGED item key=FOO",
        "count=1 label=Rome added by collection",
        '\tADDED {"key": "HELLO", "label": "nouvel objet stylé !"}',
        "count=1 label=Rome removed by collection",
        "\tREMOVED Vas-y francky (BAZ)",
    ]


def test_yield_sync_diff_composite_keys():
    Commune.objects.all().delete()  # remove the communes from the fixtures

    # 'code' isn't unique, only a combination of code and start_date is.
    Commune(code="75000", name="PARIS", start_date=date(1900, 1, 1), end_date=date(1999, 12, 31)).save()
    Commune(code="75000", name="PARIS", start_date=date(2000, 1, 1)).save()

    lines = [
        diff_item.label
        for diff_item in yield_sync_diff(
            [
                {
                    "key": "75000",
                    "name": "PARIS",
                    "start": date(1900, 1, 1),
                    "end": date(1969, 12, 31),
                },
                {
                    "code": "75000",
                    "name": "PARIS",
                    "start": date(1970, 1, 1),
                    "end": date(1999, 12, 31),
                },
                {"code": "75000", "name": "PARIS_2", "start_date": date(2000, 1, 1)},
            ],
            ("key", "start"),
            Commune.objects.all(),
            ("code", "start_date"),
            [("name", "name"), ("start", "start_date"), ("end", "end_date")],
        )
    ]
    assert lines == [
        "count=1 label=Commune had the same key in collection and queryset",
        "\tCHANGED end_date=1999-12-31 changed to value=1969-12-31",
        "count=2 label=Commune added by collection",
        '\tADDED {"code": "75000", "name": "PARIS", "start": "1970-01-01", "end": "1999-12-31"}',
        '\tADDED {"code": "75000", "name": "PARIS_2", "start_date": "2000-01-01"}',
        "count=1 label=Commune removed by collection",
        "\tREMOVED PARIS",
    ]


@pytest.mark.parametrize(
    "email,expected",
    [
        ("", ""),
        ("test", "t***"),
        ("test@localhost", "t***@l********"),
        ("test@example.com", "t***@e******.c**"),
        ("test.foo@example.com", "t*******@e******.c**"),
        ("test@beta.gouv.fr", "t***@b********.f*"),
    ],
)
def test_redact_email_adresse(email, expected):
    assert redact_email_address(email) == expected


def test_matomo_context_processor(client, settings, snapshot):
    """Test on a canically problematic view that we get the right Matomo properties.

    Namely, verify that the URL params are cleaned, sorted, the title is forced, and
    the path params are replaced by a the variadic version.

    Also ensure the user ID is correctly set.
    """
    settings.MATOMO_BASE_URL = "https://fake.matomo.url"
    company = CompanyFactory(with_membership=True, membership__user__pk=99999, department="59", kind=CompanyKind.EI)
    user = company.members.first()
    client.force_login(user)
    matomo_script_id = "matomo-custom-init"
    matomo_tarteaucitron_integration = "tarteaucitron.user.matomoId"

    # check that we don't crash when the route is not resolved
    response = client.get("/doesnotexist?token=blah&mtm_foo=truc")
    assert response.context["send_to_matomo"] is False
    assertNotContains(response, matomo_script_id, status_code=404)
    assertNotContains(response, matomo_tarteaucitron_integration, status_code=404)

    # canonical case
    url = reverse("companies_views:card", kwargs={"company_pk": company.pk})
    response = client.get(f"{url}?foo=bar&mtm_foo=truc&mtm_bar=bidule")
    assert response.status_code == 200
    assert response.context["siae"] == company
    assert response.context["matomo_custom_url"] == "company/<int:company_pk>/card?mtm_bar=bidule&mtm_foo=truc"
    assert response.context["matomo_custom_title"] == "Fiche de la structure d'insertion"
    assert response.context["matomo_user_id"] == user.pk
    script_content = parse_response_to_soup(response, selector=f"#{matomo_script_id}")
    assert pretty_indented(script_content) == snapshot(name="matomo custom init siae card")
    assertContains(response, matomo_tarteaucitron_integration)


class TestWebauthnSurvey:
    @pytest.fixture(autouse=True)
    def setup(self, settings):
        settings.MATOMO_BASE_URL = "https://fake.matomo.url"

    def get_survey_scripts(self, response):
        # static() gives the hashed name when ManifestStaticFilesStorage is used (on the CI).
        return parse_response_to_soup(response).select(f'script[src="{static("js/webauthn_survey.js")}"]')

    def test_anonymous(self, client):
        response = client.get(reverse("search:employers_home"))
        assertContains(response, "matomo-custom-init")
        assert self.get_survey_scripts(response) == []

    @pytest.mark.parametrize(
        "user_factory,expected",
        [(JobSeekerFactory, False), (random_pro_user_factory, True)],
        ids=("job_seeker", "pro"),
    )
    def test_authenticated(self, client, user_factory, expected):
        user = user_factory()
        client.force_login(user)
        response = client.get(reverse("dashboard:index"), follow=True)
        assertContains(response, "matomo-custom-init")
        scripts = self.get_survey_scripts(response)
        assert [script["data-emplois-user-id"] for script in scripts] == ([str(user.pk)] if expected else [])

    def test_hijacked(self, client):
        hijacker = ItouStaffFactory(is_superuser=True)
        client.force_login(hijacker)
        client.post(reverse("hijack:acquire"), {"user_pk": random_pro_user_factory().pk, "next": "/"})
        response = client.get(reverse("dashboard:index"), follow=True)
        assertContains(response, "matomo-custom-init")
        assert self.get_survey_scripts(response) == []


@pytest.mark.parametrize("state", JobApplicationState.values)
def test_job_application_state_badge_processing(state, snapshot):
    job_application = JobApplicationFactory(
        sent_by_prescriber_alone=True, id="00000000-0000-0000-0000-000000000000", state=state
    )
    assert badges.job_application_state_badge(job_application) == snapshot


def test_job_application_state_badge_oob_swap(snapshot):
    job_application = JobApplicationFactory(sent_by_prescriber_alone=True, id="00000000-0000-0000-0000-000000000000")
    assert badges.job_application_state_badge(job_application, hx_swap_oob=True) == snapshot


def test_approval_state_badge(snapshot):
    # in_approval_box=True is not tested as it is already covered by approval/box.html tests
    today = timezone.localdate()

    approval = ApprovalFactory(
        number="999999999999",
        start_at=today - +datetime.timedelta(days=100),
        end_at=today - datetime.timedelta(days=10),
        origin_ai_stock=True,
    )
    assert approval.state == ApprovalStatus.EXPIRED
    assert badges.approval_state_badge(approval) == snapshot(name="expired")
    assert badges.approval_state_badge(approval, force_valid=True) == snapshot(name="expired")

    approval.start_at = today + datetime.timedelta(days=10)
    approval.end_at = today + datetime.timedelta(days=100)
    assert approval.state == ApprovalStatus.FUTURE
    assert badges.approval_state_badge(approval) == snapshot(name="future")
    assert badges.approval_state_badge(approval, force_valid=True) == snapshot(name="valid")

    approval.start_at = today - datetime.timedelta(days=10)
    assert approval.state == ApprovalStatus.VALID
    assert badges.approval_state_badge(approval) == snapshot(name="valid")
    assert badges.approval_state_badge(approval, force_valid=True) == snapshot(name="valid")

    SuspensionFactory(
        approval=approval,
        start_at=today - datetime.timedelta(days=5),
        end_at=today + datetime.timedelta(days=5),
    )
    del approval.is_suspended  # Invalidate cache
    assert approval.state == ApprovalStatus.SUSPENDED
    assert badges.approval_state_badge(approval) == snapshot(name="suspended")
    assert badges.approval_state_badge(approval, force_valid=True) == snapshot(name="valid")


@pytest.mark.parametrize("is_eligible", [pytest.param(True, id="eligible"), pytest.param(False, id="not_eligible")])
@pytest.mark.parametrize(
    "for_job_seeker", [pytest.param(True, id="for_job_seeker"), pytest.param(False, id="not_for_job_seeker")]
)
def test_iae_eligibility_badge(snapshot, is_eligible, for_job_seeker):
    assert badges.iae_eligibility_badge(is_eligible=is_eligible, for_job_seeker=for_job_seeker) == snapshot


@pytest.mark.parametrize("is_eligible", [pytest.param(True, id="eligible"), pytest.param(False, id="not_eligible")])
@pytest.mark.parametrize(
    "for_job_seeker", [pytest.param(True, id="for_job_seeker"), pytest.param(False, id="not_for_job_seeker")]
)
def test_geiq_eligibility_badge(snapshot, is_eligible, for_job_seeker):
    assert badges.geiq_eligibility_badge(is_eligible=is_eligible, for_job_seeker=for_job_seeker) == snapshot


def test_active_announcement_campaign_context_processor(client, settings, empty_active_announcements_cache):
    AnnouncementCampaignFactory(with_item=True, start_date=date.today().replace(day=1), live=True)

    response = client.get(reverse("search:employers_results"))
    assert response.status_code == 200
    assert response.context["display_campaign_announce"] is False

    client.force_login(random_user_kind_factory())
    response = client.get(reverse("search:employers_results"))
    assert response.status_code == 200
    assert response.context["display_campaign_announce"] is True

    # Don't display campaign announcement if the user still has to use our 2FA
    settings.REQUIRE_MFA_FOR_PROS = True
    user = random_pro_user_factory()
    ItouTOTPDeviceFactory(user=user)
    client.force_login(user)

    response = client.get(reverse("otp_views:verify_otp") + "?next=%2Fadmin%2F")
    assert response.status_code == 200
    assert response.context["display_campaign_announce"] is False


class TestUtilsParseResponseToSoup:
    def test_parse_wo_selector(self):
        html = '<html><head></head><body><div id="foo">bar</div></body></html>'
        response = HttpResponse(html)
        assert parse_response_to_soup(response) == BeautifulSoup(html, "html.parser")

    def test_parse_with_selector(self):
        response = HttpResponse('<html><head></head><body><div id="foo">bar</div></body></html>')
        assert str(parse_response_to_soup(response, selector="#foo")) == '<div id="foo">bar</div>'

    def test_parse_with_title(self):
        response = HttpResponse('<html><head><title>Title</title></head><body><div id="foo">bar</div></body></html>')
        assert (
            str(parse_response_to_soup(response, no_html_body=True))
            == '<body><div id="foo">bar</div><title>Title</title></body>'
        )

    def test_replace_in_href(self):
        response = HttpResponse(
            "<html><head></head><body>"
            '<div><a href="/path/to/replace">salmon</a></div>'
            '<div><a href="http://server.com/bream/">bream</a></div>'
            '<div><a href="http://server.com/red_mullet/">red mullet</a></div>'
            "</body></html>"
        )
        soup = parse_response_to_soup(
            response,
            replace_in_attr=[
                ("href", "/path/to/replace", "[newpath]"),
                ("href", "red_mullet", "slug2"),
            ],
        )
        assert str(soup) == (
            "<html><head></head><body>"
            '<div><a href="[newpath]">salmon</a></div>'
            '<div><a href="http://server.com/bream/">bream</a></div>'
            '<div><a href="http://server.com/slug2/">red mullet</a></div>'
            "</body></html>"
        )

    def test_replace_in_href_not_hx_get(self):
        response = HttpResponse(
            b'<html><head></head><body><div><a href="/path" hx-get="/path">salmon</a></div></body></html>'
        )
        soup = parse_response_to_soup(response, replace_in_attr=[("hx-get", "/path", "/new")])
        assert (
            str(soup) == '<html><head></head><body><div><a href="/path" hx-get="/new">salmon</a></div></body></html>'
        )

    def test_replace_in_attr_also_replace_on_current_element(self):
        response = HttpResponse('<html><head></head><body><form action="foo">bar</form></body></html>')
        soup = parse_response_to_soup(response, selector="form", replace_in_attr=[("action", "foo", "not foo")])
        assert str(soup) == '<form action="not foo">bar</form>'


@pytest.mark.parametrize("model", site._registry)
def test_all_admin(admin_client, model):
    list_url = reverse(f"admin:{model._meta.app_label}_{model._meta.model_name}_changelist")
    response = admin_client.get(list_url)
    assert response.status_code == 200
    response = admin_client.get(list_url, {"q": "foobar"})
    assert response.status_code == 200
    # We sometimes have specialized handling for digit only searches
    response = admin_client.get(list_url, {"q": "12345"})
    assert response.status_code == 200
    # We sometimes have specialized handling for emails
    response = admin_client.get(list_url, {"q": "test@example.com"})
    assert response.status_code == 200


def test_profile_city_display():
    user = JobSeekerFactory.build(with_address=True)
    profile = user.jobseeker_profile

    # Tests with hexa_commune
    profile.hexa_commune = Commune(
        code="12345", name="JOLIE VILLE", city=City(name="Très Jolie Ville", department="2A", code_insee="12345")
    )
    assert job_seekers.profile_city_display(profile) == "2A - Très Jolie Ville"
    profile.hexa_commune = Commune(code="12345", name="JOLIE VILLE")
    assert job_seekers.profile_city_display(profile) == "12 - Jolie Ville"
    profile.hexa_commune = Commune(code="98765", name="VILLE-10E__ARRONDISSEMENT")
    assert job_seekers.profile_city_display(profile) == "987 - Ville-10ᵉ"

    # Test fallback to user infos
    profile.hexa_commune = None
    profile.user.insee_city = City(name="Très Jolie Ville", department="12", code_insee="12345")
    assert job_seekers.profile_city_display(profile) == "12 - Très Jolie Ville"
    profile.user.insee_city = None
    profile.user.post_code = "12345"
    profile.user.city = "Une autre ville"
    assert job_seekers.profile_city_display(profile) == "12 - Une autre ville"

    user.city = ""
    assert job_seekers.profile_city_display(profile) == "12"

    user.post_code = ""
    user.city = "Paris"
    assert job_seekers.profile_city_display(profile) == "Paris"

    user.city = ""
    assert job_seekers.profile_city_display(profile) == "Ville non renseignée"


def test_previous_step():
    PREVIOUS_IS_LIST = "Retour à la liste"
    res = render_to_string("layout/previous_step.html", {"back_url": ""})
    assert PREVIOUS_IS_LIST not in res

    res = render_to_string("layout/previous_step.html", {"back_url": "/companies/list"})
    assert PREVIOUS_IS_LIST in res

    res = render_to_string("layout/previous_step.html", {"back_url": "/company/job_description_list"})
    assert PREVIOUS_IS_LIST in res

    res = render_to_string("layout/previous_step.html", {"back_url": "/search/results"})
    assert PREVIOUS_IS_LIST in res

    res = render_to_string("layout/previous_step.html", {"back_url": "/search/home?back_url=/list"})
    assert PREVIOUS_IS_LIST not in res

    res = render_to_string("layout/previous_step.html", {"back_url": "/search/results?back_url=/blabla&other=params"})
    assert PREVIOUS_IS_LIST in res


def test_create_fake_postcode():
    with mock.patch.dict(DEPARTMENTS, {"2A": "2A - Corse-du-Sud"}):
        postcode = create_fake_postcode()
        assert department_from_postcode(postcode)
    with mock.patch.dict(DEPARTMENTS, {"2B": "2B - Haute-Corse"}):
        postcode = create_fake_postcode()
        assert department_from_postcode(postcode)
    with mock.patch.dict(DEPARTMENTS, {"971": "971 - Guadeloupe"}):
        postcode = create_fake_postcode()
        assert department_from_postcode(postcode)
    with mock.patch.dict(DEPARTMENTS, {"989": "989 - Île Clipperton"}):
        postcode = create_fake_postcode()
        assert department_from_postcode(postcode)
    with mock.patch.dict(DEPARTMENTS, {"80": "80 - Somme"}):
        postcode = create_fake_postcode()
        assert department_from_postcode(postcode)


@pytest.mark.parametrize(
    "timedelta, expected",
    [
        (datetime.timedelta(seconds=0), "N/A"),
        (datetime.timedelta(seconds=30), "N/A"),
        (datetime.timedelta(minutes=1), "1 min"),
        (datetime.timedelta(minutes=30), "30 min"),
        (datetime.timedelta(hours=1), "1h"),
        (datetime.timedelta(hours=1, minutes=30), "1h30"),
        (datetime.timedelta(hours=12), "12h"),
        (datetime.timedelta(hours=12, minutes=30), "12h30"),
        (datetime.timedelta(days=1), "24h"),
        (datetime.timedelta(days=1, hours=1, minutes=30), "25h30"),
    ],
)
def test_duration(timedelta, expected):
    assert duration(timedelta) == expected


@pytest.mark.parametrize(
    "date_or_datetime,expected",
    [
        (datetime.datetime.fromisoformat("2025-03-13T11:36:36+01:00"), "aujourd’hui"),
        (datetime.datetime.fromisoformat("2025-03-13T00:00:00+01:00"), "aujourd’hui"),
        (datetime.datetime.fromisoformat("2025-03-13T00:00:00"), "aujourd’hui"),
        (datetime.datetime.fromisoformat("2025-03-13T23:59:59.999999+01:00"), "aujourd’hui"),
        (datetime.datetime.fromisoformat("2025-03-13T23:59:59.999999"), "aujourd’hui"),
        (datetime.date.fromisoformat("2025-03-13"), "aujourd’hui"),
        (datetime.datetime.fromisoformat("2025-03-12T00:00:00+01:00"), "hier"),
        (datetime.datetime.fromisoformat("2025-03-12T23:59:59.999999+01:00"), "hier"),
        (datetime.date.fromisoformat("2025-03-12"), "hier"),
        (datetime.datetime.fromisoformat("2025-03-14T00:00:00+01:00"), "demain"),
        (datetime.datetime.fromisoformat("2025-03-14T23:59:59.999999+01:00"), "demain"),
        (datetime.date.fromisoformat("2025-03-14"), "demain"),
        (datetime.datetime.fromisoformat("2025-03-11T00:00:00+01:00"), "il y a 2 jours"),
        (datetime.datetime.fromisoformat("2025-03-11T23:59:59.999999+01:00"), "il y a 2 jours"),
        (datetime.date.fromisoformat("2025-03-11"), "il y a 2 jours"),
        (datetime.datetime.fromisoformat("2025-03-15T00:00:00+01:00"), "dans 2 jours"),
        (datetime.datetime.fromisoformat("2025-03-15T23:59:59.999999+01:00"), "dans 2 jours"),
        (datetime.date.fromisoformat("2025-03-15"), "dans 2 jours"),
        (datetime.datetime.fromisoformat("2025-02-12T00:00:00+01:00"), "il y a 29 jours"),
        (datetime.datetime.fromisoformat("2025-02-12T23:59:59.999999+01:00"), "il y a 29 jours"),
        (datetime.date.fromisoformat("2025-02-12"), "il y a 29 jours"),
        (datetime.datetime.fromisoformat("2025-04-11T00:00:00+01:00"), "dans 29 jours"),
        (datetime.datetime.fromisoformat("2025-04-11T23:59:59.999999+01:00"), "dans 29 jours"),
        (datetime.date.fromisoformat("2025-04-11"), "dans 29 jours"),
        (datetime.datetime.fromisoformat("2025-02-11T00:00:00+01:00"), "il y a 1 mois"),
        (datetime.datetime.fromisoformat("2025-02-11T23:59:59.999999+01:00"), "il y a 1 mois"),
        (datetime.date.fromisoformat("2025-02-11"), "il y a 1 mois"),
        (datetime.datetime.fromisoformat("2025-04-12T00:00:00+01:00"), "dans 1 mois"),
        (datetime.datetime.fromisoformat("2025-04-12T23:59:59.999999+01:00"), "dans 1 mois"),
        (datetime.date.fromisoformat("2025-04-12"), "dans 1 mois"),
        (datetime.datetime.fromisoformat("2024-03-14T00:00:00+01:00"), "il y a 12 mois"),
        (datetime.datetime.fromisoformat("2024-03-14T23:59:59.999999+01:00"), "il y a 12 mois"),
        (datetime.date.fromisoformat("2024-03-14"), "il y a 12 mois"),
        (datetime.datetime.fromisoformat("2026-03-12T00:00:00+01:00"), "dans 12 mois"),
        (datetime.datetime.fromisoformat("2026-03-12T23:59:59.999999+01:00"), "dans 12 mois"),
        (datetime.date.fromisoformat("2026-03-12"), "dans 12 mois"),
        (datetime.datetime.fromisoformat("2024-03-13T00:00:00+01:00"), "il y a 1 an"),
        (datetime.datetime.fromisoformat("2024-03-13T23:59:59.999999+01:00"), "il y a 1 an"),
        (datetime.date.fromisoformat("2024-03-13"), "il y a 1 an"),
        (datetime.datetime.fromisoformat("2026-03-13T00:00:00+01:00"), "dans 1 an"),
        (datetime.datetime.fromisoformat("2026-03-13T23:59:59.999999+01:00"), "dans 1 an"),
        (datetime.date.fromisoformat("2026-03-13"), "dans 1 an"),
        (datetime.datetime.fromisoformat("2022-03-13T00:00:00+01:00"), "il y a 3 ans"),
        (datetime.datetime.fromisoformat("2022-03-13T23:59:59.999999+01:00"), "il y a 3 ans"),
        (datetime.date.fromisoformat("2022-03-13"), "il y a 3 ans"),
        (datetime.datetime.fromisoformat("2028-03-13T00:00:00+01:00"), "dans 3 ans"),
        (datetime.datetime.fromisoformat("2028-03-13T23:59:59.999999+01:00"), "dans 3 ans"),
        (datetime.date.fromisoformat("2028-03-13"), "dans 3 ans"),
    ],
)
@freeze_time("2025-03-13T11:36:36+01:00")
def test_naturaldate(date_or_datetime, expected):
    assert naturaldate(date_or_datetime) == expected


def test_invalid_variable_in_template():
    with pytest.raises(
        pytest.fail.Exception, match="Undefined template variable 'invalid_variable' in '<unknown source>'"
    ):
        Template("{{ invalid_variable }}").render(Context({}))

    # This should not fail with attrs tag
    assert Template("{% attrs invalid_variable %}").render(Context({})) == ""

    # This should not fail with default filter
    assert Template("{{ invalid_variable|default:'' }}").render(Context({})) == ""

    # This should not fail with default_if_invalid filter
    assert (
        Template("{% load default_if_invalid %}{{ invalid_variable|default_if_invalid:'' }}").render(Context({})) == ""
    )

    class SomeEnum(models.TextChoices):
        EXISTING_KEY = "EXISTING_KEY", "Clef existante"

    # This should fail
    with pytest.raises(
        pytest.fail.Exception, match="Undefined template variable 'enum.nonexisting_key' in '<unknown source>'"
    ):
        Template("{% if key == enum.nonexisting_key %}HOP{% endif %}").render(
            Context({"key": SomeEnum.EXISTING_KEY, "enum": SomeEnum})
        )


@pytest.mark.parametrize(
    "remark_model,obj_factory",
    [
        (PkSupportRemark, ProfessionalFactory),
        (UUIDSupportRemark, functools.partial(JobApplicationFactory, sent_by_prescriber_alone=True)),
    ],
)
def test_add_support_remark_to_obj(remark_model, obj_factory):
    obj = obj_factory()
    remark_qs = remark_model.objects.filter(
        content_type=ContentType.objects.get_for_model(obj.__class__), object_id=obj.pk
    )
    assert not remark_qs.exists()
    add_support_remark_to_obj(obj, "A remark")
    remark = remark_qs.get()
    assert remark.remark == "A remark"
    add_support_remark_to_obj(obj, "Other remark")
    updated_remark = remark_qs.get()
    assert updated_remark.remark == "A remark\nOther remark"
    assert remark.pk == updated_remark.pk
    assert updated_remark.updated_at != remark.updated_at


@pytest.mark.parametrize(
    "remark_model,obj_factory",
    [
        (PkSupportRemark, ProfessionalFactory),
        (UUIDSupportRemark, functools.partial(JobApplicationFactory, sent_by_prescriber_alone=True)),
    ],
)
def test_bulk_add_support_remark_to_objs(remark_model, obj_factory):
    def get_remarks_for(objs):
        if not objs:
            return {}
        return (
            remark_model.objects.filter(content_type=ContentType.objects.get_for_model(objs[0].__class__))
            .distinct("object_id")
            .in_bulk([o.pk for o in objs], field_name="object_id")
        )

    # Empty input is a no-op and issues no queries.
    with assertNumQueries(0):
        assert bulk_add_support_remark_to_objs([], "A remark") == 0
    assert not remark_model.objects.exists()

    # All-new objects: bulk_create path
    # Queries: SAVEPOINT + SELECT FOR UPDATE + bulk_create INSERT + RELEASE SAVEPOINT
    new_objs = [obj_factory(), obj_factory()]
    with assertNumQueries(4):
        assert bulk_add_support_remark_to_objs(new_objs, "First") == 2
    remarks = get_remarks_for(new_objs)
    assert len(remarks) == 2
    for obj in new_objs:
        assert remarks[obj.pk].remark == "First"

    # All-existing objects: bulk_update path appends and bumps updated_at
    # Queries: SAVEPOINT + SELECT FOR UPDATE + bulk_update UPDATE + RELEASE SAVEPOINT
    prior_updates = {pk: r.updated_at for pk, r in remarks.items()}
    with assertNumQueries(4):
        assert bulk_add_support_remark_to_objs(new_objs, "Second") == 2
    refreshed = get_remarks_for(new_objs)
    for obj in new_objs:
        assert refreshed[obj.pk].remark == "First\nSecond"
        assert refreshed[obj.pk].pk == remarks[obj.pk].pk
        assert refreshed[obj.pk].updated_at != prior_updates[obj.pk]

    # Mixed new/existing objects: one bulk_create + one bulk_update in a single call
    # Queries: SAVEPOINT + SELECT FOR UPDATE + INSERT + UPDATE + RELEASE SAVEPOINT
    fresh_obj = obj_factory()
    mixed_objs = [new_objs[0], fresh_obj]  # existing, new
    with assertNumQueries(5):
        assert bulk_add_support_remark_to_objs(mixed_objs, "Third") == 2
    mixed_remarks = get_remarks_for(mixed_objs)
    assert mixed_remarks[new_objs[0].pk].remark == "First\nSecond\nThird"
    assert mixed_remarks[fresh_obj.pk].remark == "Third"
    # The untouched object's remark is unchanged
    assert get_remarks_for([new_objs[1]])[new_objs[1].pk].remark == "First\nSecond"


class TestFormatDecimalEuros:
    @pytest.mark.parametrize(
        "amount,expected",
        [
            (decimal.Decimal(1), "1,00 €"),
            (decimal.Decimal(1_000), "1 000,00 €"),
            (decimal.Decimal("1.23"), "1,23 €"),
            (decimal.Decimal(0), "0,00 €"),
            (None, "-"),
        ],
    )
    def test_basics(self, amount, expected):
        assert format_filters.format_decimal_euros(amount) == expected

    def test_custom_default(self):
        default = "[zero]"
        assert format_filters.format_decimal_euros(None, default) == default
