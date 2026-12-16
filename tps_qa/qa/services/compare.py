import re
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
FIXED_HIST_BINS = 15              # same bins for every plan (in units of the tolerance), so plans can be added up
FIXED_HIST_SPAN = 3.0             # the bins run from -3 to +3 tolerances; the end bins hold everything beyond
PROFILE_MAX_POINTS = 600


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
        # the reference and new dose at the point of the largest percentage difference
        "worst_old_cgy": _f(m["old"].iloc[worst_i], 2), "worst_new_cgy": _f(m["new"].iloc[worst_i], 2),
        "worst_x": _f(m["x_mm"].iloc[worst_i], 2), "worst_y": _f(m["y_mm"].iloc[worst_i], 2),
        "worst_z": _f(m["z_mm"].iloc[worst_i], 2),
        "sd_pct": _f(m.loc[both & np.isfinite(m["pct"]), "pct"].std(ddof=1)) if (both & np.isfinite(m["pct"])).sum() > 1 else None,
        "percent_within_2x": _f(100.0 * ((absd <= 2 * tol + 1e-9) | (m["diff_cgy"].abs() <= ROUNDING_CGY)).mean()),
        "hist_fixed": fixed_histogram(m["pct"].to_numpy(float), tol),
    }


def fixed_histogram(pct, tol):
    """Counts of points by percentage difference in bins that are the same for every plan: 15 bins from -3 to +3
    tolerances, with bin edges exactly on the tolerance and zero in the middle of the centre bin. A point exactly
    on an edge is counted in the bin nearer zero. The end bins include everything beyond."""
    if not tol or len(pct) == 0:
        return None
    v = np.nan_to_num(pct / tol, nan=0.0, posinf=1e9, neginf=-1e9)
    v = np.sign(v) * np.maximum(np.abs(v) - 1e-9, 0.0)
    span = FIXED_HIST_SPAN
    edges = np.linspace(-span, span, FIXED_HIST_BINS + 1)
    counts, _ = np.histogram(np.clip(v, -span + 1e-6, span - 1e-6), bins=edges)
    return {"tol": tol, "span": span, "counts": [int(c) for c in counts]}


def profiles_through(m, point):
    """Reference and new dose along x, y and z through 'point' (keys in 1/100 mm), for the overlay figure."""
    kx, ky, kz = point
    out = {}
    for axis, key, others in (("x", "kx", (("ky", ky), ("kz", kz))), ("y", "ky", (("kx", kx), ("kz", kz))),
                              ("z", "kz", (("kx", kx), ("ky", ky)))):
        line = m[(m[others[0][0]] == others[0][1]) & (m[others[1][0]] == others[1][1])].sort_values(key)
        if len(line) > PROFILE_MAX_POINTS:
            line = line.iloc[:: int(math.ceil(len(line) / PROFILE_MAX_POINTS))]
        out[axis] = {"at_mm": {"x": kx, "y": ky, "z": kz}[axis] / 100.0,
                     "fixed": ", ".join(f"{k[1]} = {v / 100.0:g} mm" for k, v in others),
                     "pos": [k / 100.0 for k in line[key]],
                     "old": [_f(v, 2) for v in line["old"]], "new": [_f(v, 2) for v in line["new"]],
                     "pct": [_f(v, 3) for v in line["pct"]], "within": [bool(w) for w in line["within"]]}
    return out


def local_gradient(old_df, col, spacing, wanted=None):
    """|grad D| (cGy/mm) of the reference dose, from neighbours on the lattice.

    Returns {(kx, ky, kz): gradient}. With 'wanted' (a frame with kx, ky, kz) only those points are returned,
    which keeps memory small on fine grids: the gradient is only shown for the listed points.
    """
    d = old_df[["kx", "ky", "kz", col]].dropna()
    if d.empty or (wanted is not None and len(wanted) == 0):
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
    if wanted is not None:               # keep only the rows that will be listed
        pos = pd.Series(np.arange(len(d)), index=pd.MultiIndex.from_arrays([d["kx"], d["ky"], d["kz"]]))
        want = pd.MultiIndex.from_arrays([wanted["kx"], wanted["ky"], wanted["kz"]]).unique()
        keep = pos.reindex(want).dropna().astype(int).to_numpy()
        d = d.iloc[keep]
        ix, iy, iz = ix[keep], iy[keep], iz[keep]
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


