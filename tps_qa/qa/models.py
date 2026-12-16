"""Database tables of the TPS QA app.

Grid files stay on disk. The database holds what identifies each export, the
constraint rows, and the stored results of each comparison. There is never one
row per dose point.
"""
import re

from django.db import models


class QASettings(models.Model):
    """One row only. Edited on the Settings page; every comparison copies the values it used."""

    MODE_LOCAL = "local"
    MODE_GLOBAL = "global"
    MODE_CHOICES = [
        (MODE_LOCAL, "Percent of the local (reference) dose at each point"),
        (MODE_GLOBAL, "Percent of the reference plan's maximum dose"),
    ]
    RULE_ALL = "all"
    RULE_FRACTION = "fraction"
    RULE_CHOICES = [
        (RULE_ALL, "Every point within tolerance"),
        (RULE_FRACTION, "A stated percentage of points within tolerance"),
    ]

    dose_tolerance_percent = models.FloatField(default=1.0, help_text="MPPG 5.b routine QA: 1%.")
    difference_mode = models.CharField(max_length=10, choices=MODE_CHOICES, default=MODE_LOCAL)
    pass_rule = models.CharField(max_length=10, choices=RULE_CHOICES, default=RULE_ALL)
    pass_fraction_percent = models.FloatField(
        default=99.0, help_text="Only used when the pass rule is a percentage of points.")
    high_dose_percent = models.FloatField(
        default=50.0, help_text="Points at or above this percent of the reference maximum are 'high dose'.")
    low_dose_percent = models.FloatField(
        default=20.0, help_text="Points below this percent of the reference maximum are 'low dose'; between is 'medium'.")
    field_sum_limit_percent = models.FloatField(
        default=1.0, help_text="Field dose columns whose sum differs from the plan dose by more than this "
                               "(percent of max) are not compared field by field.")
    high_gradient_percent_per_mm = models.FloatField(
        default=2.0, verbose_name="High-gradient limit (% of maximum per mm)",
        help_text="Points where the reference dose changes by at least this much per mm count as high-gradient "
                  "(penumbra, build-up, field edges) and are reported separately.")
    shared_points_only = models.BooleanField(
        default=True, verbose_name="Compare only the points both files share",
        help_text="On: a point that is in only one of the two files is counted and shown, but not compared. "
                  "Off: such a point is compared as if the missing dose were at the export threshold.")
    flag_not_recalculated = models.BooleanField(
        default=False, verbose_name="Mark pairs for review when the new plan does not look recalculated",
        help_text="When ticked, a pair gets 'Review' if Eclipse's calculation logs show the same algorithm version "
                  "or the same calculation time for the reference and the new plan. Leave unticked to check "
                  "this yourself; the calculation times and algorithm versions are always shown.")
    worst_points_shown = models.PositiveIntegerField(default=25)
    hand_check_points = models.PositiveIntegerField(
        default=6, help_text="How many points per plan pair are put on the hand-check sheet.")
    upgrade_date = models.DateTimeField(
        null=True, blank=True, verbose_name="Date and time of the TPS upgrade",
        help_text="When the upgrade was finished, e.g. 2026-12-05 18:00. Calculations before this time are labelled "
                  "'before upgrade', later ones 'after upgrade'. Leave empty if there has been no upgrade yet.")
    checksum_note = models.TextField(
        blank=True, verbose_name="File integrity (checksum) check",
        help_text="MPPG 5.b section 9 also asks for a checksum check of the TPS files. This app cannot do that. "
                  "Write here who did it, when and the result; it is printed on the MPPG 5.b report.")
    current_folder = models.CharField(max_length=500, blank=True,
                                      help_text="The import (export folder) the pages are showing now.")
    default_export_folder = models.CharField(max_length=500, blank=True,
                                             help_text="The folder the Import page opens at. It is set automatically "
                                                       "to the last folder you imported.")

    class Meta:
        verbose_name = "QA settings"
        verbose_name_plural = "QA settings"

    def __str__(self):
        return "QA settings"

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @classmethod
    def get_cached_upgrade_date(cls):
        """The upgrade date, read at most once every 2 seconds (it is asked for once per table row)."""
        import time
        now = time.monotonic()
        c = getattr(cls, "_upgrade_cache", None)
        if c is None or now - c[0] > 2:
            c = (now, cls.get().upgrade_date)
            cls._upgrade_cache = c
        return c[1]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        type(self)._upgrade_cache = None

    def as_dict(self):
        return {
            "dose_tolerance_percent": self.dose_tolerance_percent,
            "difference_mode": self.difference_mode,
            "pass_rule": self.pass_rule,
            "pass_fraction_percent": self.pass_fraction_percent,
            "high_dose_percent": self.high_dose_percent,
            "low_dose_percent": self.low_dose_percent,
            "field_sum_limit_percent": self.field_sum_limit_percent,
            "high_gradient_percent_per_mm": self.high_gradient_percent_per_mm,
            "flag_not_recalculated": self.flag_not_recalculated,
            "shared_points_only": self.shared_points_only,
            "worst_points_shown": self.worst_points_shown,
            "hand_check_points": self.hand_check_points,
        }


