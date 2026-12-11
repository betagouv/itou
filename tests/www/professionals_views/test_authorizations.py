import datetime
import random
from functools import partial
from types import SimpleNamespace

import pytest
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.urls import reverse
from freezegun import freeze_time
from itoutils.urls import add_url_params
from pytest_django.asserts import (
    assertContains,
    assertMessages,
    assertNotContains,
    assertRedirects,
    assertTemplateNotUsed,
    assertTemplateUsed,
)

from itou.institutions.enums import InstitutionKind
from itou.institutions.models import Institution
from itou.prescribers.enums import (
    PrescriberAuthorizationLogSource,
    PrescriberAuthorizationStatus,
    PrescriberOrganizationKind,
)
from itou.prescribers.models import PrescriberAuthorizationLog, PrescriberOrganization
from itou.utils.templatetags.professionals_views import pending_authorizations_count
from itou.www.professionals_views.utils import get_authorization_filters
from tests.prescribers.factories import PrescriberMembershipFactory, PrescriberOrganizationFactory
from tests.users.factories import (
    EmployerFactory,
    ItouStaffFactory,
    JobSeekerFactory,
    LaborInspectorFactory,
    PrescriberFactory,
    ProfessionalFactory,
)
from tests.utils.htmx.testing import assertSoupEqual
from tests.utils.testing import parse_response_to_soup, pretty_indented


DENIED_INSTITUTION_KINDS = list(set(InstitutionKind) - {InstitutionKind.DDETS_IAE})
DENIED_PRESCRIBER_KINDS = list(
    set(PrescriberOrganizationKind) - {PrescriberOrganizationKind.DEPT, PrescriberOrganizationKind.OTHER}
)


def ddets_iae_user():
    return LaborInspectorFactory(
        membership__institution__kind=InstitutionKind.DDETS_IAE,
        membership__institution__department="01",
    )


def dept_user():
    return PrescriberFactory(
        membership__organization__authorized=True,
        membership__organization__kind=PrescriberOrganizationKind.DEPT,
        membership__organization__department="01",
    )


# Return test organizations for allowed users member of an organization in the 01 department
# each function should return 2 lists of prescriber organizations : [allowed] [not allowed]
def get_dept_fixtures():
    displayed = [
        # An approved ODC in the same department
        PrescriberOrganizationFactory(
            name="ODC validée 1",
            kind=PrescriberOrganizationKind.ODC,
            department="01",
            authorization_status=PrescriberAuthorizationStatus.VALIDATED,  # "Validée" badge
            created_by=ItouStaffFactory(),  # created by La plateforme
            city="Oyonnax",
            with_authorization_log=True,
            with_authorization_log__timestamp=datetime.datetime(2026, 11, 20, 12, 33, tzinfo=datetime.UTC),
        ),
        # A pending ODC in the same department
        PrescriberOrganizationFactory(
            name="ODC en attente",
            kind=PrescriberOrganizationKind.ODC,
            department="01",
            authorization_status=PrescriberAuthorizationStatus.NOT_SET,  # "En attente" badge
            created_by=PrescriberFactory(for_snapshot=True),  # created by a pro
            city="Valserhône",
        ),
        # An other approved ODC in the same department with no creator
        PrescriberOrganizationFactory(
            name="ODC validée 2",
            kind=PrescriberOrganizationKind.ODC,
            department="01",
            authorization_status=PrescriberAuthorizationStatus.VALIDATED,
            created_by=None,  # no creator
            city="Ambérieu-en-Bugey",
            with_authorization_log=True,
            with_authorization_log__timestamp=datetime.datetime(2026, 10, 2, 15, 12, tzinfo=datetime.UTC),
        ),
    ]
    not_displayed = [
        # An ODC in another department
        PrescriberOrganizationFactory(kind=PrescriberOrganizationKind.ODC, department="02"),
        # Any other kind org in the same department
        PrescriberOrganizationFactory(
            kind=random.choice(
                [kind for kind in PrescriberOrganizationKind if kind != PrescriberOrganizationKind.ODC]
            ),
            department="01",
        ),
    ]
    return displayed, not_displayed


