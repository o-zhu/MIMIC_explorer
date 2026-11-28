#!/usr/bin/env python3
"""Join public SpO2 QC windows to authorized, local MIMIC-III clinical exports.

This script does not download clinical records or infer ventilation from SpO2.
All generated linkage files must remain outside the repository. See
docs/clinical-linkage-schema.md for the input contract and endpoint definitions.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import math
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable


ELIGIBLE = "eligible"
INELIGIBLE = "ineligible"
UNKNOWN = "unknown"
STATUSES = {ELIGIBLE, INELIGIBLE, UNKNOWN}
TIERS = {"1hz_30min": 1800, "1min_6h": 21600}
REPO_ROOT = Path(__file__).resolve().parents[1]


def combine(*statuses: str) -> str:
    """A known exclusion wins; otherwise missing evidence remains unknown."""
    if INELIGIBLE in statuses:
        return INELIGIBLE
    return UNKNOWN if UNKNOWN in statuses else ELIGIBLE


def identifier(value: str, field: str) -> str:
    value = value.strip()
    if field == "subject_id" and value.startswith("p"):
        value = value[1:]
    if not value.isdigit() or int(value) <= 0:
        raise ValueError(f"{field} must be a positive integer ID")
    return str(int(value))


def timestamp(value: str | None) -> datetime | None:
    if not value or not value.strip():
        return None
    result = datetime.fromisoformat(value.strip())
    if result.tzinfo is not None:
        raise ValueError("MIMIC shifted timestamps must be naive, on the same clock")
    return result


def iso(value: datetime | None) -> str:
    return value.isoformat(sep=" ") if value is not None else ""


def truth(value: str | None) -> bool | None:
    if value is None or value.strip().lower() in {"", "unknown", "na", "null"}:
        return None
    key = value.strip().lower()
    if key in {"1", "true", "t", "yes"}:
        return True
    if key in {"0", "false", "f", "no"}:
        return False
    raise ValueError("boolean fields must be 1/0, true/false, t/f, or blank/unknown")


def rows(path: Path | None, required: set[str]) -> list[dict[str, str]] | None:
    if path is None:
        return None
    opener = gzip.open if path.name.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not required <= set(reader.fieldnames or []):
            missing = ", ".join(sorted(required - set(reader.fieldnames or [])))
            raise ValueError(f"{path.name}: missing columns: {missing}")
        result = []
        for number, row in enumerate(reader, 2):
            if None in row or any(value is None for value in row.values()):
                raise ValueError(f"{path.name}, row {number}: malformed CSV row")
            row["_row"] = str(number)
            result.append(row)
        return result


@dataclass
class Window:
    window_id: str
    subject_id: str
    start: datetime | None
    end: datetime | None
    qc: str
    tier: str
    record_path: str = ""
    record_day: str = ""
    reason_codes: str = ""


@dataclass
class Stay:
    subject_id: str
    hadm_id: str
    icustay_id: str
    admit: datetime | None
    discharge: datetime | None
    intime: datetime | None
    outtime: datetime | None
    died: bool | None = None
    death: datetime | None = None
    discharge_location: str = ""
    age: float | None = None
    surveillance_complete: bool | None = None
    coverage_start: datetime | None = None
    coverage_end: datetime | None = None

    @property
    def adult_status(self) -> str:
        return UNKNOWN if self.age is None else (ELIGIBLE if self.age >= 18 else INELIGIBLE)

    @property
    def has_interval(self) -> bool:
        return all(x is not None for x in (self.admit, self.discharge, self.intime, self.outtime))


@dataclass
class Episode:
    episode_id: str
    subject_id: str
    hadm_id: str
    icustay_id: str
    start: datetime | None
    end: datetime | None
    kind: str
    end_reason: str = "unknown"
    onset_context: str = "unknown"
    provenance: str = ""


def load_windows(path: Path) -> list[Window]:
    required = {"window_id", "subject_id", "start_time", "end_time", "sample_qc_status", "cadence_tier"}
    result, seen = [], set()
    for row in rows(path, required) or []:
        try:
            win = Window(
                row["window_id"].strip(), identifier(row["subject_id"], "subject_id"),
                timestamp(row["start_time"]), timestamp(row["end_time"]),
                row["sample_qc_status"].strip().lower(), row["cadence_tier"].strip(),
                row.get("record_path", ""), row.get("record_day", ""), row.get("reason_codes", ""),
            )
            if not win.window_id or win.window_id in seen:
                raise ValueError("window_id must be nonempty and unique")
            if win.qc not in STATUSES or win.tier not in TIERS:
                raise ValueError("unrecognized QC status or cadence tier")
            if (win.start is None) != (win.end is None):
                raise ValueError("both window timestamps must be supplied together")
            if win.start is not None and (win.end - win.start).total_seconds() != TIERS[win.tier]:
                raise ValueError("window duration does not match cadence_tier")
            seen.add(win.window_id)
            result.append(win)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"windows row {row['_row']}: {exc}") from exc
    return result


def load_stays(path: Path | None) -> list[Stay] | None:
    required = {"subject_id", "hadm_id", "icustay_id", "admittime", "dischtime", "intime", "outtime"}
    source = rows(path, required)
    if source is None:
        return None
    result, seen = [], set()
    admissions = {}
    for row in source:
        try:
            age = float(row["age_at_admission_years"]) if row.get("age_at_admission_years", "").strip() else None
            if age is not None and (not math.isfinite(age) or age < 0):
                raise ValueError("age must be finite and nonnegative")
            stay = Stay(
                identifier(row["subject_id"], "subject_id"), identifier(row["hadm_id"], "hadm_id"),
                identifier(row["icustay_id"], "icustay_id"), timestamp(row["admittime"]),
                timestamp(row["dischtime"]), timestamp(row["intime"]), timestamp(row["outtime"]),
                truth(row.get("hospital_expire_flag")), timestamp(row.get("deathtime")),
                row.get("discharge_location", "").strip(), age,
                truth(row.get("ventilation_ascertainment_complete")),
                timestamp(row.get("ventilation_coverage_start")), timestamp(row.get("ventilation_coverage_end")),
            )
            if stay.icustay_id in seen:
                raise ValueError("duplicate icustay_id")
            if stay.has_interval and not (stay.admit <= stay.intime < stay.outtime <= stay.discharge):
                raise ValueError("require admittime <= intime < outtime <= dischtime")
            if stay.coverage_start is not None and stay.coverage_end is not None and stay.coverage_start >= stay.coverage_end:
                raise ValueError("ventilation coverage interval must have positive duration")
            if stay.death is not None and stay.died is False:
                raise ValueError("deathtime conflicts with hospital_expire_flag=0")
            identity = (stay.subject_id, stay.admit, stay.discharge, stay.died, stay.death, stay.discharge_location, stay.age)
            if stay.hadm_id in admissions and admissions[stay.hadm_id] != identity:
                raise ValueError("inconsistent repeated hospital admission metadata")
            admissions[stay.hadm_id] = identity
            seen.add(stay.icustay_id)
            result.append(stay)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"stays row {row['_row']}: {exc}") from exc
    return result


def load_episodes(path: Path | None, stays: list[Stay] | None) -> list[Episode] | None:
    required = {"episode_id", "subject_id", "hadm_id", "icustay_id", "start_time", "end_time", "ventilation_type"}
    source = rows(path, required)
    if source is None:
        return None
    result, seen = [], set()
    stay_map = {s.icustay_id: s for s in stays or []}
    admissions = {s.hadm_id: s.subject_id for s in stays or []}
    for row in source:
        try:
            ep = Episode(
                row["episode_id"].strip(), identifier(row["subject_id"], "subject_id"),
                identifier(row["hadm_id"], "hadm_id"),
                identifier(row["icustay_id"], "icustay_id") if row["icustay_id"].strip() else "",
                timestamp(row["start_time"]), timestamp(row["end_time"]), row["ventilation_type"].strip().lower(),
                row.get("end_reason", "unknown").strip().lower() or "unknown",
                row.get("onset_context", "unknown").strip().lower() or "unknown", row.get("provenance", ""),
            )
            if not ep.episode_id or ep.episode_id in seen:
                raise ValueError("episode_id must be nonempty and unique")
            if ep.kind not in {"invasive", "noninvasive", "unknown"}:
                raise ValueError("ventilation_type must be invasive, noninvasive, or unknown")
            if ep.end_reason not in {"extubated", "death", "transfer", "tracheostomy", "ongoing", "unknown"}:
                raise ValueError("unrecognized end_reason")
            if ep.onset_context not in {"planned", "emergent", "unknown"}:
                raise ValueError("onset_context must be planned, emergent, or unknown")
            if ep.start is not None and ep.end is not None and ep.start >= ep.end:
                raise ValueError("episode must have positive duration")
            if ep.hadm_id in admissions and admissions[ep.hadm_id] != ep.subject_id:
                raise ValueError("episode subject does not match hospital admission")
            stay = stay_map.get(ep.icustay_id)
            if stay is not None:
                if (ep.subject_id, ep.hadm_id) != (stay.subject_id, stay.hadm_id):
                    raise ValueError("episode foreign keys disagree with ICU stay")
                if stay.has_interval and ep.start is not None and not stay.admit <= ep.start < stay.discharge:
                    raise ValueError("episode onset is outside hospital admission")
                if stay.has_interval and ep.end is not None and not stay.admit < ep.end <= stay.discharge:
                    raise ValueError("episode end is outside hospital admission")
            seen.add(ep.episode_id)
            result.append(ep)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"episodes row {row['_row']}: {exc}") from exc
    return result


def day_number(value: datetime, anchor: datetime) -> int:
    return (value - anchor).days + 1


def contained_day(win: Window, anchor: datetime) -> int | None:
    first = day_number(win.start, anchor)
    last = day_number(win.end - timedelta(microseconds=1), anchor)
    return first if first == last else None


def link_window(win: Window, stays: list[Stay] | None) -> tuple[Stay | None, str, str]:
    if stays is None:
        return None, UNKNOWN, "clinical_stays_missing"
    if win.start is None:
        return None, UNKNOWN, "window_clock_missing"
    candidates = [s for s in stays if s.subject_id == win.subject_id]
    matches = [s for s in candidates if s.has_interval and s.admit <= win.start < win.end <= s.discharge
               and s.intime <= win.start < win.end <= s.outtime]
    if len(matches) > 1:
        return None, UNKNOWN, "ambiguous_stay_intervals"
    # An incomplete second interval could also own the window; never ignore it.
    if any(not s.has_interval and
           all(t is None or t <= win.start for t in (s.admit, s.intime)) and
           all(t is None or t >= win.end for t in (s.discharge, s.outtime)) for s in candidates):
        return None, UNKNOWN, "incomplete_candidate_stay_interval"
    if len(matches) == 1:
        return matches[0], ELIGIBLE, "unique_subject_and_interval_match"
    overlaps = any(s.has_interval and s.intime < win.end and win.start < s.outtime for s in candidates)
    return None, (INELIGIBLE if overlaps else UNKNOWN), ("window_crosses_stay_boundary" if overlaps else "no_matching_stay")


def nonoverlapping(windows: Iterable[Window]) -> list[Window]:
    """Maximum-cardinality disjoint window selection; duplicate records count once."""
    result = []
    for win in sorted(windows, key=lambda w: (w.end, w.start, w.window_id)):
        if not result or win.start >= result[-1].end:
            result.append(win)
    return result


def covered_seconds(windows: Iterable[Window]) -> float:
    intervals = sorted((w.start, w.end) for w in windows)
    total = 0.0
    cursor_start = cursor_end = None
    for start, end in intervals:
        if cursor_start is None:
            cursor_start, cursor_end = start, end
        elif start <= cursor_end:
            cursor_end = max(cursor_end, end)
        else:
            total += (cursor_end - cursor_start).total_seconds()
            cursor_start, cursor_end = start, end
    return total + ((cursor_end - cursor_start).total_seconds() if cursor_start is not None else 0.0)


def window_availability(windows: list[Window], start: datetime | None, end: datetime | None,
                        minimum: int) -> dict:
    if start is None or end is None:
        return {"status": UNKNOWN, "count": 0, "covered_seconds": 0, "full_interval_coverage": "unknown",
                "unknown_count": 0, "partial_count": 0, "window_ids": ""}
    complete = [w for w in windows if w.start is not None and start <= w.start < w.end <= end]
    eligible = [w for w in complete if w.qc == ELIGIBLE]
    chosen = nonoverlapping(eligible)
    unresolved = [w for w in complete if w.qc == UNKNOWN]
    seconds = covered_seconds(eligible)
    partial = sum(w.start is not None and w.start < end and start < w.end and w not in complete for w in windows)
    status = ELIGIBLE if len(chosen) >= minimum else (UNKNOWN if unresolved else INELIGIBLE)
    return {"status": status, "count": len(chosen), "covered_seconds": int(seconds),
            "full_interval_coverage": str(seconds == (end - start).total_seconds()).lower(),
            "unknown_count": len(unresolved), "partial_count": partial,
            "window_ids": ";".join(w.window_id for w in chosen)}


def surveillance(stay: Stay | None, start: datetime | None, end: datetime | None,
                 episodes: list[Episode] | None) -> tuple[str, str]:
    if episodes is None:
        return UNKNOWN, "ventilation_file_missing"
    if stay is None or start is None or end is None:
        return UNKNOWN, "clinical_interval_unknown"
    if stay.surveillance_complete is not True or stay.coverage_start is None or stay.coverage_end is None:
        return UNKNOWN, "complete_ventilation_surveillance_not_asserted"
    if stay.coverage_start > start or stay.coverage_end < end:
        return UNKNOWN, "ventilation_surveillance_censored"
    return ELIGIBLE, "complete_ventilation_surveillance"


def support_free(episodes: list[Episode] | None, subject: str, admission: str,
                 start: datetime | None, end: datetime | None, ignore: str = "") -> tuple[str, str]:
    if episodes is None or start is None or end is None:
        return UNKNOWN, "support_intervals_unknown"
    uncertain = False
    for ep in episodes:
        if (ep.subject_id, ep.hadm_id) != (subject, admission) or ep.episode_id == ignore or ep.kind == "noninvasive":
            continue
        if ep.start is not None and ep.start >= end:
            continue
        if ep.end is not None and ep.end <= start:
            continue
        if ep.start is None or ep.end is None or ep.kind == "unknown":
            # A documented invasive onset inside the interval is positive evidence
            # even when the subsequent end is censored.
            if ep.kind == "invasive" and ep.start is not None and start <= ep.start < end:
                return INELIGIBLE, "invasive_support_observed"
            uncertain = True
        else:
            return INELIGIBLE, "invasive_support_observed"
    return (UNKNOWN, "support_episode_bounds_unknown") if uncertain else (ELIGIBLE, "no_invasive_support_observed")


def recovery(stay: Stay | None, ep: Episode, episodes: list[Episode] | None) -> tuple[str, list[str]]:
    states, reasons = [], []
    if ep.end is None:
        return UNKNOWN, ["extubation_time_missing_or_censored"]
    if ep.end_reason != "extubated":
        return (UNKNOWN if ep.end_reason in {"unknown", "ongoing"} else INELIGIBLE), ["explicit_extubation_not_established"]
    horizon = ep.end + timedelta(hours=48)
    if stay is None:
        return UNKNOWN, ["clinical_stay_unknown"]
    location = stay.discharge_location.upper()
    # The outcome is survival through the 48-hour horizon, not eventual hospital
    # survival. A later death must not retroactively erase the earlier response.
    if stay.death is not None:
        if stay.death <= horizon:
            states.append(INELIGIBLE); reasons.append("death_by_48h_horizon")
        else:
            states.append(ELIGIBLE)
    elif stay.died is False:
        states.append(ELIGIBLE)
    else:
        states.append(UNKNOWN); reasons.append("survival_at_48h_unknown")
    if not location:
        states.append(UNKNOWN); reasons.append("hospice_disposition_unknown")
    elif "HOSPICE" in location or "COMFORT" in location:
        states.append(INELIGIBLE); reasons.append("hospice_or_comfort_disposition")
    if stay.discharge is None or stay.discharge < horizon:
        states.append(UNKNOWN); reasons.append("alive_in_hospital_followup_shorter_than_48h")
    obs, why = surveillance(stay, ep.end, horizon, episodes)
    states.append(obs)
    if obs != ELIGIBLE:
        reasons.append(why)
    free, why = support_free(episodes, ep.subject_id, ep.hadm_id, ep.end, horizon, ignore=ep.episode_id)
    states.append(free)
    if free != ELIGIBLE:
        reasons.append(why)
    status = combine(*states)
    return status, reasons or ["sustained_48h_extubation_respiratory_recovery_proxy"]


LINK_FIELDS = ["window_id", "subject_id", "record_path", "record_day", "cadence_tier", "start_time", "end_time",
               "sample_qc_status", "qc_reason_codes", "linkage_status", "linkage_reason", "hadm_id", "icustay_id",
               "adult_status", "hospital_admission_day", "icu_admission_day", "hospital_day_start", "hospital_day_end",
               "icu_day_start", "icu_day_end", "hospital_day_window_status", "icu_day_window_status"]
EVENT_FIELDS = ["event_id", "episode_id", "subject_id", "hadm_id", "icustay_id", "cadence_tier", "event_type",
                "event_time", "onset_context", "adult_status", "endpoint_status", "baseline_start", "baseline_end",
                "baseline_surveillance_status", "baseline_support_status", "pre_data_status", "pre_eligible_window_count",
                "pre_covered_seconds", "pre_full_interval_coverage", "pre_unknown_window_count", "pre_partial_window_count",
                "pre_window_ids", "analysis_eligibility", "decompensation_proxy_eligibility", "recovery_followup_end",
                "post_start", "post_end", "post_data_status", "post_eligible_window_count", "post_covered_seconds",
                "post_full_interval_coverage", "post_window_ids", "paired_pre_post_eligibility", "reason_codes", "provenance"]
ADMISSION_FIELDS = ["subject_id", "hadm_id", "icustay_id", "cadence_tier", "adult_status", "linked_window_count",
                    "eligible_window_count", "unknown_qc_window_count", "hospital_days_ge1", "hospital_days_ge2",
                    "hospital_day_indices_ge1", "hospital_day_indices_ge2", "icu_days_ge1", "icu_days_ge2",
                    "icu_day_indices_ge1", "icu_day_indices_ge2", "longitudinal_sample_status", "longitudinal_adult_status",
                    "invasive_onset_analysis_status", "decompensation_proxy_status", "recovery_analysis_status", "reason_codes"]


def build_logs(windows: list[Window], stays: list[Stay] | None, episodes: list[Episode] | None,
               min_event_windows: int = 2, pre_hours: float = 24, event_gap_hours: float = 1) -> tuple[list, list, list]:
    links, events, admissions = [], [], []
    matched = defaultdict(list)
    unmatched = defaultdict(list)
    stays_by_subject = defaultdict(list)
    episodes_by_admission = defaultdict(list)
    events_by_stay_tier = defaultdict(list)
    for stay in stays or []:
        stays_by_subject[stay.subject_id].append(stay)
    for ep in episodes or []:
        episodes_by_admission[(ep.subject_id, ep.hadm_id)].append(ep)
    for win in windows:
        stay, status, reason = link_window(win, stays_by_subject[win.subject_id] if stays is not None else None)
        row = dict(window_id=win.window_id, subject_id=win.subject_id, record_path=win.record_path,
                   record_day=win.record_day, cadence_tier=win.tier, start_time=iso(win.start), end_time=iso(win.end),
                   sample_qc_status=win.qc, qc_reason_codes=win.reason_codes, linkage_status=status,
                   linkage_reason=reason, adult_status=stay.adult_status if stay else UNKNOWN,
                   hospital_day_window_status=UNKNOWN, icu_day_window_status=UNKNOWN)
        if stay is not None:
            matched[(stay.icustay_id, win.tier)].append(win)
            hospital_day = contained_day(win, stay.admit)
            icu_day = contained_day(win, stay.intime)
            row.update(hadm_id=stay.hadm_id, icustay_id=stay.icustay_id,
                       hospital_admission_day=hospital_day if hospital_day is not None else "",
                       icu_admission_day=icu_day if icu_day is not None else "",
                       hospital_day_start=day_number(win.start, stay.admit),
                       hospital_day_end=day_number(win.end - timedelta(microseconds=1), stay.admit),
                       icu_day_start=day_number(win.start, stay.intime),
                       icu_day_end=day_number(win.end - timedelta(microseconds=1), stay.intime),
                       hospital_day_window_status=combine(win.qc, ELIGIBLE if hospital_day is not None else INELIGIBLE),
                       icu_day_window_status=combine(win.qc, ELIGIBLE if icu_day is not None else INELIGIBLE))
        else:
            unmatched[(win.subject_id, win.tier)].append(win)
        links.append(row)
    tiers = sorted({w.tier for w in windows}) or sorted(TIERS)
    stay_map = {s.icustay_id: s for s in stays or []}
    for ep in episodes or []:
        if ep.kind != "invasive":
            continue
        stay = stay_map.get(ep.icustay_id)
        if stay is not None and (stay.subject_id, stay.hadm_id) != (ep.subject_id, ep.hadm_id):
            raise ValueError("episode foreign keys disagree with ICU stay")
        same_admission_episodes = episodes_by_admission[(ep.subject_id, ep.hadm_id)]
        for event_type, anchor in [("invasive_ventilation_onset", ep.start), ("sustained_extubation_recovery_proxy", ep.end)]:
            is_onset = event_type == "invasive_ventilation_onset"
            before = anchor - timedelta(hours=pre_hours) if anchor is not None else None
            gap = anchor - timedelta(hours=event_gap_hours) if anchor is not None else None
            # Samples exclude the last hour, but clinical surveillance and the
            # no-prior-support condition still include it up to the onset.
            support_end = anchor if is_onset else gap
            obs, obs_reason = surveillance(stay, before, support_end, episodes)
            if is_onset:
                free, support_reason = support_free(same_admission_episodes, ep.subject_id, ep.hadm_id, before, anchor)
                endpoint = ELIGIBLE if anchor is not None and stay is not None else UNKNOWN
                endpoint_reasons = [] if endpoint == ELIGIBLE else ["onset_or_stay_unknown"]
            else:
                # Ventilation before extubation is expected, not an onset exclusion.
                free, support_reason = ELIGIBLE, "pre_extubation_support_expected"
                endpoint, endpoint_reasons = recovery(stay, ep, same_admission_episodes)
            anchor_inside = stay is not None and stay.has_interval and anchor is not None and \
                stay.intime <= anchor and (anchor < stay.outtime if is_onset else anchor <= stay.outtime)
            if stay is not None and anchor is not None and not anchor_inside:
                endpoint = UNKNOWN
                endpoint_reasons.append("event_outside_or_unknown_icu_interval")
            for tier in tiers:
                wins = matched.get((ep.icustay_id, tier), []) if stay is not None else []
                pre = window_availability(wins, before, gap, min_event_windows)
                if stay is None:
                    pre["status"] = UNKNOWN
                adult = stay.adult_status if stay else UNKNOWN
                analysis = combine(endpoint, obs, free, pre["status"], adult)
                reasons = list(endpoint_reasons)
                if obs != ELIGIBLE:
                    reasons.append(obs_reason)
                if free != ELIGIBLE:
                    reasons.append(support_reason)
                if pre["status"] != ELIGIBLE:
                    reasons.append("pre_event_windows_" + pre["status"])
                if adult != ELIGIBLE:
                    reasons.append("adult_eligibility_" + adult)
                if is_onset:
                    context_status = ELIGIBLE if ep.onset_context == "emergent" else (INELIGIBLE if ep.onset_context == "planned" else UNKNOWN)
                    decomp = combine(analysis, context_status)
                    if ep.onset_context != "emergent":
                        reasons.append("onset_context_" + ep.onset_context)
                else:
                    decomp = "not_applicable"
                row = dict(event_id=f"{ep.episode_id}:{event_type}:{tier}", episode_id=ep.episode_id,
                           subject_id=ep.subject_id, hadm_id=ep.hadm_id, icustay_id=ep.icustay_id,
                           cadence_tier=tier, event_type=event_type, event_time=iso(anchor), onset_context=ep.onset_context,
                           adult_status=adult, endpoint_status=endpoint, baseline_start=iso(before), baseline_end=iso(gap),
                           baseline_surveillance_status=obs, baseline_support_status=free, pre_data_status=pre["status"],
                           pre_eligible_window_count=pre["count"], pre_covered_seconds=pre["covered_seconds"],
                           pre_full_interval_coverage=pre["full_interval_coverage"], pre_unknown_window_count=pre["unknown_count"],
                           pre_partial_window_count=pre["partial_count"], pre_window_ids=pre["window_ids"],
                           analysis_eligibility=analysis, decompensation_proxy_eligibility=decomp,
                           post_data_status="not_assessed", paired_pre_post_eligibility="not_applicable", provenance=ep.provenance)
                if not is_onset:
                    post_start = anchor + timedelta(hours=24) if anchor is not None else None
                    post_end = anchor + timedelta(hours=48) if anchor is not None else None
                    post = window_availability(wins, post_start, post_end, min_event_windows)
                    if stay is None:
                        post["status"] = UNKNOWN
                    row.update(recovery_followup_end=iso(post_end), post_start=iso(post_start), post_end=iso(post_end),
                               post_data_status=post["status"], post_eligible_window_count=post["count"],
                               post_covered_seconds=post["covered_seconds"], post_full_interval_coverage=post["full_interval_coverage"],
                               post_window_ids=post["window_ids"], paired_pre_post_eligibility=combine(analysis, post["status"]))
                row["reason_codes"] = ";".join(dict.fromkeys(reasons)) or "criteria_met"
                events.append(row)
                events_by_stay_tier[(ep.icustay_id, tier)].append(row)
    for stay in stays or []:
        for tier in tiers:
            wins = matched.get((stay.icustay_id, tier), [])
            hospital, icu = defaultdict(list), defaultdict(list)
            for win in wins:
                if win.qc != ELIGIBLE:
                    continue
                hd, day = contained_day(win, stay.admit), contained_day(win, stay.intime)
                if hd is not None:
                    hospital[hd].append(win)
                if day is not None:
                    icu[day].append(win)
            hd1 = sorted(k for k, v in hospital.items() if len(nonoverlapping(v)) >= 1)
            hd2 = sorted(k for k, v in hospital.items() if len(nonoverlapping(v)) >= 2)
            id1 = sorted(k for k, v in icu.items() if len(nonoverlapping(v)) >= 1)
            id2 = sorted(k for k, v in icu.items() if len(nonoverlapping(v)) >= 2)
            sample = ELIGIBLE if len(hd1) >= 2 else (UNKNOWN if any(w.qc == UNKNOWN for w in wins) or not stay.has_interval else INELIGIBLE)
            relevant = events_by_stay_tier[(stay.icustay_id, tier)]
            def any_event(field: str, onset: bool) -> str:
                values = [e[field] for e in relevant if (e["event_type"] == "invasive_ventilation_onset") == onset]
                if ELIGIBLE in values:
                    return ELIGIBLE
                if UNKNOWN in values or episodes is None:
                    return UNKNOWN
                # Unassigned/unknown-type episodes must not disappear when an
                # otherwise complete export is summarized by ICU stay.
                for other in episodes_by_admission[(stay.subject_id, stay.hadm_id)]:
                    if other.kind == "noninvasive":
                        continue
                    if other.kind == "unknown" or not other.icustay_id or other.icustay_id not in stay_map:
                        other_anchor = other.start if onset else other.end
                        if stay.intime is None or stay.outtime is None or other_anchor is None or stay.intime <= other_anchor < stay.outtime:
                            return UNKNOWN
                if not values:
                    obs, _ = surveillance(stay, stay.intime, stay.outtime, episodes)
                    return INELIGIBLE if obs == ELIGIBLE else UNKNOWN
                return INELIGIBLE
            admissions.append(dict(subject_id=stay.subject_id, hadm_id=stay.hadm_id, icustay_id=stay.icustay_id,
                                   cadence_tier=tier, adult_status=stay.adult_status, linked_window_count=len(wins),
                                   eligible_window_count=len(nonoverlapping(w for w in wins if w.qc == ELIGIBLE)),
                                   unknown_qc_window_count=sum(w.qc == UNKNOWN for w in wins),
                                   hospital_days_ge1=len(hd1), hospital_days_ge2=len(hd2),
                                   hospital_day_indices_ge1=";".join(map(str, hd1)), hospital_day_indices_ge2=";".join(map(str, hd2)),
                                   icu_days_ge1=len(id1), icu_days_ge2=len(id2),
                                   icu_day_indices_ge1=";".join(map(str, id1)), icu_day_indices_ge2=";".join(map(str, id2)),
                                   longitudinal_sample_status=sample, longitudinal_adult_status=combine(sample, stay.adult_status),
                                   invasive_onset_analysis_status=any_event("analysis_eligibility", True),
                                   decompensation_proxy_status=any_event("decompensation_proxy_eligibility", True),
                                   recovery_analysis_status=any_event("analysis_eligibility", False),
                                   reason_codes="provided_windows_only;adult_" + stay.adult_status))
    for subject, tier in sorted(unmatched):
        admissions.append(dict(subject_id=subject, cadence_tier=tier, adult_status=UNKNOWN,
                               longitudinal_sample_status=UNKNOWN, longitudinal_adult_status=UNKNOWN,
                               invasive_onset_analysis_status=UNKNOWN, decompensation_proxy_status=UNKNOWN,
                               recovery_analysis_status=UNKNOWN,
                               reason_codes="clinical_stays_missing" if stays is None else "one_or_more_windows_not_uniquely_linked"))
    return links, events, admissions


def write_csv(path: Path, fields: list[str], data: list[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="raise")
        writer.writeheader()
        writer.writerows(data)


def sha256(path: Path | None) -> str | None:
    if path is None:
        return None
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def run(args: argparse.Namespace) -> dict:
    out = args.out.resolve()
    if out == REPO_ROOT or REPO_ROOT in out.parents:
        raise ValueError("linked clinical output must be outside this Git repository")
    if out.exists():
        raise ValueError("output directory already exists; choose a new external directory")
    windows = load_windows(args.windows)
    stays = load_stays(args.stays)
    episodes = load_episodes(args.episodes, stays)
    links, events, admissions = build_logs(windows, stays, episodes, args.min_event_windows, args.pre_hours, args.event_gap_hours)
    out.mkdir(parents=True)
    write_csv(out / "linked_windows.csv", LINK_FIELDS, links)
    write_csv(out / "episode_events.csv", EVENT_FIELDS, events)
    write_csv(out / "admission_log.csv", ADMISSION_FIELDS, admissions)
    manifest = {
        "schema_version": "1.0.0", "tool": "mimic3_spo2_clinical_link", "created_utc": datetime.now(timezone.utc).isoformat(),
        "script_sha256": sha256(Path(__file__)), "inputs_sha256": {"windows": sha256(args.windows), "stays": sha256(args.stays), "episodes": sha256(args.episodes)},
        "clinical_stays_supplied": stays is not None, "ventilation_episodes_supplied": episodes is not None,
        "event_assessment_status": "computed_from_supplied_exports" if episodes is not None and stays is not None else "unknown_missing_clinical_inputs",
        "counts": {"input_windows": len(windows), "input_stays": len(stays) if stays is not None else None,
                   "input_episodes": len(episodes) if episodes is not None else None, "linked_windows": sum(x["linkage_status"] == ELIGIBLE for x in links),
                   "event_rows": len(events), "admission_tier_rows": len(admissions)},
        "criteria": {"min_event_windows": args.min_event_windows, "pre_event_hours": args.pre_hours, "event_exclusion_hours": args.event_gap_hours,
                     "recovery_surveillance_hours": 48, "recovery_post_window_hours": [24, 48], "minimum_hospital_days": 2,
                     "minimum_windows_per_hospital_day": 1, "tiers_evaluated_separately": True, "adult_age_minimum_years": 18,
                     "threshold_status": "prespecified_engineering_filters_not_validated_predictive_cutoffs"},
        "restrictions": ["Local linkage outputs may contain credentialed MIMIC-III derivatives; do not commit or publish them.",
                         "The script does not certify input authenticity, clinical extraction quality, or dataset-wide completeness.",
                         "Unknown, planned, or merely recorded ventilation does not prove clinical decompensation.",
                         "Recovery is a conservative sustained-extubation respiratory proxy, not general clinical recovery.",
                         "Ineligible sample readiness describes only the supplied windows and this analysis design."],
    }
    manifest["outputs_sha256"] = {name: sha256(out / name) for name in ("linked_windows.csv", "episode_events.csv", "admission_log.csv")}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--windows", type=Path, required=True, help="QC windows CSV or CSV.GZ")
    parser.add_argument("--stays", type=Path, help="authorized local stays/admissions CSV or CSV.GZ")
    parser.add_argument("--episodes", type=Path, help="authorized adjudicated/derived ventilation episodes CSV or CSV.GZ")
    parser.add_argument("--out", type=Path, required=True, help="NEW output directory outside this repository")
    parser.add_argument("--min-event-windows", type=int, default=2)
    parser.add_argument("--pre-hours", type=float, default=24)
    parser.add_argument("--event-gap-hours", type=float, default=1)
    args = parser.parse_args()
    if args.min_event_windows < 1 or not (math.isfinite(args.pre_hours) and math.isfinite(args.event_gap_hours)
                                        and 0 <= args.event_gap_hours < args.pre_hours):
        parser.error("require min-event-windows >= 1 and 0 <= event-gap-hours < pre-hours, all finite")
    try:
        manifest = run(args)
    except (ValueError, OSError) as exc:
        parser.exit(2, f"Clinical linkage failed: {exc}\n")
    print(json.dumps({"counts": manifest["counts"], "event_assessment_status": manifest["event_assessment_status"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