class ImportRun(models.Model):
    """One reading of an export folder."""

    folder = models.CharField(max_length=500)
    started = models.DateTimeField(auto_now_add=True)
    finished = models.DateTimeField(null=True, blank=True)
    json_found = models.IntegerField(default=0)
    imported = models.IntegerField(default=0)
    already_known = models.IntegerField(default=0)
    problems = models.JSONField(default=list, blank=True)   # list of {"file": ..., "problem": ...}
    pairs_created = models.IntegerField(default=0)
    # progress shown on the Import page while the import runs in the background
    stage = models.CharField(max_length=20, blank=True)     # reading, pairing, comparing, done, failed ('' = older run)
    progress_done = models.IntegerField(default=0)
    progress_total = models.IntegerField(default=0)
    progress_note = models.CharField(max_length=300, blank=True)
    error = models.TextField(blank=True)

    class Meta:
        ordering = ["-started"]

    def __str__(self):
        return f"Import of {self.folder} at {self.started:%Y-%m-%d %H:%M}"

    @property
    def running(self):
        return self.stage in ("reading", "pairing", "comparing")

    STAGE_TEXT = {"reading": "Reading export files", "pairing": "Pairing reference and new calculations",
                  "comparing": "Comparing pairs", "done": "Finished", "failed": "Stopped with an error"}

    def status_dict(self):
        pct = int(100 * self.progress_done / self.progress_total) if self.progress_total else 0
        return {"id": self.pk, "stage": self.stage, "stage_text": self.STAGE_TEXT.get(self.stage, ""),
                "done": self.progress_done, "total": self.progress_total, "percent": pct,
                "note": self.progress_note, "running": self.running, "error": self.error}


