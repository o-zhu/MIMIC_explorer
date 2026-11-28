# Full clinical cohort: resumable census checkpoints

This directory tracks the expansion from the completed public-source audit to
an authorized **MIMIC-IV clinical v3.1** census. The public demo is never counted
as progress on the full clinical cohort.

## Current access checkpoint

`access_checkpoint.json` records the observed access state. **No new full-clinical
patients have been processed yet.** The available workspace has neither the full
raw tables nor an authenticated clinical database connection. The official
PhysioNet page is reachable and its files require credentialing, required
training, and the project data-use agreement. **Browser sign-in was confirmed on
28 November 2026; full-release authorization remains pending.** The earlier
[access checkpoint](https://github.com/o-zhu/MIMIC_explorer/commit/387abc251d5661f554ba151f999afd82abc537e4)
is preserved in Git history.

The documented release contains 364,627 patients, 546,028 hospital admissions,
94,458 ICU stays, and 432,997,491 chart-event rows. These are reference counts
from the release documentation and official validation SQL, not results measured
by this run. The source patient inventory must be counted independently when
authorized input becomes available.

Progress will distinguish patients inventoried, source rows scanned, fully
analyzed batches, ICU patients/stays covered, and eligible signal/event windows.
Patients without hospitalization or ICU data remain in the denominator. A
partially scanned clinical table must never make a patient appear ineligible.

## Run the full-source pipeline

The [resumable runner](../../../scripts/run_full_clinical_census.py) uses the
previously audited clinical screening implementation. It freezes deterministic
batches of 1,000 subjects, including subjects without admissions. It streams
source rows into SQLite with transactional scan cursors; incomplete source scans
cannot produce an assessed or ineligible patient. Each finished batch receives
a receipt containing membership checks, source/code identities, and output hashes.

```sh
python3 scripts/run_full_clinical_census.py \
  --data-root /authorized/mimiciv/3.1 \
  --dataset-label mimic-iv-3.1 \
  --batch-size 1000 \
  --max-batches 1
```

Repeat the same command to resume and process the next complete batch. Omit
`--max-batches` for continuous analysis. Use `--status-only` to regenerate the
aggregate progress snapshot. Patient-level state and results remain under the
ignored `local-data/full-clinical-census/` directory. The public operational
snapshot is `audits/spo2/full_cohort/progress.json`; it is created by an actual
run, rather than populated with illustrative patient counts.

Keep source staging running while publishing its atomic progress snapshots.
Compressed CSV resume safely rereads and discards the verified prefix, so repeated
tiny staging restarts would waste I/O. `--stage-only --max-stage-chunks 1` is
available for bounded pilots and interruption tests. After staging, bounded
patient batches resume without rescanning the original large source tables.

Completion is reported separately for all source patients, ICU patients, and ICU
stays. Fast accounting for patients without ICU data cannot inflate the fraction
of the analyzable ICU cohort completed. The [runner review](runner_review.md)
describes the executed validation and its synthetic-fixture scope.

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
