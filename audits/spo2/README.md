# MIMIC-IV SpO₂ sample-entropy availability census

**Audit date: 27 November 2026 (America/Chicago).** Base repository commit:
`fa04f4c23ace7b7838edb261a8296a61687102ef`.

This is a measured screening ledger for the **named open-access releases**, not
an enumeration of the credentialed full MIMIC-IV clinical database. It separates
signal availability, admission-day alignment, respiratory-event documentation,
and clinical interpretation. A signal candidate is not a validated entropy
estimate or a confirmed deterioration/recovery event.

## Start with these files

| File | What it contains |
|---|---|
| [patient_admission_log.csv](patient_admission_log.csv) | One row per available subject/admission, including nonqualifying and unknown entries; separate signal and clinical flags |
| [longitudinal_signal_candidates.csv](longitudinal_signal_candidates.csv) | Candidate admissions with repeated short segments or dense daily coverage under at least one declared protocol |
| [waveform/record_log.csv](waveform/record_log.csv) | Every waveform record, including source-absent numerics, failures, source clocks, cadence, and quality |
| [waveform/day_log.csv](waveform/day_log.csv) | Every recording-relative day, including partial days, with exact segment times and exclusion reasons |
| [waveform/six_hour_windows.csv.gz](waveform/six_hour_windows.csv.gz) | All six-hour signal windows beginning every hour, as losslessly compressed CSV; not event-anchored without clinical linkage |
| [waveform_clinical_linkage.csv](waveform_clinical_linkage.csv) | Exact subject/admission/ICU interval linkage for every waveform record |
| [linked_admission_days.csv](linked_admission_days.csv) | Hospital- and ICU-admission-aligned windows rebuilt from actual numerics for the verified overlaps |
| [clinical_demo/subjects.csv](clinical_demo/subjects.csv) | All 100 clinical-demo subjects, including the sparse charted-data screening flags |
| [clinical_demo/events.csv](clinical_demo/events.csv) | Documented ventilation/extubation candidates, lookbacks, censoring, and prospective documentation availability |
| [event_linkage_log.csv](event_linkage_log.csv) | Every selected clinical event checked against same-admission, same-ICU waveform availability |
| [linked_respiratory_context.csv](linked_respiratory_context.csv) | Observed oxygen-device/respiratory markers in the verified linked admissions |
| [support_marker_windows.csv](support_marker_windows.csv) | Separate SpO₂ lookback audits before documented NIV markers; these markers do not establish new NIV onset |
| [combined_summary.json](combined_summary.json) | Counts, input/output checksums, and scope |
| [validation_review.md](validation_review.md) | Independent, actually executed checks and their limits |

The machine-readable source summaries are [waveform/summary.json](waveform/summary.json)
and [clinical_demo/summary.json](clinical_demo/summary.json). All IDs and dates in
the logs are source deidentified IDs and shifted dates. Unknown event eligibility
must not be treated as an event-free control.

## Measured waveform results

The audit completed all **200 waveform records for 198 subjects** in the public
release, with **zero unresolved acquisition or analysis failures**. All 200
headers and 194 available numerics files passed their official SHA-256 checks.
The remaining six records have no numerics file in the source release; two of
the downloaded numerics files have no SpO₂ channel. All exclusions remain in
the ledger.

| Measure | Result |
|---|---:|
| Records / subjects with measured SpO₂ | 192 / 190 |
| Valid observations inside master-header intervals | 29,918,492 |
| Recording-day windows, including partial days | 485 |
| Complete six-hour windows, starting every hour | 8,006 |
| Subjects with any observed 30-minute segment on a 2-second grid | 178 |
| Subjects with such segments on at least two consecutive recording days | **108** |
| Subjects with strict native near-1-Hz 30-minute segments on consecutive recording days | **81** |
| Subjects with consecutive dense qualified recording days | **52** |
| Dense qualified recording days at the 200 / 500 / 1,000 consecutive-minute floors | 238 / 225 / 147 |

These counts describe recording-relative signal availability. They do not imply
that admission timing, decompensation, or recovery is known for all 198 subjects.
The combined ledger has **469 subject/admission rows across 294 distinct
subjects**, and the candidate export contains **108 admissions**. Only four
subjects occur in both named public sources.

The boundary audit separately records 1,083 valid-valued observations outside
master-header intervals, excluded conservatively rather than declared
physiologically invalid. See [waveform/boundary_audit.json](waveform/boundary_audit.json).

## Measured clinical and linkage results

The clinical demo contains **100 subjects, 275 hospital admissions, and 140 ICU
stays**. The complete chart scan contains 668,862 rows; 13,540 select the SpO₂ item,
and 13,496 valid observations fall inside their assigned ICU intervals. The other
44 occur outside those intervals and are logged as excluded. There were no
conflicting timestamps or redundant duplicate SpO₂ observations in this extract.
The median of stay-specific median charting intervals is **60 minutes**.

No demo subject meets the dense minute-based daily entropy screen from charted
SpO₂ alone. Fifty-five subjects have two consecutive qualifying sparse ICU days;
56 do when using hospital-admission day boundaries. These are **descriptive
charted-trajectory candidates**, not high-frequency entropy-ready subjects.

