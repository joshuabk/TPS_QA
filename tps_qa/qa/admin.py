from django.contrib import admin

from .models import ConstraintComparison, ConstraintRow, Export, ImportRun, Pair, PlanExport, QASettings, SignOff


@admin.register(PlanExport)
class PlanExportAdmin(admin.ModelAdmin):
    list_display = ("group", "plan", "exported", "site", "calc_order", "photon_model", "total_mu")
    list_filter = ("group", "site")


@admin.register(Export)
class ExportAdmin(admin.ModelAdmin):
    list_display = ("plan_export", "export_type", "spacing_mm", "points")
    list_filter = ("export_type",)


@admin.register(Pair)
class PairAdmin(admin.ModelAdmin):
    list_display = ("__str__", "how_paired", "status", "max_abs_diff_percent", "hidden")
    list_filter = ("status", "how_paired", "hidden")


admin.site.register([ImportRun, ConstraintRow, ConstraintComparison, QASettings, SignOff])
