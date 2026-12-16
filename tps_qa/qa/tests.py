import os
import shutil
import tempfile

import numpy as np
import pandas as pd
from django.test import Client, TestCase, override_settings

from .models import AuditEntry, Export, Pair, PlanExport, QASettings
from .services import compare, pairing
from .services.importer import import_folder, parse_calculation_logs
from .services.synthetic import generate


class SyntheticExportTests(TestCase):
    """End-to-end run on synthetic exports (no patient data)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.folder = tempfile.mkdtemp(prefix="tpsqa_test_")
        generate(cls.folder, spacing=20.0)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.folder, ignore_errors=True)
        super().tearDownClass()

    def import_and_compare(self):
        run = import_folder(self.folder)
        compare.run_pairs(pairing.create_automatic_pairs())
        return run

    def pair(self, group):
        return Pair.objects.get(new__group=group)

    def test_import_counts_and_files(self):
        run = self.import_and_compare()
        self.assertEqual(run.json_found, 14)
        self.assertEqual(run.imported, 14)
        self.assertEqual(run.problems, [])
        self.assertEqual(PlanExport.objects.count(), 10)
        # all files of one plan in one run belong to one plan export
        pe = PlanExport.objects.get(group="TPS_Syn3", exported__year=2026, exported__month=1)
        self.assertEqual(sorted(pe.exports.values_list("export_type", flat=True)),
                         ["constraint_set", "ct_grid", "dose_grid"])
        self.assertEqual(pe.constraint_export.constraint_rows.count(), 7)

    def test_reimport_is_skipped(self):
        self.import_and_compare()
        run = self.import_and_compare()
        self.assertEqual(run.imported, 0)
        self.assertEqual(run.already_known, 14)
        self.assertEqual(Pair.objects.count(), 5)

    def test_pairing_methods(self):
        self.import_and_compare()
        self.assertEqual(self.pair("TPS_Syn5").how_paired, Pair.HOW_SAME_TEST)
        self.assertEqual(self.pair("TPS_Syn5").old.plan, "Box2F_old")
        for g in ("TPS_Syn1", "TPS_Syn2", "TPS_Syn3", "TPS_Syn4"):
            self.assertEqual(self.pair(g).how_paired, Pair.HOW_ACROSS)

    def test_course_with_several_tests_pairs_like_with_like(self):
        """A course holding two different tests, two calculations each: never pair across tests."""
        from .services.synthetic import Plan, export_plan
        folder = tempfile.mkdtemp(prefix="tpsqa_multi_")
        try:
            other = "Other (not prostate / head & neck)"
            a = [("F1_LAT", "6X", "x+", 120.0), ("F2_LAT", "6X", "x-", 120.0)]
            b = [("E1", "6E", "y+", 100.0), ("E2", "9E", "y-", 100.0)]
            plans = [
                Plan("TPS_Multi", "Photon_25", "1.9.1", other, a, log_time="2025-01-01T10:00:00", saved="2026-10-01T10:00:00"),
                Plan("TPS_Multi", "Photon_26", "1.9.2", other, a, log_time="2026-01-01T10:00:00", saved="2026-10-01T10:00:01",
                     calc_order=2, calc_order_of=2),
                Plan("TPS_Multi", "Electron_25", "1.9.3", other, b, log_time="2025-01-01T11:00:00", saved="2026-10-01T09:00:00"),
                Plan("TPS_Multi", "Electron_26", "1.9.4", other, b, log_time="2026-01-01T11:00:00", saved="2026-10-01T10:00:02",
                     calc_order=1, calc_order_of=2),
            ]
            plans[1].counterpart, plans[3].counterpart = plans[3], plans[1]     # what the script would say
            for p in plans:
                export_plan(folder, p, "2026-11-01T08:00:00", "16.1 (SYNTHETIC)", spacing=20.0)
            import_folder(folder)
            pairing.create_automatic_pairs()
            got = sorted((p.old.plan, p.new.plan) for p in Pair.objects.filter(new__group="TPS_Multi"))
            self.assertEqual(got, [("Electron_25", "Electron_26"), ("Photon_25", "Photon_26")])
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_same_calculation_exported_twice_is_not_a_pair(self):
        from .services.synthetic import Plan, export_plan
        folder = tempfile.mkdtemp(prefix="tpsqa_twice_")
        try:
            f = [("F1_LAT", "6X", "x+", 120.0), ("F2_LAT", "6X", "x-", 120.0)]
            other = "Other (not prostate / head & neck)"
            a = Plan("TPS_Twice", "Box_25", "1.8.1", other, f, log_time="2025-01-01T10:00:00")
            b = Plan("TPS_Twice", "Box_26", "1.8.2", other, f, log_time="2026-01-01T10:00:00")
            for when, spacing in (("2026-11-01T08:00:00", 20.0), ("2026-11-02T08:00:00", 10.0)):
                export_plan(folder, a, when, "16.1 (SYNTHETIC)", spacing=spacing)
                export_plan(folder, b, when, "16.1 (SYNTHETIC)", spacing=spacing)
            import_folder(folder)
            pairing.create_automatic_pairs()
            pairs = Pair.objects.filter(new__group="TPS_Twice")
            self.assertEqual([(p.old.plan, p.new.plan, p.how_paired) for p in pairs],
                             [("Box_25", "Box_26", Pair.HOW_SAME_TEST)])
            self.assertEqual(pairs[0].new.dose_export.spacing_mm, 10.0)      # the newest export run is kept
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_statuses(self):
        self.import_and_compare()
        self.assertEqual(self.pair("TPS_Syn1").status, Pair.PASS)
        p2 = self.pair("TPS_Syn2")
        self.assertEqual(p2.status, Pair.FAIL)
        self.assertEqual(p2.points_outside_tolerance, 1)
        self.assertAlmostEqual(p2.max_abs_diff_percent, 3.0, delta=0.05)
        worst = p2.dose_result["outside_points"][0]
        self.assertEqual((worst["x"], worst["y"], worst["z"]), (0.0, 0.0, 0.0))
        self.assertGreater(worst["diff_cgy"], 0)
        p3 = self.pair("TPS_Syn3")
        # constraint values moved by about 0.3 %: inside the 1 % tolerance, so review, not fail
        self.assertEqual(p3.status, Pair.REVIEW)
        self.assertEqual(p3.points_outside_tolerance, 0)
        self.assertEqual(p3.constraint_status, Pair.REVIEW)
        self.assertEqual(p3.constraint_summary["values_changed"], 5)
        self.assertEqual(p3.constraint_summary["values_outside"], 0)
        self.assertAlmostEqual(p3.constraint_summary["largest_change_percent"], 0.32, delta=0.01)
        # the same data judged with a 0.1 % tolerance fails on the constraint values
        from .services import compare
        s = QASettings.get()
        s.dose_tolerance_percent = 0.1
        s.save()
        compare.run_pair(p3, s)
        p3.refresh_from_db()
        self.assertEqual(p3.constraint_status, Pair.FAIL)
        self.assertEqual(p3.constraint_summary["values_outside"], 5)
        self.assertEqual(p3.status, Pair.FAIL)
        s.dose_tolerance_percent = 1.0
        s.save()
        self.assertEqual(p3.ct_result, {})          # the CT section is switched off
        p4 = self.pair("TPS_Syn4")
        self.assertEqual(p4.status, Pair.NOT_COMPARABLE)
        self.assertTrue(any("image" in r for r in p4.not_comparable_reasons))
        p5 = self.pair("TPS_Syn5")
        self.assertEqual(p5.status, Pair.FAIL)                 # MUs are locked: a change is a failure
        self.assertTrue(any(r.startswith("MU not unchanged") for r in p5.dose_reasons))
        self.assertAlmostEqual(p5.mu_change, 0.4, places=3)

    def test_fraction_pass_rule(self):
        s = QASettings.get()
        s.pass_rule = QASettings.RULE_FRACTION
        s.pass_fraction_percent = 99.0
        s.save()
        self.import_and_compare()
        self.assertNotEqual(self.pair("TPS_Syn2").dose_result["passes"], False)

    def test_missing_csv_is_reported(self):
        folder = tempfile.mkdtemp(prefix="tpsqa_missing_")
        try:
            for n in os.listdir(self.folder):
                if "TPS_Syn1" in n and "20260110" in n:
                    shutil.copy(os.path.join(self.folder, n), folder)
            csv = [n for n in os.listdir(folder) if n.endswith(".csv")][0]
            os.remove(os.path.join(folder, csv))
            run = import_folder(folder)
            self.assertEqual(run.imported, 0)
            self.assertIn("CSV file is missing", run.problems[0]["problem"])
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_pages_render(self):
        self.import_and_compare()
        c = Client()
        for url in ["/", "/import/", "/exports/", "/pair/new/", "/settings/", "/report/", "/summary.csv"]:
            self.assertEqual(c.get(url).status_code, 200, url)
        for p in Pair.objects.all():
            r = c.get(f"/pair/{p.pk}/")
            self.assertEqual(r.status_code, 200)
            if p.comparable:
                self.assertContains(r, "cGy")

    def test_import_page_folder_window(self):
        from unittest import mock
        c = Client()
        self.assertContains(c.get("/import/"), "Choose folder and import")
        with mock.patch("qa.services.folders.choose_folder", return_value=self.folder):
            r = c.post("/import/", {"action": "choose"})
        self.assertContains(r, "14 imported")
        self.assertEqual(Pair.objects.count(), 5)
        self.assertEqual(QASettings.get().default_export_folder, os.path.normpath(self.folder))
        with mock.patch("qa.services.folders.choose_folder", return_value=""):       # cancelled
            self.assertEqual(c.post("/import/", {"action": "choose"}).status_code, 200)
        from qa.services.folders import PickerUnavailable
        with mock.patch("qa.services.folders.choose_folder", side_effect=PickerUnavailable("no display")):
            self.assertContains(c.post("/import/", {"action": "choose"}), "Paste the folder path")
        self.assertContains(c.post("/import/", {"folder": self.folder}), "14 already known")

    def test_traceability(self):
        self.import_and_compare()
        p = self.pair("TPS_Syn2")
        t = p.trace
        od = p.old.dose_export
        self.assertEqual(t["files"]["old"]["sha256"], od.csv_sha256)
        self.assertTrue(t["files"]["old"]["unchanged_since_import"])
        self.assertEqual(len(t["points"]), 6)
        self.assertEqual(t["independent_check"], {"points": 6, "agree": 6})
        # every hand-check point really is on the stated line of the stated file
        lines = open(od.csv_path, encoding="utf-8-sig", newline="").read().split("\r\n")
        for pt in t["points"]:
            self.assertEqual(lines[pt["old_line"] - 1], pt["old_text"])
            self.assertAlmostEqual(float(pt["old_text"].split(",")[3]), pt["old"])
        worst = [pt for pt in t["points"] if pt["why"] == "largest difference"][0]
        self.assertFalse(worst["within"])
        c = Client()
        self.assertContains(c.get(f"/pair/{p.pk}/check/"), "Hand-check sheet")
        r = c.get(f"/pair/{p.pk}/points.csv")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content.decode("utf-8-sig").count("\r\n") - 4, p.dose_result["points"])
        c.post(f"/pair/{p.pk}/check/", {"checked_by": "Tester", "old_0": "330.3"})
        self.assertEqual(p.hand_checks.count(), 1)
        from .models import AuditEntry
        self.assertTrue(AuditEntry.objects.filter(action="hand_check").exists())

    def test_changed_file_is_flagged(self):
        folder = tempfile.mkdtemp(prefix="tpsqa_changed_")
        try:
            for n in os.listdir(self.folder):
                if "TPS_Syn1" in n:
                    shutil.copy(os.path.join(self.folder, n), folder)
            import_folder(folder)
            compare.run_pairs(pairing.create_automatic_pairs())
            pair = Pair.objects.get(new__group="TPS_Syn1")
            self.assertEqual(pair.status, Pair.PASS)
            with open(pair.new.dose_export.csv_path, "ab") as f:
                f.write(b"\r\n")
            compare.run_pair(pair)
            self.assertEqual(pair.status, Pair.REVIEW)
            self.assertTrue(any("changed on disk" in r for r in pair.status_reasons))
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_manual_pair(self):
        self.import_and_compare()
        old = PlanExport.objects.get(group="TPS_Syn1", exported__month=1)
        new = PlanExport.objects.get(group="TPS_Syn4", exported__month=1)
        r = Client().post("/pair/new/", {"old": old.pk, "new": new.pk, "note": "test"})
        self.assertEqual(r.status_code, 302)
        p = Pair.objects.get(old=old, new=new)
        self.assertEqual(p.how_paired, Pair.HOW_MANUAL)


class DifferenceRuleTests(TestCase):
    """The point-by-point rules, on hand-made numbers."""

    def frame(self, old, new):
        return pd.DataFrame({"old": old, "new": new, "x_mm": 0.0, "y_mm": 0.0, "z_mm": 0.0})

    def test_local_and_global(self):
        m = self.frame([100.0, 10.0], [101.0, 10.5])
        loc = compare.point_differences(m, 1.0, 1.0, 200.0, 1.0, QASettings.MODE_LOCAL)
        self.assertEqual(list(np.round(loc["pct"], 3)), [1.0, 5.0])
        self.assertEqual(list(loc["within"]), [True, False])
        glo = compare.point_differences(m, 1.0, 1.0, 200.0, 1.0, QASettings.MODE_GLOBAL)
        self.assertEqual(list(np.round(glo["pct"], 3)), [0.5, 0.25])
        self.assertTrue(glo["within"].all())

    def test_one_sided_points_use_the_other_threshold(self):
        # new point present only in new file; old threshold 5 cGy
        m = self.frame([np.nan, np.nan, 20.0], [5.04, 6.0, np.nan])
        r = compare.point_differences(m, 5.0, 5.0, 100.0, 1.0, QASettings.MODE_LOCAL)
        self.assertEqual(list(r["side"]), ["new only", "new only", "old only"])
        self.assertEqual(list(r["within"]), [True, False, False])

    def test_export_rounding_counts_as_agreement(self):
        m = self.frame([0.50], [0.51])       # 2 % of local dose, but only the 0.01 cGy rounding step
        r = compare.point_differences(m, 0.1, 0.1, 100.0, 1.0, QASettings.MODE_LOCAL)
        self.assertTrue(r["within"].all())


class LogParsingTests(TestCase):
    def test_builds_and_time(self):
        logs = [{"field": "F1", "category": "Dose", "lines": [
            "Information: Service: AAA.FieldVolumeDose.16.1.0.37.9bbf46f05624a18daca6524cdd68913be462b9f6x64",
            "Information: Client time 2025-11-18T10:54:36-05:00 (ISO8601)"]},
            {"field": "F1", "category": "Optimization", "lines": [
                "Information: Service: Photon_Optimizer.VMATOptimize.16.1.0.37.9bbf4",
                "Information: Client time 2026-01-01T10:00:00-05:00 (ISO8601)"]}]
        builds, t = parse_calculation_logs(logs)
        self.assertIn("AAA.FieldVolumeDose 16.1.0.37", builds)
        self.assertIn("Photon_Optimizer.VMATOptimize 16.1.0.37", builds)
        self.assertEqual(t, "2025-11-18T10:54:36")     # dose logs only


class SeparateSectionsTest(TestCase):
    """Dose grids and constraint sets are judged and shown separately."""

    def test_constraint_pages_and_separate_status(self):
        import tempfile
        from django.core.management import call_command
        from django.urls import reverse
        from .models import Pair, PlanExport
        with tempfile.TemporaryDirectory() as d:
            call_command("make_synthetic", d, verbosity=0)
            call_command("import_exports", d, verbosity=0)
            pairs = [p for p in Pair.objects.all() if p.constraint_summary]
            self.assertTrue(pairs)
            for p in pairs:
                self.assertIn(p.constraint_status, ("pass", "review", "fail"))
                self.assertTrue(p.dose_status)
                self.assertFalse(any("constraint" in r.lower() for r in p.dose_reasons))
                r = self.client.get(reverse("qa:constraint_pair", args=[p.pk]))
                self.assertEqual(r.status_code, 200)
                self.assertEqual(len(r.context["rows"]), p.constraint_summary["rows"])
            for url in (reverse("qa:constraints"), reverse("qa:constraints") + "?all=1", reverse("qa:overview"),
                        reverse("qa:report"), reverse("qa:pair", args=[pairs[0].pk])):
                self.assertEqual(self.client.get(url).status_code, 200, url)
            pe = next(pe for pe in PlanExport.objects.all() if pe.constraint_export)
            r = self.client.get(reverse("qa:constraint_plan", args=[pe.pk]))
            self.assertEqual(r.status_code, 200)
            self.assertEqual(len(r.context["rows"]), pe.constraint_export.constraint_rows.count())


@override_settings(CT_SECTION=True)
class CtSectionTest(TestCase):
    def test_ct_pages(self):
        import tempfile
        from django.core.management import call_command
        from django.urls import reverse
        from .models import Pair, PlanExport
        with tempfile.TemporaryDirectory() as d:
            call_command("make_synthetic", d, verbosity=0)
            call_command("import_exports", d, verbosity=0)
            pairs = [p for p in Pair.objects.all() if p.ct_result]
            self.assertTrue(pairs)
            for p in pairs:
                self.assertIn(p.ct_status, ("pass", "review", "fail", "not_comparable"))
                self.assertFalse(any("CT numbers differ" in r for r in p.dose_reasons))
                self.assertEqual(self.client.get(reverse("qa:ct_pair", args=[p.pk])).status_code, 200)
                if p.ct_status == "pass":
                    self.assertTrue(p.ct_result["sample_points"])
                    self.assertEqual(p.ct_result["points_differ"], 0)
            for url in (reverse("qa:ct"), reverse("qa:report"), reverse("qa:pair", args=[pairs[0].pk])):
                self.assertEqual(self.client.get(url).status_code, 200, url)
            pe = next(pe for pe in PlanExport.objects.all() if pe.ct_export)
            r = self.client.get(reverse("qa:ct_plan", args=[pe.pk]))
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.context["preview"])


class ProgressAndMppgTest(TestCase):
    def test_progress_upgrade_labels_and_mppg_report(self):
        import tempfile
        from datetime import datetime
        from django.core.management import call_command
        from django.urls import reverse
        from . import views
        from .models import ImportRun, Pair, QASettings
        with tempfile.TemporaryDirectory() as d:
            call_command("make_synthetic", d, verbosity=0)
            r = self.client.post(reverse("qa:import"), {"folder": d})
            self.assertContains(r, "14 imported")
            run = ImportRun.objects.first()
            self.assertEqual(run.stage, "done")
            st = self.client.get(reverse("qa:import_status", args=[run.pk])).json()
            self.assertFalse(st["running"])
            # a running import shows the progress panel
            run2 = ImportRun.objects.create(folder=d, stage="comparing", progress_done=2, progress_total=5)
            views._ACTIVE_IMPORTS.add(run2.pk)
            views.SYNC_IMPORT = False
            try:
                r = self.client.get(reverse("qa:import"))
                self.assertContains(r, 'id="progress"')
                self.assertEqual(self.client.get(reverse("qa:import_status", args=[run2.pk])).json()["percent"], 40)
                views._ACTIVE_IMPORTS.discard(run2.pk)
                # the same run, once the app that started it is gone, is reported as interrupted
                self.assertIsNone(views._active_import())
            finally:
                views._ACTIVE_IMPORTS.discard(run2.pk)
                views.SYNC_IMPORT = True
            run2.refresh_from_db()
            self.assertEqual(run2.stage, "failed")

            s = QASettings.get()
            s.upgrade_date = datetime(2026, 2, 1, 12, 0)
            s.save()
            p = next(p for p in Pair.objects.select_related("old", "new") if p.old.calc_time and p.new.calc_time
                     and p.old.calc_time < s.upgrade_date < p.new.calc_time)
            self.assertEqual((p.old.upgrade_side, p.new.upgrade_side, p.upgrade_check), ("before", "after", "ok"))
            r = self.client.get(reverse("qa:overview"))
            self.assertContains(r, "before upgrade")
            self.assertContains(r, "after upgrade")
            r = self.client.get(reverse("qa:mppg"))
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, "section 9")
            self.assertTrue(r.context["group_rows"])
            self.assertNotContains(r, "Coverage by beam energy")
            self.assertEqual(sum(r.context["n"].values()), len(r.context["pairs"]))
            self.assertEqual(self.client.get(reverse("qa:exports")).status_code, 200)
            self.assertEqual(self.client.get(reverse("qa:settings")).status_code, 200)
            r = self.client.post(reverse("qa:settings"), {**{k: v for k, v in s.as_dict().items()},
                                 "upgrade_date": "2026-02-01T12:00", "checksum_note": "Verified by vendor", "default_export_folder": ""})
            self.assertEqual(r.status_code, 302)
            self.assertContains(self.client.get(reverse("qa:mppg")), "Verified by vendor")


class SeparateImportsTest(TestCase):
    """Each export folder is its own analysis and can be deleted on its own."""

    def test_two_folders_stay_apart_and_delete(self):
        import tempfile
        from django.core.management import call_command
        from django.urls import reverse
        from . import views
        from .models import Export, ImportRun, Pair, PlanExport, QASettings
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            call_command("make_synthetic", a, verbosity=0)
            call_command("make_synthetic", b, verbosity=0)       # the same plans again, in a second folder
            self.assertContains(self.client.post(reverse("qa:import"), {"folder": a}), "14 imported")
            self.assertContains(self.client.post(reverse("qa:import"), {"folder": b}), "14 imported")
            fa, fb = os.path.abspath(a), os.path.abspath(b)
            self.assertEqual(PlanExport.objects.filter(folder=fa).count(), PlanExport.objects.filter(folder=fb).count())
            self.assertEqual(Pair.objects.count(), 10)
            self.assertFalse([p for p in Pair.objects.select_related("old", "new") if p.old.folder != p.new.folder])
            self.assertEqual(len(views.analyses()), 2)
            self.assertEqual(views.current_folder(), fb)                      # the newest import is shown
            r = self.client.get(reverse("qa:overview"))
            self.assertEqual(sum(len(v) for v in r.context["groups"].values()), 5)
            self.assertContains(r, "Showing import")
            # switch to the first import
            self.client.post(reverse("qa:select_analysis"), {"folder": fa, "next": "/"})
            self.assertEqual(views.current_folder(), fa)
            r = self.client.get(reverse("qa:overview"))
            self.assertTrue(all(p.new.folder == fa for v in r.context["groups"].values() for p in v))
            for name in ("qa:constraints", "qa:exports", "qa:mppg", "qa:report", "qa:manual_pair", "qa:import"):
                self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
            # delete it: confirmation page first, then the delete itself
            r = self.client.get(reverse("qa:delete_analysis"), {"folder": fa})
            self.assertContains(r, "Yes, delete this import")
            self.assertEqual(PlanExport.objects.filter(folder=fa).count(), 10)
            self.client.post(reverse("qa:delete_analysis"), {"folder": fa, "confirm": "yes"})
            self.assertEqual(PlanExport.objects.filter(folder=fa).count(), 0)
            self.assertEqual(Export.objects.filter(json_path__startswith=fa).count(), 0)
            self.assertEqual(ImportRun.objects.filter(folder=fa).count(), 0)
            self.assertEqual(Pair.objects.count(), 5)
            self.assertEqual(PlanExport.objects.filter(folder=fb).count(), 10)
            self.assertTrue(os.path.exists(os.path.join(a, os.listdir(a)[0])))   # files on disk untouched
            self.assertEqual(views.current_folder(), fb)
            # and it can be imported again
            self.assertContains(self.client.post(reverse("qa:import"), {"folder": a}), "14 imported")
            self.assertEqual(Pair.objects.count(), 10)


class GroupReportTest(TestCase):
    def test_groups_page_lists_plans_and_fields(self):
        import tempfile
        from django.core.management import call_command
        from django.urls import reverse
        with tempfile.TemporaryDirectory() as d:
            call_command("make_synthetic", d, verbosity=0)
            self.client.post(reverse("qa:import"), {"folder": d})
            r = self.client.get(reverse("qa:groups"))
            self.assertEqual(r.status_code, 200)
            groups = {g["group"]: g for g in r.context["all_groups"]}
            self.assertEqual(len(groups), 5)
            self.assertEqual(groups["TPS_Syn1"]["status"], "pass")
            self.assertEqual(groups["TPS_Syn2"]["status"], "fail")
            self.assertGreater(groups["TPS_Syn2"]["fields_fail"], 0)
            g1 = groups["TPS_Syn1"]
            self.assertEqual(g1["fields"], g1["fields_pass"])
            self.assertGreater(g1["fields"], 0)
            self.assertContains(r, "F1_LAT")
            r = self.client.get(reverse("qa:groups"), {"group": "TPS_Syn2"})
            self.assertEqual(len(r.context["groups"]), 1)
            self.assertContains(self.client.get(reverse("qa:mppg")), "Results by machine group")


class GradientTest(TestCase):
    def test_high_gradient_analysis(self):
        import numpy as np
        import pandas as pd
        from .services import compare
        # a field edge: 100 cGy inside, falling linearly to 0 over 10 mm, on a 2 mm grid
        xs = np.arange(-40, 42, 2.0)
        pts = [(x, y, z) for x in xs for y in (0.0, 2.0, 4.0) for z in (0.0, 2.0, 4.0)]

        def dose(x, shift=0.0):
            return float(np.clip((20 - (x - shift)) / 10.0, 0, 1) * 100)

        def frame(shift):
            df = pd.DataFrame(pts, columns=["x_mm", "y_mm", "z_mm"])
            df["Dose_cGy"] = [dose(x, shift) for x, _, _ in pts]
            for c, k in (("x_mm", "kx"), ("y_mm", "ky"), ("z_mm", "kz")):
                df[k] = np.round(df[c] * 100).astype(np.int64)
            return df

        s = QASettings.get().as_dict()
        old, new = frame(0.0), frame(0.5)                     # the new calculation is shifted by 0.5 mm
        res, m = compare.compare_columns(old, new, "Dose_cGy", "Dose_cGy", 0.0, 0.0, 100.0, s, 2.0)
        g = res["gradient"]
        self.assertTrue(g["available"])
        self.assertGreater(g["points"], 0)
        self.assertAlmostEqual(g["max_gradient_percent_per_mm"], 10.0, delta=0.01)
        self.assertAlmostEqual(g["max_shift_mm"], 0.5, delta=0.26)     # edge points use one-sided gradients
        self.assertLessEqual(g["points_shift_over_1mm"], 0)
        self.assertTrue(g["worst_points"])
        # identical calculations: no shift at all
        res, _ = compare.compare_columns(old, old, "Dose_cGy", "Dose_cGy", 0.0, 0.0, 100.0, s, 2.0)
        self.assertEqual(res["gradient"]["max_shift_mm"], 0)


class ReportExhibitsTest(TestCase):
    def test_matrix_field_table_histogram_and_profiles(self):
        import tempfile
        import numpy as np
        from django.core.management import call_command
        from django.urls import reverse
        from . import views
        from .services import compare
        # fixed bins: edges on the tolerance, zero in the centre bin, a point on the edge counts as inside
        h = compare.fixed_histogram(np.array([0.0, 1.0, -1.0, 1.01, 5.0, np.inf, 0.19]), 1.0)
        self.assertEqual(len(h["counts"]), 15)
        self.assertEqual(h["counts"][7], 2)          # 0 and 0.19
        self.assertEqual(h["counts"][9], 1)          # +1.0 is the last bin inside the tolerance
        self.assertEqual(h["counts"][5], 1)          # -1.0 likewise
        self.assertEqual(h["counts"][10], 1)         # 1.01 is the first bin outside
        self.assertEqual(h["counts"][14], 2)         # 5 and infinity in the end bin
        sp = views._spread([1.0, 2.0, 3.0])
        self.assertAlmostEqual(sp["mean"], 2.0)
        self.assertAlmostEqual(sp["sd"], 1.0)
        self.assertAlmostEqual(sp["cl"], 2.0 + 1.96)
        self.assertIsNone(views._spread([1.0])["cl"])
        with tempfile.TemporaryDirectory() as d:
            call_command("make_synthetic", d, verbosity=0)
            self.client.post(reverse("qa:import"), {"folder": d})
            fail = Pair.objects.get(new__group="TPS_Syn2")
            ok = Pair.objects.get(new__group="TPS_Syn1")
            dr = fail.dose_result
            # reference and new dose at the worst point reproduce the reported difference
            self.assertAlmostEqual(dr["worst_new_cgy"] - dr["worst_old_cgy"], dr["max_signed_diff_cgy"], places=2)
            self.assertEqual(sum(dr["hist_fixed"]["counts"]), dr["points"])
            self.assertLessEqual(dr["percent_within"], dr["percent_within_2x"])
            self.assertIn("profiles", dr)                      # figures only for plans outside tolerance
            from .templatetags.qa_extras import worst_at
            self.assertEqual(worst_at(dr), f"{dr['worst_x']:g}, {dr['worst_y']:g}, {dr['worst_z']:g}")
            self.assertEqual(worst_at(ok.dose_result), "")     # nothing failed: no location shown
            self.assertTrue(any(f"at x {dr['worst_x']:g}," in r for r in fail.dose_reasons))
            self.assertContains(self.client.get(reverse("qa:overview")), f"at ({worst_at(dr)}) mm")
            self.assertNotIn("profiles", ok.dose_result)
            prof = dr["profiles"]["x"]
            self.assertIn(dr["planes_through"]["x"], prof["pos"])
            r = self.client.get(reverse("qa:groups"))
            m = r.context["matrix"]
            self.assertEqual(len(m["groups"]), 5)
            self.assertTrue(any(row["plan"] == fail.new.plan for row in m["rows"]))
            self.assertContains(r, "Confidence limit")
            r = self.client.get(reverse("qa:mppg"))
            self.assertContains(r, "Confidence limit")
            self.assertContains(r, "All fields summed (plan dose)")
            self.assertContains(r, "Appendix: figures for plans outside tolerance")
            self.assertEqual([p.pk for p in r.context["figures"]], [fail.pk])
            r = self.client.get(reverse("qa:pair", args=[fail.pk]))
            self.assertContains(r, "All fields summed (plan dose)")
            self.assertContains(r, "Reference and new dose overlaid")
            self.assertNotContains(self.client.get(reverse("qa:pair", args=[ok.pk])), "Reference and new dose overlaid")


class MachineGroupLabelTest(TestCase):
    def test_machine_names_and_typed_linac_type(self):
        import tempfile
        from django.core.management import call_command
        from django.urls import reverse
        with tempfile.TemporaryDirectory() as d:
            call_command("make_synthetic", d, verbosity=0)
            self.client.post(reverse("qa:import"), {"folder": d})
            r = self.client.get(reverse("qa:groups"))
            g = {x["group"]: x for x in r.context["all_groups"]}
            self.assertEqual(g["TPS_Syn1"]["machines"], ["SYN_LINAC_1"])
            self.assertEqual(g["TPS_Syn1"]["linac_type"], "")
            from .models import linac_type_from_name as t
            self.assertEqual([t(n) for n in ("NSCTrueBeam2758", "CON_TB6488", "SNL_TB1123", "CANiX", "COV23iX", "DECiX-S",
                                             "LAW23EX1", "DEC21EX1", "Elekta80", "ElektaAgility", "SYN_LINAC_1")],
                             ["Varian TrueBeam"] * 3 + ["Varian iX"] * 3 + ["Varian EX"] * 2 + ["Elekta"] * 2 + [""])
            self.client.post(reverse("qa:group_labels"), {"linac_TPS_Syn1": "TrueBeam", "linac_TPS_Syn2": ""})
            r = self.client.get(reverse("qa:groups"))
            g = {x["group"]: x for x in r.context["all_groups"]}
            self.assertEqual(g["TPS_Syn1"]["linac_type"], "TrueBeam")
            self.assertContains(r, "TPS_Syn1: TrueBeam")
            self.assertContains(self.client.get(reverse("qa:mppg")), "TrueBeam")


class CtSectionOffTest(TestCase):
    def test_ct_section_is_gone(self):
        import tempfile
        from django.core.management import call_command
        from django.urls import reverse
        with tempfile.TemporaryDirectory() as d:
            call_command("make_synthetic", d, verbosity=0)
            self.client.post(reverse("qa:import"), {"folder": d})
            self.assertFalse([p for p in Pair.objects.all() if p.ct_result])
            self.assertEqual(self.client.get(reverse("qa:ct")).status_code, 404)
            p = Pair.objects.first()
            for url in (reverse("qa:overview"), reverse("qa:mppg"), reverse("qa:report"), reverse("qa:groups"),
                        reverse("qa:pair", args=[p.pk])):
                r = self.client.get(url)
                self.assertEqual(r.status_code, 200)
                self.assertNotContains(r, ">CT numbers<")
                self.assertNotContains(r, "CT numbers and density")


class GroupSheetsTest(TestCase):
    def test_one_report_per_group(self):
        import tempfile
        from django.core.management import call_command
        from django.urls import reverse
        with tempfile.TemporaryDirectory() as d:
            call_command("make_synthetic", d, verbosity=0)
            self.client.post(reverse("qa:import"), {"folder": d})
            r = self.client.get(reverse("qa:group_sheets"))
            self.assertEqual(r.status_code, 200)
            sheets = {s["g"]["group"]: s for s in r.context["sheets"]}
            self.assertEqual(len(sheets), 5)
            res = lambda grp: {t["name"]: t["result"] for t in sheets[grp]["tests"]}      # noqa: E731
            self.assertEqual(sheets["TPS_Syn1"]["status"], "pass")
            self.assertEqual(set(res("TPS_Syn1").values()) - {"na"}, {"pass"})
            self.assertEqual(res("TPS_Syn2")["Plan dose unchanged"], "fail")
            self.assertEqual(res("TPS_Syn2")["Dose of each field unchanged"], "fail")
            self.assertEqual(res("TPS_Syn2")["MU unchanged"], "pass")
            self.assertEqual(res("TPS_Syn5")["MU unchanged"], "fail")
            self.assertEqual(sheets["TPS_Syn5"]["status"], "fail")
            self.assertEqual(sheets["TPS_Syn4"]["status"], "review")       # could not be compared
            v = sheets["TPS_Syn2"]["verify"][0]["points"]
            self.assertEqual([p["why"] for p in v], ["largest difference", "highest dose"])
            self.assertContains(r, "Verify by hand in Eclipse")
            r = self.client.get(reverse("qa:group_sheets"), {"group": "TPS_Syn2"})
            self.assertEqual(len(r.context["sheets"]), 1)


class PairReviewTest(TestCase):
    def test_mark_as_reviewed(self):
        import tempfile
        from django.core.management import call_command
        from django.urls import reverse
        from .services import compare
        with tempfile.TemporaryDirectory() as d:
            call_command("make_synthetic", d, verbosity=0)
            self.client.post(reverse("qa:import"), {"folder": d})
            p = Pair.objects.get(new__group="TPS_Syn1")
            # make it a Review item, as an input difference would
            Pair.objects.filter(pk=p.pk).update(dose_status="review", dose_reasons=["1 plan input(s) differ: Normalization."])
            url = reverse("qa:pair_review", args=[p.pk])
            self.assertContains(self.client.get(reverse("qa:pair", args=[p.pk])), 'placeholder="Initials"')
            self.assertContains(self.client.get(reverse("qa:overview")), 'placeholder="Initials"')
            self.client.post(url, {"reviewed_by": ""})                                  # initials are required
            self.assertEqual(Pair.objects.get(pk=p.pk).dose_status_shown, "review")
            self.client.post(url, {"reviewed_by": "J. Physicist"})
            p = Pair.objects.get(pk=p.pk)
            self.assertEqual(p.dose_status_shown, "reviewed")
            self.assertEqual(p.dose_status, "review")                                   # the result itself is untouched
            self.assertIn("J. Physicist", p.dose_reasons_shown[-1])
            self.assertTrue(AuditEntry.objects.filter(action="reviewed").exists())
            for name in ("qa:overview", "qa:groups", "qa:group_sheets", "qa:mppg"):
                r = self.client.get(reverse(name))
                self.assertContains(r, "Reviewed")
                self.assertContains(r, "J. Physicist")
            groups = {g["group"]: g for g in self.client.get(reverse("qa:groups")).context["all_groups"]}
            self.assertEqual(groups["TPS_Syn1"]["status"], "pass")
            # a failing pair cannot be reviewed away
            f = Pair.objects.get(new__group="TPS_Syn2")
            self.client.post(reverse("qa:pair_review", args=[f.pk]), {"reviewed_by": "J", "comment": "c"})
            self.assertEqual(Pair.objects.get(pk=f.pk).dose_status_shown, "fail")
            # the review lapses when the reasons change, and can be withdrawn
            Pair.objects.filter(pk=p.pk).update(dose_reasons=["2 plan input(s) differ: Normalization, Image."])
            self.assertEqual(Pair.objects.get(pk=p.pk).dose_status_shown, "review")
            Pair.objects.filter(pk=p.pk).update(dose_reasons=["1 plan input(s) differ: Normalization."])
            self.assertEqual(Pair.objects.get(pk=p.pk).dose_status_shown, "reviewed")
            self.client.post(url, {"action": "withdraw"})
            self.assertEqual(Pair.objects.get(pk=p.pk).dose_status_shown, "review")


class SameCalcTimeWarningTest(TestCase):
    def test_warning_when_new_plan_has_the_reference_calculation_time(self):
        import tempfile
        from django.core.management import call_command
        from django.urls import reverse
        with tempfile.TemporaryDirectory() as d:
            call_command("make_synthetic", d, verbosity=0)
            self.client.post(reverse("qa:import"), {"folder": d})
            self.assertFalse(any(p.same_calc_time for p in Pair.objects.all()))
            for name in ("qa:overview", "qa:groups", "qa:group_sheets", "qa:mppg"):
                self.assertNotContains(self.client.get(reverse(name)), "same time as reference")
            p = Pair.objects.get(new__group="TPS_Syn1")
            PlanExport.objects.filter(pk=p.new_id).update(log_calculated=p.old.log_calculated)
            p = Pair.objects.get(pk=p.pk)
            self.assertTrue(p.same_calc_time)
            self.assertEqual(p.dose_status_shown, "pass")                 # a warning only: the result is unchanged
            for name in ("qa:overview", "qa:groups", "qa:group_sheets", "qa:mppg"):
                r = self.client.get(reverse(name))
                self.assertContains(r, "same time as reference")
                self.assertContains(r, "Warning: 1 of")


class PairThresholdTest(TestCase):
    def test_dose_threshold_for_one_pair(self):
        import tempfile
        from django.core.management import call_command
        from django.urls import reverse
        with tempfile.TemporaryDirectory() as d:
            call_command("make_synthetic", d, verbosity=0)
            self.client.post(reverse("qa:import"), {"folder": d})
            p = Pair.objects.get(new__group="TPS_Syn3")
            other = Pair.objects.get(new__group="TPS_Syn1")
            before, other_before = p.dose_result["points"], other.dose_result["points"]
            url = reverse("qa:pair_threshold", args=[p.pk])
            self.client.post(url, {"threshold": "50"})
            p = Pair.objects.get(pk=p.pk)
            dr = p.dose_result
            self.assertEqual(p.dose_threshold_percent, 50.0)
            self.assertLess(dr["points"], before)
            self.assertAlmostEqual(dr["old_threshold_cgy"], 0.5 * dr["old_max_cgy"], places=3)
            self.assertEqual(p.settings_used["pair_dose_threshold_percent"], 50.0)
            self.assertEqual(Pair.objects.get(pk=other.pk).dose_result["points"], other_before)      # others untouched
            self.assertIsNone(Pair.objects.get(pk=other.pk).dose_threshold_percent)
            # every remaining point really is at or above the threshold in at least one plan
            import pandas as pd
            o = pd.read_csv(p.old.dose_export.csv_path, encoding="utf-8-sig")
            n = pd.read_csv(p.new.dose_export.csv_path, encoding="utf-8-sig")
            m = o.merge(n, on=["x_mm", "y_mm", "z_mm"], how="outer", suffixes=("_o", "_n"))
            keep = (m["Dose_cGy_o"] >= dr["old_threshold_cgy"]) | (m["Dose_cGy_n"] >= dr["new_threshold_cgy"])
            self.assertEqual(int(keep.sum()), dr["points"])
            self.assertTrue(all(pt["agrees_with_main"] for pt in p.trace["points"] if "agrees_with_main" in pt))
            self.assertContains(self.client.get(reverse("qa:overview")), "threshold 50.0 %")
            # it survives "Compare all again", cannot go below the export's threshold, and can be cleared
            self.client.post(reverse("qa:recompare_all"))
            self.assertEqual(Pair.objects.get(pk=p.pk).dose_result["points"], dr["points"])
            self.client.post(url, {"threshold": "0.1"})
            self.assertEqual(Pair.objects.get(pk=p.pk).dose_result["points"], before)
            self.client.post(url, {"threshold": "abc"})
            self.assertEqual(Pair.objects.get(pk=p.pk).dose_threshold_percent, 0.1)
            self.client.post(url, {"action": "clear", "threshold": "30"})
            p = Pair.objects.get(pk=p.pk)
            self.assertIsNone(p.dose_threshold_percent)
            self.assertEqual(p.dose_result["points"], before)


class ControlPointTest(TestCase):
    def test_control_points_compared_value_by_value(self):
        import json
        import tempfile
        from django.core.management import call_command
        from django.urls import reverse
        from .services import compare
        with tempfile.TemporaryDirectory() as d:
            call_command("make_synthetic", d, verbosity=0)
            self.client.post(reverse("qa:import"), {"folder": d})
            p = Pair.objects.get(new__group="TPS_Syn3")
            cp = p.control_point_result
            self.assertTrue(cp["available"] and cp["identical"] and cp["fingerprints_agree"])
            self.assertEqual(cp["control_points"], sum(r["new_count"] for r in cp["fields"]))
            self.assertEqual(p.dose_status, "pass")
            self.assertNotIn("controlPoints", json.dumps(p.new.dose_export.specific_json))     # rows stay on disk
            # move one MLC leaf by 0.5 mm in one control point of the new plan, and change one meterset weight
            path = p.new.dose_export.json_path
            j = json.load(open(path, encoding="utf-8-sig"))
            f0 = j["controlPoints"][0]
            f0["rows"][3][9 + 60 + 4] += 0.5          # bank A, leaf 5, control point 3
            f0["rows"][5][1] += 0.01
            f0["fingerprint"] = "changed-10"
            json.dump(j, open(path, "w", encoding="utf-8"))
            compare.run_pair(p)
            p = Pair.objects.get(pk=p.pk)
            cp = p.control_point_result
            self.assertFalse(cp["identical"])
            self.assertEqual(cp["fields_differ"], 1)
            r = cp["fields"][0]
            self.assertEqual((r["points_differ"], r["values_differ"], r["first_control_point"]), (2, 2, 3))
            self.assertEqual(r["largest"]["what"], "MLC bank A (X2 side) leaf 5 (mm)")
            self.assertEqual(r["largest"]["control_point"], 3)
            self.assertAlmostEqual(r["largest"]["diff"], 0.5)
            self.assertAlmostEqual(r["largest_by_kind"]["meterset"], 0.01)
            self.assertTrue(cp["fingerprints_agree"])
            self.assertEqual(p.dose_status, "fail")
            self.assertTrue(any(x.startswith("Control points not unchanged") for x in p.dose_reasons))
            self.assertContains(self.client.get(reverse("qa:pair", args=[p.pk])), "MLC bank A (X2 side) leaf 5")
            sheets = {s["g"]["group"]: s for s in self.client.get(reverse("qa:group_sheets")).context["sheets"]}
            res = {t["name"]: t["result"] for t in sheets["TPS_Syn3"]["tests"]}
            self.assertEqual(res["Control points unchanged"], "fail")
            res = {t["name"]: t["result"] for t in sheets["TPS_Syn1"]["tests"]}
            self.assertEqual(res["Control points unchanged"], "pass")
            # a field with a different number of control points, and exports without control points
            del j["controlPoints"][1]["rows"][-1]
            json.dump(j, open(path, "w", encoding="utf-8"))
            cp = compare.compare_control_points(p.old.dose_export, p.new.dose_export)
            self.assertIn("control points in reference", cp["fields"][1]["note"])
            del j["controlPoints"]
            json.dump(j, open(path, "w", encoding="utf-8"))
            self.assertFalse(compare.compare_control_points(p.old.dose_export, p.new.dose_export)["available"])


class ElectronNoPenumbraTest(TestCase):
    def test_electron_energy_recognised(self):
        from .services import compare
        for e in ("9E", "6E", "12E", "20e", "6E-HDTSe", "9 MeV"):
            self.assertTrue(compare.is_electron(e), e)
        for e in ("6X", "10X-FFF", "15X", "6X-SRS", "", None):
            self.assertFalse(compare.is_electron(e), e)

    def test_electron_plan_and_fields_get_no_penumbra_analysis(self):
        import tempfile
        from .services import compare, importer, pairing, synthetic
        folder = tempfile.mkdtemp()
        synthetic.generate(folder)
        importer.import_folder(folder)
        pairing.create_automatic_pairs()
        pair = Pair.objects.first()
        for pe in (pair.old, pair.new):
            for f in pe.common_json["fields"]:
                f["energy"] = "9E"
            pe.save()
            de = pe.dose_export
            for c in de.specific_json["grid"].get("fieldColumns") or []:
                c["energy"] = "9E"
            de.save()
        compare.run_pair(pair)
        pair.refresh_from_db()
        self.assertEqual(pair.dose_result["gradient"].get("skipped"), "electron")
        for r in pair.dose_result["fields"]["rows"]:
            self.assertEqual(r["gradient"].get("skipped"), "electron")
        html = self.client.get(f"/pair/{pair.pk}/").content.decode()
        self.assertIn("not done for electron plans", html)


class SeedComparisonTest(TestCase):
    def test_seed_role_from_plan_name(self):
        from .models import seed_role
        self.assertEqual(seed_role("E9_18s1"), "s1")
        self.assertEqual(seed_role("eMC 18S2 "), "s2")
        for name in ("E9_v18", "Boost1", "PROS_s1x", "Pelvis1", "abs1"):
            self.assertEqual(seed_role(name), "", name)

    def test_same_seed_and_different_seed_pairs(self):
        import tempfile
        import numpy as np
        from .services import compare, importer, pairing, synthetic
        folder = tempfile.mkdtemp()
        fields = [("E1", "9E", "y+", 100.0)]
        site = "Other (not prostate / head & neck)"
        kw = dict(log_time="2026-03-02T11:00:00", saved="2026-03-02T11:00:05")
        rng = np.random.default_rng(1)

        def noise(x, y, z, d):
            return d * (1 + rng.normal(0, 0.02, size=np.shape(d)))

        def seeded(x, y, z, d):
            return d * 1.01
        Plan = synthetic.Plan
        plans = [Plan("TPS_Seed", "E9_pre", "1.2.999.70.1", site, fields),
                 Plan("TPS_Seed", "E9_post", "1.2.999.70.2", site, fields, perturb=noise, **kw),
                 Plan("TPS_Seed", "E9_18s1", "1.2.999.70.3", site, fields, perturb=seeded, **kw),
                 Plan("TPS_Seed", "E9_18s2", "1.2.999.70.4", site, fields, perturb=seeded, **kw)]
        for p in plans:
            synthetic.export_plan(folder, p, "2026-03-02T14:30:00", "18.0 (SYNTHETIC)", spacing=10.0)
        importer.import_folder(folder)
        pairs = pairing.create_automatic_pairs()
        compare.run_pairs(pairs)
        got = {(p.old.plan, p.new.plan): Pair.objects.get(pk=p.pk) for p in pairs}
        self.assertEqual(set(got), {("E9_pre", "E9_post"), ("E9_18s1", "E9_18s2"), ("E9_post", "E9_18s1")})
        same = got[("E9_18s1", "E9_18s2")]
        self.assertEqual(same.seed_kind, "same_seed")
        self.assertEqual(same.dose_status, Pair.PASS)
        self.assertEqual(same.dose_result["points_outside"], 0)
        other = got[("E9_post", "E9_18s1")]
        self.assertEqual(other.seed_kind, "different_seed")
        self.assertGreater(other.dose_result["points_outside"], 0)
        self.assertEqual(other.dose_status, Pair.INFO)          # noise is shown, not failed
        self.assertEqual(got[("E9_pre", "E9_post")].seed_kind, "")
        self.assertEqual(pairing.create_automatic_pairs(), [])   # nothing new, nothing lost the second time
        self.assertEqual(Pair.objects.count(), 3)
        for url in ("/", "/groups/", "/groups/reports/", "/mppg/", "/report/", f"/pair/{same.pk}/", f"/pair/{other.pk}/"):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, url)
        html = self.client.get(f"/pair/{other.pk}/").content.decode()
        self.assertIn("different-seed comparison", html)
        sheets = self.client.get("/groups/reports/").content.decode()
        self.assertIn("same seed gives the same dose", sheets)
        self.assertNotIn("E9_post → E9_18s1", sheets)


class DeletePairTest(TestCase):
    def test_delete_automatic_and_manual_pairs(self):
        from .models import RemovedPair
        folder = tempfile.mkdtemp()
        generate(folder)
        import_folder(folder)
        compare.run_pairs(pairing.create_automatic_pairs())
        n = Pair.objects.count()
        pair = Pair.objects.exclude(how_paired=Pair.HOW_MANUAL).first()
        old, new, plans = pair.old, pair.new, PlanExport.objects.count()
        self.assertEqual(self.client.get(f"/pair/{pair.pk}/delete/").status_code, 405)      # never by a plain link
        self.assertEqual(self.client.post(f"/pair/{pair.pk}/delete/").status_code, 302)
        self.assertEqual(Pair.objects.count(), n - 1)
        self.assertEqual(PlanExport.objects.count(), plans)                                  # plans stay
        self.assertTrue(AuditEntry.objects.filter(action="delete_pair").exists())
        self.assertEqual(pairing.create_automatic_pairs(), [])                               # it does not come back
        self.assertEqual(Pair.objects.count(), n - 1)
        manual, made = pairing.create_manual_pair(old, new)                                  # by hand brings it back
        self.assertTrue(made)
        self.assertFalse(RemovedPair.objects.exists())
        self.assertIn("Delete", self.client.get("/pair/new/").content.decode())
        self.client.post(f"/pair/{manual.pk}/delete/", {"next": "/pair/new/"})
        self.assertFalse(Pair.objects.filter(pk=manual.pk).exists())
        self.assertEqual(pairing.create_automatic_pairs(), [])                               # and it stays away


class PlaneOrientationTest(TestCase):
    def test_axial_has_anterior_at_top_and_others_superior_at_top(self):
        import re
        from .services import svg
        def first_cell_y(v_axis):
            plane = {"u_axis": "x", "v_axis": v_axis, "fixed_axis": "z", "fixed_mm": 0, "u_mm": [0.0], "v_mm": [-10.0, 10.0],
                     "pct": [[0.5], [None]], "cgy": [[1.0], [None]]}
            html = svg.plane_map(plane, 1.0)
            cells = re.findall(r'<rect x="\d+" y="(\d+)"[^>]*><title>[^<]*=(-?\d+) mm', html)
            return {int(v): int(y) for y, v in cells}
        y = first_cell_y("y")                       # axial: y = -10 (anterior) is drawn above y = +10 (posterior)
        self.assertLess(y[-10], y[10])
        z = first_cell_y("z")                       # coronal / sagittal: z = +10 (superior) is drawn above z = -10
        self.assertLess(z[10], z[-10])


class SharedPointsOnlyTest(TestCase):
    def test_points_in_one_file_only_are_counted_but_not_compared(self):
        xs = np.arange(-20, 22, 2.0)
        pts = [(x, y, 0.0) for x in xs for y in (-4.0, -2.0, 0.0)]

        def frame(rows):
            df = pd.DataFrame(rows, columns=["x_mm", "y_mm", "z_mm"])
            df["Dose_cGy"] = 600.0
            for c, k in (("x_mm", "kx"), ("y_mm", "ky"), ("z_mm", "kz")):
                df[k] = np.round(df[c] * 100).astype(np.int64)
            return df
        old = frame(pts)
        new = frame([p for p in pts if p[1] != -4.0])          # the new grid lacks the edge plane y = -4
        s = QASettings.get().as_dict()
        self.assertTrue(s["shared_points_only"])
        res, m = compare.compare_columns(old, new, "Dose_cGy", "Dose_cGy", 6.0, 6.0, 600.0, s, 2.0)
        self.assertEqual(res["points"], 2 * len(xs))
        self.assertEqual(res["points_outside"], 0)
        self.assertEqual((res["points_old_only"], res["points_new_only"]), (len(xs), 0))
        self.assertEqual(res["max_old_only_cgy"], 600.0)
        self.assertTrue(compare.passes(res, s))
        s["shared_points_only"] = False                          # the earlier, stricter rule
        res, _ = compare.compare_columns(old, new, "Dose_cGy", "Dose_cGy", 6.0, 6.0, 600.0, s, 2.0)
        self.assertEqual(res["points_outside"], len(xs))
