# Public MIMIC-IV waveform SpO₂ eligibility census

This folder inventories **every record in the public MIMIC-IV Waveform Database
v0.1.0**, including records with absent numerics. It does **not** inventory the
credentialed full MIMIC-IV clinical database. `summary.json` is the machine-readable
run receipt and contains the measured counts. `record_log.csv` has one row per
master record header; `patient_log.csv` has one row per indexed subject.

The largest output is published as `six_hour_windows.csv.gz`, a lossless,
deterministic gzip of the generated `six_hour_windows.csv`. Run
`python3 scripts/package_spo2_audit.py` from the repository root after the
census to recreate that package. `compressed_export.json` links the published
file hash to the unchanged CSV hash in `source_manifest.json`.

The complete official file manifest contains 200 master record headers, but only
194 numerics CSV files. The six records without a numeric file remain visible as
`numeric_file_absent`. The 198-subject official `RECORDS` index is reconciled to
the master headers. Every downloaded header and numeric file must match its
official SHA-256 checksum before it is analyzed. Large high-rate waveform signal
files are unnecessary for this numeric SpO₂ audit and are not downloaded.

## Reproduce

From the repository root, with Python ≥3.10, NumPy and pandas installed:

```sh
python3 scripts/census_waveform_spo2.py
```

The default cache is `local-data/waveform`; outputs are this folder. A rerun
reuses files only after checksum verification. Downloads use at most four
concurrent requests and a shared minimum 0.65-second interval between request
starts. A source authentication or rate-limit response stops further requests.
Transient failures receive bounded retries and remain explicit failed audit rows
if unresolved. `audit_complete` cannot be true when any record fails.

If the source repeatedly times out on a few large GET requests, the optional
recovery mode downloads only the missing files in sequential 1 MiB ranges:

```sh
python3 scripts/census_waveform_spo2.py --range-downloads --workers 1 --delay 1.5
```

This mode requires HTTP 206 with the exact requested `Content-Range` and body
length, resumes private partial cache files, and verifies the complete official
SHA-256 before promoting a recovered file. It never appends a full HTTP 200
response to a partial file. Authentication and rate-limit responses stop it.

## What the logs mean

| File | Grain and purpose |
| --- | --- |
| `record_log.csv` | All 200 records, native cadence and signal quality, every candidate tier, exclusions and source hashes. |
| `patient_log.csv` | All 198 subjects, record/admission IDs and any-record candidate flags; no records are concatenated. |
| `day_log.csv` | Fixed 24-hour windows from each **recording** start, including a final partial day. These are not admission days. |
| `six_hour_windows.csv` | Complete six-hour windows starting every hour within each recording. These are signal windows, not verified pre-event windows. |
| `header_index.csv` | Exact source subject/admission IDs and shifted recording start/end clocks, useful for clinical linkage. |
| `source_manifest.json` | Official selected-file hashes, verification status, output hashes, runtime versions and script hash. |
| `summary.json` | Measured denominators, yield for each tier, policies and completeness status. |

The header `counter_freq`, rather than waveform frame frequency, converts numeric
counter ticks into seconds. Shifted source datetimes are preserved for exact
MIMIC linkage. Source `hadm_id` is known; hospital/ICU admission times, ventilation
events, survival and recovery are not supplied by the waveform release. Those
eligibility fields explicitly remain unknown until clinical tables are linked.
Admission linkage requires subject ID, hospital admission ID and compatible time
intervals; matching a subject's other admission is insufficient.

## Separate screening tiers

These are transparent engineering screening floors, **not validated precision
thresholds for sample entropy**. Different sampling timescales must remain separate
in downstream analyses. A candidate means sufficient observed input under the
declared rule; it does not mean a validated entropy value or outcome association.

### Primary regular 2-second segment tier

Compute the median of actual observed SpO₂ values in each full two-second bin,
with the grid anchored to recording start. A 20-minute candidate contains 600
consecutive occupied bins; a 30-minute candidate contains 900. No missing bin is
interpolated, filled, omitted from a sequence, or bridged. A bin containing an
explicit invalid SpO₂ value or conflicting duplicate timestamp is missing.

