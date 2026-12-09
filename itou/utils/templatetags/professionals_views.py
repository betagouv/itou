from django import template

from itou.www.professionals_views import utils


register = template.Library()


@register.filter
def can_access_authorizations_view(request):
    return utils.can_access_authorizations_view(request)
