from django.urls import path
from django.views.generic import RedirectView

from itou.www.prescribers_views import views


# https://docs.djangoproject.com/en/dev/topics/http/urls/#url-namespaces-and-included-urlconfs
app_name = "prescribers_views"

urlpatterns = [
    path("overview", views.overview, name="overview"),
    path("edit_organization", views.edit_organization, name="edit_organization"),
    path("colleagues", views.MemberList.as_view(), name="members"),
    path("<int:org_id>/card", views.card, name="card"),
    path("deactivate_member/<uuid:public_id>", views.deactivate_member, name="deactivate_member"),
    path("admin_role/<str:action>/<uuid:public_id>", views.update_admin_role, name="update_admin_role"),
    # Replaced by the authorizations list: keep old bookmarks working until end of january 2027
    path(
        "list_accredited_organizations",
        RedirectView.as_view(pattern_name="professionals_views:authorizations_list", permanent=True),
    ),
]
