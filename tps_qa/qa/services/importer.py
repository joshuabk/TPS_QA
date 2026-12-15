"""Read a folder of exports written by Constraint_Export_Prostate_HN.cs (schema tps-qa-export/1).

Rules followed (project brief):
  - an export is identified only from its JSON file; file names are never parsed
  - the data files are found through the JSON 'files' member, in the same folder
  - text files are UTF-8 with a byte-order mark (read with utf-8-sig)
"""
import csv
import hashlib
import io
import os
import re
from datetime import datetime

from django.db import transaction
from django.utils import timezone

from ..models import ConstraintRow, Export, ImportRun, PlanExport

SCHEMA = "tps-qa-export/1"
COMMON_KEYS = [
    "schema", "exportType", "exported", "exportedBy", "script", "eclipseVersion", "esapiVersion", "patient",
    "group", "plan", "planType", "planUid", "calculated", "calculatedSource", "calcOrder", "calcOrderOf",
    "calcOrderMeaning", "counterpart", "approvalStatus", "site", "rxDose_cGy", "fractions", "structureSet",
    "image", "calculation", "assignedHU", "totalMU", "fields", "calculationLogs", "deliveryFingerprint",
]
CONSTRAINT_COLUMNS = (
    "ReportId,Generated,PatientName,PatientId,Group,Plan,PlanType,ApprovalStatus,Site,ConstraintSet,"
    "RxDose_cGy,Fractions,ProtocolStructure,MatchedStructure,StructureVolume_cc,Metric,DoseLevel_cGy,"
    "Comparison,Limit,PlanValue,Unit,Result,Note,PlanUID,StructureSetId,StructureSetUID,ImageId,ImageSeriesUID,"
    "FrameOfReferenceUID,CalculationModel,TotalMU,EclipseVersion,DoseCalculated,DoseCalculatedSource,CalcOrder,"
    "ComparedWithPlan").split(",")


def read_text(path):
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        return f.read()


