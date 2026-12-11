import csv
from datetime import date
import os
from collections import OrderedDict

from django.contrib import messages
from django.db.models import Prefetch
from django.db.models import Q
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .forms import ManualPairForm, SettingsForm, SignOffForm
from . import APP_VERSION
from .models import AuditEntry, Export, HandCheck, ImportRun, Pair, PlanExport, QASettings, SignOff
from .services import audit, compare, pairing
from .services import folders
from .services.importer import import_folder

STATUS_ORDER = {Pair.FAIL: 0, Pair.REVIEW: 1, Pair.NOT_COMPARABLE: 2, Pair.PENDING: 3, Pair.PASS: 4}


def _visible_pairs(show_hidden=False):
    qs = Pair.objects.select_related("old", "new")
    if not show_hidden:
        qs = qs.filter(hidden=False)
    return qs


def _grouped(pairs):
    groups = OrderedDict()
    for p in sorted(pairs, key=lambda p: (p.new.group, STATUS_ORDER.get(p.status, 9), p.new.plan)):
        groups.setdefault(p.new.group, []).append(p)
    return groups


def _counts(pairs):
    counts = OrderedDict((s, 0) for s, _ in Pair.STATUS_CHOICES)
    for p in pairs:
        counts[p.status] += 1
    return [(dict(Pair.STATUS_CHOICES)[s], s, n) for s, n in counts.items() if n]


def _grouped_by(pairs, attr):
    groups = OrderedDict()
    for p in sorted(pairs, key=lambda p: (p.new.group, STATUS_ORDER.get(getattr(p, attr), 9), p.new.plan)):
        groups.setdefault(p.new.group, []).append(p)
    return groups


def _counts_by(pairs, attr):
    counts = OrderedDict((s, 0) for s, _ in Pair.STATUS_CHOICES)
    for p in pairs:
        counts[getattr(p, attr)] = counts.get(getattr(p, attr), 0) + 1
    return [(Pair.STATUS_LABELS[s], s, n) for s, n in counts.items() if n and s in Pair.STATUS_LABELS]


def overview(request):
    """Dose grid section: dose points, field doses, CT numbers and plan inputs. Constraints are a separate section."""
    show_hidden = request.GET.get("hidden") == "1"
    pairs = list(_visible_pairs(show_hidden))
    return render(request, "qa/overview.html", {
        "groups": _grouped_by(pairs, "dose_status_shown"), "counts": _counts_by(pairs, "dose_status_shown"),
        "show_hidden": show_hidden, "dose_only": True, "section": "dose",
        "settings": QASettings.get(), "n_exports": PlanExport.objects.count(),
        "last_import": ImportRun.objects.first(),
    })


def _run_import(folder):
    run = import_folder(folder)
    new_pairs = pairing.create_automatic_pairs()
    compare.run_pairs(new_pairs)
    run.pairs_created = len(new_pairs)
    run.save(update_fields=["pairs_created"])
    audit.log("import", f"Imported {folder}: {run.imported} new, {run.already_known} known, "
                        f"{len(new_pairs)} new pair(s), {len(run.problems)} problem(s)",
              {"folder": folder, "json_found": run.json_found, "problems": run.problems})
    s = QASettings.get()
    if os.path.isdir(folder) and s.default_export_folder != folder:
        s.default_export_folder = folder           # the folder window opens here next time
        s.save(update_fields=["default_export_folder"])
    return run


def import_view(request):
    """Choose a folder in the normal Windows folder window, then import it from disk (nothing is uploaded)."""
    s = QASettings.get()
    run = None
    picker_error = ""
    if request.method == "POST":
        if request.POST.get("action") == "choose":
            try:
                folder = folders.choose_folder(s.default_export_folder)
            except folders.PickerUnavailable as e:
                folder = ""
                picker_error = f"The folder window could not be opened ({e}). Paste the folder path below instead."
            if folder:
                run = _run_import(os.path.normpath(folder))
            elif not picker_error:
                messages.info(request, "No folder chosen.")
        else:
            folder = (request.POST.get("folder") or "").strip().strip('"')
            if folder:
                run = _run_import(folder)
    return render(request, "qa/import.html", {
        "run": run, "runs": ImportRun.objects.all()[:15], "picker_error": picker_error,
        "last_folder": QASettings.get().default_export_folder,
    })


