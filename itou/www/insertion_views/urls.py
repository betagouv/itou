from django.urls import path

from itou.www.insertion_views import views


app_name = "insertion_views"

urlpatterns = [
    path("structures/<str:structure_uid>/", views.StructureCardView.as_view(), name="structure_card"),
    path("services/<encoded_uid:service_uid>/", views.ServiceDetailView.as_view(), name="service_detail"),
    path("register-mobilization-event/", views.register_mobilization_event, name="register_mobilization_event"),
    path(
        "orientations/<encoded_uid:service_uid>/start/",
        views.start_orientation,
        name="start_orientation",
    ),
    path(
        "orientations/<encoded_uid:service_uid>/contact/",
        views.start_contact_orientation,
        name="start_contact_orientation",
    ),
    path(
        "orientations/<encoded_uid:service_uid>/job-seeker/",
        views.OrientationSelectJobSeekerView.as_view(),
        name="orientation_select_job_seeker",
    ),
    path(
        "orientations/<uuid:session_uuid>/create/<slug:step>/",
        views.OrientationWizardView.as_view(),
        name="orientation_steps",
    ),
    path(
        "orientations/<uuid:session_uuid>/dismiss-disclaimer/",
        views.dismiss_orientation_alert,
        name="orientation_dismiss_disclaimer",
    ),
    path(
        "orientations/<uuid:orientation_id>/",
        views.orientation_details_for_sender,
        name="orientation_details_for_sender",
    ),
    path(
        "orientations/<uuid:orientation_id>/contact/process/",
        views.process_contact_orientation,
        name="process_contact_orientation",
    ),
    path(
        "orientations/document/<uuid:document_id>/",
        views.document_download,
        name="document_download",
    ),
    path(
        "orientations/process/",
        views.orientation_details_for_service_provider,
        name="orientation_details_for_service_provider",
    ),
    path("orientations/refuse/", views.refuse_orientation, name="refuse_orientation"),
    path("orientations/", views.orientations_list, name="orientations_list"),
]