def get_ddets_iae_fixtures():
    displayed = [
        # two OHPD in the same department
        PrescriberOrganizationFactory(
            name="OHPD 1",
            kind=PrescriberOrganizationKind.OHPD,
            department="01",
            authorization_status=PrescriberAuthorizationStatus.VALIDATED,
            created_by=ItouStaffFactory(),  # created by La plateforme
            city="Oyonnax",
            with_authorization_log=True,
            with_authorization_log__timestamp=datetime.datetime(2026, 11, 20, 12, 33, tzinfo=datetime.UTC),
        ),
        PrescriberOrganizationFactory(
            name="OHPD 2",
            kind=PrescriberOrganizationKind.OHPD,
            department="01",
            authorization_status=PrescriberAuthorizationStatus.NOT_SET,  # "En attente" badge
            created_by=PrescriberFactory(for_snapshot=True),  # created by a pro
            city="Valserhône",
        ),
        PrescriberOrganizationFactory(
            name="OHPD 3",
            kind=PrescriberOrganizationKind.OHPD,
            department="01",
            authorization_status=PrescriberAuthorizationStatus.VALIDATED,
            created_by=None,  # no creator
            city="Ambérieu-en-Bugey",
            with_authorization_log=True,
            with_authorization_log__timestamp=datetime.datetime(2026, 10, 2, 15, 12, tzinfo=datetime.UTC),
        ),
    ]
    not_displayed = [
        # An OHPD in another department
        PrescriberOrganizationFactory(kind=PrescriberOrganizationKind.ODC, department="02"),
        # Any other org in the same department without brsa
        PrescriberOrganizationFactory(
            kind=random.choice(
                [kind for kind in PrescriberOrganizationKind if kind != PrescriberOrganizationKind.OHPD]
            ),
            department="01",
        ),
    ]
    return displayed, not_displayed


def details_url(org, back_url=None):
    return add_url_params(
        reverse("professionals_views:authorizations_details", kwargs={"uid": org.uid}),
        {"back_url": back_url or reverse("professionals_views:authorizations_list")},
    )


def get_organization(kind, status, **kwargs):
    if status == PrescriberAuthorizationStatus.NOT_SET:
        extra_kwargs = {
            "authorization_status": PrescriberAuthorizationStatus.NOT_SET,
        }
    else:
        extra_kwargs = {
            "authorization_status": PrescriberAuthorizationStatus.VALIDATED,
            "with_authorization_log": True,
            "with_authorization_log__timestamp": datetime.datetime(2026, 11, 20, 12, 33, tzinfo=datetime.UTC),
        }
    return PrescriberOrganizationFactory(
        kind=kind,
        department="01",
        created_by=PrescriberFactory(for_snapshot=True),
        for_snapshot=True,
        **extra_kwargs,
        **kwargs,
    )


forbidden_users = pytest.mark.parametrize(
    "factory",
    [
        partial(JobSeekerFactory, for_snapshot=True),
        partial(
            PrescriberFactory,
            membership__organization__authorized=True,
            membership__organization__kind=random.choice(DENIED_PRESCRIBER_KINDS),
        ),
        partial(
            PrescriberFactory,
            membership__organization__authorized=False,
            membership__organization__kind=PrescriberOrganizationKind.DEPT,
        ),
        partial(
            PrescriberFactory,
            membership__organization__authorized=True,
            membership__is_admin=False,
            membership__organization__kind=PrescriberOrganizationKind.DEPT,
            membership__organization__with_membership=True,
        ),
        EmployerFactory,
        partial(LaborInspectorFactory, membership__institution__kind=random.choice(DENIED_INSTITUTION_KINDS)),
    ],
    ids=[
        "job_seeker",
        "prescriber_other_kind",
        "prescriber_DEPT_pending_auth",
        "prescriber_DEPT_not_admin",
        "employer",
        "labor_inspector_other_kind",
    ],
)


