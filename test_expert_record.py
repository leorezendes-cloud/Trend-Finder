import unittest
from copy import deepcopy

from expert_record import expert_record


def report(game_id, week=13, issued='2026-12-01T12:00:00Z'):
    return {
        'kind': 'development', 'generated_at': issued, 'version': 'a',
        'expert': {'ats_side': 'BUF', 'total_side': 'Under'},
        'scout': {
            'game': {'season': 2026, 'week': week, 'game_id': game_id,
                     'away_team': 'BUF', 'home_team': 'NYJ',
                     'kickoff_utc': '2026-12-03T21:00:00Z'},
            'quotes': {
                'Spread': {'side_a': 'BUF', 'side_b': 'NYJ', 'line_a': -3, 'line_b': 3},
                'Total': {'side_a': 'Over', 'side_b': 'Under', 'line_a': 41, 'line_b': 41},
            },
        },
    }


class ExpertRecordTests(unittest.TestCase):
    def test_latest_pregame_report_uses_its_original_line_once(self):
        first = report('game')
        revised = deepcopy(first)
        revised['generated_at'] = '2026-12-02T12:00:00Z'
        revised['scout']['quotes']['Spread'].update(line_a=-2.5, line_b=2.5)
        late = report('game', issued='2026-12-04T12:00:00Z')
        tally = expert_record([late, revised, first], {'game': (22, 19)}, 2026)
        self.assertEqual(dict(tally['ATS']), dict(Win=1, Loss=0, Push=0, Pending=0))
        self.assertEqual(dict(tally['O/U']), dict(Win=0, Loss=0, Push=1, Pending=0))

    def test_filters_weeks_and_skips_passes_and_reconstruction(self):
        pending = report('pending')
        pending['expert']['total_side'] = None
        historical = report('historical')
        historical['kind'] = 'historical_reconstruction'
        draft = report('unpublished')
        draft['expert'] = None
        records = [pending, historical, draft, report('other-week', week=12)]
        tally = expert_record(records, {}, 2026, 13)
        self.assertEqual(tally['ATS']['Pending'], 1)
        self.assertEqual(sum(tally['O/U'].values()), 0)
        self.assertEqual(expert_record(records, {}, 2026)['ATS']['Pending'], 2)
