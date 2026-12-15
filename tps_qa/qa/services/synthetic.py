"""Synthetic exports in the exact format of Constraint_Export_Prostate_HN.cs v2.0, for development and tests.

No real patient data: the patient is "SYNTHETIC^PHANTOM", ID "SYN-0001", and all UIDs are made up.

Two export runs are written (a "baseline" before an upgrade and a run after it), covering:
  TPS_Syn1  phantom, 2 fields, recalculated with identical dose          -> pass
  TPS_Syn2  phantom, 2 fields, +0.4 % everywhere and one point +3 %      -> fail (one point)
  TPS_Syn3  prostate, dose +0.3 %, identical CT, a constraint flips     -> fail (constraint) / dose within 1 %
  TPS_Syn4  phantom recalculated on a different image                    -> not comparable
  TPS_Syn5  two plans in one course in the second run (old and new copy, the script's own pairing), MU changed
"""
import json
import math
import os
from datetime import datetime, timedelta

import numpy as np

BOM = "﻿"
SCRIPT = "Constraint Set Export v2.0"
PATIENT = {"name": "SYNTHETIC^PHANTOM", "id": "SYN-0001"}
FOX_CHASE = [
    ("Rectum", "V6500cGy", 6500, 17, "%"), ("Rectum", "V4000cGy", 4000, 35, "%"),
    ("Bladder", "V6500cGy", 6500, 25, "%"), ("Bladder", "V4000cGy", 4000, 50, "%"),
    ("Femoral Head L", "V5000cGy", 5000, 10, "%"), ("Femoral Head R", "V5000cGy", 5000, 10, "%"),
    ("Penile Bulb", "V5000cGy", 5000, 50, "%"),
]


def num(v):
    """Same as the script's Num(): "0.##"."""
    s = f"{v:.2f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def jnum(v):
    if v is not None:
        v = float(v)
    if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
        return None
    return float(f"{v:.4f}")


def lattice(lo, hi, h):
    start = math.ceil(lo / h - 1e-6) * h
    n = int(math.floor((hi - start) / h + 1e-6)) + 1
    return start + h * np.arange(n)


def field_dose(x, y, z, direction, scale):
    """A smooth made-up field: flat-ish inside a 100 mm square, falling off with depth along 'direction'."""
    if direction == "x+":
        depth, a, b = x + 100, y, z
    elif direction == "x-":
        depth, a, b = 100 - x, y, z
    elif direction == "y+":
        depth, a, b = y + 100, x, z
    else:
        depth, a, b = 100 - y, x, z
    pen = 1 / (1 + np.exp((np.abs(a) - 50) / 4)) / (1 + np.exp((np.abs(b) - 50) / 4))
    pdd = np.exp(-0.005 * np.maximum(depth, 0)) * (1 - np.exp(-depth / 8))
    return scale * pdd * pen + 0.002 * scale


class Plan:
    def __init__(self, group, plan, uid, site, fields, image="CT_SYN_A", photon_model="AAA_1610", build="16.1.0.37",
                 log_time="2025-06-01T10:00:00", saved="2025-06-01T10:00:05", calc_order=None, calc_order_of=None,
                 counterpart=None, perturb=None, mu_scale=1.0, constraint_values=None):
        self.group, self.plan, self.uid, self.site, self.fields = group, plan, uid, site, fields
        self.image, self.photon_model, self.build, self.log_time, self.saved = image, photon_model, build, log_time, saved
        self.calc_order, self.calc_order_of, self.counterpart = calc_order, calc_order_of, counterpart
        self.perturb = perturb or (lambda x, y, z, d: d)
        self.mu_scale = mu_scale
        self.constraint_values = constraint_values


def image_info(image):
    return {
        "CT_SYN_A": {"id": "CT_SYN_A", "seriesUid": "1.2.999.1.1", "frameOfReferenceUid": "1.2.999.1.0",
                     "imagingDeviceId": "SYN_CT", "userOrigin_DICOM_mm": [0, 0, 0]},
        "CT_SYN_B": {"id": "CT_SYN_B", "seriesUid": "1.2.999.2.1", "frameOfReferenceUid": "1.2.999.2.0",
                     "imagingDeviceId": "SYN_CT", "userOrigin_DICOM_mm": [0, 0, 0]},
    }[image]