class TestAuthorizationListView:
    @forbidden_users
    def test_permissions(self, client, factory):
        user = factory()
        client.force_login(user)
        url = reverse("professionals_views:authorizations_list")
        response = client.get(url)
        assert response.status_code == 403

        response = client.get(reverse("dashboard:index"))
        assertNotContains(response, url)

    @pytest.mark.parametrize(
        "user_factory,org_fixtures",
        [
            (dept_user, get_dept_fixtures),
            (ddets_iae_user, get_ddets_iae_fixtures),
        ],
        ids=["DEPT", "DDETS_IAE"],
    )
    def test_list(self, client, snapshot, user_factory, org_fixtures):
        user = user_factory()
        displayed, _not_displayed = org_fixtures()
        client.force_login(user)

        response = client.get(reverse("professionals_views:authorizations_list"))
        assert (
            pretty_indented(
                parse_response_to_soup(
                    response,
                    "#main",
                    replace_in_attr=[("href", str(org.uid), "[ORG_UID]") for org in displayed],
                )
            )
            == snapshot
        )

    def test_no_access(self):
        request = SimpleNamespace(
            from_authorized_prescriber=False,
            from_institution=False,
            current_organization=PrescriberOrganizationFactory(department=""),
            is_current_organization_admin=False,
        )
        # Organizations without department or kind must not be counted
        PrescriberOrganizationFactory(department="", authorization_status=PrescriberAuthorizationStatus.NOT_SET)
        assert pending_authorizations_count(request) == 0
        with pytest.raises(PermissionDenied):
            get_authorization_filters(request)

    def test_dashboard_pending_count(self, client):
        user = dept_user()
        client.force_login(user)
        badge = '<span class="badge rounded-pill badge-xs bg-info-lighter text-info">{}</span>'

        get_dept_fixtures()  # 1 pending ODC in the department
        PrescriberOrganizationFactory(
            kind=PrescriberOrganizationKind.ODC,
            department="01",
            authorization_status=PrescriberAuthorizationStatus.NOT_SET,
        )
        # Out of scope pending organizations
        PrescriberOrganizationFactory(
            kind=PrescriberOrganizationKind.ODC,
            department="02",
            authorization_status=PrescriberAuthorizationStatus.NOT_SET,
        )
        PrescriberOrganizationFactory(
            kind=PrescriberOrganizationKind.OHPD,
            department="01",
            authorization_status=PrescriberAuthorizationStatus.NOT_SET,
        )

        response = client.get(reverse("dashboard:index"))
        assertContains(response, badge.format(2), html=True)

        PrescriberOrganization.objects.filter(authorization_status=PrescriberAuthorizationStatus.NOT_SET).update(
            authorization_status=PrescriberAuthorizationStatus.VALIDATED, is_brsa=True
        )
        response = client.get(reverse("dashboard:index"))
        assertContains(response, reverse("professionals_views:authorizations_list"))
        assertNotContains(response, "bg-info-lighter text-info")


