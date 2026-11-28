"""Small synthetic tests of transactional resume, denominators and publication.

No real patient data or network calls. Run with:
python3 -m unittest discover -s tests -p 'test_full_census_runner.py' -v
"""
import csv
import datetime as dt
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = load("run_full_clinical_census")
clinical = load("census_clinical_spo2")


def write(path, entries, columns=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns or list(entries[0]))
        w.writeheader()
        w.writerows(entries)


class FullRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "input"
        self.work = self.root / "local-data/run"
        self.checkpoint = self.root / "public/progress.json"
        patients = [{"subject_id": s, "gender": "F", "anchor_age": "40"} for s in ("1001", "1002", "1003")]
        admissions = [{"subject_id": s, "hadm_id": h, "admittime": "2200-01-01 00:00:00",
                       "dischtime": "2200-01-03 00:00:00", "deathtime": "", "admission_type": "EMERGENCY",
                       "hospital_expire_flag": "0"} for s, h in (("1001", "2001"), ("1003", "2003"))]
        stays = [{"subject_id": "1001", "hadm_id": "2001", "stay_id": "3001",
                  "intime": "2200-01-01 00:00:00", "outtime": "2200-01-03 00:00:00"}]
        chart = []
        for hour in range(48):
            t = (dt.datetime(2200, 1, 1) + dt.timedelta(hours=hour)).isoformat(sep=" ")
            chart.append({"subject_id": "1001", "hadm_id": "2001", "stay_id": "3001", "itemid": "220277",
                          "charttime": t, "storetime": t, "valuenum": "97", "valueuom": "%"})
        chart.append({**chart[0], "itemid": "220045", "valuenum": "70"})
        write(self.source / "hosp/patients.csv", patients)
        write(self.source / "hosp/admissions.csv", admissions)
        write(self.source / "icu/icustays.csv", stays)
        write(self.source / "icu/chartevents.csv", chart)
        write(self.source / "icu/procedureevents.csv", [], sorted(runner.REQUIRED["icu/procedureevents.csv"]))
        write(self.source / "icu/d_items.csv", [{"itemid": str(k), "label": v,
              "linksto": "chartevents" if k == 220277 else "procedureevents"} for k, v in clinical.ITEMS.items()])

    def tearDown(self):
        self.temp.cleanup()

    def initialize(self, batch_size=1):
        return runner.initialize(self.source, self.work, "synthetic-runner-test", "synthetic_test", batch_size)

    def staged(self):
        m = self.initialize()
        self.assertTrue(runner.stage_sources(self.source, self.work, m, self.checkpoint, chunk_rows=7))
        return m

    def test_resume_does_not_duplicate_rows_or_miscount_unassessed_subjects(self):
        m = self.initialize()
        self.assertFalse(runner.stage_sources(self.source, self.work, m, self.checkpoint, chunk_rows=2, max_chunks=1))
        partial = runner.write_progress(self.work, m, self.checkpoint)
        self.assertEqual(partial["table_progress"]["hosp/patients.csv"]["rows_scanned"], 2)
        self.assertIsNone(partial["source_subjects"])
        self.assertEqual(partial["fully_analyzed_subjects"], 0)
        with self.assertRaisesRegex(ValueError, "Incomplete source scan"):
            runner.run_batches(self.source, self.work, m, self.checkpoint)
        m = self.initialize()
        self.assertTrue(runner.stage_sources(self.source, self.work, m, self.checkpoint, chunk_rows=7))
        staged = runner.write_progress(self.work, m, self.checkpoint)
        self.assertEqual(staged["source_subjects"], 3)
        self.assertEqual(staged["source_subjects_without_admissions"], 1)
        self.assertEqual(staged["source_icu_stays"], 1)
        self.assertEqual(staged["source_subjects_with_icu_stays"], 1)
        self.assertEqual(staged["table_progress"]["icu/chartevents.csv"]["rows_scanned"], 49)
        self.assertEqual(staged["table_progress"]["icu/chartevents.csv"]["rows_retained"], 48)
        first = runner.run_batches(self.source, self.work, m, self.checkpoint, max_batches=1)
        self.assertEqual(first["fully_analyzed_subjects"], 1)
        self.assertFalse(first["census_complete_for_all_supplied_inputs"])
        final = runner.run_batches(self.source, self.work, m, self.checkpoint)
        self.assertTrue(final["census_complete_for_all_supplied_inputs"])
        self.assertFalse(final["full_release_inventory_independently_verified"])
        self.assertEqual(final["additive_results_from_committed_batches_only"]["patients"], 3)
        self.assertEqual(final["additive_results_from_committed_batches_only"]["hospital_admissions"], 2)
        self.assertEqual(final["fully_analyzed_icu_stays"], 1)
        self.assertEqual(final["fully_analyzed_subjects_with_icu_stays"], 1)
        self.assertEqual(final["additive_results_from_committed_batches_only"]["valid_unique_spo2_timestamps"], 48)
        receipts_before = {p: p.read_bytes() for p in self.work.glob("batches/*/receipt.json")}
        again = runner.run_batches(self.source, self.work, m, self.checkpoint)
        self.assertEqual(again, final)
        self.assertEqual(receipts_before, {p: p.read_bytes() for p in receipts_before})
        rows = []
        for path in self.work.glob("batches/*/output/subjects.csv"):
            with path.open(newline="") as stream:
                rows.extend(csv.DictReader(stream))
        no_admission = next(r for r in rows if r["subject_id"] == "1002")
        self.assertEqual(no_admission["admission_count"], "0")
        self.assertEqual(no_admission["icu_stay_count"], "0")

    def test_partial_batch_output_and_failed_execution_are_not_counted(self):
        m = self.staged()
        partial = self.work / "batches/00000/output/summary.json"
        partial.parent.mkdir(parents=True)
        partial.write_text('{"patients":999999}')
        self.assertEqual(runner.write_progress(self.work, m, self.checkpoint)["fully_analyzed_subjects"], 0)
        with mock.patch.object(runner.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)):
            with self.assertRaisesRegex(RuntimeError, "no receipt committed"):
                runner.run_batches(self.source, self.work, m, self.checkpoint, max_batches=1)
        self.assertEqual(runner.write_progress(self.work, m, self.checkpoint)["completed_batches"], 0)
        self.assertEqual(runner.run_batches(self.source, self.work, m, self.checkpoint)["fully_analyzed_subjects"], 3)

    def test_missing_itemid_cannot_be_misclassified_as_no_spo2(self):
        path = self.source / "icu/chartevents.csv"
        path.write_text(path.read_text().replace("itemid", "missing_itemid", 1))
        m = self.initialize()
        with self.assertRaisesRegex(ValueError, "required source columns"):
            runner.stage_sources(self.source, self.work, m, self.checkpoint)
        self.assertEqual(runner.write_progress(self.work, m, self.checkpoint)["fully_analyzed_subjects"], 0)

    def test_source_and_batch_configuration_changes_are_rejected(self):
        self.initialize()
        with self.assertRaisesRegex(ValueError, "Frozen source/code/config changed"):
            self.initialize(batch_size=2)
        p = self.source / "hosp/patients.csv"
        p.write_text(p.read_text().replace("40", "41", 1))
        with self.assertRaisesRegex(ValueError, "Frozen source/code/config changed"):
            self.initialize()

    def test_new_source_root_cannot_reuse_old_fingerprints(self):
        self.initialize()
        other = self.root / "other_input"
        shutil.copytree(self.source, other, copy_function=shutil.copy2)
        with self.assertRaisesRegex(ValueError, "Frozen source/code/config changed"):
            runner.initialize(other, self.work, "synthetic-runner-test", "synthetic_test", 1)

    def test_staging_without_manifest_cannot_be_relabelled(self):
        self.initialize()
        (self.work / "run_manifest.json").unlink()
        with self.assertRaisesRegex(ValueError, "no matching run manifest"):
            self.initialize()

    def test_tampered_committed_counts_are_rejected(self):
        m = self.staged()
        runner.run_batches(self.source, self.work, m, self.checkpoint, max_batches=1)
        path = next(self.work.glob("batches/*/receipt.json"))
        receipt = json.loads(path.read_text())
        receipt["counts"]["patients"] = 999
        runner.atomic_json(path, receipt)
        with self.assertRaisesRegex(ValueError, "counts differ"):
            runner.write_progress(self.work, m, self.checkpoint)

    def test_checkpoint_contains_only_aggregates_and_hashes(self):
        m = self.staged()
        result = runner.run_batches(self.source, self.work, m, self.checkpoint)
        self.assertEqual(result["source_kind"], "synthetic_test")
        self.assertFalse(result["credentialed_patient_rows_in_this_checkpoint"])
        def walk(value):
            if isinstance(value, dict):
                for k, v in value.items():
                    self.assertNotIn(k, {"subject_id", "hadm_id", "stay_id", "charttime", "storetime"})
                    walk(v)
            elif isinstance(value, list):
                for v in value:
                    walk(v)
            elif isinstance(value, str):
                self.assertNotIn(value, {"1001", "1002", "1003", "2001", "2003", "3001"})
        walk(result)

    def test_demo_label_is_rejected_before_any_data_processing(self):
        with self.assertRaisesRegex(ValueError, "demo"):
            runner.initialize(self.source, self.work, "mimic-iv-demo-2.2", "authorized_local_full_release", 1000)


if __name__ == "__main__":
    unittest.main()
