# Local clinical linkage for MIMIC-III SpO₂ windows

`scripts/mimic3_spo2_clinical_link.py` joins sample-level QC results to an
**authorized local** MIMIC-III admissions/ICU-stay extract and a separate
adjudicated or derived ventilation-episode extract. It uses only the Python
standard library. It does not obtain credentialed clinical data, reconstruct
events from low SpO₂, or certify the quality of a clinical extraction.

**No real full-release clinical cohort was executed or validated for this
repository addition.** The accompanying tests use explicitly synthetic records.
Without the clinical inputs, admission-day, ventilation, adult-cohort, and
recovery eligibility remain **unknown**. Public recording days are not admission
days.

## Run outside the repository

The following paths are placeholders for files supplied by an authorized user:

```sh
python scripts/mimic3_spo2_clinical_link.py \
  --windows /secure/research/spo2_windows.csv.gz \
  --stays /secure/research/mimic3_stays.csv.gz \
  --episodes /secure/research/mimic3_ventilation_episodes.csv.gz \
  --out /secure/research/spo2_linkage_run_001
```

`--out` must be a new directory **outside this Git repository**. The program
rejects an output path inside the checkout, including a resolved symlink into
it. All linked rows, clinical event tables, admission logs, and the execution
manifest remain there; do not commit or publish these restricted derivatives.
The program prints aggregate execution counts only. This path check is an
accidental-publication safeguard, not a substitute for the dataset agreement.

### Preparing the stay extract in an authorized PostgreSQL installation

[`scripts/sql/mimic3_spo2_stays.sql`](../scripts/sql/mimic3_spo2_stays.sql) provides
a read-only export using the official MIMIC-III `patients`, `admissions`, and
`icustays` schema. It retains all ICU rows and uses matching subject and admission
keys. Table names are unqualified: set the connection's search path to the
authorized local MIMIC-III schema. It does not require a particular cloud
provider. For an installation whose schema is named `mimiciii`, an example is:

```sh
PGOPTIONS='-c search_path=mimiciii,public' \
  psql --no-psqlrc --dbname YOUR_AUTHORIZED_DATABASE --set ON_ERROR_STOP=1 \
  --file scripts/sql/mimic3_spo2_stays.sql \
  --output /secure/research/mimic3_stays.csv
```

This command is an example for the authorized researcher; **no clinical query
was executed here**. The export emits actual admission/stay fields and a
completed-years age top-coded at 90 (`90` means `90+`, never an exact older age).
Its extra `age_topcoded_90_or_older` column discloses that recoding. It uses
`admissions.deathtime` and `admissions.hospital_expire_flag`, not the patient's
eventual death flag.

The SQL deliberately emits **false** ventilation-ascertainment completeness and
NULL coverage bounds. These three tables cannot establish support-free time.
They must remain unresolved until a separate reviewed clinical extraction
establishes the surveillance interval; the helper does not turn them on.
PostgreSQL CSV boolean values `t`/`f` are accepted by the linker.

To audit missing-input behavior, omit `--stays` and `--episodes`; the program
preserves the public QC rows and emits explicit unknown clinical assessments.
Do not interpret the resulting empty event table as evidence of no ventilation.

All three inputs accept UTF-8 CSV or `.csv.gz`. Column names are lowercase and
case sensitive. Extra columns are ignored. All intervals are half open,
`[start, end)`. Timestamps must be naive ISO 8601 shifted MIMIC timestamps, with
a space or `T` between date and time. Do not convert them to real calendar time,
combine different deidentification clocks, or use recording-relative hours as
absolute timestamps. Invalid IDs, inconsistent foreign keys, duplicate primary
keys, incompatible timezones, and invalid known intervals stop the run with a
row-numbered validation error.

## 1. Sample QC windows

| Column | Required | Meaning |
|---|---|---|
| `window_id` | Yes | Unique stable identifier for this complete QC window. |
| `subject_id` | Yes | Matched MIMIC-III subject ID; numeric or `p000123` form. |
| `start_time`, `end_time` | Yes | Shifted absolute interval bounds; both may be blank if the clock is unknown. |
| `sample_qc_status` | Yes | `eligible`, `ineligible`, or `unknown`. |
| `cadence_tier` | Yes | `1hz_30min` or `1min_6h`. These are evaluated separately. |
| `record_path` | No | Public source record identifier/path for provenance. |
| `record_day` | No | Source recording-relative day, preserved without reinterpretation. |
| `reason_codes` | No | Reasons attached by the upstream sample-QC process. |