def load_json(path):
    import json
    with open(path, "rb") as f:
        raw = f.read()
    return json.loads(raw.decode("utf-8-sig")), hashlib.sha256(raw).hexdigest()


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def parse_time(s):
    """'yyyy-MM-ddTHH:mm:ss' local clock time (no zone) -> datetime, or None."""
    if not s:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def num(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def s(v):
    return "" if v is None else str(v)


_SERVICE_RE = re.compile(r"Service:\s*([A-Za-z0-9_]+)\.([A-Za-z0-9_]+)\.(?:[A-Za-z]+\.)*?(\d+\.\d+\.\d+\.\d+)")
_CLIENT_TIME_RE = re.compile(r"Client time\s+(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})")


def parse_calculation_logs(logs):
    """Algorithm builds named in the logs, and the latest dose-calculation time.

    Log lines look like:
        Information: Service: AAA.FieldVolumeDose.16.1.0.37.<hash>
        Information: Client time 2025-11-18T10:54:36-05:00 (ISO8601)
    The time is read as written (local clock of the client), ignoring the offset, to
    match the other times in the export.
    """
    builds = set()
    latest = None
    for log in logs or []:
        category = (log.get("category") or "")
        lines = log.get("lines") or []
        for line in lines:
            m = _SERVICE_RE.search(line or "")
            if m:
                builds.add(f"{m.group(1)}.{m.group(2)} {m.group(3)}")
            if category.lower() == "dose":
                t = _CLIENT_TIME_RE.search(line or "")
                if t:
                    when = t.group(1)
                    if latest is None or when > latest:
                        latest = when
    return sorted(builds), latest


def _plan_export_for(j, folder=""):
    patient = j.get("patient") or {}
    ss = j.get("structureSet") or {}
    image = j.get("image") or {}
    calc = j.get("calculation") or {}
    cp = j.get("counterpart") or {}
    builds, log_time = parse_calculation_logs(j.get("calculationLogs"))

    key = dict(folder=folder, patient_id=s(patient.get("id")), group=s(j.get("group")), plan=s(j.get("plan")),
               plan_uid=s(j.get("planUid")), exported=parse_time(j.get("exported")))
    values = dict(
        patient_name=s(patient.get("name")),
        exported_by=s(j.get("exportedBy")), script=s(j.get("script")),
        eclipse_version=s(j.get("eclipseVersion")), esapi_version=s(j.get("esapiVersion")),
        site=s(j.get("site")), approval_status=s(j.get("approvalStatus")),
        rx_dose_cgy=num(j.get("rxDose_cGy")), fractions=num(j.get("fractions")),
        calculated=parse_time(j.get("calculated")), calculated_source=s(j.get("calculatedSource")),
        log_calculated=parse_time(log_time), algorithm_builds=builds,
        calc_order=j.get("calcOrder"), calc_order_of=j.get("calcOrderOf"),
        counterpart_plan=s(cp.get("plan")), counterpart_uid=s(cp.get("planUid")),
        structure_set_id=s(ss.get("id")), structure_set_uid=s(ss.get("uid")),
        image_id=s(image.get("id")), image_series_uid=s(image.get("seriesUid")),
        frame_of_reference_uid=s(image.get("frameOfReferenceUid")), imaging_device=s(image.get("imagingDeviceId")),
        photon_model=s(calc.get("photonModel")), electron_model=s(calc.get("electronModel")),
        plan_normalization=num(calc.get("planNormalization_percent")), total_mu=num(j.get("totalMU")),
        common_json={k: j.get(k) for k in COMMON_KEYS if k in j},
    )
    pe, created = PlanExport.objects.get_or_create(**key, defaults=values)
    return pe


def _read_constraint_rows(export, csv_path):
    text = read_text(csv_path)
    reader = csv.DictReader(io.StringIO(text))
    missing = [c for c in CONSTRAINT_COLUMNS if c not in (reader.fieldnames or [])]
    if missing:
        raise ValueError("constraint CSV is missing columns: " + ", ".join(missing))
    rows = []
    for i, r in enumerate(reader):
        rows.append(ConstraintRow(
            export=export, row_number=i + 1, constraint_set=r["ConstraintSet"],
            protocol_structure=r["ProtocolStructure"], matched_structure=r["MatchedStructure"],
            structure_volume_cc=num(r["StructureVolume_cc"]), metric=r["Metric"],
            dose_level_cgy=num(r["DoseLevel_cGy"]), comparison=r["Comparison"], limit=num(r["Limit"]),
            plan_value=num(r["PlanValue"]), unit=r["Unit"], result=r["Result"], note=r["Note"]))
    ConstraintRow.objects.bulk_create(rows)
    return len(rows)


def _check_grid_header(csv_path, expected_columns):
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        header = f.readline().strip().split(",")
    if expected_columns and header != list(expected_columns):
        raise ValueError(f"CSV columns {header} differ from the JSON 'columns' list")


def import_one(path, run, folder):
    """Import one JSON file. Returns 'imported' or 'known'; raises ValueError with a plain message on problems."""
    try:
        j, sha = load_json(path)
    except Exception as e:  # noqa: BLE001 - any decode problem is reported, not raised
        raise ValueError(f"cannot read JSON ({e})")
    if not isinstance(j, dict) or j.get("schema") != SCHEMA:
        raise ValueError(f"not a TPS QA export (schema is {j.get('schema') if isinstance(j, dict) else '?'!r})")

    existing = Export.objects.filter(json_path=os.path.abspath(path)).first()
    if existing and existing.json_sha256 == sha:
        return "known"

    export_type = j.get("exportType")
    if export_type not in (Export.DOSE, Export.CT, Export.CONSTRAINT):
        raise ValueError(f"unknown exportType {export_type!r}")
    files = j.get("files") or {}
    csv_name = files.get("csv")
    if not csv_name:
        raise ValueError("the JSON names no CSV file")
    csv_path = os.path.join(folder, os.path.basename(csv_name))
    if not os.path.isfile(csv_path):
        raise ValueError(f"its CSV file is missing ({os.path.basename(csv_name)})")
    html_path = ""
    if files.get("html"):
        hp = os.path.join(folder, os.path.basename(files["html"]))
        html_path = hp if os.path.isfile(hp) else ""

    with transaction.atomic():
        if existing:     # the JSON changed since the last import: replace it
            existing.delete()
        pe = _plan_export_for(j, os.path.dirname(os.path.abspath(path)))
        grid = j.get("grid") or {}
        cset = j.get("constraintSet") or {}
        fsc = grid.get("fieldSumCheck") or {}
        export = Export.objects.create(
            plan_export=pe, import_run=run, export_type=export_type, json_path=os.path.abspath(path),
            json_sha256=sha, csv_path=os.path.abspath(csv_path), csv_sha256=_sha256_file(csv_path),
            csv_bytes=os.path.getsize(csv_path), html_path=os.path.abspath(html_path) if html_path else "",
            spacing_mm=num(grid.get("spacing_mm")), body_structure=s(grid.get("bodyStructure")),
            points=grid.get("points"), points_in_body=grid.get("pointsInBody"),
            threshold_percent=num(grid.get("doseThreshold_percentOfMax")),
            threshold_cgy=num(grid.get("doseThreshold_cGy")), max_dose_cgy=num(grid.get("maxPointDose_cGy")),
            field_sum_diff_percent=num(fsc.get("maxAbsDifference_percentOfMax")),
            constraint_set_name=s(cset.get("name")),
            specific_json={"grid": grid} if grid else ({"constraintSet": cset} if cset else {}),
        )
        if export_type == Export.CONSTRAINT:
            _read_constraint_rows(export, csv_path)
        else:
            _check_grid_header(csv_path, grid.get("columns"))
    return "imported"


def import_folder(folder, run=None, progress=None):
    """Import every JSON in 'folder' (not its sub-folders). Returns the ImportRun.

    'progress', when given, is called as progress(done, total, note) after each file.
    """
    folder = os.path.abspath(folder)
    run = run or ImportRun.objects.create(folder=folder)
    problems = []
    if not os.path.isdir(folder):
        run.problems = [{"file": folder, "problem": "folder not found or not readable"}]
        run.finished = timezone.now()
        run.save()
        return run
    names = sorted(n for n in os.listdir(folder) if n.lower().endswith(".json"))
    run.json_found = len(names)
    for number, name in enumerate(names, start=1):
        if progress:
            progress(number - 1, len(names), name)
        path = os.path.join(folder, name)
        try:
            result = import_one(path, run, folder)
            if result == "imported":
                run.imported += 1
            else:
                run.already_known += 1
        except ValueError as e:
            problems.append({"file": name, "problem": str(e)})
        except Exception as e:  # noqa: BLE001 - keep importing the rest
            problems.append({"file": name, "problem": f"unexpected error: {e}"})
    # CSV files that no JSON names
    named = set(os.path.basename(p) for p in Export.objects.filter(csv_path__startswith=folder)
                .values_list("csv_path", flat=True))
    for n in sorted(os.listdir(folder)):
        if n.lower().endswith(".csv") and n not in named:
            problems.append({"file": n, "problem": "CSV without a JSON file naming it (not imported)"})
    run.problems = problems
    run.finished = timezone.now()
    run.save()
    return run