class PlanExport(models.Model):
    """Everything one script run wrote for one plan (up to three exports: dose grid, CT grid, constraint set).

    The script gives all exports of one plan in one run the same 'exported' time, so
    (patient, group, plan UID, exported) identifies the plan export.
    """

    # the export folder this plan was imported from; each folder is its own, separate analysis
    folder = models.CharField(max_length=500, blank=True, db_index=True)
    patient_name = models.CharField(max_length=200, blank=True)
    patient_id = models.CharField(max_length=100, blank=True)
    group = models.CharField("group (course)", max_length=200)
    plan = models.CharField(max_length=200)
    plan_uid = models.CharField(max_length=200, blank=True)
    exported = models.DateTimeField(null=True, blank=True)
    exported_by = models.CharField(max_length=200, blank=True)
    script = models.CharField(max_length=100, blank=True)
    eclipse_version = models.CharField(max_length=100, blank=True)
    esapi_version = models.CharField(max_length=100, blank=True)

    site = models.CharField(max_length=100, blank=True)
    approval_status = models.CharField(max_length=100, blank=True)
    rx_dose_cgy = models.FloatField(null=True, blank=True)
    fractions = models.FloatField(null=True, blank=True)

    calculated = models.DateTimeField(null=True, blank=True, help_text="Time from the JSON (see source)")
    calculated_source = models.CharField(max_length=50, blank=True)
    log_calculated = models.DateTimeField(null=True, blank=True,
                                          help_text="Latest dose calculation time found in the calculation logs")
    algorithm_builds = models.JSONField(default=list, blank=True)    # e.g. ["AAA.FieldVolumeDose 16.1.0.37"]
    calc_order = models.IntegerField(null=True, blank=True)
    calc_order_of = models.IntegerField(null=True, blank=True)
    counterpart_plan = models.CharField(max_length=200, blank=True)
    counterpart_uid = models.CharField(max_length=200, blank=True)

    structure_set_id = models.CharField(max_length=200, blank=True)
    structure_set_uid = models.CharField(max_length=200, blank=True)
    image_id = models.CharField(max_length=200, blank=True)
    image_series_uid = models.CharField(max_length=200, blank=True)
    frame_of_reference_uid = models.CharField(max_length=200, blank=True)
    imaging_device = models.CharField(max_length=200, blank=True)

    photon_model = models.CharField(max_length=200, blank=True)
    electron_model = models.CharField(max_length=200, blank=True)
    plan_normalization = models.FloatField(null=True, blank=True)
    total_mu = models.FloatField(null=True, blank=True)

    # the common part of the JSON (fields, options, assigned HU, logs ...), kept as written
    common_json = models.JSONField(default=dict)

    class Meta:
        ordering = ["group", "plan", "exported"]
        constraints = [models.UniqueConstraint(
            fields=["folder", "patient_id", "group", "plan_uid", "plan", "exported"], name="unique_plan_export_in_folder")]

    def __str__(self):
        when = f"{self.exported:%Y-%m-%d %H:%M}" if self.exported else "?"
        return f"{self.group} / {self.plan} (exported {when})"

    def export_of_type(self, export_type):
        return self.exports.filter(export_type=export_type).order_by("-id").first()

    @property
    def dose_export(self):
        return self.export_of_type(Export.DOSE)

    @property
    def ct_export(self):
        return self.export_of_type(Export.CT)

    @property
    def constraint_export(self):
        return self.export_of_type(Export.CONSTRAINT)


class Export(models.Model):
    """One JSON file and the data files it names."""

    DOSE = "dose_grid"
    CT = "ct_grid"
    CONSTRAINT = "constraint_set"
    TYPE_CHOICES = [(DOSE, "Dose grid"), (CT, "CT number grid"), (CONSTRAINT, "Constraint set")]

    plan_export = models.ForeignKey(PlanExport, on_delete=models.CASCADE, related_name="exports")
    import_run = models.ForeignKey(ImportRun, on_delete=models.SET_NULL, null=True, blank=True)
    export_type = models.CharField(max_length=20, choices=TYPE_CHOICES)
    json_path = models.CharField(max_length=1000, unique=True)
    json_sha256 = models.CharField(max_length=64)
    csv_path = models.CharField(max_length=1000, blank=True)
    csv_sha256 = models.CharField(max_length=64, blank=True)     # fingerprint of the data file when imported
    csv_bytes = models.BigIntegerField(null=True, blank=True)
    html_path = models.CharField(max_length=1000, blank=True)

    # grid exports
    spacing_mm = models.FloatField(null=True, blank=True)
    body_structure = models.CharField(max_length=200, blank=True)
    points = models.IntegerField(null=True, blank=True)
    points_in_body = models.IntegerField(null=True, blank=True)
    threshold_percent = models.FloatField(null=True, blank=True)
    threshold_cgy = models.FloatField(null=True, blank=True)
    max_dose_cgy = models.FloatField(null=True, blank=True)
    field_sum_diff_percent = models.FloatField(null=True, blank=True)

    # constraint set exports
    constraint_set_name = models.CharField(max_length=200, blank=True)

    specific_json = models.JSONField(default=dict)   # 'grid' or 'constraintSet' member, as written

    class Meta:
        ordering = ["plan_export", "export_type"]

    def __str__(self):
        return f"{self.get_export_type_display()}: {self.plan_export}"


