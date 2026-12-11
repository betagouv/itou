from django import template

from itou.prescribers.enums import PrescriberAuthorizationStatus
from itou.prescribers.models import PrescriberOrganization
from itou.www.professionals_views import utils


register = template.Library()


@register.filter
def can_access_authorizations_view(request):
    return utils.can_access_authorizations_view(request)


@register.simple_tag
def pending_authorizations_count(request):
    if not utils.can_access_authorizations_view(request):
        return 0
    return (
        PrescriberOrganization.objects.filter(utils.get_authorization_filters(request))
        .filter(authorization_status=PrescriberAuthorizationStatus.NOT_SET)
        .count()
    )
