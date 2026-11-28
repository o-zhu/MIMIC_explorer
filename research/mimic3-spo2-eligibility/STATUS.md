# MIMIC-III SpO₂ eligibility audit — measured status

**The public signal assessment is incomplete. The requested admission-day,
ventilation, and recovery cohort is not yet clinically ascertained.**

The log enumerates every entry in the public matched-monitor indexes. Uninspected
entries, failed requests, and absent clinical information remain explicitly
unknown. This is not a census of all MIMIC-III clinical patients or admissions.

## Audit coverage

| Measure | Observed count |
|---|---:|
| Public matched-monitor subjects enumerated | 10,282 |
| Subjects with at least one indexed numerics record | 10,269 |
| Subjects without an indexed numerics record | 13 |
| Indexed numerics records enumerated | 22,247 |
| Headers available in this snapshot | 22,247 |
| Records decoded and verified against current headers | 7,284 |
| Native SpO₂ sample positions inspected, summed over records | 436,441,434 |
| Valid native SpO₂ observations, summed over records | 373,812,336 |
| Patients with at least one qualifying signal window | 3,542 |
| Patients with qualifying windows on ≥2 recording days within one record | 2,205 |
| Patients with ≥2 stricter daily profiles within one record | 1,344 |

The last three rows are **signal candidates**, not clinically verified study
participants. Counts are lower bounds while applicable records remain unassessed.
Sample positions and observation counts are processing totals; overlapping records
have not been merged into unique patient-time.

## Separate sampling tiers

| Native sampling / window | Decoded records | Patients with a qualifying window | Patients with ≥2 qualifying recording days | Patients with ≥2 strict daily profiles |
|---|---:|---:|---:|---:|
| 1 Hz / 30 minutes | 2,458 | 1,392 | 939 | 533 |
| 1/min / 6 hours | 4,826 | 2,377 | 1,383 | 859 |

Patients can appear in both tiers; those columns must not be added as independent
patients. A minute-resolution signal is never upsampled to establish 1 Hz eligibility.

## Clinical readiness

| Requested analysis | Current state |
|---|---|
| Entropy across hospital-admission days | Unknown: admission and ICU interval linkage required |
| Entropy before incident invasive ventilation | Unknown: respiratory-support chronology and event adjudication required |
| Entropy before sustained respiratory recovery | Unknown: confirmed extubation, survival, and follow-up required |
| Adult-only cohort | Unknown: clinical age required |
| Finite, stable sample-entropy estimator | Not computed; template matches and parameter sensitivity remain to be assessed |

No ventilation, recovery, survival, diagnosis, or adult status has been inferred
from a public SpO₂ trace or monitor location. [Clinical linkage contract](../../docs/clinical-linkage-schema.md)
defines the authorized clinical inputs and the explicit event rules.

## Files to inspect

- [Patient log](patient_log.csv): every indexed subject, separate cadence flags, best source record, unresolved-record counts, and clinical unknowns.
- [Multiday signal candidates](multiday_signal_candidates.csv): the most directly relevant starting list for future longitudinal work.
- [All signal candidates](signal_candidates.csv): patients with at least one passing window.
- [Detailed record audit](record_qc_log.csv.gz): every indexed numerics record, including exclusions and failures.
- [Recording-day coverage](recording_day_qc.csv.gz) and [timestamped windows](windows.csv.gz): the evidence supporting the candidate lists.
- [Machine-readable summary](summary.json), [export manifest](export_manifest.json), and [checksums](SHA256SUMS.txt).

Gzip files contain ordinary CSV. Download and decompress them with `gzip -dk FILE.csv.gz`
or read them directly with Python `gzip`, pandas, or R.

## Reproducibility and limits

- Source: [MIMIC-III Waveform Database Matched Subset 1.0](https://physionet.org/content/mimic3wdb-matched/1.0/).
- Source repository base: `fa04f4c23ace7b7838edb261a8296a61687102ef`.
- QC rules: `2026-11-27.2`. [Methods and execution](README.md) describe the thresholds and recording-day clock.
- All generated data in this directory derive only from the open monitor resource and are released under ODbL 1.0 with source attribution.
- A complete public signal census still cannot establish admission or event eligibility without authorized clinical tables.