Five waveform records match four clinical-demo admissions by both identity and
ICU/hospital time. Rebuilding windows from the actual admission times gives:

| Subject ID | Admission ID | Recording(s) | Hospital days with a complete observed 30-minute segment at a 2-second grid | Dense qualified hospital days |
|---|---|---|---|---|
| 10014354 | 29600294 | 81739927 | 2, 3 | None |
| 10019003 | 21457723 | 87033314 | 1, 2, 3 | 2 |
| 10020306 | 23052851 | 83404654 | 6, 7, 8, 9 | 7, 8, 9 |
| 10039708 | 24928679 | 83411188; 85583557 | 1 | None |

Thus **three patients** have short-segment candidates on multiple true
hospital-admission days; **one** has multiple dense qualified hospital days.
The two records for 10039708 are separated by approximately two hours. The gap
remains missing; the observations are not joined into an artificial continuous
sequence.

There are 65 documented invasive-ventilation episodes, 49 planned extubations,
one unplanned extubation, and 20 provisional 48-hour liberation proxies in the
full demo. **None of the selected invasive-ventilation or extubation procedure
events occurs in the four waveform-linked admissions.** Some of the same
subjects have events in other admissions; these are explicitly not joined.

Absence of these selected procedure events does not establish absence of
ventilation. For example, admission 23052851 contains **four documented BiPAP
device observations** in the waveform interval, despite no selected NIV procedure
entry. The separate respiratory-context log preserves these observations and
their prior documented device/time gaps. They are not established new NIV onsets
or confirmed respiratory decompensations.

## What “sufficient” means in this screening log

These thresholds are explicit engineering choices for feasibility assessment,
not universally validated cutoffs for SampEn precision.

### Short-segment protocols

| Tier | Requirement within each candidate day/window | Interpretation |
|---|---|---|
| Strict native near-1-Hz | ≥1,200/1,800 valid observations, ≥1,199/1,799 seconds elapsed, adjacent intervals 0.5–1.5 seconds, median interval 0.9–1.1 seconds, no invalid/conflicting timestamp bridge | 20/30-minute native candidate with actual cadence recorded; jitter tolerance is audit-specific |
| Uniform observed 2-second grid | 600/900 consecutive occupied full 2-second bins; median of actual observations in each bin | 20/30-minute protocol at a distinct 2-second timescale; no interpolation |
| Uniform observed 5-second grid | 240/360 consecutive occupied full 5-second bins | Slower 20/30-minute sensitivity protocol |

Bins with explicit invalid or conflicting timestamps are missing in the 2/5-second
protocols. Partial terminal bins are excluded. The earliest qualifying segment
is selected deterministically and its start, exclusive end, sample count, SD,
unique-value count, saturation ceiling fraction, and constant-signal flag are
retained. No segment is chosen based on its entropy or clinical outcome.

Actual MIMIC-IV numeric timestamps are irregular. A representative verified
record has a 1.024-second median interval with 5th/95th percentiles around
0.320/1.729 seconds. Consequently, a strict native 1-Hz screen can fail even when
useful observed 2-second segments are available. The 2/5-second analyses are
different physical timescales from published 1-Hz SpO₂ analyses. Do not pool them
as interchangeable measurements or describe them as a 1-Hz replication.

Repeated short-segment eligibility requires at least **two consecutive days**
with a qualifying segment. A partial final day can contribute a fully observed
20/30-minute segment; it cannot pass the dense full-day screen. Recording-relative
days remain explicitly different from hospital- and ICU-admission days. The
recording census does not concatenate separate records to attain a run length.

### Dense minute-based protocol

A full 24-hour day requires ≥1,152 of 1,440 occupied minute bins (80%), a maximum
missing run of 30 minutes, and at least 200 consecutive observed minutes. The
500- and 1,000-consecutive-minute tiers are reported separately. Six-hour dense
windows require ≥288/360 occupied minutes, maximum missing run 10 minutes, and
at least 200 consecutive observed minutes. Minute bins contain observed medians.
No interpolation or forward fill is performed.

These provide slower-timescale signal-availability candidates. Later entropy
analysis must still freeze equal segment lengths, embedding dimension, tolerance
policy, and missing-template handling. Constant/ceiling-heavy signals are flagged
and retained; no finite, physiologically informative entropy value is presumed.
This census does **not** calculate SampEn or predictive performance.

### Clinical endpoints and censoring

The invasive-ventilation screen uses dictionary-verified procedure item 225792.
Overlapping/touching documented intervals are combined. An onset timestamp is a
documentation-based candidate; it may represent planned surgery, airway protection,
or a previously ongoing episode. Eight demo onsets have six observed ICU hours
with no prior invasive interval in that lookback; even these require adjudication.

The provisional recovery proxy requires explicit planned extubation, a matching
ventilation end, 48 hours alive in the same ICU, ≥36 observed follow-up SpO₂ hour
bins, and no documented repeat invasive ventilation, intubation, or tracheostomy.
Early discharge, death, readmission, continuing invasive support, and ambiguous
simultaneous intubation prevent success classification. This is not a validated
definition of broad “significant recovery.”

