from django.core.exceptions import PermissionDenied
from django.db.models import Q

from itou.institutions.enums import InstitutionKind
from itou.prescribers.enums import PrescriberOrganizationKind


def get_authorization_kind(request):
    if (
        request.from_authorized_prescriber  # assert the org authorization is validated
        and request.current_organization.kind == PrescriberOrganizationKind.DEPT
        and request.current_organization.department != ""
        and request.is_current_organization_admin
    ):
        return PrescriberOrganizationKind.ODC
    if (
        request.from_institution
        and request.current_organization.kind == InstitutionKind.DDETS_IAE
        and request.current_organization.department != ""
    ):
        return PrescriberOrganizationKind.OHPD
    return None


def can_access_authorizations_view(request):
    return get_authorization_kind(request) is not None


def get_authorization_filters(request):
    kind = get_authorization_kind(request)
    if kind is None:
        # Fail loudly instead of silently filtering on kind=None
        raise PermissionDenied
    return Q(department=request.current_organization.department, kind=kind)
