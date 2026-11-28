"""Offline synthetic regression tests; none of these fixtures are patient data.

The invented subject 0, dates, headers, and binary values below exercise
temporal eligibility and the supported WFDB format-16 decoder. No test makes
network requests or contributes records to the published eligibility logs.
"""
from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import mimic3_spo2_qc as qc


RECORD = "p00/p000000/p000000-2199-02-03-23-30n"
NAME = RECORD.rsplit("/", 1)[1]
START = "2199-02-03T23:30:00"
SIGNAL = {"baseline": 0, "adc_gain": 1}


def alternating(n):
    return np.resize(np.array([95, 96], dtype=np.int16), n)


def audit(values, period=1, signal=None):
    header = {
        "sample_period_seconds": period,
        "surrogate_start": START,
        "record_path": RECORD,
        "subject_id": 0,
        "n_samples": len(values),
    }
    return qc.audit_samples(values, header, signal or SIGNAL)


def synthetic_cache(root, *, offset=0, corrupt=None, spo2=True, n=1800):
    """Write an invented two-channel recording, with SpO2 as channel two."""
    directory = root / "p00/p000000"
    directory.mkdir(parents=True, exist_ok=True)
    data = np.column_stack((np.full(n, 72, dtype=np.int16), 50 + 2 * alternating(n)))
    # Calibration is (digital - 50) / 2, giving the intended 95/96 percent.
    checksum = [((int(v) + 32768) % 65536) - 32768 for v in data.sum(axis=0, dtype=np.int64)]
    first = [int(v) for v in data[0]]
    if corrupt == "unselected_channel_checksum":
        data[10, 0] += 1
    elif corrupt == "first_value_only":
        data[0, 0] += 1
        checksum[0] = ((int(data[:, 0].sum()) + 32768) % 65536) - 32768
    encoded_format = f"16+{offset}" if offset else "16"
    header = (
        f"{NAME} 2 1 {n} 23:30:00 03/02/2199\n"
        f"synthetic.dat {encoded_format} 1/bpm 16 0 {first[0]} {checksum[0]} 0 HR\n"
        f"synthetic.dat {encoded_format} 2(50)/% 16 0 {first[1]} {checksum[1]} 0 "
        f"{'SpO2' if spo2 else 'OTHER'}\n"
    )
    (root / (RECORD + ".hea")).write_text(header)
    payload = b"x" * offset + data.astype("<i2").tobytes()
    (directory / "synthetic.dat").write_bytes(payload)
    return payload