def ct_overview(request):
    """CT section: CT numbers on the same image, and the inputs that turn CT numbers into density."""
    show_hidden = request.GET.get("hidden") == "1"
    pairs = [p for p in _visible_pairs(show_hidden) if p.ct_result]
    paired_ids = set()
    for p in Pair.objects.all():
        paired_ids.update([p.old_id, p.new_id])
    plans = [{"pe": e.plan_export, "export": e, "paired": e.plan_export_id in paired_ids}
             for e in Export.objects.filter(export_type=Export.CT).select_related("plan_export")
             .order_by("plan_export__group", "plan_export__plan", "-plan_export__exported")]
    return render(request, "qa/ct.html", {
        "groups": _grouped_by(pairs, "ct_status"), "counts": _counts_by(pairs, "ct_status"), "plans": plans,
        "show_hidden": show_hidden, "section": "ct",
        "any_density": any((p.ct_result or {}).get("has_density") for p in pairs),
    })


def ct_pair(request, pk):
    pair = get_object_or_404(Pair.objects.select_related("old", "new"), pk=pk)
    oe, ne = pair.old.ct_export, pair.new.ct_export
    ohu = (pair.old.common_json or {}).get("assignedHU") or []
    nhu = (pair.new.common_json or {}).get("assignedHU") or []
    return render(request, "qa/ct_pair.html", {
        "pair": pair, "c": pair.ct_result or {}, "old_export": oe, "new_export": ne, "section": "ct",
        "assigned": [d for d in pair.ct_inputs if d["item"].startswith("Assigned")],
        "has_assigned": bool(ohu or nhu),
    })