The selected segment is the earliest qualifying consecutive run's exact
20/30-minute prefix. Its start is inclusive and its end is exclusive. The log
retains timestamps, bin count, SD, number of distinct values, fraction exactly
100%, and a constant-signal flag. A five-second version (240/360 observed bins)
is a separate sensitivity tier, not interchangeable with two-second entropy.

The regular grid is necessary because measured raw timestamps can show sizable
short/long interval jitter around a roughly one-second median. A two-second
median changes the physiological timescale and must be declared in an analysis.
No assertion of an originally uniform 1 Hz stream is made.

### Strict near-1-Hz native tier

Use unique original observed timestamps, with every neighboring interval between
0.5 and 1.5 seconds and selected-sequence median interval between 0.9 and 1.1
seconds. A 20/30-minute candidate also requires at least 1,200/1,800 original
samples **and** at least 1,199/1,799 seconds between first and last observation.
Invalid or conflicting timestamps break sequences. Every potential start inside
an adjacency run is considered until the earliest qualifying sequence is found.
The endpoints here are first and last observed sample timestamps, both inclusive.
These jitter bounds are an engineering tolerance, not an exact replication of
a perfectly uniform 1 Hz experiment. Periodic native timestamp jitter can make
this strict tier fail even when the regular two-second tier succeeds.

### Dense one-minute day tier

Use observed one-minute medians without interpolation. A full 24-hour recording
day must have ≥1,152 occupied minutes (80%), no missing run longer than 30 minutes,
and at least 200 consecutive observed minutes. Sensitivity columns require at
least 500 or 1,000 consecutive observed minutes. Six-hour windows use ≥288/360
occupied minutes, a maximum missing run of 10 minutes, and at least 200 consecutive
observed minutes.

`multi_day_signal_candidate` means two consecutive qualifying **dense** recording
days in a single record. `regular_2s_20min_multi_day_candidate` instead means a
20-minute two-second segment on each of at least two consecutive recording days.
The snippet rule permits a final partial recording day if a complete qualifying
snippet exists in it. It does not imply complete observation of either day.
These rules measure different opportunities and should not be pooled.

## Cleaning, unknowns and interpretation

SpO₂ must be finite and greater than zero and at most 100%. Values below 50%
remain in the data with a QC flag; severe hypoxemia is not clipped away. Blank
numeric cells are missing. Identical native timestamps collapse to one value;
conflicting timestamps are counted and break the native and two-/five-second
tiers. The separate one-minute coverage tier uses median duplicates and retains
the conflict count for review. Out-of-record values and invalid timestamps are
counted explicitly. All analysis windows are bounded by the master record's
header interval.

Constant signals and saturation at 100% remain visible with flags. They are not
silently removed to increase entropy. Sample entropy with an SD-relative tolerance
requires an explicit policy for zero variance, quantization and too few template
matches. This census does not calculate sample entropy or claim that the number
of samples alone guarantees estimator reliability. Do not remove missing points
and concatenate remaining observations before an entropy calculation.

`pre_ventilation_eligibility` and `recovery_eligibility` are unknown throughout this
unlinked source census. A six-hour signal window can be aligned to an event only
after validating that the event belongs to the same admission and that the entire
analysis window precedes it. Missing clinical data are never coded as absence of
ventilation, survival or recovery. No adult eligibility is inferred from the
existence of a waveform record.

## Attribution and license

Source: Moody B, Hao S, Gow B, Pollard T, Zong W, Mark R.
**MIMIC-IV Waveform Database (version 0.1.0)**. PhysioNet (2022).
DOI: [10.13026/a2mw-f949](https://doi.org/10.13026/a2mw-f949).
[Official data description and clock conversion](https://physionet.org/content/mimic4wdb/0.1.0/).

This derived availability database is distributed under the source's
[Open Data Commons Open Database License v1.0](LICENSE.txt). The full license is
included; retain attribution and the source/provenance information when reusing
or modifying this database. The public waveform release has a different access
scope from the credentialed full MIMIC-IV clinical release.
