"""Independent gzip-resume and transaction-rollback checks; synthetic data only."""
import gzip
import importlib.util
from pathlib import Path
import sqlite3
import unittest

spec = importlib.util.spec_from_file_location("runner_test_fixtures", Path(__file__).with_name("test_full_census_runner.py"))
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
runner = fixtures.runner


class ResumeReviewTests(unittest.TestCase):
    setUp = fixtures.FullRunnerTests.setUp
    tearDown = fixtures.FullRunnerTests.tearDown
    initialize = fixtures.FullRunnerTests.initialize

    def test_gzip_chart_cursor_counts_all_rows_and_never_counts_prefix_twice(self):
        chart = self.source / "icu/chartevents.csv"
        with gzip.open(chart.with_suffix(".csv.gz"), "wb") as f:
            f.write(chart.read_bytes())
        chart.unlink()
        m = self.initialize()
        self.assertFalse(runner.stage_sources(self.source, self.work, m, self.checkpoint,
                                             chunk_rows=7, max_chunks=5))
        before = runner.write_progress(self.work, m, self.checkpoint)
        self.assertEqual(before["table_progress"]["icu/chartevents.csv"]["rows_scanned"], 7)
        self.assertEqual(before["table_progress"]["icu/chartevents.csv"]["rows_retained"], 7)
        self.assertFalse(before["all_required_source_streams_complete"])
        self.assertEqual(before["fully_analyzed_subjects"], 0)
        m = self.initialize()
        self.assertTrue(runner.stage_sources(self.source, self.work, m, self.checkpoint, chunk_rows=7))
        after = runner.write_progress(self.work, m, self.checkpoint)
        self.assertEqual(after["table_progress"]["icu/chartevents.csv"]["rows_scanned"], 49)
        self.assertEqual(after["table_progress"]["icu/chartevents.csv"]["rows_retained"], 48)
        db = runner.database(self.work)
        try:
            retained = [r[0] for r in db.execute("SELECT row_no FROM records WHERE tab='icu/chartevents.csv' ORDER BY row_no")]
        finally:
            db.close()
        self.assertEqual(retained, list(range(1, 49)))

    def test_cursor_update_failure_rolls_back_pending_rows_with_cursor(self):
        m = self.initialize()
        self.assertFalse(runner.stage_sources(self.source, self.work, m, self.checkpoint,
                                             chunk_rows=7, max_chunks=4))
        db = runner.database(self.work)
        try:
            db.executescript("""
                CREATE TRIGGER injected_progress_failure
                BEFORE INSERT ON progress
                WHEN NEW.tab = 'icu/chartevents.csv'
                BEGIN SELECT RAISE(ABORT, 'synthetic interruption'); END;
            """)
        finally:
            db.close()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic interruption"):
            runner.stage_sources(self.source, self.work, m, self.checkpoint, chunk_rows=7)
        db = runner.database(self.work)
        try:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE tab='icu/chartevents.csv'").fetchone()[0], 0)
            self.assertIsNone(db.execute("SELECT rows_scanned FROM progress WHERE tab='icu/chartevents.csv'").fetchone())
            db.execute("DROP TRIGGER injected_progress_failure")
            db.commit()
        finally:
            db.close()
        self.assertTrue(runner.stage_sources(self.source, self.work, m, self.checkpoint, chunk_rows=7))
        final = runner.write_progress(self.work, m, self.checkpoint)
        self.assertEqual(final["table_progress"]["icu/chartevents.csv"]["rows_scanned"], 49)
        self.assertEqual(final["table_progress"]["icu/chartevents.csv"]["rows_retained"], 48)
        self.assertEqual(final["fully_analyzed_subjects"], 0)


if __name__ == "__main__":
    unittest.main()
