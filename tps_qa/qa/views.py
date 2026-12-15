import csv
import re
import sys
import threading
import time
from datetime import date
import os
from collections import OrderedDict

from django.conf import settings
from django.contrib import messages
from django.db.models import Prefetch
from django.db.models import Q
from django.db import connection, transaction
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .forms import ManualPairForm, SettingsForm, SignOffForm
from . import APP_VERSION
from .models import linac_type_from_name, PairReview, AuditEntry, Export, MachineGroupLabel, HandCheck, ImportRun, Pair, PlanExport, QASettings, SignOff
from .services import audit, compare, pairing
from .services import folders
from .services.importer import import_folder

STATUS_ORDER = {Pair.FAIL: 0, Pair.REVIEW: 1, Pair.NOT_COMPARABLE: 2, Pair.PENDING: 3, Pair.PASS: 4}


def analyses():
    """Every imported export folder (each is its own analysis), newest import first."""
    out = OrderedDict()
    for r in ImportRun.objects.order_by("-started"):
        out.setdefault(r.folder, {"folder": r.folder, "last_import": r.started, "name": _short_folder(r.folder)})
    counts = {}
    for f in PlanExport.objects.values_list("folder", flat=True):
        counts[f] = counts.get(f, 0) + 1
    for f, n in counts.items():
        out.setdefault(f, {"folder": f, "last_import": None, "name": _short_folder(f)})
    pair_counts = {}
    for f in Pair.objects.values_list("new__folder", flat=True):
        pair_counts[f] = pair_counts.get(f, 0) + 1
    for f, a in out.items():
        a["plans"] = counts.get(f, 0)
        a["pairs"] = pair_counts.get(f, 0)
    return [a for a in out.values() if a["plans"]]


def _short_folder(folder):
    parts = [p for p in folder.replace("\\", "/").split("/") if p]
    return "/".join(parts[-2:]) if parts else folder


def current_folder():
    """The import the pages show. Falls back to the newest import that has plans."""
    s = QASettings.get()
    if s.current_folder and PlanExport.objects.filter(folder=s.current_folder).exists():
        return s.current_folder
    for a in analyses():
        s.current_folder = a["folder"]
        s.save(update_fields=["current_folder"])
        return a["folder"]
    return ""


def analysis_context(request):
    """For every page: the list of imports and the one being shown (the chooser in the top bar)."""
    if request.path.startswith("/admin"):
        return {}
    cur = current_folder()
    return {"ct_section": settings.CT_SECTION, "analyses": analyses(), "current_folder": cur, "current_name": _short_folder(cur) if cur else ""}


@require_POST
def select_analysis(request):
    folder = request.POST.get("folder") or ""
    if PlanExport.objects.filter(folder=folder).exists():
        s = QASettings.get()
        s.current_folder = folder
        s.save(update_fields=["current_folder"])
    nxt = request.POST.get("next") or ""
    # pages of a single pair or plan belong to one import: go to the overview instead
    if not nxt.startswith("/") or nxt.startswith("//") or re.search(r"/\d+/", nxt):
        return redirect("qa:overview")
    return redirect(nxt)


def delete_analysis(request):
    """Remove one import from the app (plans, pairs and results). The export files on disk are not touched."""
    folder = request.POST.get("folder") or request.GET.get("folder") or ""
    plans = PlanExport.objects.filter(folder=folder)
    info = {"folder": folder, "plans": plans.count(),
            "pairs": Pair.objects.filter(Q(old__folder=folder) | Q(new__folder=folder)).distinct().count(),
            "hand_checks": HandCheck.objects.filter(Q(pair__old__folder=folder) | Q(pair__new__folder=folder)).distinct().count(),
            "signoffs": SignOff.objects.filter(Q(pairs__old__folder=folder) | Q(pairs__new__folder=folder)).distinct().count()}
    if request.method == "POST" and request.POST.get("confirm") == "yes":
        if _active_import() and not SYNC_IMPORT:
            messages.info(request, "An import is running. Wait for it to finish before deleting.")
            return redirect("qa:import")
        with transaction.atomic():
            plans.delete()                                  # also removes its files' records, pairs and results
            Export.objects.filter(json_path__startswith=folder + os.sep).delete()
            ImportRun.objects.filter(folder=folder).delete()
        audit.log("delete_import", f"Deleted import {folder}: {info['plans']} plan(s), {info['pairs']} pair(s)", info)
        s = QASettings.get()
        if s.current_folder == folder:
            s.current_folder = ""
            s.save(update_fields=["current_folder"])
        messages.info(request, f"Deleted the import of {folder} from the app. The export files on disk were not touched.")
        return redirect("qa:import")
    if not folder or not (info["plans"] or ImportRun.objects.filter(folder=folder).exists()):
        return redirect("qa:import")
    return render(request, "qa/delete_import.html", {"info": info})


