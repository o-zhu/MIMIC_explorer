#!/usr/bin/env python3
"""Reproducible public MIMIC-III matched NUMERICS header census.

Headers establish channel/cadence/nominal duration only. They never establish
sample validity, hospital admission alignment, or clinical event eligibility.
No clinical tables or binary waveform/numerics files are downloaded here.
"""
from __future__ import annotations
import argparse
import concurrent.futures as futures
import csv
import datetime as dt
import hashlib
from email.utils import parsedate_to_datetime
import json
import math
import os
from pathlib import Path
import re
import threading
import time
from collections import Counter

SOURCE = "https://physionet.org/files/mimic3wdb-matched/1.0/"
SOURCE_PAGE = "https://physionet.org/content/mimic3wdb-matched/1.0/"
VERSION = "1.0"
FORMAT_RE = re.compile(r"^(\d+)(?:x(\d+))?(?::(-?\d+))?(?:\+(\d+))?$")
GAIN_RE = re.compile(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(?:\((-?\d+)\))?(?:/(.*))?$")
RECORD_RE = re.compile(r"^p\d{2}/p(\d{6})/p\d{6}-\d{4}-\d{2}-\d{2}-\d{2}-\d{2}n$")
FIELDS = [
    "subject_id", "record_path", "header_url", "header_status", "header_error",
    "header_sha256", "header_bytes", "record_name", "n_signals", "fs_hz",
    "fs_token", "sample_period_seconds", "n_samples", "nominal_duration_seconds",
    "surrogate_start", "surrogate_end_exclusive", "location",
    "spo2_channel_count", "spo2_channel_status", "spo2_signal_indices",
    "spo2_signal_names", "spo2_units", "spo2_data_files",
    "all_data_bytes_expected", "spo2_data_bytes_expected", "data_files_json",
    "spo2_signals_json", "sample_qc_status", "admission_link_status",
    "ventilation_event_status", "recovery_event_status", "analysis_eligibility",
]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_header(text: str, record_path: str) -> dict:
    """Parse explicit single-segment WFDB headers; unsupported schemas fail closed.

    Keeps every signal, including unusual scales/baselines and duplicate SpO2
    channels. The physical conversion is (digital - baseline) / gain. For
    format 16, digital -32768 is missing before physical conversion.
    """
    if not RECORD_RE.fullmatch(record_path):
        raise ValueError("Unexpected numeric record path")
    comments = [x[1:].strip() for x in text.splitlines() if x.lstrip().startswith("#")]
    lines = [x.strip() for x in text.splitlines() if x.strip() and not x.lstrip().startswith("#")]
    if not lines:
        raise ValueError("Empty header")
    lead = lines[0].split()
    if len(lead) < 6:
        raise ValueError("Header lacks explicit recording length or surrogate date/time")
    if "/" in lead[0]:
        raise ValueError("Multi-segment numeric header requires WFDB segment expansion")
    if lead[0] != record_path.rsplit("/", 1)[1]:
        raise ValueError("Record name/path mismatch")
    nsignals, nsamples = int(lead[1]), int(lead[3])
    fs = float(lead[2].split("/")[0])
    if not math.isfinite(fs) or fs <= 0 or nsignals < 1 or nsamples < 0:
        raise ValueError("Invalid sampling dimensions")
    period = 1.0 / fs
    for canonical in [1.0, 60.0]:
        if math.isclose(period, canonical, rel_tol=1e-9, abs_tol=1e-9):
            period = canonical
    if len(lines) != nsignals + 1:
        raise ValueError(f"Declared {nsignals} signals but found {len(lines)-1}")
    date = dt.datetime.strptime(lead[5], "%d/%m/%Y").date()
    clock = dt.time.fromisoformat(lead[4])
    start = dt.datetime.combine(date, clock)
    signals = []
    for index, line in enumerate(lines[1:]):
        tokens = line.split(maxsplit=8)
        if len(tokens) < 9:
            raise ValueError("Signal lacks explicit ADC fields/description")
        fmt = FORMAT_RE.fullmatch(tokens[1])
        scale = GAIN_RE.fullmatch(tokens[2])
        if not fmt or not scale:
            raise ValueError("Unsupported signal format or gain syntax")
        gain = float(scale[1])
        if not math.isfinite(gain) or gain <= 0:
            raise ValueError("Nonpositive or nonfinite signal gain")
        adc_zero = int(tokens[4])
        filename = tokens[0]
        if filename == "~" or Path(filename).name != filename:
            raise ValueError("Null/unsafe signal file name")
        signals.append({
            "index": index, "file_name": filename, "fmt": int(fmt[1]),
            "samps_per_frame": int(fmt[2] or 1), "skew": int(fmt[3] or 0),
            "byte_offset": int(fmt[4] or 0), "adc_gain": gain,
            "baseline": int(scale[2]) if scale[2] is not None else adc_zero,
            "units": scale[3] or "", "adc_res": int(tokens[3]),
            "adc_zero": adc_zero, "init_value": int(tokens[5]),
            "checksum": int(tokens[6]), "block_size": int(tokens[7]),
            "sig_name": tokens[8],
        })
    spo2 = [s for s in signals if re.sub(r"[^A-Z0-9]", "", s["sig_name"].upper()) == "SPO2"]
    good_units = all(s["units"].strip().lower() in {"%", "percent"} for s in spo2)
    if not spo2:
        channel_status = "absent"
    elif len(spo2) > 1:
        channel_status = "multiple_requires_resolution"
    elif not good_units:
        channel_status = "units_require_review"
    else:
        channel_status = "single_percent_channel"
    groups = {}
    bytes_per_sample = {8: 1, 16: 2, 24: 3, 32: 4, 61: 2, 80: 1, 160: 2}
    for s in signals:
        groups.setdefault(s["file_name"], []).append(s)
    files = []
    for filename, group in groups.items():
        fmts = {s["fmt"] for s in group}
        offsets = {s["byte_offset"] for s in group}
        frames = sum(s["samps_per_frame"] for s in group)
        expected = None
        if len(fmts) == len(offsets) == 1 and next(iter(fmts)) in bytes_per_sample:
            expected = next(iter(offsets)) + nsamples * frames * bytes_per_sample[next(iter(fmts))]
        files.append({
            "file_name": filename, "signal_indices": [s["index"] for s in group],
            "formats": sorted(fmts), "samples_per_frame": frames,
            "expected_bytes": expected,
            "contains_spo2": any(s in spo2 for s in group),
            "url": SOURCE + record_path.rsplit("/", 1)[0] + "/" + filename,
        })
    def total_bytes(selected):
        return sum(f["expected_bytes"] for f in selected) if all(f["expected_bytes"] is not None for f in selected) else None
    return {
        "subject_id": int(RECORD_RE.fullmatch(record_path)[1]),
        "record_path": record_path, "header_url": SOURCE + record_path + ".hea",
        "record_name": lead[0], "n_signals": nsignals, "fs_hz": fs,
        "fs_token": lead[2], "sample_period_seconds": period, "n_samples": nsamples,
        "nominal_duration_seconds": nsamples * period,
        "surrogate_start": start.isoformat(),
        "surrogate_end_exclusive": (start + dt.timedelta(seconds=nsamples*period)).isoformat(),
        "location": ";".join(c.partition(":")[2].strip() for c in comments if c.lower().startswith("location:")),
        "spo2_channel_count": len(spo2), "spo2_channel_status": channel_status,
        "spo2_signal_indices": [s["index"] for s in spo2],
        "spo2_signal_names": [s["sig_name"] for s in spo2],
        "spo2_units": [s["units"] for s in spo2],
        "spo2_data_files": list(dict.fromkeys(s["file_name"] for s in spo2)),
        "all_data_bytes_expected": total_bytes(files),
        "spo2_data_bytes_expected": total_bytes([f for f in files if f["contains_spo2"]]),
        "data_files": files, "signals": signals,
    }


def empty_row(record_path: str) -> dict:
    return {
        "subject_id": int(record_path.split("/")[1][1:]), "record_path": record_path,
        "header_url": SOURCE + record_path + ".hea", "header_status": "not_attempted",
        "header_error": "", "sample_qc_status": "not_evaluated",
        "admission_link_status": "unknown_requires_clinical_tables",
        "ventilation_event_status": "unknown_requires_clinical_tables",
        "recovery_event_status": "unknown_requires_clinical_tables",
        "analysis_eligibility": "unknown",
    }


def write_csv(path: Path, records: list[str], rows: dict[str, dict]):
    temporary = path.with_suffix(path.suffix + ".tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    with temporary.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        for rec in records:
            row = dict(rows.get(rec, empty_row(rec)))
            signals = row.pop("signals", [])
            row["spo2_signals_json"] = [s for s in signals if s["index"] in row.get("spo2_signal_indices", [])]
            row["data_files_json"] = row.pop("data_files", None)
            for key, value in row.items():
                if isinstance(value, (list, dict)):
                    row[key] = json.dumps(value, separators=(",", ":"), sort_keys=True)
            writer.writerow(row)
    temporary.replace(path)


class Downloader:
    def __init__(self, cache: Path, workers: int, min_interval: float, cache_only: bool = False):
        import httpx
        self.client = httpx.Client(timeout=httpx.Timeout(40, connect=15), follow_redirects=True,
            limits=httpx.Limits(max_connections=workers, max_keepalive_connections=workers),
            headers={"User-Agent": "MIMIC-III-SpO2-public-header-census/1.0 (research; cached bounded requests)"})
        self.cache = cache
        self.cache_only = cache_only
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.last_request = 0.0
        self.min_interval = min_interval
        self.network_bytes = 0
        self.network_requests = 0
        self.stop_reason = ""

    def check_shared_cooldown(self):
        cooldown_path = self.cache / "source_cooldown.json"
        if cooldown_path.exists():
            try:
                cooldown = json.loads(cooldown_path.read_text())
                blocked = (cooldown.get("status") not in {"clear", None}
                           or (cooldown.get("blocked_until_epoch") or 0) > time.time())
            except (ValueError, OSError):
                blocked = True  # A partially written shared guard must fail closed.
            if blocked:
                self.stop_reason = "Shared source cooldown is active"
                self.stop.set()
        if self.stop.is_set():
            raise RuntimeError("Not requested after source rate/access stop")

    def get(self, relative: str):
        path = self.cache / relative
        if path.exists():
            return path.read_bytes()
        if self.cache_only:
            raise RuntimeError("Cache-only run: header not downloaded")
        self.check_shared_cooldown()
        for attempt in range(3):
            with self.lock:
                delay = max(0, self.last_request + self.min_interval - time.monotonic())
                if delay:
                    time.sleep(delay)
                self.last_request = time.monotonic()
            self.check_shared_cooldown()
            try:
                response = self.client.get(SOURCE + relative)
                with self.lock:
                    self.network_requests += 1
                    self.network_bytes += len(response.content)
                if response.status_code in (401, 403, 429) or (response.status_code == 503 and response.headers.get("Retry-After")):
                    self.stop_reason = f"HTTP {response.status_code}; retry-after={response.headers.get('Retry-After','unspecified')}"
                    diagnostic = {
                        "utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                        "relative_path": relative, "status": response.status_code,
                        "headers": {k:v for k,v in response.headers.items() if k.lower() in {"retry-after","date","server","content-type","x-ratelimit-remaining","x-ratelimit-reset","ratelimit-reset","ratelimit-remaining"}},
                        "body_prefix": response.text[:2000],
                        "action": "Stopped all new requests; inspect Retry-After before any retry",
                    }
                    (self.cache / "source_response_stop.json").write_text(json.dumps(diagnostic,indent=2)+"\n")
                    now = dt.datetime.now(dt.timezone.utc)
                    retry = response.headers.get("Retry-After", "")
                    next_allowed = None
                    if response.status_code in (429, 503):
                        try:
                            next_allowed = now + dt.timedelta(seconds=max(120, float(retry)))
                        except ValueError:
                            try:
                                next_allowed = max(now + dt.timedelta(seconds=120), parsedate_to_datetime(retry))
                            except (TypeError, ValueError):
                                next_allowed = now + dt.timedelta(seconds=120)
                    cooldown = {"status":"paused", "utc":now.isoformat(), "http_status":response.status_code,
                                "retry_after":retry or None, "next_allowed_utc":next_allowed.isoformat() if next_allowed else None,
                                "blocked_until_epoch":next_allowed.timestamp() if next_allowed else None,
                                "reason":"Source response stopped new requests; normal same-host retry only after cooldown"}
                    (self.cache / "source_cooldown.json").write_text(json.dumps(cooldown,indent=2)+"\n")
                    self.stop.set()
                    raise RuntimeError(self.stop_reason)
                if response.status_code >= 500 and attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                response.raise_for_status()
                data = response.content
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(path.suffix + f".{threading.get_ident()}.tmp")
                tmp.write_bytes(data)
                tmp.replace(path)
                return data
            except Exception:
                if self.stop.is_set() or attempt == 2:
                    raise
                time.sleep(2 ** attempt)
        raise RuntimeError("Download attempts exhausted")

    def inspect(self, record: str) -> dict:
        row = empty_row(record)
        try:
            data = self.get(record + ".hea")
            row.update(header_sha256=sha256(data), header_bytes=len(data))
            row.update(parse_header(data.decode("ascii"), record))
            row["header_status"] = "parsed"
        except Exception as exc:
            row["header_status"] = "not_attempted_source_stopped" if self.stop.is_set() else ("not_attempted_cache_only" if self.cache_only and not (self.cache / (record+".hea")).exists() else "failed")
            row["header_error"] = type(exc).__name__ + ": " + str(exc)[:400]
        return row


def summarize(rows: dict[str, dict]) -> dict:
    parsed = [r for r in rows.values() if r.get("header_status") == "parsed"]
    return {
        "records_processed": len(rows),
        "header_status_counts": dict(Counter(r["header_status"] for r in rows.values())),
        "cadence_record_counts": dict(Counter(str(r["sample_period_seconds"]) for r in parsed)),
        "spo2_channel_status_counts": dict(Counter(r["spo2_channel_status"] for r in parsed)),
        "all_data_bytes_expected": sum(r.get("all_data_bytes_expected") or 0 for r in parsed),
        "spo2_data_bytes_expected": sum(r.get("spo2_data_bytes_expected") or 0 for r in parsed),
        "records_nominal_at_least_48h_with_spo2": sum(r["nominal_duration_seconds"] >= 172800 and r["spo2_channel_count"] > 0 for r in parsed),
        "subjects_with_spo2_in_header": len({r["subject_id"] for r in parsed if r["spo2_channel_count"] > 0}),
    }


def cross_validate_cached_headers(cache: Path, records: list[str], limit: int) -> dict:
    """Offline comparison against WFDB's independent header implementation."""
    import wfdb
    checked, failures = [], []
    fields = {"file_name":"file_name", "fmt":"fmt", "samps_per_frame":"samps_per_frame",
              "skew":"skew", "byte_offset":"byte_offset", "adc_gain":"adc_gain",
              "baseline":"baseline", "units":"units", "adc_res":"adc_res",
              "adc_zero":"adc_zero", "init_value":"init_value", "checksum":"checksum",
              "block_size":"block_size", "sig_name":"sig_name"}
    for record in records:
        path=cache/(record+".hea")
        if not path.exists():
            continue
        data=path.read_bytes()
        try:
            ours=parse_header(data.decode("ascii"),record)
            official=wfdb.rdheader(str(path.with_suffix("")))
            assert ours["n_signals"]==official.n_sig
            assert ours["n_samples"]==official.sig_len
            assert math.isclose(ours["fs_hz"], official.fs, abs_tol=1e-12)
            assert ours["surrogate_start"]==official.base_datetime.isoformat()
            for index, signal in enumerate(ours["signals"]):
                for our_field,wfdb_field in fields.items():
                    expected=getattr(official,wfdb_field)[index]
                    actual=signal[our_field]
                    if our_field=="fmt":expected=int(expected)
                    if expected is None and our_field in {"skew","byte_offset"}:expected=0
                    if expected is None and our_field=="samps_per_frame":expected=1
                    if our_field=="adc_gain":assert math.isclose(actual,expected,rel_tol=1e-12)
                    else:assert actual==expected, (index,our_field,actual,expected)
            checked.append({"record_path":record,"header_sha256":sha256(data),"signals":ours["n_signals"]})
        except Exception as exc:
            failures.append({"record_path":record,"error":type(exc).__name__+":"+str(exc)})
        if len(checked)+len(failures)>=limit:
            break
    return {"scope":"real cached public headers only; no binary samples or clinical outcomes",
            "wfdb_version":wfdb.__version__,"normalization":"WFDB absent skew/byte_offset None normalized to0; absent samps_per_frame None normalized to1", "requested_headers":limit,"matched_headers":len(checked),
            "failed_headers":len(failures),"signal_descriptors_matched":sum(x["signals"] for x in checked),
            "verified_fields":["n_signals","n_samples","fs_hz","surrogate_start"]+list(fields),
            "checked":checked,"failures":failures}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--cache-only", action="store_true", help="Rebuild an inventory without issuing any network request")
    parser.add_argument("--wfdb-validation-limit", type=int, default=0, help="Optionally compare this many cached real headers with installed wfdb, offline")
    parser.add_argument("--min-request-interval", type=float, default=0.5,
                        help="Global spacing between new requests; default0.5 caps at2 requests/s")
    args = parser.parse_args()
    if args.wfdb_validation_limit < 0:
        parser.error("wfdb-validation-limit must be nonnegative")
    if not 1 <= args.workers <= 8 or args.min_request_interval < 0.05:
        parser.error("workers must be 1..8 and min-request-interval >= 0.05")
    args.cache.mkdir(parents=True, exist_ok=True)
    args.out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc).isoformat()
    downloader = Downloader(args.cache, args.workers, args.min_request_interval, args.cache_only)
    index = downloader.get("RECORDS-numerics")
    all_index = downloader.get("RECORDS")
    records = [x.strip() for x in index.decode("ascii").splitlines() if x.strip()]
    if len(records) != len(set(records)) or not all(RECORD_RE.fullmatch(x) for x in records):
        raise ValueError("Duplicate or malformed numeric record index")
    all_subjects = {int(x.split("/")[1][1:]) for x in all_index.decode("ascii").splitlines() if x.strip()}
    numeric_subjects = {int(x.split("/")[1][1:]) for x in records}
    rows = {}
    log_path = args.cache / "header_progress.jsonl"
    initial_time = time.monotonic()
    with log_path.open("w") as log, futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        pending = {pool.submit(downloader.inspect, rec): rec for rec in records}
        for job in futures.as_completed(pending):
            row = job.result()
            rows[row["record_path"]] = row
            log.write(json.dumps(row, separators=(",", ":")) + "\n")
            if len(rows) % 100 == 0:
                log.flush()
                progress = summarize(rows)
                progress["elapsed_seconds"] = round(time.monotonic() - initial_time, 1)
                (args.cache / "header_progress.json").write_text(json.dumps(progress, indent=2)+"\n")
                print(json.dumps(progress), flush=True)
            if len(rows) % 500 == 0:
                write_csv(args.out / "record_inventory.csv", records, rows)
    history = {}
    for name in ["inventory_first_pass_manifest.json", "source_probe.json", "header_stop_checkpoint.json"]:
        historical = args.cache/name
        if historical.exists():
            history[name] = json.loads(historical.read_text())
    if args.cache_only:
        prior_errors = {x["record_path"]:x["error"] for x in history.get("header_stop_checkpoint.json",{}).get("current_pass_errors",[])}
        for record, error in prior_errors.items():
            if record in rows and rows[record]["header_status"] == "not_attempted_cache_only":
                rows[record]["header_status"] = "unresolved_previous_source_error"
                rows[record]["header_error"] = error
    write_csv(args.out / "record_inventory.csv", records, rows)
    validation = cross_validate_cached_headers(args.cache, records, args.wfdb_validation_limit) if args.wfdb_validation_limit else None
    if validation:
        (args.out/"inventory_header_validation.json").write_text(json.dumps(validation,indent=2)+"\n")
    manifest = {
        "schema_version": 1, "dataset": "MIMIC-III Waveform Database Matched Subset",
        "version": VERSION, "source": SOURCE_PAGE, "license": "ODbL-1.0",
        "base_commit": "fa04f4c23ace7b7838edb261a8296a61687102ef",
        "started_utc": started, "completed_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "records_numerics_sha256": sha256(index), "records_sha256": sha256(all_index),
        "indexed_numeric_records": len(records), "indexed_numeric_subjects": len(numeric_subjects),
        "indexed_all_monitor_subjects": len(all_subjects),
        "subjects_without_numeric_record": sorted(all_subjects - numeric_subjects),
        "documented_all_monitor_subjects": 10282, "documented_numeric_records": 22247,
        "complete_header_parse": all(r["header_status"] == "parsed" for r in rows.values()) and len(rows) == len(records),
        "header_scope": "Full public RECORDS-numerics index enumerated; only rows marked parsed have inspected headers, remaining rows are explicitly unresolved; no clinical tables or binary samples in this inventory",
        "eligibility_scope": "All actual sample, admission-day, ventilation and recovery eligibility remains unknown from headers alone",
        "surrogate_end_convention": "Exclusive nominal end = header start + n_samples * canonical sample period; minute/second periods snapped within 1e-9 relative tolerance",
        "bytes_note": "Expected bytes inferred from uncompressed WFDB layout; shared file repeated across records is not deduplicated; not an HTTP Content-Length measurement",
        "workers": args.workers, "min_request_interval_seconds": args.min_request_interval, "cache_only": args.cache_only,
        "network_requests": downloader.network_requests, "network_bytes": downloader.network_bytes,
        "stop_reason": downloader.stop_reason, **summarize(rows),
        "record_inventory_sha256": sha256((args.out / "record_inventory.csv").read_bytes()),
        "validation_summary": {k:v for k,v in validation.items() if k not in {"checked","failures"}} if validation else None,
        "source_attempt_history": {
            "first_pass": {k:v for k,v in history.get("inventory_first_pass_manifest.json",{}).items() if k in {"started_utc","completed_utc","network_requests","network_bytes","stop_reason","header_status_counts","workers","min_request_interval_seconds"}},
            "standard_same_host_probe": history.get("source_probe.json"),
            "last_local_stop": history.get("header_stop_checkpoint.json"),
        },
        "script_sha256": sha256(Path(__file__).read_bytes()),
    }
    (args.out / "inventory_manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True)+"\n")
    print(json.dumps(manifest, indent=2), flush=True)
    downloader.client.close()


if __name__ == "__main__":
    main()
