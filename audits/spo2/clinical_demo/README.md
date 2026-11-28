# MIMIC-IV clinical demo: complete charted SpO2 census

This directory audits **all 100 subjects, 275 hospital admissions, and 140 ICU
stays** in the official [MIMIC-IV Clinical Database Demo
2.2](https://physionet.org/content/mimic-iv-demo/2.2/). It is **not a census of the
credentialed full MIMIC-IV database**. Every source subject/admission/stay has a
row, including admissions without ICU data. All six input tables passed their
official SHA-256 checksums; the source manifest preserves the exact bytes,
hashes, item definitions, policy, script hash, and repository base commit.

## Measured result

The script scanned 668,862 chart-event rows. It selected 13,540 SpO2 rows using
item **220277**, confirmed against `d_items`. Of these, 13,496 fall inside their
assigned ICU stay; 44 observations outside the half-open ICU interval were
excluded. No invalid values, duplicate values at the same timestamp, or
conflicting same-time values were found in this run.

The median of the 140 stays' median sampling intervals was **60 minutes**. The
longest consecutive occupied minute-bin run was **23 minutes**. Consequently,
**zero** subjects meet this audit's dense daily or six-hour pre-event SpO2
screen. This is a measured absence of suitable high-frequency charted data in
the demo, not evidence that the full waveform database lacks suitable records.

There are 55 subjects with at least two consecutive sufficiently observed
**ICU-relative days** at the separate hourly descriptive threshold, and 56 with
at least two such **hospital-admission-relative days**. The latter denominator
retains ward intervals as unobserved. Neither result establishes daily sample
entropy suitability.

The source documents 65 invasive-ventilation intervals, 49 planned extubations,
and one unplanned extubation. Only **eight** ventilation onsets have six prior
hours wholly inside the ICU with no documented invasive ventilation in that
lookback. These onsets still need clinical adjudication to separate respiratory
decompensation from procedural, postoperative, airway-protection, and other
indications. Twenty planned extubations meet the provisional 48-hour
observation rule below; they are **not confirmed significant recovery events**.

## Files

| File | Unit and purpose |
| --- | --- |
| `subjects.csv` | One row per source subject; all qualifying flags, including negatives and unknown event adjudication |
| `admissions.csv` | One row per hospital admission, exact shifted admission/discharge/death times, ICU linkage and hospital-day availability |
| `stays.csv` | One row per ICU stay, exact hospital and ICU time bounds, native cadence, counts, exclusions and day-level flags |
| `days.csv` | 588 ICU-relative and 2,014 hospital-relative day windows, including partial days and missing-data days |
| `events.csv` | 115 documented ventilation/extubation anchors with four pre-event windows, cutoff-specific chart availability and recovery follow-up flags |
| `ventilation_intervals.csv` | 65 merged documented invasive-ventilation intervals and original order identifiers |
| `summary.json` | Measured counts and output hashes |
| `manifest.json` | Input provenance, exact dictionary entries, policy and code hash |

Boolean CSV values are `True` and `False`. Empty numeric fields mean that the
statistic cannot be computed. Explicit `unknown_requires_adjudication` fields
must not be converted to negative event labels. IDs retain their original
source identity; no cross-release numeric-ID matching is valid.

## Availability rules

All windows are half-open `[start, end)`. Admission-relative day 1 starts at
`admittime`; ICU-relative day 1 starts at `intime`. Each day is an elapsed
24-hour interval, not a midnight calendar day. A partial last day remains in the
log but cannot qualify as a full day. Hospital days use only observations
recorded during verified ICU stays; no ward or transfer gaps are filled.

Valid readings are finite percentages with `0 < SpO2 <= 100`. Values below 50
are flagged and retained. Same-time identical measurements collapse to one;
conflicting same-time measurements exclude that timestamp from the primary
audit. The earliest known storage time among identical duplicates is retained.
The script never interpolates, forward fills, synthesizes samples, or joins
disconnected observations into a contiguous entropy sequence.

The **dense daily signal screen** requires a full 24 hours, at least 1,152 of
1,440 occupied minute bins, a longest missing run no greater than 30 minutes,
and at least 200 consecutive occupied minute bins. A stricter flag additionally
requires 1,000 consecutive occupied minutes. The **six-hour signal screen**
requires at least 288 of 360 occupied minutes, no missing run longer than 10
minutes, and at least 200 consecutive occupied minutes. These are explicit
engineering screens. Passing them would not establish stable or clinically
interpretable SampEn; subsequent analysis must assess usable within-run
templates, template matches, uncertainty, tolerance and embedding settings,
quantization, and ceiling effects.

The **sparse hourly descriptive screen** requires a full 24 hours with at least
18 occupied hour bins and no run of more than four unobserved hour bins. An
across-day candidate needs two consecutive qualifying days. It exists to
retain useful slower trajectories while clearly marking them unsuitable for
the intended high-frequency daily SampEn analysis.

## Ventilation and recovery anchors

Invasive-ventilation intervals come from `procedureevents` item **225792**.
Overlapping or exactly touching intervals merge; arbitrary undocumented gaps
do not. The event log includes all intervals and flags onsets within the first
ICU hour as initial/early ventilation with uncertain prevalence. A six-hour
incident-onset candidate must be inside the ICU, have its entire six-hour
lookback in that ICU stay, and have no documented invasive interval overlapping
that lookback. This is a documentation-based screening rule, not a validated
decompensation phenotype.

Recovery candidates require explicit planned extubation item **227194**.
Unplanned extubations (**225468**, **225477**) remain separate. The provisional
48-hour proxy additionally requires a documented ventilation end within one
hour of extubation; continuous follow-up in the **same ICU** for the full 48
hours; survival through that period; at least 36 occupied follow-up SpO2 hour
bins; and no documented repeat invasive ventilation, intubation, or
tracheostomy. Coincident extubation/intubation is conflicting evidence and
cannot qualify. An invasive interval continuing more than an hour beyond
extubation also prevents qualification. ICU discharge before 48 hours is
censored even if the patient remains in the hospital or is later readmitted.
Absent documentation never proves absence of respiratory support or recovery.

Four pre-event windows are retained: `[-6,0)`, `[-7,-1)`, `[-12,-6)`, and
`[-24,-12)` hours. The first is the primary retrospective lookback; the second
provides a one-hour buffer against timing ambiguity. Both chart-time-only
quality and **as-available-at-window-end** quality are reported. For the latter,
the script first selects raw measurements with a known `storetime` no later
than that window's end and only then resolves duplicates. Future corrections
therefore cannot change a past availability decision. Counts of measurements
stored after each prediction cutoff or with unknown storage times remain
explicit. A predictive study should use the as-available fields and resolve
remaining event-timestamp uncertainty before modeling.

## Reproduce

From the repository root, with Python 3.10 or later and its standard library:

```sh
python3 scripts/census_clinical_spo2.py \
  --download-demo \
  --data-root local-data/mimic-iv-demo-2.2 \
  --dataset-label mimic-iv-demo-2.2 \
  --out audits/spo2/clinical_demo \
  --base-commit fa04f4c23ace7b7838edb261a8296a61687102ef
```

For an already authorized full CSV release, omit `--download-demo`, point
`--data-root` at its root, set an accurate dataset label, and use an output path
under ignored `local-data/`. There is no subject/row limit. `chartevents` is
streamed into a local SQLite staging table; the full table is never loaded into
memory. Other source and output tables do consume memory proportional to the
input census. Supplying a dataset label does not prove release completeness;
that must be verified against the authorized release inventory. The script
does not acquire full-release credentials or publish data.

## Attribution and license

Johnson A, Bulgarelli L, Pollard T, Horng S, Celi LA, Mark R. *MIMIC-IV Clinical
Database Demo*, version 2.2. PhysioNet (2023).
[DOI: 10.13026/dp1f-ex47](https://doi.org/10.13026/dp1f-ex47).
These demo-derived tables retain the source **Open Data Commons Open Database
License 1.0**; the complete original license is included as `LICENSE.txt`.
Full credentialed-release derivatives do not inherit the demo's public-sharing
permission.
