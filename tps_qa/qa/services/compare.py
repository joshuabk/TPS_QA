"""Comparisons of an old and a new plan export (project brief, "Analysis the app should perform").

Dose grids
  - joined on x, y, z (the script puts every point on a multiple of the spacing)
  - difference = new - old, in cGy and in percent of the local (old) dose or of the old maximum (a setting)
  - a missing point or empty cell means "below that file's threshold"; points absent from both are ignored
  - a point present in only one file agrees when its dose is no more than the other file's
    threshold plus the tolerance (the other value is somewhere below that threshold)
  - differences of 0.01 cGy or less are the rounding of the export (doses are written to two decimals)
    and always count as agreement
CT grids: values on the same image should be identical; any difference is reported.
Constraints: lined up by constraint set, protocol structure, matched structure, metric and dose level.
"""
import math

import numpy as np
import pandas as pd
from django.db import transaction
from django.utils import timezone

from ..models import ConstraintComparison, Export, Pair, QASettings

ROUNDING_CGY = 0.01 + 1e-9        # export resolution of the dose values
MAX_LISTED_POINTS = 5000          # points outside tolerance kept for the detail page
SCATTER_POINTS = 4000
HIST_BINS = 41


# ---------------------------------------------------------------------------
#  Reading grid files
# ---------------------------------------------------------------------------
def read_grid(path):
    df = pd.read_csv(path, encoding="utf-8-sig")
    for c in ("x_mm", "y_mm", "z_mm"):
        df[c] = df[c].astype(float)
    # integer keys in 1/100 mm, so the join does not depend on floating-point equality
    df["kx"] = np.round(df["x_mm"] * 100).astype(np.int64)
    df["ky"] = np.round(df["y_mm"] * 100).astype(np.int64)
    df["kz"] = np.round(df["z_mm"] * 100).astype(np.int64)
    return df


def join_grids(old_df, new_df, old_col, new_col):
    a = old_df[["kx", "ky", "kz", "x_mm", "y_mm", "z_mm", old_col]].rename(columns={old_col: "old"})
    b = new_df[["kx", "ky", "kz", "x_mm", "y_mm", "z_mm", new_col]].rename(columns={new_col: "new"})
    m = a.merge(b, on=["kx", "ky", "kz"], how="outer", suffixes=("", "_n"))
    for c in ("x_mm", "y_mm", "z_mm"):
        m[c] = m[c].fillna(m[c + "_n"])
        m.drop(columns=[c + "_n"], inplace=True)
    m = m[m["old"].notna() | m["new"].notna()].reset_index(drop=True)   # absent from both: ignored
    return m


# ---------------------------------------------------------------------------
#  Rule 3: may two grids be compared point by point?
# ---------------------------------------------------------------------------
def _short(uid):
    uid = str(uid)
    return uid if len(uid) <= 20 else "…" + uid[-14:]


def comparability_problems(old_export, new_export):
    o, n = old_export.plan_export, new_export.plan_export
    problems = []
    checks = [
        ("image", o.image_series_uid, n.image_series_uid, o.image_id, n.image_id),
        ("frame of reference", o.frame_of_reference_uid, n.frame_of_reference_uid, None, None),
        ("structure set", o.structure_set_uid, n.structure_set_uid, o.structure_set_id, n.structure_set_id),
        ("grid spacing (mm)", old_export.spacing_mm, new_export.spacing_mm, None, None),
        ("body structure", old_export.body_structure, new_export.body_structure, None, None),
    ]
    for label, a, b, a_name, b_name in checks:
        if a in (None, "") or b in (None, ""):
            problems.append(f"{label} is missing from one of the exports")
        elif a != b:
            if a_name is not None:
                problems.append(f"different {label}: {a_name or '?'} (UID {_short(a)}) in reference, "
                                f"{b_name or '?'} (UID {_short(b)}) in new")
            elif isinstance(a, str) and len(a) > 20:
                problems.append(f"different {label} UID: {_short(a)} in reference, {_short(b)} in new")
            else:
                problems.append(f"different {label}: {a:g} in reference, {b:g} in new" if isinstance(a, float)
                                else f"different {label}: {a} in reference, {b} in new")
    return problems


