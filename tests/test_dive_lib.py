"""Unit tests for modularized dive_lib helpers and parity with dive_alert re-exports."""
import tempfile
import unittest
from datetime import date
from pathlib import Path

import dive_alert
from dive_lib import archive, utils


class DiveLibUtilsTests(unittest.TestCase):
    def test_reexports_match_dive_lib(self):
        for name in ("now_pt", "sentence_case", "piecewise", "compass", "m_to_ft",
                     "parse_local", "hourly_map", "zone_tz", "km_between", "dest_point"):
            self.assertIs(getattr(dive_alert, name), getattr(utils, name))

    def test_pure_helpers(self):
        self.assertEqual(utils.sentence_case("a mellow SSW swell"), "A mellow SSW swell")
        self.assertEqual(utils.compass(225), "SW")
        self.assertAlmostEqual(utils.m_to_ft(1.0), 3.28084, places=4)
        self.assertAlmostEqual(utils.piecewise(5.0, [(0, 0), (10, 100)]), 50.0)
        d = utils.km_between(33.54, -117.78, 33.54, -117.78)
        self.assertEqual(d, 0.0)
        lat2, lon2 = utils.dest_point(33.54, -117.78, 90, 10)
        self.assertGreater(lon2, -117.78)


class DiveLibArchiveTests(unittest.TestCase):
    def test_rotate_score_log_archives_old_rows(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "score_log.csv"
            arch = Path(td) / "archive"
            p.write_text(
                "run_ts,zone,score\n"
                "2026-01-15T08:00:00-08:00,A,8.1\n"
                "2026-12-10T08:00:00-08:00,A,7.4\n",
                encoding="utf-8",
            )
            res = archive.rotate_score_log(
                keep_days=120, log_path=str(p), archive_dir=str(arch), today=date(2026, 12, 15)
            )
            self.assertEqual(res, {"kept": 1, "archived": 1, "quarters": ["2026-Q1"]})
            self.assertTrue((arch / "score_log_2026-Q1.csv").exists())

    def test_check_review_log_finds_overdue_open_entries(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "REVIEW_LOG.md"
            p.write_text(
                "| date | change | why | falsifier | check_by | status |\n"
                "| --- | --- | --- | --- | --- | --- |\n"
                "| 2026-10-01 | Test change | reason | metric | 2026-11-01 | open |\n"
                "| 2026-10-01 | Done change | reason | metric | 2026-11-01 | closed |\n",
                encoding="utf-8",
            )
            overdue = archive.check_review_log(path=str(p), today=date(2026, 12, 15))
            self.assertEqual(len(overdue), 1)
            self.assertEqual(overdue[0]["change"], "Test change")
            self.assertEqual(overdue[0]["days_overdue"], 44)


if __name__ == "__main__":
    unittest.main()
