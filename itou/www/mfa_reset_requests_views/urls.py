from django.urls import path

from itou.www.mfa_reset_requests_views import views


app_name = "mfa_reset_requests_views"

urlpatterns = [
    path("", views.reset_requests_list, name="list"),
    path("<int:reset_request_pk>", views.reset_request_details, name="details"),
]