def _visible_pairs(show_hidden=False):
    qs = Pair.objects.select_related("old", "new").filter(new__folder=current_folder())
    if not show_hidden:
        qs = qs.filter(hidden=False)
    return qs


def _graded(pairs):
    """Pairs that count toward the upgrade result: everything except different-seed Monte Carlo comparisons."""
    return [p for p in pairs if p.seed_kind != "different_seed"]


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
        "show_hidden": show_hidden, "dose_only": True, "section": "dose", **_same_time(pairs),
        "settings": QASettings.get(), "n_exports": PlanExport.objects.filter(folder=current_folder()).count(),
        "last_import": ImportRun.objects.filter(folder=current_folder()).first(),
    })


def _run_import(folder, run=None):
    """Read the folder, pair, compare. Updates run.stage / progress as it goes so the Import page can show it."""
    run = run or ImportRun.objects.create(folder=os.path.abspath(folder))
    last = [0.0]

    def progress(done, total, note):
        now = time.monotonic()
        if now - last[0] < 0.4 and done:          # at most a few database writes a second
            return
        last[0] = now
        ImportRun.objects.filter(pk=run.pk).update(progress_done=done, progress_total=total,
                                                   progress_note=str(note)[:300])

    def stage(name):
        last[0] = 0.0
        ImportRun.objects.filter(pk=run.pk).update(stage=name, progress_done=0, progress_total=0, progress_note="")

    try:
        stage("reading")
        run = import_folder(folder, run=run, progress=progress)
        stage("pairing")
        new_pairs = pairing.create_automatic_pairs()
        stage("comparing")
        compare.run_pairs(new_pairs, progress=progress)
        run.pairs_created = len(new_pairs)
        run.save(update_fields=["pairs_created"])
        audit.log("import", f"Imported {folder}: {run.imported} new, {run.already_known} known, "
                            f"{len(new_pairs)} new pair(s), {len(run.problems)} problem(s)",
                  {"folder": folder, "json_found": run.json_found, "problems": run.problems})
        s = QASettings.get()
        if os.path.isdir(folder) and s.default_export_folder != folder:
            s.default_export_folder = folder           # the folder window opens here next time
            s.save(update_fields=["default_export_folder"])
        if run.json_found and PlanExport.objects.filter(folder=run.folder).exists():
            s.current_folder = run.folder                  # the pages now show this import
            s.save(update_fields=["current_folder"])
        stage("done")
    except Exception as e:  # noqa: BLE001 - show the error on the page instead of losing it in a background thread
        ImportRun.objects.filter(pk=run.pk).update(stage="failed", error=f"{type(e).__name__}: {e}",
                                                   finished=timezone.now())
    run.refresh_from_db()
    return run


SYNC_IMPORT = "test" in sys.argv        # the automated checks run the import inside the request


def _start_import(folder):
    """Start the import in the background and return its ImportRun at once, so the page can show progress."""
    run = ImportRun.objects.create(folder=os.path.abspath(folder), stage="reading")
    if SYNC_IMPORT:
        return _run_import(folder, run)

    def work():
        try:
            _run_import(folder, run)
        finally:
            _ACTIVE_IMPORTS.discard(run.pk)
            connection.close()

    _ACTIVE_IMPORTS.add(run.pk)
    threading.Thread(target=work, name=f"import-{run.pk}", daemon=True).start()
    return run


_ACTIVE_IMPORTS = set()     # imports started by this running copy of the app


def _active_import():
    """The import that is running now. Runs left 'running' by an app that was closed are marked as interrupted."""
    active = None
    for r in ImportRun.objects.filter(stage__in=["reading", "pairing", "comparing"]):
        if r.pk in _ACTIVE_IMPORTS:
            active = active or r
        else:
            ImportRun.objects.filter(pk=r.pk).update(
                stage="failed", finished=timezone.now(),
                error="The app was closed while this import was running. Press Import again to finish it.")
    return active


def import_view(request):
    """Choose a folder in the normal Windows folder window, then import it from disk (nothing is uploaded)."""
    s = QASettings.get()
    run = None
    picker_error = ""
    active = None if SYNC_IMPORT else _active_import()
    if request.method == "POST":
        if active and not SYNC_IMPORT:
            messages.info(request, "An import is already running. Wait for it to finish.")
            return redirect(f"{request.path}?run={active.pk}")
        folder = ""
        if request.POST.get("action") == "choose" and not settings.SERVER_MODE:
            try:
                folder = folders.choose_folder(s.default_export_folder)
            except folders.PickerUnavailable as e:
                picker_error = f"The folder window could not be opened ({e}). Paste the folder path below instead."
            if folder:
                folder = os.path.normpath(folder)
            elif not picker_error:
                messages.info(request, "No folder chosen.")
        else:
            folder = (request.POST.get("folder") or "").strip().strip('"')
        if folder:
            run = _start_import(folder)
            if not SYNC_IMPORT:
                return redirect(f"{request.path}?run={run.pk}")
    elif request.GET.get("run"):
        run = ImportRun.objects.filter(pk=request.GET["run"]).first()
    elif active:
        run = active
    return render(request, "qa/import.html", {
        "run": run, "runs": ImportRun.objects.all()[:15], "picker_error": picker_error,
        "server_mode": settings.SERVER_MODE,
        "last_folder": QASettings.get().default_export_folder,
    })