class ConstraintRow(models.Model):
    export = models.ForeignKey(Export, on_delete=models.CASCADE, related_name="constraint_rows")
    row_number = models.IntegerField()
    constraint_set = models.CharField(max_length=200)
    protocol_structure = models.CharField(max_length=200)
    matched_structure = models.CharField(max_length=200, blank=True)
    structure_volume_cc = models.FloatField(null=True, blank=True)
    metric = models.CharField(max_length=100)
    dose_level_cgy = models.FloatField(null=True, blank=True)
    comparison = models.CharField(max_length=5, blank=True)
    limit = models.FloatField(null=True, blank=True)
    plan_value = models.FloatField(null=True, blank=True)
    unit = models.CharField(max_length=20, blank=True)
    result = models.CharField(max_length=30)
    note = models.TextField(blank=True)

    class Meta:
        ordering = ["export", "row_number"]

    @property
    def key(self):
        return (self.constraint_set, self.protocol_structure, self.matched_structure, self.metric,
                self.dose_level_cgy)


class Pair(models.Model):
    """An older plan export compared with a newer one."""

    HOW_SAME_TEST = "same_test"
    HOW_COUNTERPART = "counterpart"
    HOW_ACROSS = "across_runs"
    HOW_MANUAL = "manual"
    HOW_SEED = "seed"
    INFO = "info"
    HOW_CHOICES = [
        (HOW_SEED, "Monte Carlo seed comparison (plan names ending in s1 / s2)"),
        (HOW_SAME_TEST, "Same test in one course (same image and fields)"),
        (HOW_COUNTERPART, "Script's newest-two pairing (no longer used)"),
        (HOW_ACROSS, "Same plan in two export runs"),
        (HOW_MANUAL, "Chosen by hand"),
    ]
    PASS = "pass"
    REVIEW = "review"
    FAIL = "fail"
    NOT_COMPARABLE = "not_comparable"
    PENDING = "pending"
    STATUS_CHOICES = [(PASS, "Pass"), (REVIEW, "Review"), (FAIL, "Fail"),
                      (NOT_COMPARABLE, "Not comparable"), (PENDING, "Not compared yet"),
                      (INFO, "For information")]

    old = models.ForeignKey(PlanExport, on_delete=models.CASCADE, related_name="pairs_as_old")
    new = models.ForeignKey(PlanExport, on_delete=models.CASCADE, related_name="pairs_as_new")
    how_paired = models.CharField(max_length=20, choices=HOW_CHOICES)
    created = models.DateTimeField(auto_now_add=True)
    hidden = models.BooleanField(default=False, help_text="Hidden pairs are left out of the overview and report.")
    note = models.TextField(blank=True)
    dose_threshold_percent = models.FloatField(
        null=True, blank=True, help_text="Dose threshold for this pair only, in percent of the maximum dose. "
                                         "Blank = the threshold the export script used.")

    compared_at = models.DateTimeField(null=True, blank=True)
    settings_used = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=PENDING)
    status_reasons = models.JSONField(default=list, blank=True)
    # the dose-grid side on its own (dose points, fields, plan inputs); CT numbers and constraints are judged separately
    dose_status = models.CharField(max_length=20, blank=True)
    dose_reasons = models.JSONField(default=list, blank=True)
    comparable = models.BooleanField(default=False)
    not_comparable_reasons = models.JSONField(default=list, blank=True)

    # headline numbers (also inside dose_result)
    max_abs_diff_percent = models.FloatField(null=True, blank=True)
    max_abs_diff_cgy = models.FloatField(null=True, blank=True)
    percent_within_tolerance = models.FloatField(null=True, blank=True)
    points_outside_tolerance = models.IntegerField(null=True, blank=True)
    mu_change = models.FloatField(null=True, blank=True)
    input_difference_count = models.IntegerField(default=0)

    input_differences = models.JSONField(default=list, blank=True)
    dose_result = models.JSONField(default=dict, blank=True)
    ct_result = models.JSONField(default=dict, blank=True)
    control_point_result = models.JSONField(default=dict, blank=True)
    constraint_summary = models.JSONField(default=dict, blank=True)
    trace = models.JSONField(default=dict, blank=True)   # files and fingerprints used, app version, hand-check points
    error = models.TextField(blank=True)

    class Meta:
        ordering = ["new__group", "new__plan", "-created"]
        constraints = [models.UniqueConstraint(fields=["old", "new"], name="unique_pair")]

    def __str__(self):
        return f"{self.old} -> {self.new}"