def gradient_frame(old_df, col, spacing):
    """kx, ky, kz and the dose gradient (cGy/mm) of the reference dose at every one of its points.

    Per axis the steeper slope to a neighbouring grid point is used. None on huge lattices.
    """
    d = old_df[["kx", "ky", "kz", col]].dropna()
    if d.empty or not spacing:
        return None
    step = int(round(spacing * 100))
    ix = ((d["kx"] - d["kx"].min()) // step).to_numpy()
    iy = ((d["ky"] - d["ky"].min()) // step).to_numpy()
    iz = ((d["kz"] - d["kz"].min()) // step).to_numpy()
    shape = (ix.max() + 3, iy.max() + 3, iz.max() + 3)
    if np.prod(shape) > 60_000_000:
        return None
    grid = np.full(shape, np.nan, dtype=np.float32)
    grid[ix + 1, iy + 1, iz + 1] = d[col].to_numpy(float)
    c = grid[ix + 1, iy + 1, iz + 1].astype(float)
    g2 = np.zeros(len(d))
    for axis in range(3):
        off = [0, 0, 0]
        off[axis] = 1
        up = grid[ix + 1 + off[0], iy + 1 + off[1], iz + 1 + off[2]].astype(float)
        dn = grid[ix + 1 - off[0], iy + 1 - off[1], iz + 1 - off[2]].astype(float)
        # the steeper of the two slopes to the neighbouring grid points: at the shoulder or foot of a
        # penumbra a central difference would halve the slope and overstate the equivalent shift
        gu = np.where(np.isnan(up), 0.0, np.abs(up - c) / spacing)
        gd = np.where(np.isnan(dn), 0.0, np.abs(c - dn) / spacing)
        g = np.maximum(gu, gd)
        g2 += g * g
    return pd.DataFrame({"kx": d["kx"].to_numpy(), "ky": d["ky"].to_numpy(), "kz": d["kz"].to_numpy(),
                         "grad": np.sqrt(g2)})


def gradient_analysis(m, old_df, col, spacing, old_max, settings, detail=True):
    """How the two calculations agree where the dose changes quickly (penumbra, build-up, edges).

    A point is 'high gradient' when the reference dose changes by at least the set percent of the maximum
    per mm. There a small sideways shift gives a large dose difference, so the difference is also expressed
    as the shift that would explain it: |dose difference| / gradient, in mm.
    """
    limit_pct = settings.get("high_gradient_percent_per_mm", 2.0)
    out = {"threshold_percent_per_mm": limit_pct, "spacing_mm": spacing}
    gf = gradient_frame(old_df, col, spacing) if old_max else None
    if gf is None:
        out["available"] = False
        return out
    limit = limit_pct / 100.0 * old_max
    out.update({"available": True, "threshold_cgy_per_mm": _f(limit, 3)})
    mm = m[m["side"] == "both"].merge(gf, on=["kx", "ky", "kz"], how="left")
    hg = mm[mm["grad"] >= limit].reset_index(drop=True)
    out["points"] = len(hg)
    out["percent_of_points"] = _f(100.0 * len(hg) / len(mm), 2) if len(mm) else None
    if not len(hg):
        return out
    tol = settings["dose_tolerance_percent"]
    summ = summarize(hg, tol)
    shift = (hg["diff_cgy"].abs() / hg["grad"]).to_numpy(float)
    pct_of_max = 100.0 * hg["diff_cgy"].to_numpy(float) / old_max
    worst_max_i = int(np.abs(pct_of_max).argmax())
    out.update({
        "max_signed_pct": summ["max_signed_pct"], "max_signed_diff_cgy": summ["max_signed_diff_cgy"],
        "mean_abs_pct": summ["mean_abs_pct"], "mean_abs_diff_cgy": summ["mean_abs_diff_cgy"],
        "points_outside": summ["points_outside"], "percent_within": summ["percent_within"],
        "points_identical": summ["points_identical"],
        "max_pct_of_max": _f(pct_of_max[worst_max_i], 3),
        "max_shift_mm": _f(shift.max(), 3), "mean_shift_mm": _f(shift.mean(), 4),
        "p95_shift_mm": _f(np.percentile(shift, 95), 3),
        "points_shift_over_1mm": int((shift > 1.0).sum()),
        "max_gradient_percent_per_mm": _f(100.0 * hg["grad"].max() / old_max, 2),
    })
    if detail:
        order = np.argsort(-shift, kind="stable")[:15]
        out["worst_points"] = [{
            "x": _f(r.x_mm, 2), "y": _f(r.y_mm, 2), "z": _f(r.z_mm, 2), "old": _f(r.old, 2), "new": _f(r.new, 2),
            "diff_cgy": _f(r.diff_cgy, 3), "pct": _f(r.pct, 3),
            "gradient_percent_per_mm": _f(100.0 * r.grad / old_max, 2), "shift_mm": _f(abs(r.diff_cgy) / r.grad, 3),
        } for r in hg.iloc[order].itertuples(index=False)]
    return out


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


ELECTRON_SKIP = {"available": False, "skipped": "electron", "points": None}


def is_electron(energy):
    """True for an electron beam energy as Eclipse writes it ("9E", "12E", "6E-HDTSe"), not for photons ("6X", "10X-FFF")."""
    return bool(re.match(r"^\s*\d+(\.\d+)?\s*(MeV|E)", str(energy or ""), re.I)) or "electron" in str(energy or "").lower()


def has_electrons(export):
    plan = getattr(export, "plan_export", None) or export
    fields = (getattr(plan, "common_json", None) or {}).get("fields") or []
    return any(is_electron(f.get("energy")) for f in fields)


def compare_columns(old_df, new_df, old_col, new_col, old_thr, new_thr, old_max, settings, spacing,
                    detail=True, gradient=True):
    tol = settings["dose_tolerance_percent"]
    m = join_grids(old_df, new_df, old_col, new_col)
    m = point_differences(m, old_thr, new_thr, old_max, tol, settings["difference_mode"])
    left_out = None
    if settings.get("shared_points_only", True):
        # only the points both files have are compared; the others are counted and reported, not graded
        one = m[m["side"] != "both"]
        left_out = {"old_only": int((one["side"] == "old only").sum()), "new_only": int((one["side"] == "new only").sum()),
                    "max_old_only_cgy": _f(one["old"].max(), 2) if one["old"].notna().any() else None,
                    "max_new_only_cgy": _f(one["new"].max(), 2) if one["new"].notna().any() else None}
        m = m[m["side"] == "both"].reset_index(drop=True)
    result = summarize(m, tol)
    if left_out is not None:
        result["shared_points_only"] = True
        result["points_old_only"], result["points_new_only"] = left_out["old_only"], left_out["new_only"]
        result["max_old_only_cgy"], result["max_new_only_cgy"] = left_out["max_old_only_cgy"], left_out["max_new_only_cgy"]
    if not gradient:
        # electron beams: the dose falls off with depth everywhere, so nearly the whole field would count as penumbra
        result["gradient"] = dict(ELECTRON_SKIP)
    elif len(m):
        try:
            result["gradient"] = gradient_analysis(m, old_df, old_col, spacing, old_max, settings, detail=detail)
        except Exception as e:  # noqa: BLE001 - the main comparison must not fail because of this extra
            result["gradient"] = {"available": False, "error": str(e)}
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

    order = m["pct"].abs().sort_values(ascending=False).index
    worst = m.loc[order[: settings["worst_points_shown"]]]
    outside = m[~m["within"]]
    outside = outside.loc[outside["pct"].abs().sort_values(ascending=False).index]
    listed = outside.head(MAX_LISTED_POINTS)
    grad = local_gradient(old_df, old_col, spacing, wanted=pd.concat([worst, listed])[["kx", "ky", "kz"]])
    result["worst_points"] = point_list(worst, grad, old_max, settings)
    result["outside_points"] = point_list(listed, grad, old_max, settings)
    result["outside_points_truncated"] = bool(len(outside) > MAX_LISTED_POINTS)
    result["histogram"] = histogram(m["pct"].to_numpy(float), tol)
    result["histogram_cgy"] = histogram(m["diff_cgy"].to_numpy(float), ROUNDING_CGY)
    result["scatter"] = scatter_sample(m)
    w = m.loc[order[0]]
    result["planes_through"] = {"x": w["x_mm"], "y": w["y_mm"], "z": w["z_mm"]}
    result["planes"] = planes_through(m, (w["kx"], w["ky"], w["kz"]))
    if len(outside):        # overlay figures only where something is outside tolerance
        result["profiles"] = profiles_through(m, (w["kx"], w["ky"], w["kz"]))
    return result, m


def passes(summary, settings):
    if not summary or summary.get("points", 0) == 0:
        return None
    if settings["pass_rule"] == QASettings.RULE_ALL:
        return summary["points_outside"] == 0
    return summary["percent_within"] >= settings["pass_fraction_percent"] - 1e-9


def raise_threshold(df, column, export_threshold, max_dose, percent):
    """Applies a dose threshold chosen in the app (percent of that column's maximum dose) on top of the export's:
    values below it are blanked, exactly as if the script had left them out. Returns the threshold in cGy.
    The app can only raise the threshold: doses below the export's threshold are not in the file."""
    thr = export_threshold or 0.0
    if percent is None or not max_dose or column not in df:
        return export_threshold
    wanted = percent * max_dose / 100.0
    if wanted <= thr:
        return export_threshold
    df.loc[df[column] < wanted, column] = np.nan
    return wanted


def compare_dose(old_export, new_export, settings, threshold_percent=None):
    old_df = read_grid(old_export.csv_path)
    new_df = read_grid(new_export.csv_path)
    old_thr = raise_threshold(old_df, "Dose_cGy", old_export.threshold_cgy, old_export.max_dose_cgy, threshold_percent)
    new_thr = raise_threshold(new_df, "Dose_cGy", new_export.threshold_cgy, new_export.max_dose_cgy, threshold_percent)
    result, m = compare_columns(old_df, new_df, "Dose_cGy", "Dose_cGy", old_thr,
                                new_thr, old_export.max_dose_cgy, settings, old_export.spacing_mm,
                                gradient=not (has_electrons(old_export) or has_electrons(new_export)))
    from . import trace as trace_mod
    result["_trace"] = trace_mod.build_trace(old_export, new_export, m, settings)
    result["old_threshold_cgy"] = old_thr
    result["new_threshold_cgy"] = new_thr
    result["threshold_percent_override"] = threshold_percent
    result["export_threshold_percent"] = (old_export.specific_json.get("grid") or {}).get("doseThreshold_percentOfMax")
    result["old_max_cgy"] = old_export.max_dose_cgy
    result["new_max_cgy"] = new_export.max_dose_cgy
    result["max_dose_change_pct"] = _f(100.0 * (new_export.max_dose_cgy - old_export.max_dose_cgy)
                                       / old_export.max_dose_cgy) if old_export.max_dose_cgy else None
    result["passes"] = passes(result, settings)
    result["fields"] = compare_fields(old_export, new_export, old_df, new_df, settings, threshold_percent)
    return result


def compare_fields(old_export, new_export, old_df, new_df, settings, threshold_percent=None):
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
            o_thr = raise_threshold(old_df, oc["column"], oc.get("doseThreshold_cGy"), oc.get("maxPointDose_cGy"), threshold_percent)
            n_thr = raise_threshold(new_df, nc["column"], nc.get("doseThreshold_cGy"), nc.get("maxPointDose_cGy"), threshold_percent)
            summ, _ = compare_columns(old_df, new_df, oc["column"], nc["column"], o_thr,
                                      n_thr, oc.get("maxPointDose_cGy"), settings,
                                      old_export.spacing_mm, detail=False,
                                      gradient=not is_electron(row["energy"]))
            row.update(summ)
            row["passes"] = passes(summ, settings)
        out["rows"].append(row)
    return out


# ---------------------------------------------------------------------------
#  Control points (IMRT / VMAT delivery): script v3.6 and later write them into the dose grid .json
# ---------------------------------------------------------------------------
CP_FIXED = ["index", "metersetWeight", "gantry_deg", "collimator_deg", "couch_deg", "X1_mm", "X2_mm", "Y1_mm", "Y2_mm"]
CP_KIND = {"metersetWeight": "meterset", "gantry_deg": "gantry", "collimator_deg": "collimator", "couch_deg": "couch",
           "X1_mm": "jaws", "X2_mm": "jaws", "Y1_mm": "jaws", "Y2_mm": "jaws"}
CP_TOLERANCE = 1e-6       # the values are written rounded; anything beyond floating-point noise is a change


def cp_column_name(i, leaves):
    """Name of column i of a control-point row: the nine fixed values, then MLC bank B (X1 side), then bank A."""
    if i < len(CP_FIXED):
        return CP_FIXED[i]
    k = i - len(CP_FIXED)
    if leaves and k < leaves:
        return f"MLC bank B (X1 side) leaf {k + 1} (mm)"
    if leaves and k < 2 * leaves:
        return f"MLC bank A (X2 side) leaf {k - leaves + 1} (mm)"
    return f"column {i + 1}"


def load_control_points(export):
    """{field: record with its rows} read from the export's .json on disk, or None when the file has none.
    The rows stay on disk; they are not copied into the database."""
    import json
    with open(export.json_path, "r", encoding="utf-8-sig") as f:
        j = json.load(f)
    cps = j.get("controlPoints")
    if not isinstance(cps, list) or not cps:
        return None
    return {"fields": {c.get("field"): c for c in cps if isinstance(c, dict)},
            "delivery_fingerprint": j.get("deliveryFingerprint")}


def compare_control_point_field(field, oc, nc):
    row = {"field": field, "old_count": oc and len(oc.get("rows") or []), "new_count": nc and len(nc.get("rows") or []),
           "old_fingerprint": oc and oc.get("fingerprint"), "new_fingerprint": nc and nc.get("fingerprint"),
           "mlc": (nc or oc).get("mlc"), "technique": (nc or oc).get("mlcPlanType")}
    if oc is None or nc is None:
        row.update(same=False, note="only in the " + ("new" if oc is None else "reference") + " export")
        return row
    notes = []
    for key, label in (("mlc", "MLC model"), ("mlcPlanType", "MLC technique"), ("leavesPerBank", "leaves per bank")):
        if oc.get(key) != nc.get(key):
            notes.append(f"{label} {oc.get(key)} → {nc.get(key)}")
    a_rows, b_rows = oc.get("rows") or [], nc.get("rows") or []
    if len(a_rows) != len(b_rows):
        notes.append(f"{len(a_rows)} control points in reference, {len(b_rows)} in new")
    leaves = nc.get("leavesPerBank") or oc.get("leavesPerBank") or 0
    values = points = 0
    first = None
    largest = None
    kinds = {}
    for a, b in zip(a_rows, b_rows):
        if len(a) != len(b):
            notes.append("rows of different length")
            break
        if a == b:
            continue
        da = np.abs(np.asarray(b, float) - np.asarray(a, float))
        idx = np.nonzero(da > CP_TOLERANCE)[0]
        if not len(idx):
            continue
        points += 1
        values += int(len(idx))
        cp_index = a[0]
        if first is None:
            first = cp_index
        for i in idx:
            name = cp_column_name(int(i), leaves)
            kind = CP_KIND.get(name, "index" if i == 0 else "leaves")
            kinds[kind] = max(kinds.get(kind, 0.0), float(da[i]))
            if largest is None or da[i] > largest["abs"]:
                largest = {"abs": float(da[i]), "control_point": cp_index, "what": name,
                           "old": a[int(i)], "new": b[int(i)], "diff": _f(b[int(i)] - a[int(i)], 6)}
    row.update(values_differ=values, points_differ=points, first_control_point=first, largest=largest,
               largest_by_kind={k: _f(v, 6) for k, v in kinds.items()}, note="; ".join(notes),
               same=not notes and values == 0)
    return row


def compare_control_points(old_export, new_export):
    """Every control point of every field, reference against new: meterset weight, gantry, collimator, couch,
    jaws and every MLC leaf. Returns {"available": False, ...} when the exports carry no control points."""
    a, b = load_control_points(old_export), load_control_points(new_export)
    if a is None and b is None:
        return {"available": False, "note": "The exports contain no control points (export script older than 3.6)."}
    if a is None or b is None:
        return {"available": False, "note": "Control points are only in the "
                                            + ("new" if a is None else "reference") + " export, so they cannot be compared."}
    fields = list(a["fields"]) + [f for f in b["fields"] if f not in a["fields"]]
    rows = [compare_control_point_field(f, a["fields"].get(f), b["fields"].get(f)) for f in fields]
    differ = [r for r in rows if not r["same"]]
    # the script writes its own fingerprint per field; it must tell the same story as this value-by-value comparison
    agree = all((r["old_fingerprint"] == r["new_fingerprint"]) == r["same"] for r in rows
                if r.get("old_fingerprint") and r.get("new_fingerprint"))
    return {"available": True, "fields": rows, "fields_same": len(rows) - len(differ), "fields_differ": len(differ),
            "identical": not differ, "control_points": sum(r.get("new_count") or 0 for r in rows),
            "old_delivery_fingerprint": a["delivery_fingerprint"], "new_delivery_fingerprint": b["delivery_fingerprint"],
            "fingerprints_agree": agree}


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
    if pair.dose_threshold_percent is not None:
        settings = {**settings, "pair_dose_threshold_percent": pair.dose_threshold_percent}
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
    if settings.get("flag_not_recalculated"):       # off by default: the physicist checks this by eye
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
                dr = compare_dose(od, nd, settings, pair.dose_threshold_percent)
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
                                f" (largest {dr['max_abs_pct']:.3g}%, {dr['max_signed_diff_cgy']:+.2f} cGy"
                                + (f" at x {dr['worst_x']:g}, y {dr['worst_y']:g}, z {dr['worst_z']:g} mm"
                                   if dr.get("worst_x") is not None else "") + ").")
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

    # control points: compared whenever both plans have a dose export, even if the grids themselves cannot be
    pair.control_point_result = {}
    if od and nd:
        try:
            cp = compare_control_points(od, nd)
        except Exception as e:  # noqa: BLE001 - reported with the pair, the dose result stands
            cp = {"available": False, "note": f"The control points could not be read: {e}"}
            review.append(cp["note"])
        pair.control_point_result = cp
        if cp.get("available") and not cp["identical"]:
            bad = [r["field"] for r in cp["fields"] if not r["same"]]
            fail.append("Control points not unchanged: " + ", ".join(str(b) for b in bad[:6])
                        + ("…" if len(bad) > 6 else "") + ".")
        if cp.get("available") and not cp.get("fingerprints_agree"):
            review.append("The script's control-point fingerprints do not agree with the value-by-value comparison.")

    oct_, nct = o.ct_export, n.ct_export
    pair.ct_result = {}
    from django.conf import settings as dj_settings
    if oct_ and nct and dj_settings.CT_SECTION:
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

    mu_diffs = [d for d in plan_diffs if d["item"] == "Total MU" or d["item"].startswith("MU, field")]
    if mu_diffs:        # MUs are locked in a recalculation: any change is a failure, not something to review
        fail.append("MU not unchanged: " + ", ".join(f"{d['item']} {d['old']} → {d['new']}" for d in mu_diffs[:6])
                    + ("…" if len(mu_diffs) > 6 else "") + ".")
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
    if pair.seed_kind == "different_seed" and pair.comparable:
        # the same plan calculated from another Monte Carlo seed: the differences are statistical noise, not graded
        note = ["Different Monte Carlo seed: differences are the statistical noise of the calculation. "
                "Shown for information, not graded as pass or fail."]
        hard = [r for r in fail if r.startswith(("MU not unchanged", "Control points not unchanged"))]
        if hard:
            pair.status = pair.dose_status = Pair.FAIL
            reasons = hard + note
        else:
            pair.status = pair.dose_status = Pair.INFO
            reasons = note
        pair.dose_reasons = list(reasons)
    pair.status_reasons = reasons
    pair.compared_at = timezone.now()
    pair.save()
    return pair


def run_pairs(pairs, progress=None):
    """Compare each pair. 'progress', when given, is called as progress(done, total, note) before each pair."""
    s = QASettings.get()
    pairs = list(pairs)
    for number, p in enumerate(pairs, start=1):
        if progress:
            progress(number - 1, len(pairs), f"{p.new.group}: {p.old.plan} and {p.new.plan}")
        with transaction.atomic():
            run_pair(p, s)