The upstream contract is a complete, contiguous 1,800-sample window at 1 Hz
(30 minutes) or a complete, contiguous 360-sample window at one sample/minute
(6 hours). An eligible window has no missing samples or values outside
`(0, 100]`, at least two distinct values, and nonzero standard deviation. These
are explicit engineering filters for future entropy work, **not validated
predictive cutoffs**, and do not prove estimator convergence or physiological
signal quality. The linker validates the corresponding elapsed duration; it
does not reread samples to independently verify the supplied QC status.

An hourly median or a charted SpO₂ series cannot be relabeled as either tier.
No interpolation, zero filling, or gap compression is performed here.

## 2. Authorized stays/admissions extract

Provide one row per ICU stay. Repeat the identical admission metadata for
multiple stays in the same hospitalization.

| Column | Required | Meaning |
|---|---|---|
| `subject_id`, `hadm_id`, `icustay_id` | Yes | MIMIC-III relational identifiers. |
| `admittime`, `dischtime` | Yes | Hospital admission/discharge timestamps; a blank endpoint makes the interval uncertain. |
| `intime`, `outtime` | Yes | ICU admission/discharge timestamps. |
| `age_at_admission_years` | No | Derived age used only to establish adult eligibility (age ≥18). Missing age remains unknown. |
| `hospital_expire_flag` | No | `0`/`false`, `1`/`true`, or blank/`unknown`. Missing is not survival. |
| `deathtime` | No | Documented in-hospital death time; never silently substitutes for missing event data. |
| `discharge_location` | No | Actual admission discharge disposition. Missing leaves hospice exclusion unknown. |
| `ventilation_ascertainment_complete` | No | Explicit `true` only if the exported episodes exhaustively capture invasive support in the stated coverage interval. |
| `ventilation_coverage_start`, `ventilation_coverage_end` | No | Continuous interval of complete clinical ventilation surveillance, potentially extending beyond the index ICU into the same hospitalization. |

The helper requires known intervals to obey
`admittime <= intime < outtime <= dischtime`. Review genuine source anomalies
upstream instead of silently clipping them. It does not assume that an ICU
stay is fully observed for respiratory support merely because ICU timestamps
exist. A complete-surveillance assertion must come from the extraction and its
quality review, not from this helper.

Age should be derived using the release's deidentification rules; very old
patients have altered birth dates. A displayed numerical age from a shifted
date must not be presented as a precise biological age. Care unit or waveform
location is not a substitute for age.

The provided SQL top-codes age at 90 and emits an extra disclosure column;
these values should not be used as exact older ages in subsequent models.

## 3. Authorized ventilation episodes

The episode input is a clinical derivation, not a list of isolated ventilator
settings. Document the exact extraction implementation/version and its event
timing uncertainty. MIMIC-III MetaVision and CareVue require appropriate source
handling; ordinary oxygen therapy or noninvasive ventilation must not be
classified as invasive mechanical ventilation.

| Column | Required | Meaning |
|---|---|---|
| `episode_id` | Yes | Unique derived/adjudicated episode ID. |
| `subject_id`, `hadm_id` | Yes | Exact clinical foreign keys. |
| `icustay_id` | Yes | Index ICU ID; blank is allowed for an unassigned/ward episode, which cannot itself become an ICU-linked endpoint. |
| `start_time`, `end_time` | Yes | Invasive-support bounds; unknown/censored bounds may be blank. |
| `ventilation_type` | Yes | `invasive`, `noninvasive`, or `unknown`. Unknown types cannot establish invasive endpoints. |
| `end_reason` | No | `extubated`, `death`, `transfer`, `tracheostomy`, `ongoing`, or `unknown`. Only explicit `extubated` can establish the recovery proxy. |
| `onset_context` | No | `emergent`, `planned`, or `unknown`. Do not infer this from SpO₂ or an admission's elective/emergency category alone. |
| `provenance` | No | Extraction version, evidence/adjudication provenance, or query hash; keep restricted supporting detail local. |

Use a single, reconciled episode table, including reintubations in other ICUs
or elsewhere in the same hospitalization. A censored or unresolved end cannot
establish an extubation. Unknown support type/timing that could overlap a
baseline or recovery follow-up makes support absence uncertain. Missing rows
cannot establish absence unless complete surveillance is explicitly supplied.

### Pinned reference ventilation derivation

The upstream MIT-LCP repository was resolved through the GitHub plugin to
commit **`e3e0310d9ad49dfba7947f630a55e4c7fdfa68f2`**. The following files were
read at that immutable revision:

