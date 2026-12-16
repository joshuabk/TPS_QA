from django import forms

from .models import PlanExport, QASettings


class ImportForm(forms.Form):
    folder = forms.CharField(
        max_length=500, label="Export folder",
        help_text=r"The folder the script writes to, as seen from this computer, e.g. Y:\Physics\TPS_Reports",
        widget=forms.TextInput(attrs={"size": 70}))


class SettingsForm(forms.ModelForm):
    class Meta:
        model = QASettings
        fields = ["dose_tolerance_percent", "difference_mode", "pass_rule", "pass_fraction_percent",
                  "high_dose_percent", "low_dose_percent", "field_sum_limit_percent", "high_gradient_percent_per_mm", "flag_not_recalculated", "shared_points_only", "worst_points_shown", "hand_check_points",
                  "upgrade_date", "checksum_note", "default_export_folder"]
        widgets = {"default_export_folder": forms.TextInput(attrs={"size": 60}),
                   "upgrade_date": forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
                   "checksum_note": forms.Textarea(attrs={"rows": 3, "cols": 70})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["upgrade_date"].input_formats = ["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"]

    def clean(self):
        c = super().clean()
        if c.get("dose_tolerance_percent") is not None and c["dose_tolerance_percent"] <= 0:
            self.add_error("dose_tolerance_percent", "Must be greater than 0.")
        lo, hi = c.get("low_dose_percent"), c.get("high_dose_percent")
        if lo is not None and hi is not None and not (0 <= lo < hi <= 100):
            self.add_error("high_dose_percent", "Need 0 ≤ low < high ≤ 100.")
        pf = c.get("pass_fraction_percent")
        if pf is not None and not (0 < pf <= 100):
            self.add_error("pass_fraction_percent", "Must be between 0 and 100.")
        return c


class PlanExportChoice(forms.ModelChoiceField):
    def label_from_instance(self, pe):
        when = f"{pe.exported:%Y-%m-%d %H:%M}" if pe.exported else "?"
        types = ", ".join(sorted(e.get_export_type_display() for e in pe.exports.all()))
        return f"{pe.group} / {pe.plan}  — exported {when}  — {types}"


class ManualPairForm(forms.Form):
    old = PlanExportChoice(queryset=PlanExport.objects.all().prefetch_related("exports"), label="Reference")
    new = PlanExportChoice(queryset=PlanExport.objects.all().prefetch_related("exports"), label="New")
    note = forms.CharField(required=False, max_length=500, widget=forms.TextInput(attrs={"size": 70}))

    def __init__(self, *args, folder=None, **kwargs):
        super().__init__(*args, **kwargs)
        if folder is not None:           # only plans of the import being shown
            qs = PlanExport.objects.filter(folder=folder).prefetch_related("exports")
            self.fields["old"].queryset = qs
            self.fields["new"].queryset = qs

    def clean(self):
        c = super().clean()
        if c.get("old") and c.get("new") and c["old"] == c["new"]:
            raise forms.ValidationError("Choose two different exports.")
        return c


class SignOffForm(forms.Form):
    physicist = forms.CharField(max_length=200)
    signed_on = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}))
    comment = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3, "cols": 70}))
