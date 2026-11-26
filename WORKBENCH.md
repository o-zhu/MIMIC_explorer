# Recovery workbench

Not the original app; no actual patient data bundled. See [recovery ledger](RECOVERY.md).

```sh
node tests/analysis.test.mjs
python -m http.server 8000 --directory dist
# Open http://localhost:8000, import a local hourly CSV.
node scripts/analyze.mjs local-data/hourly.csv local-data/results.json 4 .7 hr,spo2
```

Canonical unquoted CSV columns: person_id,hour,signal,value. One selected recording per person, enforced upstream (no recording ID in schema). Relative integer hour, one row per person/hour/signal; duplicate keys rejected. hr beats/min; spo2 percent; map invasive mmHg; rr breaths/min. Blank is missing; screening bounds are computational, not clinical. Input hours should already meet native-sample coverage. No forward fill or interpolation.

First 24 hours; each required signal has at least ceil(24 × coverage) observed hours and at least three observed hours per six-hour segment. Four segment medians per signal; centered representation subtracts their per-person mean. Standardize each feature separately across eligible people; zero-variance features become zero. Seeded multi-start k-means on features; two-axis PCA via power iteration for visualization only. Models that cannot fit k groups are flagged. Adjusted Rand index compares labels regardless of permutation. Silhouette computed within a seeded sample up to 500 people. Five 80% subsamples refit centroids on full-cohort standardized features and assign the full cohort: descriptive stability, not independent validation. Group profile medians retain each hour's contributor count; group labels are arbitrary. Require max(12,3k) eligible people. CLI hashes input and records Node version; browser is local-only. Result JSON contains person identifiers; keep it private.

## New bounded acquisition (not original frozen manifest)

```sh
python -m venv .venv
. .venv/bin/activate
pip install numpy requests wfdb
python scripts/acquire_public.py --limit 25 --out local-data/pilot
node scripts/analyze.mjs local-data/pilot/hourly.csv local-data/pilot/results.json
```

Source: [PhysioNet MIMIC-III Waveform Database Matched Subset 1.0](https://physionet.org/content/mimic3wdb-matched/1.0/), DOI 10.13026/c2294b, ODbL 1.0; cite Moody et al. and PhysioNet. First index-listed record, conservative minute-frequency and channel/unit checks, at most 24 complete hours, >=30 valid native samples per hour, attempt logs and hashes. Sequential minimum delay; stop on detected rate/access response. Not live-tested; actual header aliases and yields need verification. New output directory per run; no original frozen selection recovered. No credentialed records or local outputs in this public repository.

## Next research gates

Recover original site downloads and manifests; audit actual first-day coverage; reproduce historical partitions; compare missingness-only, location-only and physiology-only models; use held-out scaling/clustering and bootstrap patient-level uncertainty; analyze outcomes only with authorized time-consistent clinical linkage, adjustment for confounding and multiplicity. Keep separate MIMIC-II cohort separate until its source/overlap is identified.

Verification: the deterministic artificial fixture in tests/analysis.test.mjs passed 12 assertions in the recovery session; browser rendering and real source acquisition remain untested. No new patient findings are claimed.