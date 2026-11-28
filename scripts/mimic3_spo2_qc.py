#!/usr/bin/env python3
"""Audit actual open MIMIC-III SpO2 samples, without retaining whole dat files.

This is signal eligibility, not clinical cohort ascertainment. All sampling
thresholds are an explicit research design; see research/mimic3-spo2-eligibility.
Run after/during mimic3_spo2_inventory.py. Checkpoints make acquisition resumable.
"""
from __future__ import annotations
import argparse
import concurrent.futures as futures
import csv
import datetime as dt
import email.utils
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
from collections import Counter, defaultdict

import numpy as np
from mimic3_spo2_inventory import parse_header, SOURCE

QC_VERSION = "2026-11-27.2"
RULES = {
    "version": QC_VERSION,
    "1hz_30min": {"period_seconds": 1, "samples": 1800},
    "1min_6h": {"period_seconds": 60, "samples": 360},
    "valid_range": "0 < physical SpO2 <= 100 percent; upper rounding tolerance 1e-6",
    "missing": "format-16 digital -32768, checked before calibration",
    "windows": "nonoverlapping full windows packed globally from each uninterrupted valid run; crossing recording-day boundaries are retained for signal/event eligibility",
    "daily_windows": "only globally packed windows fully contained in a 24-hour recording day count toward that day's eligibility; this is conservative near boundaries",
    "strict_daily_profile": "at least 18 valid hours, at least 3 valid hours in each 6-hour block, at least 4 variable 1-Hz windows or 2 variable minute-tier windows, and variable window starts in at least 2 distinct 6-hour blocks",
    "constant_windows": "continuity sufficient; relative-SD entropy not eligible when no digital variation",
    "gaps": "never interpolated, filled, or concatenated",
    "day_origin": "recording start; NOT admission or ICU entry",
    "clinical_eligibility": "unknown until authorized temporal clinical linkage",
}


def iso(start, seconds):
    return (start + dt.timedelta(seconds=float(seconds))).isoformat()


def runs(mask):
    """Half-open index pairs, preserving missing intervals as real time."""
    edges = np.diff(np.r_[False, np.asarray(mask, dtype=bool), False].astype(np.int8))
    return list(zip(np.flatnonzero(edges == 1).tolist(), np.flatnonzero(edges == -1).tolist()))


def longest(mask):
    return max((b-a for a, b in runs(mask)), default=0)


def fixed_tier(period):
    if math.isclose(period, 1, abs_tol=1e-8):
        return "1hz_30min", 1800
    if math.isclose(period, 60, abs_tol=1e-7):
        return "1min_6h", 360
    return None, None


