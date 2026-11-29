"""Synthetic format/parser tests, not patient findings."""
import importlib.util
from pathlib import Path
import unittest
import tempfile
import threading
import json
import time

SPEC = importlib.util.spec_from_file_location("inventory", Path(__file__).parents[1]/"scripts"/"mimic3_spo2_inventory.py")
inventory = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(inventory)
PATH = "p00/p000020/p000020-2183-04-28-17-47n"
NAME = PATH.rsplit("/",1)[1]


class HeaderTests(unittest.TestCase):
    def header(self, lines, fs="1", n=1800):
        return f"{NAME} {len(lines)} {fs} {n} 17:47:01.500 28/04/2183\n"+"\n".join(lines)+"\n"

    def test_minute_precision_and_exclusive_duration(self):
        h = inventory.parse_header(self.header(["123n.dat 16 10/% 16 0 -32768 17 0 SpO2"],fs="0.0166666666667/125",n=1440),PATH)
        self.assertEqual(h["sample_period_seconds"],60)
        self.assertEqual(h["nominal_duration_seconds"],86400)
        self.assertEqual(h["surrogate_start"],"2183-04-28T17:47:01.500000")
        self.assertEqual(h["surrogate_end_exclusive"],"2183-04-29T17:47:01.500000")

    def test_nonzero_baseline_units_and_interleaving(self):
        h = inventory.parse_header(self.header([
            "123n.dat 16 12.5(-40000)/% 16 0 -32768 17 0 %SpO2",
            "123n.dat 16 10/bpm 16 0 0 0 0 HR"],n=600),PATH)
        self.assertEqual(h["spo2_signal_indices"],[0])
        self.assertEqual(h["signals"][0]["baseline"],-40000)
        self.assertEqual(h["signals"][0]["adc_gain"],12.5)
        self.assertEqual(h["spo2_data_bytes_expected"],2400)
        self.assertEqual(h["data_files"][0]["signal_indices"],[0,1])

    def test_duplicates_preserved(self):
        h=inventory.parse_header(self.header([
            "123n.dat 16 1/% 16 0 0 0 0 SpO2",
            "123n.dat 16 1/% 16 0 0 0 0 %SpO2"]),PATH)
        self.assertEqual(h["spo2_channel_count"],2)
        self.assertEqual(h["spo2_channel_status"],"multiple_requires_resolution")

    def test_pleth_is_not_spo2(self):
        h=inventory.parse_header(self.header(["123n.dat 16 1/? 16 0 0 0 0 PLETH"]),PATH)
        self.assertEqual(h["spo2_channel_status"],"absent")

    def test_units_need_review(self):
        h=inventory.parse_header(self.header(["123n.dat 16 1/unknown 16 0 0 0 0 SPO2"]),PATH)
        self.assertEqual(h["spo2_channel_status"],"units_require_review")

    def test_byte_offset_sample_multiplier_and_adc_zero_baseline(self):
        h=inventory.parse_header(self.header(["123n.dat 16x2:1+24 2/% 16 -9 0 0 0 SpO2"],n=20),PATH)
        self.assertEqual(h["signals"][0]["baseline"],-9)
        self.assertEqual(h["signals"][0]["skew"],1)
        self.assertEqual(h["spo2_data_bytes_expected"],104)

    def test_malformed_and_multisegment_fail_closed(self):
        cases=[self.header(["123n.dat 16 1/% 16 0 0 0 0 SpO2"]).replace(f"{NAME} 1", f"{NAME}/2 1"),
               self.header(["123n.dat 16 0/% 16 0 0 0 0 SpO2"]),
               self.header(["../123.dat 16 1/% 16 0 0 0 0 SpO2"]),
               self.header(["123n.dat 16 1/% 16 0 0 0 0 SpO2"]).replace(f"{NAME} 1", f"{NAME} 2")]
        for text in cases:
            with self.subTest(text=text):
                with self.assertRaises(ValueError):inventory.parse_header(text,PATH)

    def test_unknown_eligibility_from_metadata(self):
        r=inventory.empty_row(PATH)
        self.assertEqual(r["analysis_eligibility"],"unknown")
        self.assertEqual(r["sample_qc_status"],"not_evaluated")


    def test_shared_cooldown_honors_qc_blocked_and_future_hold(self):
        for state in [
            {"status":"blocked","http_status":429},
            {"status":"paused","blocked_until_epoch":None},
            {"status":"clear","blocked_until_epoch":time.time()+120},
        ]:
            with self.subTest(state=state), tempfile.TemporaryDirectory() as folder:
                downloader=inventory.Downloader.__new__(inventory.Downloader)
                downloader.cache=Path(folder)
                downloader.stop=threading.Event()
                downloader.stop_reason=""
                (Path(folder)/"source_cooldown.json").write_text(json.dumps(state))
                with self.assertRaises(RuntimeError):downloader.check_shared_cooldown()
                self.assertTrue(downloader.stop.is_set())

    def test_clear_cooldown_allows_request(self):
        with tempfile.TemporaryDirectory() as folder:
            downloader=inventory.Downloader.__new__(inventory.Downloader)
            downloader.cache=Path(folder)
            downloader.stop=threading.Event()
            downloader.stop_reason=""
            (Path(folder)/"source_cooldown.json").write_text(json.dumps({"status":"clear","blocked_until_epoch":time.time()-1}))
            downloader.check_shared_cooldown()
            self.assertFalse(downloader.stop.is_set())


if __name__=="__main__":unittest.main()
