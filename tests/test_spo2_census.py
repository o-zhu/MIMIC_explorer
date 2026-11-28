"""Independent regression tests for SpO2 availability and event-censoring audits.

All generated patient rows are synthetic fixtures. No external access is needed.
Run: python -m unittest discover -s tests -p 'test_spo2_census.py' -v
"""
from __future__ import annotations

import csv
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wave = load_script("census_waveform_spo2")
clinical = load_script("census_clinical_spo2")
sys.path.insert(0, str(ROOT / "scripts"))
combined = load_script("combine_spo2_census")
sys.path.pop(0)


def write_rows(path, entries, fields=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = fields or list(dict.fromkeys(key for row in entries for key in row))
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(entries)


class RangeDownloadTests(unittest.TestCase):
    class Response:
        def __init__(self, status, content_range, body):
            self.status = status
            self.headers = {"Content-Range": content_range}
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self.body

    def rejection(self, response, expected_message, expected_body=b"abc"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loader = wave.Downloader(root, delay=0)
            checksum = hashlib.sha256(expected_body).hexdigest()
            with mock.patch.object(wave.urllib.request, "urlopen", return_value=response):
                with self.assertRaisesRegex(ValueError, expected_message):
                    loader.get_ranges("test.bin", checksum)
            self.assertFalse((root / "test.bin").exists())

    def test_ignored_range_http_200_is_never_appended(self):
        self.rejection(self.Response(200, "", b"abc"), "requires 206")

    def test_wrong_content_range_is_rejected(self):
        self.rejection(self.Response(206, "bytes 1-3/4", b"abc"), "differs from requested")

    def test_truncated_response_body_is_rejected(self):
        self.rejection(self.Response(206, "bytes 0-3/4", b"abc"), "byte length differs")

    def test_full_file_checksum_is_required_before_publication(self):
        self.rejection(self.Response(206, "bytes 0-2/3", b"abc"), "official SHA-256", expected_body=b"def")

    def test_valid_range_and_checksum_publish_exact_original_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loader = wave.Downloader(root, delay=0)
            with mock.patch.object(wave.urllib.request, "urlopen", return_value=self.Response(206, "bytes 0-2/3", b"abc")):
                path = loader.get_ranges("test.bin", hashlib.sha256(b"abc").hexdigest())
            self.assertEqual(path.read_bytes(), b"abc")
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["test.bin"])

    def test_authorization_failure_stops_without_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            loader = wave.Downloader(Path(tmp), delay=0)
            error = wave.urllib.error.HTTPError("https://example.test", 403, "Forbidden", {}, None)
            with mock.patch.object(wave.urllib.request, "urlopen", side_effect=error) as call:
                with self.assertRaises(wave.urllib.error.HTTPError):
                    loader.get_ranges("test.bin", hashlib.sha256(b"abc").hexdigest())
            self.assertTrue(loader.stop.is_set())
            self.assertEqual(call.call_count, 1)


class WaveformWindowTests(unittest.TestCase):
    def test_missing_minute_does_not_join_runs_or_templates(self):
        values = np.r_[np.repeat(97.0, 100), np.nan, np.repeat(98.0, 100)]
        q = wave.quality(values, 201, True, 30)
        self.assertEqual(q["longest_valid_minutes"], 100)
        self.assertEqual(q["within_run_m3_template_count"], 196)
        self.assertFalse(q["qualified"])

    def test_boundary_gaps_count_toward_full_window(self):
        q = wave.quality(np.r_[np.full(31, np.nan), np.repeat(97.0, 1409)], 1440, True, 30)
        self.assertEqual(q["longest_missing_minutes"], 31)
        self.assertFalse(q["qualified"])
        self.assertGreater(q["coverage"], .8)

    def test_partial_day_never_qualifies_as_full_day(self):
        q = wave.quality(np.repeat(97.0, 1439), 1440, False, 30)
        self.assertFalse(q["qualified"])
        self.assertIn("partial_recording_window", q["exclusion_reasons"])

    def test_constant_values_are_flagged_and_retained(self):
        q = wave.quality(np.repeat(100.0, 1440), 1440, True, 30)
        self.assertTrue(q["qualified"])
        self.assertTrue(q["constant_signal"])
        self.assertEqual(q["fraction_100"], 1.0)

    def fixture(self, root, duration, observations, include_spo2=True):
        rel = "waves/p100/p10000001/88888888/88888888n.csv.gz"
        folder = root / Path(rel).parent
        folder.mkdir(parents=True)
        (folder / "88888888.hea").write_text(
            "88888888/1 1 1/1000 %d 12:34:56 01/01/2200\n"
            "# subject_id 10000001\n# hadm_id 20000001\n" % duration)
        with gzip.open(root / rel, "wt", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["time", "SpO2 [%]"] if include_spo2 else ["time"])
            for seconds, value in observations:
                writer.writerow([seconds * 1000, value] if include_spo2 else [seconds * 1000])
        return rel

    def test_record_day_origin_stays_fixed_when_early_day_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel = self.fixture(root, 3 * 86400, [(t, 97) for t in range(86400, 172800, 60)])
            record, days, _ = wave.analyze(root, rel)
        self.assertEqual(len(days), 3)
        self.assertEqual([r["observed_minutes"] for r in days], [0, 1440, 0])
        self.assertEqual([r["qualified"] for r in days], [False, True, False])
        self.assertFalse(record["multi_day_signal_candidate"])
        self.assertIn("unknown", record["admission_day_alignment_status"])

    def test_separated_qualified_days_are_not_consecutive(self):
        times = list(range(0, 86400, 60)) + list(range(172800, 259200, 60))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel = self.fixture(root, 3 * 86400, [(t, 97) for t in times])
            record, _, _ = wave.analyze(root, rel)
        self.assertEqual(record["qualified_days"], 2)
        self.assertFalse(record["multi_day_signal_candidate"])

    def test_six_hour_window_requires_full_elapsed_duration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel = self.fixture(root, 6 * 3600 - 1, [(t, 97) for t in range(0, 6 * 3600 - 1, 60)])
            _, _, sixes = wave.analyze(root, rel)
        self.assertEqual(sixes, [])

    def test_counter_frequency_is_used_instead_of_frame_frequency(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel = self.fixture(root, 3600, [(0, 97), (60, 98), (120, 99)])
            record, _, _ = wave.analyze(root, rel)
        self.assertEqual(record["valid_minute_count"], 3)
        self.assertEqual(record["native_median_gap_seconds"], 60.0)

    def test_absent_channel_is_an_explicit_measured_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel = self.fixture(root, 3600, [(0, 97)], include_spo2=False)
            record, _, _ = wave.analyze(root, rel)
        self.assertEqual(record["status"], "spo2_channel_absent")
        self.assertEqual(record["valid_spo2_count"], 0)


class NativeWaveformTests(unittest.TestCase):
    def evaluate(self, times, bad=()):
        t = np.asarray(times, float)
        return wave.native_quality(t, np.repeat(97.0, len(t)), np.asarray(bad, float),
                                   wave.dt.datetime(2200, 1, 1))

    def test_exact_one_hz_windows_meet_twenty_and_thirty_minute_tiers(self):
        q = self.evaluate(np.arange(1800.0))
        self.assertTrue(q["native_20min_candidate"])
        self.assertTrue(q["native_30min_candidate"])
        self.assertEqual(q["native_20min_samples"], 1200)
        self.assertEqual(q["native_20min_span_seconds"], 1199.0)
        self.assertEqual(q["native_30min_span_seconds"], 1799.0)

    def test_sample_count_without_elapsed_duration_does_not_qualify(self):
        q = self.evaluate(np.arange(1200) * .95)
        self.assertFalse(q["native_20min_candidate"])
        self.assertFalse(q["native_30min_candidate"])

    def test_elapsed_duration_without_sample_count_does_not_qualify(self):
        q = self.evaluate(np.arange(1199) * 1.01)
        self.assertGreater(q["native_longest_near1hz_run_span_seconds"], 1199)
        self.assertFalse(q["native_20min_candidate"])

    def test_two_short_runs_are_never_concatenated(self):
        q = self.evaluate(np.r_[np.arange(1000), 1500 + np.arange(1000)])
        self.assertFalse(q["native_20min_candidate"])
        self.assertEqual(q["native_longest_near1hz_run_samples"], 1000)

    def test_explicit_invalid_between_valid_samples_breaks_run(self):
        q = self.evaluate(np.arange(1800.0), bad=[899.5])
        self.assertFalse(q["native_20min_candidate"])
        self.assertFalse(q["native_30min_candidate"])
        self.assertEqual(q["native_longest_near1hz_run_samples"], 900)

    def test_conflicting_duplicate_timestamp_cannot_supply_valid_native_sample(self):
        q = self.evaluate(np.arange(1800.0), bad=[900])
        self.assertEqual(q["native_clean_samples"], 1799)
        self.assertFalse(q["native_20min_candidate"])
        self.assertFalse(q["native_30min_candidate"])

    def test_good_short_prefix_is_not_hidden_by_later_cadence_change(self):
        times = np.r_[np.arange(1200.0), 1199 + 1.4 * np.arange(1, 4001)]
        q = self.evaluate(times)
        self.assertTrue(q["native_20min_candidate"])
        self.assertEqual(q["native_20min_samples"], 1200)

    def test_native_constant_window_is_flagged_not_silently_excluded(self):
        q = self.evaluate(np.arange(1200.0))
        self.assertTrue(q["native_20min_candidate"])
        self.assertTrue(q["native_20min_constant_signal"])

    def test_missing_numeric_file_is_retained_with_explicit_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel = WaveformWindowTests().fixture(root, 3600, [(0, 97)])
            (root / rel).unlink()
            record, _, _ = wave.analyze(root, rel)
        self.assertEqual(record["status"], "numeric_file_absent")
        self.assertEqual(record["valid_spo2_count"], 0)


class RegularGridTests(unittest.TestCase):
    def quality(self, grid, width=2):
        return wave.regular_quality(np.asarray(grid, float), width, wave.dt.datetime(2200, 1, 1))

    def test_twenty_minutes_requires_six_hundred_consecutive_two_second_bins(self):
        q = self.quality(np.repeat(97.0, 600))
        self.assertTrue(q["regular_2s_20min_candidate"])
        self.assertFalse(q["regular_2s_30min_candidate"])
        self.assertEqual(q["regular_2s_20min_bins"], 600)
        self.assertEqual(q["regular_2s_20min_endtime_exclusive"], "2200-01-01T00:20:00.000")

    def test_five_second_tier_uses_its_declared_timescale(self):
        q = self.quality(np.repeat(97.0, 240), width=5)
        self.assertTrue(q["regular_5s_20min_candidate"])
        self.assertFalse(q["regular_5s_30min_candidate"])
        self.assertEqual(q["regular_5s_20min_bins"], 240)

    def test_high_coverage_does_not_join_runs_across_single_missing_bin(self):
        q = self.quality(np.r_[np.repeat(97.0, 300), np.nan, np.repeat(98.0, 300)])
        self.assertEqual(q["regular_2s_observed_bins"], 600)
        self.assertEqual(q["regular_2s_longest_contiguous_bins"], 300)
        self.assertFalse(q["regular_2s_20min_candidate"])

    def test_partial_final_bin_is_not_counted_as_fully_exposed(self):
        grid = wave.regular_grid(np.arange(0, 1200, 2.0), np.repeat(97.0, 600), np.array([]), 2, 1199)
        self.assertEqual(len(grid), 599)
        self.assertFalse(self.quality(grid)["regular_2s_20min_candidate"])

    def test_invalid_or_conflicting_value_invalidates_its_bin(self):
        grid = wave.regular_grid(np.arange(0, 1200, 2.0), np.repeat(97.0, 600), np.array([600.5]), 2, 1200)
        self.assertTrue(np.isnan(grid[300]))
        self.assertFalse(self.quality(grid)["regular_2s_20min_candidate"])

    def test_reanchoring_changes_bins_without_filling_or_using_preanchor_values(self):
        times = np.array([.9, 1., 1.9, 2.9, 3., 4.9, 5.])
        values = np.array([10., 97., 99., 95., 93., 91., 1.])
        grid = wave.regular_grid(times, values, np.array([]), 2, 4, origin_seconds=1)
        self.assertEqual(grid.tolist(), [97., 92.])


class CombinedGridTests(unittest.TestCase):
    def test_full_event_six_hour_window_and_partial_day_are_distinct(self):
        frame = combined.pd.DataFrame({"t": np.arange(0, 6 * 3600, 60), "v": 97.0})
        event = combined.window_quality(frame, 0, 6 * 3600, six_hour=True)
        partial_day = combined.window_quality(frame, 0, 6 * 3600)
        self.assertTrue(event["minute_qualified"])
        self.assertFalse(event["full_24h"])
        self.assertFalse(partial_day["minute_qualified"])

    def test_linked_invalid_timestamp_poisoning_is_preserved(self):
        frame = combined.pd.DataFrame({"t": [0., 1., 2.], "v": [97., np.nan, 98.]})
        grid = combined.grid_values(frame, 0, 4, 2)
        self.assertTrue(np.isnan(grid[0]))
        self.assertEqual(grid[1], 98.)

    def test_admission_origin_reanchors_observed_bins_and_excludes_earlier_values(self):
        frame = combined.pd.DataFrame({"t": [10., 11., 12., 13., 14., 15.],
                                       "v": [1., 97., 99., 93., 95., 1.]})
        self.assertEqual(combined.grid_values(frame, 11, 15, 2).tolist(), [98., 94.])

    def test_exact_day_excludes_observations_at_next_day_boundary(self):
        frame = combined.pd.DataFrame({"t": [0., 86400.], "v": [97., 99.]})
        grid = combined.grid_values(frame, 0, 86400, 60)
        self.assertEqual(int(np.isfinite(grid).sum()), 1)


class CombinedAdmissionIdentityTests(unittest.TestCase):
    def test_same_patient_event_in_different_admission_is_never_linked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            waveout, clinic, out = root / "wave", root / "clinic", root / "out"
            clinic.mkdir()
            (clinic / "summary.json").write_text(json.dumps({"dataset": "mimic-iv-demo-2.2"}))
            subject = "10000001"
            write_rows(waveout / "record_log.csv", [{"subject_id": subject, "hadm_id": "20000001",
                "record_id": "88888888", "record_path": "synthetic/unneeded", "status": "measured",
                "starttime": "2200-01-01T00:00:00", "endtime": "2200-01-02T00:00:00",
                "valid_spo2_count": 1200}])
            write_rows(waveout / "day_log.csv", [{"record_id": "88888888", "recording_day": 1,
                "native_20min_candidate": True, "native_30min_candidate": False,
                "regular_2s_30min_candidate": False, "regular_5s_30min_candidate": False, "qualified": False}])
            write_rows(clinic / "subjects.csv", [{"subject_id": subject}])
            write_rows(clinic / "admissions.csv", [{"subject_id": subject, "hadm_id": "20000002",
                "admittime": "2200-01-01 00:00:00", "dischtime": "2200-01-02 00:00:00",
                "spo2_unique_valid_timestamps": 0, "two_consecutive_sparse_hospital_days": False}])
            write_rows(clinic / "stays.csv", [{"subject_id": subject, "hadm_id": "20000002",
                "stay_id": "30000002", "intime": "2200-01-01 00:00:00", "outtime": "2200-01-02 00:00:00"}])
            write_rows(clinic / "events.csv", [{"subject_id": subject, "hadm_id": "20000002",
                "stay_id": "30000002", "event_type": "ventilation_onset_candidate",
                "anchor_time": "2200-01-01 12:00:00"}])
            run = subprocess.run([sys.executable, str(ROOT / "scripts/combine_spo2_census.py"),
                "--waveform", str(waveout), "--clinical", str(clinic), "--cache", str(root / "no-cache"),
                "--out", str(out)], text=True, capture_output=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr)
            with (out / "patient_admission_log.csv").open() as f:
                master = list(csv.DictReader(f))
            with (out / "event_linkage_log.csv").open() as f:
                events = list(csv.DictReader(f))
            summary = json.loads((out / "combined_summary.json").read_text())
            waveform_admission = next(r for r in master if r["hadm_id"] == "20000001")
            self.assertEqual(summary["patient_admission_log_rows"], 2)
            self.assertEqual(summary["subjects_present_in_both_public_sources"], 1)
            self.assertEqual(summary["waveform_admissions_with_exact_clinical_time_overlap"], 0)
            self.assertEqual(waveform_admission["same_admission_documented_ventilation_candidates"], "unknown")
            self.assertEqual(events[0]["linkage_status"], "no_waveform_for_same_admission")


class ClinicalWindowTests(unittest.TestCase):
    def test_conflicting_duplicates_are_removed_not_averaged(self):
        points, stats = clinical.clean_points([(0, 97, 1), (0, 99, 2), (60, 95, 61), (60, 95, 62)])
        self.assertEqual(points, [(60, 95, 61)])
        self.assertEqual(stats["conflicting_timestamps_excluded"], 1)
        self.assertEqual(stats["redundant_same_value_rows"], 1)

    def test_windows_are_half_open_and_do_not_bridge_missing_minutes(self):
        points = [(0, 97, 0), (60, 98, 60), (180, 96, 180), (360, 95, 360)]
        q = clinical.quality(points, 0, 360)
        self.assertEqual(q["valid_unique_timestamps"], 3)
        self.assertEqual(q["longest_contiguous_minutes"], 2)
        self.assertEqual(q["max_missing_minutes"], 2)
        self.assertEqual(q["expected_minutes"], 6)

    def test_short_exposure_cannot_qualify_as_daily(self):
        points = [(t, 97, t) for t in range(0, 23 * 3600, 60)]
        q = clinical.quality(points, 0, 23 * 3600)
        self.assertFalse(q["full_24h"])
        self.assertFalse(q["dense_day_signal_candidate"])
        self.assertFalse(q["sparse_hourly_day_candidate"])

    def test_hourly_charting_is_not_dense_entropy_signal(self):
        points = [(t, 97, t) for t in range(0, 86400, 3600)]
        q = clinical.quality(points, 0, 86400)
        self.assertTrue(q["sparse_hourly_day_candidate"])
        self.assertFalse(q["dense_day_signal_candidate"])
        self.assertEqual(q["longest_contiguous_minutes"], 1)

    def test_consecutive_days_require_adjacent_indices(self):
        self.assertFalse(clinical.consecutive([1, 3, 5]))
        self.assertTrue(clinical.consecutive([1, 3, 4]))

    def test_touching_ventilation_rows_do_not_create_false_new_onset(self):
        episodes = clinical.merge_intervals([
            {"_start": 10, "_end": 20, "orderid": "a"},
            {"_start": 20, "_end": 30, "orderid": "b"},
            {"_start": 40, "_end": 50, "orderid": "c"}])
        self.assertEqual([(r["_start"], r["_end"]) for r in episodes], [(10, 30), (40, 50)])
        self.assertEqual(episodes[0]["source_row_count"], 2)


class ClinicalEndToEndTests(unittest.TestCase):
    """Invoke the actual CLI on a small synthetic cohort with rival outcomes."""

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        data = cls.root / "input"
        out = cls.root / "local-data" / "out"
        start = clinical.seconds("2200-01-01 00:00:00")
        fmt = lambda h: clinical.stamp(start + int(h * 3600))
        patients = [{"subject_id": str(10000000 + i), "gender": "F", "anchor_age": "50"} for i in range(1, 7)]
        admissions = [{"subject_id": str(10000000 + i), "hadm_id": str(20000000 + i),
                       "admittime": fmt(0), "dischtime": fmt(40 if i == 5 else 100),
                       "deathtime": fmt(40) if i == 5 else "", "admission_type": "URGENT",
                       "hospital_expire_flag": "1" if i == 5 else "0"} for i in range(1, 7)]
        # Subject 1 leaves ICU early and returns; subject 3 has no SpO2;
        # subject 4 has no ICU stay; 5 dies; 6 has simultaneous intubation.
        specs = [(1, 1, 6, 30), (1, 2, 36, 100), (2, 3, 6, 100),
                 (3, 4, 6, 100), (5, 5, 6, 40), (6, 6, 6, 100)]
        stays = [{"subject_id": str(10000000 + s), "hadm_id": str(20000000 + s),
                  "stay_id": str(30000000 + sid), "intime": fmt(a), "outtime": fmt(b),
                  "first_careunit": "Medical Intensive Care Unit (MICU)"} for s, sid, a, b in specs]
        chart = []
        for s, sid, a, b in specs:
            if s == 3:
                continue
            for h in range(a, b):
                chart.append({"subject_id": str(10000000 + s), "hadm_id": str(20000000 + s),
                              "stay_id": str(30000000 + sid), "itemid": "220277",
                              "charttime": fmt(h), "storetime": fmt(h + .1),
                              "valuenum": "97", "valueuom": "%", "warning": "0"})
        # A value stored after the prediction cutoff and a later conflicting
        # correction must not be available in an earlier prospective window.
        chart.extend([
            {"subject_id": "10000002", "hadm_id": "20000002", "stay_id": "30000003",
             "itemid": "220277", "charttime": fmt(18.5), "storetime": fmt(24.5),
             "valuenum": "98", "valueuom": "%", "warning": "0"},
            {"subject_id": "10000002", "hadm_id": "20000002", "stay_id": "30000003",
             "itemid": "220277", "charttime": fmt(20), "storetime": fmt(25),
             "valuenum": "99", "valueuom": "%", "warning": "0"},
            {"subject_id": "10000002", "hadm_id": "20000002", "stay_id": "30000003",
             "itemid": "220277", "charttime": fmt(19.5), "storetime": "",
             "valuenum": "98", "valueuom": "%", "warning": "0"}])
        procedures = []
        for s, sid in [(1, 1), (2, 3), (5, 5), (6, 6)]:
            for item, a, b in [(225792, 6, 24), (227194, 24, 24)]:
                procedures.append({"subject_id": str(10000000 + s), "hadm_id": str(20000000 + s),
                                   "stay_id": str(30000000 + sid), "itemid": str(item),
                                   "starttime": fmt(a), "endtime": fmt(b),
                                   "orderid": str(len(procedures) + 1), "statusdescription": "FinishedRunning"})
        procedures.append({"subject_id": "10000006", "hadm_id": "20000006", "stay_id": "30000006",
                           "itemid": "224385", "starttime": fmt(24), "endtime": fmt(24),
                           "orderid": "99", "statusdescription": "FinishedRunning"})
        write_rows(data / "hosp/patients.csv", patients)
        write_rows(data / "hosp/admissions.csv", admissions)
        write_rows(data / "icu/icustays.csv", stays)
        write_rows(data / "icu/d_items.csv", [{"itemid": k, "label": v} for k, v in clinical.ITEMS.items()])
        write_rows(data / "icu/chartevents.csv", chart)
        write_rows(data / "icu/procedureevents.csv", procedures)
        result = subprocess.run([sys.executable, str(ROOT / "scripts/census_clinical_spo2.py"),
                                 "--data-root", str(data), "--out", str(out),
                                 "--dataset-label", "synthetic-validation-fixture"],
                                text=True, capture_output=True, timeout=30)
        if result.returncode:
            raise AssertionError("Clinical fixture CLI failed: " + result.stderr)
        cls.summary = json.loads((out / "summary.json").read_text())
        cls.tables = {}
        for name in ["subjects", "admissions", "stays", "events", "days"]:
            with (out / (name + ".csv")).open() as stream:
                cls.tables[name] = list(csv.DictReader(stream))
        cls.start = start

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def event(self, subject):
        return next(r for r in self.tables["events"] if r["subject_id"] == str(subject)
                    and r["event_type"] == "extubation_recovery_candidate")

    def test_source_denominators_include_subjects_without_spo2_or_icu(self):
        self.assertEqual(self.summary["patients"], 6)
        self.assertEqual(self.summary["hospital_admissions"], 6)
        self.assertEqual(self.summary["icu_stays"], 6)
        no_spo2 = next(r for r in self.tables["subjects"] if r["subject_id"] == "10000003")
        no_icu = next(r for r in self.tables["subjects"] if r["subject_id"] == "10000004")
        self.assertEqual(no_spo2["spo2_unique_valid_timestamps"], "0")
        self.assertEqual(no_icu["icu_stay_count"], "0")

    def test_hospital_and_icu_day_origins_are_distinct(self):
        days = [r for r in self.tables["days"] if r["subject_id"] == "10000002" and r["day_index"] == "1"]
        origins = {r["anchor"]: clinical.seconds(r["window_start"]) for r in days}
        self.assertEqual(origins["hospital"], self.start)
        self.assertEqual(origins["icu"], self.start + 6 * 3600)

    def test_icu_exit_and_readmission_do_not_imply_sustained_recovery(self):
        e = self.event(10000001)
        self.assertEqual(e["followup_48h_fully_in_same_icu"], "False")
        self.assertEqual(e["recovery_proxy_48h_observed_no_documented_reinvasive"], "False")
        self.assertEqual(e["recovery_followup_status"], "censored_or_insufficient_observation")

    def test_observed_alive_extubation_can_be_provisional_proxy(self):
        e = self.event(10000002)
        self.assertEqual(e["recovery_proxy_48h_observed_no_documented_reinvasive"], "True")
        self.assertEqual(e["confirmed_significant_recovery"], "unknown_requires_adjudication")

    def test_future_documentation_cannot_change_past_prediction_window(self):
        e = self.event(10000002)
        self.assertEqual(e["pre6h_occupied_hours"], "5")
        self.assertEqual(e["pre6h_as_available_at_cutoff_occupied_hours"], "6")
        self.assertEqual(e["pre6h_as_available_at_cutoff_valid_unique_timestamps"], "6")
        self.assertEqual(e["pre6h_as_available_at_cutoff_conflicting_timestamps_excluded"], "0")
        self.assertEqual(e["pre6h_unknown_storetime"], "1")

    def test_death_prevents_recovery_proxy(self):
        e = self.event(10000005)
        self.assertEqual(e["followup_48h_alive"], "False")
        self.assertEqual(e["recovery_proxy_48h_observed_no_documented_reinvasive"], "False")

    def test_simultaneous_intubation_blocks_recovery_proxy(self):
        e = self.event(10000006)
        self.assertEqual(e["recovery_proxy_48h_observed_no_documented_reinvasive"], "False")


if __name__ == "__main__":
    unittest.main()