def _constraint_numbers(self):
    """Values outside tolerance and largest % change; recomputed from the rows for results saved by an older version."""
    c = self.constraint_summary or {}
    if "values_outside" in c:
        return c["values_outside"], c.get("largest_change_percent", 0), c.get("tolerance_percent", 1.0)
    tol = (self.settings_used or {}).get("dose_tolerance_percent", 1.0)
    outside, largest = 0, 0.0
    for r in self.constraint_comparisons.all():
        if r.change in (None, 0):
            continue
        cp = r.change_percent
        if cp is None or abs(cp) > tol:
            outside += 1
        if cp is not None:
            largest = max(largest, abs(cp))
    return outside, largest, tol


def _pair_constraint_status(self):
    """Status of the constraint-set comparison alone, judged on the dose and volume values: '' when nothing to compare."""
    c = self.constraint_summary or {}
    if not c:
        return ""
    if _constraint_numbers(self)[0]:
        return Pair.FAIL
    if c.get("values_changed") or c.get("volumes_changed") or c.get("only_old") or c.get("only_new"):
        return Pair.REVIEW
    return Pair.PASS


def _pair_constraint_reasons(self):
    c = self.constraint_summary or {}
    if not c:
        return []
    outside, largest, tol = _constraint_numbers(self)
    out = []
    if outside:
        out.append(f"{outside} value(s) changed by more than {tol:g}% (largest {largest:.3g}%).")
    elif c.get("values_changed"):
        out.append(f"{c['values_changed']} value(s) changed, all within {tol:g}%.")
    if c.get("volumes_changed"):
        out.append(f"{c['volumes_changed']} structure volume(s) changed.")
    if c.get("only_old") or c.get("only_new"):
        out.append(f"{c.get('only_old', 0) + c.get('only_new', 0)} constraint line(s) are in only one of the two plans.")
    return out


def _pair_constraint_outside(self):
    return _constraint_numbers(self)[0]


def _pair_constraint_largest_pct(self):
    return _constraint_numbers(self)[1]


def _pair_constraint_tol(self):
    return _constraint_numbers(self)[2]


def _pe_calc_time(self):
    """Best known time of the last dose calculation: from the calculation logs, else the time in the export."""
    return self.log_calculated or self.calculated


def _pe_calc_time_source(self):
    if self.log_calculated:
        return "calculation logs"
    return self.calculated_source or ""


def _pe_upgrade_side(self):
    """'before' or 'after' the upgrade date in the settings; '' when no date is set or the time is unknown."""
    up = QASettings.get_cached_upgrade_date()
    t = _pe_calc_time(self)
    if not up or not t:
        return ""
    return "before" if t < up else "after"


def _pe_energies(self):
    out = []
    for f in (self.common_json or {}).get("fields") or []:
        e = f.get("energy")
        if e and e not in out:
            out.append(e)
    return out


_MACHINE_NAME = re.compile(r"Machine name\s*:\s*([^\s,;\"]+)", re.I)


def _pe_machines(self):
    """Treatment machine names written by Eclipse in the calculation logs ("Machine name: ...")."""
    out = []
    for log in (self.common_json or {}).get("calculationLogs") or []:
        lines = log.get("lines") if isinstance(log, dict) else None
        if isinstance(lines, str):
            lines = [lines]
        for line in lines or []:
            for name in _MACHINE_NAME.findall(str(line)):
                if name not in out:
                    out.append(name)
    return out


def linac_type_from_name(name):
    """Linac type worked out from a machine name, by the department's naming: TB or TrueBeam = Varian TrueBeam,
    iX = Varian iX, EX = Varian EX, Elekta = Elekta. '' when the name fits none of these."""
    n = str(name or "")
    if re.search(r"elekta", n, re.I):
        return "Elekta"
    if re.search(r"truebeam", n, re.I) or re.search(r"(^|[_\-\d])TB(?=[_\-\d]|$)", n):
        return "Varian TrueBeam"
    if re.search(r"iX(?![a-z])", n):
        return "Varian iX"
    if re.search(r"EX(?![a-z])", n):
        return "Varian EX"
    return ""


