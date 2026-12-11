"""Traceability: prove what was compared and let a person re-do the arithmetic by hand.

  - file fingerprints (SHA-256) of every file used, taken at import and again at each comparison
  - hand-check points per pair: the exact line of each CSV file the numbers came from, and the
    formula with the numbers filled in
  - an independent re-calculation of those points with plain text reading (no pandas), compared
    with the main calculation
"""
import hashlib
import math
import os

from .. import APP_VERSION
from ..models import QASettings


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def file_record(export):
    """Fingerprint of an export's data file now, against the one taken at import."""
    rec = {"file": os.path.basename(export.csv_path), "folder": os.path.dirname(export.csv_path),
           "json_file": os.path.basename(export.json_path), "json_sha256": export.json_sha256,
           "sha256_at_import": export.csv_sha256}
    try:
        rec["sha256"] = sha256_of(export.csv_path)
        if not export.csv_sha256:            # imported by an earlier version of the app: record it now
            export.csv_sha256 = rec["sha256"]
            export.csv_bytes = os.path.getsize(export.csv_path)
            export.save(update_fields=["csv_sha256", "csv_bytes"])
            rec["sha256_at_import"] = rec["sha256"]
        rec["bytes"] = os.path.getsize(export.csv_path)
        rec["unchanged_since_import"] = (not export.csv_sha256) or rec["sha256"] == export.csv_sha256
        rec["json_unchanged_since_import"] = sha256_of(export.json_path) == export.json_sha256
    except OSError as e:
        rec["error"] = str(e)
    return rec


def choose_points(m, old_max, n, settings):
    """A fixed, repeatable choice of hand-check points from the joined table (points in both files).

    Always: the highest old dose, the largest percentage difference, and the middle point of the
    high, medium and low dose levels. Further points are spread evenly over the dose range.
    """
    both = m[m["side"] == "both"]
    if both.empty:
        return []
    ordered = both.sort_values(["old", "kx", "ky", "kz"]).reset_index(drop=True)
    picks = []

    def add(row, why):
        key = (int(row["kx"]), int(row["ky"]), int(row["kz"]))
        if key not in [p[0] for p in picks]:
            picks.append((key, why))

    add(ordered.iloc[-1], "highest dose")
    worst = both.assign(a=both["pct"].abs()).sort_values(["a", "kx", "ky", "kz"], ascending=[False, True, True, True])
    add(worst.iloc[0], "largest difference")
    if old_max:
        p = 100.0 * ordered["old"] / old_max
        for name, sel in (("high dose", p >= settings["high_dose_percent"]),
                          ("medium dose", (p >= settings["low_dose_percent"]) & (p < settings["high_dose_percent"])),
                          ("low dose", p < settings["low_dose_percent"])):
            part = ordered[sel]
            if len(part):
                add(part.iloc[len(part) // 2], f"middle of the {name} points")
    i = 1
    while len(picks) < n and i <= 4 * n:
        add(ordered.iloc[min(len(ordered) - 1, (i * len(ordered)) // (4 * n + 1))], "spread over the dose range")
        i += 1
    return picks[:max(n, 0)] if n else []


def find_lines(path, keys, column="Dose_cGy"):
    """Read the file as plain text and return {key: (line number, the line, value of 'column')}.

    Line 1 is the header. This does not use pandas, so it is an independent reading of the file.
    """
    wanted = set(keys)
    found = {}
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        header = f.readline().rstrip("\r\n").split(",")
        col = header.index(column)
        for number, line in enumerate(f, start=2):
            parts = line.rstrip("\r\n").split(",")
            if len(parts) < 3:
                continue
            try:
                key = tuple(int(round(float(v) * 100)) for v in parts[:3])
            except ValueError:
                continue
            if key in wanted:
                text = parts[col] if col < len(parts) else ""
                found[key] = (number, line.rstrip("\r\n"), float(text) if text else None)
                if len(found) == len(wanted):
                    break
    return found


def worked_point(key, why, old_hit, new_hit, main_row, settings, old_max):
    """One hand-check point with its formula written out, recomputed independently of the main calculation."""
    tol = settings["dose_tolerance_percent"]
    local = settings["difference_mode"] == QASettings.MODE_LOCAL
    old_v = old_hit[2] if old_hit else None
    new_v = new_hit[2] if new_hit else None
    p = {"x": key[0] / 100.0, "y": key[1] / 100.0, "z": key[2] / 100.0, "why": why,
         "old_line": old_hit and old_hit[0], "old_text": old_hit and old_hit[1], "old": old_v,
         "new_line": new_hit and new_hit[0], "new_text": new_hit and new_hit[1], "new": new_v}
    if old_v is None or new_v is None:
        p["formula_cgy"] = "not in both files"
        return p
    diff = new_v - old_v
    denom = old_v if local else old_max
    pct = 100.0 * diff / denom if denom else float("nan")
    p["diff_cgy"] = round(diff, 4)
    p["pct"] = None if math.isnan(pct) else round(pct, 4)
    p["formula_cgy"] = f"{new_v:.2f} − {old_v:.2f} = {diff:+.2f} cGy"
    p["formula_pct"] = (f"({new_v:.2f} − {old_v:.2f}) ÷ {denom:.2f} × 100 = {pct:+.3f} %"
                        + ("" if local else "  (divided by the reference maximum dose)"))
    within = abs(pct) <= tol + 1e-9 or abs(diff) <= 0.01 + 1e-9
    p["within"] = bool(within)
    p["verdict"] = (f"|{pct:+.3f} %| ≤ {tol:g} %: within tolerance" if abs(pct) <= tol + 1e-9 else
                    (f"difference {abs(diff):.2f} cGy is no more than the export's 0.01 cGy rounding: counts as agreement"
                     if within else f"|{pct:+.3f} %| > {tol:g} %: outside tolerance"))
    # compare the plain-text reading with the main (pandas) calculation
    p["agrees_with_main"] = bool(
        main_row is not None
        and abs(float(main_row["old"]) - old_v) < 1e-9 and abs(float(main_row["new"]) - new_v) < 1e-9
        and abs(float(main_row["diff_cgy"]) - diff) < 1e-6
        and (math.isnan(pct) or abs(float(main_row["pct"]) - pct) < 1e-6)
        and bool(main_row["within"]) == within)
    return p


def build_trace(old_export, new_export, m, settings):
    """Everything needed to trace one dose comparison back to the files."""
    files = {"old": file_record(old_export), "new": file_record(new_export)}
    picks = choose_points(m, old_export.max_dose_cgy, settings.get("hand_check_points", 6), settings)
    keys = [k for k, _ in picks]
    old_hits = find_lines(old_export.csv_path, keys)
    new_hits = find_lines(new_export.csv_path, keys)
    indexed = m.set_index(["kx", "ky", "kz"])
    points = []
    for key, why in picks:
        row = indexed.loc[key] if key in indexed.index else None
        points.append(worked_point(key, why, old_hits.get(key), new_hits.get(key), row, settings,
                                   old_export.max_dose_cgy))
    return {
        "app_version": APP_VERSION,
        "files": files,
        "points": points,
        "independent_check": {"points": len(points), "agree": sum(1 for p in points if p.get("agrees_with_main"))},
        "old_user_origin": (old_export.plan_export.common_json.get("image") or {}).get("userOrigin_DICOM_mm"),
        "new_user_origin": (new_export.plan_export.common_json.get("image") or {}).get("userOrigin_DICOM_mm"),
    }
