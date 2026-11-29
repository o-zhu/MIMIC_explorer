"""Synthetic-only tests; none of these identifiers or observations are patients."""

import argparse
import csv
import gzip
import importlib.util
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path


MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "mimic3_spo2_clinical_link.py"
SPEC = importlib.util.spec_from_file_location("mimic3_spo2_clinical_link", MODULE_PATH)
M = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = M
SPEC.loader.exec_module(M)
T0 = datetime(2200, 1, 1)


def at(hours):
    return T0 + timedelta(hours=hours)


def stay(**changes):
    base = M.Stay("1", "10", "100", at(0), at(240), at(8), at(240), False, None,
                  "HOME", 50, True, at(0), at(240))
    return replace(base, **changes)


def episode(**changes):
    base = M.Episode("synthetic_ep_1", "1", "10", "100", at(72), at(120), "invasive", "extubated", "emergent", "synthetic_fixture")
    return replace(base, **changes)


def window(name, start, tier="1min_6h", qc="eligible", subject="1"):
    begin = at(start)
    return M.Window(name, subject, begin, begin + timedelta(seconds=M.TIERS[tier]), qc, tier, "synthetic_fixture", "1")


def onset_windows():
    return [window("synthetic_pre_a", 48), window("synthetic_pre_b", 54), window("synthetic_pre_c", 60)]


def select_event(events, kind="invasive_ventilation_onset", tier="1min_6h", episode_id="synthetic_ep_1"):
    return next(row for row in events if row["event_type"] == kind and row["cadence_tier"] == tier and row["episode_id"] == episode_id)


