from django.conf import settings
from django.contrib.auth.mixins import UserPassesTestMixin
from django.db.models import OuterRef, Q, Subquery
from django.urls import reverse
from django.views.generic import DetailView, ListView

from itou.prescribers.models import PrescriberAuthorizationLog, PrescriberOrganization
from itou.utils.pagination import ItouPaginator
from itou.www.professionals_views.utils import can_access_authorizations_view, get_authorization_kind


class BaseAuthorizationMixin(UserPassesTestMixin):
    def get_filters(self):
        return Q(
            department=self.request.current_organization.department,
            kind=get_authorization_kind(self.request),
        )

    def test_func(self):
        return can_access_authorizations_view(self.request)

    def get_queryset(self):
        return super().get_queryset().filter(self.get_filters()).select_related("created_by")


class AuthorizationListView(BaseAuthorizationMixin, ListView):
    template_name = "professionals/authorizations_list.html"
    paginate_by = settings.PAGE_SIZE_DEFAULT
    paginator_class = ItouPaginator
    model = PrescriberOrganization
    ordering = ("authorization_status", "name", "pk")

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .annotate(
                authorization_updated_at=Subquery(
                    PrescriberAuthorizationLog.objects.filter(
                        organization=OuterRef("pk"),
                    )
                    .order_by("-timestamp")
                    .values("timestamp")[:1]
                )
            )
        )


class AuthorizationDetailsView(BaseAuthorizationMixin, DetailView):
    template_name = "professionals/authorizations_details.html"
    model = PrescriberOrganization
    slug_field = "uid"
    slug_url_kwarg = "uid"
    queryset = PrescriberOrganization.objects
    context_object_name = "organization"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["back_url"] = reverse("professionals_views:authorizations_list")
        context["members"] = self.object.memberships.all()
        context["authorization_log"] = self.object.authorization_logs.order_by("timestamp").last()
        return context