Event lookbacks include `[-6,0)`, `[-7,-1)`, `[-12,-6)`, and `[-24,-12)` hours.
The clinical logs also recompute what was actually documented by each window's
prediction cutoff, filtering raw rows on `storetime` **before** deduplication.
Late charting and future corrections therefore cannot silently leak into the
past-available screen. Short segments within a partly observed six-hour lookback
remain distinguishable from a complete six-hour observation period.

## Reproduce

Use Python 3.10+ with NumPy and pandas. From the repository root:

```sh
python3 scripts/census_clinical_spo2.py \
  --download-demo \
  --data-root local-data/mimic-iv-demo-2.2 \
  --dataset-label mimic-iv-demo-2.2 \
  --out audits/spo2/clinical_demo \
  --base-commit fa04f4c23ace7b7838edb261a8296a61687102ef

python3 scripts/census_waveform_spo2.py \
  --cache local-data/waveform \
  --out audits/spo2/waveform

python3 scripts/extract_linked_support_context.py

python3 scripts/combine_spo2_census.py \
  --support-context audits/spo2/linked_respiratory_context.csv

python3 scripts/package_spo2_audit.py

python3 -m unittest discover -s tests -p 'test_spo2_census.py' -q
```

Downloads reuse checksum-verified source caches. The source manifests contain
the official file hashes; output receipts record artifact and script hashes.
The waveform download does not fetch large ECG/PLETH waveform files.

## Completing the full clinical-release census

The full credentialed MIMIC-IV clinical tables were unavailable in this session.
The existing explorer repository contained no such tables; its historical large
monitoring cohort was MIMIC-III, which is not substituted for MIMIC-IV here.

The clinical script accepts an authorized full raw CSV release without a patient
or row limit and streams chart events through SQLite. Required tables are
`hosp/patients`, `hosp/admissions`, `icu/icustays`, `icu/d_items`,
`icu/chartevents`, and `icu/procedureevents`, as CSV or gzip CSV. Use an ignored
private result directory, for example:

```sh
python3 scripts/census_clinical_spo2.py \
  --data-root /path/to/authorized/mimic-iv \
  --dataset-label mimic-iv-3.1 \
  --out local-data/full-clinical-census
```

For the immediate high-frequency event-linkage question, a smaller authorized
clinical export for the **198 waveform subjects** is enough to finish linkage
for this entire public waveform release. The prepared
[BigQuery export SQL](../../sql/export_waveform_clinical_context.sql) lists those
exact source-verified subject IDs and the six raw-schema tables. It has **not
been executed**, because no credentialed BigQuery connection was available.
Such an export completes clinical context for the waveform cohort; it does not
enumerate all other MIMIC-IV clinical patients.

Before claiming a full-release census, verify the source inventory, assess
multi-table respiratory-support phenotypes, link all available waveform records
by exact identity and time, and audit event-window quality. Full EHR coverage
does not imply high-frequency recordings exist for every patient. The public
waveform release itself remains a bounded 200-record companion resource.

Only open-access source derivatives are published in this public repository.
Credentialed clinical derivatives must remain in a location permitted by the
source data-use agreement. The open derivative logs retain ODbL attribution and
license copies in each source subdirectory.

## Sources and attribution

- Moody et al., **MIMIC-IV Waveform Database v0.1.0**, PhysioNet,
  [DOI 10.13026/a2mw-f949](https://doi.org/10.13026/a2mw-f949).
  [Official resource and numeric-clock specification](https://physionet.org/content/mimic4wdb/0.1.0/).
- Johnson et al., **MIMIC-IV Clinical Database Demo v2.2**, PhysioNet,
  [DOI 10.13026/dp1f-ex47](https://doi.org/10.13026/dp1f-ex47).
  [Official public demo](https://physionet.org/content/mimic-iv-demo/2.2/).
- [Full MIMIC-IV v3.1 and derivative-sharing guidance](https://physionet.org/content/mimiciv/3.1/).
- Gheorghita et al., 2022. [Reduced oxygen saturation entropy is associated with poor prognosis in critically ill patients with sepsis](https://pubmed.ncbi.nlm.nih.gov/36541282/).
  The 30-minute native 1-Hz precedent is not a validation of this census or its endpoints.
- Feng et al., 2026. [Interpreting peripheral oxygen saturation variability in critical illness](https://pmc.ncbi.nlm.nih.gov/articles/PMC13140704/).
  The 20-minute protocol is a precedent for segment duration, not for changing the sampling interval.
- [PhysioNet sample-entropy reference implementation and methods](https://physionet.org/content/sampen/1.0.0/).
- [Official MIMIC Code respiratory-support concept](https://github.com/MIT-LCP/mimic-code/blob/main/mimic-iv/concepts/treatment/ventilation.sql), for subsequent comprehensive support phenotyping; the present event census does not claim to execute that concept.

The data originate from PhysioNet and the MIT Laboratory for Computational
Physiology. The availability filters, derived grids, linkage ledger, and
screening decisions are new work and are not endorsed by the data providers.