@freeze_time("2026-11-29 11:33")
class TestAuthorizationDetailsView:
    @forbidden_users
    def test_permissions(self, client, factory):
        user = factory()
        client.force_login(user)
        url = reverse(
            "professionals_views:authorizations_details", kwargs={"uid": "c29b353c-75fa-4452-ba57-315480d25f34"}
        )
        response = client.get(url)
        assert response.status_code == 403

    @pytest.mark.parametrize(
        "user_factory,org_fixtures,kind",
        [
            (dept_user, get_dept_fixtures, PrescriberOrganizationKind.ODC),
            (ddets_iae_user, get_ddets_iae_fixtures, PrescriberOrganizationKind.OHPD),
        ],
        ids=["DEPT", "DDETS_IAE"],
    )
    def test_access(self, client, subtests, user_factory, org_fixtures, kind):
        user = user_factory()
        displayed, not_displayed = org_fixtures()
        client.force_login(user)

        for org in displayed:
            with subtests.test(odc=org.kind == kind, same_dept=org.department == "01"):
                response = client.get(reverse("professionals_views:authorizations_details", kwargs={"uid": org.uid}))
                assert response.status_code == 200
        for org in not_displayed:
            with subtests.test(odc=org.kind == kind, same_dept=org.department == "01"):
                response = client.get(reverse("professionals_views:authorizations_details", kwargs={"uid": org.uid}))
                assert response.status_code == 404

    def test_pending_authorization(self, client, snapshot):
        user = dept_user()
        org = get_organization(PrescriberOrganizationKind.ODC, PrescriberAuthorizationStatus.NOT_SET)

        client.force_login(user)
        response = client.get(reverse("professionals_views:authorizations_details", kwargs={"uid": org.uid}))
        assert (
            pretty_indented(
                parse_response_to_soup(response, "#main", replace_in_attr=[("formaction", str(org.uid), "[Org UID]")])
            )
            == snapshot
        )
        assertNotContains(response, "cancel_authorization_modal")

    @pytest.mark.parametrize(
        "status", [PrescriberAuthorizationStatus.NOT_SET, PrescriberAuthorizationStatus.VALIDATED]
    )
    def test_back_url(self, client, status):
        org = get_organization(PrescriberOrganizationKind.ODC, status)
        client.force_login(dept_user())
        list_url = reverse("professionals_views:authorizations_list")
        back_url = f"{list_url}?page=2"

        response = client.get(details_url(org, back_url=back_url))
        soup = parse_response_to_soup(response)
        assert soup.select_one(".c-prevstep a")["href"] == back_url
        assert [elt["value"] for elt in soup.select("input[name=back_url]")] == [back_url]

        # Unsafe URLs are ignored
        response = client.get(details_url(org, back_url="https://evil.com"))
        soup = parse_response_to_soup(response)
        assert soup.select_one(".c-prevstep a")["href"] == list_url
        assert [elt["value"] for elt in soup.select("input[name=back_url]")] == [list_url]

    def test_accepted_authorization(self, client, snapshot):
        user = dept_user()
        org = get_organization(PrescriberOrganizationKind.ODC, PrescriberAuthorizationStatus.VALIDATED)

        client.force_login(user)
        response = client.get(reverse("professionals_views:authorizations_details", kwargs={"uid": org.uid}))
        assert pretty_indented(parse_response_to_soup(response, "#main")) == snapshot(name="main")
        assert pretty_indented(
            parse_response_to_soup(
                response, "#cancel_authorization_modal", replace_in_attr=[("action", str(org.uid), "[Org UID]")]
            )
        ) == snapshot(name="modal")

    @pytest.mark.parametrize("user_factory", [ItouStaffFactory, ProfessionalFactory, None])
    def test_created_by(self, client, snapshot, user_factory):
        # Use a dept for this test, but it could be any other kind, we just look at the the created by box
        user = dept_user()
        org = PrescriberOrganizationFactory(
            kind=PrescriberOrganizationKind.ODC,
            department="01",
            authorization_status=PrescriberAuthorizationStatus.VALIDATED,
            created_by=user_factory(for_snapshot=True) if user_factory else None,
            with_authorization_log=True,
        )
        client.force_login(user)

        response = client.get(reverse("professionals_views:authorizations_details", kwargs={"uid": org.uid}))
        assert pretty_indented(parse_response_to_soup(response, "#creator-box")) == snapshot

    @pytest.mark.parametrize(
        "user_factory", [ItouStaffFactory, PrescriberFactory, LaborInspectorFactory, ProfessionalFactory, None]
    )
    def test_authorization_validated_by(self, client, snapshot, user_factory):
        validator = user_factory(for_snapshot=True) if user_factory else None
        with_authorization_log__kwargs = {}
        if user_factory == PrescriberFactory:
            PrescriberOrganization.objects.update(name="Organisation validatrice")
            with_authorization_log__kwargs = {
                "with_authorization_log__user_prescriber_organization": PrescriberOrganization.objects.first(),
                "with_authorization_log__source": PrescriberAuthorizationLogSource.PROFESSIONAL,
            }
        elif user_factory == LaborInspectorFactory:
            Institution.objects.update(name="institution validatrice")
            with_authorization_log__kwargs = {
                "with_authorization_log__user_institution": Institution.objects.first(),
                "with_authorization_log__source": PrescriberAuthorizationLogSource.PROFESSIONAL,
            }
        elif user_factory is ProfessionalFactory:
            with_authorization_log__kwargs = {
                "with_authorization_log__source": PrescriberAuthorizationLogSource.LEGACY
            }
        elif user_factory is None:
            with_authorization_log__kwargs = {
                "with_authorization_log__source": PrescriberAuthorizationLogSource.LEGACY
            }

        user = dept_user()
        org = PrescriberOrganizationFactory(
            kind=PrescriberOrganizationKind.ODC,
            department="01",
            created_by=ItouStaffFactory(),  # created by La plateforme
            authorization_status=PrescriberAuthorizationStatus.VALIDATED,
            with_authorization_log=True,
            with_authorization_log__timestamp=datetime.datetime(2026, 11, 20, 12, 33, tzinfo=datetime.UTC),
            with_authorization_log__user=validator,
            **with_authorization_log__kwargs,
        )

        client.force_login(user)

        response = client.get(reverse("professionals_views:authorizations_details", kwargs={"uid": org.uid}))
        assert pretty_indented(parse_response_to_soup(response, "#authorization-box")) == snapshot

    def test_members_pagination(self, client):
        org = get_organization(PrescriberOrganizationKind.ODC, PrescriberAuthorizationStatus.NOT_SET)
        PrescriberMembershipFactory.create_batch(20, organization=org)
        client.force_login(dept_user())
        url = reverse("professionals_views:authorizations_details", kwargs={"uid": org.uid})

        # 20 members: no pagination
        response = client.get(url)
        assert len(response.context["members"]) == 20
        assertNotContains(response, 'aria-label="Pagination"')

        # 21 members: 20 on the first page, 1 on the second one
        PrescriberMembershipFactory(organization=org)
        response = client.get(url)
        assert len(response.context["members"]) == 20
        assertContains(response, 'aria-label="Pagination"')

        response = client.get(url, {"page": 2})
        assert len(response.context["members"]) == 1

    def test_members_pagination_htmx(self, client):
        org = get_organization(PrescriberOrganizationKind.ODC, PrescriberAuthorizationStatus.NOT_SET)
        PrescriberMembershipFactory.create_batch(21, organization=org)
        client.force_login(dept_user())
        url = reverse("professionals_views:authorizations_details", kwargs={"uid": org.uid})

        simulated_page = parse_response_to_soup(client.get(url))
        [nav] = simulated_page.select("#members-list nav")
        assert nav["hx-boost"] == "true"
        assert nav["hx-target"] == "#members-list"
        assert nav["hx-swap"] == "outerHTML"

        response = client.get(url, {"page": 2}, headers={"HX-Request": "true"})
        assertTemplateUsed(response, "professionals/includes/authorization_members.html")
        assertTemplateNotUsed(response, "professionals/authorizations_details.html")
        # Simulate the boosted link outerHTML swap
        simulated_page.select_one("#members-list").replace_with(parse_response_to_soup(response, "#members-list"))

        fresh_page = parse_response_to_soup(client.get(url, {"page": 2}))
        assertSoupEqual(simulated_page, fresh_page)


