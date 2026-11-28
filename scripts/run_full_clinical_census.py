#!/usr/bin/env python3
"""Resumable, subject-batched census of an authorized local MIMIC-IV release.

One complete streaming pass stages each source. Only SpO2 chartevents are kept,
but every input row is counted. No batch is assessed until all streams finish.
Patient-level staging and results stay under ignored local-data. Public progress
contains aggregate counts and file hashes only; this script never pushes GitHub.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
CENSUS = ROOT / "scripts/census_clinical_spo2.py"
TABLES = ("hosp/patients.csv", "hosp/admissions.csv", "icu/icustays.csv",
          "icu/procedureevents.csv", "icu/chartevents.csv")
CHART_COLUMNS = ("subject_id", "hadm_id", "stay_id", "charttime", "storetime",
                 "itemid", "value", "valuenum", "valueuom", "warning")
REQUIRED = {
    "hosp/patients.csv": {"subject_id", "gender", "anchor_age"},
    "hosp/admissions.csv": {"subject_id", "hadm_id", "admittime", "dischtime", "deathtime", "admission_type", "hospital_expire_flag"},
    "icu/icustays.csv": {"subject_id", "hadm_id", "stay_id", "intime", "outtime"},
    "icu/procedureevents.csv": {"subject_id", "hadm_id", "stay_id", "itemid", "starttime", "endtime", "orderid", "statusdescription"},
    "icu/chartevents.csv": {"subject_id", "hadm_id", "stay_id", "itemid", "charttime", "storetime", "valuenum", "valueuom"},
}
DEMO_PATIENTS_CONTENT_SHA256 = "d6f7f45cad83a977cfe40cf80572ad13df3970071c5f91bf2fd319c3903516f0"
ADDITIVE = ("patients", "hospital_admissions", "icu_stays", "valid_unique_spo2_timestamps",
            "patients_two_consecutive_dense_icu_days", "patients_two_consecutive_sparse_icu_days",
            "patients_two_consecutive_sparse_hospital_days", "documented_ventilation_episodes",
            "planned_extubation_candidates", "observed_48h_recovery_proxies",
            "pre_ventilation_dense_6h_candidates", "pre_recovery_dense_6h_candidates")


def sha(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".pending")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    temporary.replace(path)


def source_path(root, table):
    for p in (Path(root) / (table + ".gz"), Path(root) / table):
        if p.is_file():
            return p
    raise FileNotFoundError(f"Required source missing: {table}[.gz]")


def text_file(path):
    return gzip.open(path, "rt", newline="", encoding="utf-8-sig") if Path(path).suffix == ".gz" else open(path, newline="", encoding="utf-8-sig")


def initialize(data_root, work, dataset, source_kind, batch_size, verify_inputs=False):
    """Freeze semantic input/code identity; unchanged size+mtime reuse prior hashes."""
    work = Path(work)
    if "local-data" not in work.resolve().parts:
        raise ValueError("Private work/output directory must be beneath local-data")
    if source_kind == "authorized_local_full_release" and "demo" in dataset.lower():
        raise ValueError("A demo must never be labeled a full release")
    work.mkdir(parents=True, exist_ok=True)
    manifest_path = work / "run_manifest.json"
    previous = json.loads(manifest_path.read_text()) if manifest_path.exists() else None
    if not previous and (work / "stage.sqlite").exists():
        raise ValueError("Existing staging database has no matching run manifest; refuse to relabel it")
    inputs, stats = {}, {}
    for table in (*TABLES, "icu/d_items.csv"):
        path = source_path(data_root, table)
        st = path.stat()
        stat = {"bytes": st.st_size, "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns,
                "inode": st.st_ino, "device": st.st_dev, "resolved_path": str(path.resolve())}
        cached = previous and previous.get("input_stats", {}).get(table) == stat
        digest = previous["config"]["inputs"][table]["sha256"] if cached and not verify_inputs else sha(path)
        inputs[table] = {"file": str(path.relative_to(data_root)), "bytes": stat["bytes"], "sha256": digest}
        stats[table] = stat
    # Check decompressed bytes too, so recompressing or renaming the demo cannot
    # turn it into a purported full release.
    patient_file = source_path(data_root, "hosp/patients.csv")
    ph = hashlib.sha256()
    opener = gzip.open if patient_file.suffix == ".gz" else open
    with opener(patient_file, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            ph.update(chunk)
    if ph.hexdigest() == DEMO_PATIENTS_CONTENT_SHA256:
        raise ValueError("Official 100-patient demo detected; full runner refuses this source")
    config = {"version": 1, "dataset_label": dataset, "source_kind": source_kind,
              "source_root": str(Path(data_root).resolve()),
              "batch_size": batch_size, "assignment": "sha256(spo2-subject-batch-v1|subject_id), then subject_id, consecutive ranks",
              "inputs": inputs, "census_script_sha256": sha(CENSUS), "runner_script_sha256": sha(__file__)}
    run_id = hashlib.sha256(canonical(config).encode()).hexdigest()
    if previous and previous["run_id"] != run_id:
        raise ValueError("Frozen source/code/config changed; use a new private work directory")
    manifest = {"run_id": run_id, "config": config, "input_stats": stats,
                "hash_reuse_policy": "Previously hashed same resolved path/inode/device/size/mtime/ctime reused; --verify-inputs forces full rehash"}
    atomic_json(manifest_path, manifest)
    db = database(work)
    try:
        bound = db.execute("SELECT value FROM metadata WHERE name='run_id'").fetchone()
        if bound and bound[0] != run_id:
            raise ValueError("Staging database belongs to a different frozen run")
        with db:
            db.execute("INSERT OR IGNORE INTO metadata VALUES ('run_id',?)", (run_id,))
    finally:
        db.close()
    return manifest


def database(work):
    db = sqlite3.connect(Path(work) / "stage.sqlite")
    db.executescript("""
      PRAGMA journal_mode=WAL;
      CREATE TABLE IF NOT EXISTS records(tab TEXT, row_no INTEGER, subject_id TEXT,
        batch_no INTEGER, payload TEXT, PRIMARY KEY(tab,row_no));
      CREATE INDEX IF NOT EXISTS by_batch ON records(tab,batch_no,row_no);
      CREATE TABLE IF NOT EXISTS progress(tab TEXT PRIMARY KEY, rows_scanned INTEGER,
        rows_retained INTEGER, complete INTEGER, columns_json TEXT);
      CREATE TABLE IF NOT EXISTS subjects(subject_id TEXT PRIMARY KEY, batch_no INTEGER);
      CREATE TABLE IF NOT EXISTS metadata(name TEXT PRIMARY KEY, value TEXT);
    """)
    return db


def freeze_membership(db, batch_size):
    values = [r[0] for r in db.execute("SELECT subject_id FROM records WHERE tab=? ORDER BY row_no", (TABLES[0],))]
    if not values or len(set(values)) != len(values):
        raise ValueError("Patient inventory is empty or contains duplicate subject IDs")
    values.sort(key=lambda s: (hashlib.sha256(("spo2-subject-batch-v1|" + s).encode()).digest(), s))
    with db:
        db.execute("DELETE FROM subjects")
        db.executemany("INSERT INTO subjects VALUES (?,?)", [(s, i // batch_size) for i, s in enumerate(values)])
        db.execute("UPDATE records SET batch_no=(SELECT batch_no FROM subjects s WHERE s.subject_id=records.subject_id) WHERE tab=?", (TABLES[0],))
        db.execute("INSERT OR REPLACE INTO metadata VALUES ('patient_inventory',?)", (canonical({"subjects": len(values), "batches": (len(values) + batch_size - 1) // batch_size}),))


def staged_complete(db):
    return db.execute("SELECT COUNT(*) FROM progress WHERE complete=1").fetchone()[0] == len(TABLES)


def check_run(db, manifest):
    value = db.execute("SELECT value FROM metadata WHERE name='run_id'").fetchone()
    if not value or value[0] != manifest["run_id"]:
        raise ValueError("Staging database run identity mismatch")


def cache_subject_count(db, table):
    if table in {"hosp/admissions.csv", "icu/icustays.csv"}:
        name = table + "_subject_count"
        if not db.execute("SELECT 1 FROM metadata WHERE name=?", (name,)).fetchone():
            count = db.execute("SELECT COUNT(DISTINCT subject_id) FROM records WHERE tab=?", (table,)).fetchone()[0]
            with db:
                db.execute("INSERT INTO metadata VALUES (?,?)", (name, str(count)))


def stage_sources(data_root, work, manifest, checkpoint, chunk_rows=50000, max_chunks=None):
    """SQLite transaction couples each source cursor with its retained rows.

    gzip resumes by scanning/discarding the verified prefix, never by assuming
    compressed offsets are seekable. Prefix rereading does not increment counts.
    """
    db, chunks = database(work), 0
    try:
        check_run(db, manifest)
        for table in TABLES:
            old = db.execute("SELECT rows_scanned,rows_retained,complete,columns_json FROM progress WHERE tab=?", (table,)).fetchone()
            if old and old[2]:
                if table == TABLES[0] and not db.execute("SELECT COUNT(*) FROM subjects").fetchone()[0]:
                    freeze_membership(db, manifest["config"]["batch_size"])
                cache_subject_count(db, table)
                continue
            cursor, kept = (old[0], old[1]) if old else (0, 0)
            membership = dict(db.execute("SELECT subject_id,batch_no FROM subjects"))
            path = source_path(data_root, table)
            with text_file(path) as f:
                reader = csv.DictReader(f)
                if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames) or not REQUIRED[table].issubset(reader.fieldnames):
                    raise ValueError(f"Missing or duplicate required source columns: {table}")
                columns = list(CHART_COLUMNS) if table.endswith("chartevents.csv") else reader.fieldnames
                if old and json.loads(old[3]) != columns:
                    raise ValueError("Frozen source column order changed")
                pending, scanned, since_commit = [], cursor, 0
                for row_no, row in enumerate(reader, 1):
                    if row_no <= cursor:
                        continue
                    subject = row.get("subject_id", "")
                    if not subject or (table != TABLES[0] and subject not in membership):
                        raise ValueError(f"Missing/orphan subject in {table}")
                    scanned, since_commit = row_no, since_commit + 1
                    selected = not table.endswith("chartevents.csv") or row.get("itemid") == "220277"
                    if selected:
                        pending.append((table, row_no, subject, membership.get(subject, -1),
                                        json.dumps([row.get(k, "") for k in columns], separators=(",", ":"))))
                    if since_commit >= chunk_rows:
                        with db:
                            db.executemany("INSERT INTO records VALUES (?,?,?,?,?)", pending)
                            kept += len(pending)
                            db.execute("INSERT OR REPLACE INTO progress VALUES (?,?,?,?,?)", (table, scanned, kept, 0, json.dumps(columns)))
                        pending, since_commit = [], 0
                        chunks += 1
                        write_progress(work, manifest, checkpoint, db=db)
                        if max_chunks is not None and chunks >= max_chunks:
                            return False
                with db:
                    db.executemany("INSERT INTO records VALUES (?,?,?,?,?)", pending)
                    kept += len(pending)
                    db.execute("INSERT OR REPLACE INTO progress VALUES (?,?,?,?,?)", (table, scanned, kept, 1, json.dumps(columns)))
                if table == TABLES[0]:
                    freeze_membership(db, manifest["config"]["batch_size"])
                cache_subject_count(db, table)
                chunks += 1
                write_progress(work, manifest, checkpoint, db=db)
                if max_chunks is not None and chunks >= max_chunks:
                    return staged_complete(db)
        return True
    finally:
        db.close()


def verified_receipts(work, manifest):
    receipts = []
    for path in sorted((Path(work) / "batches").glob("*/receipt.json")):
        receipt = json.loads(path.read_text())
        if receipt.get("run_id") != manifest["run_id"] or receipt.get("status") != "complete":
            raise ValueError("Invalid committed batch receipt")
        for filename, expected in receipt["output_hashes"].items():
            target = path.parent / "output" / filename
            if not target.is_file() or sha(target) != expected:
                raise ValueError("Committed batch output checksum mismatch")
        summary = json.loads((path.parent / "output/summary.json").read_text())
        if receipt["counts"] != {k: int(summary.get(k, 0)) for k in ADDITIVE}:
            raise ValueError("Committed receipt counts differ from verified summary")
        db = sqlite3.connect(Path(work) / "stage.sqlite")
        try:
            ids = sorted(r[0] for r in db.execute("SELECT subject_id FROM subjects WHERE batch_no=?", (receipt["batch_no"],)))
            icu_subjects = db.execute("SELECT COUNT(DISTINCT subject_id) FROM records WHERE tab='icu/icustays.csv' AND batch_no=?", (receipt["batch_no"],)).fetchone()[0]
        finally:
            db.close()
        if not ids or receipt["counts"]["patients"] != len(ids) or receipt["source_membership_sha256"] != hashlib.sha256(canonical(ids).encode()).hexdigest() or receipt.get("subjects_with_icu_stays") != icu_subjects:
            raise ValueError("Committed receipt differs from frozen batch membership")
        receipt["receipt_sha256"] = sha(path)
        receipts.append(receipt)
    if len({r["batch_no"] for r in receipts}) != len(receipts):
        raise ValueError("Duplicate committed batch")
    return receipts


def write_progress(work, manifest, checkpoint, db=None, checked_receipts=None):
    owned = db is None
    db = database(work) if owned else db
    try:
        tables = {r[0]: {"rows_scanned": r[1], "rows_retained": r[2], "complete": bool(r[3])}
                  for r in db.execute("SELECT tab,rows_scanned,rows_retained,complete FROM progress")}
        metadata = dict(db.execute("SELECT name,value FROM metadata"))
        if metadata.get("run_id") != manifest["run_id"]:
            raise ValueError("Staging database run identity mismatch")
        inventory = json.loads(metadata.get("patient_inventory", "{}"))
        source_n, batches = inventory.get("subjects", 0), inventory.get("batches", 0)
        receipts = verified_receipts(work, manifest) if checked_receipts is None else checked_receipts
        aggregate = {k: sum(r["counts"].get(k, 0) for r in receipts) for k in ADDITIVE}
        source_icu = tables.get("icu/icustays.csv", {}).get("rows_retained") if tables.get("icu/icustays.csv", {}).get("complete") else None
        source_icu_subjects = int(metadata["icu/icustays.csv_subject_count"]) if "icu/icustays.csv_subject_count" in metadata else None
        analyzed_icu_subjects = sum(r["subjects_with_icu_stays"] for r in receipts)
        all_sources = staged_complete(db)
        complete = all_sources and bool(source_n) and aggregate["patients"] == source_n and len(receipts) == batches
        result = {"status": "complete_supplied_inputs" if complete else "analyzing_batches" if all_sources else "staging_sources",
                  "source_kind": manifest["config"]["source_kind"], "dataset_label": manifest["config"]["dataset_label"],
                  "run_id": manifest["run_id"], "input_hashes": manifest["config"]["inputs"],
                  "table_progress": tables, "all_required_source_streams_complete": all_sources,
                  "source_subjects": source_n or None, "planned_batches": batches or None,
                  "completed_batches": len(receipts), "fully_analyzed_subjects": aggregate["patients"],
                  "fraction_source_subjects_analyzed": aggregate["patients"] / source_n if source_n else None,
                  "source_icu_stays": source_icu, "fully_analyzed_icu_stays": aggregate["icu_stays"],
                  "fraction_source_icu_stays_analyzed": aggregate["icu_stays"] / source_icu if source_icu else None,
                  "source_subjects_with_icu_stays": source_icu_subjects,
                  "fully_analyzed_subjects_with_icu_stays": analyzed_icu_subjects,
                  "fraction_source_icu_subjects_analyzed": analyzed_icu_subjects / source_icu_subjects if source_icu_subjects else None,
                  "source_subjects_without_admissions": source_n - int(metadata["hosp/admissions.csv_subject_count"]) if source_n and "hosp/admissions.csv_subject_count" in metadata else None,
                  "additive_results_from_committed_batches_only": aggregate,
                  "completed_batch_receipt_hashes": {str(r["batch_no"]): r["receipt_sha256"] for r in receipts},
                  "census_complete_for_all_supplied_inputs": complete,
                  "full_release_inventory_independently_verified": False,
                  "interpretation": "Unscanned or uncommitted subjects are not assessed, not ineligible. Supplied-input completeness does not prove full-release completeness.",
                  "credentialed_patient_rows_in_this_checkpoint": False}
        if checkpoint:
            atomic_json(checkpoint, result)
        return result
    finally:
        if owned:
            db.close()


def materialize_batch(db, data_root, folder, batch_no):
    source = folder / "source"
    for table in TABLES:
        columns = json.loads(db.execute("SELECT columns_json FROM progress WHERE tab=?", (table,)).fetchone()[0])
        target = source / table
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(columns)
            for (payload,) in db.execute("SELECT payload FROM records WHERE tab=? AND batch_no=? ORDER BY row_no", (table, batch_no)):
                writer.writerow(json.loads(payload))
    dictionary = source_path(data_root, "icu/d_items.csv")
    target = source / "icu" / dictionary.name
    shutil.copyfile(dictionary, target)
    return source


def run_batches(data_root, work, manifest, checkpoint, max_batches=None):
    db, done = database(work), 0
    try:
        check_run(db, manifest)
        if not staged_complete(db):
            raise ValueError("Incomplete source scan cannot certify batch eligibility")
        receipts = verified_receipts(work, manifest)
        completed = {r["batch_no"] for r in receipts}
        for (batch_no,) in db.execute("SELECT DISTINCT batch_no FROM subjects ORDER BY batch_no").fetchall():
            if batch_no in completed:
                continue
            if max_batches is not None and done >= max_batches:
                break
            folder = Path(work) / "batches" / f"{batch_no:05d}"
            source = materialize_batch(db, data_root, folder, batch_no)
            output = folder / "output"
            output.mkdir(exist_ok=True)
            with (folder / "execution.log").open("w") as log:
                result = subprocess.run([sys.executable, str(CENSUS), "--data-root", str(source), "--out", str(output),
                                         "--dataset-label", manifest["config"]["dataset_label"]], stdout=log, stderr=subprocess.STDOUT)
            if result.returncode:
                raise RuntimeError(f"Batch {batch_no} failed; no receipt committed (see private execution.log)")
            summary = json.loads((output / "summary.json").read_text())
            output_manifest = json.loads((output / "manifest.json").read_text())
            if output_manifest["script_sha256"] != manifest["config"]["census_script_sha256"]:
                raise ValueError("Census script changed after run was frozen")
            expected_ids = {r[0] for r in db.execute("SELECT subject_id FROM subjects WHERE batch_no=?", (batch_no,))}
            with (output / "subjects.csv").open(newline="") as f:
                actual_ids = [r["subject_id"] for r in csv.DictReader(f)]
            if len(actual_ids) != len(expected_ids) or set(actual_ids) != expected_ids or summary["patients"] != len(expected_ids):
                raise ValueError("Batch output does not cover exactly its frozen subject membership")
            for table, metric in (("hosp/admissions.csv", "hospital_admissions"), ("icu/icustays.csv", "icu_stays")):
                expected_count = db.execute("SELECT COUNT(*) FROM records WHERE tab=? AND batch_no=?", (table, batch_no)).fetchone()[0]
                if summary[metric] != expected_count:
                    raise ValueError("Batch output admission/stay denominator differs from staged source")
            hashes = {}
            for filename, info in summary["outputs"].items():
                path = output / filename
                digest = sha(path)
                if digest != info["sha256"]:
                    raise ValueError("Uncommitted output checksum mismatch")
                hashes[filename] = digest
            hashes.update({name: sha(output / name) for name in ("summary.json", "manifest.json")})
            receipt = {"run_id": manifest["run_id"], "status": "complete", "batch_no": batch_no,
                       "counts": {k: int(summary.get(k, 0)) for k in ADDITIVE}, "output_hashes": hashes,
                       "subjects_with_icu_stays": db.execute("SELECT COUNT(DISTINCT subject_id) FROM records WHERE tab='icu/icustays.csv' AND batch_no=?", (batch_no,)).fetchone()[0],
                       "source_membership_sha256": hashlib.sha256(canonical(sorted(expected_ids)).encode()).hexdigest()}
            atomic_json(folder / "receipt.json", receipt)
            receipt["receipt_sha256"] = sha(folder / "receipt.json")
            receipts.append(receipt)
            done += 1
            progress = write_progress(work, manifest, checkpoint, db=db, checked_receipts=receipts)
            print(canonical({k: progress[k] for k in ("status", "completed_batches", "fully_analyzed_subjects", "fraction_source_subjects_analyzed")}), flush=True)
        return write_progress(work, manifest, checkpoint, db=db, checked_receipts=receipts)
    finally:
        db.close()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data-root", type=Path)
    p.add_argument("--work-dir", type=Path, default=Path("local-data/full-clinical-census"))
    p.add_argument("--dataset-label")
    p.add_argument("--source-kind", choices=("authorized_local_full_release", "synthetic_test"), default="authorized_local_full_release")
    p.add_argument("--batch-size", type=int, default=1000)
    p.add_argument("--chunk-rows", type=int, default=50000)
    p.add_argument("--max-stage-chunks", type=int)
    p.add_argument("--max-batches", type=int)
    p.add_argument("--stage-only", action="store_true")
    p.add_argument("--status-only", action="store_true")
    p.add_argument("--verify-inputs", action="store_true")
    p.add_argument("--public-checkpoint", type=Path, default=Path("audits/spo2/full_cohort/progress.json"))
    a = p.parse_args()
    if a.batch_size < 1 or a.chunk_rows < 1 or any(x is not None and x < 1 for x in (a.max_stage_chunks, a.max_batches)):
        p.error("Batch, chunk, and limit values must be positive")
    if a.status_only:
        manifest = json.loads((a.work_dir / "run_manifest.json").read_text())
        print(json.dumps(write_progress(a.work_dir, manifest, a.public_checkpoint), indent=2))
        return
    if not a.data_root or not a.dataset_label:
        p.error("--data-root and --dataset-label are required except for --status-only")
    import fcntl
    a.work_dir.mkdir(parents=True, exist_ok=True)
    with (a.work_dir / "runner.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another runner is already writing this private run") from exc
        manifest = initialize(a.data_root.resolve(), a.work_dir.resolve(), a.dataset_label, a.source_kind, a.batch_size, a.verify_inputs)
        complete = stage_sources(a.data_root.resolve(), a.work_dir.resolve(), manifest, a.public_checkpoint,
                                 a.chunk_rows, a.max_stage_chunks)
        if complete and not a.stage_only:
            run_batches(a.data_root.resolve(), a.work_dir.resolve(), manifest, a.public_checkpoint, a.max_batches)
        else:
            print(json.dumps(write_progress(a.work_dir, manifest, a.public_checkpoint), indent=2))


if __name__ == "__main__":
    main()
