-- MIMIC-III stays/admissions export for the local SpO2 clinical linker.
-- READ-ONLY: emits a CSV to the client's stdout; no clinical query was executed
-- when this file was added. Execute only in an authorized local environment.
--
-- Set the connection's search_path to the schema containing the three MIMIC-III
-- tables. Table names are intentionally unqualified so no cloud project, user,
-- credential, schema installation name, or commercial platform is required.
--
-- Official PostgreSQL table definitions reviewed at MIT-LCP/mimic-code commit:
-- e3e0310d9ad49dfba7947f630a55e4c7fdfa68f2
-- mimic-iii/buildmimic/postgres/postgres_create_tables.sql
-- Git blob: c60bbaf008902487ce8a31d3480d8e9bd709ed69
-- https://mimic.mit.edu/docs/iii/tables/admissions.html
-- https://mimic.mit.edu/docs/iii/tables/icustays.html
-- https://mimic.mit.edu/docs/iii/tables/patients.html
--
-- All ICU stays are retained: no age, waveform-availability, mortality, or
-- length-of-stay selection is applied. LEFT JOIN preserves missing admission
-- metadata for explicit unknown handling in the downstream linker.
--
-- Age is completed admission years, top-coded at 90. The value 90 means 90+
-- and is ONLY an adult-cohort screen, never the exact age of an older patient.
-- MIMIC-III shifts DOB for patients older than 89; their nominal age can be 300+.
-- The extra age_topcoded_90_or_older column makes this recoding explicit.
--
-- CRITICAL: admissions/stay tables cannot establish ventilation surveillance.
-- The exported completeness flag is always FALSE and coverage bounds are NULL.
-- Only a separate reviewed extraction/adjudication may populate these fields.
-- Do not replace them with ICU bounds or TRUE merely to make patients eligible.
--
-- Keep the CSV and all linked outputs outside the Git repository.

COPY (
    WITH joined AS (
        SELECT
            i.subject_id,
            i.hadm_id,
            i.icustay_id,
            a.admittime,
            a.dischtime,
            i.intime,
            i.outtime,
            a.hospital_expire_flag,
            a.deathtime,
            a.discharge_location,
            CASE
                WHEN a.admittime IS NULL OR p.dob IS NULL OR p.dob > a.admittime
                    THEN NULL::DOUBLE PRECISION
                ELSE EXTRACT(YEAR FROM AGE(a.admittime, p.dob))::DOUBLE PRECISION
            END AS completed_age_years,
            i.dbsource AS icu_dbsource
        FROM icustays AS i
        LEFT JOIN admissions AS a
            ON a.hadm_id = i.hadm_id
           AND a.subject_id = i.subject_id
        LEFT JOIN patients AS p
            ON p.subject_id = i.subject_id
    )
    SELECT
        subject_id,
        hadm_id,
        icustay_id,
        admittime,
        dischtime,
        intime,
        outtime,
        hospital_expire_flag,
        deathtime,
        discharge_location,
        CASE
            WHEN completed_age_years IS NULL THEN NULL::DOUBLE PRECISION
            WHEN completed_age_years >= 90 THEN 90::DOUBLE PRECISION
            ELSE completed_age_years
        END AS age_at_admission_years,
        FALSE::BOOLEAN AS ventilation_ascertainment_complete,
        NULL::TIMESTAMP AS ventilation_coverage_start,
        NULL::TIMESTAMP AS ventilation_coverage_end,
        (completed_age_years >= 90) AS age_topcoded_90_or_older,
        icu_dbsource
    FROM joined
    ORDER BY subject_id, hadm_id, icustay_id
) TO STDOUT WITH (FORMAT CSV, HEADER TRUE);