def structure_set(image):
    return {"id": image + "_SS", "uid": "1.2.999.9." + ("1" if image == "CT_SYN_A" else "2")}


def common_json(p, exported, export_type, fields_mu, eclipse_version):
    logs = []
    for fid, _, _, _ in p.fields:
        logs.append({"field": fid, "category": "Dose", "lines": [
            f"Information: Service: {p.photon_model.split('_')[0]}.FieldVolumeDose.{p.build}.synthetic",
            f"Information: Machine name: SYN_LINAC_{p.group[-1]}",
            f"Information: Client time {p.log_time}-05:00 (ISO8601)"]})
    cp = None
    if p.counterpart:
        cp = {"plan": p.counterpart.plan, "planUid": p.counterpart.uid, "calculated": p.counterpart.saved}
    return {
        "schema": "tps-qa-export/1", "exportType": export_type, "exported": exported,
        "exportedBy": "Synthetic Generator", "script": SCRIPT, "eclipseVersion": eclipse_version,
        "esapiVersion": "1.0.450.29", "patient": PATIENT, "group": p.group, "plan": p.plan, "planType": "Plan",
        "planUid": p.uid, "calculated": p.saved, "calculatedSource": "dose last saved",
        "calcOrder": p.calc_order or 1, "calcOrderOf": p.calc_order_of or 1,
        "calcOrderMeaning": "1 = most recently calculated plan exported from this group, 2 = the one before it",
        "counterpart": cp, "approvalStatus": "UnApproved", "site": p.site,
        "rxDose_cGy": 7800 if p.site == "Prostate" else 0, "fractions": 39 if p.site == "Prostate" else 1,
        "structureSet": structure_set(p.image), "image": image_info(p.image),
        "calculation": {"photonModel": p.photon_model, "electronModel": "EMC_1610", "planNormalization_percent": 100,
                        "photonOptions": {"CalculationGridSizeInCM": "0.25", "HeterogeneityCorrection": "ON"}},
        "assignedHU": [{"structure": "CouchSurface", "hu": -300}, {"structure": "CouchInterior", "hu": -1000}],
        "totalMU": jnum(sum(fields_mu)),
        "fields": [{"plan": p.plan, "field": f[0], "energy": f[1], "mu": jnum(mu)} for f, mu in zip(p.fields, fields_mu)],
        "calculationLogs": logs,
    }


def write(folder, name, text):
    with open(os.path.join(folder, name), "w", encoding="utf-8", newline="") as f:
        f.write(BOM + text)