def ct_plan(request, pk):
    """The CT grid of one plan export: what the script wrote, with a preview of the points."""
    pe = get_object_or_404(PlanExport, pk=pk)
    e = pe.ct_export
    if not e:
        raise Http404("This plan export has no CT grid.")
    grid = (e.specific_json or {}).get("grid", {})
    stats, preview, error = {}, [], ""
    try:
        df = compare.read_grid(e.csv_path)
        hu = df["CT_HU"]
        stats = {"points": len(df), "min": float(hu.min()), "max": float(hu.max()), "mean": float(hu.mean())}
        step = max(1, len(df) // 40)
        cols = ["x_mm", "y_mm", "z_mm", "CT_HU"] + (["RelElectronDensity"] if "RelElectronDensity" in df else [])
        preview = df.iloc[::step][cols].head(40).to_dict("records")
    except Exception as ex:  # noqa: BLE001
        error = f"The CT grid file could not be read: {ex}"
    pairs = Pair.objects.filter(Q(old=pe) | Q(new=pe)).select_related("old", "new")
    return render(request, "qa/ct_plan.html", {
        "pe": pe, "export": e, "grid": grid, "stats": stats, "preview": preview, "error": error, "pairs": pairs,
        "assigned": (pe.common_json or {}).get("assignedHU") or [], "section": "ct",
        "has_density": bool(preview and "RelElectronDensity" in preview[0]),
    })


def _met_counts(rows, attr="result"):
    met = sum(1 for r in rows if getattr(r, attr) == "MET")
    not_met = sum(1 for r in rows if getattr(r, attr) == "NOT MET")
    other = sum(1 for r in rows if getattr(r, attr) not in ("MET", "NOT MET", ""))
    return {"met": met, "not_met": not_met, "other": other}


def constraints_overview(request):
    """Constraint section: every pair that has a constraint set on both sides, and every plan that has one at all."""
    show_hidden = request.GET.get("hidden") == "1"
    show_all = request.GET.get("all") == "1"
    pairs = [p for p in _visible_pairs(show_hidden).prefetch_related("constraint_comparisons") if p.constraint_summary]
    for p in pairs:
        rows = list(p.constraint_comparisons.all())
        for r in rows:
            r._tol = p.constraint_tol
        p.c_rows = rows
        p.old_counts = _met_counts(rows, "old_result")
        p.new_counts = _met_counts(rows, "new_result")
    paired_ids = set()
    for p in Pair.objects.all():
        paired_ids.update([p.old_id, p.new_id])
    plans = []
    for e in (Export.objects.filter(export_type=Export.CONSTRAINT).select_related("plan_export")
              .prefetch_related("constraint_rows").order_by("plan_export__group", "plan_export__plan",
                                                            "-plan_export__exported")):
        pe = e.plan_export
        plans.append({"pe": pe, "export": e, "counts": _met_counts(list(e.constraint_rows.all())),
                      "rows": e.constraint_rows.count(), "paired": pe.pk in paired_ids})
    return render(request, "qa/constraints.html", {
        "groups": _grouped_by(pairs, "constraint_status"), "counts": _counts_by(pairs, "constraint_status"),
        "plans": plans, "show_hidden": show_hidden, "show_all": show_all, "section": "constraints",
        "n_pairs": len(pairs),
    })


def constraint_pair(request, pk):
    pair = get_object_or_404(Pair.objects.select_related("old", "new"), pk=pk)
    rows = list(pair.constraint_comparisons.all())
    tol = pair.constraint_tol
    for r in rows:
        r._tol = tol
    return render(request, "qa/constraint_pair.html", {
        "same": sum(1 for r in rows if r.change == 0),
        "pair": pair, "rows": rows, "c": pair.constraint_summary or {}, "section": "constraints",
        "old_counts": _met_counts(rows, "old_result"), "new_counts": _met_counts(rows, "new_result"),
        "old_export": pair.old.constraint_export, "new_export": pair.new.constraint_export,
    })


def constraint_plan(request, pk):
    """All constraints of one plan export, exactly as the script wrote them (paired or not)."""
    pe = get_object_or_404(PlanExport, pk=pk)
    e = pe.constraint_export
    if not e:
        raise Http404("This plan export has no constraint set.")
    rows = list(e.constraint_rows.all())
    pairs = Pair.objects.filter(Q(old=pe) | Q(new=pe)).select_related("old", "new")
    return render(request, "qa/constraint_plan.html", {
        "pe": pe, "export": e, "rows": rows, "counts": _met_counts(rows), "pairs": pairs, "section": "constraints",
    })


def exports_list(request):
    pes = PlanExport.objects.prefetch_related("exports").order_by("group", "exported", "plan")
    groups = OrderedDict()
    for pe in pes:
        groups.setdefault(pe.group, []).append(pe)
    return render(request, "qa/exports.html", {"groups": groups})


def pair_detail(request, pk):
    pair = get_object_or_404(Pair.objects.select_related("old", "new"), pk=pk)
    s = pair.settings_used or QASettings.get().as_dict()
    dr = pair.dose_result or {}
    planes = []
    if dr.get("planes"):
        pt = dr["planes_through"]
        for name in ("axial", "coronal", "sagittal"):
            pl = dr["planes"][name]
            marker = (pt[pl["u_axis"]], pt[pl["v_axis"]])
            planes.append((name, pl, marker))
    inputs = pair.input_differences or []
    return render(request, "qa/pair_detail.html", {
        "pair": pair, "s": s, "dr": dr, "planes": planes,
        "plan_inputs": [d for d in inputs if d["category"] == "plan"],
        "calc_inputs": [d for d in inputs if d["category"] == "calculation"],
        "section": "dose",
        "old_exports": pair.old.exports.all(), "new_exports": pair.new.exports.all(),
        "mode_label": "of local dose" if s.get("difference_mode") == QASettings.MODE_LOCAL else "of reference max",
        "show_all_outside": request.GET.get("all") == "1",
    })


@require_POST
def pair_toggle_hidden(request, pk):
    pair = get_object_or_404(Pair, pk=pk)
    pair.hidden = not pair.hidden
    pair.save(update_fields=["hidden"])
    audit.log("hide" if pair.hidden else "unhide", f"Pair {pair} {'hidden' if pair.hidden else 'shown again'}", pair=pair)
    messages.info(request, f"Pair {'hidden' if pair.hidden else 'shown again'}.")
    return redirect(request.POST.get("next") or "qa:overview")


@require_POST
def pair_recompare(request, pk):
    pair = get_object_or_404(Pair, pk=pk)
    compare.run_pair(pair)
    audit.log("compare", f"Compared again: {pair} -> {pair.get_status_display()}", {"settings": pair.settings_used}, pair)
    messages.info(request, "Compared again with the current settings.")
    return redirect("qa:pair", pk=pk)


@require_POST
def recompare_all(request):
    pairing.create_automatic_pairs()        # also clears out repeated or outdated automatic pairs
    pairs = list(Pair.objects.all())
    compare.run_pairs(pairs)
    audit.log("compare_all", f"{len(pairs)} pair(s) compared again", {"settings": QASettings.get().as_dict()})
    messages.info(request, f"{len(pairs)} pair(s) compared again with the current settings.")
    return redirect("qa:overview")


def manual_pair(request):
    if request.method == "POST":
        form = ManualPairForm(request.POST)
        if form.is_valid():
            pair, made = pairing.create_manual_pair(form.cleaned_data["old"], form.cleaned_data["new"],
                                                    form.cleaned_data["note"])
            compare.run_pair(pair)
            audit.log("manual_pair", f"Paired by hand: {pair}", {"note": form.cleaned_data["note"]}, pair)
            if not made:
                messages.info(request, "That pair already existed; it was compared again.")
            return redirect("qa:pair", pk=pair.pk)
    else:
        form = ManualPairForm(initial={"old": request.GET.get("old"), "new": request.GET.get("new")})
    return render(request, "qa/manual_pair.html", {"form": form})


def settings_view(request):
    s = QASettings.get()
    if request.method == "POST":
        form = SettingsForm(request.POST, instance=s)
        if form.is_valid():
            before = QASettings.get().as_dict()
            form.save()
            audit.log("settings", "Settings changed", {"before": before, "after": QASettings.get().as_dict()})
            messages.info(request, "Settings saved. Existing results keep the settings they were computed with "
                                   "until you compare them again.")
            return redirect("qa:settings")
    else:
        form = SettingsForm(instance=s)
    stale = sum(1 for p in Pair.objects.all() if p.settings_used and p.settings_used != s.as_dict())
    return render(request, "qa/settings.html", {"form": form, "stale": stale})


def report(request):
    pairs = list(_visible_pairs())
    signoffs = SignOff.objects.all()[:5]
    if request.method == "POST":
        form = SignOffForm(request.POST)
        if form.is_valid():
            so = SignOff.objects.create(**form.cleaned_data,
                                        summary={label: n for label, _, n in _counts(pairs)})
            so.pairs.set(pairs)
            audit.log("sign_off", f"Sign-off by {so.physicist} for {len(pairs)} pair(s)", {"summary": so.summary})
            messages.info(request, "Sign-off recorded.")
            return redirect("qa:report")
    else:
        form = SignOffForm(initial={"signed_on": date.today()})
    settings_sets = {tuple(sorted(p.settings_used.items())) for p in pairs if p.settings_used}
    return render(request, "qa/report.html", {
        "groups": _grouped(pairs), "counts": _counts(pairs), "settings": QASettings.get(), "form": form,
        "signoffs": signoffs, "now": timezone.now(), "mixed_settings": len(settings_sets) > 1,
        "app_version": APP_VERSION, "pairs": pairs,
        "scripts": sorted({p.old.script for p in pairs} | {p.new.script for p in pairs}),
        "eclipse_versions": sorted({p.old.eclipse_version for p in pairs} | {p.new.eclipse_version for p in pairs}),
    })


def summary_csv(request):
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="tps_qa_summary_{timezone.now():%Y%m%d-%H%M}.csv"'
    resp.write("﻿")
    w = csv.writer(resp)
    w.writerow(["Group", "ReferencePlan", "ReferenceExported", "ReferenceCalculatedFromLogs", "ReferenceAlgorithmBuilds", "NewPlan",
                "NewExported", "NewCalculatedFromLogs", "NewAlgorithmBuilds", "HowPaired", "Status",
                "MaxAbsDiff_percent", "MaxAbsDiff_cGy", "MeanDiff_percent", "MeanDiff_cGy", "PercentWithinTolerance",
                "PointsCompared", "PointsOutsideTolerance", "ReferenceTotalMU", "NewTotalMU", "MUChange",
                "InputDifferences", "CTIdentical", "ConstraintValuesChanged", "ConstraintValuesOutsideTolerance",
                "ConstraintLargestChange_percent", "Tolerance_percent",
                "DifferenceMode", "PassRule", "Reasons"])
    for p in _visible_pairs():
        dr, su = p.dose_result or {}, p.settings_used or {}
        ct = p.ct_result or {}
        w.writerow([
            p.new.group, p.old.plan, p.old.exported, p.old.log_calculated, " ".join(p.old.algorithm_builds),
            p.new.plan, p.new.exported, p.new.log_calculated, " ".join(p.new.algorithm_builds),
            p.get_how_paired_display(), p.get_status_display(), dr.get("max_abs_pct"), dr.get("max_abs_diff_cgy"),
            dr.get("mean_pct"), dr.get("mean_diff_cgy"), dr.get("percent_within"), dr.get("points"),
            dr.get("points_outside"), p.old.total_mu, p.new.total_mu, p.mu_change, p.input_difference_count,
            ct.get("identical", ""), (p.constraint_summary or {}).get("values_changed", ""),
            p.constraint_outside if p.constraint_summary else "",
            round(p.constraint_largest_pct, 4) if p.constraint_summary else "",
            su.get("dose_tolerance_percent"), su.get("difference_mode"), su.get("pass_rule"),
            " | ".join(p.status_reasons or []),
        ])
    return resp


def export_html(request, pk):
    e = get_object_or_404(Export, pk=pk)
    if not e.html_path or not os.path.isfile(e.html_path):
        raise Http404("The HTML report is not in the export folder any more.")
    return FileResponse(open(e.html_path, "rb"), content_type="text/html; charset=utf-8")


def pair_check(request, pk):
    """The hand-check sheet: where every number came from, the arithmetic written out, and Eclipse readings."""
    pair = get_object_or_404(Pair.objects.select_related("old", "new"), pk=pk)
    points = (pair.trace or {}).get("points") or []
    if request.method == "POST":
        who = (request.POST.get("checked_by") or "").strip()
        saved = 0
        if not who:
            messages.info(request, "Enter your name to save Eclipse readings.")
        else:
            for i, p in enumerate(points):
                for which in ("old", "new"):
                    raw = (request.POST.get(f"{which}_{i}") or "").strip().replace(",", ".")
                    if not raw:
                        continue
                    try:
                        value = float(raw)
                    except ValueError:
                        messages.info(request, f"'{raw}' is not a number; that reading was not saved.")
                        continue
                    hc = HandCheck.objects.create(
                        pair=pair, which=which, plan=getattr(pair, which).plan, x_mm=p["x"], y_mm=p["y"], z_mm=p["z"],
                        exported_cgy=p.get(which), eclipse_cgy=value, checked_by=who,
                        note=(request.POST.get("note") or "")[:500])
                    audit.log("hand_check", f"Eclipse reading {value:g} cGy vs export {p.get(which)} cGy at "
                                            f"({p['x']:g}, {p['y']:g}, {p['z']:g}) mm, {which} plan {hc.plan}, by {who}",
                              pair=pair)
                    saved += 1
            if saved:
                messages.info(request, f"{saved} Eclipse reading(s) saved.")
                return redirect("qa:pair_check", pk=pk)
    latest = {}
    for hc in pair.hand_checks.order_by("checked_at"):
        latest[(hc.which, round(hc.x_mm, 2), round(hc.y_mm, 2), round(hc.z_mm, 2))] = hc
    rows = []
    for i, p in enumerate(points):
        rows.append({"i": i, "p": p, "old_check": latest.get(("old", p["x"], p["y"], p["z"])),
                     "new_check": latest.get(("new", p["x"], p["y"], p["z"]))})
    s = pair.settings_used or QASettings.get().as_dict()
    return render(request, "qa/pair_check.html", {
        "pair": pair, "rows": rows, "trace": pair.trace or {}, "s": s, "app_version": APP_VERSION,
        "local": s.get("difference_mode") == QASettings.MODE_LOCAL, "dr": pair.dose_result or {},
        "history": pair.hand_checks.all(), "audit": pair.audit_entries.all()[:30],
    })


def pair_points_csv(request, pk):
    """Every compared point of a pair, for re-checking in Excel: old, new, difference in cGy and percent."""
    pair = get_object_or_404(Pair.objects.select_related("old", "new"), pk=pk)
    od, nd = pair.old.dose_export, pair.new.dose_export
    if not (pair.comparable and od and nd):
        raise Http404("This pair has no dose comparison.")
    s = pair.settings_used or QASettings.get().as_dict()
    m = compare.join_grids(compare.read_grid(od.csv_path), compare.read_grid(nd.csv_path), "Dose_cGy", "Dose_cGy")
    m = compare.point_differences(m, od.threshold_cgy, nd.threshold_cgy, od.max_dose_cgy,
                                  s["dose_tolerance_percent"], s["difference_mode"])
    m = m.sort_values(["kz", "ky", "kx"])
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="tps_qa_points_pair{pair.pk}.csv"'
    resp.write("\ufeff")
    resp.write(f"# reference file: {os.path.basename(od.csv_path)}  sha256 {od.csv_sha256}\r\n")
    resp.write(f"# new file: {os.path.basename(nd.csv_path)}  sha256 {nd.csv_sha256}\r\n")
    resp.write(f"# tolerance {s['dose_tolerance_percent']} %; percent is of the "
               f"{'local reference dose' if s['difference_mode'] == QASettings.MODE_LOCAL else 'reference maximum dose'}; "
               f"reference threshold {od.threshold_cgy} cGy; new threshold {nd.threshold_cgy} cGy; app {APP_VERSION}\r\n")
    out = m[["x_mm", "y_mm", "z_mm", "old", "new", "diff_cgy", "pct", "within", "side"]].rename(columns={
        "old": "Reference_cGy", "new": "New_cGy", "diff_cgy": "Difference_cGy", "pct": "Difference_percent",
        "within": "WithinTolerance", "side": "InFile"})
    resp.write(out.to_csv(index=False, lineterminator="\r\n", float_format="%.4f"))
    audit.log("download_points", f"Downloaded all points of {pair}", pair=pair)
    return resp


def audit_view(request):
    return render(request, "qa/audit.html", {"entries": AuditEntry.objects.select_related("pair")[:500]})
