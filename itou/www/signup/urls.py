from django.urls import path, re_path

from itou.www.signup import views


# https://docs.djangoproject.com/en/dev/topics/http/urls/#url-namespaces-and-included-urlconfs
app_name = "signup"

urlpatterns = [
    path("", views.ChooseUserKindSignupView.as_view(), name="choose_user_kind"),
    # Job seeker.
    path(
        "job_seeker/start",
        views.JobSeekerStartSignupView.as_view(),
        name="job_seeker_start",
    ),
    path(
        "job_seeker/situation",
        views.JobSeekerSituationSignupView.as_view(),
        name="job_seeker_situation",
    ),
    path(
        "job_seeker/criteria",
        views.JobSeekerCriteriaSignupView.as_view(),
        name="job_seeker_criteria",
    ),
    path("job_seeker", views.job_seeker_signup_info, name="job_seeker"),
    path(
        "job_seeker/credentials",
        views.JobSeekerCredentialsSignupView.as_view(),
        name="job_seeker_credentials",
    ),
    path(
        "facilitator/search",
        views.facilitator_search,
        name="facilitator_search",
    ),
    path(
        "facilitator/join",
        views.facilitator_join,
        name="facilitator_join",
    ),
    # Professional generic views
    path(
        "professional/user",
        views.professional_user,
        name="professional_user",
    ),
    path(
        "professional/kind",
        views.ChooseMembershipKindView.as_view(),
        name="choose_pro_membership_kind",
    ),
    # Prescriber.
    path(
        "prescriber/check_already_exists",
        views.prescriber_check_already_exists,
        name="prescriber_check_already_exists",
    ),
    path(
        "prescriber/request_invitation/<int:membership_id>",
        views.prescriber_request_invitation,
        name="prescriber_request_invitation",
    ),
    re_path(
        r"^prescriber/choose_org/(?P<siret>\d{14})?$",
        views.prescriber_choose_org,
        name="prescriber_choose_org",
    ),
    path(
        "prescriber/choose_kind",
        views.prescriber_choose_kind,
        name="prescriber_choose_kind",
    ),
    path(
        "prescriber/confirm_authorization",
        views.prescriber_confirm_authorization,
        name="prescriber_confirm_authorization",
    ),
    path(
        "prescriber/france-travail/search",
        views.prescriber_search_ft_org,
        name="prescriber_search_ft_org",
    ),
    path(
        "prescriber/france-travail/request_invitation/<uuid:uuid>",
        views.prescriber_request_ft_invitation,
        name="prescriber_request_ft_invitation",
    ),
    path(
        "prescriber/join_org",
        views.prescriber_join_org,
        name="prescriber_join_org",
    ),
    # SIAE.
    path("siae/select", views.company_select, name="company_select"),
    path("siae/<int:company_id>/<str:token>", views.CompanyUserView.as_view(), name="employer"),
    path("siae/join/<int:company_id>/<str:token>", views.CompanyJoinView.as_view(), name="company_join"),
]