class AuthorizationActionMixin:
    @forbidden_users
    def test_permissions(self, client, mailoutbox, factory):
        org = get_organization(PrescriberOrganizationKind.ODC, PrescriberAuthorizationStatus.NOT_SET)
        client.force_login(factory())
        response = client.post(self.get_url(org))
        assert response.status_code == 403
        org.refresh_from_db()
        assert org.authorization_status == PrescriberAuthorizationStatus.NOT_SET
        assert not PrescriberAuthorizationLog.objects.exists()
        assert mailoutbox == []

    def test_get_not_allowed(self, client):
        org = get_organization(PrescriberOrganizationKind.ODC, PrescriberAuthorizationStatus.NOT_SET)
        client.force_login(dept_user())
        response = client.get(self.get_url(org))
        assert response.status_code == 405

    @pytest.mark.parametrize(
        "user_factory,org_fixtures,kind",
        [
            (dept_user, get_dept_fixtures, PrescriberOrganizationKind.ODC),
            (ddets_iae_user, get_ddets_iae_fixtures, PrescriberOrganizationKind.OHPD),
        ],
        ids=["DEPT", "DDETS_IAE"],
    )
    def test_out_of_scope(self, client, mailoutbox, subtests, user_factory, org_fixtures, kind):
        _displayed, out_of_scope_orgs = org_fixtures()
        log_count = PrescriberAuthorizationLog.objects.count()
        client.force_login(user_factory())

        for org in out_of_scope_orgs:
            with subtests.test(odc=org.kind == kind, same_dept=org.department == "01"):
                initial_status = org.authorization_status
                response = client.post(self.get_url(org))
                assert response.status_code == 404
                org.refresh_from_db()
                assert org.authorization_status == initial_status
                assert PrescriberAuthorizationLog.objects.count() == log_count
                assert mailoutbox == []

    @pytest.mark.parametrize(
        "status", [PrescriberAuthorizationStatus.NOT_SET, PrescriberAuthorizationStatus.VALIDATED]
    )
    def test_redirect_to_back_url(self, client, status):
        org = get_organization(PrescriberOrganizationKind.ODC, status)
        client.force_login(dept_user())
        back_url = f"{reverse('professionals_views:authorizations_list')}?page=2"
        response = client.post(self.get_url(org), {"back_url": back_url})
        assertRedirects(response, back_url, fetch_redirect_response=False)

    def test_unsafe_back_url(self, client):
        org = get_organization(PrescriberOrganizationKind.ODC, PrescriberAuthorizationStatus.NOT_SET)
        client.force_login(dept_user())
        response = client.post(self.get_url(org), {"back_url": "https://evil.com"})
        assertRedirects(response, reverse("professionals_views:authorizations_list"))


