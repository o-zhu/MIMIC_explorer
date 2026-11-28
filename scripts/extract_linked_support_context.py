#!/usr/bin/env python3
"""Extract observed respiratory-support markers in exact linked admissions.

This supplements the procedure-based census. It does not infer new support
onsets, decompensation, room-air physiology, or absence of ventilation.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
import datetime as dt
import gzip
import hashlib
import json
from pathlib import Path


PROCEDURE_IDS = {225792, 225794, 224385, 227194, 225468, 225477, 225448, 226237}
CHART_LABEL_TERMS = ("ventilator", "peep", "tidal", "o2 delivery device",
                    "intubat", "extubat", "airway type")


def sha256(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_rows(path):
    path = Path(path)
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", newline="", encoding="utf-8-sig") as f:
        yield from csv.DictReader(f)


def time(value):
    return dt.datetime.fromisoformat(value)


def identity(row):
    return row["subject_id"], row["hadm_id"]


def marker(itemid, value):
    if itemid != "226732":
        return "documented_respiratory_chart_marker_requires_interpretation"
    text = value.lower().strip()
    if text in {"bipap mask", "cpap mask"}:
        return "documented_noninvasive_positive_pressure_device"
    if text == "none":
        return "documented_device_category_none_not_room_air_physiology"
    if text in {"endotracheal tube", "tracheostomy tube"}:
        return "documented_invasive_airway_device_not_new_ventilation_onset"
    return "documented_oxygen_delivery_device_not_oxygen_dose"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, default=Path("local-data/mimic-iv-demo-2.2"))
    parser.add_argument("--clinical", type=Path, default=Path("audits/spo2/clinical_demo"))
    parser.add_argument("--waveform-headers", type=Path, default=Path("audits/spo2/waveform/header_index.csv"))
    parser.add_argument("--out", type=Path, default=Path("audits/spo2"))
    args = parser.parse_args()
    clinical_manifest = json.loads((args.clinical / "manifest.json").read_text())
    clinical_summary = json.loads((args.clinical / "summary.json").read_text())
    if clinical_summary["dataset"] != "mimic-iv-demo-2.2" and "local-data" not in args.out.resolve().parts:
        parser.error("Non-demo derivatives require an ignored local-data output path")
    sources = {r["file"]: r for r in clinical_manifest["source_checksums"]}
    source_paths = {}
    for relative in ("icu/chartevents.csv", "icu/d_items.csv", "icu/procedureevents.csv"):
        match = next((x for x in (relative + ".gz", relative) if x in sources), None)
        if match is None:
            raise ValueError(f"Missing source manifest entry: {relative}")
        path = args.data_root / match
        if sha256(path) != sources[match]["sha256"]:
            raise ValueError(f"Input changed since clinical census: {match}")
        source_paths[relative] = path
    for relative in ("admissions.csv", "stays.csv"):
        if sha256(args.clinical / relative) != clinical_summary["outputs"][relative]["sha256"]:
            raise ValueError(f"Clinical output changed since receipt: {relative}")
    dictionary = {r["itemid"]: r for r in read_rows(source_paths["icu/d_items.csv"])}
    if dictionary["226732"]["label"] != "O2 Delivery Device(s)" or dictionary["226732"]["linksto"] != "chartevents":
        raise ValueError("Unexpected O2 delivery dictionary definition")
    selected = {item for item, row in dictionary.items() if row["linksto"] == "chartevents"
                and any(term in row["label"].lower() for term in CHART_LABEL_TERMS)}
    admissions = {identity(row): row for row in read_rows(args.clinical / "admissions.csv")}
    stays = {r["stay_id"]: r for r in read_rows(args.clinical / "stays.csv")}
    by_admission = defaultdict(list)
    for stay in stays.values():
        by_admission[identity(stay)].append(stay)
    headers = list(read_rows(args.waveform_headers))
    linked_records, linked_stays = defaultdict(list), defaultdict(set)
    for header in headers:
        key = identity(header)
        if key not in admissions:
            continue
        admission = admissions[key]
        start, end = time(header["starttime"]), time(header["endtime"])
        for stay in by_admission[key]:
            low = max(start, time(admission["admittime"]), time(stay["intime"]))
            high = min(end, time(admission["dischtime"]), time(stay["outtime"]))
            if low < high:
                linked_stays[key].add(stay["stay_id"])
                if header not in linked_records[key]:
                    linked_records[key].append(header)
    output, audit = [], Counter()
    for row in read_rows(source_paths["icu/chartevents.csv"]):
        audit["chartevents_rows_scanned"] += 1
        key = identity(row)
        if key not in linked_stays or row["itemid"] not in selected:
            continue
        audit["selected_rows_in_linked_admissions"] += 1
        sid = row["stay_id"]
        if sid not in linked_stays[key]:
            audit["excluded_other_icu_stay_without_waveform_overlap"] += 1
            continue
        stay, admission = stays[sid], admissions[key]
        t = time(row["charttime"])
        if not (time(stay["intime"]) <= t < time(stay["outtime"]) and
                time(admission["admittime"]) <= t < time(admission["dischtime"])):
            audit["excluded_charttime_outside_verified_intervals"] += 1
            continue
        records_at_time = [r["record_id"] for r in linked_records[key]
                           if time(r["starttime"]) <= t < time(r["endtime"])]
        output.append({"subject_id": key[0], "hadm_id": key[1], "stay_id": sid,
                       "charttime": row["charttime"], "storetime": row.get("storetime", ""),
                       "source_itemid": row["itemid"], "source_item_label": dictionary[row["itemid"]]["label"],
                       "source_value": row["value"], "source_valuenum": row.get("valuenum", ""),
                       "source_valueuom": row.get("valueuom", ""),
                       "marker_class": marker(row["itemid"], row["value"]),
                       "within_waveform_record_time_interval": bool(records_at_time),
                       "waveform_record_ids_at_charttime": ";".join(records_at_time),
                       "interpretation_limit": "documented_context_only_not_support_onset_or_decompensation; record_overlap_does_not_guarantee_valid_SpO2_at_this_time"})
    output.sort(key=lambda r: (r["subject_id"], r["hadm_id"], r["charttime"], r["source_itemid"]))
    # Prior device documentation is context, not a forward-filled support state.
    device_history = defaultdict(list)
    first_niv_seen = set()
    for row in output:
        row.update({"first_documented_niv_device_marker_in_available_icu_stay": False,
                    "prior_documented_device_charttime": "", "prior_documented_device_values": "",
                    "prior_documented_device_storetimes": "", "hours_since_prior_documented_device_observation": ""})
        if row["source_itemid"] != "226732":
            continue
        key = (row["subject_id"], row["hadm_id"], row["stay_id"])
        prior = [r for r in device_history[key] if r["charttime"] < row["charttime"]]
        if prior:
            last_time = max(r["charttime"] for r in prior)
            last = [r for r in prior if r["charttime"] == last_time]
            row.update({"prior_documented_device_charttime": last_time,
                        "prior_documented_device_values": ";".join(sorted({r["source_value"].strip() for r in last})),
                        "prior_documented_device_storetimes": ";".join(sorted({r["storetime"] for r in last})),
                        "hours_since_prior_documented_device_observation": (time(row["charttime"]) - time(last_time)).total_seconds() / 3600})
        if row["marker_class"] == "documented_noninvasive_positive_pressure_device":
            row["first_documented_niv_device_marker_in_available_icu_stay"] = key not in first_niv_seen
            first_niv_seen.add(key)
        device_history[key].append(row)
    procedure_counts = defaultdict(Counter)
    for row in read_rows(source_paths["icu/procedureevents.csv"]):
        if identity(row) in linked_stays and int(row["itemid"]) in PROCEDURE_IDS:
            procedure_counts[identity(row)][row["itemid"]] += 1
    per_admission = []
    for key in sorted(linked_stays):
        entries = [r for r in output if identity(r) == key]
        per_admission.append({"subject_id": key[0], "hadm_id": key[1],
                              "verified_icu_stay_ids": sorted(linked_stays[key]),
                              "linked_waveform_record_ids": [r["record_id"] for r in linked_records[key]],
                              "selected_chart_rows": len(entries),
                              "marker_counts": dict(Counter(r["marker_class"] for r in entries)),
                              "source_device_values": dict(Counter(r["source_value"].strip() for r in entries if r["source_itemid"] == "226732")),
                              "selected_respiratory_procedure_counts": dict(procedure_counts[key]),
                              "absence_of_selected_procedure_rows_does_not_establish_no_ventilation": True})
    args.out.mkdir(parents=True, exist_ok=True)
    csv_path = args.out / "linked_respiratory_context.csv"
    fields = list(output[0]) if output else ["subject_id", "hadm_id", "stay_id", "source_itemid", "charttime", "storetime", "source_value", "marker_class"]
    with csv_path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(output)
    summary = {"clinical_dataset": clinical_summary["dataset"],
               "waveform_release": "mimic4wdb-0.1.0",
               "scope": "selected charted support markers in exact subject/admission/time-overlapping ICU stays",
               "linked_admissions": len(linked_stays), "rows": len(output),
               "marker_counts": dict(Counter(r["marker_class"] for r in output)),
               "admissions": per_admission, "audit": dict(audit),
               "selected_chart_dictionary_items": {item: dictionary[item] for item in sorted(selected)},
               "selected_respiratory_procedure_dictionary_items": {str(item): dictionary[str(item)] for item in sorted(PROCEDURE_IDS)},
               "interpretation": ["BiPAP/CPAP device markers document noninvasive support, not new-onset respiratory decompensation.",
                   "The first documented NIV marker is first in this available ICU chart inventory; prior device observations are not forward-filled or assumed continuously true between observations.",
                   "A recorded device category of None is not a measurement of room-air physiology or proof of no oxygen/support.",
                   "Absence of selected procedure events cannot exclude invasive or noninvasive ventilation.",
                   "This is not comprehensive respiratory-support phenotyping; use validated multi-table support concepts and adjudication before event analysis."],
               "input_hashes": {str(path): sha256(path) for path in [*source_paths.values(), args.waveform_headers,
                                args.clinical / "manifest.json", args.clinical / "summary.json"]},
               "csv_sha256": sha256(csv_path), "script_sha256": sha256(Path(__file__))}
    (args.out / "linked_respiratory_context_summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps({k: summary[k] for k in ["linked_admissions", "rows", "marker_counts", "admissions", "audit"]}, indent=2))


if __name__ == "__main__":
    main()