class ClinicalLinkageTests(unittest.TestCase):
    def test_missing_clinical_data_remains_unknown(self):
        links, events, logs = M.build_logs(onset_windows(), None, None)
        self.assertTrue(all(row["linkage_status"] == "unknown" for row in links))
        self.assertEqual(events, [])
        self.assertEqual(logs[0]["longitudinal_adult_status"], "unknown")
        self.assertEqual(logs[0]["recovery_analysis_status"], "unknown")

    def test_admission_day_and_icu_day_are_different(self):
        # 20-26h crosses an admission-day edge but stays in ICU day 1 (8-32h).
        # 30-36h lies in hospital day 2 but crosses the ICU-day edge at 32h.
        wins = [window("synthetic_a", 20), window("synthetic_b", 30)]
        links, _, logs = M.build_logs(wins, [stay()], None)
        self.assertEqual(links[0]["hospital_admission_day"], "")
        self.assertEqual(links[0]["icu_admission_day"], 1)
        self.assertEqual(links[1]["hospital_admission_day"], 2)
        self.assertEqual(links[1]["icu_admission_day"], "")
        self.assertEqual(logs[0]["hospital_days_ge1"], 1)
        self.assertEqual(logs[0]["longitudinal_sample_status"], "ineligible")

    def test_half_open_stay_boundaries_and_ambiguity(self):
        s = stay(outtime=at(72))
        self.assertEqual(M.link_window(window("synthetic_last", 66), [s])[1], "eligible")
        self.assertEqual(M.link_window(window("synthetic_next", 72), [s])[1], "unknown")
        self.assertEqual(M.link_window(window("synthetic_cross", 70), [s])[2], "window_crosses_stay_boundary")
        overlapping = replace(s, icustay_id="101", intime=at(40))
        self.assertEqual(M.link_window(window("synthetic_ambiguous", 60), [s, overlapping])[2], "ambiguous_stay_intervals")
        unknown_stay = replace(s, icustay_id="102", outtime=None)
        self.assertEqual(M.link_window(window("synthetic_uncertain", 60), [s, unknown_stay])[1], "unknown")

    def test_same_subject_is_not_enough_without_interval_match(self):
        _, status, why = M.link_window(window("synthetic_before", -12), [stay()])
        self.assertEqual((status, why), ("unknown", "no_matching_stay"))
        _, status, _ = M.link_window(window("synthetic_other", 48, subject="2"), [stay()])
        self.assertEqual(status, "unknown")

    def test_onset_readiness_requires_disjoint_contained_same_tier_windows(self):
        wins = onset_windows() + [window("synthetic_overlap", 48), window("synthetic_perievent", 66)]
        _, events, _ = M.build_logs(wins, [stay()], [episode()])
        onset = select_event(events)
        self.assertEqual(onset["pre_eligible_window_count"], 3)
        self.assertEqual(onset["pre_covered_seconds"], 18 * 3600)
        self.assertEqual(onset["pre_partial_window_count"], 1)
        self.assertEqual(onset["pre_full_interval_coverage"], "false")
        self.assertEqual(onset["analysis_eligibility"], "eligible")
        self.assertEqual(onset["decompensation_proxy_eligibility"], "eligible")
        mixed = [window("synthetic_minute", 48), window("synthetic_second", 60, "1hz_30min")]
        _, mixed_events, _ = M.build_logs(mixed, [stay()], [episode()])
        self.assertTrue(all(row["pre_data_status"] == "ineligible" for row in mixed_events if row["event_type"] == "invasive_ventilation_onset"))

    def test_duplicate_overlapping_windows_never_count_twice(self):
        wins = [window("synthetic_a", 48), window("synthetic_b", 48), window("synthetic_c", 50)]
        result = M.window_availability(wins, at(48), at(71), 2)
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["status"], "ineligible")
        self.assertEqual(result["covered_seconds"], 8 * 3600)

    def test_planned_and_unknown_onsets_are_not_decompensation(self):
        for context, expected in [("planned", "ineligible"), ("unknown", "unknown")]:
            _, events, _ = M.build_logs(onset_windows(), [stay()], [episode(onset_context=context)])
            onset = select_event(events)
            self.assertEqual(onset["analysis_eligibility"], "eligible")
            self.assertEqual(onset["decompensation_proxy_eligibility"], expected)

    def test_prior_ventilation_excludes_new_onset_baseline(self):
        prior = episode(episode_id="synthetic_prior", start=at(24), end=at(60), end_reason="extubated")
        _, events, _ = M.build_logs(onset_windows(), [stay()], [prior, episode()])
        onset = select_event(events)
        self.assertEqual(onset["baseline_support_status"], "ineligible")
        self.assertEqual(onset["analysis_eligibility"], "ineligible")

    def test_excluded_perievent_hour_is_still_checked_for_support(self):
        prior = episode(episode_id="synthetic_perievent_support", start=at(71.1), end=at(71.9), end_reason="extubated")
        _, events, _ = M.build_logs(onset_windows(), [stay()], [prior, episode()])
        self.assertEqual(select_event(events)["analysis_eligibility"], "ineligible")

    def test_onset_at_icu_outtime_cannot_belong_to_that_stay(self):
        _, events, _ = M.build_logs(onset_windows(), [stay(outtime=at(72))], [episode()])
        self.assertEqual(select_event(events)["endpoint_status"], "unknown")

    def test_unassigned_or_unknown_type_episode_never_establishes_no_endpoint(self):
        for ep in [episode(icustay_id=""), episode(kind="unknown")]:
            _, _, logs = M.build_logs(onset_windows(), [stay()], [ep])
            self.assertEqual(logs[0]["invasive_onset_analysis_status"], "unknown")
            self.assertEqual(logs[0]["recovery_analysis_status"], "unknown")

    def test_partial_stay_extract_retains_unmatched_subjects(self):
        wins = onset_windows() + [window("synthetic_unmatched_subject", 48, subject="2")]
        _, _, logs = M.build_logs(wins, [stay()], None)
        unknown = next(row for row in logs if row["subject_id"] == "2")
        self.assertEqual(unknown["longitudinal_sample_status"], "unknown")
        self.assertEqual(unknown["reason_codes"], "one_or_more_windows_not_uniquely_linked")

    def test_no_assumption_of_surveillance_from_icu_bounds(self):
        for changed in [stay(surveillance_complete=None), stay(coverage_end=at(50)), stay(coverage_start=None)]:
            _, events, _ = M.build_logs(onset_windows(), [changed], [episode()])
            onset = select_event(events)
            self.assertEqual(onset["pre_data_status"], "eligible")
            self.assertEqual(onset["baseline_surveillance_status"], "unknown")
            self.assertEqual(onset["analysis_eligibility"], "unknown")

    def test_age_unknown_and_children_separate_from_sample_qc(self):
        for age, expected in [(None, "unknown"), (12, "ineligible"), (90, "eligible")]:
            _, events, _ = M.build_logs(onset_windows(), [stay(age=age)], [episode()])
            onset = select_event(events)
            self.assertEqual(onset["pre_data_status"], "eligible")
            self.assertEqual(onset["analysis_eligibility"], expected)

    def test_confirmed_recovery_and_pre_post_pair(self):
        wins = [window("synthetic_pre_r1", 96), window("synthetic_pre_r2", 102),
                window("synthetic_post_r1", 144), window("synthetic_post_r2", 150)]
        _, events, _ = M.build_logs(wins, [stay()], [episode()])
        event = select_event(events, "sustained_extubation_recovery_proxy")
        self.assertEqual(event["endpoint_status"], "eligible")
        self.assertEqual(event["analysis_eligibility"], "eligible")
        self.assertEqual(event["paired_pre_post_eligibility"], "eligible")
        self.assertEqual(event["baseline_support_status"], "eligible")
        self.assertEqual(event["post_eligible_window_count"], 2)

    def test_recovery_requires_explicit_extubation(self):
        for reason, expected in [("unknown", "unknown"), ("transfer", "ineligible"), ("tracheostomy", "ineligible")]:
            self.assertEqual(M.recovery(stay(), episode(end_reason=reason), [episode()])[0], expected)
        self.assertEqual(M.recovery(stay(), episode(end=None), [episode()])[0], "unknown")

    def test_recovery_censoring_hospice_death_and_missing_outcome(self):
        checks = [
            (stay(discharge=at(150), outtime=at(150)), "unknown"),
            (stay(coverage_end=at(150)), "unknown"),
            (stay(discharge_location=""), "unknown"),
            (stay(discharge_location="HOSPICE-HOME"), "ineligible"),
            (stay(died=True, death=at(167)), "ineligible"),
            (stay(died=True, death=at(168)), "ineligible"),
            (stay(died=True, death=None), "unknown"),
            (stay(died=None), "unknown"),
        ]
        for record, expected in checks:
            with self.subTest(expected=expected, record=record):
                self.assertEqual(M.recovery(record, episode(), [episode()])[0], expected)

    def test_later_hospital_death_does_not_erase_48h_response(self):
        later_death = stay(died=True, death=at(180), discharge=at(180), outtime=at(180),
                          coverage_end=at(180), discharge_location="DEAD/EXPIRED")
        status, reasons = M.recovery(later_death, episode(), [episode()])
        self.assertEqual(status, "eligible")
        self.assertEqual(reasons, ["sustained_48h_extubation_respiratory_recovery_proxy"])
        # A known later death establishes survival at the horizon even if the
        # binary hospital-expiry flag was omitted in the export.
        self.assertEqual(M.recovery(replace(later_death, died=None), episode(), [episode()])[0], "eligible")

    def test_postgresql_boolean_csv_values(self):
        self.assertIs(M.truth("t"), True)
        self.assertIs(M.truth("f"), False)

    def test_reintubation_in_another_icu_prevents_recovery(self):
        rein = episode(episode_id="synthetic_reintubation", icustay_id="101", start=at(167), end=at(200))
        self.assertEqual(M.recovery(stay(), episode(), [episode(), rein])[0], "ineligible")
        # Exactly 48h is outside the half-open surveillance interval.
        at_horizon = replace(rein, start=at(168))
        self.assertEqual(M.recovery(stay(), episode(), [episode(), at_horizon])[0], "eligible")

    def test_unknown_episode_bounds_prevent_false_negative_support(self):
        unresolved = episode(episode_id="synthetic_uncertain", start=at(36), end=None, end_reason="unknown")
        status, _ = M.support_free([unresolved], "1", "10", at(48), at(71))
        self.assertEqual(status, "unknown")

    def test_longitudinal_minimum_and_stricter_day_counts(self):
        wins = [window("synthetic_d1a", 12), window("synthetic_d1b", 18), window("synthetic_d2", 36)]
        _, _, logs = M.build_logs(wins, [stay()], None)
        log = logs[0]
        self.assertEqual(log["hospital_days_ge1"], 2)
        self.assertEqual(log["hospital_days_ge2"], 1)
        self.assertEqual(log["longitudinal_sample_status"], "eligible")
        self.assertEqual(log["longitudinal_adult_status"], "eligible")
        self.assertEqual(log["invasive_onset_analysis_status"], "unknown")

    def test_compressed_input_and_external_outputs(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = base / "synthetic_windows.csv.gz"
            fields = ["window_id", "subject_id", "start_time", "end_time", "sample_qc_status", "cadence_tier"]
            with gzip.open(source, "wt", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=fields)
                writer.writeheader()
                writer.writerow(dict(window_id="synthetic", subject_id="p000001", start_time=M.iso(at(48)),
                                     end_time=M.iso(at(54)), sample_qc_status="eligible", cadence_tier="1min_6h"))
            args = argparse.Namespace(windows=source, stays=None, episodes=None, out=base / "private_results",
                                      min_event_windows=2, pre_hours=24, event_gap_hours=1)
            manifest = M.run(args)
            self.assertFalse(manifest["clinical_stays_supplied"])
            self.assertEqual(manifest["counts"]["linked_windows"], 0)
            self.assertTrue((args.out / "admission_log.csv").exists())
            self.assertEqual(M.load_windows(source)[0].subject_id, "1")
            args.out = M.REPO_ROOT / "forbidden_patient_outputs"
            with self.assertRaisesRegex(ValueError, "outside this Git repository"):
                M.run(args)
            self.assertFalse(args.out.exists())

    def test_end_to_end_three_exports_and_foreign_key_rejection(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            def write(name, data):
                path = base / name
                with path.open("w", newline="") as stream:
                    writer = csv.DictWriter(stream, fieldnames=list(data[0]))
                    writer.writeheader()
                    writer.writerows(data)
                return path
            window_rows = [dict(window_id=w.window_id, subject_id=w.subject_id, start_time=M.iso(w.start),
                                end_time=M.iso(w.end), sample_qc_status=w.qc, cadence_tier=w.tier) for w in onset_windows()]
            windows_path = write("synthetic_windows.csv", window_rows)
            stays_path = write("synthetic_stays.csv", [dict(subject_id="1", hadm_id="10", icustay_id="100",
                               admittime=M.iso(at(0)), dischtime=M.iso(at(240)), intime=M.iso(at(8)), outtime=M.iso(at(240)),
                               age_at_admission_years="50", hospital_expire_flag="0", deathtime="", discharge_location="HOME",
                               ventilation_ascertainment_complete="true", ventilation_coverage_start=M.iso(at(0)),
                               ventilation_coverage_end=M.iso(at(240)))])
            episode_rows = [dict(episode_id="synthetic_ep_1", subject_id="1", hadm_id="10", icustay_id="100",
                                 start_time=M.iso(at(72)), end_time=M.iso(at(120)), ventilation_type="invasive",
                                 end_reason="extubated", onset_context="emergent", provenance="synthetic_fixture")]
            episodes_path = write("synthetic_episodes.csv", episode_rows)
            args = argparse.Namespace(windows=windows_path, stays=stays_path, episodes=episodes_path,
                                      out=base / "synthetic_linkage", min_event_windows=2, pre_hours=24, event_gap_hours=1)
            result = M.run(args)
            self.assertEqual(result["counts"]["linked_windows"], 3)
            self.assertTrue(result["clinical_stays_supplied"])
            with (args.out / "episode_events.csv").open() as stream:
                events = list(csv.DictReader(stream))
            self.assertEqual(select_event(events)["analysis_eligibility"], "eligible")
            episode_rows[0]["subject_id"] = "2"
            bad_path = write("synthetic_bad_episodes.csv", episode_rows)
            with self.assertRaisesRegex(ValueError, "does not match hospital admission"):
                M.load_episodes(bad_path, M.load_stays(stays_path))

    def test_invalid_clocks_ids_and_qc_durations_fail(self):
        with self.assertRaises(ValueError):
            M.timestamp("2200-01-01T00:00:00+00:00")
        with self.assertRaises(ValueError):
            M.identifier("1.5", "subject_id")
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "synthetic_bad_windows.csv"
            path.write_text("window_id,subject_id,start_time,end_time,sample_qc_status,cadence_tier\n"
                            "synthetic,1,2200-01-01 00:00:00,2200-01-01 00:30:00,eligible,1min_6h\n")
            with self.assertRaisesRegex(ValueError, "duration"):
                M.load_windows(path)


if __name__ == "__main__":
    unittest.main()