class MachineGroupLabel(models.Model):
    """The type of linac a course group stands for, typed in by the physicist (it is not in the exports)."""
    group = models.CharField(max_length=200, unique=True)
    linac_type = models.CharField(max_length=200, blank=True)

    def __str__(self):
        return f"{self.group}: {self.linac_type}"


PlanExport.machines = property(_pe_machines)
PlanExport.calc_time = property(_pe_calc_time)
PlanExport.calc_time_source = property(_pe_calc_time_source)
PlanExport.upgrade_side = property(_pe_upgrade_side)
PlanExport.energies = property(_pe_energies)


def _pair_upgrade_check(self):
    """'ok' when the reference is from before the upgrade and the new one from after; otherwise what is wrong."""
    a, b = self.old.upgrade_side, self.new.upgrade_side
    if not a or not b:
        return ""
    if a == "before" and b == "after":
        return "ok"
    if a == b:
        return f"both {a} upgrade"
    return "reference after, new before"


Pair.upgrade_check = property(_pair_upgrade_check)


CT_INPUT_PREFIXES = ("Imaging device", "Assigned CT number")


def _pair_ct_inputs(self):
    """The plan inputs that decide how CT numbers become density: imaging device (calibration curve) and assigned CT numbers."""
    return [d for d in (self.input_differences or []) if d.get("item", "").startswith(CT_INPUT_PREFIXES)]


def _ct_file_changed(c, which):
    rec = (c.get("files") or {}).get(which) or {}
    return rec.get("unchanged_since_import") is False or rec.get("json_unchanged_since_import") is False


def _pair_ct_status(self):
    """Status of the CT comparison alone: '' when one or both plans have no CT grid."""
    c = self.ct_result or {}
    if not c:
        return ""
    if c.get("not_comparable"):
        return Pair.NOT_COMPARABLE
    if c.get("error"):
        return Pair.REVIEW
    if not c.get("identical"):
        return Pair.FAIL
    if c.get("density_table_changed") or any(d.get("differs") for d in _pair_ct_inputs(self)):
        return Pair.REVIEW
    if _ct_file_changed(c, "old") or _ct_file_changed(c, "new"):
        return Pair.REVIEW
    return Pair.PASS


def _pair_ct_reasons(self):
    c = self.ct_result or {}
    if not c:
        return []
    out = []
    if c.get("not_comparable"):
        return ["Not compared: " + "; ".join(c["not_comparable"])]
    if c.get("error"):
        return ["CT grid comparison failed: " + c["error"]]
    if c.get("points_differ"):
        out.append(f"{c['points_differ']} CT number(s) differ (largest {c.get('max_abs_hu_diff')} HU).")
    if c.get("points_old_only") or c.get("points_new_only"):
        out.append(f"{c.get('points_old_only', 0)} point(s) only in reference, {c.get('points_new_only', 0)} only in new.")
    if c.get("density_points_differ"):
        out.append(f"Relative electron density differs at {c['density_points_differ']} point(s).")
    if c.get("density_table_changed"):
        out.append("The typed CT-to-density table differs between the exports.")
    for which, label in (("old", "reference"), ("new", "new")):
        if _ct_file_changed(c, which):
            out.append(f"The {label} CT grid files have changed on disk since they were imported.")
    for d in _pair_ct_inputs(self):
        if d.get("differs"):
            out.append(f"{d['item']}: {d['old']} in reference, {d['new']} in new.")
    return out


Pair.ct_inputs = property(_pair_ct_inputs)
Pair.ct_status = property(_pair_ct_status)
Pair.ct_reasons = property(_pair_ct_reasons)


def _pair_dose_status_base(self):
    return self.dose_status or self.status


def _pair_dose_reasons_base(self):
    return list((self.dose_reasons if self.dose_status else self.status_reasons) or [])