# ---------------------------------------------------------------------------
#  Dose difference statistics
# ---------------------------------------------------------------------------
def point_differences(m, old_thr, new_thr, old_max, tol, mode):
    """Adds diff_cgy, pct, within, side columns to the joined frame m (old / new in cGy)."""
    a = m["old"].to_numpy(float)
    b = m["new"].to_numpy(float)
    both = ~np.isnan(a) & ~np.isnan(b)
    old_missing = np.isnan(a) & ~np.isnan(b)
    new_missing = ~np.isnan(a) & np.isnan(b)
    old_thr = old_thr or 0.0
    new_thr = new_thr or 0.0

    diff = np.zeros(len(m))
    diff[both] = b[both] - a[both]
    # one-sided: the smallest difference that is consistent with the missing value being below its threshold
    diff[old_missing] = np.maximum(b[old_missing] - old_thr, 0.0)
    diff[new_missing] = -np.maximum(a[new_missing] - new_thr, 0.0)

    if mode == QASettings.MODE_GLOBAL:
        denom = np.full(len(m), old_max if old_max else np.nan)
    else:
        denom = np.where(np.isnan(a), old_thr, a)     # local dose; below-threshold old value is at most old_thr
    with np.errstate(divide="ignore", invalid="ignore"):
        pct = np.where(denom > 0, 100.0 * diff / denom, np.where(np.abs(diff) > 0, np.inf, 0.0))

    within = (np.abs(pct) <= tol + 1e-9) | (np.abs(diff) <= ROUNDING_CGY)
    side = np.where(both, "both", np.where(old_missing, "new only", "old only"))
    m = m.copy()
    m["diff_cgy"] = diff
    m["pct"] = pct
    m["within"] = within
    m["side"] = side
    return m


def _f(v, nd=4):
    if v is None:
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(v):
        return None
    if math.isinf(v):
        return 1e9 if v > 0 else -1e9
    return round(v, nd)


def summarize(m, tol):
    n = len(m)
    if n == 0:
        return {"points": 0}
    both = m["side"] == "both"
    absd = m["pct"].abs()
    worst_i = int(absd.idxmax())
    return {
        "points": n,
        "points_both": int(both.sum()),
        "points_old_only": int((m["side"] == "old only").sum()),
        "points_new_only": int((m["side"] == "new only").sum()),
        "points_identical": int((both & (m["diff_cgy"].abs() < 0.005)).sum()),
        "max_abs_pct": _f(absd.max()),
        "max_signed_pct": _f(m["pct"].iloc[worst_i]),
        "mean_pct": _f(m.loc[both, "pct"].mean()) if both.any() else None,
        "mean_abs_pct": _f(m.loc[both, "pct"].abs().mean()) if both.any() else None,
        "max_signed_diff_cgy": _f(m["diff_cgy"].iloc[worst_i]),
        "max_abs_diff_cgy": _f(m["diff_cgy"].abs().max()),
        "largest_cgy_signed": _f(m["diff_cgy"].iloc[int(m["diff_cgy"].abs().idxmax())]),
        "mean_diff_cgy": _f(m.loc[both, "diff_cgy"].mean()) if both.any() else None,
        "mean_abs_diff_cgy": _f(m.loc[both, "diff_cgy"].abs().mean()) if both.any() else None,
        "percent_within": _f(100.0 * m["within"].mean()),
        "points_outside": int((~m["within"]).sum()),
    }