class TestAuthorizationAcceptView(AuthorizationActionMixin):
    def get_url(self, org):
        return reverse("professionals_views:authorizations_accept", kwargs={"uid": org.uid})

    def test_accept_already_validated(self, client, mailoutbox):
        org = get_organization(PrescriberOrganizationKind.ODC, PrescriberAuthorizationStatus.VALIDATED)
        log_count = PrescriberAuthorizationLog.objects.count()
        client.force_login(dept_user())
        response = client.post(self.get_url(org), follow=True)
        assertRedirects(response, reverse("professionals_views:authorizations_list"))
        assertMessages(
            response,
            [
                messages.Message(
                    messages.INFO, f"L’habilitation de « {org.name} » a déjà été traitée.", extra_tags="toast"
                )
            ],
        )
        org.refresh_from_db()
        assert org.authorization_status == PrescriberAuthorizationStatus.VALIDATED
        assert org.kind == PrescriberOrganizationKind.ODC
        assert PrescriberAuthorizationLog.objects.count() == log_count
        assert mailoutbox == []

    @pytest.mark.parametrize(
        "user_factory,org_kind,user_org_model,log_org_field",
        [
            (dept_user, PrescriberOrganizationKind.ODC, PrescriberOrganization, "user_prescriber_organization"),
            (ddets_iae_user, PrescriberOrganizationKind.OHPD, Institution, "user_institution"),
        ],
        ids=["DEPT", "DDETS_IAE"],
    )
    def test_accept(self, client, mailoutbox, user_factory, org_kind, user_org_model, log_org_field):
        user = user_factory()
        user_org = user_org_model.objects.get()
        org = get_organization(org_kind, PrescriberAuthorizationStatus.NOT_SET, with_membership=True)
        client.force_login(user)

        response = client.post(self.get_url(org), follow=True)
        assertRedirects(response, reverse("professionals_views:authorizations_list"))
        assertMessages(
            response,
            [
                messages.Message(
                    messages.SUCCESS, f"L’habilitation de « {org.name} » a bien été validée.", extra_tags="toast"
                )
            ],
        )

        org.refresh_from_db()
        assert org.authorization_status == PrescriberAuthorizationStatus.VALIDATED
        assert org.kind == org_kind
        log = PrescriberAuthorizationLog.objects.get()
        assert log.organization == org
        assert log.user == user
        assert log.source == PrescriberAuthorizationLogSource.PROFESSIONAL
        assert log.new_status == PrescriberAuthorizationStatus.VALIDATED
        assert log.authorization_kind == org_kind
        assert log.user_prescriber_organization == (
            user_org if log_org_field == "user_prescriber_organization" else None
        )
        assert log.user_institution == (user_org if log_org_field == "user_institution" else None)
        assert len(mailoutbox) == 1
        assert mailoutbox[0].to == [org.active_members.get().email]


