from django.urls import path

from itou.www.job_seekers_views import views


app_name = "job_seekers_views"

urlpatterns = [
    path(
        "details/<uuid:public_id>",
        views.JobSeekerDetailTabView.as_view(),
        name="details",
    ),
    path(
        "job_applications/<uuid:public_id>",
        views.JobApplicationTabView.as_view(),
        name="job_applications",
    ),
    path(
        "contracts/<uuid:public_id>",
        views.ContractsTabView.as_view(),
        name="contracts",
    ),
    path(
        "advisors/<uuid:public_id>",
        views.AdvisorsTabView.as_view(),
        name="advisors",
    ),
    path(
        "orientations/<uuid:public_id>",
        views.OrientationsTabView.as_view(),
        name="orientations",
    ),
    path(
        "appointments/<uuid:public_id>",
        views.AppointmentsTabView.as_view(),
        name="appointments",
    ),
    path(
        "appointments/<uuid:public_id>/<int:rdv_insertion_id>",
        views.appointment_details,
        name="appointment_details",
    ),
    path(
        "<uuid:public_id>/assignments/create",
        views.create_or_edit_assignment,
        name="create_assignment",
    ),
    path(
        "<uuid:public_id>/pro-support-report/create",
        views.create_pro_support_report,
        name="create_pro_support_report",
    ),
    path(
        "<uuid:public_id>/pro-support-report/reload-recipient",
        views.reload_pro_support_report_recipient,
        name="reload_pro_support_report_recipient",
    ),
    path(
        "pro-support-report/<uuid:public_id>",
        views.pro_support_report,
        name="pro_support_report",
    ),
    path(
        "pro-support-report/<uuid:public_id>/introduction",
        views.send_pro_support_report_introduction,
        name="send_pro_support_report_introduction",
    ),
    path(
        "pro-support-report/<uuid:public_id>/forward",
        views.forward_pro_support_report,
        name="forward_pro_support_report",
    ),
    path(
        "pro-support-report/<uuid:public_id>/first-read",
        views.record_pro_support_report_first_read,
        name="record_pro_support_report_first_read",
    ),
    path(
        "<uuid:public_id>/assignments/<int:assignment_pk>/edit",
        views.create_or_edit_assignment,
        name="edit_assignment",
    ),
    path(
        "<uuid:public_id>/assignments/<int:assignment_pk>/archive",
        views.archive_assignment,
        name="archive_assignment",
    ),
    path(
        "switch_stalled_status/<uuid:public_id>",
        views.switch_stalled_status,
        name="switch_stalled_status",
    ),
    path("list", views.list_job_seekers, name="list"),
    path(
        "list-organization",
        views.list_job_seekers,
        name="list_organization",
        kwargs={"list_organization": True},
    ),
    # NIR modification request
    path("nir-modification/<uuid:public_id>", views.nir_modification_request, name="nir_modification_request"),
    path(
        "start",
        views.GetOrCreateJobSeekerStartView.as_view(),
        name="get_or_create_start",
    ),
    # For sender
    path("<uuid:session_uuid>/sender/check-nir", views.CheckNIRForSenderView.as_view(), name="check_nir_for_sender"),
    path(
        "<uuid:session_uuid>/sender/search-by-email",
        views.SearchByEmailForSenderView.as_view(),
        name="search_by_email_for_sender",
    ),
    path(
        "<uuid:session_uuid>/sender/create/1",
        views.CreateJobSeekerStep1ForSenderView.as_view(),
        name="create_job_seeker_step_1_for_sender",
    ),
    path(
        "<uuid:session_uuid>/sender/create/2",
        views.CreateJobSeekerStep2ForSenderView.as_view(),
        name="create_job_seeker_step_2_for_sender",
    ),
    path(
        "<uuid:session_uuid>/sender/create/3",
        views.CreateJobSeekerStep3ForSenderView.as_view(),
        name="create_job_seeker_step_3_for_sender",
    ),
    path(
        "<uuid:session_uuid>/sender/create/end",
        views.CreateJobSeekerStepEndForSenderView.as_view(),
        name="create_job_seeker_step_end_for_sender",
    ),
    path(
        "<uuid:session_uuid>/orientation/create/1",
        views.CreateJobSeekerStep1ForOrientationView.as_view(),
        name="create_job_seeker_step_1_for_orientation",
    ),
    path(
        "<uuid:session_uuid>/orientation/create/2",
        views.CreateJobSeekerStep2ForOrientationView.as_view(),
        name="create_job_seeker_step_2_for_orientation",
    ),
    # Direct hire process
    path(
        "<uuid:session_uuid>/hire/check-nir",
        views.CheckNIRForSenderView.as_view(),
        name="check_nir_for_hire",
        kwargs={"hire_process": True},
    ),
    path(
        "<uuid:session_uuid>/hire/search-by-email",
        views.SearchByEmailForSenderView.as_view(),
        name="search_by_email_for_hire",
        kwargs={"hire_process": True},
    ),
    path(
        "<uuid:session_uuid>/hire/create/1",
        views.CreateJobSeekerStep1ForSenderView.as_view(),
        name="create_job_seeker_step_1_for_hire",
        kwargs={"hire_process": True},
    ),
    path(
        "<uuid:session_uuid>/hire/create/2",
        views.CreateJobSeekerStep2ForSenderView.as_view(),
        name="create_job_seeker_step_2_for_hire",
        kwargs={"hire_process": True},
    ),
    path(
        "<uuid:session_uuid>/hire/create/3",
        views.CreateJobSeekerStep3ForSenderView.as_view(),
        name="create_job_seeker_step_3_for_hire",
        kwargs={"hire_process": True},
    ),
    path(
        "<uuid:session_uuid>/hire/create/end",
        views.CreateJobSeekerStepEndForSenderView.as_view(),
        name="create_job_seeker_step_end_for_hire",
        kwargs={"hire_process": True},
    ),
    path(
        "<uuid:session_uuid>/hire/check-infos",
        views.CheckJobSeekerInformationsForHire.as_view(),
        name="check_job_seeker_info_for_hire",
        kwargs={"hire_process": True},
    ),
    # For job seeker
    path(
        "<uuid:session_uuid>/job-seeker/check-nir",
        views.CheckNIRForJobSeekerView.as_view(),
        name="check_nir_for_job_seeker",
    ),
    # Job seeker check/updates
    path(
        "update/start",
        views.UpdateJobSeekerStartView.as_view(),
        name="update_job_seeker_start",
    ),
    path(
        "update/<uuid:session_uuid>/1",
        views.UpdateJobSeekerStep1View.as_view(),
        name="update_job_seeker_step_1",
    ),
    path(
        "update/<uuid:session_uuid>/2",
        views.UpdateJobSeekerStep2View.as_view(),
        name="update_job_seeker_step_2",
    ),
    path(
        "update/<uuid:session_uuid>/3",
        views.UpdateJobSeekerStep3View.as_view(),
        name="update_job_seeker_step_3",
    ),
    path(
        "update/<uuid:session_uuid>/end",
        views.UpdateJobSeekerStepEndView.as_view(),
        name="update_job_seeker_step_end",
    ),
    # Common
    path(
        "<uuid:session_uuid>/create/check-infos",
        views.CheckJobSeekerInformations.as_view(),
        name="check_job_seeker_info",
    ),
    path(
        "display/<int:assignment_id>/<str:mode>",
        views.display_advisor_contact_info,
        name="display_advisor_contact_info",
    ),
]