def dose_grid(p, spacing, threshold_pct, with_fields):
    xs = lattice(-100, 100, spacing)
    X, Y, Z = np.meshgrid(xs, xs, xs, indexing="ij")
    X, Y, Z = X.ravel(), Y.ravel(), Z.ravel()
    inside = (X ** 2 + Y ** 2 <= 100 ** 2)            # cylinder phantom along z
    X, Y, Z = X[inside], Y[inside], Z[inside]
    fdoses = [field_dose(X, Y, Z, d, scale * p.mu_scale) for _, _, d, scale in p.fields]
    fdoses = [p.perturb(X, Y, Z, fd) for fd in fdoses]
    plan = np.sum(fdoses, axis=0)
    pmax = float(plan.max())
    thr = pmax * threshold_pct / 100
    fmax = [float(fd.max()) for fd in fdoses]
    fthr = [m * threshold_pct / 100 for m in fmax]
    cols = ["x_mm", "y_mm", "z_mm", "Dose_cGy"] + ([f"Field{i + 1}_cGy" for i in range(len(fdoses))] if with_fields else [])
    lines = [",".join(cols)]
    n = 0
    fcount = [0] * len(fdoses)
    plan_r = np.round(plan, 2)
    f_r = [np.round(fd, 2) for fd in fdoses]
    for i in range(len(X)):
        ok = plan[i] >= thr
        fok = [fd[i] >= t for fd, t in zip(fdoses, fthr)] if with_fields else []
        if not (ok or any(fok)):
            continue
        row = [num(X[i]), num(Y[i]), num(Z[i]), f"{plan_r[i]:.2f}" if ok else ""]
        if with_fields:
            for k in range(len(fdoses)):
                row.append(f"{f_r[k][i]:.2f}" if fok[k] else "")
                fcount[k] += int(fok[k])
        lines.append(",".join(row))
        n += 1
    fsum = float(np.max(np.abs(np.sum(f_r, axis=0) - plan_r))) if with_fields else None
    grid = {
        "spacing_mm": spacing, "coordinates": "DICOM patient coordinates in mm; points lie on multiples of the spacing",
        "columns": cols, "bodyStructure": "BODY", "points": int(n), "pointsInBody": int(len(X)),
        "pointsBelowThreshold": int(len(X)) - int(n), "doseThreshold_percentOfMax": threshold_pct,
        "doseThreshold_cGy": jnum(thr),
        "doseThresholdNote": "each column has its own threshold (percent of that column's maximum); "
                             "an empty cell or a missing point means below threshold",
        "fieldColumns": [{"column": f"Field{k + 1}_cGy", "field": p.fields[k][0], "energy": p.fields[k][1],
                          "mu": jnum(100 * p.mu_scale), "maxPointDose_cGy": jnum(fmax[k]),
                          "doseThreshold_cGy": jnum(fthr[k]), "pointsAtOrAboveThreshold": int(fcount[k])}
                         for k in range(len(fdoses))] if with_fields else [],
        "fieldDosesExported": with_fields, "fieldsWithoutDose": [],
        "fieldSumCheck": {"description": "largest difference between the sum of the field doses and the plan dose, "
                                         "over the body points",
                          "maxAbsDifference_cGy": jnum(fsum) if with_fields else None,
                          "maxAbsDifference_percentOfMax": jnum(100 * fsum / pmax) if with_fields else None,
                          "pointsChecked": int(len(X)) if with_fields else 0},
        "maxPointDose_cGy": jnum(pmax), "doseMatrixResolution_mm": [2.5, 2.5, 2.5],
    }
    return "\r\n".join(lines) + "\r\n", grid


def ct_grid(image, spacing):
    xs = lattice(-100, 100, spacing)
    lines = ["x_mm,y_mm,z_mm,CT_HU"]
    n = 0
    for x in xs:
        for y in xs:
            if x * x + y * y > 100 ** 2:
                continue
            for z in xs:
                hu = 0.0 if abs(x) < 60 else 40.0
                if image == "CT_SYN_B":
                    hu += 5
                lines.append(f"{num(x)},{num(y)},{num(z)},{hu:g}")
                n += 1
    return "\r\n".join(lines) + "\r\n", n


def constraint_csv(p, values, stamp_generated, info):
    head = ("ReportId,Generated,PatientName,PatientId,Group,Plan,PlanType,ApprovalStatus,Site,ConstraintSet,"
            "RxDose_cGy,Fractions,ProtocolStructure,MatchedStructure,StructureVolume_cc,Metric,DoseLevel_cGy,"
            "Comparison,Limit,PlanValue,Unit,Result,Note,PlanUID,StructureSetId,StructureSetUID,ImageId,ImageSeriesUID,"
            "FrameOfReferenceUID,CalculationModel,TotalMU,EclipseVersion,DoseCalculated,DoseCalculatedSource,CalcOrder,"
            "ComparedWithPlan")
    lines = [head]
    met = not_met = 0
    for (organ, metric, level, limit, unit), v in zip(FOX_CHASE, values):
        res = "MET" if v < limit else "NOT MET"
        met += res == "MET"
        not_met += res != "MET"
        vol = {"Rectum": 70.25, "Bladder": 180.4, "Femoral Head L": 95.1, "Femoral Head R": 94.8,
               "Penile Bulb": 4.12}[organ]
        row = ["CSA-SYN", stamp_generated, PATIENT["name"], PATIENT["id"], p.group, p.plan, "Plan", "UnApproved",
               p.site, "Fox Chase Prostate", "7800", "39", organ, organ, f"{vol:.2f}", metric, num(level), "<",
               num(limit), f"{v:.2f}", unit, res, "synthetic", p.uid, info["structureSet"]["id"],
               info["structureSet"]["uid"], info["image"]["id"], info["image"]["seriesUid"],
               info["image"]["frameOfReferenceUid"], f"{p.photon_model} / EMC_1610", num(info["totalMU"]),
               info["eclipseVersion"], p.saved.replace("T", " "), "dose last saved", str(p.calc_order or 1),
               p.counterpart.plan if p.counterpart else ""]
        lines.append(",".join('"' + c + '"' if "," in c else c for c in row))
    return "\r\n".join(lines) + "\r\n", len(values), met, not_met