class TestAuthorizationRefuseView(AuthorizationActionMixin):
    def get_url(self, org):
        return reverse("professionals_views:authorizations_refuse", kwargs={"uid": org.uid})

    @pytest.mark.parametrize(
        "user_factory,org_kind,user_org_model,log_org_field",
        [
            (dept_user, PrescriberOrganizationKind.ODC, PrescriberOrganization, "user_prescriber_organization"),
            (ddets_iae_user, PrescriberOrganizationKind.OHPD, Institution, "user_institution"),
        ],
        ids=["DEPT", "DDETS_IAE"],
    )
    @pytest.mark.parametrize(
        "initial_status",
        [
            PrescriberAuthorizationStatus.NOT_SET,
            # Cancel an already validated authorization
            PrescriberAuthorizationStatus.VALIDATED,
        ],
    )
    def test_refuse(self, client, mailoutbox, user_factory, org_kind, user_org_model, log_org_field, initial_status):
        user = user_factory()
        user_org = user_org_model.objects.get()
        org = get_organization(org_kind, initial_status, with_membership=True)
        client.force_login(user)

        response = client.post(self.get_url(org), follow=True)
        assertRedirects(response, reverse("professionals_views:authorizations_list"))
        assertMessages(
            response,
            [
                messages.Message(
                    messages.SUCCESS, f"L’habilitation de « {org.name} » a bien été refusée.", extra_tags="toast"
                )
            ],
        )

        org.refresh_from_db()
        assert org.authorization_status == PrescriberAuthorizationStatus.REFUSED
        assert org.kind == PrescriberOrganizationKind.OTHER
        if initial_status == PrescriberAuthorizationStatus.NOT_SET:
            log = PrescriberAuthorizationLog.objects.get()
        else:
            _initial_log, log = PrescriberAuthorizationLog.objects.all().order_by("timestamp")
        assert log.organization == org
        assert log.user == user
        assert log.source == PrescriberAuthorizationLogSource.PROFESSIONAL
        assert log.new_status == PrescriberAuthorizationStatus.REFUSED
        assert log.authorization_kind == org_kind
        assert log.user_prescriber_organization == (
            user_org if log_org_field == "user_prescriber_organization" else None
        )
        assert log.user_institution == (user_org if log_org_field == "user_institution" else None)
        assert len(mailoutbox) == 1
        assert mailoutbox[0].to == [org.active_members.get().email]

        # A second attempt fails: the organization is out of scope now
        response = client.post(self.get_url(org))
        assert response.status_code == 404
