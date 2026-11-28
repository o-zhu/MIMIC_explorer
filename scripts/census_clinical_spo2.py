#!/usr/bin/env python3
"""Exhaustive, non-imputing MIMIC-IV charted SpO2 eligibility census.

The public demo is the only source this script can download. For a full census,
point --data-root at an already authorized local MIMIC-IV CSV release. The
default output is ignored local-data; patient-level full-release output must
not be published in this public repository. This is an availability audit,
not an entropy calculation or a validated decompensation/recovery phenotype.
"""
from __future__ import annotations

import argparse
import collections
import csv
import datetime as dt
import gzip
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import statistics
import sys
import urllib.request

BASE = "https://physionet.org/files/mimic-iv-demo/2.2/"
TABLES = ["hosp/patients.csv", "hosp/admissions.csv", "icu/icustays.csv",
          "icu/d_items.csv", "icu/chartevents.csv", "icu/procedureevents.csv"]
ITEMS = {220277: "O2 saturation pulseoxymetry", 225792: "Invasive Ventilation",
         227194: "Extubation", 224385: "Intubation",
         225468: "Unplanned Extubation (patient-initiated)",
         225477: "Unplanned Extubation (non-patient initiated)",
         225448: "Percutaneous Tracheostomy", 226237: "Open Tracheostomy"}
HOUR, DAY = 3600, 86400
EPOCH = dt.datetime(1970, 1, 1)
POLICY = {
    "version": "clinical-spo2-census-1.0",
    "source_itemid": 220277,
    "source_type": "charted_icu_ehr_not_continuous_monitor_numerics",
    "validity": "finite 0 < SpO2 <= 100 percent; values below 50 flagged, retained",
    "duplicates": "same-time identical values collapse; conflicting values exclude that timestamp",
    "time": "charttime; exact half-open [start,end) windows; no imputation or concatenation across gaps",
    "dense_day": {"minutes": 1440, "min_occupied": 1152, "max_missing_run_minutes": 30,
                  "min_contiguous_minutes": 200, "strong_contiguous_minutes": 1000},
    "dense_6h": {"minutes": 360, "min_occupied": 288, "max_missing_run_minutes": 10,
                 "min_contiguous_minutes": 200},
    "sparse_hourly_day": {"full_24h_required": True, "min_occupied_hours": 18,
                           "max_missing_run_hours": 4,
                           "across_day_requires_consecutive_days": 2,
                           "interpretation": "descriptive charted trajectories only; NOT daily SampEn eligibility"},
    "ventilation": "procedureevents item 225792; overlapping/touching intervals merged; onset is documentation, not confirmed respiratory decompensation",
    "recovery": "explicit planned extubation item 227194 plus 48h in same ICU alive with no documented reinvasive ventilation/intubation/tracheostomy and >=36/48 occupied SpO2 hours; provisional proxy only",
    "pre_event_windows_hours": [[-6, 0], [-7, -1], [-12, -6], [-24, -12]],
    "prospective_availability": "window end is prediction cutoff; only raw observations with known storetime <= cutoff are deduplicated and retained; charttime-only retrospective quality is reported separately",
    "threshold_status": "prespecified engineering screening choices, not universally validated SampEn cutoffs",
}


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def seconds(value: str) -> int | None:
    if not value:
        return None
    return round((dt.datetime.fromisoformat(value) - EPOCH).total_seconds())


def stamp(value: int | None) -> str:
    return "" if value is None else (EPOCH + dt.timedelta(seconds=int(value))).isoformat(sep=" ")


def resolve(root: Path, rel: str) -> Path:
    for p in (root / (rel + ".gz"), root / rel):
        if p.is_file():
            return p
    raise FileNotFoundError(f"Required table unavailable: {root / rel}[.gz]")


