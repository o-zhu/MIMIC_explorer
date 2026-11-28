"""Synthetic offline tests for census completeness, provenance, and aggregation.

Invented subjects 0/1/2 and generated values are test fixtures only. They never
enter the actual public-data cache or published cohort inventory.
"""
from __future__ import annotations

import csv
import datetime as dt
import gzip
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import mimic3_spo2_export_log as exporter
import mimic3_spo2_qc as qc
from mimic3_spo2_inventory import parse_header


def make_record(subject=0, start="2199-02-03T00:00:00"):
    clock = dt.datetime.fromisoformat(start)
    name = f"p{subject:06d}"
    return f"{name[:3]}/{name}/{name}-{clock:%Y-%m-%d-%H-%M}n"


def make_indexes(cache, subjects, records):
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "RECORDS").write_text("".join(f"p{subject:06d}"[:3] + f"/p{subject:06d}/\n" for subject in subjects))
    (cache / "RECORDS-numerics").write_text("\n".join(records) + "\n")


def make_checkpoint(cache, record, *, n=1800, period=1, constant=False, version=None):
    values = np.full(n, 100, dtype=np.int16) if constant else np.resize(np.array([95, 96], dtype=np.int16), n)
    name = record.rsplit("/", 1)[1]
    clock = dt.datetime.strptime(name[8:-1], "%Y-%m-%d-%H-%M")
    fs = "1" if period == 1 else "0.0166666666667"
    checksum = ((int(values.sum()) + 32768) % 65536) - 32768
    text = (f"{name} 1 {fs} {n} {clock:%H:%M:%S} {clock:%d/%m/%Y}\n"
            f"synthetic.dat 16 1/% 16 0 {int(values[0])} {checksum} 0 SpO2\n")
    header_path = cache / (record + ".hea")
    header_path.parent.mkdir(parents=True, exist_ok=True)
    header_path.write_text(text)
    header = parse_header(text, record)
    metrics, days, windows = qc.audit_samples(values, header, header["signals"][0])
    base = {
        "qc_version": version or qc.QC_VERSION, "record_path": record,
        "subject_id": header["subject_id"], "status": "decoded",
        "header_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "n_samples": n, "sample_period_seconds": period,
        "surrogate_start": header["surrogate_start"],
        "surrogate_end_exclusive": header["surrogate_end_exclusive"],
        "nominal_duration_seconds": n * period,
        "data_url": "https://example.invalid/synthetic-test-data",
        "data_bytes": 2 * n,
        "data_sha256": hashlib.sha256(values.tobytes()).hexdigest(),
        "all_file_channel_checksums": "verified", "initial_values": "verified", **metrics,
    }
    obj = {**base, "record": base, "days": days, "windows": windows}
    path = cache / "sample-qc" / (record + ".json.gz")
    qc.atomic_gzip_json(path, obj)
    return path, obj


def rows(path):
    opener = gzip.open if path.name.endswith(".gz") else open
    with opener(path, "rt", newline="") as handle:
        return list(csv.DictReader(handle))


