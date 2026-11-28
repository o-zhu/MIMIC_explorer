# Full clinical cohort: resumable census checkpoints

This directory tracks the expansion from the completed public-source audit to
an authorized **MIMIC-IV clinical v3.1** census. The public demo is never counted
as progress on the full clinical cohort.

## Current access checkpoint

`access_checkpoint.json` records the observed access state. **No new full-clinical
patients have been processed yet.** The available workspace has neither the full
raw tables nor an authenticated clinical database connection. The official
PhysioNet page is reachable and its files require credentialing, required
training, and the project data-use agreement; the browser session is signed out.

The documented release contains 364,627 patients, 546,028 hospital admissions,
94,458 ICU stays, and 432,997,491 chart-event rows. These are reference counts
from the release documentation and official validation SQL, not results measured
by this run. The source patient inventory must be counted independently when
authorized input becomes available.

Progress will distinguish patients inventoried, source rows scanned, fully
analyzed batches, ICU patients/stays covered, and eligible signal/event windows.
Patients without hospitalization or ICU data remain in the denominator. A
partially scanned clinical table must never make a patient appear ineligible.

## Access needed

Use a credentialed PhysioNet account with MIMIC-IV permission, an authorized
BigQuery connection, or a local authorized export containing:

- `hosp/patients.csv[.gz]`
- `hosp/admissions.csv[.gz]`
- `icu/icustays.csv[.gz]`
- `icu/d_items.csv[.gz]`
- `icu/chartevents.csv[.gz]`
- `icu/procedureevents.csv[.gz]`

Versioned BigQuery schemas are `physionet-data.mimiciv_v3_1_hosp` and
`physionet-data.mimiciv_v3_1_icu`. The existing
[waveform-cohort export SQL](../../../sql/export_waveform_clinical_context.sql)
targets the 198 published waveform subjects; that limited export does not
constitute a full-clinical census.

## Publication boundary

This public repository receives reproducible code, aggregate operational
checkpoints, validation receipts, and source/output checksums. Credentialed
patient-level logs and derived clinical datasets stay in authorized private
storage, following the source agreement. No passwords or authentication tokens
belong in the repository or a checkpoint.

## Sources

- [MIMIC-IV v3.1: access requirements, versioned schemas, and sharing guidance](https://physionet.org/content/mimiciv/3.1/)
- [Official table-count validation SQL](https://github.com/MIT-LCP/mimic-code/blob/main/mimic-iv/buildmimic/postgres/validate.sql)
- [Official cloud-access instructions](https://mimic.mit.edu/docs/gettingstarted/cloud/request.html)
- [Public MIMIC-IV waveform release](https://physionet.org/content/mimic4wdb/0.1.0/)