def local_gradient(old_df, col, spacing):
    """|grad D| (cGy/mm) of the old dose at each of its points, from neighbours on the lattice."""
    d = old_df[["kx", "ky", "kz", col]].dropna()
    if d.empty:
        return {}
    step = int(round(spacing * 100))
    ix = ((d["kx"] - d["kx"].min()) // step).to_numpy()
    iy = ((d["ky"] - d["ky"].min()) // step).to_numpy()
    iz = ((d["kz"] - d["kz"].min()) // step).to_numpy()
    shape = (ix.max() + 3, iy.max() + 3, iz.max() + 3)
    if np.prod(shape) > 60_000_000:      # protect memory on very fine grids
        return {}
    grid = np.full(shape, np.nan)
    grid[ix + 1, iy + 1, iz + 1] = d[col].to_numpy(float)
    g2 = np.zeros(len(d))
    for axis in range(3):
        off = [0, 0, 0]
        off[axis] = 1
        up = grid[ix + 1 + off[0], iy + 1 + off[1], iz + 1 + off[2]]
        dn = grid[ix + 1 - off[0], iy + 1 - off[1], iz + 1 - off[2]]
        c = grid[ix + 1, iy + 1, iz + 1]
        g = np.where(~np.isnan(up) & ~np.isnan(dn), (up - dn) / (2 * spacing),
                     np.where(~np.isnan(up), (up - c) / spacing,
                              np.where(~np.isnan(dn), (c - dn) / spacing, 0.0)))
        g2 += g * g
    keys = list(zip(d["kx"].to_numpy(), d["ky"].to_numpy(), d["kz"].to_numpy()))
    return dict(zip(keys, np.sqrt(g2)))


def point_list(rows, grad, old_max, settings):
    out = []
    for r in rows.itertuples(index=False):
        g = grad.get((r.kx, r.ky, r.kz)) if grad else None
        shift = None
        if g is not None and g > 0:
            shift = abs(r.diff_cgy) / g
        ref = r.old if not math.isnan(r.old) else r.new
        out.append({
            "x": _f(r.x_mm, 2), "y": _f(r.y_mm, 2), "z": _f(r.z_mm, 2),
            "old": _f(r.old, 2), "new": _f(r.new, 2), "diff_cgy": _f(r.diff_cgy, 3), "pct": _f(r.pct, 3),
            "within": bool(r.within), "side": r.side,
            "band": band_of(ref, old_max, settings),
            "gradient_cgy_per_mm": _f(g, 3), "shift_mm": _f(shift, 2),
        })
    return out


def band_of(dose, old_max, settings):
    if not old_max or dose is None or (isinstance(dose, float) and math.isnan(dose)):
        return ""
    p = 100.0 * dose / old_max
    if p >= settings["high_dose_percent"]:
        return "high"
    if p < settings["low_dose_percent"]:
        return "low"
    return "medium"


def histogram(pct, tol):
    finite = pct[np.isfinite(pct)]
    if len(finite) == 0:
        return {"edges": [], "counts": []}
    lim = max(3 * tol, float(np.percentile(np.abs(finite), 99.9)) if len(finite) else tol)
    lim = min(max(lim, 0.1), 100.0)
    edges = np.linspace(-lim, lim, HIST_BINS + 1)
    clipped = np.clip(finite, -lim, lim)
    counts, _ = np.histogram(clipped, bins=edges)
    return {"edges": [round(float(e), 4) for e in edges], "counts": [int(c) for c in counts],
            "clipped_at": round(lim, 4), "infinite": int((~np.isfinite(pct)).sum())}


def scatter_sample(m):
    pts = m[np.isfinite(m["pct"])]
    if len(pts) > SCATTER_POINTS:
        out = pts[~pts["within"]]
        rest = pts[pts["within"]].sample(n=max(SCATTER_POINTS - len(out), 0), random_state=0)
        pts = pd.concat([out.head(SCATTER_POINTS), rest])
    ref = pts["old"].fillna(pts["new"])
    return [[_f(d, 2), _f(p, 3), bool(w), _f(c, 3)] for d, p, w, c in zip(ref, pts["pct"], pts["within"], pts["diff_cgy"])]


def planes_through(m, point):
    """Three planes of percent differences through 'point' (x, y, z keys in 1/100 mm)."""
    kx, ky, kz = point
    out = {}
    for name, fixed, (u, v) in (("axial", "kz", ("kx", "ky")), ("coronal", "ky", ("kx", "kz")),
                                ("sagittal", "kx", ("ky", "kz"))):
        val = {"kx": kx, "ky": ky, "kz": kz}[fixed]
        sl = m[m[fixed] == val]
        us = sorted(set(sl[u].tolist()))
        vs = sorted(set(sl[v].tolist()))
        ui = {k: i for i, k in enumerate(us)}
        vi = {k: i for i, k in enumerate(vs)}
        cells = [[None] * len(us) for _ in vs]
        cgy = [[None] * len(us) for _ in vs]
        for uu, vv, p, c in zip(sl[u], sl[v], sl["pct"], sl["diff_cgy"]):
            cells[vi[vv]][ui[uu]] = _f(p, 3)
            cgy[vi[vv]][ui[uu]] = _f(c, 3)
        out[name] = {"fixed_axis": fixed[1], "fixed_mm": val / 100.0,
                     "u_axis": u[1], "v_axis": v[1],
                     "u_mm": [k / 100.0 for k in us], "v_mm": [k / 100.0 for k in vs], "pct": cells, "cgy": cgy}
    return out


def compare_columns(old_df, new_df, old_col, new_col, old_thr, new_thr, old_max, settings, spacing,
                    detail=True):
    tol = settings["dose_tolerance_percent"]
    m = join_grids(old_df, new_df, old_col, new_col)
    m = point_differences(m, old_thr, new_thr, old_max, tol, settings["difference_mode"])
    result = summarize(m, tol)
    if not detail or len(m) == 0:
        return result, m

    # high / medium / low dose split, by the old dose (or the new where the old is below threshold)
    ref = m["old"].fillna(m["new"])
    bands = {}
    for band in ("high", "medium", "low"):
        p = 100.0 * ref / old_max if old_max else ref * np.nan
        if band == "high":
            sel = p >= settings["high_dose_percent"]
        elif band == "low":
            sel = p < settings["low_dose_percent"]
        else:
            sel = (p >= settings["low_dose_percent"]) & (p < settings["high_dose_percent"])
        bands[band] = summarize(m[sel].reset_index(drop=True), tol) if sel.any() else {"points": 0}
    result["bands"] = bands

    grad = local_gradient(old_df, old_col, spacing)
    order = m["pct"].abs().sort_values(ascending=False).index
    result["worst_points"] = point_list(m.loc[order[: settings["worst_points_shown"]]], grad, old_max, settings)
    outside = m[~m["within"]]
    outside = outside.loc[outside["pct"].abs().sort_values(ascending=False).index]
    result["outside_points"] = point_list(outside.head(MAX_LISTED_POINTS), grad, old_max, settings)
    result["outside_points_truncated"] = bool(len(outside) > MAX_LISTED_POINTS)
    result["histogram"] = histogram(m["pct"].to_numpy(float), tol)
    result["histogram_cgy"] = histogram(m["diff_cgy"].to_numpy(float), ROUNDING_CGY)
    result["scatter"] = scatter_sample(m)
    w = m.loc[order[0]]
    result["planes_through"] = {"x": w["x_mm"], "y": w["y_mm"], "z": w["z_mm"]}
    result["planes"] = planes_through(m, (w["kx"], w["ky"], w["kz"]))
    return result, m


def passes(summary, settings):
    if not summary or summary.get("points", 0) == 0:
        return None
    if settings["pass_rule"] == QASettings.RULE_ALL:
        return summary["points_outside"] == 0
    return summary["percent_within"] >= settings["pass_fraction_percent"] - 1e-9


def compare_dose(old_export, new_export, settings):
    old_df = read_grid(old_export.csv_path)
    new_df = read_grid(new_export.csv_path)
    result, m = compare_columns(old_df, new_df, "Dose_cGy", "Dose_cGy", old_export.threshold_cgy,
                                new_export.threshold_cgy, old_export.max_dose_cgy, settings, old_export.spacing_mm)
    from . import trace as trace_mod
    result["_trace"] = trace_mod.build_trace(old_export, new_export, m, settings)
    result["old_threshold_cgy"] = old_export.threshold_cgy
    result["new_threshold_cgy"] = new_export.threshold_cgy
    result["old_max_cgy"] = old_export.max_dose_cgy
    result["new_max_cgy"] = new_export.max_dose_cgy
    result["max_dose_change_pct"] = _f(100.0 * (new_export.max_dose_cgy - old_export.max_dose_cgy)
                                       / old_export.max_dose_cgy) if old_export.max_dose_cgy else None
    result["passes"] = passes(result, settings)
    result["fields"] = compare_fields(old_export, new_export, old_df, new_df, settings)
    return result


def compare_fields(old_export, new_export, old_df, new_df, settings):
    og = old_export.specific_json.get("grid", {})
    ng = new_export.specific_json.get("grid", {})
    ocols = {c.get("field"): c for c in og.get("fieldColumns") or []}
    ncols = {c.get("field"): c for c in ng.get("fieldColumns") or []}
    if not ocols and not ncols:
        return {"exported": False}
    limit = settings["field_sum_limit_percent"]
    ofs = (og.get("fieldSumCheck") or {}).get("maxAbsDifference_percentOfMax")
    nfs = (ng.get("fieldSumCheck") or {}).get("maxAbsDifference_percentOfMax")
    out = {"exported": True, "old_field_sum_check_pct": ofs, "new_field_sum_check_pct": nfs,
           "old_fields_without_dose": og.get("fieldsWithoutDose") or [],
           "new_fields_without_dose": ng.get("fieldsWithoutDose") or [], "rows": []}
    bad = [w for w, v in (("old", ofs), ("new", nfs)) if v is not None and v > limit]
    if bad:
        out["skipped_reason"] = (f"field doses do not add up to the plan dose in the {' and '.join(bad)} export "
                                 f"(field-sum check over {limit}% of max), so the field columns are not compared")
    for field in list(ocols) + [f for f in ncols if f not in ocols]:
        oc, nc = ocols.get(field), ncols.get(field)
        row = {"field": field, "energy": (nc or oc).get("energy"),
               "old_mu": oc and oc.get("mu"), "new_mu": nc and nc.get("mu"),
               "old_max_cgy": oc and oc.get("maxPointDose_cGy"), "new_max_cgy": nc and nc.get("maxPointDose_cGy")}
        if oc is None or nc is None:
            row["note"] = "only in the " + ("new" if oc is None else "reference") + " export"
        elif not bad:
            summ, _ = compare_columns(old_df, new_df, oc["column"], nc["column"], oc.get("doseThreshold_cGy"),
                                      nc.get("doseThreshold_cGy"), oc.get("maxPointDose_cGy"), settings,
                                      old_export.spacing_mm, detail=False)
            row.update(summ)
            row["passes"] = passes(summ, settings)
        out["rows"].append(row)
    return out


# ---------------------------------------------------------------------------
#  CT number grids
# ---------------------------------------------------------------------------
def compare_ct(old_export, new_export):
    a = read_grid(old_export.csv_path)
    b = read_grid(new_export.csv_path)
    m = a.merge(b, on=["kx", "ky", "kz"], how="outer", suffixes=("_old", "_new"), indicator=True)
    both = m[m["_merge"] == "both"]
    d = (both["CT_HU_new"] - both["CT_HU_old"])
    differ = both[d.abs() > 0.05]
    res = {
        "points_old": len(a), "points_new": len(b), "points_both": len(both),
        "points_old_only": int((m["_merge"] == "left_only").sum()),
        "points_new_only": int((m["_merge"] == "right_only").sum()),
        "points_differ": len(differ), "max_abs_hu_diff": _f(d.abs().max()) if len(d) else None,
    }
    if "RelElectronDensity_old" in m and "RelElectronDensity_new" in m:
        dd = (both["RelElectronDensity_new"] - both["RelElectronDensity_old"]).abs()
        res["density_points_differ"] = int((dd > 0.00005).sum())
        res["max_abs_density_diff"] = _f(dd.max(), 5)
    worst = differ.assign(ad=d.loc[differ.index].abs()).sort_values("ad", ascending=False).head(50)
    res["worst_points"] = [{"x": _f(r.x_mm_old, 2), "y": _f(r.y_mm_old, 2), "z": _f(r.z_mm_old, 2),
                            "old": _f(r.CT_HU_old, 1), "new": _f(r.CT_HU_new, 1)} for r in worst.itertuples()]
    has_density = "RelElectronDensity_old" in m and "RelElectronDensity_new" in m

    def stats(col):
        v = both[col]
        return {"min": _f(v.min(), 1), "max": _f(v.max(), 1), "mean": _f(v.mean(), 2)} if len(v) else {}
    res["stats"] = {"old": stats("CT_HU_old"), "new": stats("CT_HU_new")}
    res["mean_hu_diff"] = _f(d.mean(), 3) if len(d) else None
    # points to look up in Eclipse: lowest and highest CT number, then points spread evenly through the grid
    samples = []
    if len(both):
        o = both.sort_values(["kx", "ky", "kz"]).reset_index(drop=True)
        by_hu = o.sort_values(["CT_HU_old", "kx", "ky", "kz"])
        picks = [(by_hu.index[0], "lowest CT number"), (by_hu.index[-1], "highest CT number")]
        picks += [((i * len(o)) // 7, "spread through the grid") for i in range(1, 7)]
        seen = set()
        for idx, why in picks:
            if idx in seen:
                continue
            seen.add(idx)
            r = o.loc[idx]
            row = {"x": _f(r["x_mm_old"], 2), "y": _f(r["y_mm_old"], 2), "z": _f(r["z_mm_old"], 2),
                   "old": _f(r["CT_HU_old"], 1), "new": _f(r["CT_HU_new"], 1),
                   "diff": _f(r["CT_HU_new"] - r["CT_HU_old"], 1), "why": why}
            if has_density:
                row["old_density"] = _f(r["RelElectronDensity_old"], 4)
                row["new_density"] = _f(r["RelElectronDensity_new"], 4)
            samples.append(row)
    res["sample_points"] = samples
    res["has_density"] = bool(has_density)
    og = old_export.specific_json.get("grid", {})
    ng = new_export.specific_json.get("grid", {})
    res["density_source"] = {"old": og.get("densitySource", ""), "new": ng.get("densitySource", "")}
    res["density_table"] = {"old": og.get("ctToDensityTable") or [], "new": ng.get("ctToDensityTable") or []}
    res["density_table_changed"] = (og.get("ctToDensityTable") or []) != (ng.get("ctToDensityTable") or [])
    res["identical"] = (res["points_differ"] == 0 and res["points_old_only"] == 0 and res["points_new_only"] == 0
                        and not res.get("density_points_differ"))
    return res


# ---------------------------------------------------------------------------
#  Constraint sets
# ---------------------------------------------------------------------------
def compare_constraints(pair, old_export, new_export, tolerance_percent=1.0):
    ConstraintComparison.objects.filter(pair=pair).delete()
    old_rows = {r.key: r for r in old_export.constraint_rows.all()}
    new_rows = {r.key: r for r in new_export.constraint_rows.all()}
    keys = list(old_rows) + [k for k in new_rows if k not in old_rows]
    objs = []
    for k in keys:
        o, n = old_rows.get(k), new_rows.get(k)
        r = o or n
        cc = ConstraintComparison(
            pair=pair, constraint_set=r.constraint_set, protocol_structure=r.protocol_structure,
            matched_structure=r.matched_structure, metric=r.metric, dose_level_cgy=r.dose_level_cgy,
            limit=r.limit, unit=r.unit,
            old_value=o.plan_value if o else None, new_value=n.plan_value if n else None,
            old_result=o.result if o else "", new_result=n.result if n else "",
            old_volume_cc=o.structure_volume_cc if o else None, new_volume_cc=n.structure_volume_cc if n else None,
            only_in="" if (o and n) else ("old" if o else "new"))
        if cc.old_value is not None and cc.new_value is not None:
            cc.change = round(cc.new_value - cc.old_value, 4)
        cc.result_flipped = bool(o and n and o.result != n.result)
        if cc.old_volume_cc is not None and cc.new_volume_cc is not None:
            cc.volume_changed = abs(cc.new_volume_cc - cc.old_volume_cc) > 0.005
        objs.append(cc)
    ConstraintComparison.objects.bulk_create(objs)
    changed = [c for c in objs if c.change not in (None, 0)]
    pcts = [abs(c.change_percent) if c.change_percent is not None else float("inf") for c in changed]
    finite = [x for x in pcts if x != float("inf")]
    return {
        "tolerance_percent": tolerance_percent,
        "values_outside": sum(1 for x in pcts if x > tolerance_percent),
        "largest_change_percent": round(max(finite), 4) if finite else 0,
        "rows": len(objs),
        "values_changed": len(changed),
        "results_flipped": sum(c.result_flipped for c in objs),
        "met_to_not_met": sum(1 for c in objs if c.old_result == "MET" and c.new_result == "NOT MET"),
        "not_met_to_met": sum(1 for c in objs if c.old_result == "NOT MET" and c.new_result == "MET"),
        "volumes_changed": sum(c.volume_changed for c in objs),
        "only_old": sum(1 for c in objs if c.only_in == "old"),
        "only_new": sum(1 for c in objs if c.only_in == "new"),
        "largest_change": max((abs(c.change) for c in changed), default=0),
        "old_set": old_export.constraint_set_name, "new_set": new_export.constraint_set_name,
    }


# ---------------------------------------------------------------------------
#  Inputs (step 3 of the brief): what went into the calculation
# ---------------------------------------------------------------------------
def _fmt(v):
    if v is None or v == "":
        return "—"
    if isinstance(v, float):
        return f"{v:g}"
    if isinstance(v, (list, dict)):
        import json
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def input_differences(o, n):
    """Every compared input, with whether it differs.

    category 'plan': an input that should not change in a recalculation (a difference needs review)
    category 'calculation': expected to change after an upgrade (shown, but not a reason for review)
    """
    rows = []

    def add(category, item, a, b, tol=None):
        if isinstance(a, (int, float)) and isinstance(b, (int, float)) and tol is not None:
            differs = abs(a - b) > tol
        else:
            differs = (a or None) != (b or None)
        rows.append({"category": category, "item": item, "old": _fmt(a), "new": _fmt(b), "differs": differs})

    oc, nc = o.common_json, n.common_json
    add("plan", "Total MU", o.total_mu, n.total_mu, tol=0.005)
    ofields = {(f.get("field")): f for f in oc.get("fields") or []}
    nfields = {(f.get("field")): f for f in nc.get("fields") or []}
    for fid in list(ofields) + [f for f in nfields if f not in ofields]:
        a, b = ofields.get(fid), nfields.get(fid)
        add("plan", f"MU, field {fid}", a and a.get("mu"), b and b.get("mu"), tol=0.005)
        add("plan", f"Energy, field {fid}", a and a.get("energy"), b and b.get("energy"))
    add("plan", "Plan normalization (%)", o.plan_normalization, n.plan_normalization, tol=0.00005)
    oopt = ((oc.get("calculation") or {}).get("photonOptions")) or {}
    nopt = ((nc.get("calculation") or {}).get("photonOptions")) or {}
    for k in list(oopt) + [k for k in nopt if k not in oopt]:
        add("plan", f"Calculation option: {k}", oopt.get(k), nopt.get(k))
    add("plan", "Imaging device (CT calibration)", o.imaging_device, n.imaging_device)
    ohu = {a.get("structure"): a.get("hu") for a in oc.get("assignedHU") or []}
    nhu = {a.get("structure"): a.get("hu") for a in nc.get("assignedHU") or []}
    for st in list(ohu) + [s for s in nhu if s not in ohu]:
        add("plan", f"Assigned CT number: {st}", ohu.get(st), nhu.get(st), tol=0.05)
    add("plan", "Image", o.image_id, n.image_id)
    add("plan", "Image series UID", o.image_series_uid, n.image_series_uid)
    add("plan", "Structure set", o.structure_set_id, n.structure_set_id)
    add("plan", "Structure set UID", o.structure_set_uid, n.structure_set_uid)
    add("plan", "User origin (DICOM mm)", (oc.get("image") or {}).get("userOrigin_DICOM_mm"),
        (nc.get("image") or {}).get("userOrigin_DICOM_mm"))
    add("plan", "Prescription (cGy)", o.rx_dose_cgy, n.rx_dose_cgy, tol=0.005)
    add("plan", "Fractions", o.fractions, n.fractions, tol=0)

    add("calculation", "Photon model", o.photon_model, n.photon_model)
    add("calculation", "Electron model", o.electron_model, n.electron_model)
    add("calculation", "Algorithm builds (from calculation logs)", ", ".join(o.algorithm_builds),
        ", ".join(n.algorithm_builds))
    add("calculation", "Calculated (from calculation logs)", o.log_calculated and o.log_calculated.strftime("%Y-%m-%d %H:%M:%S"),
        n.log_calculated and n.log_calculated.strftime("%Y-%m-%d %H:%M:%S"))
    add("calculation", "Time in export", _time_with_source(o), _time_with_source(n))
    add("calculation", "Eclipse version", o.eclipse_version, n.eclipse_version)
    add("calculation", "ESAPI version", o.esapi_version, n.esapi_version)
    add("calculation", "Plan", o.plan, n.plan)
    add("calculation", "Plan UID", o.plan_uid, n.plan_uid)
    add("calculation", "Approval status", o.approval_status, n.approval_status)
    return rows


def _time_with_source(pe):
    if not pe.calculated:
        return f"unknown ({pe.calculated_source or 'no source'})"
    return f"{pe.calculated:%Y-%m-%d %H:%M:%S} ({pe.calculated_source})"


def recalculation_evidence(o, n):
    """Plain-language notes on whether the new plan was really recalculated (rule 6)."""
    notes = []
    if o.algorithm_builds and n.algorithm_builds:
        if set(o.algorithm_builds) == set(n.algorithm_builds):
            notes.append("The calculation logs name the same algorithm builds for reference and new.")
    else:
        notes.append("No algorithm build found in the calculation logs of "
                     + ("either export." if not (o.algorithm_builds or n.algorithm_builds) else
                        ("the reference export." if not o.algorithm_builds else "the new export.")))
    if o.log_calculated and n.log_calculated and o.log_calculated == n.log_calculated:
        notes.append("The calculation logs show the same calculation time for reference and new: "
                     "the new plan may be a copy that kept its dose, not a recalculation.")
    if n.calculated_source and n.calculated_source != "dose last saved":
        notes.append(f"The new export's time comes from '{n.calculated_source}', not from the dose.")
    return notes


# ---------------------------------------------------------------------------
#  Whole pair
# ---------------------------------------------------------------------------
def run_pair(pair, settings_obj=None):
    settings_obj = settings_obj or QASettings.get()
    settings = settings_obj.as_dict()
    o, n = pair.old, pair.new
    pair.settings_used = settings
    pair.error = ""
    reasons = []
    review = []
    fail = []
    c_review = []          # constraint-set findings, kept apart from the dose-grid findings
    c_fail = []
    ct_review = []         # CT number findings, also kept apart
    ct_fail = []

    pair.input_differences = input_differences(o, n)
    plan_diffs = [d for d in pair.input_differences if d["differs"] and d["category"] == "plan"]
    pair.input_difference_count = len(plan_diffs)
    pair.mu_change = (n.total_mu - o.total_mu) if (o.total_mu is not None and n.total_mu is not None) else None
    for note in recalculation_evidence(o, n):
        review.append(note)

    od, nd = o.dose_export, n.dose_export
    pair.dose_result = {}
    pair.trace = {}
    pair.max_abs_diff_percent = pair.percent_within_tolerance = pair.points_outside_tolerance = None
    pair.max_abs_diff_cgy = None
    pair.comparable = False
    pair.not_comparable_reasons = []
    if od and nd:
        problems = comparability_problems(od, nd)
        if problems:
            pair.not_comparable_reasons = problems
        else:
            pair.comparable = True
            try:
                dr = compare_dose(od, nd, settings)
                pair.trace = dr.pop("_trace", {})
                for which in ("old", "new"):
                    rec = pair.trace.get("files", {}).get(which, {})
                    if rec.get("unchanged_since_import") is False or rec.get("json_unchanged_since_import") is False:
                        review.append(f"The {'reference' if which == 'old' else which} export's files have changed on disk since they were imported.")
                ic = pair.trace.get("independent_check", {})
                if ic.get("points") and ic.get("agree") != ic.get("points"):
                    fail.append("The independent re-calculation of the hand-check points does not agree with the "
                                "main calculation.")
                pair.dose_result = dr
                pair.max_abs_diff_percent = dr.get("max_abs_pct")
                pair.max_abs_diff_cgy = dr.get("max_abs_diff_cgy")
                pair.percent_within_tolerance = dr.get("percent_within")
                pair.points_outside_tolerance = dr.get("points_outside")
                if dr.get("passes") is False:
                    fail.append(f"{dr['points_outside']} dose point(s) outside {settings['dose_tolerance_percent']}%"
                                f" (largest {dr['max_abs_pct']:.3g}%, {dr['max_signed_diff_cgy']:+.2f} cGy).")
                fields = dr.get("fields") or {}
                if fields.get("skipped_reason"):
                    review.append("Field doses: " + fields["skipped_reason"] + ".")
                bad_fields = [r["field"] for r in fields.get("rows", []) if r.get("passes") is False]
                if bad_fields:
                    fail.append("Field dose outside tolerance: " + ", ".join(bad_fields) + ".")
                if any(r.get("note") for r in fields.get("rows", [])):
                    review.append("The two exports do not have the same treatment fields.")
            except Exception as e:  # noqa: BLE001
                pair.error = f"Dose comparison failed: {e}"
                fail.append(pair.error)
    elif od or nd:
        pair.not_comparable_reasons = ["only one of the two has a dose grid"]
    else:
        pair.not_comparable_reasons = ["neither has a dose grid"]

    oct_, nct = o.ct_export, n.ct_export
    pair.ct_result = {}
    if oct_ and nct:
        problems = comparability_problems(oct_, nct)
        if problems:
            pair.ct_result = {"not_comparable": problems}
        else:
            try:
                pair.ct_result = compare_ct(oct_, nct)
                from . import trace as _trace
                pair.ct_result["files"] = {"old": _trace.file_record(oct_), "new": _trace.file_record(nct)}
                for which, label in (("old", "reference"), ("new", "new")):
                    rec = pair.ct_result["files"][which]
                    if rec.get("unchanged_since_import") is False or rec.get("json_unchanged_since_import") is False:
                        ct_review.append(f"The {label} CT grid files have changed on disk since they were imported.")
                if not pair.ct_result["identical"]:
                    ct_fail.append("CT numbers differ on the same image.")
                if pair.ct_result.get("density_table_changed"):
                    ct_review.append("The typed CT-to-density table differs between the exports.")
            except Exception as e:  # noqa: BLE001
                pair.ct_result = {"error": str(e)}
                ct_review.append(f"CT grid comparison failed: {e}")

    ocs, ncs = o.constraint_export, n.constraint_export
    pair.constraint_summary = {}
    ConstraintComparison.objects.filter(pair=pair).delete()
    if ocs and ncs:
        cs = compare_constraints(pair, ocs, ncs, settings["dose_tolerance_percent"])
        pair.constraint_summary = cs
        if cs["values_outside"]:
            c_fail.append(f"{cs['values_outside']} constraint value(s) changed by more than "
                          f"{settings['dose_tolerance_percent']}% (largest {cs['largest_change_percent']:.3g}%).")
        elif cs["values_changed"]:
            c_review.append(f"{cs['values_changed']} constraint value(s) changed, all within "
                            f"{settings['dose_tolerance_percent']}%.")
        if cs["volumes_changed"]:
            c_review.append(f"{cs['volumes_changed']} structure volume(s) changed.")

    if plan_diffs:
        review.append(f"{len(plan_diffs)} plan input(s) differ: " + ", ".join(d["item"] for d in plan_diffs[:6])
                      + ("…" if len(plan_diffs) > 6 else "") + ".")

    # dose-grid side on its own
    if not pair.comparable:
        if fail:
            pair.dose_status = Pair.FAIL
        else:
            pair.dose_status = Pair.NOT_COMPARABLE
        pair.dose_reasons = ["Dose grids not compared: " + "; ".join(pair.not_comparable_reasons)] + fail + review
    elif fail:
        pair.dose_status, pair.dose_reasons = Pair.FAIL, fail + review
    elif review:
        pair.dose_status, pair.dose_reasons = Pair.REVIEW, review
    else:
        pair.dose_status, pair.dose_reasons = Pair.PASS, []

    # both sides together (used by the QA report)
    fail, review = fail + ct_fail + c_fail, review + ct_review + c_review
    if not pair.comparable and not (pair.ct_result and "identical" in pair.ct_result) and not pair.constraint_summary:
        pair.status = Pair.NOT_COMPARABLE
        reasons = pair.not_comparable_reasons
    elif not pair.comparable:
        pair.status = Pair.FAIL if fail else Pair.NOT_COMPARABLE
        reasons = ["Dose grids not compared: " + "; ".join(pair.not_comparable_reasons)] + fail + review
    elif fail:
        pair.status = Pair.FAIL
        reasons = fail + review
    elif review:
        pair.status = Pair.REVIEW
        reasons = review
    else:
        pair.status = Pair.PASS
        reasons = []
    pair.status_reasons = reasons
    pair.compared_at = timezone.now()
    pair.save()
    return pair


def run_pairs(pairs):
    s = QASettings.get()
    for p in pairs:
        with transaction.atomic():
            run_pair(p, s)
