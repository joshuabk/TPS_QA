from django.urls import path

from . import views

app_name = "qa"
urlpatterns = [
    path("", views.overview, name="overview"),
    path("import/", views.import_view, name="import"),
    path("import/status/<int:pk>/", views.import_status, name="import_status"),
    path("groups/", views.groups_report, name="groups"),
    path("groups/reports/", views.group_sheets, name="group_sheets"),
    path("groups/labels/", views.group_labels, name="group_labels"),
    path("mppg/", views.mppg_report, name="mppg"),
    path("import/select/", views.select_analysis, name="select_analysis"),
    path("import/delete/", views.delete_analysis, name="delete_analysis"),
    path("exports/", views.exports_list, name="exports"),
    path("pair/new/", views.manual_pair, name="manual_pair"),
    path("pair/<int:pk>/", views.pair_detail, name="pair"),
    path("pair/<int:pk>/check/", views.pair_check, name="pair_check"),
    path("pair/<int:pk>/points.csv", views.pair_points_csv, name="pair_points_csv"),
    path("constraints/", views.constraints_overview, name="constraints"),
    path("constraints/pair/<int:pk>/", views.constraint_pair, name="constraint_pair"),
    path("constraints/plan/<int:pk>/", views.constraint_plan, name="constraint_plan"),
    path("ct/", views.ct_overview, name="ct"),
    path("ct/pair/<int:pk>/", views.ct_pair, name="ct_pair"),
    path("ct/plan/<int:pk>/", views.ct_plan, name="ct_plan"),
    path("audit/", views.audit_view, name="audit"),
    path("pair/<int:pk>/delete/", views.pair_delete, name="pair_delete"),
    path("pair/<int:pk>/hide/", views.pair_toggle_hidden, name="pair_hide"),
    path("pair/<int:pk>/threshold/", views.pair_threshold, name="pair_threshold"),
    path("pair/<int:pk>/review/", views.pair_review, name="pair_review"),
    path("pair/<int:pk>/recompare/", views.pair_recompare, name="pair_recompare"),
    path("recompare/", views.recompare_all, name="recompare_all"),
    path("settings/", views.settings_view, name="settings"),
    path("report/", views.report, name="report"),
    path("summary.csv", views.summary_csv, name="summary_csv"),
    path("export/<int:pk>/report.html", views.export_html, name="export_html"),
]
