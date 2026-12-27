#!/usr/bin/env python3
"""One scheduled capture; safe to run alongside Flask or a manual capture."""
import csv
import os
import fcntl
import json
import os
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from collect_ats_handle import collect
from ats_money_analysis import analyze

ROOT=Path(__file__).resolve().parent

def upcoming_games(root,now):
    with (root/'nfl_games.csv').open(newline='',encoding='utf-8-sig') as f:
        rows=list(csv.DictReader(f))
    upcoming=[]
    for row in rows:
        if row.get('game_type') not in {'REG','WC','DIV','CON','SB'}: continue
        if row.get('away_score') or row.get('home_score') or not row.get('gametime'): continue
        kickoff=datetime.fromisoformat(row['gameday']+'T'+row['gametime']).replace(tzinfo=ZoneInfo('America/New_York')).astimezone(timezone.utc)
        if now<kickoff<now+timedelta(days=8): upcoming.append(row['game_id'])
    return upcoming

def save_status(root,status):
    target=root/'logs'/'ats_capture_status.json'
    temp=target.with_suffix(f'.{os.getpid()}.tmp')
    temp.write_text(json.dumps(status,indent=2));temp.replace(target)

def missing_markets(root, upcoming, now):
    from scout4.shadow import quote
    with (root/'nfl_games.csv').open(newline='',encoding='utf-8-sig') as stream:
        games={g['game_id']:g for g in csv.DictReader(stream)}
    path=root/'public_money_snapshots.csv'
    missing={(gid,market) for gid in upcoming for market in ('Spread','Total')}
    if path.exists():
        with path.open(newline='',encoding='utf-8-sig') as stream:
            for row in csv.DictReader(stream):
                key=(row.get('game_id'),row.get('market'))
                if key in missing and quote((row,),games[key[0]],key[1],now) is not None:
                    missing.remove(key)
    return missing


def missing_prices(root, upcoming, now):
    return sorted({gid for gid,market in missing_markets(root,upcoming,now)})

def refresh_dynamic(root, status):
    from hosted_updates import dynamic_enabled
    if not dynamic_enabled():
        return
    from plug_dynamic_batch import refresh
    from plug_dynamic_finalize_batch import finalize_due
    # Closing is independent of quote availability and refresh errors. A
    # provider outage must never prevent saved pregame decisions from locking.
    errors = []
    try:
        status['dynamic'] = refresh(root, now=datetime.now(timezone.utc))
    except Exception as error:
        errors.append(type(error).__name__+': '+str(error))
    try:
        status['dynamic_closing'] = finalize_due(
            root, as_of_utc=datetime.now(timezone.utc).isoformat())
        if status['dynamic_closing']['errors']:
            raise RuntimeError('Invalid dynamic closing receipt')
    except Exception as error:
        errors.append(type(error).__name__+': '+str(error))
    status['dynamic_finished_utc'] = datetime.now(timezone.utc).isoformat()
    if errors:
        status['dynamic_error'] = '; '.join(errors)
        raise RuntimeError(status['dynamic_error'])


def _finish_cycle(root, status, code):
    try:
        # The adapter independently rejects stale or invalid per-game quotes.
        # One unavailable market must not starve other freshly captured games.
        refresh_dynamic(root, status)
    except Exception as error:
        status.update(state='error', message=str(error))
        code = 1
    if os.environ.get('TREND_FINDAH_AUTO_UPDATE') == '1':
        try:
            from plug_ats_v5_weekly import SCOUT_POLICY, issue_pending
            status['scout_ats'] = issue_pending(root, policy=SCOUT_POLICY)
        except Exception as error:
            status['scout_ats_error'] = type(error).__name__ + ': ' + str(error)
            code = 1
    save_status(root, status)
    return code


def run(root=ROOT, now=None):
    now=now or datetime.now(timezone.utc)
    logs=root/'logs';logs.mkdir(parents=True,exist_ok=True)
    with (logs/'ats_capture.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            print('Collection already running; skipped overlapping run.');return 0
        from plug_dynamic_official import PIPELINE
        status=dict(checked_at_utc=now.isoformat(),source='DraftKings',saved=0,pipeline=PIPELINE)
        code = 0
        try:
            upcoming=upcoming_games(root,now)
            if not upcoming:
                status.update(state='idle',message='No upcoming games in the next eight days.')
                print(status['message'])
                return _finish_cycle(root, status, code)
            try:
                rows=collect(root)
                if not rows:
                    raise RuntimeError('No verified pregame handle observations were retrieved')
            except Exception as primary_error:
                # Only an actual primary collection failure means splits are unavailable.
                # A single missing spread/total is a separate pricing warning.
                status.update(primary_state='unavailable',
                              primary_error=type(primary_error).__name__,
                              splits_available=False)
                from odds_backup import collect as backup
                prices=backup(root)
                missing=missing_prices(root,upcoming,datetime.now(timezone.utc))
                if missing:
                    status['missing_games']=missing
                    raise RuntimeError('Backup is missing verified spreads or totals for upcoming games')
                status.update(state='ok', source='ESPN / DraftKings', saved=len(prices),
                              latest_capture_utc=max(r['captured_at_utc'] for r in prices),
                              message='Backup spreads and totals saved; public betting percentages unavailable.')
                print(status['message'])
                return _finish_cycle(root, status, code)

            # Validated, persisted splits remain available even if one upcoming
            # game has no sportsbook quote. Do not mark the primary unavailable.
            status.update(primary_state='ok', splits_available=True)
            required=missing_markets(root,upcoming,datetime.now(timezone.utc))
            if required:
                from odds_backup import collect as backup
                try:
                    prices=backup(root,required=required)
                    status['backup_saved']=len(prices)
                except (ValueError, RuntimeError, OSError) as backup_error:
                    status['backup_warning']=type(backup_error).__name__+': '+str(backup_error)
                missing=missing_prices(root,upcoming,datetime.now(timezone.utc))
                if missing:
                    status['missing_games']=missing
                    status['market_warning']='Verified prices are unavailable for some upcoming games.'
            report=analyze(root/'ats_handle_snapshots.csv',root/'nfl_games.csv')
            status.update(state='ok',splits_available=True,saved=len(rows),qualifying=report['all']['qualifying'],pending=report['all']['pending'],latest_capture_utc=max(r['captured_at_utc'] for r in rows))
            print(f"Capture complete: {len(rows)} observations saved; {report['all']['qualifying']} latest qualifying games, {report['all']['pending']} pending.")
        except Exception as exc:
            status.update(state='error',message=str(exc))
            print(f'Collection failed: {exc}',file=sys.stderr)
            code = 1
        return _finish_cycle(root, status, code)

if __name__=='__main__':sys.exit(run())