def audit_samples(digital, header, signal):
    """Pure numeric QC; synthetic fixtures can exercise all temporal edge cases."""
    period = header["sample_period_seconds"]
    tier, width = fixed_tier(period)
    if tier is None:
        raise ValueError("Unsupported cadence")
    start = dt.datetime.fromisoformat(header["surrogate_start"])
    digital = np.asarray(digital)
    x = (digital.astype(np.float64) - signal["baseline"]) / signal["adc_gain"]
    observed = digital != -32768
    valid = observed & np.isfinite(x) & (x > 0) & (x <= 100.000001)
    n = len(x)
    result = {
        "cadence_tier": tier, "sample_period_seconds": period,
        "n_samples": n, "observed_samples": int(observed.sum()),
        "valid_samples": int(valid.sum()), "missing_samples": int((~observed).sum()),
        "out_of_range_samples": int((observed & ~valid).sum()),
        "valid_fraction": float(valid.mean()) if n else 0,
        "longest_valid_run_seconds": longest(valid) * period,
        "longest_missing_or_invalid_gap_seconds": longest(~valid) * period,
        "low_spo2_under_50_samples": int((valid & (x < 50)).sum()),
        "at_100_samples": int((valid & np.isclose(x, 100, atol=1e-6, rtol=0)).sum()),
    }
    result["longest_same_value_run_seconds"] = max(
        (b-a+1 for a, b in runs(valid[:-1] & valid[1:] & (digital[:-1] == digital[1:]))),
        default=int(valid.any()),
    ) * period
    windows, days = [], []
    samples_per_day = int(round(86400 / period))
    contained_windows = defaultdict(list)
    # A recording-day boundary is not a signal gap. Pack windows before day
    # aggregation so an uninterrupted event-analysis window can straddle it.
    for a, b in runs(valid):
        for wleft in range(a, b-width+1, width):
            wright = wleft+width
            wd = digital[wleft:wright]
            wx = x[wleft:wright]
            varied = bool(np.any(wd != wd[0]))
            first_day = wleft//samples_per_day+1
            last_day = (wright-1)//samples_per_day+1
            window = {
                "window_id": f"{header['record_path']}:{wleft}:{width}",
                "subject_id": header["subject_id"], "record_path": header["record_path"],
                "cadence_tier": tier, "record_day": first_day, "record_day_end": last_day,
                "start_time": iso(start, wleft*period),
                "end_time": iso(start, wright*period),
                "sample_start_index": wleft, "sample_count": width,
                "sample_period_seconds": period, "valid_fraction": 1.0,
                "sample_qc_status": "eligible" if varied else "ineligible",
                "continuity_status": "eligible",
                "reason_codes": "" if varied else "constant_window_relative_sd_undefined",
                "mean_spo2": float(wx.mean()), "sd_spo2": float(wx.std(ddof=0)),
                "distinct_digital_values": int(len(np.unique(wd))),
                "fraction_at_100": float(np.isclose(wx, 100, atol=1e-6, rtol=0).mean()),
                "fraction_below_50": float((wx<50).mean()),
                "adjacent_repeat_fraction": float((wd[1:] == wd[:-1]).mean()),
            }
            windows.append(window)
            if first_day == last_day:
                contained_windows[first_day].append(window)
    for day0, left in enumerate(range(0, n, samples_per_day)):
        right = min(left+samples_per_day, n)
        day_mask = valid[left:right]
        day_windows = contained_windows[day0+1]
        variable_windows = [w for w in day_windows if w["sample_qc_status"] == "eligible"]
        eligible_count = len(variable_windows)
        continuity_count = len(day_windows)
        contributing_blocks = {
            int((w["sample_start_index"]-left)*period//21600) for w in variable_windows
        }
        day_valid = int(day_mask.sum())
        # Coverage is relative to a FULL day even for a final partial record day.
        block_counts = [int(day_mask[int(i*21600/period):int((i+1)*21600/period)].sum()) for i in range(4)]
        strict = (day_valid*period >= 18*3600 and all(c*period >= 3*3600 for c in block_counts)
                  and eligible_count >= (4 if tier=="1hz_30min" else 2)
                  and len(contributing_blocks) >= 2)
        days.append({
            "subject_id": header["subject_id"], "record_path": header["record_path"],
            "cadence_tier": tier, "record_day": day0+1,
            "start_time": iso(start, left*period), "end_time": iso(start, right*period),
            "observed_record_seconds": (right-left)*period,
            "valid_seconds": day_valid*period,
            "valid_fraction_of_full_24h_day": day_valid/samples_per_day,
            "valid_seconds_by_six_hour_block": ";".join(str(int(c*period)) for c in block_counts),
            "longest_valid_run_seconds": longest(day_mask)*period,
            "continuity_window_count": continuity_count,
            "eligible_variable_window_count": eligible_count,
            "eligible_window_start_blocks": len(contributing_blocks),
            "minimum_day_signal_status": "eligible" if eligible_count else "ineligible",
            "strict_daily_profile_status": "eligible" if strict else "ineligible",
            "admission_day_status": "unknown_clinical_linkage_required",
        })
    result.update(
        continuity_window_count=len(windows),
        eligible_variable_window_count=sum(w["sample_qc_status"] == "eligible" for w in windows),
        crossing_record_day_window_count=sum(w["record_day"] != w["record_day_end"] for w in windows),
        minimum_eligible_recording_days=sum(x["minimum_day_signal_status"]=="eligible" for x in days),
        strict_eligible_recording_days=sum(x["strict_daily_profile_status"]=="eligible" for x in days),
    )
    result["signal_status"] = "eligible" if result["eligible_variable_window_count"] else "ineligible"
    result["reason_codes"] = "" if result["signal_status"] == "eligible" else (
        "constant_windows_relative_sd_undefined" if result["continuity_window_count"] else "no_uninterrupted_window_of_required_length")
    return result, days, windows


def atomic_gzip_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix+".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(obj, f, separators=(",", ":"), allow_nan=False)
    os.replace(tmp, path)


def atomic_json(path, obj):
    """Atomic cross-process state publication; readers never see partial JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name+".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


class Auditor:
    def __init__(self, cache, min_request_interval=1.0):
        self.cache = cache
        self.stop = threading.Event()
        self.local = threading.local()
        self.request_lock = threading.Lock()
        self.next_request = 0.0
        self.min_request_interval = min_request_interval

    def session(self):
        import requests
        if not hasattr(self.local, "session"):
            self.local.session = requests.Session()
            self.local.session.headers.update({"User-Agent": "MIMIC-explorer-research-audit/1.0", "Accept-Encoding": "identity"})
        return self.local.session

    def checkpoint(self, path):
        return self.cache / "sample-qc" / (path+".json.gz")

    def completed(self, path):
        dest = self.checkpoint(path)
        if not dest.exists():
            return False
        try:
            with gzip.open(dest, "rt") as f:
                obj = json.load(f)
            header_path = self.cache / (path+".hea")
            return (obj.get("qc_version")==QC_VERSION
                    and obj.get("status") in {"decoded", "excluded_by_header"}
                    and obj.get("record_path")==path
                    and header_path.exists()
                    and obj.get("header_sha256")==hashlib.sha256(header_path.read_bytes()).hexdigest())
        except (ValueError, OSError):
            return False

    def check_source_state(self):
        if self.stop.is_set():
            raise RuntimeError("acquisition_halted")
        cooldown = self.cache / "source_cooldown.json"
        if cooldown.exists():
            try:
                state = json.loads(cooldown.read_text())
                allowed = state.get("status") in {"clear", None} and state.get("blocked_until_epoch", 0) <= time.time()
            except (ValueError, OSError, TypeError):
                allowed = False
            if not allowed:
                self.stop.set()
                raise RuntimeError("shared_source_cooldown_active_or_unreadable")

    def acquire(self, url, expected, dest):
        if self.stop.is_set():
            raise RuntimeError("acquisition_halted")
        last = None
        for attempt in range(3):
            try:
                with self.request_lock:
                    self.check_source_state()
                    pause = self.next_request - time.monotonic()
                    if pause > 0:
                        time.sleep(pause)
                    self.check_source_state()
                    self.next_request = time.monotonic() + self.min_request_interval
                with self.session().get(url, stream=True, timeout=(20, 120)) as response:
                    retry_after = response.headers.get("Retry-After")
                    if response.status_code in {401, 403, 429} or (response.status_code==503 and retry_after):
                        self.stop.set()
                        state = {"status": "blocked", "http_status": response.status_code,
                                 "retry_after": retry_after,
                                 "url": url, "observed_epoch": time.time(),
                                 "reason": "sample acquisition stopped; explicit cooldown/probe required"}
                        if retry_after:
                            try:
                                state["blocked_until_epoch"] = time.time()+max(0, float(retry_after))
                            except ValueError:
                                try:
                                    state["blocked_until_epoch"] = email.utils.parsedate_to_datetime(retry_after).timestamp()
                                except (ValueError, TypeError, OverflowError):
                                    state["blocked_until_epoch"] = time.time()+120
                        elif response.status_code==429:
                            state["blocked_until_epoch"] = time.time()+120
                        atomic_json(self.cache / "source_cooldown.json", state)
                        raise RuntimeError(f"source_access_or_rate_response_{response.status_code}; retry-after={retry_after or ''}")
                    response.raise_for_status()
                    count = 0
                    hasher = hashlib.sha256()
                    with open(dest, "wb") as f:
                        for chunk in response.iter_content(1024*1024):
                            count += len(chunk)
                            if count > expected:
                                raise ValueError("Data file larger than header dimensions")
                            f.write(chunk)
                            hasher.update(chunk)
                    if count != expected:
                        raise ValueError(f"Data length mismatch: {count} != {expected}")
                    return count, hasher.hexdigest()
            except Exception as exc:
                last = exc
                if self.stop.is_set():
                    break
                if attempt < 2:
                    time.sleep(2**attempt)
        raise last

    def process(self, record):
        base = {"qc_version": QC_VERSION, "record_path": record,
                "subject_id": int(record.split('/')[1][1:]), "status": "unknown",
                "signal_status": "unknown", "clinical_status": "unknown_clinical_tables_unavailable"}
        days, windows, temp_name = [], [], None
        try:
            hbytes = (self.cache/(record+".hea")).read_bytes()
            h = parse_header(hbytes.decode("utf-8"), record)
            base.update(header_sha256=hashlib.sha256(hbytes).hexdigest(),
                        surrogate_start=h["surrogate_start"], surrogate_end_exclusive=h["surrogate_end_exclusive"],
                        n_samples=h["n_samples"], sample_period_seconds=h["sample_period_seconds"],
                        nominal_duration_seconds=h["nominal_duration_seconds"])
            tier, width = fixed_tier(h["sample_period_seconds"])
            base["cadence_tier"] = tier or "other"
            if h["spo2_channel_status"] == "absent":
                base.update(status="excluded_by_header", signal_status="ineligible", reason_codes="no_advertised_spo2_channel")
            elif tier is None:
                base.update(reason_codes="cadence_requires_review")
            elif h["spo2_channel_status"] != "single_percent_channel":
                base.update(reason_codes=h["spo2_channel_status"])
            elif h["n_samples"] < width:
                base.update(status="excluded_by_header", signal_status="ineligible", reason_codes="record_shorter_than_required_window")
            else:
                sig = h["signals"][h["spo2_signal_indices"][0]]
                group = [s for s in h["signals"] if s["file_name"] == sig["file_name"]]
                if any(s["fmt"] != 16 or s["samps_per_frame"] != 1 or s["skew"] != 0 for s in group):
                    raise ValueError("unsupported_binary_encoding_requires_wfdb_review")
                offsets = {s["byte_offset"] for s in group}
                if len(offsets) != 1:
                    raise ValueError("inconsistent_byte_offsets")
                offset = offsets.pop()
                expected = offset+2*len(group)*h["n_samples"]
                compact_path = self.cache / "spo2-digital" / (record+".npz")
                if compact_path.exists():
                    with np.load(compact_path, allow_pickle=False) as compressed:
                        selected = compressed["digital"].copy()
                        proof = json.loads(str(compressed["proof"]))
                    if proof["header_sha256"] != base["header_sha256"] or selected.dtype != np.dtype("int16") or len(selected) != h["n_samples"]:
                        raise ValueError("retained_spo2_source_mismatch")
                    if hashlib.sha256(selected.tobytes()).hexdigest() != proof["digital_sha256"]:
                        raise ValueError("retained_spo2_checksum_mismatch")
                    metrics, days, windows = audit_samples(selected, h, sig)
                    base.update(metrics, **proof, status="decoded", acquisition_source="verified_compact_cache")
                    atomic_gzip_json(self.checkpoint(record), {"qc_version": QC_VERSION, **base,
                                                              "record": base, "days": days, "windows": windows})
                    return base
                tmpdir = self.cache / "dat-in-flight"
                tmpdir.mkdir(exist_ok=True)
                if shutil.disk_usage(tmpdir).free < expected+1024**3:
                    raise RuntimeError("insufficient_temp_space")
                fd, temp_name = tempfile.mkstemp(prefix="numeric-", suffix=".dat", dir=tmpdir)
                os.close(fd)
                url = SOURCE+record.rsplit('/',1)[0]+"/"+sig["file_name"]
                cached_dat = self.cache/record.rsplit('/',1)[0]/sig["file_name"]
                if cached_dat.exists() and cached_dat.stat().st_size==expected:
                    shutil.copyfile(cached_dat, temp_name)
                    with open(temp_name, "rb") as f:
                        sha = hashlib.file_digest(f, "sha256").hexdigest()
                    count = expected
                else:
                    count, sha = self.acquire(url, expected, temp_name)
                digital = np.memmap(temp_name, dtype="<i2", mode="r", offset=offset,
                                    shape=(h["n_samples"],len(group)))
                # Check every signal in the downloaded interleaved file, not just SpO2.
                if len(digital):
                    initial = [int(v) for v in digital[0]]
                    if initial != [s["init_value"] for s in group]:
                        raise ValueError("initial_value_verification_failed")
                    sums = digital.sum(axis=0, dtype=np.int64)
                    sums = ((sums+32768)%65536)-32768
                    if [int(v) for v in sums] != [((s["checksum"]+32768)%65536)-32768 for s in group]:
                        raise ValueError("wfdb_checksum_verification_failed")
                selected = digital[:,group.index(sig)].copy()
                del digital
                proof = {"data_url": url, "data_bytes": count, "data_sha256": sha,
                         "header_sha256": base["header_sha256"],
                         "digital_sha256": hashlib.sha256(selected.tobytes()).hexdigest(),
                         "all_file_channel_checksums": "verified", "initial_values": "verified"}
                compact_path.parent.mkdir(parents=True, exist_ok=True)
                with open(str(compact_path)+".tmp", "wb") as f:
                    np.savez_compressed(f, digital=selected, proof=json.dumps(proof))
                os.replace(str(compact_path)+".tmp", compact_path)
                metrics, days, windows = audit_samples(selected, h, sig)
                base.update(metrics, **proof, status="decoded", acquisition_source="complete_binary_file")
        except Exception as exc:
            base.update(status="failed", signal_status="unknown", reason_codes=type(exc).__name__+":"+str(exc)[:400])
        finally:
            if temp_name:
                Path(temp_name).unlink(missing_ok=True)
        atomic_gzip_json(self.checkpoint(record), {"qc_version": QC_VERSION, **base,
                                                 "record": base, "days": days, "windows": windows})
        return base


def csv_write(path, rows, fields=None):
    rows = iter(rows)
    first = next(rows, None)
    if fields is None:
        fields = list(first or {})
    path.parent.mkdir(parents=True, exist_ok=True)
    opener = gzip.open if path.name.endswith(".gz") else open
    with opener(path, "wt", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        if first is not None:
            w.writerow(first)
        w.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--min-request-interval", type=float, default=1.0,
                        help="Minimum seconds between request starts across all workers")
    parser.add_argument("--wait-for-headers", action="store_true")
    parser.add_argument("--idle-timeout", type=int, default=1800)
    parser.add_argument("--limit", type=int, help="Explicit pilot limit; omit for full index")
    args = parser.parse_args()
    if not 1<=args.workers<=12:
        parser.error("workers must be between 1 and 12")
    if args.min_request_interval < 0.5:
        parser.error("min-request-interval must be >=0.5 seconds")
    records=(args.cache/"RECORDS-numerics").read_text().splitlines()
    auditor=Auditor(args.cache, args.min_request_interval)
    attempted=set()
    started=time.time()
    counts=Counter()
    nbytes=0
    last_work=time.time()
    with futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        pending={}
        while True:
            for rec in records:
                if len(pending)>=args.workers*2:
                    break
                if rec in attempted or not (args.cache/(rec+".hea")).exists():
                    continue
                if args.limit and len(attempted)>=args.limit:
                    break
                attempted.add(rec)
                if auditor.completed(rec):
                    counts["cached"]+=1
                    continue
                pending[pool.submit(auditor.process, rec)]=rec
            if not pending:
                if auditor.stop.is_set() or len(attempted)==len(records) or (args.limit and len(attempted)>=args.limit):
                    break
                if not args.wait_for_headers or time.time()-last_work>args.idle_timeout:
                    break
                time.sleep(2)
                continue
            done,_=futures.wait(pending,timeout=2,return_when=futures.FIRST_COMPLETED)
            for future in done:
                pending.pop(future)
                result=future.result()
                counts[result["status"]]+=1
                nbytes+=result.get("data_bytes",0)
                last_work=time.time()
            progress={"qc_version":QC_VERSION,"index_records":len(records),"attempted":len(attempted),
                      "in_flight":len(pending),"counts":dict(counts),"verified_bytes_this_run":nbytes,
                      "elapsed_seconds":round(time.time()-started,1),"halted":auditor.stop.is_set()}
            (args.cache/"sample_qc_progress.json").write_text(json.dumps(progress,indent=2)+"\n")
            if done and sum(counts.values())%50 < len(done):
                print(json.dumps(progress),flush=True)
            if auditor.stop.is_set():
                for f in pending:
                    f.cancel()
                break
    print(json.dumps({"finished":True,"counts":dict(counts),"attempted":len(attempted),
                      "total_index":len(records),"elapsed_seconds":round(time.time()-started,1)}),flush=True)


if __name__=="__main__":
    main()