def control_points(p, fields_mu):
    """Synthetic control points in the layout of export script v3.6: nine fixed values, then two MLC banks."""
    import hashlib
    leaves = 60
    out = []
    for n, ((fid, _energy, *_rest), mu) in enumerate(zip(p.fields, fields_mu)):
        count = 10 if p.site in ("Prostate", "Head & Neck") else 2
        rows = []
        for i in range(count):
            w = round(i / (count - 1), 4)
            gap = 20.0 + 5.0 * ((i + n) % 4)
            bank_b = [round(-gap - 0.5 * (k % 7), 2) for k in range(leaves)]
            bank_a = [round(gap + 0.5 * (k % 5), 2) for k in range(leaves)]
            rows.append([i, w, (n * 90) % 360, 0, 0, -50, 50, -50, 50] + bank_b + bank_a)
        fp = hashlib.sha1(json.dumps(rows).encode()).hexdigest()[:8] + f"-{count}"
        out.append({"plan": p.plan, "field": fid, "mu": jnum(mu), "mlc": "Millennium_120",
                    "mlcPlanType": "DoseDynamic" if count > 2 else "Static", "leavesPerBank": leaves,
                    "controlPointCount": count, "fingerprint": fp, "rows": rows})
    return out


def export_plan(folder, p, exported, eclipse_version, spacing=10.0, ct_spacing=20.0, threshold_pct=0.5):
    stamp = datetime.strptime(exported, "%Y-%m-%dT%H:%M:%S").strftime("%Y%m%d-%H%M")
    base = f"SYNTHETIC^PHANTOM_SYN-0001_{p.group}_{p.plan}".replace("^", "_").replace(" ", "_")
    fields_mu = [100 * p.mu_scale for _ in p.fields]
    patient_plan = p.site in ("Prostate", "Head & Neck")
    info = common_json(p, exported, "x", fields_mu, eclipse_version)

    if patient_plan and p.constraint_values:
        name = f"{base}_FoxChase_Prostate_{stamp}"
        text, rows, met, nm = constraint_csv(p, p.constraint_values, exported[:16].replace("T", " "), info)
        write(folder, name + ".csv", text)
        write(folder, name + ".html", "<!DOCTYPE html><html><body><p>Synthetic report</p></body></html>")
        j = dict(info, exportType="constraint_set", files={"csv": name + ".csv", "html": name + ".html"},
                 constraintSet={"name": "Fox Chase Prostate", "rows": rows, "met": met, "notMet": nm, "notEvaluated": 0})
        write(folder, name + ".json", json.dumps(j, indent=2, ensure_ascii=False) + "\n")

    if patient_plan:
        name = f"{base}_CTGrid_{num(ct_spacing)}mm_{stamp}"
        text, n = ct_grid(p.image, ct_spacing)
        write(folder, name + ".csv", text)
        grid = {"spacing_mm": ct_spacing, "coordinates": "DICOM patient coordinates in mm; points lie on multiples of the spacing",
                "columns": ["x_mm", "y_mm", "z_mm", "CT_HU"], "bodyStructure": "BODY", "points": n,
                "ctNumberSource": "image voxels; CT numbers assigned to structures are listed under assignedHU and are not applied",
                "densitySource": "not exported", "ctToDensityTable": []}
        j = dict(info, exportType="ct_grid", files={"csv": name + ".csv"}, grid=grid)
        write(folder, name + ".json", json.dumps(j, indent=2, ensure_ascii=False) + "\n")

    name = f"{base}_DoseGrid_{num(spacing)}mm_{stamp}"
    text, grid = dose_grid(p, spacing, threshold_pct, with_fields=not patient_plan)
    write(folder, name + ".csv", text)
    cps = control_points(p, fields_mu)
    j = dict(info, exportType="dose_grid", files={"csv": name + ".csv"}, grid=grid, controlPoints=cps,
             controlPointColumns="index, metersetWeight, gantry_deg, collimator_deg, couch_deg, X1_mm, X2_mm, Y1_mm, Y2_mm, "
                                 "then leavesPerBank positions (mm) of MLC bank 0, then of bank 1")
    write(folder, name + ".json", json.dumps(j, ensure_ascii=False) + "\n")


