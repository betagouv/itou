import datetime
import random
from functools import partial

import pytest
from django.urls import reverse
from freezegun import freeze_time
from pytest_django.asserts import assertNotContains

from itou.institutions.enums import InstitutionKind
from itou.institutions.models import Institution
from itou.prescribers.enums import (
    PrescriberAuthorizationLogSource,
    PrescriberAuthorizationStatus,
    PrescriberOrganizationKind,
)
from itou.prescribers.models import PrescriberOrganization
from tests.prescribers.factories import PrescriberOrganizationFactory
from tests.users.factories import (
    EmployerFactory,
    ItouStaffFactory,
    JobSeekerFactory,
    LaborInspectorFactory,
    PrescriberFactory,
    ProfessionalFactory,
)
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


def get_organization(kind, status):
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
        assert pretty_indented(parse_response_to_soup(response, "#main")) == snapshot

    def test_accepted_authorization(self, client, snapshot):
        user = dept_user()
        org = get_organization(PrescriberOrganizationKind.ODC, PrescriberAuthorizationStatus.VALIDATED)

        client.force_login(user)
        response = client.get(reverse("professionals_views:authorizations_details", kwargs={"uid": org.uid}))
        assert pretty_indented(parse_response_to_soup(response, "#main")) == snapshot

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

    # FIXME(alaurent) test members pagination on 21+
