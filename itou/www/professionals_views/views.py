from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import UserPassesTestMixin
from django.db.models import OuterRef, Subquery
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.views.generic import DetailView, ListView
from django.views.generic.base import View
from django.views.generic.detail import SingleObjectMixin

from itou.prescribers.enums import PrescriberAuthorizationLogSource
from itou.prescribers.models import PrescriberAuthorizationLog, PrescriberOrganization
from itou.utils.pagination import ItouPaginator, pager
from itou.utils.urls import get_safe_url
from itou.www.professionals_views.utils import can_access_authorizations_view, get_authorization_filters


class BaseAuthorizationMixin(UserPassesTestMixin):
    def get_filters(self):
        return get_authorization_filters(self.request)

    def test_func(self):
        return can_access_authorizations_view(self.request)

    def get_queryset(self):
        return super().get_queryset().filter(self.get_filters()).select_related("created_by")

    def get_back_url(self):
        # Keep the list filters and pagination when going back to the list
        return get_safe_url(self.request, "back_url", fallback_url=reverse("professionals_views:authorizations_list"))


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

    def get_template_names(self):
        if self.request.htmx:
            return ["professionals/includes/authorization_members.html"]
        return super().get_template_names()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["back_url"] = self.get_back_url()
        context["members"] = pager(
            self.object.memberships.select_related("user").order_by("user__last_name", "user__first_name", "pk"),
            self.request.GET.get("page"),
            items_per_page=settings.PAGE_SIZE_DEFAULT,
        )
        context["authorization_log"] = self.object.authorization_logs.order_by("timestamp").last()
        return context


class BaseAuthorizationActionView(BaseAuthorizationMixin, SingleObjectMixin, View):
    http_method_names = ["post"]
    model = PrescriberOrganization
    slug_field = "uid"
    slug_url_kwarg = "uid"
    queryset = PrescriberOrganization.objects

    def get_queryset(self):
        # Lock the organization to prevent concurrent actions on the same authorization
        return super().get_queryset().select_for_update(of=("self",), no_key=True)

    def already_processed_response(self, organization):
        # Stale page or double submit: the authorization was already processed
        messages.info(
            self.request, f"L’habilitation de « {organization.name} » a déjà été traitée.", extra_tags="toast"
        )
        return HttpResponseRedirect(self.get_back_url())


class AuthorizationAcceptView(BaseAuthorizationActionView):
    """Accept a pending authorization"""

    def post(self, request, *args, **kwargs):
        organization = self.get_object()
        if not organization.has_pending_authorization():
            return self.already_processed_response(organization)

        organization.accept_authorization(
            user=request.user,
            source=PrescriberAuthorizationLogSource.PROFESSIONAL,
            user_organization=request.current_organization,
        )
        messages.success(request, f"L’habilitation de « {organization.name} » a bien été validée.", extra_tags="toast")
        return HttpResponseRedirect(self.get_back_url())


class AuthorizationRefuseView(BaseAuthorizationActionView):
    """Refuse a pending or validated authorization"""

    def post(self, request, *args, **kwargs):
        organization = self.get_object()
        if not (organization.is_authorized or organization.has_pending_authorization()):
            return self.already_processed_response(organization)

        organization.refuse_authorization(
            user=request.user,
            source=PrescriberAuthorizationLogSource.PROFESSIONAL,
            user_organization=request.current_organization,
        )
        messages.success(request, f"L’habilitation de « {organization.name} » a bien été refusée.", extra_tags="toast")
        # The organization is now of kind OTHER and no longer visible in the details view
        return HttpResponseRedirect(self.get_back_url())
