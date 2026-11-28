#!/usr/bin/env python3
"""Bounded, resumable batch runner for the open MIMIC-III monitor census.

Only https://physionet.org/files/mimic3wdb-matched/1.0/ is requested. Existing
header and numerical-QC implementations supply the scientific processing.
Two child phases share one source gate; the parent stops them before exporting
an honest checkpoint. No clinical inputs, credentials, schedules, or Git writes
are accepted by this program.
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import signal
import subprocess
import sys
import tarfile
import threading
import time
from urllib.parse import unquote, urlsplit

import mimic3_spo2_inventory as inventory
import mimic3_spo2_qc as qc
import mimic3_spo2_export_log as exporter


SOURCE = "https://physionet.org/files/mimic3wdb-matched/1.0/"
SOURCE_PAGE = "https://physionet.org/content/mimic3wdb-matched/1.0/"
SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
DEFAULT_OUT = REPO_ROOT / "research/mimic3-spo2-eligibility"
REQUEST_INTERVAL = {"headers": 0.5, "raw": 1.0}
STOP_GRACE_SECONDS = 120


def utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def read_json(path: Path, missing: dict | None = None) -> dict:
    if not path.exists():
        return {} if missing is None else missing
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object in " + path.name)
    return value


def install_stop_handlers(stop: threading.Event) -> None:
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda _signum, _frame: stop.set())


def check_source_url(url: str) -> None:
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc != "physionet.org" or parsed.query or parsed.fragment
            or not parsed.path.startswith("/files/mimic3wdb-matched/1.0/")
            or ".." in PurePosixPath(unquote(parsed.path)).parts):
        raise ValueError("Only the exact public MIMIC-III matched source is permitted")


def retry_deadline(value: str | None, observed: float) -> float:
    """Honor Retry-After, with at least two minutes of same-host cooldown."""
    minimum = observed + 120
    if not value:
        return minimum
    try:
        seconds = float(value)
        return max(minimum, observed + seconds) if seconds >= 0 and seconds < float("inf") else minimum
    except (TypeError, ValueError):
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return max(minimum, date.timestamp())
        except (TypeError, ValueError, OverflowError):
            return minimum


class SourceStopped(RuntimeError):
    pass


class SourceGate:
    """Cross-process request spacing and a shared, fail-closed source guard."""

    def __init__(self, cache: Path, stop: threading.Event):
        self.cache, self.stop = cache, stop
        self.thread_lock = threading.Lock()
        self.lock_path = cache / "source_gate.lock"
        self.rate_path = cache / "source_request_gate.json"
        self.cooldown_path = cache / "source_cooldown.json"

    @contextmanager
    def locked(self):
        with self.thread_lock, self.lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def enter(self, lane: str, url: str) -> None:
        check_source_url(url)
        if lane not in REQUEST_INTERVAL:
            raise ValueError("Unknown request lane")
        while not self.stop.is_set():
            delay = 0.0
            with self.locked():
                now = time.time()
                state = read_json(self.cooldown_path)
                try:
                    explicit_hold = float(state.get("blocked_until_epoch") or 0)
                    if not math.isfinite(explicit_hold) or explicit_hold < 0:
                        raise ValueError("nonfinite/negative hold")
                except (TypeError, ValueError):
                    self.stop.set()
                    raise SourceStopped("Invalid source cooldown metadata requires review")
                # A 'clear' label never overrides an explicit future hold.
                if explicit_hold > now:
                    delay = explicit_hold - now
                if state.get("status") not in {None, "clear"}:
                    status = state.get("http_status")
                    if status in {401, 403}:
                        self.stop.set()
                        raise SourceStopped(f"HTTP {status}: access stop retained; no automatic retry")
                    if status not in {429, 503}:
                        self.stop.set()
                        raise SourceStopped("Unrecognized source stop requires review")
                    observed = state.get("observed_epoch")
                    if observed is None:
                        try:
                            observed = datetime.fromisoformat(state["utc"]).timestamp()
                        except (KeyError, TypeError, ValueError):
                            self.stop.set()
                            raise SourceStopped("Rate stop lacks a trustworthy observation time")
                    try:
                        observed = float(observed)
                        if not math.isfinite(observed) or observed < 0:
                            raise ValueError("nonfinite/negative observation")
                    except (TypeError, ValueError):
                        self.stop.set()
                        raise SourceStopped("Invalid rate-response observation time")
                    allowed = max(explicit_hold, retry_deadline(state.get("retry_after"), observed))
                    if allowed > now:
                        delay = allowed - now
                    else:
                        atomic_json(self.cooldown_path, {
                            **state, "status": "clear", "cleared_utc": utc(),
                            "reason": "Cooldown expired; normal retry to the same fixed source host",
                        })
                if delay <= 0:
                    rates = read_json(self.rate_path)
                    delay = float(rates.get(lane, 0)) + REQUEST_INTERVAL[lane] - now
                    if delay <= 0:
                        rates[lane] = now
                        atomic_json(self.rate_path, rates)
                        return
            # Interruptible waits keep SIGINT/deadline shutdown responsive.
            self.stop.wait(min(max(delay, 0.02), 1.0))
        raise SourceStopped("Batch interrupted; no further source requests")

    def response(self, status: int, retry_after: str | None, url: str) -> bool:
        """Return True for a guarded source stop/cooldown response."""
        if status not in {401, 403, 429, 503}:
            return False
        now = time.time()
        with self.locked():
            previous = read_json(self.cooldown_path)
            # An overlapping rate response cannot weaken a sticky access stop.
            if previous.get("http_status") in {401, 403} and previous.get("status") != "clear":
                self.stop.set()
                return True
            try:
                previous_hold = float(previous.get("blocked_until_epoch") or 0)
                if not math.isfinite(previous_hold) or previous_hold < 0:
                    raise ValueError("nonfinite/negative hold")
            except (TypeError, ValueError):
                self.stop.set()
                raise SourceStopped("Invalid pre-existing cooldown metadata requires review")
            blocked_until = retry_deadline(retry_after, now) if status in {429, 503} else None
            if blocked_until is not None:
                blocked_until = max(blocked_until, previous_hold)
            state = {
                "status": "blocked" if status in {401, 403} else "paused",
                "http_status": status, "utc": utc(), "observed_epoch": now,
                "retry_after": retry_after, "blocked_until_epoch": blocked_until,
                "url": url, "reason": "Shared source response; no alternate host, identity, or credentials",
            }
            atomic_json(self.cooldown_path, state)
            with (self.cache / "source_response_events.jsonl").open("a", encoding="utf-8") as log:
                log.write(json.dumps(state, sort_keys=True) + "\n")
        if status in {401, 403}:
            self.stop.set()
        return True


class PublicHeaderDownloader(inventory.Downloader):
    def __init__(self, cache: Path, workers: int, stop: threading.Event):
        super().__init__(cache, workers, REQUEST_INTERVAL["headers"])
        self.stop = stop
        self.gate = SourceGate(cache, stop)

    def get(self, relative: str) -> bytes:
        url = SOURCE + relative
        check_source_url(url)
        path = self.cache / relative
        if path.exists():
            return path.read_bytes()
        last = None
        for attempt in range(3):
            self.gate.enter("headers", url)
            try:
                response = self.client.get(url, follow_redirects=False)
                with self.lock:
                    self.network_requests += 1
                    self.network_bytes += len(response.content)
                if self.gate.response(response.status_code, response.headers.get("Retry-After"), url):
                    if self.stop.is_set():
                        raise SourceStopped(f"HTTP {response.status_code}: source access stopped")
                    last = RuntimeError(f"HTTP {response.status_code}: shared source cooldown")
                    continue
                if 300 <= response.status_code < 400:
                    raise ValueError("Source redirect not followed")
                response.raise_for_status()
                data = response.content
                if len(data) > 10 * 1024 * 1024:
                    raise ValueError("Header/index response unexpectedly exceeds 10 MiB")
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
                temporary.write_bytes(data)
                os.replace(temporary, path)
                return data
            except SourceStopped:
                raise
            except Exception as exc:
                last = exc
                if self.stop.wait(2 ** attempt):
                    raise SourceStopped("Header acquisition interrupted") from exc
        raise last if last is not None else RuntimeError("Header request failed")


class PublicAuditor(qc.Auditor):
    def __init__(self, cache: Path, stop: threading.Event):
        super().__init__(cache, REQUEST_INTERVAL["raw"])
        self.stop = stop
        self.gate = SourceGate(cache, stop)

    def completed(self, record: str) -> bool:
        # Reuse the exporter validation so stale/mismatched/corrupt checkpoints
        # cannot permanently suppress fresh processing after a code change.
        header = exporter.inspect_header(self.cache, record)
        row, _, _ = exporter.inspect_checkpoint(self.cache, header)
        return exporter.is_resolved(row)

    def acquire(self, url, expected, dest):
        last = None
        for attempt in range(3):
            self.gate.enter("raw", url)
            try:
                with self.session().get(url, stream=True, timeout=(20, 90), allow_redirects=False) as response:
                    if self.gate.response(response.status_code, response.headers.get("Retry-After"), url):
                        if self.stop.is_set():
                            raise SourceStopped(f"HTTP {response.status_code}: source access stopped")
                        last = RuntimeError(f"HTTP {response.status_code}: shared source cooldown")
                        continue
                    if 300 <= response.status_code < 400:
                        raise ValueError("Source redirect not followed")
                    response.raise_for_status()
                    count, hasher = 0, hashlib.sha256()
                    with open(dest, "wb") as stream:
                        for block in response.iter_content(1024 * 1024):
                            if self.stop.is_set():
                                raise SourceStopped("Raw acquisition interrupted at checkpoint boundary")
                            count += len(block)
                            if count > expected:
                                raise ValueError("Raw response exceeds header dimensions")
                            stream.write(block)
                            hasher.update(block)
                    if count != expected:
                        raise ValueError(f"Raw length mismatch: {count} != {expected}")
                    return count, hasher.hexdigest()
            except SourceStopped:
                raise
            except Exception as exc:
                last = exc
                if self.stop.wait(2 ** attempt):
                    raise SourceStopped("Raw acquisition interrupted") from exc
        raise last if last is not None else RuntimeError("Raw request failed")


def allowed_seed_member(name: str) -> bool:
    if name in {"RECORDS", "RECORDS-numerics"}:
        return True
    if name.endswith(".hea"):
        return bool(inventory.RECORD_RE.fullmatch(name[:-4]))
    for prefix, suffix in (("sample-qc/", ".json.gz"), ("spo2-digital/", ".npz")):
        if name.startswith(prefix) and name.endswith(suffix):
            return bool(inventory.RECORD_RE.fullmatch(name[len(prefix):-len(suffix)]))
    return False


def restore_seed(seed: Path | None, manifest_path: Path | None, cache: Path) -> dict:
    if seed is None or not seed.exists():
        if manifest_path is not None and manifest_path.exists():
            raise ValueError("Seed manifest exists but the archive is missing")
        return {"status": "not_supplied"}
    if manifest_path is None or not manifest_path.exists():
        raise ValueError("A seed archive requires its provenance/SHA-256 manifest")
    manifest = read_json(manifest_path)
    if (manifest.get("archive") != seed.name or manifest.get("dataset_version") != "1.0"
            or manifest.get("source") != SOURCE or manifest.get("public_only") is not True):
        raise ValueError("Seed provenance must assert this exact open source/version")
    actual = digest(seed)
    if manifest.get("archive_sha256") != actual:
        raise ValueError("Seed SHA-256 does not match its manifest")
    restored = retained = 0
    with tarfile.open(seed, "r:gz") as archive:
        members = archive.getmembers()
        seen = set()
        for member in members:
            name = member.name.removeprefix("./")
            if member.isdir():
                # Directory entries are not extracted; parents of validated
                # files are created explicitly below.
                continue
            if not member.isfile() or name in seen or not allowed_seed_member(name):
                raise ValueError("Seed contains an unexpected, repeated, or linked member")
            seen.add(name)
            destination = (cache / name).resolve()
            if cache.resolve() not in destination.parents:
                raise ValueError("Seed member escapes the cache directory")
        for member in members:
            if member.isdir():
                continue
            name = member.name.removeprefix("./")
            destination = cache / name
            source = archive.extractfile(member)
            if source is None:
                raise ValueError("Seed member has no readable file data")
            if destination.exists():
                # Frozen version-1.0 indexes/headers must not conflict. Existing
                # cache checkpoints can be newer than the bootstrap seed.
                if name in {"RECORDS", "RECORDS-numerics"} or name.endswith(".hea"):
                    if digest(destination) != hashlib.file_digest(source, "sha256").hexdigest():
                        raise ValueError("Seed conflicts with an immutable cached index/header")
                retained += 1
                source.close()
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            temporary = destination.with_name(destination.name + ".seed.tmp")
            with source, temporary.open("wb") as target:
                while block := source.read(1024 * 1024):
                    target.write(block)
            os.replace(temporary, destination)
            restored += 1
    return {"status": "verified", "archive_sha256": actual, "restored_files": restored, "retained_cache_files": retained}


def headers_phase(args) -> int:
    stop = threading.Event()
    install_stop_handlers(stop)
    downloader = PublicHeaderDownloader(args.cache, args.header_workers, stop)
    state_path = args.cache / "header_phase_state.json"
    state = {"started_utc": utc(), "finished": False, "parsed": 0, "attempted": 0}
    atomic_json(state_path, state)
    try:
        downloader.get("RECORDS")
        downloader.get("RECORDS-numerics")
        records, _, _ = exporter.read_indexes(args.cache)
        waiting = iter(records)
        exhausted = False
        counts = Counter()
        with ThreadPoolExecutor(max_workers=args.header_workers) as pool:
            pending = set()
            while pending or not exhausted:
                while not exhausted and not stop.is_set() and len(pending) < args.header_workers * 2:
                    record = next(waiting, None)
                    if record is None:
                        exhausted = True
                        break
                    pending.add(pool.submit(downloader.inspect, record))
                if stop.is_set():
                    exhausted = True
                    for future in pending:
                        future.cancel()
                done, pending = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
                for future in done:
                    if future.cancelled():
                        continue
                    row = future.result()
                    counts[row["header_status"]] += 1
                state.update(attempted=sum(counts.values()), parsed=counts["parsed"], status_counts=dict(counts),
                             indexed_records=len(records), network_requests=downloader.network_requests,
                             network_bytes=downloader.network_bytes, interrupted=stop.is_set(), updated_utc=utc())
                atomic_json(state_path, state)
    except Exception as exc:
        state.update(error=f"{type(exc).__name__}: {exc}")
        return 1
    finally:
        downloader.client.close()
        state.update(finished=True, finished_utc=utc())
        atomic_json(state_path, state)
        print(json.dumps(state, sort_keys=True), flush=True)
    return 0


def samples_phase(args) -> int:
    stop = threading.Event()
    install_stop_handlers(stop)
    auditor = PublicAuditor(args.cache, stop)
    records, _, _ = exporter.read_indexes(args.cache)
    attempted, counts = set(), Counter()
    state_path = args.cache / "sample_phase_state.json"
    last_print = 0.0
    with ThreadPoolExecutor(max_workers=args.qc_workers) as pool:
        pending = set()
        while True:
            if not stop.is_set():
                for record in records:
                    if len(pending) >= args.qc_workers * 2:
                        break
                    if record in attempted or not (args.cache / (record + ".hea")).exists():
                        continue
                    attempted.add(record)
                    if auditor.completed(record):
                        counts["cached_current_verified"] += 1
                    else:
                        pending.add(pool.submit(auditor.process, record))
            else:
                for future in pending:
                    future.cancel()
            if not pending:
                headers = read_json(args.cache / "header_phase_state.json")
                if stop.is_set() or len(attempted) == len(records):
                    break
                if headers.get("finished"):
                    # The producer may have written its final header after the
                    # scan above skipped that path, then marked itself finished.
                    if any(record not in attempted and (args.cache / (record + ".hea")).exists() for record in records):
                        continue
                    break
                stop.wait(1)
                continue
            done, pending = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
            for future in done:
                if not future.cancelled():
                    counts[future.result()["status"]] += 1
            state = {"qc_version": qc.QC_VERSION, "indexed_records": len(records), "attempted": len(attempted),
                     "in_flight": len(pending), "counts": dict(counts), "interrupted": stop.is_set(), "updated_utc": utc()}
            atomic_json(state_path, state)
            if time.monotonic() - last_print >= 60:
                print(json.dumps(state, sort_keys=True), flush=True)
                last_print = time.monotonic()
    atomic_json(state_path, {"finished": True, "finished_utc": utc(), "qc_version": qc.QC_VERSION,
                            "attempted": len(attempted), "indexed_records": len(records), "counts": dict(counts),
                            "interrupted": stop.is_set()})
    return 0


def child_command(args, phase: str) -> list[str]:
    return [sys.executable, str(Path(__file__).resolve()), "--phase", phase, "--cache", str(args.cache),
            "--out", str(args.out), "--header-workers", str(args.header_workers), "--qc-workers", str(args.qc_workers)]


def signal_child(child: subprocess.Popen, signum: int) -> bool:
    try:
        os.killpg(child.pid, signum)
        return True
    except ProcessLookupError:
        # A child can exit between poll() and the process-group signal. That
        # benign race must not bypass the final checkpoint/export.
        return False


def finalize(args, receipt: dict) -> None:
    steps = [
        ("inventory", [sys.executable, str(SCRIPT_DIR / "mimic3_spo2_inventory.py"), "--cache", str(args.cache),
                       "--out", str(args.out), "--cache-only", "--workers", "4"], 300),
        ("export", [sys.executable, str(SCRIPT_DIR / "mimic3_spo2_export_log.py"), "--cache", str(args.cache),
                    "--out", str(args.out), "--base-commit", args.base_commit], 600),
        ("report", [sys.executable, str(SCRIPT_DIR / "mimic3_spo2_report.py"), "--out", str(args.out)], 60),
    ]
    for name, command, timeout in steps:
        try:
            with (args.cache / "logs" / (name + ".log")).open("w") as log:
                result = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, timeout=timeout, check=False)
            receipt[name + "_returncode"] = result.returncode
        except (OSError, subprocess.TimeoutExpired) as exc:
            receipt[name + "_error"] = type(exc).__name__ + ": " + str(exc)
        if name == "export" and receipt.get("export_returncode") != 0:
            break
    if receipt.get("export_returncode") == 0:
        summary = read_json(args.out / "summary.json")
        receipt["full_documented_public_signal_census_complete"] = summary.get("full_documented_public_signal_census_complete") is True
        receipt["clinical_cohort_ascertainment_complete"] = False
        receipt["actual_binary_qc_records"] = summary.get("actual_binary_qc_records")
        receipt["header_present_records"] = summary.get("header_present_records")


def run(args) -> int:
    args.cache = args.cache.resolve()
    args.out = args.out.resolve()
    if args.cache == REPO_ROOT or REPO_ROOT in args.cache.parents:
        raise ValueError("The source/checkpoint cache must be outside the Git checkout")
    if inventory.SOURCE != SOURCE or qc.SOURCE != SOURCE:
        raise ValueError("Scientific modules point to an unexpected source/version")
    args.cache.mkdir(parents=True, exist_ok=True)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.cache / "logs").mkdir(exist_ok=True)
    if args.phase == "headers":
        return headers_phase(args)
    if args.phase == "samples":
        return samples_phase(args)
    stop = threading.Event()
    install_stop_handlers(stop)
    receipt = {
        "schema_version": 1, "started_utc": utc(), "source": SOURCE, "dataset_version": "1.0",
        "source_access": "open_monitor_files_only_no_clinical_tables", "max_acquisition_minutes": args.max_minutes,
        "request_spacing_seconds": REQUEST_INTERVAL, "qc_version": qc.QC_VERSION,
        "execution_commit": None, "trigger_commit": os.environ.get("GITHUB_SHA"), "base_commit": args.base_commit,
        "runner_sha256": digest(Path(__file__)),
        "github_run_id": os.environ.get("GITHUB_RUN_ID"), "github_run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "clinical_cohort_ascertainment_complete": False, "full_documented_public_signal_census_complete": False,
    }
    revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True, check=False)
    if revision.returncode == 0:
        receipt["execution_commit"] = revision.stdout.strip()
    receipt["bootstrap_seed"] = restore_seed(args.seed, args.seed_manifest, args.cache)
    children, logs = {}, []
    started = time.monotonic()
    deadline = started + args.max_minutes * 60
    last_progress = 0.0
    def launch(phase):
        log = (args.cache / "logs" / (phase + ".log")).open("w")
        logs.append(log)
        children[phase] = subprocess.Popen(child_command(args, phase), stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        # A local restart must not let the sample phase mistake a previous
        # run's finished header marker for the current producer's completion.
        atomic_json(args.cache / "header_phase_state.json", {"started_utc": utc(), "finished": False})
        launch("headers")
        while True:
            if "samples" not in children and (args.cache / "RECORDS").exists() and (args.cache / "RECORDS-numerics").exists():
                exporter.read_indexes(args.cache)
                launch("samples")
            cooldown = read_json(args.cache / "source_cooldown.json")
            if time.monotonic() - last_progress >= 60:
                headers = read_json(args.cache / "header_phase_state.json")
                samples = read_json(args.cache / "sample_phase_state.json")
                print(json.dumps({"running": True, "elapsed_seconds": round(time.monotonic() - started, 1),
                                  "headers_parsed": headers.get("parsed", 0), "sample_attempted": samples.get("attempted", 0),
                                  "sample_counts": samples.get("counts", {}), "source_guard_status": cooldown.get("status", "clear")}), flush=True)
                last_progress = time.monotonic()
            if cooldown.get("http_status") in {401, 403} and cooldown.get("status") != "clear":
                receipt["stop_reason"] = f"source_http_{cooldown['http_status']}_access_stop"
                stop.set()
            if stop.is_set():
                receipt.setdefault("stop_reason", "interrupted_checkpoint_requested")
                break
            failed = {name: child.returncode for name, child in children.items()
                      if child.poll() is not None and child.returncode != 0}
            if failed:
                receipt["stop_reason"] = "child_phase_failed_checkpoint_attempted"
                receipt["failed_child_phases"] = failed
                break
            if time.monotonic() >= deadline:
                receipt["stop_reason"] = "acquisition_deadline_checkpoint_partial_unless_summary_complete"
                break
            if all(child.poll() is not None for child in children.values()):
                receipt["stop_reason"] = "available_work_finished_review_summary_for_completeness"
                break
            stop.wait(1)
    except Exception as exc:
        receipt["stop_reason"] = "runner_error_checkpoint_attempted"
        receipt["runner_error"] = type(exc).__name__ + ": " + str(exc)
    finally:
        for child in children.values():
            if child.poll() is None:
                signal_child(child, signal.SIGINT)
        grace = time.monotonic() + STOP_GRACE_SECONDS
        while any(child.poll() is None for child in children.values()) and time.monotonic() < grace:
            time.sleep(0.5)
        for name, child in children.items():
            if child.poll() is None:
                forced = signal_child(child, signal.SIGKILL)
                child.wait(timeout=10)
                if forced:
                    receipt.setdefault("forced_shutdown_phases", []).append(name)
            receipt[name + "_returncode"] = child.returncode
        for log in logs:
            log.close()
        # Incomplete interleaved downloads are never exported or cached.
        partial = args.cache / "dat-in-flight"
        if partial.exists():
            for path in partial.glob("numeric-*.dat"):
                path.unlink(missing_ok=True)
        finalize(args, receipt)
        receipt["finished_utc"] = utc()
        receipt["source_guard"] = read_json(args.cache / "source_cooldown.json")
        atomic_json(args.out / "census_run.json", receipt)
    print(json.dumps(receipt, indent=2, sort_keys=True), flush=True)
    if receipt.get("source_guard", {}).get("http_status") in {401, 403} and receipt["source_guard"].get("status") != "clear":
        return 3
    if (receipt.get("export_returncode") != 0 or receipt.get("inventory_returncode") != 0
            or receipt.get("report_returncode") != 0 or receipt.get("runner_error")
            or any(receipt.get(name + "_returncode", 0) != 0 for name in ("headers", "samples"))):
        return 2
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--seed", type=Path)
    parser.add_argument("--seed-manifest", type=Path)
    parser.add_argument("--max-minutes", type=float, default=300, help="Acquisition cap; final checkpoint/export has a separate bounded grace period")
    parser.add_argument("--header-workers", type=int, default=4)
    parser.add_argument("--qc-workers", type=int, default=8)
    parser.add_argument("--base-commit", default=exporter.BASE_COMMIT)
    parser.add_argument("--phase", choices=["headers", "samples"], help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not 0 < args.max_minutes <= 300 or not 1 <= args.header_workers <= 8 or not 1 <= args.qc_workers <= 16:
        parser.error("max-minutes must be >0 and <=300; header-workers 1..8; qc-workers 1..16")
    try:
        return run(args)
    except (ValueError, OSError) as exc:
        parser.exit(2, f"Public census runner stopped: {exc}\n")


if __name__ == "__main__":
    sys.exit(main())