def import_status(request, pk):
    run = get_object_or_404(ImportRun, pk=pk)
    return JsonResponse(run.status_dict())


def _field_rows(pair):
    """Per-field results of one pair, ready for display: (rows, reason the fields were not compared or '')."""
    f = (pair.dose_result or {}).get("fields") or {}
    rows = []
    for r in f.get("rows") or []:
        if r.get("note"):
            result, label = "review", r["note"]
        elif r.get("passes") is True:
            result, label = "pass", "Pass"
        elif r.get("passes") is False:
            result, label = "fail", "Fail"
        else:
            result, label = "not_comparable", "Not compared"
        if pair.seed_kind == "different_seed" and result in ("pass", "fail"):
            result, label = "info", "For information"
        rows.append({**r, "result": result, "label": label})
    return rows, f.get("skipped_reason", "")


def _group_results(pairs, folder):
    """Results arranged by course group (one group of matched machines): every plan pair and every field."""
    groups = OrderedDict()
    for p in sorted(pairs, key=lambda p: (p.new.group, p.new.plan)):
        g = groups.setdefault(p.new.group, {"group": p.new.group, "pairs": [], "unpaired": [],
                                            "n": {"pass": 0, "review": 0, "fail": 0, "not_comparable": 0, "pending": 0},
                                            "fields": 0, "fields_pass": 0, "fields_fail": 0, "fields_skipped": 0})
        p.field_rows, p.fields_skipped_reason = _field_rows(p)
        p.fields_ok = sum(1 for r in p.field_rows if r["result"] == "pass")
        st = p.dose_status_shown
        g["n"][st] = g["n"].get(st, 0) + 1
        for r in p.field_rows:
            g["fields"] += 1
            g["fields_pass"] += r["result"] == "pass"
            g["fields_fail"] += r["result"] == "fail"
            g["fields_skipped"] += r["result"] in ("not_comparable", "review")
        g["pairs"].append(p)
    paired = set()
    for p in pairs:
        paired.update([p.old_id, p.new_id])
    for pe in PlanExport.objects.filter(folder=folder).order_by("group", "plan"):
        if pe.pk not in paired:
            g = groups.setdefault(pe.group, {"group": pe.group, "pairs": [], "unpaired": [],
                                             "n": {"pass": 0, "review": 0, "fail": 0, "not_comparable": 0, "pending": 0},
                                             "fields": 0, "fields_pass": 0, "fields_fail": 0, "fields_skipped": 0})
            g["unpaired"].append(pe)
    out = []
    labels = {l.group: l.linac_type for l in MachineGroupLabel.objects.all()}
    for g in groups.values():
        n = g["n"]
        g["total"] = len(g["pairs"])
        g["linac_type"] = labels.get(g["group"], "")
        names = []
        for pe in [x for p in g["pairs"] for x in (p.old, p.new)] + g["unpaired"]:
            for m in pe.machines:
                if m not in names:
                    names.append(m)
        g["machines"] = sorted(names)
        guessed = sorted({t for t in (linac_type_from_name(m) for m in names) if t})
        g["linac_typed"] = g["linac_type"]
        g["linac_guessed"] = " / ".join(guessed)
        g["linac_type"] = g["linac_typed"] or g["linac_guessed"]
        en = []
        for p in g["pairs"]:
            for e in p.new.energies:
                if e not in en:
                    en.append(e)
        g["energies"] = sorted(en, key=lambda e: (not str(e).upper().endswith("X"), [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", str(e))]))
        if n["fail"] or g["fields_fail"]:
            g["status"], g["label"] = "fail", "Fail"
        elif not g["pairs"]:
            g["status"], g["label"] = "not_comparable", "No pairs"
        elif n["review"] or n["not_comparable"] or n["pending"]:
            g["status"], g["label"] = "review", "Review"
        else:
            g["status"], g["label"] = "pass", "Pass"
        out.append(g)
    out.sort(key=lambda g: [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", g["group"])])
    return out


def _same_time(pairs):
    """For the warning banner: the pairs whose new plan has the same calculation time as its reference."""
    pairs = list(pairs)
    return {"same_time": [p for p in pairs if p.same_calc_time], "same_time_of": len(pairs)}


def _sum_hist(pairs):
    """Adds up the fixed-bin histograms of several pairs (the bins are the same for every plan)."""
    total = None
    for p in pairs:
        hf = (p.dose_result or {}).get("hist_fixed")
        if not hf or not hf.get("counts"):
            continue
        if total is None:
            total = {"tol": hf["tol"], "span": hf["span"], "counts": list(hf["counts"]), "plans": 1}
        elif hf["tol"] == total["tol"] and len(hf["counts"]) == len(total["counts"]):
            total["counts"] = [a + b for a, b in zip(total["counts"], hf["counts"])]
            total["plans"] += 1
    return total


def _spread(values):
    """Mean, standard deviation (n - 1) and TG-119 confidence limit |mean| + 1.96 SD of a list of numbers."""
    v = [float(x) for x in values if x is not None and abs(x) < 1e8]
    if not v:
        return {"n": 0, "mean": None, "sd": None, "cl": None}
    mean = sum(v) / len(v)
    sd = (sum((x - mean) ** 2 for x in v) / (len(v) - 1)) ** 0.5 if len(v) > 1 else None
    return {"n": len(v), "mean": mean, "sd": sd, "cl": abs(mean) + 1.96 * sd if sd is not None else None}


def _group_matrix(groups):
    """TG-119 style table: one row per plan, one column per machine group, each cell the largest local difference
    of that plan in that group; under each column the mean, SD and confidence limit over the group's plans."""
    names = []
    for g in groups:
        for p in g["pairs"]:
            if p.new.plan not in names:
                names.append(p.new.plan)
    names.sort(key=lambda n: n.lower())
    rows = []
    for name in names:
        cells = []
        for g in groups:
            best = None
            for p in g["pairs"]:
                if p.new.plan == name and (p.dose_result or {}).get("points"):
                    if best is None or abs(p.dose_result.get("max_signed_pct") or 0) > abs(best.dose_result.get("max_signed_pct") or 0):
                        best = p
            if best is None:
                best = next((p for p in g["pairs"] if p.new.plan == name), None)
            cells.append(best)
        rows.append({"plan": name, "cells": cells})
    for g in groups:
        vals = [(p.dose_result or {}).get("max_signed_pct") for p in g["pairs"] if (p.dose_result or {}).get("points")]
        g["spread"] = _spread(vals)
        g["hist"] = _sum_hist(g["pairs"])
    every = [(p.dose_result or {}).get("max_signed_pct") for g in groups for p in g["pairs"] if (p.dose_result or {}).get("points")]
    return {"rows": rows, "groups": groups, "all": _spread(every)}


def group_labels(request):
    """Saves the linac type typed in for each machine group."""
    if request.method == "POST":
        changed = []
        for key, value in request.POST.items():
            if not key.startswith("linac_"):
                continue
            group, value = key[len("linac_"):], value.strip()[:200]
            obj, _ = MachineGroupLabel.objects.get_or_create(group=group)
            if obj.linac_type != value:
                obj.linac_type = value
                obj.save()
                changed.append(f"{group} = {value or '(blank)'}")
        if changed:
            audit.log("group_labels", "Linac type of machine group(s) set: " + "; ".join(changed), {"changed": changed})
            messages.success(request, "Linac types saved.")
    return redirect("qa:groups")


def _is_mu_item(item):
    return item == "Total MU" or str(item).startswith("MU, field")


def _group_sheet(g, s):
    """Everything the one-page report of one machine group needs: the essential tests and the points to verify."""
    tol = s.dose_tolerance_percent
    pairs = g["pairs"]
    done = [p for p in pairs if (p.dose_result or {}).get("points")]
    tests = []

    def add(name, requirement, result, evidence):
        labels = {"pass": "Pass", "fail": "Fail", "review": "Review", "na": "Not tested", "reviewed": "Reviewed"}
        tests.append({"name": name, "requirement": requirement, "result": result, "label": labels[result], "evidence": evidence})

    # 1. recalculated and compared
    missing = len(pairs) - len(done)
    ev = f"{len(done)} plan(s) compared point by point"
    if missing:
        ev += f"; {missing} pair(s) could not be compared"
    if g["unpaired"]:
        ev += f"; {len(g['unpaired'])} plan(s) without a partner: " + ", ".join(pe.plan for pe in g["unpaired"][:6])
    add("Reference plans recalculated", "Every reference plan of this group has a recalculated partner on the same image and fields",
        "na" if not pairs else ("review" if missing or g["unpaired"] else "pass"), ev + ".")
    # 2. dose at every point
    points = sum(p.dose_result["points"] for p in done)
    outside = sum(p.dose_result.get("points_outside") or 0 for p in done)
    bad = [p for p in done if p.dose_result.get("points_outside")]
    worst = max(done, key=lambda p: abs(p.dose_result.get("max_signed_pct") or 0), default=None)
    ev = f"{points:,} dose points in {len(done)} plan(s); {outside:,} outside tolerance"
    if worst is not None:
        d = worst.dose_result
        ev += f". Largest difference {d.get('max_signed_pct') or 0:+.2f} % ({d.get('max_signed_diff_cgy') or 0:+.2f} cGy) in {worst.new.plan}"
        if d.get("worst_x") is not None and d.get("points_outside"):
            ev += f" at ({d['worst_x']:g}, {d['worst_y']:g}, {d['worst_z']:g}) mm"
    add("Plan dose unchanged", f"Every exported dose point within {tol:g} % of the reference dose at the same position",
        "na" if not done else ("fail" if bad else "pass"), ev + ".")
    # 3. field doses
    if g["fields"]:
        ev = f"{g['fields']} field(s): {g['fields_pass']} within tolerance, {g['fields_fail']} outside"
        if g["fields_skipped"]:
            ev += f", {g['fields_skipped']} not compared"
        failing = [f"{p.new.plan} / {r['field']}" for p in pairs for r in p.field_rows if r["result"] == "fail"]
        if failing:
            ev += ". Outside: " + ", ".join(failing[:8]) + ("…" if len(failing) > 8 else "")
        add("Dose of each field unchanged", f"Every point of every field's own dose within {tol:g} %",
            "fail" if g["fields_fail"] else ("review" if g["fields_skipped"] else "pass"), ev + ".")
    else:
        add("Dose of each field unchanged", f"Every point of every field's own dose within {tol:g} %", "na",
            "No per-field dose in the exports of this group.")
    # 4. MU, 5. other inputs
    mu_bad, other_bad, other_ok = [], [], []
    for p in pairs:
        diffs = [d for d in (p.input_differences or []) if d.get("category") == "plan" and d.get("differs")]
        if any(_is_mu_item(d["item"]) for d in diffs):
            mu_bad.append(p.new.plan)
        others = [d["item"] for d in diffs if not _is_mu_item(d["item"])]
        if others and p.dose_status_shown == "reviewed":
            other_ok.append(f"{p.new.plan} ({', '.join(others[:3])}{'…' if len(others) > 3 else ''}; reviewed by "
                            f"{p.accepted_review.reviewed_by})")
        elif others:
            other_bad.append(f"{p.new.plan} ({', '.join(others[:3])}{'…' if len(others) > 3 else ''})")
    add("MU unchanged", "Total MU and the MU of every field identical in reference and new plan",
        "na" if not pairs else ("fail" if mu_bad else "pass"),
        ("MU differs in: " + ", ".join(mu_bad) if mu_bad else f"Identical in all {len(pairs)} pair(s)") + ".")
    add("Other plan inputs unchanged", "Image, structure set, fields, energies, normalization and calculation options identical",
        "na" if not pairs else ("review" if other_bad else ("reviewed" if other_ok else "pass")),
        ("Differences in: " + "; ".join((other_bad + other_ok)[:5]) if other_bad or other_ok
         else f"Identical in all {len(pairs)} pair(s)") + ".")
    seeds = [p for p in pairs if p.seed_kind == "same_seed"]
    if seeds:
        seed_done = [p for p in seeds if (p.dose_result or {}).get("points")]
        seed_bad = [p for p in seed_done if p.dose_result.get("points_outside")]
        add("Monte Carlo: same seed gives the same dose", f"Two calculations from the same seed agree at every point within {tol:g} %",
            "fail" if seed_bad else ("pass" if seed_done else "na"),
            (f"{len(seed_bad)} of {len(seed_done)} same-seed pair(s) have points outside tolerance: " + ", ".join(p.new.plan for p in seed_bad[:6])
             if seed_bad else f"{len(seed_done)} same-seed pair(s), "
             f"{sum(p.dose_result['points'] for p in seed_done):,} points, none outside tolerance") + ".")
    cps = [p for p in pairs if (p.control_point_result or {}).get("available")]
    if cps:
        bad_cp = [f"{p.new.plan} ({p.control_point_result['fields_differ']} field(s))" for p in cps
                  if not p.control_point_result["identical"]]
        n_cp = sum(p.control_point_result.get("control_points") or 0 for p in cps)
        n_f = sum(len(p.control_point_result["fields"]) for p in cps)
        add("Control points unchanged", "Meterset weight, gantry, collimator, couch, jaws and every MLC leaf of every control point identical",
            "fail" if bad_cp else "pass",
            ("Differences in: " + ", ".join(bad_cp[:6]) if bad_cp
             else f"{n_cp:,} control points of {n_f} field(s) in {len(cps)} plan(s) identical")
            + ("" if len(cps) == len(pairs) else f"; {len(pairs) - len(cps)} plan(s) have no control points in the export") + ".")
    else:
        add("Control points unchanged", "Meterset weight, gantry, collimator, couch, jaws and every MLC leaf of every control point identical",
            "na", "No control points in the exports of this group (export script older than 3.6, or not compared again since).")
    # 6. constraints (DVH values)
    cs = [p for p in pairs if p.constraint_summary]
    if cs:
        n_out = sum(1 for p in cs if p.constraint_status == "fail")
        n_changed = sum(1 for p in cs if p.constraint_status == "review")
        rows = sum(p.constraint_summary.get("rows") or 0 for p in cs)
        add("DVH constraint values unchanged", f"Dose or volume found for each constraint within {tol:g} % of the reference value",
            "fail" if n_out else ("review" if n_changed else "pass"),
            f"{rows} constraint value(s) in {len(cs)} plan(s); {n_out} plan(s) outside tolerance, {n_changed} with changes within tolerance.")
    # points to verify by hand: the largest difference and the highest dose of every plan
    verify = []
    for p in done:
        pts = (p.trace or {}).get("points") or []
        chosen = [x for x in pts if x.get("why") == "largest difference"][:1] + [x for x in pts if x.get("why") == "highest dose"][:1]
        if not chosen:
            chosen = pts[:2]
        verify.append({"pair": p, "points": chosen})
    results = [t["result"] for t in tests]
    status = "fail" if "fail" in results else ("review" if "review" in results or not pairs else "pass")
    if status == "pass" and "reviewed" in results:
        status = "reviewed"
    text = {"pass": "All essential tests passed.",
            "reviewed": "No test failed. Items for review were reviewed and accepted by a physicist.", "fail": "At least one essential test failed.",
            "review": "No test failed, but something needs a physicist's look."}[status]

    def versions(side):
        return sorted({getattr(p, side).eclipse_version or "(blank)" for p in pairs})
    return {"g": g, "tests": tests, "verify": verify, "status": status, "text": text,
            "same_time": [p for p in pairs if p.same_calc_time],
            "label": {"pass": "Pass", "fail": "Fail", "review": "Review", "reviewed": "Pass (reviewed)"}[status],
            "old_versions": versions("old"), "new_versions": versions("new")}


def group_sheets(request):
    """One printable report per machine group: the essential tests, each plan, and points to verify by hand."""
    s = QASettings.get()
    groups = _group_results(_graded(_visible_pairs()), current_folder())
    only = request.GET.get("group")
    sheets = [_group_sheet(g, s) for g in groups if not only or g["group"] == only]
    return render(request, "qa/group_sheets.html", {
        "sheets": sheets, "all_groups": groups, "only": only, "settings": s, "now": timezone.now(),
        "section": "sheets", "app_version": APP_VERSION,
    })


def groups_report(request):
    """One section per course group (a group of matched machines): each plan's result and each field's result."""
    s = QASettings.get()
    pairs = list(_visible_pairs())
    groups = _group_results(pairs, current_folder())
    only = request.GET.get("group")
    return render(request, "qa/groups.html", {
        "groups": [g for g in groups if not only or g["group"] == only], "all_groups": groups, "only": only,
        "matrix": _group_matrix(groups), **_same_time(p for g in groups if not only or g["group"] == only for p in g["pairs"]),
        "settings": s, "now": timezone.now(), "section": "groups", "app_version": APP_VERSION,
        "totals": {k: sum(g["n"][k] for g in groups) for k in ("pass", "review", "fail", "not_comparable", "pending")},
    })


def mppg_report(request):
    """One-page summary laid out after AAPM MPPG 5.b section 9 (routine QA: recalculate reference plans, 1 %/1 mm)."""
    s = QASettings.get()
    pairs = [p for p in _graded(_visible_pairs()) if p.old.dose_export and p.new.dose_export]
    pairs.sort(key=lambda p: (p.new.group, p.new.plan))
    n = {k: sum(1 for p in pairs if p.dose_status_shown == k) for k in (Pair.PASS, Pair.REVIEW, Pair.FAIL, Pair.NOT_COMPARABLE, "reviewed")}
    not_upgrade = [p for p in pairs if p.upgrade_check not in ("", "ok")]
    if not pairs:
        verdict = ("pending", "No recalculations have been compared yet.")
    elif n[Pair.FAIL]:
        verdict = ("fail", f"{n[Pair.FAIL]} of {len(pairs)} recalculation(s) are outside {s.dose_tolerance_percent:g} %. "
                           "MPPG 5.b: investigate; partial or full recommissioning may be needed.")
    elif n[Pair.NOT_COMPARABLE] or n[Pair.REVIEW]:
        verdict = ("review", f"No recalculation is outside {s.dose_tolerance_percent:g} %, but "
                             f"{n[Pair.REVIEW] + n[Pair.NOT_COMPARABLE]} of {len(pairs)} need a physicist's review before this can be signed.")
    else:
        verdict = ("pass", f"All {len(pairs)} recalculation(s) agree with their reference calculation within "
                           f"{s.dose_tolerance_percent:g} %."
                           + (f" {n['reviewed']} had items for review, which a physicist reviewed and accepted (table 4)."
                              if n["reviewed"] else ""))
    def versions(side):
        out = OrderedDict()
        for p in pairs:
            pe = getattr(p, side)
            out.setdefault(pe.eclipse_version or "(blank)", set()).update(pe.algorithm_builds or [])
        return [(v, sorted(b)) for v, b in out.items()]

    ct_pairs = [p for p in _visible_pairs() if p.ct_result and settings.CT_SECTION]
    cs_pairs = [p for p in _visible_pairs() if p.constraint_summary]
    group_rows = _group_results(list(_visible_pairs()), current_folder())
    for p in pairs:
        p.field_rows, p.fields_skipped_reason = _field_rows(p)
    return render(request, "qa/mppg.html", {
        "group_rows": group_rows, "matrix": _group_matrix(group_rows), "hist": _sum_hist(pairs),
        "figures": [p for p in pairs if (p.dose_result or {}).get("profiles")], **_same_time(pairs),
        "double_tol": f"{2 * s.dose_tolerance_percent:g}",
        "pairs": pairs, "n": n, "verdict": verdict, "settings": s, "now": timezone.now(), "section": "mppg",
        "not_upgrade": not_upgrade, "app_version": APP_VERSION,
        "old_versions": versions("old"), "new_versions": versions("new"),
        "ct": {k: sum(1 for p in ct_pairs if p.ct_status == k) for k in ("pass", "review", "fail", "not_comparable")},
        "ct_total": len(ct_pairs),
        "cs": {k: sum(1 for p in cs_pairs if p.constraint_status == k) for k in ("pass", "review", "fail")},
        "cs_total": len(cs_pairs),
        "problems": [p for p in pairs if p.dose_status_shown != Pair.PASS],
        "signoffs": SignOff.objects.all()[:3],
    })


def ct_overview(request):
    """CT section: CT numbers on the same image, and the inputs that turn CT numbers into density."""
    if not settings.CT_SECTION:
        raise Http404("The CT numbers section is switched off.")
    show_hidden = request.GET.get("hidden") == "1"
    pairs = [p for p in _visible_pairs(show_hidden) if p.ct_result]
    paired_ids = set()
    for p in Pair.objects.all():
        paired_ids.update([p.old_id, p.new_id])
    plans = [{"pe": e.plan_export, "export": e, "paired": e.plan_export_id in paired_ids}
             for e in Export.objects.filter(export_type=Export.CT, plan_export__folder=current_folder()).select_related("plan_export")
             .order_by("plan_export__group", "plan_export__plan", "-plan_export__exported")]
    return render(request, "qa/ct.html", {
        "groups": _grouped_by(pairs, "ct_status"), "counts": _counts_by(pairs, "ct_status"), "plans": plans,
        "show_hidden": show_hidden, "section": "ct",
        "any_density": any((p.ct_result or {}).get("has_density") for p in pairs),
    })


def ct_pair(request, pk):
    if not settings.CT_SECTION:
        raise Http404("The CT numbers section is switched off.")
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
    if not settings.CT_SECTION:
        raise Http404("The CT numbers section is switched off.")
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
    for e in (Export.objects.filter(export_type=Export.CONSTRAINT, plan_export__folder=current_folder()).select_related("plan_export")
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
    pes = PlanExport.objects.filter(folder=current_folder()).prefetch_related("exports").order_by("group", "exported", "plan")
    groups = OrderedDict()
    for pe in pes:
        groups.setdefault(pe.group, []).append(pe)
    return render(request, "qa/exports.html", {"groups": groups})


def _is_field_input(d):
    return d.get("item", "").startswith(("MU, field ", "Energy, field "))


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
        "pair": pair, "s": s, "dr": dr, "planes": planes, "field_rows": _field_rows(pair)[0],
        "plan_inputs": [d for d in inputs if d["category"] == "plan"],
        "main_inputs": [d for d in inputs if d["category"] == "plan" and (d["differs"] or not _is_field_input(d))],
        "same_field_inputs": [d for d in inputs if d["category"] == "plan" and _is_field_input(d) and not d["differs"]],
        "field_inputs_differ": sum(1 for d in inputs if d["category"] == "plan" and _is_field_input(d) and d["differs"]),
        "n_fields": len(set(d["item"].split("field ", 1)[1] for d in inputs if _is_field_input(d))),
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
def pair_delete(request, pk):
    pair = get_object_or_404(Pair.objects.select_related("old", "new"), pk=pk)
    text, how = str(pair), pair.get_how_paired_display()
    details = {"reference": pair.old.plan, "new": pair.new.plan, "group": pair.new.group, "how_paired": how,
               "status": pair.dose_status or pair.status, "note": pair.note}
    pairing.delete_pair(pair)
    audit.log("delete_pair", f"Pair deleted: {text} ({how})", details)
    messages.info(request, f"Pair deleted: {details['reference']} and {details['new']}. The two plans and their files were not touched.")
    nxt = request.POST.get("next") or ""
    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else "qa:overview")


@require_POST
def pair_review(request, pk):
    """Record that a physicist looked at the 'Review' items of a pair and accepts them (or take that back)."""
    pair = get_object_or_404(Pair, pk=pk)
    nxt = request.POST.get("next") or ""
    back = redirect(nxt) if nxt.startswith("/") and not nxt.startswith("//") else redirect("qa:pair", pk=pk)
    if request.POST.get("action") == "withdraw":
        r = pair.accepted_review
        if r:
            r.withdrawn = True
            r.save(update_fields=["withdrawn"])
            audit.log("review_withdrawn", f"Review of {pair} by {r.reviewed_by} withdrawn", pair=pair)
            messages.info(request, "The review was withdrawn. The pair shows Review again.")
        return back
    who = (request.POST.get("reviewed_by") or "").strip()[:200]
    comment = (request.POST.get("comment") or "").strip()
    if not pair.needs_review:
        messages.info(request, "Only a pair marked Review can be marked as reviewed.")
    elif not who:
        messages.info(request, "Enter your initials next to the Reviewed button.")
    else:
        reasons = list((pair.dose_reasons if pair.dose_status else pair.status_reasons) or [])
        PairReview.objects.create(pair=pair, reviewed_by=who, comment=comment, reasons=reasons)
        audit.log("reviewed", f"{pair} reviewed by {who}" + (f": {comment}" if comment else ""), {"reasons": reasons}, pair)
        messages.success(request, "Marked as reviewed.")
    return back


@require_POST
def pair_threshold(request, pk):
    """Set (or clear) the dose threshold of one pair and compare that pair again. Other pairs are not touched."""
    pair = get_object_or_404(Pair, pk=pk)
    raw = (request.POST.get("threshold") or "").strip().replace(",", ".").rstrip("%").strip()
    if request.POST.get("action") == "clear" or raw == "":
        value = None
    else:
        try:
            value = float(raw)
        except ValueError:
            messages.info(request, f"'{raw}' is not a number. The threshold was not changed.")
            return redirect("qa:pair", pk=pk)
        if not 0 <= value < 100:
            messages.info(request, "The threshold must be at least 0 and below 100 percent of the maximum dose.")
            return redirect("qa:pair", pk=pk)
    before = pair.dose_threshold_percent
    pair.dose_threshold_percent = value
    pair.save(update_fields=["dose_threshold_percent"])
    compare.run_pair(pair)
    audit.log("pair_threshold", f"Dose threshold of {pair} changed from "
                                f"{'the export threshold' if before is None else f'{before:g} %'} to "
                                f"{'the export threshold' if value is None else f'{value:g} %'} -> {pair.get_status_display()}",
              {"before": before, "after": value}, pair)
    exp = (pair.dose_result or {}).get("export_threshold_percent")
    if value is not None and exp is not None and value <= exp:
        messages.info(request, f"The export files only hold doses above {exp:g} % of the maximum, so a threshold of "
                               f"{value:g} % changes nothing. The app can raise the threshold but not lower it.")
    else:
        messages.success(request, "Compared again with " + ("the export's own threshold." if value is None
                                                            else f"a dose threshold of {value:g} % of the maximum dose."))
    return redirect("qa:pair", pk=pk)


@require_POST
def pair_recompare(request, pk):
    pair = get_object_or_404(Pair, pk=pk)
    compare.run_pair(pair)
    audit.log("compare", f"Compared again: {pair} -> {pair.get_status_display()}", {"settings": pair.settings_used}, pair)
    messages.info(request, "Compared again with the current settings.")
    return redirect("qa:pair", pk=pk)


@require_POST
def recompare_all(request):
    new_pairs = pairing.create_automatic_pairs()        # also clears out repeated or outdated automatic pairs
    compare.run_pairs([p for p in new_pairs if p.new.folder != current_folder()])
    pairs = list(Pair.objects.filter(new__folder=current_folder()))
    compare.run_pairs(pairs)
    audit.log("compare_all", f"{len(pairs)} pair(s) compared again in {current_folder()}",
              {"settings": QASettings.get().as_dict(), "folder": current_folder()})
    messages.info(request, f"{len(pairs)} pair(s) compared again with the current settings.")
    return redirect("qa:overview")


def manual_pair(request):
    if request.method == "POST":
        form = ManualPairForm(request.POST, folder=current_folder())
        if form.is_valid():
            pair, made = pairing.create_manual_pair(form.cleaned_data["old"], form.cleaned_data["new"],
                                                    form.cleaned_data["note"])
            compare.run_pair(pair)
            audit.log("manual_pair", f"Paired by hand: {pair}", {"note": form.cleaned_data["note"]}, pair)
            if not made:
                messages.info(request, "That pair already existed; it was compared again.")
            return redirect("qa:pair", pk=pair.pk)
    else:
        form = ManualPairForm(initial={"old": request.GET.get("old"), "new": request.GET.get("new")},
                              folder=current_folder())
    manual = (Pair.objects.filter(how_paired=Pair.HOW_MANUAL, new__folder=current_folder())
              .select_related("old", "new").order_by("new__group", "new__plan"))
    return render(request, "qa/manual_pair.html", {"form": form, "manual_pairs": manual})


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
    stale = sum(1 for p in Pair.objects.filter(new__folder=current_folder())
                if p.settings_used and p.settings_used != s.as_dict())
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
