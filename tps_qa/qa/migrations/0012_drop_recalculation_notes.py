"""Removes the "does not look recalculated" review notes from results stored by older app versions.

Since version 1.13.0 these notes are only added when the setting "Mark pairs for review when the new plan does
not look recalculated" is ticked (off by default). Results compared before that still carried them; this takes
them out, and a pair that was 'Review' only because of them becomes 'Pass'. Nothing else is recalculated.
"""
from django.db import migrations

PREFIXES = (
    "The calculation logs name the same algorithm builds",
    "No algorithm build found in the calculation logs",
    "The calculation logs show the same calculation time",
    "The new export's time comes from",
)


def _keep(reasons):
    return [r for r in (reasons or []) if not str(r).startswith(PREFIXES)]


def drop_notes(apps, schema_editor):
    Pair = apps.get_model("qa", "Pair")
    QASettings = apps.get_model("qa", "QASettings")
    s = QASettings.objects.first()
    if s is not None and s.flag_not_recalculated:
        return
    for p in Pair.objects.all().only("id", "status", "status_reasons", "dose_status", "dose_reasons", "settings_used"):
        dose, both = _keep(p.dose_reasons), _keep(p.status_reasons)
        if dose == (p.dose_reasons or []) and both == (p.status_reasons or []):
            continue
        p.dose_reasons, p.status_reasons = dose, both
        if p.dose_status == "review" and not dose:
            p.dose_status = "pass"
        if p.status == "review" and not both:
            p.status = "pass"
        if isinstance(p.settings_used, dict):
            p.settings_used["flag_not_recalculated"] = False
        p.save(update_fields=["status", "status_reasons", "dose_status", "dose_reasons", "settings_used"])


class Migration(migrations.Migration):
    dependencies = [("qa", "0011_qasettings_flag_not_recalculated")]
    operations = [migrations.RunPython(drop_notes, migrations.RunPython.noop)]
