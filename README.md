# MIMIC Atlas — recovery edition

## MIMIC-III SpO₂ eligibility audit · 2026-11-27

[Eligibility log and measured status](research/mimic3-spo2-eligibility/STATUS.md). This log enumerates every public matched-monitor subject and numerics record, with actual sample-quality results where assessed, separate 1-Hz and minute-resolution tiers, explicit unresolved records, and a resumable batch pipeline. Admission-day, ventilation, and recovery eligibility requires authorized clinical linkage and is currently unknown. Read the completeness flags before treating this as a finished cohort.

## MIMIC-IV SpO₂ entropy eligibility census · 2026-11-27

New measured, reproducible availability logs are in **[audits/spo2](audits/spo2/README.md)**. They screen the complete **public MIMIC-IV Waveform v0.1.0** and **clinical demo v2.2**, retain every source patient/record and exclusion, and distinguish recording-day signal candidates from admission-aligned and event-linked analyses. The full credentialed MIMIC-IV clinical release is **not connected or enumerated**. These logs do not certify entropy precision or clinical decompensation/recovery.

- [Patient/admission screening log](audits/spo2/patient_admission_log.csv)
- [Longitudinal signal candidates](audits/spo2/longitudinal_signal_candidates.csv)
- [Waveform record audit](audits/spo2/waveform/record_log.csv)
- [Clinical event and prospective-availability log](audits/spo2/clinical_demo/events.csv)
- [Methods, measured counts, reproduction, and limitations](audits/spo2/README.md)

This adds research logs and scripts; the historical explorer/workbench remains documented below.

**Application recovery status (2026-11-26):** The original deployed source was not recovered. The previous README is retained below as historical documentation, not a list of current files. New executable local-import workbench: `dist/`. See [Recovery ledger](RECOVERY.md) and [Workbench guide](WORKBENCH.md). The recovery workbench includes no original patient dataset or fitted models; the audit directories contain open-source-derived research logs. The previous site was not overwritten.

---

## Historical README (verbatim)

# MIMIC Atlas

An independent clinical data explorer designed for anesthesiology residents and attendings. Built as a dependency-free static application with local typefaces and responsive SVG charts.

## Application

- Trajectory lab: 2,244 patients in a fixed first-24-hour analysis, with level-aware and within-patient-centered representations, PCA and t-SNE maps, group profiles, patient inspection, sensitivity results, and reproducible downloads. An additional four-signal analysis includes 744 patients.
- Linked clinical: diagnosis, treatment, and outcome views for the expanded monitoring index. Four actual public-demo patients are linked by subject identity and exact ICU/hospital intervals; 4,578 remain clinically unknown. Includes group filters, complete treatment-observation exports, and browser-memory clinical-overlay import.
- Monitoring atlas: a large real MIMIC-III bedside-numerics collection; measured per-signal coverage, recorded monitor-location and observed-pattern filters, patient-level median/IQR curves, a broader-coverage sensitivity comparison, paginated records, individual trajectories and source-bearing CSV exports.
- Overview: computed demo counts, length-of-stay distribution, measurement availability, and an actual patient trajectory.
- Clinical lenses: respiratory failure, sepsis/shock, cardiovascular disease, AKI, and surgical-service care. Rules are disclosed; groups overlap.
- Patient trajectories: 13 selectable signals, exact hourly gaps, synchronized cursor, 24/72/168-hour and complete-stay views, selected documented infusion/procedure intervals, hospital diagnosis context.
- Cohort explorer: age, recorded sex, care unit, clinical lens, ICU duration, measurement availability, hospital outcome, and free-text/code search; sorting, pagination, browser-local saved views, and provenance-bearing CSV export.
- Data guide: full-release context, relational hierarchy, variable dictionary, source items, quality bounds, methods, sources, and reproducible data downloads.

## Current monitoring release

| Measure | Count |
|---|---:|
| Imported distinct participants / recordings | 4,582 |
| Default ≥24h, ≥70% HR and SpO₂ subset | 2,491 |
| Valid selected native monitor values | 42,631,793 |
| Qualifying hourly metric bins | 718,608 |
| Frozen candidate recordings attempted | 4,588 |
| Excluded records with no valid selected values | 6 |

All 4,588 candidates in the frozen assessment were attempted. Source header assessment remains a bounded first-record sample; this completion does not mean all MIMIC clinical patients or all 22,247 numeric recordings were imported. The source screening audit supplies that denominator.

## Data scope

The **Monitoring atlas** uses the open **MIMIC-III Waveform Database Matched Subset 1.0**. It imports actual minute-sampled monitor numerics from a frozen assessment of 8,711 participants’ first index-listed recordings. Of these, 4,588 recording headers qualify for the extraction. Exact successfully decoded counts, invalid-record exclusions, and the default coverage subset appear in `dist/data/monitoring/index.json`, `acquisition-provenance.json`, and `validation-report.json`.

The source index has 10,269 numeric-record participants and 22,247 recordings. This edition is a bounded extract of that collection. The default view requires at least 24 recording hours and at least 70% valid native samples in **each** of HR and SpO₂. Arterial pressure is optional. The high-coverage preset raises the coverage requirement to 90%. Broader records remain accessible, and the comparison removes only the coverage cutoff while preserving the other selection rules.