class ExportTests(unittest.TestCase):
    def test_all_indexed_records_subjects_and_no_numerics_subjects_are_preserved(self):
        with tempfile.TemporaryDirectory() as temporary:
            cache, out = Path(temporary) / "cache", Path(temporary) / "out"
            first, unavailable = make_record(0), make_record(1)
            make_indexes(cache, [2, 1, 0], [unavailable, first])
            make_checkpoint(cache, first)
            summary = exporter.export(cache, out)
            patients = rows(out / "patient_log.csv")
            self.assertEqual([int(row["subject_id"]) for row in patients], [0, 1, 2])
            self.assertEqual([row["signal_candidate_status"] for row in patients], ["eligible", "unknown", "no_numeric_record"])
            self.assertEqual(summary["indexed_all_monitor_subjects"], 3)
            self.assertEqual(summary["indexed_numeric_subjects"], 2)
            self.assertEqual(summary["subjects_without_numeric_record"], [2])
            self.assertEqual(summary["header_present_records"], 1)
            self.assertEqual(summary["actual_binary_qc_records"], 1)
            self.assertFalse(summary["complete_current_sample_assessment"])
            record_rows = rows(out / "record_qc_log.csv.gz")
            self.assertEqual(len(record_rows), 2)
            self.assertNotIn("signals", record_rows[0])
            self.assertNotIn("data_files", record_rows[0])
            self.assertEqual(record_rows[0]["spo2_adc_gain"], "1.0")
            self.assertEqual(record_rows[0]["record_scope"], "public_matched_numeric_record")
            self.assertEqual(record_rows[1]["valid_samples"], "unknown")
            self.assertEqual(record_rows[1]["sample_qc_status"], "unknown")
            self.assertEqual(record_rows[1]["header_present"], "false")
            for row in patients + record_rows:
                self.assertEqual(row["ready_for_ventilation_analysis"], exporter.CLINICAL_UNKNOWN)
                self.assertEqual(row["sample_entropy_estimator_status"], "not_computed_match_counts_unassessed")

    def test_old_version_checkpoint_is_unknown_and_contributes_no_samples(self):
        with tempfile.TemporaryDirectory() as temporary:
            cache, out = Path(temporary) / "cache", Path(temporary) / "out"
            record = make_record()
            make_indexes(cache, [0], [record])
            make_checkpoint(cache, record, version="2026-11-27.1")
            summary = exporter.export(cache, out)
            row = rows(out / "record_qc_log.csv.gz")[0]
            self.assertEqual(row["checkpoint_validation_status"], "stale_checkpoint")
            self.assertEqual(row["checkpoint_header_hash_status"], "verified")
            self.assertEqual(row["sample_qc_status"], "unknown")
            self.assertEqual(row["valid_samples"], "unknown")
            self.assertEqual(summary["actual_binary_qc_records"], 0)
            self.assertEqual(summary["signal_candidate_subjects"], 0)
            self.assertEqual(summary["window_counts"]["total"], 0)
            self.assertEqual(rows(out / "windows.csv.gz"), [])
            self.assertEqual(rows(out / "signal_candidates.csv"), [])

    def test_changed_current_header_invalidates_sample_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            cache, out = Path(temporary) / "cache", Path(temporary) / "out"
            record = make_record()
            make_indexes(cache, [0], [record])
            make_checkpoint(cache, record)
            path = cache / (record + ".hea")
            path.write_text(path.read_text() + "# Changed synthetic header provenance\n")
            summary = exporter.export(cache, out)
            row = rows(out / "record_qc_log.csv.gz")[0]
            self.assertEqual(row["header_status"], "parsed")
            self.assertEqual(row["checkpoint_validation_status"], "header_hash_mismatch")
            self.assertEqual(row["sample_qc_status"], "unknown")
            self.assertEqual(summary["checkpoint_header_hash_verification_counts"]["mismatch"], 1)
            self.assertEqual(summary["actual_binary_qc_records"], 0)

    def test_days_from_separate_overlapping_records_are_never_combined(self):
        with tempfile.TemporaryDirectory() as temporary:
            cache, out = Path(temporary) / "cache", Path(temporary) / "out"
            a, b = make_record(0), make_record(0, "2199-02-03T00:10:00")
            two_days = make_record(1)
            make_indexes(cache, [0, 1], [b, two_days, a])
            make_checkpoint(cache, a)
            make_checkpoint(cache, b)
            make_checkpoint(cache, two_days, n=2880, period=60)
            summary = exporter.export(cache, out)
            patients = rows(out / "patient_log.csv")
            self.assertEqual(patients[0]["overlapping_nominal_records"], "true")
            self.assertEqual(patients[0]["known_nominal_overlap_pairs"], "1")
            self.assertEqual(patients[0]["one_hz_max_verified_qualified_days_single_record"], "1")
            self.assertEqual(patients[0]["multiday_signal_candidate_status"], "ineligible")
            self.assertEqual(patients[1]["one_minute_max_verified_qualified_days_single_record"], "2")
            self.assertEqual(patients[1]["strict_multiday_signal_candidate_status"], "eligible")
            self.assertEqual([row["subject_id"] for row in rows(out / "multiday_signal_candidates.csv")], ["1"])
            self.assertEqual(summary["signal_candidate_subjects"], 2)
            self.assertEqual(summary["multiday_signal_candidate_subjects"], 1)

    def test_sampling_tiers_have_separate_patient_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            cache, out = Path(temporary) / "cache", Path(temporary) / "out"
            a, b = make_record(0), make_record(0, "2199-02-04T00:00:00")
            make_indexes(cache, [0], [a, b])
            make_checkpoint(cache, a)
            make_checkpoint(cache, b, n=360, period=60)
            exporter.export(cache, out)
            patient = rows(out / "patient_log.csv")[0]
            self.assertEqual(patient["one_hz_signal_candidate_status"], "eligible")
            self.assertEqual(patient["one_minute_signal_candidate_status"], "eligible")
            self.assertEqual(patient["one_hz_best_record"], a)
            self.assertEqual(patient["one_minute_best_record"], b)
            self.assertEqual(patient["multiday_signal_candidate_status"], "ineligible")

    def test_constant_windows_export_continuity_without_variable_candidate_claim(self):
        with tempfile.TemporaryDirectory() as temporary:
            cache, out = Path(temporary) / "cache", Path(temporary) / "out"
            record = make_record()
            make_indexes(cache, [0], [record])
            make_checkpoint(cache, record, constant=True)
            summary = exporter.export(cache, out)
            window = rows(out / "windows.csv.gz")[0]
            self.assertEqual(window["constant_window"], "true")
            self.assertEqual(window["continuity_status"], "eligible")
            self.assertEqual(window["sample_qc_status"], "ineligible")
            self.assertEqual(window["reason_codes"], "constant_window_relative_sd_undefined")
            self.assertEqual(summary["window_counts"]["constant_relative_sd_undefined"], 1)
            self.assertEqual(summary["signal_candidate_subjects"], 0)
            self.assertTrue(summary["complete_current_sample_assessment"])
            self.assertFalse(summary["full_documented_public_signal_census_complete"])

    def test_mismatched_row_identity_cannot_contribute_to_patient_candidates(self):
        with tempfile.TemporaryDirectory() as temporary:
            cache, out = Path(temporary) / "cache", Path(temporary) / "out"
            record = make_record()
            make_indexes(cache, [0], [record])
            checkpoint_path, checkpoint = make_checkpoint(cache, record)
            checkpoint["windows"][0]["subject_id"] = 999
            qc.atomic_gzip_json(checkpoint_path, checkpoint)
            summary = exporter.export(cache, out)
            self.assertEqual(summary["checkpoint_validation_counts"]["invalid_checkpoint"], 1)
            self.assertEqual(rows(out / "record_qc_log.csv.gz")[0]["sample_qc_status"], "unknown")
            self.assertEqual(rows(out / "windows.csv.gz"), [])

    def test_export_is_deterministic_and_every_artifact_hash_verifies(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache, first, second = root / "cache", root / "first", root / "second"
            record = make_record()
            make_indexes(cache, [0], [record])
            make_checkpoint(cache, record)
            exporter.export(cache, first)
            exporter.export(cache, second)
            self.assertEqual(sorted(p.name for p in first.iterdir()), sorted(p.name for p in second.iterdir()))
            for path in first.iterdir():
                self.assertEqual(path.read_bytes(), (second / path.name).read_bytes(), path.name)
            manifest = json.loads((first / "export_manifest.json").read_text())
            for name, metadata in manifest["outputs"].items():
                self.assertEqual(exporter.file_sha256(first / name), metadata["sha256"])
                self.assertEqual((first / name).stat().st_size, metadata["bytes"])
            for line in (first / "SHA256SUMS.txt").read_text().splitlines():
                digest, name = line.split("  ", 1)
                self.assertEqual(digest, exporter.file_sha256(first / name))
            self.assertEqual(manifest["source_indexes"]["RECORDS-numerics"]["sha256"], exporter.file_sha256(cache / "RECORDS-numerics"))
            self.assertEqual((first / "windows.csv.gz").read_bytes()[4:8], b"\0\0\0\0")
            self.assertEqual((first / "record_qc_log.csv.gz").read_bytes()[4:8], b"\0\0\0\0")

    def test_regeneration_retires_only_script_owned_plain_record_log(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache, out = root / "cache", root / "out"
            record = make_record()
            make_indexes(cache, [0], [record])
            make_checkpoint(cache, record)
            out.mkdir()
            (out / "record_qc_log.csv").write_text("obsolete synthetic export\n")
            (out / "unrelated_notes.md").write_text("Retain these user notes.\n")
            exporter.export(cache, out)
            self.assertFalse((out / "record_qc_log.csv").exists())
            self.assertEqual(len(rows(out / "record_qc_log.csv.gz")), 1)
            self.assertEqual((out / "unrelated_notes.md").read_text(), "Retain these user notes.\n")

    def test_duplicate_index_entries_fail_before_output_creation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache, out = root / "cache", root / "out"
            record = make_record()
            make_indexes(cache, [0], [record, record])
            with self.assertRaisesRegex(ValueError, "duplicate"):
                exporter.export(cache, out)
            self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
