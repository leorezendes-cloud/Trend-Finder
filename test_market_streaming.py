import csv, io, tempfile, unittest
from pathlib import Path
from datetime import datetime, timezone
from public_money import FIELDS, append_market_snapshots
from scheduled_ats_capture import missing_markets
from scout4.shadow import quote

class MarketStreamingTests(unittest.TestCase):
 def test_append_matches_previous_csv_serialization_and_keeps_all_rows(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp); path=root/'public_money_snapshots.csv'
   old=[dict.fromkeys(FIELDS,'quoted, "value"\nline') for _ in range(3)]
   new=[dict(old[0],game_id='new')]
   append_market_snapshots(root,old)
   expected=io.StringIO(newline=''); writer=csv.DictWriter(expected,fieldnames=FIELDS)
   writer.writeheader(); writer.writerows(old+new)
   append_market_snapshots(root,iter(new))
   self.assertEqual(path.read_bytes(),expected.getvalue().encode())
   self.assertFalse(path.with_suffix('.tmp').exists())
 def test_bad_header_or_failed_new_rows_preserves_original(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp);path=root/'public_money_snapshots.csv';path.write_text('bad\nheader\n');before=path.read_bytes()
   with self.assertRaises(ValueError):append_market_snapshots(root,[])
   self.assertEqual(path.read_bytes(),before)
   append_path=path; append_path.unlink();append_market_snapshots(root,[]);before=path.read_bytes()
   with self.assertRaises(ValueError):append_market_snapshots(root,[{'unexpected':'field'}])
   self.assertEqual(path.read_bytes(),before)
 def test_missing_markets_matches_original_validator(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp);now=datetime(2026,12,27,15,tzinfo=timezone.utc)
   game=dict(game_id='g',gameday='2026-12-27',gametime='13:00',away_team='SEA',home_team='DEN')
   with (root/'nfl_games.csv').open('w',newline='') as f:
    w=csv.DictWriter(f,fieldnames=game);w.writeheader();w.writerow(game)
   base=dict.fromkeys(FIELDS,'');base.update(game_id='g',kickoff_utc='2026-12-27T18:00:00+00:00',captured_at_utc='2026-12-27T14:00:00+00:00',sportsbook='DraftKings',source_url='https://example.com',away_team='SEA',home_team='DEN',market='Spread',side_a='SEA',side_b='DEN',line_a='3',line_b='-3',odds_a='-110',odds_b='-110')
   total=dict(base,market='Total',side_a='Over',side_b='Under',line_a='45',line_b='45')
   for rows in ([],[base],[total],[base,total],[dict(base,line_b='-4')],[dict(base,captured_at_utc='2026-12-28T14:00:00+00:00'),base], [dict(base,game_id='other'),total]):
    (root/'public_money_snapshots.csv').unlink(missing_ok=True);append_market_snapshots(root,rows)
    expected={('g',m) for m in ('Spread','Total') if quote(rows,game,m,now) is None}
    self.assertEqual(missing_markets(root,['g'],now),expected)