Monitoring time begins at recording start. The expanded records contain monitor measurements and, where supplied in the actual header, recorded location. They do not supply linked age, sex, diagnoses, treatments, or outcomes. The collection includes adult and neonatal monitoring; location metadata does not establish adult eligibility. An hourly median requires at least half of the expected source samples to be valid. No gaps are imputed or interpolated. The full method, selected channel aliases, calibration, validity bounds, selection audit, frozen headers, source hashes, and reusable scripts are downloadable from the monitoring Methods view.

The separate **clinical demo views** use the official public **MIMIC-IV demo 2.2** (100 patients, 140 ICU-table stays) and **MIMIC-III demo 1.4** (100 patients, 136 ICU-table stays). No credentialed full dataset is connected. Published full-release counts appear only as contextual reference and are labeled separately.

The source datasets overlap in calendar coverage; no pooled independent-patient estimates are supplied. III's demo samples eventual decedents and must not support a population mortality estimate or naive cross-release outcome comparison. In the clinical views, time is elapsed since ICU admission. In the monitoring workspace, time is elapsed since recording start. No synthetic values, imputation, or forward fill are used. Raw high-rate waveforms are not imported. The separate monitoring workspace uses minute-sampled numerics from the open matched waveform collection.

The clinical-demo derivative database retains 124,587 observed hourly metric bins and 145,595 selected numeric observations before hourly aggregation and arterial-MAP preference. All 61 source files passed official SHA-256 verification. Full extraction methodology and licensing are in `dist/data/README.md`.

## Development

For the monitoring extract, see `dist/data/monitoring/README.md`. The portable `acquire_numeric.py` uses the included frozen header manifest and source index, retrieves only public numeric files, and respects a shared request-rate limit and server cooldowns. The portable `validate_monitor_output.py` verifies identities, coverage denominators, time bounds, the hourly availability rule, and every precomputed six-hour summary.

The deployable app is `dist/`. There is no dependency installation or build step. Serve it over HTTP; the application fetches local JSON assets. The tracked `.openai/hosting.json` identifies the Site and static directory.

Data production: run `python scripts/download_demo.py`, then `python scripts/build_demo.py`. These operate on public demo downloads and write `scripts/output/`. Copy the resulting JSON into `dist/data/` after validating changes. Download and source directories are ignored by Git. The same scripts are downloadable from the Methods view.

## Verification performed

- Independently reconstructed all 4,582 trajectory eligibility decisions and verified the three fitted models, PCA outputs, memberships, and group summaries. The first-day analysis uses completeness within that day; it differs from the whole-record monitoring preset.
- Verified all four clinical matches and all 367 original positive vasoactive observations. Only one clinically linked person meets the primary trajectory-analysis criteria with a fully contained analysis window; zero clinical inferential tests were executed.
- UI data validation checks model counts, centered profiles, unknown-aware outcomes, source-identity rejection, interval eligibility, all-event CSV exports, and valid rendered values. Browser checks covered research models, embedding controls, linked views, and navigation to the correct full recording; the last file-picker interaction was interrupted by a browser-connection failure.
- Monitoring numeric files: exact length, every channel’s WFDB checksum and initial digital value, calibrated conversion and missing-sentinel handling. Independent WFDB reference checks and header-grammar checks accompany the dataset.
- Monitoring output: unique participants, consistent source and display counts, valid-sample fractions, hourly coverage, ordered time bounds, and exact six-hour aggregation, with a downloadable validation report.
- Monitoring UI: measured filters, source-location/pattern selection, broader-coverage comparison and both-series contributors, pagination, CSV provenance, synchronized hourly cursor and 24-hour upper bound. Responsive widths checked at 390, 768, and 1024 pixels; the table’s horizontal scroll remains within its own container.
- Independent review of metric item IDs, unit conversion, times, denominator reconciliation, treatment scope, and clinical lens rules.
- Node syntax checks for all JavaScript modules.
- Desktop browser checks of dataset switching, clinical cohorts, metric and comparison controls, patient search, channel toggles, exact time-window bounds, cursor values, cohort filters/pagination, saved views, empty search recovery, dictionary search, and CSV download.
- Responsive browser review at 390-pixel phone and 1024-pixel tablet iframe viewports; no page-level horizontal overflow observed.
- Time-window correction ensures a 24-hour view includes hourly bins 0–23; missing hours remain omitted.

## License and attribution

The source databases and derived JSON are ODbL 1.0. The monitoring collection is attributed to Benjamin Moody, George Moody, Mauricio Villarroel, Gari D. Clifford, and Ikaro Silva; the clinical datasets to Johnson and colleagues; both to PhysioNet and the MIT Laboratory for Computational Physiology. Complete database license copies are in `dist/data/`. Local typefaces are redistributed under their SIL Open Font Licenses in `dist/assets/licenses/`.

This is an independent educational explorer, not endorsed by the dataset providers. Clinical patterns are descriptive and are not treatment-effect estimates or bedside recommendations.
