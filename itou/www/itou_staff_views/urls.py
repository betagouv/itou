from django.urls import path

from itou.www.itou_staff_views import search_demo, views, vocabulary


app_name = "itou_staff_views"

urlpatterns = [
    path("vocabulary", vocabulary.vocabulary, name="vocabulary"),
    path("search-demo", search_demo.search_demo, name="search_demo"),
    path("vocabulary/rule", vocabulary.vocabulary_rule, name="vocabulary_rule"),
    path(
        "export-job-applications-unknown-to-ft",
        views.export_job_applications_unknown_to_ft,
        name="export_job_applications_unknown_to_ft",
    ),
    path("export-ft-api-rejections", views.export_ft_api_rejections, name="export_ft_api_rejections"),
    path("export-cta", views.export_cta, name="export_cta"),
    path("export-fs-3437", views.export_fs_3437, name="export_fs_3437"),
    path("import-aci-convergence-phc", views.import_aci_convergence_phc, name="import_aci_convergence_phc"),
    path("merge-users", views.merge_users, name="merge_users"),
    path(
        "merge-users/<uuid:user_1_public_id>/<uuid:user_2_public_id>",
        views.merge_users_confirm,
        name="merge_users_confirm",
    ),
]
