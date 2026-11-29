# MIMIC-III SpO₂ sample-entropy eligibility log

This audit identifies **measured signal candidates** for future entropy analyses
and records what is still needed to establish admission-day, ventilation, and
recovery eligibility. Start with [the measured status report](STATUS.md),
[patient_log.csv](patient_log.csv), and
[multiday_signal_candidates.csv](multiday_signal_candidates.csv).

**Read the completeness flags before using any count as a cohort denominator.**
Every public index entry is listed, but an entry's existence is not evidence that
its samples or clinical outcomes have been assessed. The exact, current counts
are generated in [summary.json](summary.json), not hand-entered in this guide.

## Scope and source

The source is the **open MIMIC-III Waveform Database Matched Subset, version 1.0**,
specifically `RECORDS` and `RECORDS-numerics`. The live index contains 22,247
numerics records belonging to 10,269 subjects. The all-monitor index contains
10,282 subjects; 13 have no indexed numerics record. All are retained in the log.
This is distinct from the full, credentialed MIMIC-III Clinical Database.

The source's matched subject IDs and shifted timestamps enable linkage to the
clinical release, but a recording start is not an admission time. Several
recordings may belong to one person, including different hospitalizations.
See the [official source description](https://physionet.org/content/mimic3wdb-matched/1.0/)
and [clinical database documentation](https://physionet.org/content/mimiciii/1.4/).

The repository base for this addition is
`fa04f4c23ace7b7838edb261a8296a61687102ef`. No full clinical database was connected
in the initial audit. Adult eligibility, admission identifiers, ventilation,
survival, and recovery therefore remain unknown in the public log.

## What counts as sufficient signal data

Two native-cadence tiers remain separate:

| Tier | Required uninterrupted window | Interpretation |
|---|---|---|
| `1hz_30min` | 1,800 actual observations at 1 Hz | High-resolution SpO₂ signal screen |
| `1min_6h` | 360 actual observations at one sample/minute | Exploratory slower-timescale screen |

The 30-minute/1-Hz design has a published precedent in
[Gheorghita et al. (2022)](https://doi.org/10.14814/phy2.15546), who studied sepsis
survival with simultaneous respiratory-rate data. This audit is univariate SpO₂
and does not reproduce that cohort or validate a decompensation predictor.
The six-hour minute tier and the daily-coverage rules below are **explicit
engineering choices**, not established clinical or statistical sufficiency cutoffs.

Data quality is evaluated using the native numeric signal, with all of the following:

- Decode WFDB digital values with the actual gain and baseline. The format-16
  missing code `-32768` is removed before calibration.
- Verify the exact binary byte length, every interleaved channel's WFDB checksum,
  and every channel's initial digital value. Store source/header SHA-256 hashes.
- Accept physical SpO₂ in `(0, 100]` percent, allowing only `1e-6` rounding tolerance
  above 100. Very low but positive values remain available and are flagged for
  review; they are not discarded solely because they might reflect deterioration.
- Preserve real gaps. No interpolation, forward fill, upsampling, or removal of
  missing intervals followed by time concatenation is used.
- Require variation within each candidate entropy window. Constant windows remain
  in the window log with continuity passing and relative-SD entropy flagged as
  undefined. Long plateaus, fraction at 100%, repeated adjacent values, and low
  values are reported for review rather than automatically diagnosed as artifacts.
- Pack complete, nonoverlapping windows from the beginning of each uninterrupted
  valid run. Windows may cross artificial recording-day boundaries and remain
  available for subsequent event linkage.

This is a sampling/continuity screen. Sample entropy, template-match counts,
confidence intervals, and sensitivity to embedding dimension and tolerance have
**not** been computed. A nonconstant window does not guarantee a finite or reliable
sample-entropy estimate. The future analysis should retain sampling/device
features, mean SpO₂, oxygen therapy, ventilation context, and missingness.

The `constant_window_relative_sd_undefined` flag is a conservative convention for
this audit's varying-window screen. Constant traces can have well-defined zero
entropy under other matching/tolerance conventions. They are retained in the
window and continuity logs so that a future fixed-tolerance analysis can include
them; their exclusion here must not silently become an exclusion from every
future entropy analysis.

### Day-to-day candidates

A **recording day** is an elapsed 24-hour interval from that record's start.
It is not a calendar day, hospital-admission day, or ICU-admission day.

A minimum qualifying recording day contains at least one complete, variable
window wholly within the day. A multiday candidate has at least two such days
**within one individual record**. Separate recordings are never combined to
manufacture admission continuity. This rule is conservative around record/day
boundaries; recutting the native signal after clinical linkage can recover
additional valid windows.

The stricter daily profile also requires at least 18 hours of valid native data,
at least three valid hours in every six-hour part of the day, at least four
variable 1-Hz windows or two variable minute-tier windows, and window starts in
at least two different six-hour parts. The denominator is a full 24-hour day even
for a final partial recording day. Both permissive and stricter counts are logged.

## How to read unknowns and exclusions

| State | Meaning |
|---|---|
| `eligible` in signal fields | The explicitly specified signal rule has positive, current, verified evidence |
| `ineligible` in signal fields | The inspected record or supplied windows fail that explicit rule |
| `unknown` | Missing, stale, failed, ambiguous, or not-yet-inspected evidence |
| `no_numeric_record` | Present in the all-monitor index but absent from the numerics index |
| `unknown_clinical_linkage_required` | The admission or clinical endpoint has not been ascertained |

A failed request does not mean absent SpO₂. An absent ventilation export does not
mean no ventilation. A negative record-level rule does not prove that no usable
window could be obtained by recutting or linking other source records.

`patient_log.csv` reports separate 1-Hz/minute results, best individual records,
unresolved-record counts, and potential temporal overlaps. Processing totals sum
over records; overlapping records and shared binary files are not independent
patient-time. The clinical helper selects disjoint windows before counting
event or admission-day coverage.

## Completing the admission and event log

[The clinical linkage contract](../../docs/clinical-linkage-schema.md) specifies
the required authorized stay/admission and ventilation-episode exports. A
[PostgreSQL stay export](../../scripts/sql/mimic3_spo2_stays.sql) is provided;
it never fabricates respiratory-support ascertainment. The ventilation
reference implementation is pinned to an immutable MIT-LCP source revision.

The clinical helper distinguishes hospital and ICU elapsed days, incident
invasive ventilation, planned versus emergent/unknown onset, and a defined
respiratory recovery proxy: documented extubation followed by 48 hours alive
without reintubation and with adequate follow-up. It does not infer improvement
from SpO₂, entropy, discharge alone, or the disappearance of ventilator charting.
The initial event-data design needs two disjoint windows of one cadence tier
within 24 to 1 hours before the event; the final hour is excluded. Optional
post-extubation coverage is evaluated separately.

Full clinical patient-level derivatives belong in an authorized restricted
destination. This public repository contains only open-monitor-derived rows,
code, methods, and audit summaries. The clinical helper requires its outputs
outside the checkout to prevent accidental publication.

## Reproduce or resume

Use Python 3.11 or later and install
[the acquisition dependencies](../../requirements-spo2.txt). The clinical helper
and report renderer use only the Python standard library; signal QC requires NumPy.

```sh
python -m pip install -r requirements-spo2.txt
python -m unittest discover -s tests -p 'test_mimic3_spo2_*.py'

# A separate cache keeps intermediate source data outside the Git checkout.
python scripts/mimic3_spo2_inventory.py --help
python scripts/mimic3_spo2_qc.py --help
python scripts/run_mimic3_spo2_census.py --help

# Export a frozen snapshot from completed checkpoints; no source requests.
python scripts/mimic3_spo2_export_log.py --cache /path/to/cache \
  --out research/mimic3-spo2-eligibility
python scripts/mimic3_spo2_report.py --out research/mimic3-spo2-eligibility

# Only after the appropriate clinical exports are available:
python scripts/mimic3_spo2_clinical_link.py \
  --windows research/mimic3-spo2-eligibility/windows.csv.gz \
  --stays /secure/mimic3_stays.csv.gz \
  --episodes /secure/mimic3_ventilation_episodes.csv.gz \
  --out /secure/spo2_linkage_run_001
```

Acquisition is resumable and records failures explicitly. Only numeric files
containing the selected SpO₂ channel are read; full waveforms are not mirrored.
Verified SpO₂ digital arrays and proof metadata are compressed in the local cache
so revised QC rules can be applied without reacquiring full interleaved binaries.
Binary files in flight are deleted after verification and extraction. Shared
cooldown state stops source traffic on access/rate responses; retries must honor
the source's `Retry-After` instructions. A batch deadline produces a clearly
incomplete checkpoint, not a false completion receipt.

The GitHub workflow supplies a durable batch environment and publishes scoped
public logs. Its run state and the generated completeness flags are authoritative;
the presence of workflow code does not itself mean the full audit succeeded.

## Attribution and license

This derived public database is made available under the
[Open Data Commons Open Database License 1.0](https://opendatacommons.org/licenses/odbl/1-0/).
It is derived from:

Moody, B., Moody, G., Villarroel, M., Clifford, G. D., and Silva, I. (2020).
*MIMIC-III Waveform Database Matched Subset (version 1.0).* PhysioNet.
[DOI: 10.13026/c2294b](https://doi.org/10.13026/c2294b).

Also cite Johnson et al. (2016), *MIMIC-III, a freely accessible critical care
database*, [DOI: 10.1038/sdata.2016.35](https://doi.org/10.1038/sdata.2016.35),
and PhysioNet using the citation on the current source page. This independent
audit is not endorsed by the dataset authors. Existing repository code licensing
is not replaced by the derived-database notice.