| PostgreSQL reference file | Git blob SHA |
|---|---|
| [Ventilation classification](https://github.com/MIT-LCP/mimic-code/blob/e3e0310d9ad49dfba7947f630a55e4c7fdfa68f2/mimic-iii/concepts_postgres/durations/ventilation_classification.sql) | `c726a10560c84d7d4e7cfc20c376a0dd10e3ec4f` |
| [Ventilation durations](https://github.com/MIT-LCP/mimic-code/blob/e3e0310d9ad49dfba7947f630a55e4c7fdfa68f2/mimic-iii/concepts_postgres/durations/ventilation_durations.sql) | `2c00b5e6d0acc6de63ffd9b644d02bb0018925b6` |
| [Source table definitions](https://github.com/MIT-LCP/mimic-code/blob/e3e0310d9ad49dfba7947f630a55e4c7fdfa68f2/mimic-iii/buildmimic/postgres/postgres_create_tables.sql) | `c60bbaf008902487ce8a31d3480d8e9bd709ed69` |

These are reference implementations, **not an already executed or adjudicated
episode export**. The classification combines charted ventilator evidence with
extubation flags; the duration routine groups observations using an eight-hour
gap rule and other termination evidence. Its `starttime` and `endtime` describe
derived observed episodes, not guaranteed actual intubation and extubation
times. In particular, an episode's last observation is not automatically an
explicit extubation.

Before adopting the reference, review CareVue/MetaVision item handling,
noninvasive ventilation and tracheostomy classification, duplicate/overlapping
events, cancelled procedures, and start/end timing uncertainty. Preserve explicit
extubation evidence separately, reconcile episodes across ICU/ward transitions,
and establish observation completeness. Document the pinned query, any local
changes, and adjudication in `provenance`. Leave `onset_context=unknown` unless
independent clinical evidence distinguishes planned from emergent initiation.
Do not manufacture complete surveillance or an extubation reason from the
upstream duration table. No copies of the upstream code are executed by the
linker.

## Interval linkage and time axes

Each waveform QC window must have the same subject ID as exactly one stay and
fit fully within both its hospital and ICU intervals. Subject identity alone
is insufficient. Ambiguous overlapping stays remain unknown. A window that
straddles a known ICU boundary is unsuitable for this complete-window design;
it is not split, credited twice, or assigned to whichever stay overlaps more.

Hospital day 1 is `[admittime, admittime + 24h)`; ICU day 1 is
`[intime, intime + 24h)`. These are elapsed 24-hour days, not calendar midnights.
The output records both axes. A QC window must fit wholly inside a particular
day to contribute to that day's eligibility. A six-hour passing window crossing
a day boundary cannot certify both subwindows without new sample-level QC.

The initial longitudinal criterion is at least one eligible complete window
on each of at least two hospital-admission days, separately for each cadence.
The log also reports days with at least two windows. Repeated/overlapping
recordings do not count as independent data: the program uses a maximum-count
set of nonoverlapping windows and reports unique time coverage. It does not
pool patients across MIMIC-III and MIMIC-IV or mix source sampling cadences.

## Event designs and three-state decisions

By default, an event baseline spans **24 hours to 1 hour before the event**.
The last hour is excluded to reduce peri-event contamination. A data-ready
baseline contains at least **two fully contained, disjoint, QC-eligible
windows of one cadence tier**. `--min-event-windows`, `--pre-hours`, and
`--event-gap-hours` explicitly change these parameters. Complete 23-hour
coverage is reported separately and is not required: a 6-hour window grid
cannot exactly tile a 23-hour interval. This availability rule is a feasibility
screen, not evidence that two windows are statistically sufficient for a
specific clinical hypothesis.

Only windows from the endpoint's uniquely linked ICU stay are counted. Partial
intersections are counted as needing possible event-aligned re-QC but are not
prorated into an eligible window. Day and event definitions therefore remain
auditable when a longer record could support additional windows after recutting.

### Invasive ventilation onset

The pre-onset baseline needs complete clinical respiratory-support surveillance
and no observed invasive support throughout the entire 24 hours before onset,
including the one-hour interval excluded from the SpO₂ calculation. Ongoing or
preceding invasive ventilation in that interval excludes the new-onset baseline. Unknown support timing leaves
the endpoint unknown. This distinction prevents prevalent ventilation from
being labeled a new deterioration event.

`analysis_eligibility` describes a data-ready invasive ventilation onset.
`decompensation_proxy_eligibility` additionally requires a documented `emergent`
onset. A `planned` onset is excluded from that proxy; an `unknown` context stays
unknown. Even a documented emergent onset remains a **proxy**, not proof of
physiological decompensation or its cause. The helper cannot distinguish all
indications for intubation without further adjudication.

### Sustained extubation respiratory recovery proxy

A candidate must have explicit extubation and all of the following:

- Complete respiratory-support surveillance for `[extubation, extubation + 48h)`.
- No invasive reintubation or overlapping invasive-support episode in that interval, including another ICU in the same admission.
- Observed in-hospital follow-up through at least 48 hours, with evidence the person is alive at the 48-hour horizon.
- Known discharge disposition without hospice/comfort disposition, retained as a conservative disposition-based filter.

This is a deliberately conservative **respiratory recovery proxy**, not general
clinical recovery. A patient discharged alive before 48 hours is censored;
discharge does not establish 48 hours free of reintubation. Unknown disposition
or survival is not a pass. A death at or before the 48-hour horizon excludes the
response; a documented death after that horizon does **not** retroactively erase
it. A hospital death flag without a death timestamp leaves 48-hour survival
unknown. A documented alive hospital discharge at or after the horizon supports
survival through it. The hospice/comfort filter uses the eventual discharge
disposition and is consequently a conservative selection rule that should be
examined separately in sensitivity analyses; it is not a time-resolved measure
of comfort-focused care at extubation. A reintubation exactly at 48 hours lies outside the
half-open follow-up interval; it should be retained for sensitivity analysis.
Tracheostomy, withdrawal of support, transfer, death, and simply disappearing
ventilator observations do not establish successful extubation.

The pre-extubation SpO₂ baseline uses the same `[-24h, -1h]` window scheme;
ventilation there is expected and is not excluded. The optional paired data
assessment uses **24–48 hours after extubation**, again requiring at least two
complete QC windows of the same cadence. Failure of this optional paired
assessment does not change the clinical 48-hour recovery assessment.

Every decision uses `eligible`, `ineligible`, or `unknown`. A known exclusion
wins when several conditions combine; otherwise missing evidence stays unknown.
Ineligible sample readiness refers to the **provided windows and the specified
analysis**, not proof that no usable source data exists anywhere for the person.

## Outputs

| File | Contents |
|---|---|
| `linked_windows.csv` | Every supplied QC window, interval linkage status, adult status, and distinct hospital/ICU day assignments. |
| `episode_events.csv` | Onset and recovery assessments for each supplied invasive episode and cadence; exact baseline bounds, disjoint window counts, unique covered seconds, full-interval coverage, reason codes, and optional pre/post pairing. |
| `admission_log.csv` | Each input ICU stay and cadence, qualifying days, longitudinal eligibility, and endpoint-readiness summaries. Any unlinked windows retain subject/tier placeholders with unknown clinical assessments, including when a partial stays extract is supplied. |
| `manifest.json` | Input/output SHA-256 hashes, code hash, explicit criteria, counts, and scope limitations. |

The filename `admission_log.csv` contains **ICU-stay-by-cadence rows**, with
hospital admission identifiers retained. Multiple ICU stays from one admission
are not independent people, and this file is not an analysis-ready set of
independent observations. Cluster or otherwise account for repeated stays and
episodes in any later inferential analysis.

## Verification

```sh
python -m unittest discover -s tests -p 'test_mimic3_spo2_clinical_link.py' -v
```

The synthetic tests check interval ambiguity, mismatched time axes, half-open
boundaries, missing inputs, mixed cadences, overlapping duplicate records,
planned/unknown onset contexts, prior ventilation, incomplete surveillance,
adult eligibility, sustained recovery, censoring, hospice/death, reintubation
across ICU stays, gzip inputs, and the external-output guard. They verify the
implemented rules, not clinical validity on real MIMIC patients.

## Primary source documentation

- [MIMIC-III clinical database](https://physionet.org/content/mimiciii/1.4/): clinical scope, access, deidentification, and database attribution.
- [MIMIC-III Waveform Database Matched Subset](https://physionet.org/content/mimic3wdb-matched/1.0/): waveform/numerics scope and subject/time matching.
- [Official ADMISSIONS schema](https://mimic.mit.edu/docs/iii/tables/admissions.html), [ICUSTAYS schema](https://mimic.mit.edu/docs/iii/tables/icustays.html), and [PATIENTS schema](https://mimic.mit.edu/docs/iii/tables/patients.html): exact source fields and deidentification details.
- The immutable MIT-LCP classification, duration, and table-definition references above establish the reviewed implementation revision; a schema alone does not imply validated extraction.

The numerical screening thresholds and conservative endpoint definitions above
are this project's explicitly stated design choices; the sources do not validate
them as universal sample-entropy or outcome thresholds.