def generate(folder, spacing=10.0):
    os.makedirs(folder, exist_ok=True)
    two_fields = [("F1_LAT", "6X", "x+", 120.0), ("F2_LAT", "6X", "x-", 120.0)]
    four_fields = two_fields + [("F3_AP", "6X", "y+", 150.0), ("F4_PA", "6X", "y-", 150.0)]
    run_a, run_b = "2026-01-10T09:00:00", "2026-03-02T14:30:00"
    v_a, v_b = "16.1 (SYNTHETIC)", "18.0 (SYNTHETIC)"
    new_kw = dict(photon_model="AAA_1800", build="18.0.0.12", log_time="2026-03-02T11:00:00", saved="2026-03-02T11:00:05")

    def hot_point(x, y, z, d):
        out = d * 1.004
        sel = (x == 0) & (y == 0) & (z == 0)
        return np.where(sel, d * 1.03, out)

    baseline = [
        Plan("TPS_Syn1", "Box2F_v16", "1.2.999.10.1", "Other (not prostate / head & neck)", two_fields),
        Plan("TPS_Syn2", "Box4F_v16", "1.2.999.20.1", "Other (not prostate / head & neck)", four_fields),
        Plan("TPS_Syn3", "PROS_v16", "1.2.999.30.1", "Prostate", four_fields,
             constraint_values=[10.0, 30.0, 24.95, 40.0, 2.0, 2.1, 20.0]),
        Plan("TPS_Syn4", "Box2F_v16", "1.2.999.40.1", "Other (not prostate / head & neck)", two_fields),
    ]
    after = [
        Plan("TPS_Syn1", "Box2F_v16", "1.2.999.10.1", "Other (not prostate / head & neck)", two_fields, **new_kw),
        Plan("TPS_Syn2", "Box4F_v16", "1.2.999.20.1", "Other (not prostate / head & neck)", four_fields,
             perturb=hot_point, **new_kw),
        Plan("TPS_Syn3", "PROS_v16", "1.2.999.30.1", "Prostate", four_fields,
             perturb=lambda x, y, z, d: d * 1.003, constraint_values=[10.03, 30.09, 25.03, 40.1, 2.0, 2.1, 20.05],
             **new_kw),
        Plan("TPS_Syn4", "Box2F_v16", "1.2.999.40.1", "Other (not prostate / head & neck)", two_fields,
             image="CT_SYN_B", **new_kw),
    ]
    for p in baseline:
        export_plan(folder, p, run_a, v_a, spacing=spacing)
    for p in after:
        export_plan(folder, p, run_b, v_b, spacing=spacing)

    # TPS_Syn5: the script's own pairing within one run (old copy and recalculated copy in one course)
    old = Plan("TPS_Syn5", "Box2F_old", "1.2.999.50.1", "Other (not prostate / head & neck)", two_fields,
               calc_order=2, calc_order_of=2)
    new = Plan("TPS_Syn5", "Box2F_new", "1.2.999.50.2", "Other (not prostate / head & neck)", two_fields,
               calc_order=1, calc_order_of=2, mu_scale=1.002, **new_kw)
    old.counterpart, new.counterpart = new, old
    export_plan(folder, old, run_b, v_b, spacing=spacing)
    export_plan(folder, new, run_b, v_b, spacing=spacing)
    return folder
