from __future__ import annotations

import csv
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import history
from advanced_model import baseline_score, race_group_key
from backtest import _binary_metrics, _calibration, _race_groups
from build_training import rate
from archive_results import filtered, performance
from collector import _parse_ebayi_full
from results_backfill import parse_ebayi_full
from sixli_optimizer import optimize


class DataIntegrityTests(unittest.TestCase):
    def test_ebayi_parser_accepts_valid_domestic_result(self):
        payload = {
            "kosular": [{
                "RACENO": 1,
                "MESAFE": 1200,
                "atlar": [{
                    "ATADI": "HIZLI AT",
                    "SONUCNO": 1,
                    "JOKEYADI": "A. JOKEY",
                    "KILO": 56,
                }],
            }]
        }
        rows = parse_ebayi_full(payload, date(2026, 12, 1), "Bursa Osmangazi Hipodromu")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["horse"], "HIZLI AT")
        self.assertEqual(rows[0]["distance"], 1200)

    def test_ebayi_parser_accepts_current_tjk_schema(self):
        # Current e-Bayi payload: race objects under kosular, horse rows under atlar.
        payload = {
            "agf": [],
            "hava": {},
            "kosular": [{
                "RACENO": 3,
                "MESAFE": 1400,
                "atlar": [{
                    "AD": "ÖRNEK ŞAMPİYON",
                    "SONUC": 1,
                    "JOKEYADI": "ÖRNEK JOKEY",
                    "ANTRENORADI": "ÖRNEK ANTRENÖR",
                    "KILO": 57,
                    "HANDIKAP": 72,
                    "AGF1": 18.4,
                    "GANYAN": 2.75,
                }],
            }],
        }
        rows = parse_ebayi_full(payload, date(2026, 12, 10), "Bursa Osmangazi Hipodromu")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["horse"], "ÖRNEK ŞAMPİYON")
        self.assertEqual(rows[0]["finish_position"], 1)
        self.assertEqual(rows[0]["race_number"], 3)
        self.assertEqual(rows[0]["distance"], 1400)
        self.assertEqual(rows[0]["hp"], 72)
        self.assertEqual(rows[0]["agf_score"], 18.4)

    def test_ebayi_parser_rejects_money_as_horse_and_missing_distance(self):
        payload = {
            "kosular": [{
                "RACENO": 1,
                "MESAFE": 0,
                "atlar": [{
                    "ATADI": "1.500.000",
                    "SONUCNO": 1,
                }],
            }]
        }
        rows = parse_ebayi_full(payload, date(2026, 12, 1), "Bursa")
        self.assertEqual(rows, [])

    def test_calibration_bins_do_not_recount_low_probabilities_in_last_bin(self):
        rows = [
            {"race_id": "r1", "probability": 0.05, "finish_position": 1},
            {"race_id": "r1", "probability": 0.15, "finish_position": 2},
            {"race_id": "r1", "probability": 0.95, "finish_position": 3},
        ]
        buckets = _calibration(rows, bins=10)
        counts = {item["bin"]: item["count"] for item in buckets}
        self.assertEqual(counts["0.0-0.1"], 1)
        self.assertEqual(counts["0.1-0.2"], 1)
        self.assertEqual(counts["0.9-1.0"], 1)
        self.assertEqual(sum(counts.values()), len(rows))

    def test_history_index_deduplicates_same_race_horse(self):
        content = (
            "race_id,race_date,race_number,track,distance,horse,finish_position,jockey,trainer,weight,hp,agf_score,odds\n"
            "r1,2026-11-01,1,Bursa,1200,HIZLI AT,1,A JOKEY,A ANTRENOR,56,60,12,2.5\n"
            "r1,2026-11-01,1,Bursa,1200,HIZLI AT,1,A JOKEY,A ANTRENOR,56,60,12,2.5\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "historical_results.csv"
            path.write_text(content, encoding="utf-8")
            original = history.HISTORY_FILE
            history.HISTORY_FILE = path
            try:
                index = history._load_history_index()
            finally:
                history.HISTORY_FILE = original
        self.assertEqual(len(index["hizliat"]), 1)

    def test_race_group_key_separates_same_race_number_across_tracks(self):
        bursa = {"date": "2026-12-11", "track": "Bursa", "race_number": 1}
        adana = {"date": "2026-12-11", "track": "Adana", "race_number": 1}
        self.assertNotEqual(race_group_key(bursa), race_group_key(adana))
        self.assertEqual(race_group_key(bursa), race_group_key({"date": "2026-12-11", "track": "Bursa", "race": "1"}))

    def test_missing_features_do_not_become_fake_average_scores(self):
        payload = {"kosular": [{"RACENO": 1, "MESAFE": 1200, "atlar": [{"AD": "VERİSİZ AT", "KILO": 0}]}]}
        rows = _parse_ebayi_full(payload, date(2026, 12, 11), "Bursa")
        self.assertIsNone(rows[0]["track_form"])
        self.assertIsNone(rows[0]["distance_form"])
        self.assertIsNone(rows[0]["jockey_form"])
        self.assertIsNone(rows[0]["trainer_form"])
        self.assertIsNone(rows[0]["weight_score"])

    def test_archive_features_do_not_invent_neutral_scores(self):
        self.assertIsNone(performance([]))
        self.assertIsNone(filtered([], lambda row: True))

    def test_backtest_race_groups_use_date_track_and_race_number(self):
        rows = [
            {"race_id": "collision", "race_date": "2026-12-11", "track": "Bursa", "race_number": 1, "horse": "A"},
            {"race_id": "collision", "race_date": "2026-12-11", "track": "Adana", "race_number": 1, "horse": "B"},
        ]
        groups = _race_groups(rows)
        self.assertEqual(len(groups), 2)

    def test_backtest_metrics_keep_track_identity_when_race_ids_collide(self):
        rows = [
            {"race_id": "collision", "race_date": "2026-12-11", "track": "Bursa", "race_number": 1, "horse": "A", "finish_position": 1, "probability": 0.7},
            {"race_id": "collision", "race_date": "2026-12-11", "track": "Bursa", "race_number": 1, "horse": "B", "finish_position": 2, "probability": 0.3},
            {"race_id": "collision", "race_date": "2026-12-11", "track": "Adana", "race_number": 1, "horse": "C", "finish_position": 2, "probability": 0.4},
            {"race_id": "collision", "race_date": "2026-12-11", "track": "Adana", "race_number": 1, "horse": "D", "finish_position": 1, "probability": 0.6},
        ]
        metrics = _binary_metrics(rows)
        self.assertEqual(metrics["races"], 2)
        self.assertEqual(metrics["top1_hit_rate"], 1.0)

    def test_training_rate_does_not_invent_neutral_history(self):
        self.assertIsNone(rate([], lambda row: True))
        self.assertIsNone(rate(
            [{"finish_position": 1}],
            lambda row: False,
        ))

    def test_baseline_does_not_inject_missing_hp_as_neutral_evidence(self):
        row = {"recent_form": 80, "hp": None, "history_count": 0}
        self.assertAlmostEqual(baseline_score(row, [row]), 73.6)

    def test_optimizer_blocks_uniform_low_signal_races(self):
        rows = []
        for race_no in range(1, 7):
            for horse_no in range(1, 4):
                rows.append({
                    "race": str(race_no),
                    "horse": f"HORSE {horse_no}",
                    "start": horse_no,
                    "model_probability": 1 / 3,
                    "data_quality": 0.80,
                })
        result = optimize(rows, budget=64)
        self.assertEqual(result["status"], "warning_low_confidence")
        self.assertTrue(result["combinations"])
        self.assertEqual(len(result["warnings"]), 6)

    def test_optimizer_allows_separated_high_quality_races(self):
        rows = []
        for race_no in range(1, 7):
            for horse_no, probability in enumerate((0.60, 0.25, 0.15), start=1):
                rows.append({
                    "race": str(race_no),
                    "horse": f"HORSE {horse_no}",
                    "start": horse_no,
                    "model_probability": probability,
                    "data_quality": 0.85,
                })
        result = optimize(rows, budget=64)
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["combinations"])

    def test_optimizer_allocates_more_coverage_to_flat_leg(self):
        rows = []
        for race_no in range(1, 7):
            probs = (0.25, 0.25, 0.25, 0.25) if race_no == 1 else (0.60, 0.25, 0.15)
            for horse_no, probability in enumerate(probs, start=1):
                rows.append({
                    "race": str(race_no), "horse": f"R{race_no} H{horse_no}",
                    "start": horse_no, "model_probability": probability,
                    "data_quality": 0.85,
                })
        result = optimize(rows, budget=128)
        self.assertIn(result["status"], {"ok", "warning_low_confidence"})
        self.assertTrue(result["combinations"])
        self.assertGreaterEqual(result["candidate_counts"][0], 3)


if __name__ == "__main__":
    unittest.main()