def rows(path: Path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", newline="", encoding="utf-8-sig") as f:
        yield from csv.DictReader(f)


def write_csv(path: Path, records: list[dict], empty_fields: list[str] | None = None):
    fields = list(dict.fromkeys(k for r in records for k in r)) or empty_fields or ["status"]
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(records)


def download_demo(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    names = [x + ".gz" for x in TABLES] + ["LICENSE.txt", "README.txt", "demo_subject_id.csv"]
    checksum_file = root / "SHA256SUMS.txt"
    if not checksum_file.exists():
        checksum_file.write_bytes(urllib.request.urlopen(BASE + "SHA256SUMS.txt", timeout=60).read())
    expected = {line.split(None, 1)[1].strip().lstrip("*"): line.split()[0]
                for line in checksum_file.read_text().splitlines() if line.strip()}
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            temp = path.with_suffix(path.suffix + ".part")
            with urllib.request.urlopen(BASE + name, timeout=120) as r, temp.open("wb") as f:
                for chunk in iter(lambda: r.read(1 << 20), b""):
                    f.write(chunk)
            temp.replace(path)
        if sha256(path) != expected[name]:
            raise RuntimeError(f"Official checksum mismatch: {name}")
        print(f"Verified {name}", flush=True)


def longest_run(bits: list[bool], wanted: bool) -> int:
    best = current = 0
    for bit in bits:
        current = current + 1 if bit == wanted else 0
        best = max(best, current)
    return best


def quality(points: list[tuple], start: int, end: int) -> dict:
    """Coverage uses observed bins; boundary gaps and partial exposure stay visible."""
    selected = [(t, v, stored) for t, v, stored in points if start <= t < end]
    nmin = max(0, math.ceil((end - start) / 60))
    nhour = max(0, math.ceil((end - start) / HOUR))
    mb = [False] * nmin
    hb = [False] * nhour
    for t, _, _ in selected:
        mb[(t - start) // 60] = True
        hb[(t - start) // HOUR] = True
    values = [v for _, v, _ in selected]
    deltas = [(b[0] - a[0]) / 60 for a, b in zip(selected, selected[1:])]
    maxgap = longest_run(mb, False)
    longest = longest_run(mb, True)
    dense_day = end - start == DAY and sum(mb) >= 1152 and maxgap <= 30 and longest >= 200
    dense_6h = end - start == 6 * HOUR and sum(mb) >= 288 and maxgap <= 10 and longest >= 200
    sparse = end - start == DAY and sum(hb) >= 18 and longest_run(hb, False) <= 4
    return {"window_start": stamp(start), "window_end": stamp(end),
            "duration_hours": round((end - start) / HOUR, 6),
            "full_24h": end - start == DAY,
            "valid_unique_timestamps": len(selected), "occupied_minutes": sum(mb),
            "expected_minutes": nmin, "minute_coverage": round(sum(mb) / nmin, 6) if nmin else 0,
            "max_missing_minutes": maxgap, "longest_contiguous_minutes": longest,
            "occupied_hours": sum(hb), "expected_hours": nhour,
            "max_missing_hours": longest_run(hb, False),
            "median_native_interval_minutes": round(statistics.median(deltas), 6) if deltas else "",
            "max_native_interval_minutes": round(max(deltas), 6) if deltas else "",
            "spo2_min": min(values) if values else "", "spo2_max": max(values) if values else "",
            "spo2_mean": round(statistics.mean(values), 6) if values else "",
            "spo2_sd": round(statistics.pstdev(values), 6) if len(values) > 1 else "",
            "unique_spo2_values": len(set(values)), "n_below_50": sum(v < 50 for v in values),
            "fraction_at_100": round(sum(v == 100 for v in values) / len(values), 6) if values else "",
            "constant_observed_values": bool(values) and len(set(values)) == 1,
            "dense_day_signal_candidate": dense_day,
            "dense_day_strong_signal_candidate": dense_day and longest >= 1000,
            "dense_6h_signal_candidate": dense_6h,
            "sparse_hourly_day_candidate": sparse,
            "source_type": POLICY["source_type"]}


def consecutive(indices: list[int]) -> bool:
    selected = set(indices)
    return any(i + 1 in selected for i in selected)


def clean_points(raw: list[tuple]) -> tuple[list[tuple], dict]:
    bytime = collections.defaultdict(list)
    for t, value, stored in raw:
        bytime[t].append((value, stored))
    clean, conflicts, redundant = [], 0, 0
    for t in sorted(bytime):
        group = bytime[t]
        distinct = {v for v, _ in group}
        if len(distinct) > 1:
            conflicts += 1
            continue
        redundant += len(group) - 1
        stored = [s for _, s in group if s is not None]
        clean.append((t, group[0][0], min(stored) if stored else None))
    return clean, {"conflicting_timestamps_excluded": conflicts, "redundant_same_value_rows": redundant}


def ingest_chart(db: sqlite3.Connection, path: Path, stays: dict) -> tuple[dict, dict]:
    db.executescript("DROP TABLE IF EXISTS spo2; CREATE TABLE spo2 (stay_id TEXT, hadm_id TEXT, t INTEGER, value REAL, stored INTEGER);")
    totals, perstay = collections.Counter(), collections.defaultdict(collections.Counter)
    batch = []
    for row in rows(path):
        totals["chartevents_rows_scanned"] += 1
        if row["itemid"] != "220277":
            continue
        totals["spo2_rows_selected"] += 1
        sid = row.get("stay_id", "")
        c = perstay[sid]
        c["source_spo2_rows"] += 1
        if sid not in stays:
            c["excluded_unknown_stay"] += 1
            totals["excluded_unknown_stay"] += 1
            continue
        stay = stays[sid]
        if row["subject_id"] != stay["subject_id"] or row["hadm_id"] != stay["hadm_id"]:
            raise ValueError("Mismatched subject/admission/stay identity in chartevents")
        try:
            t, stored = seconds(row["charttime"]), seconds(row.get("storetime", ""))
            value = float(row["valuenum"])
        except (ValueError, TypeError):
            c["excluded_invalid_numeric_or_time"] += 1
            totals["excluded_invalid_numeric_or_time"] += 1
            continue
        if t is None or not math.isfinite(value) or not 0 < value <= 100:
            c["excluded_invalid_numeric_or_time"] += 1
            totals["excluded_invalid_numeric_or_time"] += 1
            continue
        if row.get("valueuom", "").lower().strip() not in {"%", "percent", ""}:
            c["excluded_wrong_unit"] += 1
            totals["excluded_wrong_unit"] += 1
            continue
        if not stay["_in"] <= t < stay["_out"]:
            c["excluded_outside_icu_interval"] += 1
            totals["excluded_outside_icu_interval"] += 1
            continue
        c["valid_source_rows_before_deduplication"] += 1
        totals["valid_source_rows_before_deduplication"] += 1
        if row.get("warning", "") == "1":
            c["warning_flag_rows_retained"] += 1
        batch.append((sid, stay["hadm_id"], t, value, stored))
        if len(batch) >= 100000:
            db.executemany("INSERT INTO spo2 VALUES (?,?,?,?,?)", batch)
            db.commit()
            batch.clear()
    db.executemany("INSERT INTO spo2 VALUES (?,?,?,?,?)", batch)
    db.executescript("CREATE INDEX spo2_stay_time ON spo2(stay_id,t); CREATE INDEX spo2_admission_time ON spo2(hadm_id,t);")
    db.commit()
    return dict(totals), perstay


def merge_intervals(entries: list[dict]) -> list[dict]:
    result = []
    for e in sorted(entries, key=lambda x: (x["_start"], x["_end"])):
        if result and e["_start"] <= result[-1]["_end"]:
            result[-1]["_end"] = max(result[-1]["_end"], e["_end"])
            result[-1]["source_row_count"] += 1
            result[-1]["orderids"].append(e["orderid"])
        else:
            result.append({"_start": e["_start"], "_end": e["_end"],
                           "source_row_count": 1, "orderids": [e["orderid"]]})
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data-root", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("local-data/spo2-clinical-census"))
    ap.add_argument("--dataset-label", default="mimic-iv-authorized-local")
    ap.add_argument("--download-demo", action="store_true")
    ap.add_argument("--base-commit", default="")
    args = ap.parse_args()
    root, out = args.data_root.resolve(), args.out.resolve()
    if args.download_demo:
        if args.dataset_label != "mimic-iv-demo-2.2":
            ap.error("--download-demo requires --dataset-label mimic-iv-demo-2.2")
        download_demo(root)
    if args.dataset_label != "mimic-iv-demo-2.2" and "local-data" not in out.parts:
        ap.error("Non-demo patient-level output must be within a local-data directory, not a publishable repository path")
    out.mkdir(parents=True, exist_ok=True)
    paths = {rel: resolve(root, rel) for rel in TABLES}
    expected = {}
    if (root / "SHA256SUMS.txt").exists():
        expected = {line.split(None, 1)[1].strip().lstrip("*"): line.split()[0]
                    for line in (root / "SHA256SUMS.txt").read_text().splitlines() if line.strip()}
    sources = []
    for rel, path in paths.items():
        digest = sha256(path)
        key = str(path.relative_to(root))
        verified = key in expected and expected[key] == digest
        if key in expected and not verified:
            raise RuntimeError(f"Official checksum mismatch: {key}")
        if args.dataset_label == "mimic-iv-demo-2.2" and not verified:
            raise RuntimeError("Public-demo labeling requires an official checksum-verified input")
        sources.append({"file": key, "bytes": path.stat().st_size, "sha256": digest,
                        "official_checksum_verified": verified,
                        "source_url": BASE + key if args.dataset_label == "mimic-iv-demo-2.2" else "authorized_local_input"})
    patients = {r["subject_id"]: r for r in rows(paths["hosp/patients.csv"])}
    admissions = {r["hadm_id"]: r for r in rows(paths["hosp/admissions.csv"])}
    stays = {r["stay_id"]: r for r in rows(paths["icu/icustays.csv"])}
    dictionary = {int(r["itemid"]): r for r in rows(paths["icu/d_items.csv"])}
    for itemid, label in ITEMS.items():
        if itemid not in dictionary or dictionary[itemid]["label"].lower() != label.lower():
            raise ValueError(f"Unexpected item definition {itemid}; inspect release dictionary")
    for stay in stays.values():
        stay["_in"], stay["_out"] = seconds(stay["intime"]), seconds(stay["outtime"])
        if stay["_in"] is None or stay["_out"] is None or stay["_out"] <= stay["_in"]:
            raise ValueError("Invalid ICU interval")
        admission = admissions[stay["hadm_id"]]
        if admission["subject_id"] != stay["subject_id"] or stay["subject_id"] not in patients:
            raise ValueError("Mismatched admission/stay identity")
    db = sqlite3.connect(root / "spo2_census_work.sqlite")
    totals, perstay = ingest_chart(db, paths["icu/chartevents.csv"], stays)
    proc = collections.defaultdict(list)
    proc_audit = collections.Counter()
    for row in rows(paths["icu/procedureevents.csv"]):
        proc_audit["rows_scanned"] += 1
        item = int(row["itemid"])
        if item not in ITEMS or item == 220277:
            continue
        proc_audit["respiratory_rows_selected"] += 1
        if row.get("statusdescription", "").lower() in {"rewritten", "cancelled", "canceled"}:
            proc_audit["excluded_cancelled_or_rewritten"] += 1
            continue
        if row["stay_id"] not in stays:
            proc_audit["excluded_unknown_stay"] += 1
            continue
        stay = stays[row["stay_id"]]
        if row["subject_id"] != stay["subject_id"] or row["hadm_id"] != stay["hadm_id"]:
            raise ValueError("Mismatched procedure identity")
        start, end = seconds(row["starttime"]), seconds(row["endtime"])
        if start is None or end is None or end < start:
            proc_audit["excluded_invalid_interval"] += 1
            continue
        proc[row["stay_id"]].append({**row, "_item": item, "_start": start, "_end": end})
    daylog, staylog, interval_log, eventlog = [], [], [], []
    admission_stays = collections.defaultdict(list)
    for sid, stay in sorted(stays.items(), key=lambda kv: (kv[1]["subject_id"], kv[1]["_in"])):
        admission = admissions[stay["hadm_id"]]
        ident = {"subject_id": stay["subject_id"], "hadm_id": stay["hadm_id"], "stay_id": sid}
        raw = db.execute("SELECT t,value,stored FROM spo2 WHERE stay_id=? ORDER BY t", (sid,)).fetchall()
        points, duplicate_stats = clean_points(raw)
        admission_stays[stay["hadm_id"]].append(sid)
        q = quality(points, stay["_in"], stay["_out"])
        dlist = []
        for day, begin in enumerate(range(stay["_in"], stay["_out"], DAY), 1):
            dq = quality(points, begin, min(begin + DAY, stay["_out"]))
            d = {**ident, "anchor": "icu", "day_index": day, **dq}
            daylog.append(d)
            dlist.append(d)
        inv = merge_intervals([r for r in proc[sid] if r["_item"] == 225792])
        ext = [r for r in proc[sid] if r["_item"] in {227194, 225468, 225477}]
        for i, interval in enumerate(inv, 1):
            interval_log.append({**ident, "episode_index": i, "starttime": stamp(interval["_start"]),
                                 "endtime": stamp(interval["_end"]), "source_itemid": 225792,
                                 "source_row_count": interval["source_row_count"],
                                 "source_orderids": ";".join(interval["orderids"]),
                                 "phenotype": "documented_invasive_ventilation_interval"})
        base = {**ident, "intime": stay["intime"], "outtime": stay["outtime"],
                "admittime": admission["admittime"], "dischtime": admission["dischtime"],
                "first_careunit": stay.get("first_careunit", ""),
                "admission_type": admission["admission_type"],
                **dict(perstay[sid]), **duplicate_stats,
                "spo2_unique_valid_timestamps": len(points),
                "first_spo2_time": stamp(points[0][0]) if points else "",
                "last_spo2_time": stamp(points[-1][0]) if points else "",
                **{k: v for k, v in q.items() if k not in {"window_start", "window_end", "full_24h"}},
                "full_icu_days": sum(d["full_24h"] for d in dlist),
                "dense_qualified_icu_days": sum(d["dense_day_signal_candidate"] for d in dlist),
                "sparse_qualified_icu_days": sum(d["sparse_hourly_day_candidate"] for d in dlist),
                "two_consecutive_dense_icu_days": consecutive([d["day_index"] for d in dlist if d["dense_day_signal_candidate"]]),
                "two_consecutive_sparse_icu_days": consecutive([d["day_index"] for d in dlist if d["sparse_hourly_day_candidate"]]),
                "documented_invasive_ventilation_episodes": len(inv),
                "documented_planned_extubations": sum(r["_item"] == 227194 for r in ext),
                "documented_unplanned_extubations": sum(r["_item"] != 227194 for r in ext),
                "confirmed_decompensation": "unknown_requires_adjudication",
                "confirmed_significant_recovery": "unknown_requires_adjudication"}
        staylog.append(base)
        anchors = [("ventilation_onset_candidate", r["_start"], r) for r in inv]
        anchors += [("extubation_recovery_candidate" if r["_item"] == 227194 else "unplanned_extubation", r["_start"], r) for r in ext]
        for event_type, t, source in sorted(anchors, key=lambda x: x[1]):
            event = {**ident, "event_type": event_type, "anchor_time": stamp(t),
                     "documented_endtime": stamp(source["_end"]), "intime": stay["intime"], "outtime": stay["outtime"],
                     "admittime": admission["admittime"], "dischtime": admission["dischtime"],
                     "hours_since_icu_admission": round((t - stay["_in"]) / HOUR, 6),
                     "anchor_within_icu_interval": stay["_in"] <= t < stay["_out"],
                     "source_itemid": 225792 if event_type == "ventilation_onset_candidate" else source["_item"],
                     "initial_or_early_ventilation_uncertain_prevalence": event_type == "ventilation_onset_candidate" and t <= stay["_in"] + HOUR,
                     "confirmed_decompensation": "unknown_requires_adjudication",
                     "confirmed_significant_recovery": "unknown_requires_adjudication",
                     "clinical_event_time_precision": "documented_chart_time_not_verified_physiologic_onset",
                     "surgical_careunit_flag": any(x in stay.get("first_careunit", "").lower() for x in ["surgical", "cardiac vascular", "trauma"])}
            for prefix, h0, h1 in [("pre6h", -6, 0), ("buffered_pre6h", -7, -1), ("pre6to12h", -12, -6), ("pre12to24h", -24, -12)]:
                start, end = t + h0 * HOUR, t + h1 * HOUR
                wq = quality(points, start, end)
                contained = stay["_in"] <= start and end <= stay["_out"]
                event[prefix + "_fully_in_icu"] = contained
                for key in ["window_start", "window_end", "valid_unique_timestamps", "occupied_minutes", "minute_coverage", "longest_contiguous_minutes", "max_missing_minutes", "occupied_hours", "dense_6h_signal_candidate"]:
                    event[prefix + "_" + key] = wq[key]
                event[prefix + "_charted_after_anchor"] = sum(start <= x[0] < end and x[2] is not None and x[2] > t for x in points)
                event[prefix + "_unknown_storetime"] = sum(start <= x[0] < end and x[2] is None for x in points)
                event[prefix + "_prediction_cutoff"] = stamp(end)
                event[prefix + "_documented_after_prediction_cutoff"] = sum(start <= x[0] < end and x[2] is not None and x[2] > end for x in points)
                available_points, available_duplicates = clean_points([x for x in raw if start <= x[0] < end and x[2] is not None and x[2] <= end])
                available_quality = quality(available_points, start, end)
                for key in ["valid_unique_timestamps", "occupied_minutes", "minute_coverage", "longest_contiguous_minutes", "max_missing_minutes", "occupied_hours"]:
                    event[prefix + "_as_available_at_cutoff_" + key] = available_quality[key]
                event[prefix + "_as_available_at_cutoff_conflicting_timestamps_excluded"] = available_duplicates["conflicting_timestamps_excluded"]
                event[prefix + "_as_available_at_cutoff_entropy_signal_candidate"] = (contained and stay["_in"] <= t < stay["_out"] and available_quality["dense_6h_signal_candidate"])
                event[prefix + "_overlaps_prior_invasive_ventilation"] = any(max(start, r["_start"]) < min(end, r["_end"]) for r in inv)
                event[prefix + "_entropy_signal_candidate"] = (contained and stay["_in"] <= t < stay["_out"] and wq["dense_6h_signal_candidate"])
            event["incident_ventilation_anchor_with_6h_no_documented_invasive_lookback_candidate"] = (
                event_type == "ventilation_onset_candidate" and event["anchor_within_icu_interval"]
                and event["pre6h_fully_in_icu"] and not event["pre6h_overlaps_prior_invasive_ventilation"])
            if event_type != "ventilation_onset_candidate":
                target = t + 48 * HOUR
                death = seconds(admission.get("deathtime", ""))
                revent = any(t <= r["_start"] <= target for r in inv)
                intubation = any(r["_item"] == 224385 and t <= r["_start"] <= target for r in proc[sid])
                trach = any(r["_item"] in {225448, 226237} and r["_start"] <= target for r in proc[sid])
                continuous_inv = any(r["_start"] <= t and r["_end"] > t + HOUR for r in inv)
                end_supported = any(abs(r["_end"] - t) <= HOUR for r in inv)
                fq = quality(points, t, target)
                observed = target <= stay["_out"] and target <= seconds(admission["dischtime"])
                alive = (death is not None and death > target) or (death is None and admission.get("hospital_expire_flag") == "0")
                recovery_proxy = (event_type == "extubation_recovery_candidate" and observed and alive and end_supported
                                  and not (revent or intubation or trach or continuous_inv) and fq["occupied_hours"] >= 36)
                event.update({"planned_extubation": event_type == "extubation_recovery_candidate",
                              "ventilation_end_within_1h": end_supported,
                              "followup_48h_fully_in_same_icu": observed,
                              "followup_48h_alive": "unknown" if death is None and admission.get("hospital_expire_flag") != "0" else alive,
                              "documented_reinvasive_within_48h": revent,
                              "documented_reintubation_within_48h": intubation,
                              "tracheostomy_documented_by_48h": trach,
                              "invasive_interval_continues_over_1h_after_extubation": continuous_inv,
                              "followup_48h_observed_spo2_hours": fq["occupied_hours"],
                              "recovery_proxy_48h_observed_no_documented_reinvasive": recovery_proxy,
                              "recovery_followup_status": "provisional_observed_proxy" if recovery_proxy else "event_or_documentation_conflict" if revent or intubation or not alive or trach or continuous_inv else "censored_or_insufficient_observation"})
            eventlog.append(event)
    # Admission windows retain non-ICU periods as missing; no transfer-gap bridging.
    admissionlog = []
    for hadm, admission in sorted(admissions.items(), key=lambda kv: (kv[1]["subject_id"], kv[1]["admittime"])):
        sids = admission_stays[hadm]
        points, dup = clean_points(db.execute("SELECT t,value,stored FROM spo2 WHERE hadm_id=? ORDER BY t", (hadm,)).fetchall())
        start, end = seconds(admission["admittime"]), seconds(admission["dischtime"])
        if start is None or end is None or end < start:
            raise ValueError("Invalid admission interval")
        points = [p for p in points if start <= p[0] < end]
        ident = {"subject_id": admission["subject_id"], "hadm_id": hadm, "stay_id": ""}
        dlist = []
        for day, begin in enumerate(range(start, end, DAY), 1):
            dq = quality(points, begin, min(begin + DAY, end))
            d = {**ident, "anchor": "hospital", "day_index": day, **dq}
            dlist.append(d)
            daylog.append(d)
        aq = quality(points, start, end)
        admissionlog.append({k: admission.get(k, "") for k in ["subject_id", "hadm_id", "admittime", "dischtime", "deathtime", "admission_type", "hospital_expire_flag"]} | {
            "icu_stay_count": len(sids), "icu_stay_ids": ";".join(sids),
            "spo2_unique_valid_timestamps": len(points),
            "dense_qualified_hospital_days": sum(d["dense_day_signal_candidate"] for d in dlist),
            "sparse_qualified_hospital_days": sum(d["sparse_hourly_day_candidate"] for d in dlist),
            "two_consecutive_dense_hospital_days": consecutive([d["day_index"] for d in dlist if d["dense_day_signal_candidate"]]),
            "two_consecutive_sparse_hospital_days": consecutive([d["day_index"] for d in dlist if d["sparse_hourly_day_candidate"]]),
            "charted_spo2_source_scope": "ICU chartevents only; ward gaps remain unobserved",
            "max_missing_minutes": aq["max_missing_minutes"],
            "longest_contiguous_minutes": aq["longest_contiguous_minutes"]})
    subjectlog = []
    subject_stays, subject_admissions, subject_events = (collections.defaultdict(list) for _ in range(3))
    for r in staylog:
        subject_stays[r["subject_id"]].append(r)
    for r in admissionlog:
        subject_admissions[r["subject_id"]].append(r)
    for r in eventlog:
        subject_events[r["subject_id"]].append(r)
    for subject_id, p in sorted(patients.items()):
        sl = subject_stays[subject_id]
        al = subject_admissions[subject_id]
        el = subject_events[subject_id]
        subjectlog.append({"subject_id": subject_id, "gender": p["gender"], "anchor_age": p["anchor_age"],
            "admission_count": len(al), "icu_stay_count": len(sl),
            "spo2_unique_valid_timestamps": sum(r["spo2_unique_valid_timestamps"] for r in sl),
            "two_consecutive_dense_icu_days": any(r["two_consecutive_dense_icu_days"] for r in sl),
            "two_consecutive_sparse_icu_days": any(r["two_consecutive_sparse_icu_days"] for r in sl),
            "two_consecutive_dense_hospital_days": any(r["two_consecutive_dense_hospital_days"] for r in al),
            "two_consecutive_sparse_hospital_days": any(r["two_consecutive_sparse_hospital_days"] for r in al),
            "documented_ventilation_onsets": sum(r["event_type"] == "ventilation_onset_candidate" for r in el),
            "planned_extubation_candidates": sum(r["event_type"] == "extubation_recovery_candidate" for r in el),
            "observed_48h_recovery_proxies": sum(bool(r.get("recovery_proxy_48h_observed_no_documented_reinvasive")) for r in el),
            "pre_ventilation_dense_6h_candidates": sum(r["event_type"] == "ventilation_onset_candidate" and r["pre6h_entropy_signal_candidate"] for r in el),
            "pre_recovery_dense_6h_candidates": sum(r["event_type"] == "extubation_recovery_candidate" and r["pre6h_entropy_signal_candidate"] for r in el),
            "daily_sample_entropy_eligible_from_available_charted_data": any(r["two_consecutive_dense_icu_days"] for r in sl),
            "confirmed_decompensation": "unknown_requires_adjudication",
            "confirmed_significant_recovery": "unknown_requires_adjudication"})
    db.close()
    outputs = {"subjects.csv": subjectlog, "admissions.csv": admissionlog, "stays.csv": staylog,
               "days.csv": daylog, "events.csv": eventlog, "ventilation_intervals.csv": interval_log}
    for name, entries in outputs.items():
        write_csv(out / name, entries, ["subject_id", "hadm_id", "stay_id", "status"])
    policy_json = json.dumps(POLICY, sort_keys=True, separators=(",", ":"))
    summary = {"dataset": args.dataset_label, "scope": "every input subject, admission, and ICU stay; no sampling cap",
        "base_commit": args.base_commit, "patients": len(subjectlog), "hospital_admissions": len(admissionlog),
        "icu_stays": len(staylog), "patients_with_any_valid_spo2": sum(r["spo2_unique_valid_timestamps"] > 0 for r in subjectlog),
        "stays_with_any_valid_spo2": sum(r["spo2_unique_valid_timestamps"] > 0 for r in staylog),
        "valid_unique_spo2_timestamps": sum(r["spo2_unique_valid_timestamps"] for r in staylog),
        "conflicting_timestamps_excluded": sum(r["conflicting_timestamps_excluded"] for r in staylog),
        "redundant_same_value_rows": sum(r["redundant_same_value_rows"] for r in staylog),
        "max_longest_contiguous_minute_bins_any_stay": max((r["longest_contiguous_minutes"] for r in staylog), default=0),
        "patients_two_consecutive_dense_icu_days": sum(r["two_consecutive_dense_icu_days"] for r in subjectlog),
        "patients_two_consecutive_sparse_icu_days": sum(r["two_consecutive_sparse_icu_days"] for r in subjectlog),
        "patients_two_consecutive_sparse_hospital_days": sum(r["two_consecutive_sparse_hospital_days"] for r in subjectlog),
        "documented_ventilation_episodes": len(interval_log),
        "ventilation_anchors_with_full_6h_no_documented_invasive_lookback_candidates": sum(r["incident_ventilation_anchor_with_6h_no_documented_invasive_lookback_candidate"] for r in eventlog),
        "initial_or_early_ventilation_uncertain_prevalence": sum(r["initial_or_early_ventilation_uncertain_prevalence"] for r in eventlog),
        "planned_extubation_candidates": sum(r["event_type"] == "extubation_recovery_candidate" for r in eventlog),
        "unplanned_extubations": sum(r["event_type"] == "unplanned_extubation" for r in eventlog),
        "observed_48h_recovery_proxies": sum(bool(r.get("recovery_proxy_48h_observed_no_documented_reinvasive")) for r in eventlog),
        "pre_ventilation_dense_6h_candidates": sum(r["pre_ventilation_dense_6h_candidates"] for r in subjectlog),
        "pre_recovery_dense_6h_candidates": sum(r["pre_recovery_dense_6h_candidates"] for r in subjectlog),
        "icu_day_windows": sum(r["anchor"] == "icu" for r in daylog),
        "full_icu_day_windows": sum(r["anchor"] == "icu" and r["full_24h"] for r in daylog),
        "sparse_qualified_icu_day_windows": sum(r["anchor"] == "icu" and r["sparse_hourly_day_candidate"] for r in daylog),
        "hospital_day_windows": sum(r["anchor"] == "hospital" for r in daylog),
        "full_hospital_day_windows": sum(r["anchor"] == "hospital" and r["full_24h"] for r in daylog),
        "sparse_qualified_hospital_day_windows": sum(r["anchor"] == "hospital" and r["sparse_hourly_day_candidate"] for r in daylog),
        "median_of_stay_median_chart_intervals_minutes": statistics.median(r["median_native_interval_minutes"] for r in staylog if r["median_native_interval_minutes"] != "") if any(r["median_native_interval_minutes"] != "" for r in staylog) else None,
        "chart_scan": totals, "procedure_scan": dict(proc_audit),
        "policy_sha256": hashlib.sha256(policy_json.encode()).hexdigest(),
        "outputs": {name: {"rows": len(entries), "sha256": sha256(out / name)} for name, entries in outputs.items()},
        "census_completed_for_all_supplied_inputs": True,
        "full_mimic_iv_census_completed": False,
        "full_release_completeness": "not_a_full_release" if args.dataset_label == "mimic-iv-demo-2.2" else "requires_external_release_inventory_verification",
        "source_type": POLICY["source_type"],
        "limitations": ["Demo counts do not describe the full MIMIC-IV release.",
            "Charted measurements do not establish monitor-level SpO2 variability.",
            "No waveform linkage is implied; join exact subject/admission identity and timestamps separately.",
            "Invasive ventilation documentation includes planned/postoperative support; respiratory decompensation requires adjudication.",
            "The 48h extubation proxy is provisional; absence of a recorded intervention does not prove physiologic recovery.",
            "No SampEn values are computed; finite-template counts and estimator stability must be audited in a later analysis."]}
    manifest = {"dataset": args.dataset_label, "source_url": BASE if args.dataset_label == "mimic-iv-demo-2.2" else "authorized_local_input",
                "source_checksums": sources, "dictionary_items": {str(k): dictionary[k] for k in ITEMS},
                "policy": POLICY, "policy_sha256": summary["policy_sha256"], "script_sha256": sha256(Path(__file__)),
                "python_version": sys.version, "base_commit": args.base_commit,
                "time_generated_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                "license": "ODbL 1.0 for public demo; authorized full release retains its original restrictions"}
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