def _pair_accepted_review(self):
    """The physicist's review that covers the current 'Review' reasons of this pair, or None.
    A review lapses by itself when the reasons change (for example after comparing again with other results)."""
    if not hasattr(self, "_accepted_review"):
        self._accepted_review = None
        if self.pk and _pair_dose_status_base(self) == Pair.REVIEW:
            latest = self.reviews.order_by("-reviewed_at").first()
            if latest is not None and not latest.withdrawn and list(latest.reasons or []) == _pair_dose_reasons_base(self):
                self._accepted_review = latest
    return self._accepted_review


def _pair_dose_status_shown(self):
    return "reviewed" if _pair_accepted_review(self) else _pair_dose_status_base(self)


def _pair_dose_reasons_shown(self):
    reasons = _pair_dose_reasons_base(self)
    r = _pair_accepted_review(self)
    if r:
        reasons.append(f"Reviewed by {r.reviewed_by} on {r.reviewed_at:%Y-%m-%d %H:%M}"
                       + (f": {r.comment}" if r.comment else ""))
    return reasons


Pair.constraint_status = property(_pair_constraint_status)
Pair.constraint_reasons = property(_pair_constraint_reasons)
Pair.constraint_outside = property(_pair_constraint_outside)
Pair.constraint_largest_pct = property(_pair_constraint_largest_pct)
Pair.constraint_tol = property(_pair_constraint_tol)
Pair.dose_status_shown = property(_pair_dose_status_shown)
Pair.dose_reasons_shown = property(_pair_dose_reasons_shown)
def _pair_same_calc_time(self):
    """True when the reference and the new plan carry the same calculation time: the new plan was most likely
    copied with its dose and not recalculated. Uses the calculation-log times when both plans have one."""
    a, b = self.old.log_calculated, self.new.log_calculated
    if a and b:
        return a == b
    a, b = _pe_calc_time(self.old), _pe_calc_time(self.new)
    return bool(a and b and a == b)


_SEED_NAME = re.compile(r"\ds([12])$", re.I)


def seed_role(plan_name):
    """"s1" or "s2" for a Monte Carlo seed test plan (plan name ending in a digit and s1 or s2, such as "E9_18s1"), else ""."""
    m = _SEED_NAME.search((plan_name or "").strip())
    return "s" + m.group(1) if m else ""


def _pair_seed_kind(self):
    """"same_seed": both plans are seed test plans (s1 against s2, calculated from the same seed, so they should be
    identical). "different_seed": one seed test plan against the ordinary calculation, which started from another
    seed, so statistical noise is expected. "" for every ordinary pair."""
    a, b = seed_role(self.old.plan), seed_role(self.new.plan)
    if a and b:
        return "same_seed"
    return "different_seed" if a or b else ""


PlanExport.seed_role = property(lambda self: seed_role(self.plan))
Pair.seed_kind = property(_pair_seed_kind)
Pair.seed_label = property(lambda self: {"same_seed": "same seed", "different_seed": "different seed"}.get(_pair_seed_kind(self), ""))
Pair.same_calc_time = property(_pair_same_calc_time)
Pair.accepted_review = property(_pair_accepted_review)
Pair.needs_review = property(lambda self: _pair_dose_status_base(self) == Pair.REVIEW)
Pair.STATUS_LABELS = dict(Pair.STATUS_CHOICES)
Pair.STATUS_LABELS["reviewed"] = "Reviewed"


