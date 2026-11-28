# Independent validation review

## Scope and outcome

The checks below validate the implemented screening, source accounting, and linkage rules. They do not establish that a candidate has a reliable sample-entropy estimate, prove clinical decompensation or recovery, or constitute a census of the credentialed full MIMIC-IV clinical release.

**48 automated tests passed.** The tests invoke the actual clinical and combined census command-line programs on synthetic fixtures as well as exercising their signal-processing functions. The test fixtures contain invented identifiers and do not require a network connection.

```sh
python -m unittest discover -s tests -p 'test_spo2_census.py' -v
```

## Risks covered by executed regression tests

- Range-download recovery rejects HTTP 200 responses that ignore the Range request, incorrect Content-Range headers, truncated bodies, and incorrect whole-file SHA-256 hashes. A valid mocked 206 response publishes the exact bytes only after hash validation; a 403 response stops after one attempt. These network tests use mocks, not live requests.
- Missing samples, invalid samples, and conflicting duplicate timestamps break native sequences; disconnected runs are not concatenated to reach an eligibility threshold.
- Native 20- and 30-minute candidates require both adequate observation count and elapsed duration. A good early segment remains detectable when later sampling cadence changes.
- The waveform counter frequency is used to convert numeric timestamps; the waveform frame frequency is not substituted.
- Full daily windows retain their fixed origin. Leading and trailing gaps count toward coverage, partial days do not qualify as complete days, and separated qualified days do not count as consecutive.
- Complete six-hour event windows are distinguished from six-hour fragments of an incomplete admission day.
- Uniform two-second and five-second grids contain observed medians only. One missing bin prevents joining two otherwise long segments; invalid/conflicting observations invalidate their bins. Partial terminal bins are excluded.
- Hospital and ICU day origins remain distinct. Reanchoring excludes observations before the anchor and uses half-open time intervals.
- Hourly charting can qualify for the sparse descriptive tier without qualifying for the dense entropy-signal tier.
- A missing numeric file and an absent SpO2 channel retain explicit records. Clinical patients without SpO2 and hospital admissions without an ICU stay remain in the source denominator.
- ICU discharge followed by later ICU readmission does not imply continuous 48-hour recovery follow-up. Death and coincident intubation prevent the provisional recovery flag.
- Future documentation and later conflicting corrections cannot alter the as-of-prediction-cutoff data. Unknown store times are excluded from that prospective view.
- An event in another admission of the same patient is not attached to a waveform admission, even when their shifted date ranges overlap.
- Constant and ceiling-valued signals are retained and flagged. No test interprets such signals as physiologically normal or assigns an entropy value.

## Independent clinical source checks

A separate standard-library CSV/gzip pass read the raw public demo tables without using the census ingestion or quality functions. Exact source identifier sets matched every exported subject, admission, and ICU-stay row.

| Check | Independently verified result |
|---|---:|
| Subjects retained | 100 |
| Hospital admissions retained | 275 |
| ICU stays retained | 140 |
| Raw chartevents rows scanned | 668,862 |
| Pulse-oximetry SpO2 rows selected | 13,540 |
| Valid observations within the matching ICU interval | 13,496 |
| Observations outside that interval | 44 |

All **20 provisional 48-hour recovery proxies** were separately compared against the raw admissions, ICU-stay, procedure, and SpO2 tables. Each had an explicit planned-extubation record, at least 48 further hours within the same ICU and hospitalization, no earlier recorded death, no intubation or tracheostomy procedure during that follow-up interval, and at least 36 occupied SpO2 hours. These checks verify the stated proxy, not its clinical validity.

## Independent waveform source checks

The official source checksum inventory contains **200 master record headers and 194 numerics files**, covering **198 indexed subjects**. Thus six records have no numeric CSV in this release; they must be retained as unavailable records rather than silently disappearing from a numerics-driven denominator. The source RECORDS patient inventory exactly matches the subjects represented by the master headers.

Three actual numeric files were independently parsed with standard-library gzip/CSV readers. Counter timestamps were converted using the master header, valid values grouped by timestamp, and occupied bins and contiguous runs counted using scalar/set operations. Expected results did not use the census resampling helpers. Every value below matched the actual census analyzer output.

| Record | Raw numeric rows | Valid SpO2 observations | Observed minute bins | Observed 2-second bins | Longest 2-second run, bins | Observed 5-second bins | Longest 5-second run, bins |
|---|---:|---:|---:|---:|---:|---:|---:|
| 81739927 | 258,061 | 101,929 | 1,762 | 52,247 | 3,975 | 20,945 | 2,055 |
| 83411188 | 112,958 | 49,520 | 848 | 25,367 | 21,844 | 10,151 | 9,725 |
| 82650378 | 62,363 | 25,583 | 443 | 13,108 | 4,588 | 5,255 | 2,015 |

The checked source SHA-256 hashes were:

- `81739927`: `4ea9f81ba7967c3841fba0efb09369726b342e9d705dd380ceca6f52c90eb5b0`
- `83411188`: `4d9bb82b0bb8c7f0b29d0eee83ba6c67e8c245be767b9a51881b37ecd6a4b2f2`
- `82650378`: `8c80838c28ceac314c589ae7a05241c472b0d882f5c9f35622599def0d9971e8`

## Independent clinical linkage check

All 200 raw master headers were separately parsed and joined to the raw demo admission and ICU-stay tables by **both subject and admission identity**, with positive overlap of the shifted timestamp intervals. This independently identified **five waveform records in four admissions**. The relevant selected invasive-ventilation/extubation procedure codes had **zero rows in those exact admissions**. This does not prove absence of ventilation; it establishes that the available selected event documentation cannot support an event-linked cohort for those records.

| Waveform record | Subject | Admission | Overlapping ICU stay |
|---|---|---|---|
| 81739927 | 10014354 | 29600294 | 39864867 |
| 87033314 | 10019003 | 21457723 | 35727289 |
| 83404654 | 10020306 | 23052851 | 38540883 |
| 83411188 | 10039708 | 24928679 | 37323533 |
| 85583557 | 10039708 | 24928679 | 37323533 |

## Final artifact and denominator verification

After the complete waveform run and combined census finished, the 48-test suite was rerun and passed. The final output checks found no mismatch.

- The waveform record log contains exactly the 200 master-record paths in the official inventory, with 198 distinct subjects. Its statuses are 192 measured records, six records with no numeric file, and two numeric files without a SpO2 channel. No record failed its audit.
- The sum of the exported per-record valid SpO2 observation counts is **29,918,492**, matching the summary. The day log has 485 rows including partial days; the six-hour log has 8,006 windows.
- All **396 cached source files** were independently rehashed against the official inventory: 200 master headers, 194 numeric CSVs, RECORDS, and LICENSE.txt. The inventory and patient-index hashes also match the saved provenance.
- All five waveform output hashes, all six clinical output hashes, the clinical source hashes, and the source-script hashes match their saved provenance. All combined input/output hashes and declared row counts match the current files.
- The combined master log contains **469 distinct patient-admission entries for 294 distinct subjects**. Its key set exactly equals the union of the source clinical-admission and waveform-admission key sets.
- The five linked waveform record IDs and their ICU-stay IDs agree with the independent raw-header linkage check above.
- All **49 hospital/ICU day rows** were independently rebuilt from the five raw numeric files and clinical admission/ICU anchors. Across 98 separate two-second/five-second grid checks, the occupied-bin counts, expected full bins, longest observed runs, candidate flags, and deterministic 20/30-minute segment start and exclusive-end times all matched.
- Independent grouping of the exported day rows reproduced **81 subjects** with native near-one-Hz 30-minute segments on two consecutive recording days, **108 subjects** with two-second 30-minute segments on two consecutive recording days, and **52 subjects** meeting the stricter full-day minute-coverage rule on two consecutive recording days. These are distinct, overlapping signal-availability tiers.

The count of zero selected invasive-ventilation/extubation procedures in the four linked admissions must not be interpreted as zero respiratory support. The accompanying support-context extraction identifies BiPAP documentation and keeps those markers separate from confirmed new invasive-ventilation events.

## Corrections made during review

The reviewers identified three material edge cases before publication: a denominator driven only by numeric files would omit the six header-only records; an intubation documented at exactly the extubation timestamp could escape an exclusive boundary check; and a cadence change later in a maximal native run could hide an earlier qualifying segment. The owning implementations were corrected, and the corresponding regression tests passed. The combined event-linkage status labels and the distinction between a complete six-hour event window and a partial day were also checked.

## Scientific interpretation limits

The native near-1-Hz tier and the uniform two-second/five-second tiers answer different signal-availability questions. Actual MIMIC-IV monitor numeric timestamps can be irregular even when their median interval is approximately one second. Observed-median binning avoids invented values but changes the time scale of variation. A two-second or five-second candidate is not a replication of a paper using complete one-Hz samples. One usable 20- or 30-minute segment within a day does not establish representative full-day coverage.

The earlier published sepsis study used 30 minutes of complete one-Hz SpO2 and respiratory-rate data (Gheorghita et al., 2022; DOI: [10.14814/phy2.15546](https://doi.org/10.14814/phy2.15546)). Feng et al. used complete one-Hz short segments, usually 20 minutes, from the first ICU day (2026; DOI: [10.1113/EP093235](https://doi.org/10.1113/EP093235)). Those methods provide useful short-window feasibility benchmarks; they do not validate these admission-day, ventilation, or recovery screening criteria.

No sample entropy, template-match precision, predictive discrimination, or clinical event adjudication was performed in this review. The selected procedure codes are not a complete respiratory-support phenotype. Unknown linkage and censored follow-up must remain distinguishable from a documented absence of an event.