class TemporalAndQualityTests(unittest.TestCase):
    def test_runs_preserve_real_missing_intervals(self):
        self.assertEqual(qc.runs([]), [])
        self.assertEqual(qc.runs([False, False]), [])
        self.assertEqual(qc.runs([True, True]), [(0, 2)])
        self.assertEqual(qc.runs([False, True, True, False, True, False]), [(1, 3), (4, 5)])

    def test_missing_sentinel_precedes_physical_calibration(self):
        # Here the missing code would calibrate to a plausible 95%, so a
        # physical range check alone would silently treat missing as observed.
        result, _, _ = audit(
            np.array([-32768, -32767, -32766], dtype=np.int16),
            signal={"baseline": -33718, "adc_gain": 10},
        )
        self.assertEqual(result["missing_samples"], 1)
        self.assertEqual(result["observed_samples"], 2)
        self.assertEqual(result["valid_samples"], 2)
        self.assertEqual(result["out_of_range_samples"], 0)

    def test_range_flags_keep_low_saturation_separate_from_invalidity(self):
        result, _, _ = audit(np.array([-32768, -1, 0, 1, 49, 50, 99, 100, 101], dtype=np.int16))
        self.assertEqual(result["missing_samples"], 1)
        self.assertEqual(result["out_of_range_samples"], 3)
        self.assertEqual(result["valid_samples"], 5)
        self.assertEqual(result["low_spo2_under_50_samples"], 2)
        self.assertEqual(result["at_100_samples"], 1)

    def test_each_sampling_tier_requires_its_own_complete_window(self):
        for period, width, seconds in ((1, 1800, 1800), (60, 360, 21600)):
            with self.subTest(period=period):
                short, _, windows = audit(alternating(width - 1), period)
                self.assertEqual(short["signal_status"], "ineligible")
                self.assertEqual(windows, [])
                exact, _, windows = audit(alternating(width), period)
                self.assertEqual(exact["signal_status"], "eligible")
                self.assertEqual(len(windows), 1)
                self.assertEqual(windows[0]["sample_count"], width)
                elapsed = dt.datetime.fromisoformat(windows[0]["end_time"]) - dt.datetime.fromisoformat(START)
                self.assertEqual(elapsed.total_seconds(), seconds)
        # Thirty minute-cadence observations are not 1,800 native observations.
        self.assertEqual(audit(alternating(30), 60)[0]["signal_status"], "ineligible")

    def test_incomplete_runs_are_not_concatenated_across_missing_sample(self):
        values = np.r_[alternating(1799), np.int16(-32768), alternating(1799)]
        result, _, windows = audit(values)
        self.assertEqual(result["valid_samples"], 3598)
        self.assertEqual(result["longest_valid_run_seconds"], 1799)
        self.assertEqual(result["continuity_window_count"], 0)
        self.assertEqual(windows, [])

    def test_windows_after_a_gap_keep_original_indices_and_time(self):
        values = np.r_[alternating(1800), np.full(7, -32768, dtype=np.int16), alternating(1800)]
        result, _, windows = audit(values)
        self.assertEqual(result["longest_missing_or_invalid_gap_seconds"], 7)
        self.assertEqual([w["sample_start_index"] for w in windows], [0, 1807])
        self.assertEqual(windows[1]["start_time"], "2199-02-04T00:00:07")

    def test_global_window_crossing_record_day_remains_signal_eligible(self):
        for period, width in ((1, 1800), (60, 360)):
            with self.subTest(period=period):
                boundary = int(86400 / period)
                values = np.full(boundary + width // 2, -32768, dtype=np.int16)
                values[boundary - width // 2:] = alternating(width)
                result, days, windows = audit(values, period)
                self.assertEqual(result["signal_status"], "eligible")
                self.assertEqual(result["continuity_window_count"], 1)
                self.assertEqual(result["crossing_record_day_window_count"], 1)
                self.assertEqual((windows[0]["record_day"], windows[0]["record_day_end"]), (1, 2))
                # This one window cannot claim a complete within-day window
                # on either day, even though it is usable around an event.
                self.assertEqual(sum(d["continuity_window_count"] for d in days), 0)
                self.assertEqual(result["minimum_eligible_recording_days"], 0)

    def test_recording_day_is_not_calendar_date_or_admission_day(self):
        _, days, windows = audit(alternating(3600))
        self.assertEqual(len(days), 1)
        self.assertTrue(windows[1]["start_time"].startswith("2199-02-04"))
        self.assertEqual(windows[1]["record_day"], 1)
        self.assertEqual(days[0]["admission_day_status"], "unknown_clinical_linkage_required")

    def test_full_day_windows_use_exclusive_end_without_spurious_next_day(self):
        result, days, windows = audit(alternating(1440), 60)
        self.assertEqual(len(days), 1)
        self.assertEqual(len(windows), 4)
        self.assertEqual(windows[-1]["end_time"], "2199-02-04T23:30:00")
        self.assertEqual(windows[-1]["record_day_end"], 1)
        self.assertEqual(result["strict_eligible_recording_days"], 1)

    def test_final_partial_day_uses_full_24_hour_denominator(self):
        result, days, _ = audit(alternating(1440 + 360), 60)
        self.assertEqual(days[0]["valid_fraction_of_full_24h_day"], 1.0)
        self.assertEqual(days[1]["valid_fraction_of_full_24h_day"], 0.25)
        self.assertEqual(days[1]["observed_record_seconds"], 21600)
        self.assertEqual(days[1]["minimum_day_signal_status"], "eligible")
        self.assertEqual(days[1]["strict_daily_profile_status"], "ineligible")
        self.assertEqual(result["minimum_eligible_recording_days"], 2)
        self.assertEqual(result["strict_eligible_recording_days"], 1)

    def test_eighteen_hours_at_start_does_not_supply_all_day_coverage(self):
        _, days, _ = audit(alternating(18 * 60), 60)
        self.assertEqual(days[0]["valid_fraction_of_full_24h_day"], 0.75)
        self.assertEqual(days[0]["valid_seconds_by_six_hour_block"], "21600;21600;21600;0")
        self.assertEqual(days[0]["strict_daily_profile_status"], "ineligible")

    def test_strict_profile_requires_variable_windows_in_multiple_blocks(self):
        values = np.full(86400, 95, dtype=np.int16)
        values[:7200] = alternating(7200)  # Four windows, all in the first block.
        _, days, _ = audit(values)
        self.assertEqual(days[0]["valid_fraction_of_full_24h_day"], 1.0)
        self.assertEqual(days[0]["eligible_variable_window_count"], 4)
        self.assertEqual(days[0]["eligible_window_start_blocks"], 1)
        self.assertEqual(days[0]["strict_daily_profile_status"], "ineligible")
        values[21600:23400] = alternating(1800)
        _, days, _ = audit(values)
        self.assertEqual(days[0]["eligible_window_start_blocks"], 2)
        self.assertEqual(days[0]["strict_daily_profile_status"], "eligible")

    def test_constant_window_has_continuity_but_no_relative_sd_entropy_eligibility(self):
        result, days, windows = audit(np.full(1800, 100, dtype=np.int16))
        self.assertEqual(result["valid_samples"], 1800)
        self.assertEqual(result["longest_same_value_run_seconds"], 1800)
        self.assertEqual(result["continuity_window_count"], 1)
        self.assertEqual(windows[0]["continuity_status"], "eligible")
        self.assertEqual(windows[0]["sample_qc_status"], "ineligible")
        self.assertEqual(windows[0]["reason_codes"], "constant_window_relative_sd_undefined")
        self.assertEqual(windows[0]["sd_spo2"], 0.0)
        self.assertEqual(windows[0]["fraction_at_100"], 1.0)
        self.assertNotIn("artifact", result["reason_codes"])

    def test_long_flatline_is_reported_without_automatically_becoming_artifact(self):
        values = np.full(3600, 95, dtype=np.int16)
        values[-1] = 94
        result, _, windows = audit(values)
        self.assertEqual(result["longest_same_value_run_seconds"], 3599)
        self.assertEqual(result["signal_status"], "eligible")
        self.assertEqual(result["continuity_window_count"], 2)
        self.assertEqual(result["eligible_variable_window_count"], 1)
        self.assertGreater(windows[-1]["adjacent_repeat_fraction"], 0.99)
        self.assertEqual(windows[-1]["sample_qc_status"], "eligible")


class OfflineDecoderTests(unittest.TestCase):
    def test_little_endian_interleaving_offset_and_nonzero_baseline(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            payload = synthetic_cache(root, offset=4)
            auditor = qc.Auditor(root)
            with mock.patch.object(auditor, "acquire", side_effect=AssertionError("No network in synthetic tests")):
                result = auditor.process(RECORD)
            self.assertEqual(result["status"], "decoded")
            self.assertEqual(result["data_bytes"], len(payload))
            self.assertEqual(result["data_sha256"], hashlib.sha256(payload).hexdigest())
            self.assertEqual(result["all_file_channel_checksums"], "verified")
            with gzip.open(auditor.checkpoint(RECORD), "rt") as handle:
                checkpoint = json.load(handle)
            self.assertEqual(checkpoint["windows"][0]["mean_spo2"], 95.5)
            self.assertEqual(checkpoint["windows"][0]["sd_spo2"], 0.5)
            self.assertEqual(list((root / "dat-in-flight").iterdir()), [])
            self.assertTrue(auditor.completed(RECORD))
            checkpoint["qc_version"] = "synthetic-obsolete-version"
            qc.atomic_gzip_json(auditor.checkpoint(RECORD), checkpoint)
            self.assertFalse(auditor.completed(RECORD))

    def test_checksum_covers_unselected_channel_not_just_spo2(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            synthetic_cache(root, corrupt="unselected_channel_checksum")
            auditor = qc.Auditor(root)
            result = auditor.process(RECORD)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["signal_status"], "unknown")
            self.assertIn("wfdb_checksum_verification_failed", result["reason_codes"])
            self.assertFalse(auditor.completed(RECORD))
            self.assertEqual(list((root / "dat-in-flight").iterdir()), [])

    def test_initial_value_mismatch_is_detected_even_with_correct_checksum(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            synthetic_cache(root, corrupt="first_value_only")
            result = qc.Auditor(root).process(RECORD)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["signal_status"], "unknown")
            self.assertIn("initial_value_verification_failed", result["reason_codes"])

    def test_header_exclusions_never_require_binary_acquisition(self):
        for options, reason in (({"spo2": False}, "no_advertised_spo2_channel"),
                                ({"n": 1799}, "record_shorter_than_required_window")):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                synthetic_cache(root, **options)
                (root / "p00/p000000/synthetic.dat").unlink()
                auditor = qc.Auditor(root)
                with mock.patch.object(auditor, "acquire", side_effect=AssertionError("Should not acquire")):
                    result = auditor.process(RECORD)
                self.assertEqual(result["status"], "excluded_by_header")
                self.assertEqual(result["reason_codes"], reason)
                self.assertTrue(auditor.completed(RECORD))


if __name__ == "__main__":
    unittest.main()
