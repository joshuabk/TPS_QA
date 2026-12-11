import os
import shutil
import tempfile

import numpy as np
import pandas as pd
from django.test import Client, TestCase

from .models import Export, Pair, PlanExport, QASettings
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
        self.assertTrue(p3.ct_result["identical"])
        p4 = self.pair("TPS_Syn4")
        self.assertEqual(p4.status, Pair.NOT_COMPARABLE)
        self.assertTrue(any("image" in r for r in p4.not_comparable_reasons))
        p5 = self.pair("TPS_Syn5")
        self.assertEqual(p5.status, Pair.REVIEW)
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
