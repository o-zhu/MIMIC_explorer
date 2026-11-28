#!/usr/bin/env python3
"""Join the two measured public censuses by identity AND observed time intervals.

Rebuild admission/ICU day windows from actual numeric timestamps. Do not attach
an event from another admission of the same patient. Full clinical inputs and
their derived rows belong in an authorized private output directory.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import csv
import datetime as dt
import hashlib
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

from census_waveform_spo2 import load_native, quality, runs

BASE_COMMIT = "fa04f4c23ace7b7838edb261a8296a61687102ef"
EPOCH = dt.datetime(1970, 1, 1)
DAY = 86400


def read_csv(path):
    with Path(path).open(newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path, rows, empty_fields=()):
    fields = list(dict.fromkeys(k for r in rows for k in r)) or list(empty_fields)
    with Path(path).open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def digest(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def truth(x):
    return str(x).lower() in ("true", "1")


def number(x):
    return int(float(x)) if str(x).strip() else 0


def timestamp(x):
    return (dt.datetime.fromisoformat(x) - EPOCH).total_seconds()


def iso(x):
    return (EPOCH + dt.timedelta(seconds=float(x))).isoformat(timespec="milliseconds")


def key(row):
    return str(row["subject_id"]), str(row.get("hadm_id", ""))


def consecutive(values):
    return max((b - a for a, b in runs(np.asarray(values, dtype=bool))), default=0)


def grid_values(points, start, end, step):
    """Full bins only; no partial terminal bin, interpolation, or forward fill."""
    n = max(0, int(math.floor((end - start) / step + 1e-8)))
    out = np.full(n, np.nan)
    if not n or points.empty:
        return out
    p = points[(points.t >= start) & (points.t < start + n * step)]
    if p.empty:
        return out
    index = np.floor((p.t.to_numpy() - start) / step).astype(int)
    finite = np.isfinite(p.v.to_numpy())
    medians = pd.Series(p.v.to_numpy()[finite], index=index[finite]).groupby(level=0).median()
    out[medians.index.to_numpy(int)] = medians.to_numpy(float)
    if step in (2, 5):
        out[index[~finite]] = np.nan
    return out


def segment_grid_quality(points, start, end, step):
    values = grid_values(points, start, end, step)
    rr = runs(np.isfinite(values))
    longest = max((b - a for a, b in rr), default=0)
    result = {"observed_bins": int(np.isfinite(values).sum()),
              "expected_full_bins": len(values), "longest_contiguous_bins": longest}
    for minutes in (20, 30):
        n = minutes * 60 // step
        prefix = f"segment_{minutes}min"
        selected = next(((a, a + n) for a, b in rr if b - a >= n), None)
        result[prefix + "_candidate"] = selected is not None
        if selected:
            a, b = selected
            x = values[a:b]
            result.update({prefix + "_starttime": iso(start + a * step),
                           prefix + "_endtime_exclusive": iso(start + b * step),
                           prefix + "_samples": n,
                           prefix + "_sd": float(np.std(x, ddof=1)),
                           prefix + "_constant_signal": bool(np.all(x == x[0])),
                           prefix + "_fraction_100": float(np.mean(x == 100))})
        else:
            for field in ("starttime", "endtime_exclusive", "samples", "sd", "constant_signal", "fraction_100"):
                result[prefix + "_" + field] = ""
    return result


def window_quality(points, start, end, full_day=False, six_hour=False):
    result = {"window_start": iso(start), "window_end": iso(end),
              "full_24h": full_day, "duration_hours": (end - start) / 3600}
    for step in (2, 5):
        result.update({f"grid_{step}s_" + k: v for k, v in segment_grid_quality(points, start, end, step).items()})
    values = grid_values(points, start, end, 60)
    expected = 1440 if full_day else len(values)
    q = quality(values, expected, full_day or six_hour, 10 if six_hour else 30) if expected else {}
    for name in ("observed_minutes", "coverage", "longest_missing_minutes", "longest_valid_minutes", "qualified", "qualified_1000"):
        result["minute_" + name] = q.get(name, "")
    return result


def load_linked_points(records, cache, stays, admission):
    """Keep only exact-admission values inside verified same-admission ICU stays."""
    frames, barriers = [], []
    for record in records:
        if record.get("status") != "measured":
            continue
        folder = cache / record["record_path"]
        header_path = folder / (record["record_id"] + ".hea")
        numeric_path = folder / (record["record_id"] + "n.csv.gz")
        if digest(header_path) != record["header_sha256"] or digest(numeric_path) != record["numerics_sha256"]:
            raise ValueError("Linkage source differs from the verified waveform census")
        h, rel, value, bad = load_native(cache, record["record_path"])
        if (str(h["subject_id"]), str(h["hadm_id"])) != key(admission):
            raise ValueError("Header and clinical identity mismatch")
        t = (h["start"] - EPOCH).total_seconds() + rel
        bt = (h["start"] - EPOCH).total_seconds() + bad
        valid = np.isfinite(t) & np.isfinite(value) & (value > 0) & (value <= 100)
        valid &= (rel >= 0) & (rel < h["duration_seconds"])
        valid &= (t >= timestamp(admission["admittime"])) & (t < timestamp(admission["dischtime"]))
        in_icu = np.zeros(len(t), dtype=bool)
        bad_in_icu = np.zeros(len(bt), dtype=bool)
        for stay in stays:
            in_icu |= (t >= timestamp(stay["intime"])) & (t < timestamp(stay["outtime"]))
            bad_in_icu |= (bt >= timestamp(stay["intime"])) & (bt < timestamp(stay["outtime"]))
        valid &= in_icu
        frames.append(pd.DataFrame({"t": t[valid], "v": value[valid]}))
        bad_in_icu &= (bt >= timestamp(admission["admittime"])) & (bt < timestamp(admission["dischtime"]))
        barriers.extend(bt[bad_in_icu].tolist())
    if not frames:
        return pd.DataFrame({"t": np.array([], float), "v": np.array([], float)}), 0
    frame = pd.concat(frames, ignore_index=True)
    grouped = frame.groupby("t")["v"]
    conflicts = grouped.nunique() > 1
    values = grouped.median()
    barriers.extend(conflicts.index[conflicts].to_numpy().tolist())
    clean = pd.DataFrame({"t": values.index.to_numpy(), "v": values.to_numpy()})
    if barriers:
        clean = pd.concat([clean, pd.DataFrame({"t": np.unique(barriers), "v": np.nan})], ignore_index=True)
    return clean.sort_values("t"), int(conflicts.sum())


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--waveform", type=Path, default=Path("audits/spo2/waveform"))
    p.add_argument("--clinical", type=Path, default=Path("audits/spo2/clinical_demo"))
    p.add_argument("--cache", type=Path, default=Path("local-data/waveform"))
    p.add_argument("--out", type=Path, default=Path("audits/spo2"))
    p.add_argument("--support-context", type=Path, help="Optional separately verified respiratory-marker CSV")
    args = p.parse_args()
    csummary = json.loads((args.clinical / "summary.json").read_text())
    public_audits = Path(__file__).resolve().parents[1] / "audits"
    if csummary["dataset"] != "mimic-iv-demo-2.2" and args.out.resolve().is_relative_to(public_audits):
        raise ValueError("Full clinical derivatives require an authorized private output path, not public audits/")
    records = read_csv(args.waveform / "record_log.csv")
    recording_days = read_csv(args.waveform / "day_log.csv")
    admissions = read_csv(args.clinical / "admissions.csv")
    stays = read_csv(args.clinical / "stays.csv")
    subjects = read_csv(args.clinical / "subjects.csv")
    events = read_csv(args.clinical / "events.csv")
    adm = {key(r): r for r in admissions}
    sr, wr, dr, er, mr = (defaultdict(list) for _ in range(5))
    for row in stays:
        sr[key(row)].append(row)
    for row in records:
        wr[key(row)].append(row)
    for row in recording_days:
        dr[str(row["record_id"])].append(row)
    for row in events:
        er[key(row)].append(row)
    if args.support_context:
        for row in read_csv(args.support_context):
            if row.get("marker_class") == "documented_noninvasive_positive_pressure_device":
                mr[key(row)].append(row)
    linkage, linked_days, linked_events, marker_windows, master = [], [], [], [], []
    for record in records:
        identity = key(record)
        a = adm.get(identity)
        matching_stays = []
        status = "no_clinical_admission_in_available_inventory"
        if a and record.get("starttime") and record.get("endtime"):
            start, end = timestamp(record["starttime"]), timestamp(record["endtime"])
            for stay in sr[identity]:
                lo = max(start, timestamp(stay["intime"]), timestamp(a["admittime"]))
                hi = min(end, timestamp(stay["outtime"]), timestamp(a["dischtime"]))
                if lo < hi:
                    matching_stays.append((stay["stay_id"], (hi - lo) / 3600))
            status = "exact_identity_and_icu_time_overlap" if matching_stays else "identity_only_no_icu_time_overlap"
        linkage.append({"subject_id": identity[0], "hadm_id": identity[1], "record_id": record["record_id"],
                        "clinical_identity_match": bool(a), "linkage_status": status,
                        "record_starttime": record.get("starttime", ""), "record_endtime": record.get("endtime", ""),
                        "admittime": a["admittime"] if a else "", "dischtime": a["dischtime"] if a else "",
                        "overlapping_stay_ids": ";".join(x[0] for x in matching_stays),
                        "total_icu_overlap_hours": sum(x[1] for x in matching_stays),
                        "same_admission_documented_events": len(er[identity]) if a else "unknown"})
    link_by_record = {r["record_id"]: r for r in linkage}
    for identity in sorted(set(adm) | set(wr)):
        a, rr = adm.get(identity), wr[identity]
        paired = bool(a and any(link_by_record[r["record_id"]]["linkage_status"] == "exact_identity_and_icu_time_overlap" for r in rr))
        points = pd.DataFrame({"t": np.array([], float), "v": np.array([], float)})
        conflicts = 0
        own_days = []
        if paired:
            points, conflicts = load_linked_points(rr, args.cache, sr[identity], a)
            origins = [("hospital", "", timestamp(a["admittime"]), timestamp(a["dischtime"]))]
            origins += [("icu", s["stay_id"], timestamp(s["intime"]), timestamp(s["outtime"])) for s in sr[identity]]
            for anchor, stay_id, begin, stop in origins:
                for day_index in range(int(math.ceil((stop - begin) / DAY))):
                    start, end = begin + day_index * DAY, min(begin + (day_index + 1) * DAY, stop)
                    window_points = points
                    if anchor == "icu":
                        window_points = points[(points.t >= begin) & (points.t < stop)]
                    row = {"subject_id": identity[0], "hadm_id": identity[1], "stay_id": stay_id,
                           "anchor": anchor, "day_index": day_index + 1,
                           **window_quality(window_points, start, end, abs(end - start - DAY) < 1e-6)}
                    own_days.append(row)
                    linked_days.append(row)
        native20 = native30 = regular2 = regular5 = regular2_20 = regular5_20 = dense = False
        for record in rr:
            dd = sorted(dr[record["record_id"]], key=lambda x: number(x["recording_day"]))
            native20 |= consecutive([truth(d.get("native_20min_candidate")) for d in dd]) >= 2
            native30 |= consecutive([truth(d.get("native_30min_candidate")) for d in dd]) >= 2
            regular2 |= consecutive([truth(d.get("regular_2s_30min_candidate")) for d in dd]) >= 2
            regular5 |= consecutive([truth(d.get("regular_5s_30min_candidate")) for d in dd]) >= 2
            regular2_20 |= consecutive([truth(d.get("regular_2s_20min_candidate")) for d in dd]) >= 2
            regular5_20 |= consecutive([truth(d.get("regular_5s_20min_candidate")) for d in dd]) >= 2
            dense |= consecutive([truth(d.get("qualified")) for d in dd]) >= 2
        hospital_days = [d for d in own_days if d["anchor"] == "hospital"]
        hospital2 = consecutive([d["grid_2s_segment_30min_candidate"] for d in hospital_days]) >= 2
        hospital5 = consecutive([d["grid_5s_segment_30min_candidate"] for d in hospital_days]) >= 2
        hospital2_20 = consecutive([d["grid_2s_segment_20min_candidate"] for d in hospital_days]) >= 2
        hospital5_20 = consecutive([d["grid_5s_segment_20min_candidate"] for d in hospital_days]) >= 2
        hospital_dense = consecutive([truth(d["minute_qualified"]) for d in hospital_days]) >= 2
        icu2 = any(consecutive([d["grid_2s_segment_30min_candidate"] for d in own_days if d["stay_id"] == s["stay_id"]]) >= 2 for s in sr[identity])
        blockers = []
        if not rr:
            blockers.append("no_waveform_record_in_public_release_for_admission")
        if rr and not paired:
            blockers.append("clinical_admission_and_icu_time_linkage_missing")
        if rr and not any(r.get("status") == "measured" for r in rr):
            blockers.append("no_measured_waveform_spo2")
        if paired and not er[identity]:
            blockers.append("no_selected_ventilation_or_extubation_event_documented_in_same_admission")
        if er[identity]:
            blockers.append("clinical_event_requires_adjudication")
        master.append({"subject_id": identity[0], "hadm_id": identity[1],
                       "source_scope": ";".join(x for x in (csummary["dataset"] if a else "", "mimic4wdb-0.1.0" if rr else "") if x),
                       "in_clinical_inventory": bool(a), "admittime": a["admittime"] if a else "",
                       "dischtime": a["dischtime"] if a else "", "icu_stay_ids": ";".join(s["stay_id"] for s in sr[identity]),
                       "waveform_record_ids": ";".join(r["record_id"] for r in rr), "waveform_record_count": len(rr),
                       "waveform_records_measured": sum(r.get("status") == "measured" for r in rr),
                       "native_spo2_observations_in_records": sum(number(r.get("valid_spo2_count", "")) for r in rr),
                       "charted_spo2_observations": a["spo2_unique_valid_timestamps"] if a else "unknown",
                       "exact_clinical_time_linkage": paired,
                       "recording_multiday_native_20min_candidate": native20,
                       "recording_multiday_native_30min_candidate": native30,
                       "recording_multiday_regular_2s_20min_candidate": regular2_20,
                       "recording_multiday_regular_2s_30min_candidate": regular2,
                       "recording_multiday_regular_5s_20min_candidate": regular5_20,
                       "recording_multiday_regular_5s_30min_candidate": regular5,
                       "recording_multiday_dense_minute_candidate": dense,
                       "admission_multiday_regular_2s_30min_candidate": hospital2 if paired else "unknown" if rr else False,
                       "admission_multiday_regular_2s_20min_candidate": hospital2_20 if paired else "unknown" if rr else False,
                       "admission_multiday_regular_5s_30min_candidate": hospital5 if paired else "unknown" if rr else False,
                       "admission_multiday_regular_5s_20min_candidate": hospital5_20 if paired else "unknown" if rr else False,
                       "icu_multiday_regular_2s_30min_candidate": icu2 if paired else "unknown" if rr else False,
                       "admission_multiday_dense_minute_candidate": hospital_dense if paired else "unknown" if rr else False,
                       "charted_sparse_multiday_candidate": truth(a["two_consecutive_sparse_hospital_days"]) if a else "unknown",
                       "same_admission_documented_ventilation_candidates": sum(e["event_type"] == "ventilation_onset_candidate" for e in er[identity]) if a else "unknown",
                       "same_admission_documented_extubation_candidates": sum(e["event_type"] == "extubation_recovery_candidate" for e in er[identity]) if a else "unknown",
                       "documented_noninvasive_support_markers": len(mr[identity]) if args.support_context and a else "not_evaluated",
                       "event_linkage_status": "clinical_events_available" if a else "unknown_clinical_data_unavailable",
                       "confirmed_respiratory_decompensation": "unknown_unadjudicated",
                       "confirmed_significant_recovery": "unknown_unadjudicated",
                       "linked_native_timestamp_conflicts_excluded": conflicts if paired else "",
                       "blockers": ";".join(blockers)})
        for event in er[identity]:
            matched_event_stay = paired and any(event["stay_id"] in link_by_record[r["record_id"]]["overlapping_stay_ids"].split(";") for r in rr)
            event_row = {"subject_id": identity[0], "hadm_id": identity[1], "stay_id": event["stay_id"],
                         "event_type": event["event_type"], "anchor_time": event["anchor_time"],
                         "linkage_status": "exact_admission_and_event_icu_overlap" if matched_event_stay else "no_waveform_for_event_icu_stay" if paired else "no_waveform_for_same_admission",
                         "confirmed_decompensation_or_significant_recovery": "unknown_unadjudicated"}
            if matched_event_stay:
                selected_stay = next(s for s in sr[identity] if s["stay_id"] == event["stay_id"])
                pp = points[(points.t >= timestamp(selected_stay["intime"])) & (points.t < timestamp(selected_stay["outtime"]))]
                anchor = timestamp(event["anchor_time"])
                event_row["recording_covers_event_time"] = any(timestamp(r["starttime"]) <= anchor < timestamp(r["endtime"]) for r in rr if r.get("starttime") and r.get("endtime"))
                for name, left, right in (("pre6h", -6, 0), ("buffered_pre6h", -7, -1), ("pre24h", -24, 0)):
                    event_row[name + "_fully_in_event_icu_stay"] = timestamp(selected_stay["intime"]) <= anchor + left * 3600 and anchor + right * 3600 <= timestamp(selected_stay["outtime"])
                    event_row.update({name + "_" + k: v for k, v in window_quality(pp, anchor + left * 3600, anchor + right * 3600, right - left == 24, right - left == 6).items()})
            linked_events.append(event_row)
        for marker in mr[identity]:
            selected_stay = next((s for s in sr[identity] if s["stay_id"] == marker["stay_id"]), None)
            if not paired or selected_stay is None:
                raise ValueError("Support context lacks its claimed exact clinical/waveform linkage")
            pp = points[(points.t >= timestamp(selected_stay["intime"])) & (points.t < timestamp(selected_stay["outtime"]))]
            anchor = timestamp(marker["charttime"])
            marker_row = {"subject_id": identity[0], "hadm_id": identity[1], "stay_id": marker["stay_id"],
                          "charttime": marker["charttime"], "storetime": marker.get("storetime", ""),
                          "source_itemid": marker["source_itemid"], "observed_device": marker["source_value"],
                          "interpretation": "documented_NIV_marker_not_established_new_onset_or_decompensation"}
            for name, left, right in (("pre6h", -6, 0), ("buffered_pre6h", -7, -1)):
                marker_row[name + "_fully_in_icu"] = timestamp(selected_stay["intime"]) <= anchor + left * 3600 and anchor + right * 3600 <= timestamp(selected_stay["outtime"])
                marker_row.update({name + "_" + k: v for k, v in window_quality(pp, anchor + left * 3600, anchor + right * 3600, False, True).items()})
            marker_windows.append(marker_row)
    args.out.mkdir(parents=True, exist_ok=True)
    outputs = {"patient_admission_log.csv": master, "waveform_clinical_linkage.csv": linkage,
               "linked_admission_days.csv": linked_days, "event_linkage_log.csv": linked_events,
               "support_marker_windows.csv": marker_windows}
    outputs["longitudinal_signal_candidates.csv"] = [r for r in master if any(truth(r[k]) for k in
        ("recording_multiday_native_20min_candidate", "recording_multiday_regular_2s_20min_candidate",
         "recording_multiday_regular_5s_20min_candidate", "recording_multiday_dense_minute_candidate",
         "admission_multiday_regular_2s_20min_candidate", "admission_multiday_regular_5s_20min_candidate"))]
    for name, rows in outputs.items():
        write_csv(args.out / name, rows, ("subject_id", "hadm_id", "status"))
    clinical_ids = {r["subject_id"] for r in subjects}
    waveform_ids = {r["subject_id"] for r in records}
    summary = {"base_commit": BASE_COMMIT,
               "scope": "complete_named_public_inputs_only; full credentialed MIMIC-IV not connected" if csummary["dataset"] == "mimic-iv-demo-2.2" else "all supplied clinical and waveform census rows; full-release completeness requires independent source-inventory verification",
               "full_mimic_iv_census_completed": False,
               "clinical_input_dataset": csummary["dataset"],
               "clinical_subjects": len(clinical_ids), "waveform_subjects": len(waveform_ids),
               "distinct_subjects_across_public_sources": len(clinical_ids | waveform_ids),
               "subjects_present_in_both_public_sources": len(clinical_ids & waveform_ids),
               "patient_admission_log_rows": len(master),
               "waveform_records_with_exact_clinical_time_overlap": sum(r["linkage_status"] == "exact_identity_and_icu_time_overlap" for r in linkage),
               "waveform_admissions_with_exact_clinical_time_overlap": sum(r["exact_clinical_time_linkage"] for r in master),
               "linked_admission_or_icu_day_rows": len(linked_days),
               "admissions_with_two_hospital_days_2s_30min": sum(truth(r["admission_multiday_regular_2s_30min_candidate"]) for r in master),
               "admissions_with_two_hospital_days_5s_30min": sum(truth(r["admission_multiday_regular_5s_30min_candidate"]) for r in master),
               "admissions_with_two_icu_days_2s_30min": sum(truth(r["icu_multiday_regular_2s_30min_candidate"]) for r in master),
               "admissions_with_two_dense_hospital_days": sum(truth(r["admission_multiday_dense_minute_candidate"]) for r in master),
               "longitudinal_signal_candidate_admissions": len(outputs["longitudinal_signal_candidates.csv"]),
               "public_demo_documented_events_screened_for_waveform_linkage": len(events),
               "documented_events_with_same_admission_and_event_icu_waveform_linkage": sum(r["linkage_status"] == "exact_admission_and_event_icu_overlap" for r in linked_events),
               "documented_NIV_markers_with_window_audits": len(marker_windows),
               "event_readiness_for_unlinked_waveform_admissions": "unknown_not_a_negative_outcome",
               "clinical_event_definition": "selected procedure documentation; not comprehensive respiratory-support phenotyping",
               "same_patient_different_admission_events_joined": 0,
               "grid_policy": "observed medians in full2s/5s bins; no interpolation; complete600/900(2s) or240/360(5s) bins for20/30min; earliest segment",
               "input_hashes": {str(x): digest(x) for x in (args.waveform / "record_log.csv", args.waveform / "day_log.csv", args.clinical / "admissions.csv", args.clinical / "events.csv", args.clinical / "stays.csv")},
               "outputs": {name: {"rows": len(rows), "sha256": digest(args.out / name)} for name, rows in outputs.items()},
               "script_sha256": digest(__file__)}
    if args.support_context:
        summary["input_hashes"][str(args.support_context)] = digest(args.support_context)
    (args.out / "combined_summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
    print(json.dumps({k: v for k, v in summary.items() if k not in ("input_hashes", "outputs")}, indent=2))


if __name__ == "__main__":
    main()
