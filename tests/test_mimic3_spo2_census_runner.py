"""Offline synthetic checks for the bounded public batch runner; no downloads."""

import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import run_mimic3_spo2_census as runner


# Deliberately synthetic single-channel HR fixture: no SpO2 or binary download.
RECORD = "p00/p000001/p000001-2200-01-01-00-00n"
HEADER = (RECORD.rsplit("/", 1)[1] + " 1 1 60 00:00:00 01/01/2200\n"
          "3100001n.dat 16 1/bpm 16 0 80 4800 0 HR\n").encode()
URL = runner.SOURCE + RECORD + ".hea"


class CensusRunnerTests(unittest.TestCase):
    def test_retry_after_and_fixed_source(self):
        self.assertEqual(runner.retry_deadline("180", 1000), 1180)
        self.assertEqual(runner.retry_deadline("0", 1000), 1120)
        self.assertEqual(runner.retry_deadline("invalid", 1000), 1120)
        self.assertGreaterEqual(runner.retry_deadline("Wed, 01 Jan 2031 00:00:00 GMT", 1000), 1924992000)
        for url in ("http://physionet.org/files/mimic3wdb-matched/1.0/a", "https://other.example/a",
                    "https://physionet.org/files/mimiciii/1.4/a", runner.SOURCE + "../other"):
            with self.assertRaises(ValueError):
                runner.check_source_url(url)
        runner.check_source_url(URL)

    def test_access_stop_cannot_be_weakened_by_rate_response(self):
        with tempfile.TemporaryDirectory() as temporary:
            cache = Path(temporary)
            first = runner.SourceGate(cache, threading.Event())
            second = runner.SourceGate(cache, threading.Event())
            first.response(403, None, URL)
            second.response(429, "120", URL)
            self.assertEqual(runner.read_json(cache / "source_cooldown.json")["http_status"], 403)
            with self.assertRaises(runner.SourceStopped):
                second.enter("headers", URL)

    def test_rate_cooldown_is_shared_and_only_cleared_after_expiry(self):
        with tempfile.TemporaryDirectory() as temporary:
            cache = Path(temporary)
            gate = runner.SourceGate(cache, threading.Event())
            now = time.time()
            gate.response(429, "180", URL)
            state = runner.read_json(cache / "source_cooldown.json")
            self.assertGreaterEqual(state["blocked_until_epoch"], now + 180)
            state.update(observed_epoch=now - 240, blocked_until_epoch=now - 1, retry_after="120")
            runner.atomic_json(cache / "source_cooldown.json", state)
            gate.enter("headers", URL)
            self.assertEqual(runner.read_json(cache / "source_cooldown.json")["status"], "clear")

    def test_clear_label_cannot_override_or_shorten_a_future_hold(self):
        with tempfile.TemporaryDirectory() as temporary:
            cache = Path(temporary)
            stop = threading.Event()
            gate = runner.SourceGate(cache, stop)
            until = time.time() + 600
            runner.atomic_json(cache / "source_cooldown.json", {"status": "clear", "blocked_until_epoch": until})
            attempted = []
            def worker():
                try:
                    gate.enter("headers", URL)
                    attempted.append(True)
                except runner.SourceStopped:
                    pass
            thread = threading.Thread(target=worker)
            thread.start()
            time.sleep(0.05)
            stop.set()
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(attempted, [])
            runner.SourceGate(cache, threading.Event()).response(429, "120", URL)
            self.assertGreaterEqual(runner.read_json(cache / "source_cooldown.json")["blocked_until_epoch"], until)

    def test_invalid_hold_metadata_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            cache = Path(temporary)
            runner.atomic_json(cache / "source_cooldown.json", {"status": "clear", "blocked_until_epoch": "invalid"})
            with self.assertRaises(runner.SourceStopped):
                runner.SourceGate(cache, threading.Event()).enter("headers", URL)
            with self.assertRaises(runner.SourceStopped):
                runner.SourceGate(cache, threading.Event()).response(429, "120", URL)
            self.assertFalse((cache / "source_request_gate.json").exists())

    def test_global_lane_spacing_across_gate_instances(self):
        with tempfile.TemporaryDirectory() as temporary:
            cache = Path(temporary)
            first = runner.SourceGate(cache, threading.Event())
            second = runner.SourceGate(cache, threading.Event())
            for lane, minimum in (("headers", 0.49), ("raw", 0.99)):
                first.enter(lane, URL)
                started = time.monotonic()
                second.enter(lane, URL)
                self.assertGreaterEqual(time.monotonic() - started, minimum)

    def test_seed_hash_allowlist_and_immutable_conflict(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            cache = base / "cache"
            cache.mkdir()
            seed = base / "resume_seed.tar.gz"
            manifest = base / "resume_seed_manifest.json"
            def write_seed(files):
                with tarfile.open(seed, "w:gz") as archive:
                    for name, content in files:
                        info = tarfile.TarInfo(name)
                        info.size = len(content)
                        archive.addfile(info, io.BytesIO(content))
                manifest.write_text(json.dumps({"archive": seed.name, "archive_sha256": runner.digest(seed),
                                               "dataset_version": "1.0", "source": runner.SOURCE, "public_only": True}))
            write_seed([(RECORD + ".hea", HEADER)])
            self.assertEqual(runner.restore_seed(seed, manifest, cache)["restored_files"], 1)
            self.assertEqual(runner.restore_seed(seed, manifest, cache)["retained_cache_files"], 1)
            (cache / (RECORD + ".hea")).write_text("different")
            with self.assertRaisesRegex(ValueError, "conflicts"):
                runner.restore_seed(seed, manifest, cache)
            for forbidden in ("admissions.csv", "../../escape", "p00/raw.dat"):
                write_seed([(forbidden, b"not permitted")])
                with self.assertRaisesRegex(ValueError, "unexpected"):
                    runner.restore_seed(seed, manifest, cache)
            write_seed([(RECORD + ".hea", HEADER)])
            damaged = json.loads(manifest.read_text())
            damaged["archive_sha256"] = "0" * 64
            manifest.write_text(json.dumps(damaged))
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                runner.restore_seed(seed, manifest, cache)

    def test_natural_child_exit_race_does_not_skip_finalization(self):
        with patch.object(runner.os, "killpg", side_effect=ProcessLookupError):
            self.assertFalse(runner.signal_child(SimpleNamespace(pid=123), runner.signal.SIGINT))

    def test_complete_offline_checkpoint_pipeline(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            cache, out = base / "cache", base / "out"
            cache.mkdir()
            (cache / "RECORDS").write_text("p00/p000001/\n")
            (cache / "RECORDS-numerics").write_text(RECORD + "\n")
            header = cache / (RECORD + ".hea")
            header.parent.mkdir(parents=True)
            header.write_bytes(HEADER)
            # A previous finished marker must not terminate the new sample phase.
            (cache / "header_phase_state.json").write_text('{"finished":true}')
            result = subprocess.run(
                [sys.executable, str(Path(runner.__file__).resolve()), "--cache", str(cache), "--out", str(out),
                 "--max-minutes", "0.1", "--header-workers", "1", "--qc-workers", "1"],
                capture_output=True, text=True, timeout=40,
            )
            self.assertEqual(result.returncode, 0, result.stderr + "\n" + result.stdout)
            receipt = json.loads((out / "census_run.json").read_text())
            summary = json.loads((out / "summary.json").read_text())
            self.assertEqual(receipt["export_returncode"], 0)
            self.assertFalse(receipt["full_documented_public_signal_census_complete"])
            self.assertFalse(summary["clinical_cohort_ascertainment_complete"])
            self.assertEqual(summary["sample_audit_status_counts"]["excluded_by_header"], 1)
            self.assertEqual(json.loads((cache / "header_phase_state.json").read_text())["network_requests"], 0)
            self.assertEqual(json.loads((out / "inventory_manifest.json").read_text())["network_requests"], 0)
            self.assertTrue((out / "STATUS.md").is_file())


if __name__ == "__main__":
    unittest.main()