class ConstraintComparison(models.Model):
    pair = models.ForeignKey(Pair, on_delete=models.CASCADE, related_name="constraint_comparisons")
    constraint_set = models.CharField(max_length=200)
    protocol_structure = models.CharField(max_length=200)
    matched_structure = models.CharField(max_length=200, blank=True)
    metric = models.CharField(max_length=100)
    dose_level_cgy = models.FloatField(null=True, blank=True)
    limit = models.FloatField(null=True, blank=True)
    unit = models.CharField(max_length=20, blank=True)
    old_value = models.FloatField(null=True, blank=True)
    new_value = models.FloatField(null=True, blank=True)
    change = models.FloatField(null=True, blank=True)
    old_result = models.CharField(max_length=30, blank=True)
    new_result = models.CharField(max_length=30, blank=True)
    result_flipped = models.BooleanField(default=False)
    old_volume_cc = models.FloatField(null=True, blank=True)
    new_volume_cc = models.FloatField(null=True, blank=True)
    volume_changed = models.BooleanField(default=False)
    only_in = models.CharField(max_length=10, blank=True)   # "old", "new" or ""

    class Meta:
        ordering = ["pair", "id"]

    @property
    def volume_change(self):
        if self.old_volume_cc is None or self.new_volume_cc is None:
            return None
        return round(self.new_volume_cc - self.old_volume_cc, 3)

    @property
    def outside(self):
        """Value changed by more than the tolerance used for the pair (set by the view as _tol; 1% otherwise)."""
        if self.change in (None, 0):
            return False
        cp = self.change_percent
        return cp is None or abs(cp) > getattr(self, "_tol", 1.0)

    @property
    def change_percent(self):
        if self.change is None or not self.old_value:
            return None
        return 100.0 * self.change / abs(self.old_value)


class SignOff(models.Model):
    physicist = models.CharField(max_length=200)
    signed_on = models.DateField()
    comment = models.TextField(blank=True)
    recorded = models.DateTimeField(auto_now_add=True)
    pairs = models.ManyToManyField(Pair, blank=True, related_name="sign_offs")
    summary = models.JSONField(default=dict, blank=True)   # counts by status at the time of sign-off

    class Meta:
        ordering = ["-recorded"]

    def __str__(self):
        return f"{self.physicist}, {self.signed_on}"


class RemovedPair(models.Model):
    """A pair the physicist deleted. Automatic pairing does not make it again; pairing the two plans by hand does."""
    old = models.ForeignKey(PlanExport, on_delete=models.CASCADE, related_name="+")
    new = models.ForeignKey(PlanExport, on_delete=models.CASCADE, related_name="+")
    removed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["old", "new"], name="unique_removed_pair")]


class PairReview(models.Model):
    """A physicist's record that the 'Review' items of a pair were looked at and accepted, with the reason."""

    pair = models.ForeignKey(Pair, on_delete=models.CASCADE, related_name="reviews")
    reviewed_by = models.CharField(max_length=200)
    comment = models.TextField(blank=True)
    reviewed_at = models.DateTimeField(auto_now_add=True)
    reasons = models.JSONField(default=list)        # the review reasons this record covers, as they stood
    withdrawn = models.BooleanField(default=False)

    class Meta:
        ordering = ["-reviewed_at"]

    def __str__(self):
        return f"{self.pair}: reviewed by {self.reviewed_by}"


class HandCheck(models.Model):
    """A dose the physicist read in Eclipse at one hand-check point, to prove the export is right."""

    pair = models.ForeignKey(Pair, on_delete=models.CASCADE, related_name="hand_checks")
    which = models.CharField(max_length=3, choices=[("old", "Reference"), ("new", "New")])
    plan = models.CharField(max_length=200)
    x_mm = models.FloatField()
    y_mm = models.FloatField()
    z_mm = models.FloatField()
    exported_cgy = models.FloatField(null=True, blank=True)
    eclipse_cgy = models.FloatField()
    checked_by = models.CharField(max_length=200)
    checked_at = models.DateTimeField(auto_now_add=True)
    note = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ["pair", "which", "-checked_at"]

    @property
    def difference_cgy(self):
        return None if self.exported_cgy is None else self.eclipse_cgy - self.exported_cgy

    @property
    def difference_percent(self):
        if not self.exported_cgy:
            return None
        return 100.0 * (self.eclipse_cgy - self.exported_cgy) / self.exported_cgy


class AuditEntry(models.Model):
    """What was done in the app, when, and by which Windows user."""

    at = models.DateTimeField(auto_now_add=True)
    user = models.CharField(max_length=200, blank=True)
    action = models.CharField(max_length=50)
    summary = models.CharField(max_length=500)
    details = models.JSONField(default=dict, blank=True)
    pair = models.ForeignKey(Pair, on_delete=models.SET_NULL, null=True, blank=True, related_name="audit_entries")

    class Meta:
        ordering = ["-at", "-id"]
