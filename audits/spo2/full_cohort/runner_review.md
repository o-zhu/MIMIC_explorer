# Full-cohort runner: independent review

**Result: 11 synthetic tests passed after reconstruction; no remaining blocking issue was found in the reviewed paths.** No credentialed full-release patient data was processed during this review.

```sh
python -m unittest discover -s tests -p 'test_full_census*.py' -v
```

Reviewed implementation: `scripts/run_full_clinical_census.py`.

## Recovery verification

The runner and tests were reconstructed from retained implementation and test text after a workspace reset. The repository was restored at commit `387abc251d5661f554ba151f999afd82abc537e4`. The original runner hash was written only into the lost local review file and is not available in surviving tool output. **Byte-for-byte continuity with that earlier uncommitted runner is therefore unverified.** This receipt identifies and validates the newly reconstructed version rather than claiming an unchanged hash.

The independent reviewer reran all 11 runner tests successfully. The parent separately reported that all 59 tests, including the 48 existing census tests, passed.

## Verified behavior

- Interrupted staging resumes without counting previously scanned rows twice. A compressed chartevents fixture resumes from seven scanned/retained rows to 49 scanned and 48 retained rows, preserving the non-SpO2 row in the scan denominator.
- An injected SQLite failure during the cursor update rolls back both that cursor and the pending retained rows; retry completes without duplicates.
- Incomplete scans and failed/uncommitted batches contribute no analyzed-patient counts. Resuming a completed batch leaves its receipt unchanged.
- A patient with no hospital admission remains in the frozen roster and final patient denominator. Public progress separately reports patients, ICU subjects, and ICU stays.
- Missing required source columns, changed source/configuration, staging without its manifest, and altered receipt counts are rejected.
- Source fingerprints bind code, configuration, and file identity. Batch completion checks the frozen census code hash, roster membership, admission/stay counts, and output hashes.
- Public checkpoints contain aggregate counts and hashes, without patient/admission/stay identifiers or patient observation timestamps.

## Scale and execution notes

The large chartevents stream is staged once, retaining only the SpO2 rows. Completed-batch verification is reused within an active run, and source inventory counts are cached. Resume revalidates committed receipts.

Keep staging running while publishing periodic atomic progress snapshots. Restarting gzip staging after many tiny chunk limits repeatedly decompresses the already verified prefix and is inefficient. The small fixtures verify correctness, not full-release throughput or runtime.

Supplied-input completion remains distinct from independently verified full-release completeness. Real source inventory, credentials, and full-release execution remain separate requirements.

Reviewed reconstructed runner SHA-256: `5c935ff88a4ecd079b0fd8acac52b47c0939c7b8ae9229ecda5af8e49c638dd6`.
