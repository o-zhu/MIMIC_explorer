#!/usr/bin/env python3
"""Exhaustive public MIMIC-IV waveform SpO2 signal census (v0.1.0).

This logs measured signal availability, not clinically linked outcome eligibility.
Only public numerics, master headers, indexes and the license are downloaded.
Run from the repository root. Python >=3.10, numpy and pandas are required.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import csv
import datetime as dt
import gzip
import hashlib
import json
import math
import platform
import re
import shutil
import threading
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

BASE = "https://physionet.org/files/mimic4wdb/0.1.0/"
BASE_COMMIT = "fa04f4c23ace7b7838edb261a8296a61687102ef"
SOURCE = "MIMIC-IV Waveform Database v0.1.0"


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for b in iter(lambda: f.read(1024 * 1024), b""):
            h.update(b)
    return h.hexdigest()


class Downloader:
    def __init__(self, root: Path, delay: float):
        self.root, self.delay = root, delay
        self.lock = threading.Lock()
        self.next_request = 0.0
        self.stop = threading.Event()

    def get(self, path: str, expected: str | None = None) -> Path:
        if path.startswith("/") or ".." in Path(path).parts:
            raise ValueError("Unsafe source path")
        dest = self.root / path
        if dest.exists():
            if expected is None or digest(dest) == expected:
                return dest
            raise ValueError(f"Cached file checksum mismatch: {path}")
        for attempt in range(3):
            if self.stop.is_set():
                raise RuntimeError("Stopped after source access/rate response")
            with self.lock:
                delay = max(0, self.next_request - time.monotonic())
                if delay:
                    time.sleep(delay)
                self.next_request = time.monotonic() + self.delay
            try:
                request = urllib.request.Request(BASE + path, headers={"User-Agent": "MIMIC-SpO2-Availability-Audit/1.0"})
                with urllib.request.urlopen(request, timeout=60) as r:
                    data = r.read()
                got = hashlib.sha256(data).hexdigest()
                if expected and expected != got:
                    raise ValueError(f"Official checksum mismatch: {path}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp = dest.with_suffix(dest.suffix + ".partial")
                tmp.write_bytes(data)
                tmp.replace(dest)
                return dest
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403, 429):
                    self.stop.set()
                    raise
                if attempt == 2:
                    raise
            except (TimeoutError, urllib.error.URLError):
                if attempt == 2:
                    raise
            time.sleep(2 ** (attempt + 1))
        raise RuntimeError("Download retry exhausted")

    def get_ranges(self, path: str, expected: str) -> Path:
        """Optional bounded sequential-chunk recovery for transient GET failures.

        Use --workers 1 with this mode. HTTP 206 and exact Content-Range are
        mandatory. Partial bytes remain private in the cache until the final
        full-file official SHA-256 passes. No 200 response is appended.
        """
        if path.startswith("/") or ".." in Path(path).parts:
            raise ValueError("Unsafe source path")
        dest = self.root / path
        if dest.exists():
            if digest(dest) == expected:
                return dest
            raise ValueError(f"Cached file checksum mismatch: {path}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + "." + expected[:16] + ".partial")
        meta = part.with_name(part.name + ".json")
        total = json.loads(meta.read_text())["total_bytes"] if meta.exists() else None
        offset = part.stat().st_size if part.exists() else 0
        if total is not None and offset > total:
            raise ValueError("Partial file exceeds recorded source length")
        while total is None or offset < total:
            limit = offset + 1024 * 1024 - 1
            if total is not None:
                limit = min(limit, total - 1)
            for attempt in range(3):
                if self.stop.is_set():
                    raise RuntimeError("Stopped after source access/rate response")
                with self.lock:
                    delay = max(0, self.next_request - time.monotonic())
                    if delay:
                        time.sleep(delay)
                    self.next_request = time.monotonic() + self.delay
                try:
                    req = urllib.request.Request(BASE + path, headers={
                        "User-Agent": "MIMIC-SpO2-Availability-Audit/1.0",
                        "Range": f"bytes={offset}-{limit}", "Accept-Encoding": "identity"})
                    with urllib.request.urlopen(req, timeout=45) as response:
                        if response.status != 206:
                            raise ValueError(f"Range recovery requires 206, received {response.status}; no response appended")
                        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
                        if not match:
                            raise ValueError("Missing or invalid Content-Range")
                        begin, end, declared_total = map(int, match.groups())
                        if begin != offset or end != min(limit, declared_total - 1):
                            raise ValueError("Content-Range differs from requested range")
                        if total is not None and declared_total != total:
                            raise ValueError("Source length changed during recovery")
                        body = response.read()
                        if len(body) != end - begin + 1:
                            raise ValueError("Response byte length differs from Content-Range")
                    total = declared_total
                    meta.write_text(json.dumps({"total_bytes": total, "official_sha256": expected}) + "\n")
                    with part.open("ab") as f:
                        f.write(body)
                    offset += len(body)
                    print(f"Range recovery {path}: {offset}/{total} bytes", flush=True)
                    break
                except urllib.error.HTTPError as exc:
                    if exc.code in (401, 403, 429):
                        self.stop.set()
                        raise
                    if exc.code not in (500, 502, 503, 504) or attempt == 2:
                        raise
                except (TimeoutError, urllib.error.URLError):
                    if attempt == 2:
                        raise
                time.sleep(15 * (attempt + 1))
        if digest(part) != expected:
            raise ValueError("Recovered file does not match official SHA-256")
        part.replace(dest)
        meta.unlink(missing_ok=True)
        return dest


def parse_header(path: Path) -> dict:
    lines = path.read_text().splitlines()
    first = next(line for line in lines if line and not line.startswith("#"))
    parts = first.split()
    freq = parts[2].split("/", 1)
    fs = float(freq[0])
    counter = float(re.sub(r"\(.*\)$", "", freq[1])) if len(freq) > 1 else fs
    length = int(parts[3])
    timestamp = parts[5] + " " + parts[4]
    start = None
    for fmt in ("%d/%m/%Y %H:%M:%S.%f", "%d/%m/%Y %H:%M:%S"):
        try:
            start = dt.datetime.strptime(timestamp, fmt)
            break
        except ValueError:
            pass
    if start is None or fs <= 0 or counter <= 0 or length <= 0:
        raise ValueError("Invalid header clock or length")
    comments = {}
    for line in lines:
        match = re.fullmatch(r"#\s+(subject_id|hadm_id)\s+(\d+)\s*", line)
        if match:
            comments[match[1]] = int(match[2])
    return {"record_id": parts[0].split("/")[0], "fs": fs,
            "counter_freq": counter, "duration_seconds": length / fs,
            "start": start, **comments}


def runs(mask: np.ndarray) -> list[tuple[int, int]]:
    edges = np.diff(np.r_[False, mask, False].astype(np.int8))
    return list(zip(np.flatnonzero(edges == 1).tolist(), np.flatnonzero(edges == -1).tolist()))


def longest_constant(values: np.ndarray) -> int:
    best = current = 0
    previous = np.nan
    for value in values:
        if not np.isfinite(value):
            current, previous = 0, np.nan
        else:
            current = current + 1 if value == previous else 1
            previous = value
            best = max(best, current)
    return best


def quality(values: np.ndarray, expected: int, full: bool, max_gap: int) -> dict:
    x = np.full(expected, np.nan)
    x[:min(len(values), expected)] = values[:expected]
    finite = np.isfinite(x)
    valid = x[finite]
    vruns, mruns = runs(finite), runs(~finite)
    longest = max((b - a for a, b in vruns), default=0)
    missing = max((b - a for a, b in mruns), default=0)
    n = int(finite.sum())
    reasons = []
    if not full:
        reasons.append("partial_recording_window")
    if n < math.ceil(expected * .8):
        reasons.append("coverage_below_80_percent")
    if missing > max_gap:
        reasons.append("missing_run_above_limit")
    if longest < 200:
        reasons.append("fewer_than_200_consecutive_observed_minutes")
    return {
        "window_minutes": expected, "full_window": full,
        "observed_minutes": n, "coverage": n / expected,
        "longest_missing_minutes": missing, "longest_valid_minutes": longest,
        "sd": float(np.std(valid, ddof=1)) if n > 1 else None,
        "unique_values": int(len(np.unique(valid))),
        "fraction_100": float(np.mean(valid == 100)) if n else None,
        "fraction_below_50": float(np.mean(valid < 50)) if n else None,
        "minimum": float(np.min(valid)) if n else None,
        "maximum": float(np.max(valid)) if n else None,
        "longest_constant_minutes": longest_constant(x),
        "within_run_m3_template_count": sum(max(b - a - 2, 0) for a, b in vruns),
        "qualified": not reasons,
        "contiguous_500": longest >= 500,
        "contiguous_1000": longest >= 1000,
        "qualified_500": not reasons and longest >= 500,
        "qualified_1000": not reasons and longest >= 1000,
        "constant_signal": bool(n and len(np.unique(valid)) == 1),
        "exclusion_reasons": ";".join(reasons),
    }


def iso(value: dt.datetime) -> str:
    return value.isoformat(timespec="milliseconds")


def native_quality(times: np.ndarray, values: np.ndarray, bad_times: np.ndarray,
                   base_datetime: dt.datetime) -> dict:
    """Screen observed near-1Hz sequences; never bridge missing/invalid samples.

    All arguments are sorted native seconds from record origin. Conflicting
    duplicate timestamps and explicit invalid SpO2 timestamps are barriers even
    if their removal would leave a gap within the jitter tolerance. The earliest
    qualifying sequence supplies its shortest qualifying prefix (>=N samples
    and >=N-1 seconds). Each possible start in an adjacency run is considered
    until the first qualifying prefix is found. No sample entropy is estimated.
    """
    t, v = np.asarray(times, float), np.asarray(values, float)
    bad = np.asarray(bad_times, float)
    if len(t):
        good = ~np.isin(t, bad)
        t, v = t[good], v[good]
    gaps = np.diff(t)
    cut = (gaps < .5) | (gaps > 1.5)
    if len(bad) and len(t) > 1:
        cut |= np.searchsorted(bad, t[1:], side="right") > np.searchsorted(bad, t[:-1], side="right")
    beginnings = np.r_[0, np.flatnonzero(cut) + 1] if len(t) else np.array([], int)
    endings = np.r_[beginnings[1:], len(t)] if len(t) else np.array([], int)
    all_runs = [(int(a), int(b)) for a, b in zip(beginnings, endings)]
    longest = (0, 0)
    for a, b in sorted(all_runs, key=lambda ab: ab[1] - ab[0], reverse=True):
        local_gaps = np.diff(t[a:b])
        median = float(np.median(local_gaps)) if len(local_gaps) else None
        if median is not None and .9 <= median <= 1.1:
            longest = (a, b)
            break
    a, b = longest
    out = {
        "native_clean_samples": len(t),
        "native_cadence_p05_seconds": float(np.percentile(gaps, 5)) if len(gaps) else None,
        "native_cadence_p50_seconds": float(np.median(gaps)) if len(gaps) else None,
        "native_cadence_p95_seconds": float(np.percentile(gaps, 95)) if len(gaps) else None,
        "native_longest_near1hz_run_samples": b - a,
        "native_longest_near1hz_run_span_seconds": float(t[b-1] - t[a]) if b > a else 0.0,
        "native_explicit_invalid_or_conflict_timestamps": len(bad),
    }
    for minutes, minimum_samples in ((20, 1200), (30, 1800)):
        prefix = f"native_{minutes}min"
        found = None
        for a, b in all_runs:
            if b - a < minimum_samples or t[b-1] - t[a] < minimum_samples - 1:
                continue
            for begin in range(a, b - minimum_samples + 1):
                stop = max(begin + minimum_samples,
                           int(np.searchsorted(t, t[begin] + minimum_samples - 1, side="left")) + 1)
                if stop > b:
                    break
                gg = np.diff(t[begin:stop])
                if .9 <= float(np.median(gg)) <= 1.1:
                    found = (begin, stop, gg)
                    break
            if found is not None:
                break
        out[prefix + "_candidate"] = found is not None
        for suffix in ("starttime", "endtime", "samples", "span_seconds",
                       "cadence_p05_seconds", "cadence_p50_seconds", "cadence_p95_seconds",
                       "sd", "unique_values", "fraction_100", "constant_signal"):
            out[prefix + "_" + suffix] = None
        if found is not None:
            a, b, gg = found
            out.update({prefix + "_starttime": (base_datetime + dt.timedelta(seconds=float(t[a]))).isoformat(timespec="microseconds"),
                        prefix + "_endtime": (base_datetime + dt.timedelta(seconds=float(t[b-1]))).isoformat(timespec="microseconds"),
                        prefix + "_samples": b - a,
                        prefix + "_span_seconds": float(t[b-1] - t[a]),
                        prefix + "_cadence_p05_seconds": float(np.percentile(gg, 5)),
                        prefix + "_cadence_p50_seconds": float(np.median(gg)),
                        prefix + "_cadence_p95_seconds": float(np.percentile(gg, 95)),
                        prefix + "_sd": float(np.std(v[a:b], ddof=1)),
                        prefix + "_unique_values": int(len(np.unique(v[a:b]))),
                        prefix + "_fraction_100": float(np.mean(v[a:b] == 100)),
                        prefix + "_constant_signal": bool(np.all(v[a:b] == v[a]))})
    return out


def regular_grid(times: np.ndarray, values: np.ndarray, bad_times: np.ndarray,
                 seconds_per_bin: int, duration_seconds: float,
                 origin_seconds: float = 0.0) -> np.ndarray:
    """Observed medians on full half-open bins, no interpolation/forward fill.

    Bins containing an explicit invalid or conflicting SpO2 timestamp are left
    missing. This conservative rule prevents duplicate conflicts from becoming
    a fabricated observed value in the 2s/5s segment tier.
    """
    n = int(math.floor(duration_seconds / seconds_per_bin + 1e-10))
    out = np.full(n, np.nan)
    t = np.asarray(times, float) - origin_seconds
    v = np.asarray(values, float)
    select = np.isfinite(t) & np.isfinite(v) & (t >= 0) & (t < n * seconds_per_bin)
    index = np.floor(t[select] / seconds_per_bin).astype(int)
    grouped = pd.Series(v[select], index=index).groupby(level=0).median()
    out[grouped.index.to_numpy(int)] = grouped.to_numpy(float)
    bt = np.asarray(bad_times, float) - origin_seconds
    bt = bt[(bt >= 0) & (bt < n * seconds_per_bin)]
    out[np.floor(bt / seconds_per_bin).astype(int)] = np.nan
    return out


def regular_quality(values: np.ndarray, seconds_per_bin: int,
                    origin_datetime: dt.datetime) -> dict:
    """Screen exact 20/30-minute continuous observed grids at declared cadence."""
    values = np.asarray(values, float)
    rr = runs(np.isfinite(values))
    prefix = f"regular_{seconds_per_bin}s"
    longest = max((b - a for a, b in rr), default=0)
    out = {prefix + "_full_bins": len(values), prefix + "_observed_bins": int(np.isfinite(values).sum()),
           prefix + "_longest_contiguous_bins": longest,
           prefix + "_longest_contiguous_seconds": longest * seconds_per_bin}
    for minutes in (20, 30):
        stem = prefix + f"_{minutes}min"
        count = minutes * 60 // seconds_per_bin
        start = next((a for a, b in rr if b - a >= count), None)
        out[stem + "_candidate"] = start is not None
        for suffix in ("starttime", "endtime_exclusive", "bins", "sd", "unique_values", "fraction_100", "constant_signal"):
            out[stem + "_" + suffix] = None
        if start is not None:
            x = values[start:start + count]
            out.update({stem + "_starttime": iso(origin_datetime + dt.timedelta(seconds=start * seconds_per_bin)),
                        stem + "_endtime_exclusive": iso(origin_datetime + dt.timedelta(seconds=(start + count) * seconds_per_bin)),
                        stem + "_bins": count, stem + "_sd": float(np.std(x, ddof=1)),
                        stem + "_unique_values": int(len(np.unique(x))),
                        stem + "_fraction_100": float(np.mean(x == 100)),
                        stem + "_constant_signal": bool(np.all(x == x[0]))})
    return out


def load_native(folder: Path, record_path: str) -> tuple[dict, np.ndarray, np.ndarray, np.ndarray]:
    """Load a previously checksum-verified cache for exact clinical reanchoring.

    Returns header dict, sorted unique native seconds, observed values, and
    invalid/conflicting timestamp barriers. The time origin is header['start'];
    clocks are shifted MIMIC datetimes, not UTC real dates. Do not concatenate
    separate records. Identical duplicate timestamps are collapsed; conflicting
    values are barriers in native/regular 2s/5s screening.
    """
    folder, record_path = Path(folder), str(record_path)
    rid = Path(record_path).name
    header = parse_header(folder / record_path / (rid + ".hea"))
    numeric = folder / record_path / (rid + "n.csv.gz")
    if not numeric.exists():
        return header, np.array([]), np.array([]), np.array([])
    with gzip.open(numeric, "rt", newline="") as f:
        names = next(csv.reader(f))
    if "SpO2 [%]" not in names:
        return header, np.array([]), np.array([]), np.array([])
    data = pd.read_csv(numeric, usecols=["time", "SpO2 [%]"], dtype=str, keep_default_na=False)
    t = pd.to_numeric(data["time"], errors="coerce").to_numpy(float) / header["counter_freq"]
    v = pd.to_numeric(data["SpO2 [%]"], errors="coerce").to_numpy(float)
    bounded = np.isfinite(t) & (t >= 0) & (t < header["duration_seconds"])
    valid = np.isfinite(v) & (v > 0) & (v <= 100)
    nonblank = (data["SpO2 [%]"].str.strip() != "").to_numpy()
    series = pd.Series(v[bounded & valid], index=t[bounded & valid])
    groups = series.groupby(level=0)
    unique = groups.nunique()
    bad = np.unique(np.r_[t[bounded & nonblank & ~valid], unique.index[unique > 1].to_numpy(float)])
    medians = groups.median()
    return header, medians.index.to_numpy(float), medians.to_numpy(float), bad


def analyze(folder: Path, numeric_rel: str) -> tuple[dict, list, list]:
    record_path = str(Path(numeric_rel).parent)
    rid = Path(record_path).name
    hp = folder / record_path / (rid + ".hea")
    npth = folder / numeric_rel
    head = parse_header(hp)
    sid = int(Path(record_path).parent.name.removeprefix("p"))
    if head.get("subject_id") != sid or head["record_id"] != rid:
        raise ValueError("Header/path identity mismatch")
    duration = head["duration_seconds"]
    start = head["start"]
    record = {
        "source": SOURCE, "subject_id": sid, "hadm_id": head.get("hadm_id"),
        "record_id": rid, "record_path": record_path,
        "status": "measured", "starttime": iso(start),
        "endtime": iso(start + dt.timedelta(seconds=duration)),
        "duration_hours": duration / 3600,
        "counter_frequency_hz": head["counter_freq"],
        "header_frame_frequency_hz": head["fs"],
        "admission_day_alignment_status": "unknown_no_clinical_admission_times",
        "pre_ventilation_eligibility": "unknown_no_clinical_event_linkage",
        "recovery_eligibility": "unknown_no_clinical_event_linkage",
        "header_sha256": digest(hp), "numerics_sha256": digest(npth) if npth.exists() else None,
        "numeric_file_present": npth.exists(),
    }
    columns = []
    if npth.exists():
        with gzip.open(npth, "rt", newline="") as f:
            columns = next(csv.reader(f))
        if "time" not in columns:
            raise ValueError("Numerics missing time column")
    spo2 = "SpO2 [%]" in columns
    data = pd.read_csv(npth, usecols=["time"] + (["SpO2 [%]"] if spo2 else []),
                       dtype=str, keep_default_na=False) if npth.exists() else pd.DataFrame({"time": []})
    ticks = pd.to_numeric(data["time"], errors="coerce").to_numpy(float)
    seconds = ticks / head["counter_freq"]
    values = pd.to_numeric(data["SpO2 [%]"], errors="coerce").to_numpy(float) if spo2 else np.full(len(data), np.nan)
    finite_time = np.isfinite(seconds)
    in_time = finite_time & (seconds >= 0) & (seconds < duration)
    nonblank = (data["SpO2 [%]"].str.strip() != "").to_numpy() if spo2 else np.zeros(len(data), bool)
    valid_value = np.isfinite(values) & (values > 0) & (values <= 100)
    valid = in_time & valid_value
    record.update(numeric_rows=len(data), spo2_channel_present=spo2,
                  nonblank_spo2_count=int(nonblank.sum()),
                  invalid_spo2_count=int((nonblank & ~valid_value).sum()),
                  invalid_timestamp_count=int((~finite_time).sum()),
                  out_of_record_timestamp_count=int((finite_time & ~in_time).sum()),
                  out_of_record_valid_spo2_count=int((~in_time & valid_value).sum()),
                  decreasing_timestamp_steps=int(np.sum(np.diff(seconds[finite_time]) < 0)),
                  valid_spo2_count=int(valid.sum()),
                  low_spo2_below_50_count=int((valid & (values < 50)).sum()))
    if not npth.exists():
        record["status"] = "numeric_file_absent"
    elif not spo2:
        record["status"] = "spo2_channel_absent"
    elif not valid.any():
        record["status"] = "no_valid_spo2"
    observations = pd.DataFrame({"t": seconds[valid], "v": values[valid]})
    duplicate_count = len(observations) - observations["t"].nunique()
    conflict_groups = observations.groupby("t")["v"].nunique()
    conflict_times = conflict_groups.index[conflict_groups > 1].to_numpy(float)
    conflict_count = len(conflict_times)
    dedup = observations.groupby("t", sort=True)["v"].median()
    native_times = dedup.index.to_numpy(float)
    native_values = dedup.to_numpy(float)
    bad_times = np.unique(np.r_[seconds[in_time & nonblank & ~valid_value], conflict_times])
    record.update(native_quality(native_times, native_values, bad_times, start))
    regular_grids = {width: regular_grid(native_times, native_values, bad_times, width, duration) for width in (2, 5)}
    for width, grid in regular_grids.items():
        record.update(regular_quality(grid, width, start))
    gaps = np.diff(dedup.index.to_numpy(float))
    record.update(duplicate_timestamp_excess_count=int(duplicate_count),
                  conflicting_duplicate_timestamp_count=conflict_count,
                  unique_valid_timestamps=len(dedup),
                  native_median_gap_seconds=float(np.median(gaps)) if len(gaps) else None,
                  native_gap_p05_seconds=float(np.percentile(gaps, 5)) if len(gaps) else None,
                  native_gap_p95_seconds=float(np.percentile(gaps, 95)) if len(gaps) else None,
                  first_valid_spo2_time=iso(start + dt.timedelta(seconds=float(dedup.index[0]))) if len(dedup) else None,
                  last_valid_spo2_time=iso(start + dt.timedelta(seconds=float(dedup.index[-1]))) if len(dedup) else None)
    minute_index = np.floor(dedup.index.to_numpy(float) / 60).astype(int)
    minutes = pd.Series(dedup.to_numpy(), index=minute_index).groupby(level=0).median()
    per_minute_counts = pd.Series(1, index=minute_index).groupby(level=0).sum()
    length = int(math.ceil(duration / 60))
    minute_values = np.full(length, np.nan)
    minute_values[minutes.index.to_numpy(int)] = minutes.to_numpy(float)
    overall = quality(minute_values, length, True, length)
    for name in ["observed_minutes", "coverage", "longest_missing_minutes", "longest_valid_minutes",
                 "sd", "unique_values", "fraction_100", "fraction_below_50", "minimum", "maximum",
                 "longest_constant_minutes", "constant_signal"]:
        record[name] = overall[name]
    record["valid_minute_count"] = int(len(minutes))
    record["median_unique_native_samples_per_observed_minute"] = float(per_minute_counts.median()) if len(per_minute_counts) else None
    # A record is the clock origin. This is intentionally NOT admission day 1.
    days, sixes = [], []
    ids = {k: record[k] for k in ["subject_id", "hadm_id", "record_id"]}
    def native_window(minute, width):
        a, b = np.searchsorted(native_times, [minute * 60, (minute + width) * 60], side="left")
        aa, bb = np.searchsorted(bad_times, [minute * 60, (minute + width) * 60], side="left")
        return native_quality(native_times[a:b], native_values[a:b], bad_times[aa:bb], start)
    for minute in range(0, length, 1440):
        full = (minute + 1440) * 60 <= duration + 1e-6
        row = {**ids, "recording_day": minute // 1440 + 1, "start_minute": minute,
               "starttime": iso(start + dt.timedelta(minutes=minute)),
               "endtime": iso(start + dt.timedelta(minutes=minute + 1440)),
               **quality(minute_values[minute:minute + 1440], 1440, full, 30),
               **native_window(minute, 1440)}
        days.append(row)
        for width, grid in regular_grids.items():
            aa, bb = minute * 60 // width, (minute + 1440) * 60 // width
            row.update(regular_quality(grid[aa:bb], width, start + dt.timedelta(minutes=minute)))
    # 6h windows every hour; left-closed/right-open, completely within record.
    for minute in range(0, max(0, int(math.floor(duration / 60)) - 360 + 1), 60):
        row = {**ids, "start_minute": minute,
               "starttime": iso(start + dt.timedelta(minutes=minute)),
               "endtime": iso(start + dt.timedelta(minutes=minute + 360)),
               **quality(minute_values[minute:minute + 360], 360, True, 10),
               **native_window(minute, 360)}
        sixes.append(row)
        for width, grid in regular_grids.items():
            aa, bb = minute * 60 // width, (minute + 360) * 60 // width
            row.update(regular_quality(grid[aa:bb], width, start + dt.timedelta(minutes=minute)))
    qualified = np.array([r["qualified"] for r in days], bool)
    longest_days = max((b - a for a, b in runs(qualified)), default=0)
    record.update(full_days=sum(r["full_window"] for r in days),
                  qualified_days=sum(r["qualified"] for r in days),
                  qualified_500_days=sum(r["qualified_500"] for r in days),
                  qualified_1000_days=sum(r["qualified_1000"] for r in days),
                  longest_consecutive_qualified_days=longest_days,
                  multi_day_signal_candidate=longest_days >= 2,
                  total_6h_windows=len(sixes), qualifying_6h_windows=sum(r["qualified"] for r in sixes))
    for minutes in (20, 30):
        key = f"native_{minutes}min_candidate"
        day_flags = np.array([d[key] for d in days], bool)
        longest = max((b - a for a, b in runs(day_flags)), default=0)
        record[f"native_{minutes}min_qualified_days"] = int(day_flags.sum())
        record[f"native_{minutes}min_consecutive_qualified_days"] = longest
        record[f"native_{minutes}min_multi_day_candidate"] = longest >= 2
        record[f"native_{minutes}min_qualified_six_hour_windows"] = sum(row[key] for row in sixes)
    for width in (2, 5):
        for minutes in (20, 30):
            stem = f"regular_{width}s_{minutes}min"
            flags = np.array([d[stem + "_candidate"] for d in days], bool)
            longest = max((b - a for a, b in runs(flags)), default=0)
            record[stem + "_qualified_days"] = int(flags.sum())
            record[stem + "_consecutive_qualified_days"] = longest
            record[stem + "_multi_day_candidate"] = longest >= 2
            record[stem + "_qualified_six_hour_windows"] = sum(row[stem + "_candidate"] for row in sixes)
    exclusions = []
    if not npth.exists():
        exclusions.append("numeric_file_absent")
    elif not spo2:
        exclusions.append("spo2_channel_absent")
    elif not valid.any():
        exclusions.append("no_valid_spo2")
    if longest_days < 2:
        exclusions.append("fewer_than_two_consecutive_qualified_recording_days")
    record["multi_day_exclusion_reasons"] = ";".join(exclusions)
    return record, days, sixes


def csv_write(path: Path, rows: list[dict]):
    fields = list(dict.fromkeys(k for row in rows for k in row))
    with path.open("w", newline="") as f:
        out = csv.DictWriter(f, fieldnames=fields)
        out.writeheader()
        out.writerows(rows)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--cache", type=Path, default=Path("local-data/waveform"))
    p.add_argument("--out", type=Path, default=Path("audits/spo2/waveform"))
    p.add_argument("--delay", type=float, default=0.65, help="Global minimum seconds between request starts")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--download-only", action="store_true")
    p.add_argument("--range-downloads", action="store_true", help="Sequential 1 MiB recovery for missing files; requires workers=1")
    args = p.parse_args()
    if args.delay < .5 or not 1 <= args.workers <= 4:
        p.error("delay must be >=0.5 and workers 1..4")
    if args.range_downloads and args.workers != 1:
        p.error("range recovery requires --workers 1")
    args.cache.mkdir(parents=True, exist_ok=True)
    args.out.mkdir(parents=True, exist_ok=True)
    get = Downloader(args.cache, args.delay)
    manifest_file = get.get("SHA256SUMS.txt")
    hashes = {}
    for line in manifest_file.read_text().splitlines():
        sha, rel = line.split(maxsplit=1)
        hashes[rel.lstrip("*")] = sha
    index_file = get.get("RECORDS", hashes["RECORDS"])
    license_file = get.get("LICENSE.txt", hashes["LICENSE.txt"])
    header_files = sorted(x for x in hashes if re.fullmatch(r"waves/p\d{3}/p\d{8}/(\d{8})/\1\.hea", x))
    record_paths = [str(Path(x).parent) for x in header_files]
    numeric_files = sorted(x for x in hashes if x.endswith("n.csv.gz"))
    subjects_index = set(index_file.read_text().splitlines())
    subjects_from_files = {str(Path(x).parent.parent) + "/" for x in header_files}
    if subjects_index != subjects_from_files or len(header_files) != 200 or len(subjects_index) != 198:
        raise ValueError("Published 200-record/198-subject enumeration mismatch")
    expected_numerics = {path + "/" + Path(path).name + "n.csv.gz" for path in record_paths}
    if not set(numeric_files) <= expected_numerics:
        raise ValueError("Orphan numeric file without matching master header")
    selected = header_files + numeric_files
    errors = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        fetch_method = get.get_ranges if args.range_downloads else get.get
        pending = {pool.submit(fetch_method, rel, hashes[rel]): rel for rel in selected}
        for i, future in enumerate(concurrent.futures.as_completed(pending), 1):
            rel = pending[future]
            try:
                future.result()
            except Exception as exc:
                errors[rel] = type(exc).__name__ + ": " + str(exc)
                print(f"Source acquisition failed: {rel}: {errors[rel]}", flush=True)
            if i % 20 == 0 or i == len(pending):
                print(f"Source files checked: {i}/{len(pending)}; failures: {len(errors)}", flush=True)
    (args.cache / "download_errors.json").write_text(json.dumps(errors, indent=2) + "\n")
    if args.download_only:
        if errors:
            raise SystemExit(2)
        return
    records, days, sixes = [], [], []
    for i, record_path in enumerate(record_paths, 1):
        rid = Path(record_path).name
        rel = record_path + "/" + rid + "n.csv.gz"
        hp = record_path + "/" + rid + ".hea"
        try:
            if rel in errors or hp in errors:
                raise RuntimeError(errors.get(rel) or errors[hp])
            if rel not in hashes and (args.cache / rel).exists():
                raise ValueError("Unlisted numeric cache file is not part of the official release")
            record, dd, ss = analyze(args.cache, rel)
            records.append(record)
            days.extend(dd)
            sixes.extend(ss)
        except Exception as exc:
            records.append({"source": SOURCE, "subject_id": int(Path(rel).parent.parent.name.removeprefix("p")),
                            "record_id": rid, "record_path": str(Path(rel).parent), "status": "audit_failed",
                            "error": type(exc).__name__ + ": " + str(exc),
                            "pre_ventilation_eligibility": "unknown_audit_failed",
                            "recovery_eligibility": "unknown_audit_failed"})
        if i % 20 == 0:
            print(f"Records analyzed: {i}/{len(record_paths)}; days: {len(days)}", flush=True)
    grouped = defaultdict(list)
    for record in records:
        grouped[record["subject_id"]].append(record)
    patients = []
    for sid, rr in sorted(grouped.items()):
        patients.append({"subject_id": sid,
                         "hadm_ids": ";".join(map(str, sorted({r["hadm_id"] for r in rr if r.get("hadm_id")}))),
                         "record_ids": ";".join(r["record_id"] for r in rr),
                         "n_records": len(rr),
                         "n_audited_records": sum(r["status"] != "audit_failed" for r in rr),
                         "n_successfully_measured_records": sum(r["status"] == "measured" for r in rr),
                         "valid_spo2_count": sum(r.get("valid_spo2_count", 0) for r in rr),
                         "qualified_recording_days": sum(r.get("qualified_days", 0) for r in rr),
                         "any_multi_day_signal_candidate": any(r.get("multi_day_signal_candidate", False) for r in rr),
                         "any_6h_signal_candidate": any(r.get("qualifying_6h_windows", 0) for r in rr),
                         "admission_day_alignment_status": "unknown_no_clinical_admission_times",
                         "pre_ventilation_eligibility": "unknown_no_clinical_event_linkage",
                         "recovery_eligibility": "unknown_no_clinical_event_linkage",
                         "any_native_20min_candidate": any(r.get("native_20min_candidate", False) for r in rr),
                         "any_native_30min_candidate": any(r.get("native_30min_candidate", False) for r in rr),
                         "any_native_20min_multi_day_candidate": any(r.get("native_20min_multi_day_candidate", False) for r in rr),
                         "any_native_30min_multi_day_candidate": any(r.get("native_30min_multi_day_candidate", False) for r in rr),
                         "native_20min_qualified_recording_days": sum(r.get("native_20min_qualified_days", 0) for r in rr),
                         "native_30min_qualified_recording_days": sum(r.get("native_30min_qualified_days", 0) for r in rr)})
        for width in (2, 5):
            for minutes in (20, 30):
                stem = f"regular_{width}s_{minutes}min"
                patients[-1]["any_" + stem + "_candidate"] = any(r.get(stem + "_candidate", False) for r in rr)
                patients[-1]["any_" + stem + "_multi_day_candidate"] = any(r.get(stem + "_multi_day_candidate", False) for r in rr)
                patients[-1][stem + "_qualified_recording_days"] = sum(r.get(stem + "_qualified_days", 0) for r in rr)
    for name, rows in [("record_log.csv", records), ("day_log.csv", days),
                       ("six_hour_windows.csv", sixes), ("patient_log.csv", patients)]:
        csv_write(args.out / name, rows)
    csv_write(args.out / "header_index.csv", [{k: r.get(k) for k in [
        "subject_id", "hadm_id", "record_id", "starttime", "endtime", "header_sha256"]}
        for r in records])
    failed = [r for r in records if r["status"] == "audit_failed"]
    summary = {
        "source": SOURCE, "source_url": "https://physionet.org/content/mimic4wdb/0.1.0/",
        "scope": "complete_public_waveform_release_not_full_MIMIC_IV_clinical_database",
        "base_commit": BASE_COMMIT, "subjects_in_source_index": len(subjects_index),
        "master_record_headers_in_official_manifest": len(header_files),
        "numeric_records_in_official_manifest": len(numeric_files), "record_log_rows": len(records),
        "patient_log_rows": len(patients), "status_counts": dict(Counter(r["status"] for r in records)),
        "audit_complete": not failed, "audit_failures": len(failed),
        "valid_spo2_observations": sum(r.get("valid_spo2_count", 0) for r in records),
        "valid_minute_bins": sum(r.get("valid_minute_count", 0) for r in records),
        "full_recording_days": sum(r["full_window"] for r in days),
        "day_log_rows_including_partial_days": len(days),
        "qualified_recording_days_200": sum(r["qualified"] for r in days),
        "qualified_recording_days_500": sum(r["qualified_500"] for r in days),
        "qualified_recording_days_1000": sum(r["qualified_1000"] for r in days),
        "records_with_any_qualified_day": sum(r.get("qualified_days", 0) > 0 for r in records),
        "records_with_two_consecutive_qualified_days": sum(r.get("multi_day_signal_candidate", False) for r in records),
        "patients_with_two_consecutive_qualified_days": sum(r["any_multi_day_signal_candidate"] for r in patients),
        "six_hour_windows_every_hour": len(sixes),
        "qualified_six_hour_windows": sum(r["qualified"] for r in sixes),
        "patients_with_qualified_six_hour_window": sum(r["any_6h_signal_candidate"] for r in patients),
        "native_20min_qualified_recording_days": sum(r["native_20min_candidate"] for r in days),
        "native_30min_qualified_recording_days": sum(r["native_30min_candidate"] for r in days),
        "patients_with_native_20min_candidate": sum(r["any_native_20min_candidate"] for r in patients),
        "patients_with_native_30min_candidate": sum(r["any_native_30min_candidate"] for r in patients),
        "patients_with_native_20min_on_two_consecutive_recording_days": sum(r["any_native_20min_multi_day_candidate"] for r in patients),
        "patients_with_native_30min_on_two_consecutive_recording_days": sum(r["any_native_30min_multi_day_candidate"] for r in patients),
        "six_hour_windows_with_native_20min_candidate": sum(r["native_20min_candidate"] for r in sixes),
        "six_hour_windows_with_native_30min_candidate": sum(r["native_30min_candidate"] for r in sixes),
        "clinically_linked_preventilation_candidates": None,
        "clinically_linked_recovery_candidates": None,
        "event_linkage_status": "unknown_without_MIMIC_IV_clinical_tables",
        "clock": "elapsed_from_recording_start_not_admission",
        "policies": {
            "valid_spo2": "finite, >0 and <=100 percent; <50 retained and flagged",
            "duplicates": "median at identical native timestamp; conflicting duplicates counted",
            "grid": "60-second bins from record start, observed median; no interpolation or forward fill",
            "day": "complete 1440-minute window, >=1152 observed minutes, max missing run <=30, >=200 consecutive valid minutes",
            "six_hour": "complete 360-minute window each hour, >=288 observed, max missing run <=10, >=200 consecutive valid minutes",
            "sensitivity": "daily contiguous run thresholds 200, 500, 1000 minutes",
            "native": "20/30-minute segment tier: >=1200/1800 actual unique native values AND >=1199/1799-second span; adjacent gaps 0.5..1.5s; selected-prefix median gap 0.9..1.1s; invalid/conflicting timestamps break runs",
            "native_selection": "earliest qualifying start then shortest prefix meeting sample-count and span floors; endpoints are first/last observed samples inclusive; partial final recording days may qualify for snippet tier",
            "native_clock_precision": "selected native ISO sample times resolved to datetime microseconds; exact sample tick counts remain in hash-verified public numeric source",
            "regular_2s": "observed median on full2-second bins; >=600/900 consecutive occupied bins for20/30min; bins with explicit invalid/conflicting timestamps missing; no interpolation/forward fill",
            "regular_5s": "same screening at5-second bins; >=240/360 consecutive occupied bins for20/30min sensitivity",
            "regular_segment_selection": "first contiguous qualifying run; earliest exact20/30min prefix; startinclusive/endexclusive; constant/ceiling-heavy sequences retained with QC flags; changed timescale must be declared for entropy",
            "interpretation": "engineering signal screening floors; not validated entropy precision or clinical phenotype",
            "entropy": "not computed; use fixed lengths and gap-aware within-run templates; constant and ceiling values are flagged, not excluded",
            "record_combination": "records never concatenated; repeated subjects collapsed only for count summaries",
        },
    }
    for width in (2, 5):
        for minutes in (20, 30):
            stem = f"regular_{width}s_{minutes}min"
            summary[stem + "_qualified_recording_days"] = sum(row[stem + "_candidate"] for row in days)
            summary["patients_with_" + stem + "_candidate"] = sum(row["any_" + stem + "_candidate"] for row in patients)
            summary["patients_with_" + stem + "_on_two_consecutive_recording_days"] = sum(row["any_" + stem + "_multi_day_candidate"] for row in patients)
            summary["six_hour_windows_with_" + stem + "_candidate"] = sum(row[stem + "_candidate"] for row in sixes)
    provenance = {
        "source": SOURCE, "base_url": BASE, "source_manifest_sha256": digest(manifest_file),
        "source_index_sha256": digest(index_file), "base_commit": BASE_COMMIT,
        "executed_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "python": platform.python_version(), "numpy": np.__version__, "pandas": pd.__version__,
        "completion_download_mode": "sequential1MiB_range_recovery_plus_verified_cache" if args.range_downloads else "standard_GET_plus_verified_cache",
        "script_sha256": digest(Path(__file__)),
        "selected_source_count": len(selected), "official_checksum_verified_count": len(selected) - len(errors),
        "files": [{"path": rel, "official_sha256": hashes[rel],
                   "verification": "failed" if rel in errors else "passed",
                   "bytes": (args.cache / rel).stat().st_size if (args.cache / rel).exists() else None}
                  for rel in ["RECORDS", "LICENSE.txt"] + selected],
        "outputs": {name: digest(args.out / name) for name in ["record_log.csv", "day_log.csv", "six_hour_windows.csv", "patient_log.csv", "header_index.csv"]},
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
    (args.out / "source_manifest.json").write_text(json.dumps(provenance, indent=2, allow_nan=False) + "\n")
    shutil.copyfile(index_file, args.out / "RECORDS")
    shutil.copyfile(license_file, args.out / "LICENSE.txt")
    print(json.dumps({k: v for k, v in summary.items() if k != "policies"}, indent=2), flush=True)
    if failed:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
