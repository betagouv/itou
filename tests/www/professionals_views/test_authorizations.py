import datetime
import random
from functools import partial

import pytest
from django.urls import reverse
from pytest_django.asserts import assertNotContains

from itou.institutions.enums import InstitutionKind
from itou.prescribers.enums import PrescriberAuthorizationStatus, PrescriberOrganizationKind
from tests.prescribers.factories import PrescriberOrganizationFactory
from tests.users.factories import (
    EmployerFactory,
    ItouStaffFactory,
    JobSeekerFactory,
    LaborInspectorFactory,
    PrescriberFactory,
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


class TestAuthorizationListView:
    @pytest.mark.parametrize(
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
        org_fixtures()
        client.force_login(user)

        response = client.get(reverse("professionals_views:authorizations_list"))
        assert pretty_indented(parse_response_to_soup(response, "#main")) == snapshot
