#!/usr/bin/env python3
"""Export an auditable, offline census of public MIMIC-III SpO2 sample coverage.

Every indexed numerics record and every subject in RECORDS is retained, including
unavailable, stale, failed, and no-numerics entries. Candidate status describes
configured signal sufficiency only, never admission-day or clinical outcomes.
Only current-version checkpoints whose header hashes match the current cached
headers contribute sample metrics, days, windows, or candidate membership.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
import csv
import datetime as dt
import gzip
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import tempfile
import zlib

from mimic3_spo2_inventory import RECORD_RE, SOURCE, SOURCE_PAGE, parse_header
from mimic3_spo2_qc import QC_VERSION, RULES, fixed_tier


BASE_COMMIT = "fa04f4c23ace7b7838edb261a8296a61687102ef"
EXPORT_VERSION = "2026-11-27.1"
UNKNOWN = "unknown"
CLINICAL_UNKNOWN = "unknown_clinical_linkage_required"
SUBJECT_RE = re.compile(r"^p\d{2}/p(\d{6})/$")
TIERS = (("1hz_30min", "one_hz"), ("1min_6h", "one_minute"))
READINESS = {
    "ready_for_admission_day_analysis": CLINICAL_UNKNOWN,
    "ready_for_ventilation_analysis": CLINICAL_UNKNOWN,
    "ready_for_recovery_analysis": CLINICAL_UNKNOWN,
    "adult_status": "unknown_clinical_demographics_required",
    "sample_entropy_estimator_status": "not_computed_match_counts_unassessed",
}
DAY_FIELDS = [
    "subject_id", "record_path", "cadence_tier", "record_day", "start_time", "end_time",
    "observed_record_seconds", "valid_seconds", "valid_fraction_of_full_24h_day",
    "valid_seconds_by_six_hour_block", "longest_valid_run_seconds",
    "continuity_window_count", "eligible_variable_window_count", "eligible_window_start_blocks",
    "minimum_day_signal_status", "strict_daily_profile_status", "admission_day_status",
]
WINDOW_FIELDS = [
    "window_id", "subject_id", "record_path", "cadence_tier", "record_day", "record_day_end",
    "start_time", "end_time", "sample_start_index", "sample_count", "sample_period_seconds",
    "valid_fraction", "sample_qc_status", "continuity_status", "reason_codes", "mean_spo2",
    "sd_spo2", "distinct_digital_values", "fraction_at_100", "fraction_below_50",
    "adjacent_repeat_fraction", "constant_window", "crosses_record_day_boundary",
    "clinical_linkage_status",
]
RECORD_PRIORITY = [
    "subject_id", "record_path", "header_present", "header_status", "header_error",
    "header_url", "header_sha256", "header_bytes", "checkpoint_present", "checkpoint_sha256",
    "checkpoint_qc_version", "checkpoint_record_status", "checkpoint_validation_status",
    "checkpoint_validation_error", "checkpoint_header_sha256", "checkpoint_header_hash_status",
    "sample_audit_status", "sample_qc_status", "signal_status", "reason_codes", "cadence_tier",
    "n_samples", "sample_period_seconds", "nominal_duration_seconds", "surrogate_start",
    "surrogate_end_exclusive", "spo2_channel_status", "spo2_channel_count",
    "observed_samples", "valid_samples", "missing_samples", "out_of_range_samples",
    "valid_fraction", "longest_valid_run_seconds", "longest_missing_or_invalid_gap_seconds",
    "longest_same_value_run_seconds", "low_spo2_under_50_samples", "at_100_samples",
    "continuity_window_count", "eligible_variable_window_count", "crossing_record_day_window_count",
    "minimum_eligible_recording_days", "strict_eligible_recording_days",
    "data_bytes", "data_sha256", "data_url", "all_file_channel_checksums", "initial_values",
    *READINESS,
]


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def file_sha256(path):
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def csv_value(value):
    if value is None:
        return UNKNOWN
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Nonfinite value cannot be exported as a sample finding")
    return value


@contextmanager
def csv_writer(path, fields):
    """Stable newlines and gzip metadata make identical snapshots byte-identical."""
    with path.open("wb") as raw:
        if path.name.endswith(".gz"):
            binary = gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0)
        else:
            binary = raw
        with io.TextIOWrapper(binary, encoding="utf-8", newline="") as text:
            writer = csv.DictWriter(text, fieldnames=fields, restval=UNKNOWN,
                                    extrasaction="raise", lineterminator="\n")
            writer.writeheader()
            yield lambda row: writer.writerow({key: csv_value(value) for key, value in row.items()})


def write_csv(path, rows, fields):
    with csv_writer(path, fields) as emit:
        for row in rows:
            emit(row)


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")


def read_indexes(cache):
    numeric_bytes = (cache / "RECORDS-numerics").read_bytes()
    subjects_bytes = (cache / "RECORDS").read_bytes()
    records = [line.strip() for line in numeric_bytes.decode("ascii").splitlines() if line.strip()]
    directories = [line.strip() for line in subjects_bytes.decode("ascii").splitlines() if line.strip()]
    if len(records) != len(set(records)) or not all(RECORD_RE.fullmatch(x) for x in records):
        raise ValueError("Malformed or duplicate numerics index entries")
    if len(directories) != len(set(directories)) or not all(SUBJECT_RE.fullmatch(x) for x in directories):
        raise ValueError("Malformed or duplicate subject index entries")
    subject_ids = [int(SUBJECT_RE.fullmatch(x)[1]) for x in directories]
    if len(subject_ids) != len(set(subject_ids)):
        raise ValueError("Subject IDs appear in multiple index directories")
    numeric_subjects = {int(RECORD_RE.fullmatch(x)[1]) for x in records}
    if not numeric_subjects <= set(subject_ids):
        raise ValueError("Numerics index contains a subject absent from RECORDS")
    hashes = {
        "RECORDS": {"sha256": sha256_bytes(subjects_bytes), "bytes": len(subjects_bytes)},
        "RECORDS-numerics": {"sha256": sha256_bytes(numeric_bytes), "bytes": len(numeric_bytes)},
    }
    return sorted(records), sorted(subject_ids), hashes


def inspect_header(cache, record):
    row = {
        "subject_id": int(RECORD_RE.fullmatch(record)[1]), "record_path": record,
        "header_url": SOURCE + record + ".hea", "header_present": False,
        "header_status": "missing", "header_error": "", "header_sha256": None,
        "header_bytes": None, "cadence_tier": UNKNOWN,
    }
    path = cache / (record + ".hea")
    if not path.is_file():
        return row
    raw = path.read_bytes()
    row.update(header_present=True, header_sha256=sha256_bytes(raw), header_bytes=len(raw))
    try:
        row.update(parse_header(raw.decode("ascii"), record))
        row["header_status"] = "parsed"
        row["cadence_tier"] = fixed_tier(row["sample_period_seconds"])[0] or "other_requires_review"
    except (ValueError, UnicodeError, OverflowError) as error:
        row.update(header_status="parse_failed", header_error=f"{type(error).__name__}:{error}")
    return row


def validate_checkpoint_structure(obj, header):
    """Catch identity, dimension, and incomplete-row corruption before export."""
    record = obj.get("record")
    if not isinstance(record, dict):
        raise ValueError("Missing checkpoint record object")
    for source in (obj, record):
        if source.get("record_path") != header["record_path"] or source.get("subject_id") != header["subject_id"]:
            raise ValueError("Checkpoint identity differs from index record")
        if source.get("qc_version") != QC_VERSION:
            raise ValueError("Checkpoint wrapper and record versions disagree")
    if obj.get("status") != record.get("status"):
        raise ValueError("Checkpoint wrapper and record status disagree")
    if obj.get("header_sha256") != record.get("header_sha256"):
        raise ValueError("Checkpoint wrapper and record header hashes disagree")
    if record.get("status") not in {"decoded", "excluded_by_header", "failed", "unknown"}:
        raise ValueError("Unknown checkpoint status")
    days, windows = obj.get("days", []), obj.get("windows", [])
    if not isinstance(days, list) or not isinstance(windows, list):
        raise ValueError("Checkpoint days/windows are not lists")
    if any(not isinstance(row, dict) for row in days + windows):
        raise ValueError("Checkpoint day/window row is not an object")
    if record.get("status") != "decoded":
        if days or windows:
            raise ValueError("Undecoded checkpoint contains sample-derived rows")
        return record, [], []
    if header["header_status"] != "parsed":
        raise ValueError("Decoded checkpoint requires a parseable current header")
    if record.get("n_samples") != header["n_samples"] or record.get("sample_period_seconds") != header["sample_period_seconds"]:
        raise ValueError("Decoded dimensions differ from current header")
    if record.get("signal_status") not in {"eligible", "ineligible"}:
        raise ValueError("Decoded record lacks explicit signal eligibility")
    if record.get("all_file_channel_checksums") != "verified" or record.get("initial_values") != "verified":
        raise ValueError("Decoded record lacks binary verification")
    required_metrics = {"data_bytes", "data_sha256", "valid_samples", "minimum_eligible_recording_days",
                        "strict_eligible_recording_days", "eligible_variable_window_count", "continuity_window_count"}
    if not required_metrics <= set(record):
        raise ValueError("Decoded record lacks required source or summary metrics")
    if record.get("continuity_window_count") != len(windows):
        raise ValueError("Checkpoint window count differs from stored window rows")
    if record.get("eligible_variable_window_count") != sum(w.get("sample_qc_status") == "eligible" for w in windows):
        raise ValueError("Checkpoint variable-window count differs from rows")
    seen_window_ids = set()
    for row in days + windows:
        if row.get("record_path") != header["record_path"] or row.get("subject_id") != header["subject_id"]:
            raise ValueError("Sample-derived row has a different record identity")
    for row in windows:
        required = set(WINDOW_FIELDS) - {"constant_window", "crosses_record_day_boundary", "clinical_linkage_status"}
        if not required <= set(row):
            raise ValueError("Checkpoint window lacks required QC-version fields")
        if row["window_id"] in seen_window_ids:
            raise ValueError("Duplicate window identifier in checkpoint")
        seen_window_ids.add(row["window_id"])
        if row["sample_start_index"] < 0 or row["sample_count"] <= 0 or row["sample_start_index"] + row["sample_count"] > header["n_samples"]:
            raise ValueError("Window indices exceed recording dimensions")
    if len({row.get("record_day") for row in days}) != len(days):
        raise ValueError("Duplicate recording-day row")
    if any(not set(DAY_FIELDS) <= set(row) for row in days):
        raise ValueError("Checkpoint day lacks required QC-version fields")
    if record["minimum_eligible_recording_days"] != sum(row["minimum_day_signal_status"] == "eligible" for row in days):
        raise ValueError("Qualified-day count differs from checkpoint day rows")
    if record["strict_eligible_recording_days"] != sum(row["strict_daily_profile_status"] == "eligible" for row in days):
        raise ValueError("Strict-day count differs from checkpoint day rows")
    return record, sorted(days, key=lambda x: x["record_day"]), sorted(windows, key=lambda x: x["sample_start_index"])


def inspect_checkpoint(cache, header):
    record_path = header["record_path"]
    row = {
        **header, "checkpoint_present": False, "checkpoint_sha256": None,
        "checkpoint_qc_version": None, "checkpoint_record_status": None,
        "checkpoint_validation_status": "missing_checkpoint", "checkpoint_validation_error": "",
        "checkpoint_header_sha256": None, "checkpoint_header_hash_status": "no_checkpoint",
        "sample_audit_status": UNKNOWN, "sample_qc_status": UNKNOWN, "signal_status": UNKNOWN,
        "reason_codes": "sample_qc_not_available", **READINESS,
    }
    path = cache / "sample-qc" / (record_path + ".json.gz")
    if not path.is_file():
        return row, [], []
    raw = path.read_bytes()
    row.update(checkpoint_present=True, checkpoint_sha256=sha256_bytes(raw))
    try:
        obj = json.loads(gzip.decompress(raw))
        if not isinstance(obj, dict):
            raise ValueError("Checkpoint root is not an object")
        row.update(checkpoint_qc_version=obj.get("qc_version"),
                   checkpoint_record_status=obj.get("status"),
                   checkpoint_header_sha256=obj.get("header_sha256"))
        if not header["header_present"]:
            hash_status = "current_header_missing"
        elif not obj.get("header_sha256"):
            hash_status = "checkpoint_header_hash_missing"
        elif obj["header_sha256"] == header["header_sha256"]:
            hash_status = "verified"
        else:
            hash_status = "mismatch"
        row["checkpoint_header_hash_status"] = hash_status
        if obj.get("qc_version") != QC_VERSION:
            row.update(checkpoint_validation_status="stale_checkpoint", reason_codes="stale_checkpoint")
            return row, [], []
        if hash_status != "verified":
            row.update(checkpoint_validation_status="header_hash_mismatch" if hash_status == "mismatch" else "header_hash_unverifiable",
                       reason_codes="checkpoint_" + hash_status)
            return row, [], []
        record, days, windows = validate_checkpoint_structure(obj, header)
        # Only a current, header-verified checkpoint reaches this update.
        row.update(record)
        row.pop("status", None)
        row.update(sample_audit_status=record["status"], sample_qc_status=record.get("signal_status", UNKNOWN),
                   checkpoint_validation_status="verified_current", **READINESS)
        return row, days, windows
    except (ValueError, TypeError, KeyError, OSError, EOFError, zlib.error) as error:
        row.update(checkpoint_validation_status="invalid_checkpoint", reason_codes="invalid_checkpoint",
                   checkpoint_validation_error=f"{type(error).__name__}:{error}")
        return row, [], []


def is_resolved(record):
    return record["checkpoint_validation_status"] == "verified_current" and record["sample_audit_status"] in {"decoded", "excluded_by_header"}


def compact_record_row(row):
    """Keep scalar audit evidence; detailed full-channel layouts remain in headers.

    Repeating every non-SpO2 channel's ADC fields made a complete census exceed
    normal Git file limits and obscured the signal eligibility measurements.
    Preserve the selected channel's exact calibration as scalar columns instead.
    """
    result = dict(row)
    signals = result.pop("signals", [])
    result.pop("data_files", None)
    indices = result.pop("spo2_signal_indices", [])
    selected = [signal for signal in signals if signal["index"] in indices]
    result["spo2_signal_name"] = ";".join(result.pop("spo2_signal_names", [])) or UNKNOWN
    result["spo2_units"] = ";".join(result.get("spo2_units", [])) or UNKNOWN
    result["spo2_data_file"] = ";".join(result.pop("spo2_data_files", [])) or UNKNOWN
    for source, destination in (
        ("index", "spo2_signal_index"), ("adc_gain", "spo2_adc_gain"),
        ("baseline", "spo2_adc_baseline"), ("fmt", "spo2_wfdb_format"),
        ("samps_per_frame", "spo2_samples_per_frame"), ("byte_offset", "spo2_byte_offset"),
        ("skew", "spo2_skew"),
    ):
        result[destination] = selected[0][source] if len(selected) == 1 else ("multiple_requires_resolution" if len(selected) > 1 else UNKNOWN)
    result.update(record_scope="public_matched_numeric_record",
                  eligibility_scope="configured_signal_coverage_only",
                  day_scope="recording_start_relative_not_admission_days")
    return result


def known_overlap(records):
    intervals = []
    for row in records:
        if row["header_status"] != "parsed":
            continue
        start = dt.datetime.fromisoformat(row["surrogate_start"])
        end = dt.datetime.fromisoformat(row["surrogate_end_exclusive"])
        if end > start:
            intervals.append((start, end))
    active_ends, pairs = [], 0
    for start, end in sorted(intervals):
        active_ends = [value for value in active_ends if value > start]
        pairs += len(active_ends)
        active_ends.append(end)
    status = True if pairs else (False if all(row["header_status"] == "parsed" for row in records) else UNKNOWN)
    return status, pairs


def eligibility_flag(positive, resolved):
    return "eligible" if positive else ("ineligible" if resolved else UNKNOWN)


def patient_row(subject_id, records):
    resolved = all(is_resolved(row) for row in records)
    decoded = [row for row in records if row["sample_audit_status"] == "decoded" and row["checkpoint_validation_status"] == "verified_current"]
    candidates = [row for row in decoded if row["signal_status"] == "eligible"]
    overlap, pairs = known_overlap(records)
    answer = {
        "subject_id": subject_id, "numeric_record_count": len(records),
        "numeric_index_status": "has_numeric_records" if records else "no_numeric_record",
        "header_present_count": sum(row["header_present"] for row in records),
        "parsed_header_count": sum(row["header_status"] == "parsed" for row in records),
        "advertised_spo2_record_count": sum(row.get("spo2_channel_count", 0) > 0 for row in records),
        "current_decoded_record_count": len(decoded),
        "current_header_excluded_record_count": sum(row["sample_audit_status"] == "excluded_by_header" for row in records),
        "unresolved_numeric_record_count": sum(not is_resolved(row) for row in records),
        "stale_checkpoint_count": sum(row["checkpoint_validation_status"] == "stale_checkpoint" for row in records),
        "header_hash_mismatch_count": sum(row["checkpoint_header_hash_status"] == "mismatch" for row in records),
        "record_review_status": "no_numeric_record" if not records else ("complete" if resolved else "incomplete"),
        "signal_candidate_status": "no_numeric_record" if not records else eligibility_flag(bool(candidates), resolved),
        "multiday_signal_candidate_status": "no_numeric_record" if not records else eligibility_flag(any(row["minimum_eligible_recording_days"] >= 2 for row in candidates), resolved),
        "strict_multiday_signal_candidate_status": "no_numeric_record" if not records else eligibility_flag(any(row["strict_eligible_recording_days"] >= 2 for row in candidates), resolved),
        "overlapping_nominal_records": overlap,
        "known_nominal_overlap_pairs": pairs,
        "record_combination_policy": "records_not_merged_or_summed_for_multiday_eligibility",
        **READINESS,
    }
    unknown_cadence = any(row["header_status"] != "parsed" for row in records)
    for tier, prefix in TIERS:
        same_tier = [row for row in records if row["cadence_tier"] == tier]
        tier_decoded = [row for row in decoded if row["cadence_tier"] == tier]
        tier_candidates = [row for row in candidates if row["cadence_tier"] == tier]
        tier_resolved = not unknown_cadence and all(is_resolved(row) for row in same_tier)
        best = sorted(tier_candidates, key=lambda row: (-row["minimum_eligible_recording_days"], -row["strict_eligible_recording_days"], -row["eligible_variable_window_count"], -row["valid_samples"], row["record_path"]))
        strict_best = sorted(tier_candidates, key=lambda row: (-row["strict_eligible_recording_days"], -row["minimum_eligible_recording_days"], -row["eligible_variable_window_count"], row["record_path"]))
        day_max = max((row["minimum_eligible_recording_days"] for row in tier_decoded), default=0)
        strict_max = max((row["strict_eligible_recording_days"] for row in tier_decoded), default=0)
        answer.update({
            prefix + "_known_cadence_record_count": len(same_tier),
            prefix + "_decoded_record_count": len(tier_decoded),
            prefix + "_signal_candidate_record_count": len(tier_candidates),
            prefix + "_continuity_windows_record_sum": sum(row["continuity_window_count"] for row in tier_decoded),
            prefix + "_variable_windows_record_sum": sum(row["eligible_variable_window_count"] for row in tier_decoded),
            prefix + "_max_verified_qualified_days_single_record": day_max if tier_decoded or tier_resolved else UNKNOWN,
            prefix + "_max_verified_strict_days_single_record": strict_max if tier_decoded or tier_resolved else UNKNOWN,
            prefix + "_signal_candidate_status": eligibility_flag(bool(tier_candidates), tier_resolved),
            prefix + "_multiday_signal_candidate_status": eligibility_flag(day_max >= 2, tier_resolved),
            prefix + "_strict_multiday_signal_candidate_status": eligibility_flag(strict_max >= 2, tier_resolved),
            prefix + "_best_record": best[0]["record_path"] if best else ("none_qualifying" if tier_resolved else UNKNOWN),
            prefix + "_best_record_qualified_days": best[0]["minimum_eligible_recording_days"] if best else (0 if tier_resolved else UNKNOWN),
            prefix + "_best_record_strict_days": best[0]["strict_eligible_recording_days"] if best else (0 if tier_resolved else UNKNOWN),
            prefix + "_best_record_variable_windows": best[0]["eligible_variable_window_count"] if best else (0 if tier_resolved else UNKNOWN),
            prefix + "_best_record_valid_seconds": best[0]["valid_samples"] * best[0]["sample_period_seconds"] if best else (0 if tier_resolved else UNKNOWN),
            prefix + "_best_strict_record": strict_best[0]["record_path"] if strict_best else ("none_qualifying" if tier_resolved else UNKNOWN),
        })
    return answer


def ordered_fields(rows, priority):
    keys = set().union(*(row.keys() for row in rows)) if rows else set()
    return list(priority) + sorted(keys - set(priority))


def export(cache, out, base_commit=BASE_COMMIT):
    cache, out = Path(cache), Path(out)
    if not re.fullmatch(r"[0-9a-f]{40}", base_commit):
        raise ValueError("base_commit must be a full 40-character SHA")
    records, subjects, source_hashes = read_indexes(cache)
    out.mkdir(parents=True, exist_ok=True)
    record_rows, by_subject = [], defaultdict(list)
    windows_counter = Counter({key: 0 for key in ("total", "variable_eligible", "constant_relative_sd_undefined", "crossing_record_day_boundary", "1hz_30min", "1min_6h")})
    day_counter = Counter({key: 0 for key in ("total", "minimum_eligible", "strict_eligible", "1hz_30min", "1min_6h")})
    header_set_hasher, checkpoint_set_hasher = hashlib.sha256(), hashlib.sha256()
    with tempfile.TemporaryDirectory(prefix=".spo2-export-", dir=out.parent) as temporary:
        staging = Path(temporary)
        with csv_writer(staging / "recording_day_qc.csv.gz", DAY_FIELDS) as emit_day, csv_writer(staging / "windows.csv.gz", WINDOW_FIELDS) as emit_window:
            for path in records:
                header = inspect_header(cache, path)
                row, days, windows = inspect_checkpoint(cache, header)
                row = compact_record_row(row)
                record_rows.append(row)
                by_subject[row["subject_id"]].append(row)
                header_set_hasher.update((path + "\t" + str(row["header_sha256"]) + "\n").encode())
                checkpoint_set_hasher.update((path + "\t" + str(row["checkpoint_sha256"]) + "\n").encode())
                for day in days:
                    emit_day({key: day.get(key) for key in DAY_FIELDS})
                    day_counter["total"] += 1
                    day_counter["minimum_eligible"] += int(day["minimum_day_signal_status"] == "eligible")
                    day_counter["strict_eligible"] += int(day["strict_daily_profile_status"] == "eligible")
                    day_counter[day["cadence_tier"]] += 1
                for window in windows:
                    enriched = {
                        **{key: window[key] for key in WINDOW_FIELDS if key in window},
                        "constant_window": window["distinct_digital_values"] == 1,
                        "crosses_record_day_boundary": window["record_day"] != window["record_day_end"],
                        "clinical_linkage_status": CLINICAL_UNKNOWN,
                    }
                    emit_window(enriched)
                    windows_counter["total"] += 1
                    windows_counter["variable_eligible"] += int(window["sample_qc_status"] == "eligible")
                    windows_counter["constant_relative_sd_undefined"] += int(enriched["constant_window"])
                    windows_counter["crossing_record_day_boundary"] += int(enriched["crosses_record_day_boundary"])
                    windows_counter[window["cadence_tier"]] += 1
        patients = [patient_row(subject, by_subject[subject]) for subject in subjects]
        patient_fields = list(patients[0]) if patients else ["subject_id", *READINESS]
        candidates = [row for row in patients if row["signal_candidate_status"] == "eligible"]
        multiday = [row for row in patients if row["multiday_signal_candidate_status"] == "eligible"]
        write_csv(staging / "patient_log.csv", patients, patient_fields)
        write_csv(staging / "record_qc_log.csv.gz", record_rows, ordered_fields(record_rows, RECORD_PRIORITY))
        write_csv(staging / "signal_candidates.csv", candidates, patient_fields)
        write_csv(staging / "multiday_signal_candidates.csv", multiday, patient_fields)
        data_files = ["patient_log.csv", "record_qc_log.csv.gz", "recording_day_qc.csv.gz", "windows.csv.gz", "signal_candidates.csv", "multiday_signal_candidates.csv"]
        output_info = {name: {"sha256": file_sha256(staging / name), "bytes": (staging / name).stat().st_size} for name in data_files}
        decoded = [row for row in record_rows if row["sample_audit_status"] == "decoded" and row["checkpoint_validation_status"] == "verified_current"]
        no_numeric = [row["subject_id"] for row in patients if not row["numeric_record_count"]]
        standard_scope = len(subjects) == 10282 and len(records) == 22247
        complete_headers = all(row["header_status"] == "parsed" for row in record_rows)
        complete_assessment = all(is_resolved(row) for row in record_rows)
        summary = {
            "schema_version": 1, "export_version": EXPORT_VERSION, "qc_version": QC_VERSION,
            "dataset": "MIMIC-III Waveform Database Matched Subset", "dataset_version": "1.0",
            "dataset_source": SOURCE_PAGE, "license": "ODbL-1.0", "base_commit": base_commit,
            "scope": "All subjects in public RECORDS and all numerics records in public RECORDS-numerics; NOT all MIMIC-III clinical patients or admissions",
            "scope_status": "complete_public_index_census" if standard_scope else "nonstandard_index_sizes_require_scope_review",
            "expected_documented_counts": {"subjects": 10282, "numeric_records": 22247},
            "indexed_all_monitor_subjects": len(subjects), "indexed_numeric_records": len(records),
            "indexed_numeric_subjects": sum(bool(row["numeric_record_count"]) for row in patients), "subjects_without_numeric_record_count": len(no_numeric),
            "subjects_without_numeric_record": no_numeric,
            "every_indexed_subject_exported": len(patients) == len(subjects),
            "every_indexed_numeric_record_exported": len(record_rows) == len(records),
            "complete_header_parse": complete_headers, "complete_current_sample_assessment": complete_assessment,
            "full_documented_public_signal_census_complete": standard_scope and complete_headers and complete_assessment,
            "clinical_cohort_ascertainment_complete": False,
            "header_present_records": sum(row["header_present"] for row in record_rows),
            "header_status_counts": dict(sorted(Counter(row["header_status"] for row in record_rows).items())),
            "spo2_advertised_header_records": sum(row.get("spo2_channel_count", 0) > 0 for row in record_rows),
            "spo2_header_status_counts": dict(sorted(Counter(row.get("spo2_channel_status", UNKNOWN) for row in record_rows).items())),
            "checkpoint_present_records": sum(row["checkpoint_present"] for row in record_rows),
            "checkpoint_validation_counts": dict(sorted(Counter(row["checkpoint_validation_status"] for row in record_rows).items())),
            "checkpoint_header_hash_verification_counts": dict(sorted(Counter(row["checkpoint_header_hash_status"] for row in record_rows).items())),
            "sample_audit_status_counts": dict(sorted(Counter(row["sample_audit_status"] for row in record_rows).items())),
            "sample_signal_status_counts": dict(sorted(Counter(row["sample_qc_status"] for row in record_rows).items())),
            "actual_binary_qc_records": len(decoded),
            "actual_binary_qc_samples_record_sum": sum(row["n_samples"] for row in decoded),
            "valid_spo2_samples_record_sum": sum(row["valid_samples"] for row in decoded),
            "max_samples_per_decoded_record": max((row["n_samples"] for row in decoded), default=None),
            "verified_data_bytes_record_sum": sum(row["data_bytes"] for row in decoded),
            "max_verified_data_bytes_per_record": max((row["data_bytes"] for row in decoded), default=None),
            "nominal_spo2_data_bytes_expected_parsed_headers_record_sum": sum(row.get("spo2_data_bytes_expected") or 0 for row in record_rows),
            "patient_signal_status_counts": dict(sorted(Counter(row["signal_candidate_status"] for row in patients).items())),
            "signal_candidate_subjects": len(candidates), "multiday_signal_candidate_subjects": len(multiday),
            "strict_multiday_signal_candidate_subjects": sum(row["strict_multiday_signal_candidate_status"] == "eligible" for row in patients),
            "subjects_with_known_nominal_overlap": sum(row["overlapping_nominal_records"] is True for row in patients),
            "recording_day_counts": dict(sorted(day_counter.items())),
            "window_counts": dict(sorted(windows_counter.items())),
            "candidate_counts_by_cadence": {
                tier: {
                    "decoded_records": sum(row["cadence_tier"] == tier for row in decoded),
                    "signal_candidate_subjects": sum(row[prefix + "_signal_candidate_status"] == "eligible" for row in patients),
                    "multiday_candidate_subjects": sum(row[prefix + "_multiday_signal_candidate_status"] == "eligible" for row in patients),
                    "strict_multiday_candidate_subjects": sum(row[prefix + "_strict_multiday_signal_candidate_status"] == "eligible" for row in patients),
                } for tier, prefix in TIERS
            },
            "metric_interpretation": {
                "record_sums": "Per-record audit workloads and findings; not unique patient-time totals. Overlapping records and shared files are not deduplicated or merged.",
                "verified_maxima": "Maximum within a single current verified record; lower bounds while any applicable records remain unresolved.",
                "candidate_lists": "One row per subject; signal sufficiency only. Multiday membership requires at least two qualified recording days in one individual record.",
                "unknown": "Missing, stale, mismatched or failed evidence never becomes a negative eligibility result.",
                "day_origin": "24-hour intervals from each recording start; not hospital admission, ICU entry, or calendar midnight.",
                "header_evidence": "Advertised channel presence is counted separately from sample-verified sufficiency.",
                "entropy_estimation": "No sample entropy or template-match counts have been computed; continuity and nonconstant values do not prove a finite, reliable or clinically useful estimator.",
            },
            "rules": RULES, **READINESS,
            "source_indexes": source_hashes,
            "current_header_set_sha256": header_set_hasher.hexdigest(),
            "checkpoint_set_sha256": checkpoint_set_hasher.hexdigest(),
            "data_outputs": output_info,
        }
        write_json(staging / "summary.json", summary)
        manifest_outputs = {**output_info, "summary.json": {"sha256": file_sha256(staging / "summary.json"), "bytes": (staging / "summary.json").stat().st_size}}
        code_sources = {}
        for name in ("mimic3_spo2_export_log.py", "mimic3_spo2_inventory.py", "mimic3_spo2_qc.py"):
            source = Path(__file__).with_name(name)
            code_sources["scripts/" + name] = file_sha256(source)
        manifest = {
            "schema_version": 1, "export_version": EXPORT_VERSION, "qc_version": QC_VERSION,
            "base_commit": base_commit, "source_indexes": source_hashes,
            "source_code_sha256": code_sources, "outputs": manifest_outputs,
            "header_set_sha256": header_set_hasher.hexdigest(), "checkpoint_set_sha256": checkpoint_set_hasher.hexdigest(),
            "set_digest_definition": "SHA256 of sorted index records encoded as record_path + TAB + source-file SHA256 (or None if absent) + LF",
            "checkpoint_validation_counts": summary["checkpoint_validation_counts"],
            "checkpoint_header_hash_verification_counts": summary["checkpoint_header_hash_verification_counts"],
            "per_record_verification": "record_qc_log.csv.gz includes each current header hash, checkpoint hash/version, recorded header hash, and explicit validation disposition",
            "snapshot_semantics": "Each source file is read once per record. Acquisition may continue concurrently; this manifest describes exactly the files read by this export.",
            "self_hash": "SHA256SUMS.txt includes export_manifest.json; the checksum list does not hash itself.",
        }
        write_json(staging / "export_manifest.json", manifest)
        final_names = sorted([*data_files, "summary.json", "export_manifest.json"])
        (staging / "SHA256SUMS.txt").write_text("".join(f"{file_sha256(staging / name)}  {name}\n" for name in final_names))
        for name in [*final_names, "SHA256SUMS.txt"]:
            os.replace(staging / name, out / name)
        # Retire only the legacy filename owned by this exporter, after the
        # compressed replacement and its manifest have been saved successfully.
        (out / "record_qc_log.csv").unlink(missing_ok=True)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", required=True, type=Path)
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parents[1] / "research/mimic3-spo2-eligibility")
    parser.add_argument("--base-commit", default=BASE_COMMIT)
    args = parser.parse_args()
    result = export(args.cache, args.out, args.base_commit)
    print(json.dumps({key: result[key] for key in (
        "qc_version", "indexed_all_monitor_subjects", "indexed_numeric_records",
        "header_present_records", "actual_binary_qc_records", "checkpoint_validation_counts",
        "signal_candidate_subjects", "multiday_signal_candidate_subjects",
        "full_documented_public_signal_census_complete", "clinical_cohort_ascertainment_complete",
    )}, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
