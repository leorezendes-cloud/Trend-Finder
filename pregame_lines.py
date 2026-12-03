"""Read-only market overlay and exact name corrections; original records stay intact."""
from name_aliases import corrected_row
import csv,math
from pathlib import Path
from datetime import datetime,timezone
from zoneinfo import ZoneInfo

def effective_rows(rows,path,*,include_scores=True):
    rows=[corrected_row(row) for row in rows];root=Path(path).resolve().parent
    manual_path=root/'manual_spread_overrides.csv';manual={}
    if manual_path.exists():
        with manual_path.open(newline='') as f:manual={r['game_id']:r for r in csv.DictReader(f)}
    snapshots = root / 'public_money_snapshots.csv'
    latest, latest_totals = {}, {}
    games = {g['game_id']: g for g in rows}
    now = datetime.now(timezone.utc)
    eastern = ZoneInfo('America/New_York')
    kickoffs = {}
    if snapshots.exists():
        with snapshots.open(newline='') as stream:
            for quote in csv.DictReader(stream):
                game_id = quote.get('game_id')
                game = games.get(game_id)
                market = quote.get('market')
                if not game or quote.get('sportsbook') != 'DraftKings' or market not in ('Spread', 'Total'):
                    continue
                teams = (game['away_team'], game['home_team']) if market == 'Spread' else ('Over', 'Under')
                if (quote.get('side_a'), quote.get('side_b')) != teams:
                    continue
                selected = latest if market == 'Spread' else latest_totals
                try:
                    captured = datetime.fromisoformat(quote['captured_at_utc'])
                    if captured.tzinfo is None or captured > now:
                        continue
                    prior = selected.get(game_id)
                    if prior is not None and captured <= prior[0]:
                        continue
                    if game_id not in kickoffs:
                        kickoffs[game_id] = datetime.fromisoformat(
                            game['gameday'] + 'T' + game['gametime']).replace(tzinfo=eastern)
                    kickoff = kickoffs[game_id]
                    if captured >= kickoff or datetime.fromisoformat(quote['kickoff_utc']) != kickoff:
                        continue
                    away, home = float(quote['line_a']), float(quote['line_b'])
                    if not math.isfinite(away) or not math.isfinite(home):
                        continue
                    if market == 'Spread' and abs(away + home) > 1e-8:
                        continue
                    if market == 'Total' and (away <= 0 or abs(away - home) > 1e-8):
                        continue
                except (KeyError, ValueError, TypeError):
                    continue
                selected[game_id] = (captured, kickoff, away, quote['source_url'])
    for g in rows:
        g['line_source']='Original CSV';g['line_capture']='';g['line_minutes']='';g['line_url']=''
        m=manual.get(g['game_id']);s=latest.get(g['game_id'])
        if m:
            try:value=float(m['spread_line'])
            except (ValueError,KeyError):value=None
            if value is not None and math.isfinite(value):g.update(spread_line=f'{value:g}',line_source='Manual correction',line_url=m.get('source_url',''))
        elif s:
            capture,kickoff,away,url=s
            g.update(spread_line=f'{away:g}',line_source='DraftKings pregame capture',line_capture=capture.astimezone(ZoneInfo('America/New_York')).strftime('%b %d, %I:%M %p ET'),line_minutes=round((kickoff-capture).total_seconds()/60,1),line_url=url)
        g['total_source']='Original CSV';g['total_capture']=''
        if g['game_id'] in latest_totals:
            capture,_,total,_ = latest_totals[g['game_id']]
            g.update(total_line=f'{total:g}',total_source='DraftKings pregame capture',total_capture=capture.astimezone(ZoneInfo('America/New_York')).strftime('%b %d, %I:%M %p ET'))
        if g.get('dog_team') is not None and g.get('spread_line'):
            spread=float(g['spread_line']);g['dog_team']=g['away_team'] if spread>0 else g['home_team'] if spread<0 else '';g['dog_spread']=str(abs(spread))
    if include_scores:
        from score_finals import public_final_rows
        rows=public_final_rows(rows,path)
    return rows
