import csv
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timezone
from newsletter_draft import _standings_for_feature, _feature_record_priority

class FeatureStandingsTests(unittest.TestCase):
    def test_good_matchup_beats_two_losing_teams_or_one_elite_team(self):
        self.assertLess(_feature_record_priority([.7,.6]), _feature_record_priority([.3,.2]))
        self.assertLess(_feature_record_priority([.7,.6]), _feature_record_priority([.9,.3]))
        self.assertLess(_feature_record_priority([.8,.6]), _feature_record_priority([.7,.6]))

    def test_regular_season_only_completed_before_now_and_ties(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'nfl_games.csv'
            fields=['game_id','season','game_type','gameday','gametime','away_team','home_team','away_score','home_score']
            rows=[['a',2026,'REG','2026-09-01','13:00','A','B',20,10],
                  ['b',2026,'REG','2026-09-02','13:00','A','B',10,10],
                  ['c',2026,'PRE','2026-08-01','13:00','B','A',99,0],
                  ['d',2026,'REG','2026-12-20','13:00','B','A',99,0],
                  ['e',2025,'REG','2025-09-01','13:00','B','A',99,0]]
            with path.open('w',newline='') as f:
                w=csv.writer(f);w.writerow(fields);w.writerows(rows)
            result=_standings_for_feature(folder,2026,datetime(2026,12,9,tzinfo=timezone.utc))
            self.assertEqual(result['A'],{'record':'1–0–1','pct':.75,'rank':1})
            self.assertEqual(result['B'],{'record':'0–1–1','pct':.25,'rank':2})
