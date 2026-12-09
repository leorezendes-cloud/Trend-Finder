"""Read-only Weekly/Monthly Plug drafts and owner-only premium preview.

No forecasting, provider requests, newsletter sending, or writes occur here.
The page owner's approval and manual newsletter-send safeguards remain separate.
"""
import csv
import hashlib
import json
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

ET = ZoneInfo('America/New_York')
MAX_PICKS = 8
MAX_TRENDS = 8


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError('Missing timestamp')
    value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if value.tzinfo is None:
        raise ValueError('Timestamp has no timezone')
    return value.astimezone(timezone.utc)


def period_key(frequency, now):
    local = now.astimezone(ET)
    if frequency == 'monthly':
        return local.strftime('%Y-%m')
    # Newsletter issues describe the current Monday-Sunday calendar week.
    # The site's Wednesday 8 AM rollover applies to picks, not email dates.
    year, week, _ = local.isocalendar()
    return f'{year}-W{week:02d}'


def _origin():
    from flask import current_app
    return current_app.config['PUBLIC_ORIGIN'].rstrip('/')


def _event_label(game, kickoff):
    return (f"{game['away_team']} @ {game['home_team']} · "
            f"{kickoff.astimezone(ET).strftime('%a %b %d, %I:%M %p ET')}")


def _side_label(side, quote, market):
    if not side:
        return 'No pick'
    if not quote:
        return side
    if market == 'Spread':
        line = number(quote.get('line_a') if side == quote.get('side_a') else
                      quote.get('line_b') if side == quote.get('side_b') else None)
        return f'{side} {line:+g}' if line is not None else side
    line = number(quote.get('line_a'))
    return f'{side} {line:g}' if line is not None else side


def _expert_newsletter_story(report):
    """Build a compact football-column teaser using only approved Expert prose.

    No AI call, new claims, changed picks, or isolated context-free sentences.
    """
    import re

    def clean(value):
        return ' '.join(re.sub(r'\\[[^\\[\\]\\n]{1,90}\\]', '', str(value or '')).split())

    summary = clean(report.get('summary'))
    sections = report.get('sections') or []
    final = next((clean(section.get('text')) for section in sections
                  if section.get('heading') in ("The Expert’s Final Verdict",
                                                "The Expert's Final Verdict")), '')
    overview = next((clean(section.get('text')) for section in sections
                     if section.get('heading') == 'Matchup Overview'), '')
    # A complete reviewed summary is the most reliable standalone football story.
    editorial = report.get('decision_policy') == 'independent-editorial-v1'
    story = summary if editorial or len(summary) >= 65 else overview
    if not story:
        story = final or clean(report.get('betting_assessment'))
    if not story:
        return 'The Expert’s full matchup breakdown is ready to read.'

    # Avoid repeating a long article in the newsletter. Cut at sentence boundaries.
    sentences = re.split(r'(?<=[.!?])\s+', story)
    excerpt = ''
    for sentence in sentences:
        if excerpt and len(excerpt) + len(sentence) + 1 > 440:
            break
        excerpt = (excerpt + ' ' + sentence).strip()
    if not excerpt:
        excerpt = story

    if editorial:
        return excerpt

    # Preserve the approved football prose. Only append pick status if the
    # excerpt does not already state that market's decision.
    low = excerpt.lower()
    closing = []
    ats = report.get('ats_side')
    total = report.get('total_side')
    if ats and not any(term in low for term in (
            'against the number', 'against the spread', 'laying the',
            'taking the points', 'i like ' + str(ats).lower(),
            'i’m on ' + str(ats).lower())):
        closing.append(f"The Expert likes {ats} against the spread.")
    elif not ats and not any(term in low for term in ('pass on the spread', 'passing on the spread')):
        closing.append("The Expert is passing on the spread.")
    if total and not any(term in low for term in ('on the total', 'over', 'under')):
        closing.append(f"The Expert likes the {total}.")
    elif not total and not any(term in low for term in (
            'on the total', 'total is a pass', 'total, i’d pass', 'total, i would pass')):
        closing.append("The Expert is passing on the total.")
    return excerpt + (' ' + ' '.join(closing) if closing else '')


def _standings_for_feature(root, season, now):
    """Overall regular-season records from saved completed games before draft time.

    Ranks share places on equal winning percentage; no NFL playoff tiebreaker
    or model strength is implied.
    """
    path = Path(root) / 'nfl_games.csv'
    if not path.is_file():
        return {}
    records = {}
    seen = set()
    with path.open(newline='', encoding='utf-8-sig') as stream:
        for row in csv.DictReader(stream):
            if str(row.get('season')) != str(season) or row.get('game_type') != 'REG':
                continue
            teams = (row.get('away_team'), row.get('home_team'))
            if not all(teams):
                continue
            for team in teams:
                records.setdefault(team, [0, 0, 0])
            scores = [number(row.get(k)) for k in ('away_score', 'home_score')]
            try:
                kickoff = datetime.fromisoformat(row['gameday'] + 'T' + row['gametime']).replace(tzinfo=ET)
            except (KeyError, ValueError, TypeError):
                continue
            game_id = row.get('game_id') or (row['gameday'], *teams)
            if None in scores or kickoff >= now or game_id in seen:
                continue
            seen.add(game_id)
            for index, team in enumerate(teams):
                outcome = 2 if scores[0] == scores[1] else (0 if scores[index] > scores[1-index] else 1)
                records[team][outcome] += 1
    result = {}
    for team, (wins, losses, ties) in records.items():
        games = wins + losses + ties
        if games:
            result[team] = {'record': f'{wins}–{losses}–{ties}',
                            'pct': (wins + ties / 2) / games}
    for item in result.values():
        item['rank'] = 1 + sum(other['pct'] > item['pct'] for other in result.values())
    return result


def _feature_record_priority(percentages):
    return (-min(percentages), -sum(percentages))


def _plug_content(now, origin, warnings, max_picks=MAX_PICKS, *, root=None):
    """Newsletter selections come from the same immutable official receipts as The Plug.

    Expert analysis remains independent and must be approved and publicly
    featured; owner-only/premium access never authorizes subscriber publication.
    """
    from pathlib import Path
    try:
        from flask import current_app
        all_free = current_app.config.get('EXPERT_BETA_ALL_FREE', False)
        from expert_beta import store, identity, validate_expert
        from plug_ats_v5_weekly import SCOUT_POLICY, read_week
        from plug_ou_weekly_v3 import read_effective
        archive = store()
        records = archive.records()
        root = Path(root) if root is not None else Path(current_app.root_path)
    except (ImportError, OSError, ValueError, KeyError, TypeError, RuntimeError):
        warnings.append('Published Plug records are unavailable; no predictions were invented.')
        return [], [], []

    by_game = {}
    expert_by_game = {}
    for record in records:
        game = record['scout']['game']
        kickoff = timestamp(game['kickoff_utc'])
        if not now < kickoff <= now + timedelta(days=7):
            continue
        # Published Expert reviews are separate immutable records (usually kind
        # 'development'), not production imports. Never treat them as the
        # authoritative Scout/Plug receipt for newsletter picks.
        if record.get('expert') is not None:
            expert_by_game.setdefault(game['game_id'], []).append(record)
        if record.get('kind') in ('production_import', 'prospective'):
            by_game.setdefault(game['game_id'], []).append(record)

    picks, expert = [], []
    for game_id, group in by_game.items():
        group.sort(key=lambda r: (r.get('generated_at', ''), r['version']), reverse=True)
        # Prefer the production seal for which a publicly featured,
        # approved Expert version actually exists. The latest imported seal
        # may differ from the seal attached to an immutable Expert review.
        game = group[0]['scout']['game']
        featured = set()
        if not all_free:
            try:
                featured = set(archive.featured(int(game['season']), int(game['week'])))
            except (OSError, ValueError, TypeError):
                warnings.append('Featured Expert configuration needs review.')
        published_candidates = sorted(expert_by_game.get(game_id, []),
                                      key=lambda r: (r.get('generated_at', ''), r['version']),
                                      reverse=True)
        matching = next((
            source for source in group
            if any(candidate['scout'] == source['scout']
                   and candidate.get('expert', {}).get('review_status') == 'approved'
                   and (all_free or identity(candidate['scout']) in featured)
                   for candidate in published_candidates)
        ), None)
        record = matching or group[0]
        game = record['scout']['game']
        kickoff = timestamp(game['kickoff_utc'])
        # Plug receipt eligibility is independent of a reviewed, publicly
        # featured Expert report. Never present an unverified Plug wager, but
        # do not suppress a separately approved Expert analysis either.
        # Match the public Plug dashboard: Scout-stats Follow/Fade ATS and
        # the separately published O/U shortlist. Independent dynamic v5
        # research must not replace these public-facing selections.
        plug_verified = True
        try:
            weekly = read_week(int(game['season']), int(game['week']),
                               policy=SCOUT_POLICY)
            ats = next((row for row in weekly['games']
                        if row['game_id'] == game_id), None) if weekly else None
            ou = read_effective(root, game_id)
        except (OSError, ValueError, KeyError, TypeError):
            warnings.append('One public Plug receipt could not be validated; Plug picks omitted.')
            plug_verified = False
            ats = ou = None
        if not plug_verified and matching is None:
            continue
        ats_available = plug_verified and ats is not None
        ou_available = (plug_verified and ou is not None
                        and ou.get('selection_status') != 'awaiting_weekly_selection')
        ats_selected = bool(ats and ats.get('selected'))
        ou_selected = bool(ou and ou.get('selected'))
        plug_selected = ats_selected or ou_selected
        ats_side = ats.get('side') if ats_selected else None
        ou_side = ou.get('side') if ou_selected else None
        if ats_side and ats_side not in (game['away_team'], game['home_team']):
            warnings.append('One ATS receipt has an invalid team side.')
            continue
        if ou_side and ou_side not in ('Over', 'Under'):
            warnings.append('One O/U receipt has an invalid side.')
            continue
        spread_line = number(ats.get('away_line')) if ats_selected else None
        if ats_selected and spread_line is None:
            warnings.append('One ATS receipt has no valid published line.')
            continue
        ats_line = (spread_line if ats_side == game['away_team'] else -spread_line) if ats_selected else None
        ou_line = number(ou.get('market_total')) if ou_selected else None
        if ou_selected and ou_line is None:
            warnings.append('One O/U receipt has no valid published line.')
            continue
        # An unavailable receipt is not a public pick or a newsletter headline.
        ats_text = (f'{ats_side} {ats_line:+g}' if ats_selected else
                    'Stay Away' if ats_available else 'No pick')
        ou_text = (f'{ou_side} {ou_line:g}' if ou_selected else
                   'Stay Away' if ou_available else 'No pick')
        url = (f"{origin}/the-plug/{int(game['season'])}/"
               f"{int(game['week'])}/{game['away_team']}-{game['home_team']}")
        label = _event_label(game, kickoff)
        # A publicly featured, approved Expert report is eligible even when
        # Plug ATS and O/U receipts both say Stay Away. Other games still
        # require a real selected Plug wager to appear in newsletter picks.
        expert_before = len(expert)
        for candidate in published_candidates:
            # Keep the Expert report tied to precisely this displayed Scout seal.
            # Do not leak reports from another model version or a private game.
            if candidate['scout'] != record['scout']:
                continue
            report = candidate.get('expert') or {}
            if report.get('review_status') != 'approved' or (not all_free and identity(candidate['scout']) not in featured):
                continue
            try:
                validate_expert(report, candidate['scout'])
            except (ValueError, KeyError, TypeError, AttributeError):
                warnings.append('An Expert report failed published-review validation.')
                continue
            summary = _expert_newsletter_story(report)
            expert_text = (f"ATS: {report.get('ats_side') or 'No pick'}"
                           f" · Total: {report.get('total_side') or 'No pick'}")
            expert.append((kickoff, f'{label}\n{expert_text}\n{summary}\n{url}'))
            break
        if plug_selected or len(expert) > expert_before:
            picks.append((kickoff, f'{label}\nATS: {ats_text} · Total: {ou_text}\n{url}', record['version']))

    picks.sort(key=lambda pair: pair[0])
    # Prefer a matchup where both teams have strong overall records. Compare
    # the weaker team's win percentage first, then the pair's combined record.
    standings_cache = {}
    def featured_order(pair):
        parts = pair[1].splitlines()[-1].rstrip('/').split('/')
        try:
            season = int(parts[-3])
            away, home = parts[-1].split('-')
        except (ValueError, IndexError):
            return (1, 0, 0, pair[0], pair[1])
        if season not in standings_cache:
            standings_cache[season] = _standings_for_feature(root, season, now)
        standings = standings_cache[season]
        teams = [standings.get(away), standings.get(home)]
        if not all(teams):
            return (1, 0, 0, pair[0], pair[1])
        percentages = [team['pct'] for team in teams]
        return (0, *_feature_record_priority(percentages), pair[0], pair[1])
    expert.sort(key=featured_order)
    def standings_label(text):
        parts = text.splitlines()[-1].rstrip('/').split('/')
        try:
            season = int(parts[-3])
            away, home = parts[-1].split('-')
        except (ValueError, IndexError):
            return text
        standings = standings_cache.get(season, {})
        if away not in standings or home not in standings:
            return text
        lines = text.splitlines()
        lines[0] += (' · Overall record rank: '
                     + ' / '.join(f"{team} #{standings[team]['rank']} ({standings[team]['record']})"
                                  for team in (away, home)))
        return '\n'.join(lines)
    picks = [(kickoff, standings_label(text), version) for kickoff, text, version in picks]
    selected = picks if max_picks is None else picks[:max_picks]
    return [text for _, text, _ in selected], [text for _, text in expert], [version for _, _, version in selected]


# Newsletter copy is deliberately separate from the site Hot Trends data model.
# Source outcome/streak/evidence remain untouched; this only narrates them.
_NEWSLETTER_TEAMS = {
    line.split(':', 1)[0]: line.split(':', 1)[1]
    for line in """
ARI:Arizona Cardinals
ATL:Atlanta Falcons
BAL:Baltimore Ravens
BUF:Buffalo Bills
CAR:Carolina Panthers
CHI:Chicago Bears
CIN:Cincinnati Bengals
CLE:Cleveland Browns
DAL:Dallas Cowboys
DEN:Denver Broncos
DET:Detroit Lions
GB:Green Bay Packers
HOU:Houston Texans
IND:Indianapolis Colts
JAX:Jacksonville Jaguars
KC:Kansas City Chiefs
LA:Los Angeles Rams
LAR:Los Angeles Rams
LAC:Los Angeles Chargers
LV:Las Vegas Raiders
MIA:Miami Dolphins
MIN:Minnesota Vikings
NE:New England Patriots
NO:New Orleans Saints
NYG:New York Giants
NYJ:New York Jets
PHI:Philadelphia Eagles
PIT:Pittsburgh Steelers
SEA:Seattle Seahawks
SF:San Francisco 49ers
TB:Tampa Bay Buccaneers
TEN:Tennessee Titans
WAS:Washington Commanders""".splitlines() if ':' in line
}


def _trend_copy(trend):
    """Plain-language headline and description grounded in stored outcomes."""
    title = str(trend['title'])
    subject = title.rsplit(' — ', 1)[0]
    kind = trend['kind']
    outcome = trend['outcome']
    streak = int(trend.get('streak') or 0)
    hits = int(trend.get('wins') or 0)
    sample = int(trend.get('sample') or 0)
    label = 'SU' if kind == 'su' else 'ATS' if kind == 'ats' else 'O/U'
    scope = trend.get('scope')
    name = _NEWSLETTER_TEAMS.get(subject, subject)
    long_streak = streak >= 5
    count = streak if long_streak else hits
    if kind == 'su':
        noun = 'Wins' if outcome == 'Win' else 'Losses'
    elif kind == 'ats':
        noun = 'Covers' if outcome == 'Cover' else 'Non-Covers'
    else:
        noun = 'Overs' if outcome == 'Over' else 'Unders'
    result = (f'{count} Straight {noun}' if long_streak
              else f'{hits} of Last {sample} {noun}')
    heading = f'{subject} — {label}: {result}'

    if kind == 'su':
        action = 'won' if outcome == 'Win' else 'lost'
        verb_phrase = f'has {action} {count} consecutive games outright' if long_streak else f'has {action} {hits} of its last {sample} games outright'
    elif kind == 'ats':
        action = 'covered the spread' if outcome == 'Cover' else 'failed to cover the spread'
        verb_phrase = f'has {action} in {count} consecutive games' if long_streak else f'has {action} in {hits} of its last {sample} games'
    else:
        action = 'gone over' if outcome == 'Over' else 'gone under'
        verb_phrase = f'has {action} the total in {count} consecutive games' if long_streak else f'has {action} the total in {hits} of its last {sample} games'

    if scope == 'team':
        if kind == 'total':
            subject_text = f'Games involving the {name} '
            detail = subject_text + verb_phrase.replace('has ', 'have ', 1) + '.'
        else:
            detail = f'The {name} {verb_phrase.replace("has ", "have ", 1)}.'
    elif scope == 'qb':
        if kind == 'su':
            action = 'won' if outcome == 'Win' else 'lost'
            detail = (f'{name} has {action} {count} straight starts.' if long_streak
                      else f'{name} has {action} {hits} of his last {sample} starts.')
        elif kind == 'ats':
            detail = f'{name} {verb_phrase.replace("games", "starts")}.'
        else:
            detail = f'{name} {verb_phrase}.'
    else:
        # Situational subjects can include location and favorite/underdog filters.
        label_text = subject.lower()
        location = 'home ' if 'home ' in label_text else 'away ' if 'away ' in label_text else ''
        timing = 'primetime' if label_text.startswith('primetime') else ('non-primetime' if label_text.startswith('non-primetime') else '')
        if 'underdog' in label_text or 'favorite' in label_text:
            role = 'underdogs' if 'underdog' in label_text else 'favorites'
            qualifier = ' '.join(x for x in (location.strip(), timing) if x)
            subset = f'{qualifier} {role}'.strip().capitalize()
            # Better grammar for plural situations.
            if outcome == 'Cover':
                action = 'have covered the spread'
            else:
                action = 'have failed to cover the spread'
            detail = (f'{subset} {action} in {count} straight games.' if long_streak
                      else f'{subset} {action} in {hits} of their last {sample} games.')
        else:
            games_name = (timing.capitalize() + ' games') if timing else 'These games'
            action = 'have gone over' if outcome == 'Over' else 'have gone under'
            detail = (f'{games_name} {action} the total in {count} straight games.' if long_streak
                      else f'{games_name} {action} the total in {hits} of the last {sample} games.')
    if trend.get('spans_seasons') and scope in ('team', 'qb'):
        detail += ' The streak spans multiple seasons.' if long_streak else ''
    return heading, detail


def _weekly_featured_pick(picks, experts, versions, warnings):
    """Pick one approved/public featured Expert matchup, with its matching Scout snapshot.

    No claim of highest confidence is made: the existing public featured list has
    no audited common ranking score. Eligible reports are ordered by overall regular-season record, then kickoff;
    the owner can edit the draft before approval.
    """
    indexed = {}
    for i, block in enumerate(picks):
        lines = [part.strip() for part in block.splitlines() if part.strip()]
        if len(lines) >= 3 and lines[-1].startswith(('https://', 'http://')):
            indexed[lines[-1]] = (lines, versions[i] if i < len(versions) else None)
    for block in experts:
        lines = [part.strip() for part in block.splitlines() if part.strip()]
        if len(lines) < 4 or lines[-1] not in indexed:
            continue
        scout, version = indexed[lines[-1]]
        # Never headline a featured Expert game with no actual Plug selection.
        if not any(part.startswith('ATS: ') and
                   (part.split('ATS: ', 1)[1].split(' · Total:', 1)[0] not in ('Stay Away', 'No pick')
                    or (' · Total: ' in part and
                        part.split(' · Total: ', 1)[1] not in ('Stay Away', 'No pick')))
                   for part in scout):
            continue
        # These are Plug receipt selections, not Scout model forecasts.
        # Label the independently approved Expert opinion separately.
        featured = '\n'.join([
            scout[0],
            'Plug: ' + scout[1],
            'Expert: ' + lines[1],
            "The Expert's Take: " + ' '.join(lines[2:-1]),
            lines[-1],
        ])
        return featured, [version] if version else []
    warnings.append('No approved publicly featured Expert pick matched an eligible saved Scout pick; Expert analysis remains pending.')
    # Never hide legitimately published Plug selections simply because the
    # separately approved Expert report has not become available yet.
    selected = [(block, versions[i] if i < len(versions) else None)
                for i, block in enumerate(picks)
                if any(line.startswith('ATS: ') and
                       (line.split('ATS: ', 1)[1].split(' · Total:', 1)[0] not in ('Stay Away', 'No pick')
                        or (' · Total: ' in line and
                            line.split(' · Total: ', 1)[1] not in ('Stay Away', 'No pick')))
                       for line in block.splitlines())]
    if selected:
        return '\n\n'.join(block for block, _ in selected), [v for _, v in selected if v]
    return 'No published Plug selections are available for this week yet.', []


def _trends_content(origin, warnings, limit=MAX_TRENDS):
    try:
        from active_trends import load_highlights
        trends = load_highlights()
        # A QB's identical straight-up streak and his team's streak should
        # not occupy two newsletter slots. Prefer the team headline.
        chosen = []
        for trend in trends:
            if (trend.get('kind') == 'su' and trend.get('outcome') == 'Win'
                    and trend.get('scope') in ('team', 'qb')):
                games = tuple(item.get('game_id') for item in
                              trend.get('evidence', [])[:trend.get('streak', 0)])
                duplicate = next((i for i, prior in enumerate(chosen)
                                  if prior.get('kind') == 'su'
                                  and prior.get('outcome') == 'Win'
                                  and prior.get('scope') != trend.get('scope')
                                  and tuple(item.get('game_id') for item in
                                            prior.get('evidence', [])[:prior.get('streak', 0)]) == games
                                  and len(games) >= 5), None)
                if duplicate is not None:
                    if trend['scope'] == 'team':
                        chosen[duplicate] = trend
                    continue
            # Favorite covers and opposing underdog non-covers describe
            # exactly the same ATS outcomes when the underlying games match.
            if (trend.get('kind') == 'ats'
                    and trend.get('scope') == 'situational'
                    and trend.get('outcome') in ('Cover', 'Loss')):
                params = trend.get('params') or {}
                role = params.get('research_role')
                location = params.get('research_location')
                opposite = {'favorite': 'underdog', 'underdog': 'favorite'}
                opposite_location = {'home': 'away', 'away': 'home'}
                if role in opposite and location in opposite_location:
                    evidence = tuple((e.get('game_id'), e.get('result'))
                                     for e in trend.get('evidence', [])[:7])
                    duplicate = None
                    for i, prior in enumerate(chosen):
                        pp = prior.get('params') or {}
                        pe = tuple((e.get('game_id'), e.get('result'))
                                   for e in prior.get('evidence', [])[:7])
                        if (prior.get('kind') == 'ats'
                                and prior.get('scope') == 'situational'
                                and prior.get('outcome') != trend['outcome']
                                and pp.get('research_role') == opposite[role]
                                and pp.get('research_location') == opposite_location[location]
                                and pp.get('primetime') == params.get('primetime')
                                and len(evidence) == 7 and len(pe) == 7
                                and all(a[0] == b[0] and
                                        {a[1], b[1]} == {'Cover', 'Loss'}
                                        for a, b in zip(evidence, pe))):
                            duplicate = i
                            break
                    if duplicate is not None:
                        if role == 'favorite':
                            chosen[duplicate] = trend
                        continue
            chosen.append(trend)
        trends = chosen[:limit]
    except (ImportError, OSError, ValueError, KeyError, TypeError, RuntimeError):
        warnings.append('Hot Right Now highlights were unavailable; no trends were invented.')
        return [], []
    output, identities = [], []
    for trend in trends:
        if trend.get('outcome') not in ('Cover', 'Win', 'Loss', 'Over', 'Under') or not trend.get('params'):
            warnings.append('One featured trend was skipped because its evidence link was unavailable.')
            continue
        heading, detail = _trend_copy(trend)
        query = urlencode(trend['params'])
        link = origin + '/trend-finder?' + query + '#matching-games'
        output.append(f'{heading}\n{detail}\n{link}')
        identities.append({'title': trend['title'], 'latest_id': trend.get('latest_id')})
    return output, identities


def _matchups(root, now, origin, sources, warnings, *, days=7, active_only=True,
              max_games=8, editorial=False):
    """Select a compact, diverse viewing guide without inventing viewing figures.

    Relevance is an editorial heuristic from the saved current-season standings,
    divisional matchups, and the scheduled broadcast window. It is NOT based on
    measured TV ratings or conjectured player availability.
    """
    def read(path):
        raw = path.read_bytes()
        sources[str(path.relative_to(root))] = hashlib.sha256(raw).hexdigest()
        return raw.decode('utf-8-sig')

    schedule = root / 'nfl_games.csv'
    rows = list(csv.DictReader(read(schedule).splitlines())) if schedule.exists() else []
    if not rows:
        warnings.append('No saved schedule was available for the matchup roundup.')
        return []

    current = None
    if active_only:
        from site_week import active_week
        current = active_week(rows, now)
    has_week = any(row.get('season') and row.get('week') for row in rows)
    upcoming = []
    for row in rows:
        if row.get('away_score') not in (None, '') or row.get('home_score') not in (None, ''):
            continue
        try:
            kickoff = (datetime.fromisoformat(row['gameday'] + 'T' + row['gametime'])
                       .replace(tzinfo=ET).astimezone(timezone.utc))
            if active_only and has_week and (int(row.get('season') or 0), int(row.get('week') or 0)) != current:
                continue
            if not all(row.get(key) for key in ('game_id', 'away_team', 'home_team')):
                continue
        except (KeyError, ValueError, TypeError):
            continue
        if now < kickoff <= now + timedelta(days=days):
            upcoming.append((kickoff, row))
    upcoming.sort(key=lambda item: (item[0], item[1]['game_id']))

    if not editorial:
        return [_event_label(row, kickoff) + '\n' + origin + '/matchup/' + row['game_id']
                for kickoff, row in upcoming[:max_games]]

    # Known NFL divisions; used only to recognize actual divisional pairings.
    divisions = {
        'BUF':'AFC East','MIA':'AFC East','NE':'AFC East','NYJ':'AFC East',
        'BAL':'AFC North','CIN':'AFC North','CLE':'AFC North','PIT':'AFC North',
        'HOU':'AFC South','IND':'AFC South','JAX':'AFC South','TEN':'AFC South',
        'DEN':'AFC West','KC':'AFC West','LAC':'AFC West','LV':'AFC West',
        'DAL':'NFC East','NYG':'NFC East','PHI':'NFC East','WAS':'NFC East',
        'CHI':'NFC North','DET':'NFC North','GB':'NFC North','MIN':'NFC North',
        'ATL':'NFC South','CAR':'NFC South','NO':'NFC South','TB':'NFC South',
        'ARI':'NFC West','LA':'NFC West','LAR':'NFC West','SF':'NFC West','SEA':'NFC West',
    }

    def time_window(kickoff):
        local = kickoff.astimezone(ET)
        weekday, hour = local.weekday(), local.hour
        if weekday == 3:
            return 'Thursday night' if hour >= 17 else 'Thursday'
        if weekday == 0:
            return 'Monday night' if hour >= 17 else 'Monday'
        if weekday == 6:
            if hour < 12:
                return 'Sunday morning'
            if hour < 16:
                return 'Sunday early'
            if hour < 19:
                return 'Sunday late'
            return 'Sunday night'
        if weekday == 5:
            return 'Saturday'
        return local.strftime('%A')

    # Use only finished games from the same scheduled season that were completed
    # before this draft was generated; no future data or in-progress scores.
    seasons = {str(row.get('season')) for _, row in upcoming if row.get('season')}
    results, seen = {}, set()
    for row in rows:
        if seasons and str(row.get('season')) not in seasons:
            continue
        game_id = row.get('game_id')
        if not game_id or game_id in seen:
            continue
        try:
            away, home = row['away_team'], row['home_team']
            a, h = number(row.get('away_score')), number(row.get('home_score'))
            played = (datetime.fromisoformat(row['gameday'] + 'T' + row['gametime'])
                      .replace(tzinfo=ET).astimezone(timezone.utc))
        except (KeyError, ValueError, TypeError):
            continue
        if None in (a, h) or min(a, h) < 0 or played + timedelta(hours=6) > now:
            continue
        seen.add(game_id)
        for team, points, against in ((away, a, h), (home, h, a)):
            stats = results.setdefault(team, {'W':0,'L':0,'T':0})
            key = 'W' if points > against else 'L' if points < against else 'T'
            stats[key] += 1

    def record(team):
        rec = results.get(team)
        if not rec:
            return None
        n = sum(rec.values())
        return (rec['W'], rec['L'], rec['T'], (rec['W'] + rec['T']/2) / n) if n else None

    def relevance(item):
        _kickoff, row = item
        away, home = row['away_team'], row['home_team']
        a, h = record(away), record(home)
        rivalry = divisions.get(away) is not None and divisions.get(away) == divisions.get(home)
        score = 32 if rivalry else 0
        if a and h:
            score += 2 * (a[0] + h[0])
            score += 12 if a[3] > .5 and h[3] > .5 else 0
            score += max(0, 8 - 16 * abs(a[3] - h[3]))
        elif a or h:
            score += 2 * (a or h)[0]
        # Do not invent TV ratings. Ties break by earlier kickoff and game ID.
        return score

    best_by_window = {}
    for item in upcoming:
        window = time_window(item[0])
        earlier = best_by_window.get(window)
        if earlier is None or relevance(item) > relevance(earlier):
            best_by_window[window] = item

    # Guarantee diverse kickoff windows first. If >5 windows remain, prioritize
    # national primetime and the major Sunday windows, then the strong matchups.
    priority = {'Thursday night':7, 'Sunday night':7, 'Monday night':7,
                'Sunday late':6, 'Sunday early':6, 'Sunday morning':5,
                'Saturday':4, 'Thursday':3, 'Monday':3}
    selected = sorted(best_by_window.values(), key=lambda item:
                      (-priority.get(time_window(item[0]), 2),
                       -relevance(item), item[0], item[1]['game_id']))[:max_games]
    # Thanksgiving 2026 edition: feature all saved holiday games, then
    # Sunday/Monday highlights, without altering the normal site schedule.
    if editorial and now.astimezone(ET).date() >= datetime(2026, 11, 23).date() and now.astimezone(ET).date() <= datetime(2026, 11, 27).date():
        holiday = [item for item in upcoming
                   if item[0].astimezone(ET).date() in
                   (datetime(2026, 11, 26).date(), datetime(2026, 11, 27).date())]
        remaining = [item for item in selected if item not in holiday]
        selected = holiday + remaining[:max(0, max_games - len(holiday))]
    selected.sort(key=lambda item: (item[0], item[1]['game_id']))

    output = []
    for kickoff, row in selected:
        away, home = row['away_team'], row['home_team']
        window = time_window(kickoff)
        local = kickoff.astimezone(ET)
        ar, hr = record(away), record(home)
        def short_record(rec):
            if rec is None:
                return ''
            return f' ({rec[0]}–{rec[1]}' + (f'–{rec[2]}' if rec[2] else '') + ')'
        away_name = _NEWSLETTER_TEAMS.get(away, away)
        home_name = _NEWSLETTER_TEAMS.get(home, home)
        rivalry = divisions.get(away) is not None and divisions.get(away) == divisions.get(home)
        # Broadcast-led, fact-grounded newsletter descriptions.
        cities = {
            'ARI':'Glendale', 'ATL':'Atlanta', 'BAL':'Baltimore',
            'BUF':'Buffalo', 'CAR':'Charlotte', 'CHI':'Chicago',
            'CIN':'Cincinnati', 'CLE':'Cleveland', 'DAL':'Dallas',
            'DEN':'Denver', 'DET':'Detroit', 'GB':'Green Bay',
            'HOU':'Houston', 'IND':'Indianapolis', 'JAX':'Jacksonville',
            'KC':'Kansas City', 'LA':'Los Angeles', 'LAR':'Los Angeles',
            'LAC':'Los Angeles', 'LV':'Las Vegas', 'MIA':'Miami',
            'MIN':'Minneapolis', 'NE':'Foxborough', 'NO':'New Orleans',
            'NYG':'New York', 'NYJ':'New York', 'PHI':'Philadelphia',
            'PIT':'Pittsburgh', 'SEA':'Seattle', 'SF':'San Francisco',
            'TB':'Tampa', 'TEN':'Nashville', 'WAS':'Washington'
        }
        neutral = any(
            str(row.get(key) or '').strip().lower() in
            ('yes', 'true', '1', 'neutral')
            for key in ('neutral_site', 'is_neutral', 'neutral', 'location')
        )
        city = None if neutral else cities.get(home)

        away_display = away_name + short_record(ar)
        home_display = home_name + short_record(hr)
        away_conf = (divisions.get(away) or '').split(' ')[0]
        home_conf = (divisions.get(home) or '').split(' ')[0]

        if rivalry:
            angle = f'an {divisions[away]} divisional showdown'
        elif away_conf and home_conf and away_conf != home_conf:
            angle = 'an interconference showdown'
        elif away_conf and away_conf == home_conf:
            angle = f'an {away_conf} matchup'
        else:
            angle = 'a featured NFL matchup'

        broadcast = {
            'Thursday night': ('THURSDAY NIGHT FOOTBALL',
                               'Thursday Night Football heads to'),
            'Sunday night': ('SUNDAY NIGHT FOOTBALL',
                             'Sunday Night Football takes center stage in'),
            'Monday night': ('MONDAY NIGHT FOOTBALL',
                             'Monday Night Football closes the week in')
        }
        if window in broadcast:
            label, opening = broadcast[window]
            if city:
                description = (
                    f'{opening} {city} as the {away_display} '
                    f'visit the {home_display} for {angle}.'
                )
            else:
                description = (
                    f'{label.title()} features the {away_display} '
                    f'against the {home_display} for {angle}.'
                )
        elif rivalry:
            location = f'in {city}' if city else 'on the schedule'
            description = (
                f'{divisions[away]} rivals meet {location} as the '
                f'{away_display} visit the {home_display}.'
            )
        elif ar and hr and ar[3] > .5 and hr[3] > .5:
            location = f'in {city}' if city else 'this week'
            description = (
                f'Two teams with winning records meet {location} as the '
                f'{away_display} face the {home_display}.'
            )
        else:
            description = (
                f'The {away_display} visit the {home_display} '
                f'for {angle}.'
            )

        heading_label = broadcast[window][0] if window in broadcast else window.upper()
        heading = f'{heading_label} · {away} at {home}'
        when = (f"{local.strftime('%a, %b')} {local.day} · "
                f"{(local.hour % 12) or 12}:{local.minute:02d} "
                f"{'AM' if local.hour < 12 else 'PM'} ET")
        output.append(heading + '\n' + when + '\n' + description +
                      '\n' + origin + '/matchup/' + row['game_id'])
    return output


def completed_month_games(root, now, sources=None, *, report_month=None):
    """Saved, completed month-to-date scores as of an aware UTC timestamp.

    Reused by the email digest and its linked public archive so the count,
    deduplication, and six-hour completion cutoff always agree.
    """
    root = Path(root)
    schedule = root / 'nfl_games.csv'
    if not schedule.exists():
        return []
    raw = schedule.read_bytes()
    if sources is not None:
        sources[str(schedule.relative_to(root))] = hashlib.sha256(raw).hexdigest()
    rows = csv.DictReader(raw.decode('utf-8-sig').splitlines())
    local = now.astimezone(ET)
    first = (datetime.strptime(report_month, '%Y-%m').date() if report_month
             else local.date().replace(day=1))
    next_first = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    completed, ids = [], set()
    for row in rows:
        try:
            gameday = datetime.strptime(row['gameday'], '%Y-%m-%d').date()
            if not (first <= gameday < next_first and gameday <= local.date()):
                continue
            home = number(row.get('home_score'))
            away = number(row.get('away_score'))
            if None in (home, away) or home < 0 or away < 0:
                continue
            game_id = row['game_id']
            if game_id in ids or not all(row.get(k) for k in ('away_team', 'home_team', 'gametime')):
                continue
            kickoff = (datetime.fromisoformat(row['gameday'] + 'T' + row['gametime'])
                       .replace(tzinfo=ET).astimezone(timezone.utc))
            # An in-progress game may have scores; never label it completed.
            if kickoff + timedelta(hours=6) > now:
                continue
            ids.add(game_id)
            completed.append((gameday, row, away, home))
        except (KeyError, ValueError, TypeError):
            continue
    completed.sort(key=lambda item: (item[0], item[1]['game_id']), reverse=True)
    return completed


def _monthly_recap(root, now, origin, sources, warnings, *, report_month=None):
    """Month-to-date recorded NFL scores, never fabricated Scout grading."""
    root = Path(root)
    if not (root / 'nfl_games.csv').exists():
        warnings.append('No saved NFL schedule for the monthly recap.')
        return 'No verified results available for this month.'

    local = now.astimezone(ET)
    first = (datetime.strptime(report_month, '%Y-%m').date() if report_month
             else local.date().replace(day=1))
    completed = completed_month_games(root, now, sources, report_month=report_month)
    if not completed:
        warnings.append('No verified completed games for the selected month.')
        return f"{first.strftime('%B %Y')} — no completed games in the saved results yet."

    # Match the full-results link to the exact generated-at time, not a live
    # month view that would later contradict the number printed in this email.
    archive = (f"{origin}/newsletter/results/{first.year}/{first.month}"
               f"?at={int(now.timestamp())}")
    next_first = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    through = min(local.date(), next_first - timedelta(days=1))
    lines = []

    # Rank only verified completed games. Final scores establish closeness
    # and total scoring, not overtime, comebacks, or late-game heroics.
    def excitement(item):
        _, _, away, home = item
        margin = abs(away - home)
        total = away + home
        return max(0, 46 - 4 * margin) + 0.6 * min(total, 100)

    def qualifies(item):
        _, _, away, home = item
        margin = abs(away - home)
        total = away + home
        return margin <= 8 or (total >= 70 and margin <= 17)

    featured = [item for item in completed if qualifies(item)]
    featured.sort(
        key=lambda item: (
            -excitement(item),
            abs(item[2] - item[3]),
            -(item[2] + item[3]),
            -item[0].toordinal(),
            item[1]['game_id']
        )
    )

    for rank, (gameday, row, away, home) in enumerate(featured[:4], 1):
        margin = abs(away - home)
        total = away + home

        away_name = _NEWSLETTER_TEAMS.get(row['away_team'], row['away_team'])
        home_name = _NEWSLETTER_TEAMS.get(row['home_team'], row['home_team'])
        winner = away_name if away > home else home_name
        loser = home_name if away > home else away_name
        winner_score, loser_score = max(away, home), min(away, home)
        if margin == 0:
            detail = (f'Neither {away_name} nor {home_name} could break the deadlock '
                      f'in a {away:g}–{home:g} tie.')
        elif total >= 65 and margin <= 8:
            detail = (f'{winner} edged {loser} {winner_score:g}–{loser_score:g} '
                      f'in a {total:g}-point shootout.')
        elif margin <= 3:
            detail = (f'{winner} narrowly beat {loser} {winner_score:g}–{loser_score:g} '
                      f'in one of the month’s closest finishes.')
        elif margin <= 8:
            detail = (f'{winner} got past {loser} {winner_score:g}–{loser_score:g} '
                      f'in a one-possession game.')
        else:
            detail = (f'{winner} beat {loser} {winner_score:g}–{loser_score:g} '
                      f'as the teams combined for {total:g} points.')

        prefix = "TOP GAME · " if rank == 1 else ""
        heading = (
            f"{prefix}{gameday.strftime('%b %d')}: "
            f"{row['away_team']} {away:g} – "
            f"{row['home_team']} {home:g}"
        )
        lines.append(
            heading + '\n' + detail + '\n' +
            origin + '/matchup/' + row['game_id']
        )

    if not featured:
        lines.append(
            "No qualifying close or high-scoring finishes "
            "have been recorded yet this month."
        )

    # Place the full monthly results after the highlighted matchups.
    lines.append(
        f"{first.strftime('%B %Y')} · {len(completed)} completed NFL games "
        f"recorded through {through.strftime('%b %d')}.\n{archive}"
    )

    return '\n\n'.join(lines)



def _bad_beats_content(root, now, origin, warnings, *, report_month=None):
    """Read documented Case Files only; never collect odds or create snapshots.

    Weekly: latest case within the preceding seven local dates.
    Monthly: one documented bad beat from the selected reporting month.
    Empty months/weeks do not create placeholder betting claims.
    """
    index = Path(root) / 'research' / 'investigations' / 'index.json'
    try:
        cases = json.loads(index.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        warnings.append('Bad Beat case index unavailable; editorial section omitted.')
        return ''
    local_date = now.astimezone(ET).date()
    if report_month:
        try:
            year, month = map(int, report_month.split('-'))
            if not 1 <= month <= 12:
                return ''
        except (ValueError, AttributeError):
            return ''
    else:
        year, month = local_date.year, local_date.month

    eligible = []
    for case in cases:
        if 'bad-beats' not in case.get('categories', ()) or case.get('evidence') != 'Documented':
            continue
        slug = case.get('slug')
        if not isinstance(slug, str) or not slug or any(
                char not in 'abcdefghijklmnopqrstuvwxyz0123456789-' for char in slug):
            continue
        try:
            case_date = datetime.strptime(case['date'], '%Y-%m-%d').date()
        except (KeyError, TypeError, ValueError):
            continue
        if case_date > local_date:
            continue
        if report_month is not None:
            if (case_date.year, case_date.month) != (year, month):
                continue
        elif not 0 <= (local_date - case_date).days <= 7:
            continue
        eligible.append((case_date, case))
    # Editorial featured status and recency are transparent ordering criteria;
    # do not pretend to score bad-beat severity from final scores alone.
    eligible.sort(key=lambda pair: (bool(pair[1].get('featured')), pair[0], pair[1]['slug']), reverse=True)
    limit = 1
    return '\n\n'.join(
        f"{case['title'].replace('Bad Beat of the Week:', 'Bad Beat of the Month:', 1) if report_month is not None else case['title']}\n{case['summary']}\n{origin}/conspiracy-dungeon/investigations/{case['slug']}"
        for _, case in eligible[:limit]
        if case.get('title') and case.get('summary')
    )


def _weekly_case_spotlight(root, now, origin, warnings):
    """One documented recent Case File, favoring editorial featured status."""
    index = Path(root) / 'research' / 'investigations' / 'index.json'
    try:
        cases = json.loads(index.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        warnings.append('Case Files index unavailable; weekly spotlight omitted.')
        return ''
    local_date = now.astimezone(ET).date()
    eligible = []
    for case in cases:
        if case.get('evidence') != 'Documented':
            continue
        slug = case.get('slug')
        if not isinstance(slug, str) or not slug or any(
                char not in 'abcdefghijklmnopqrstuvwxyz0123456789-' for char in slug):
            continue
        try:
            case_date = datetime.strptime(case['date'], '%Y-%m-%d').date()
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= (local_date - case_date).days <= 7 and case.get('title') and case.get('summary'):
            eligible.append((case_date, case))
    eligible.sort(key=lambda pair: (bool(pair[1].get('featured')), pair[0], pair[1]['slug']), reverse=True)
    if not eligible:
        return ''
    case = eligible[0][1]
    return f"{case['title']}\n{case['summary']}\n{origin}/conspiracy-dungeon/investigations/{case['slug']}"


def build_draft(root, now, frequency='weekly', *, premium=False, report_month=None):
    """Compose reviewable public issues; premium=True is preview-only.

    Sending code calls only the default (free) edition. There are no premium
    recipient entitlements or premium delivery registrations here.
    """
    root = Path(root)
    if now.tzinfo is None:
        raise ValueError('Newsletter draft generation requires an aware timestamp')
    if (frequency not in ('weekly', 'monthly') or
            (premium and frequency != 'weekly') or
            (report_month is not None and frequency != 'monthly')):
        raise ValueError('Unsupported newsletter edition')
    now = now.astimezone(timezone.utc)
    sources, warnings = {}, []
    origin = _origin()
    # Keep the monthly digest's eight-trend archive coverage; weekly is shorter.
    trends, trend_ids = _trends_content(origin, warnings, limit=5 if frequency == 'weekly' else MAX_TRENDS)

    if frequency == 'monthly':
        recap = _monthly_recap(root, now, origin, sources, warnings,
                               report_month=report_month)
        matchups = _matchups(root, now, origin, sources, warnings,
                            days=30, active_only=False, max_games=5, editorial=True)
        sections = {'predictions': recap,
                    'trends': '\n\n'.join(trends) or 'No featured trends are available.',
                    'expert': '',
                    'matchups': '\n\n'.join(matchups) or 'No games scheduled in the next 30 days.',
                    'bad_beats': _bad_beats_content(root, now, origin, warnings, report_month=report_month or period_key('monthly', now)),
                    'updates': ''}
        versions = []
    else:
        # Read all eligible pregame records, but select only one published Expert
        # report AND its matching Scout snapshot for the free weekly newsletter.
        picks, expert, all_versions = _plug_content(now, origin, warnings, max_picks=None, root=root)
        matchups = _matchups(root, now, origin, sources, warnings,
                            max_games=(7 if now.astimezone(ET).date() >= datetime(2026, 11, 23).date() and now.astimezone(ET).date() <= datetime(2026, 11, 27).date() else 5) if not premium else 8, editorial=not premium,
                             active_only=False)
        if premium:
            if len(picks) < 13:
                warnings.append(f'Premium preview contains {len(picks)} published games, not a full 13-game slate.')
            # Existing premium preview stays a separate, unsent owner-only report.
            featured_content = '\n\n'.join(picks) or 'No published picks available.'
            expert_content = '\n\n'.join(expert)
            versions = all_versions
        else:
            featured_content, versions = _weekly_featured_pick(picks, expert, all_versions, warnings)
            expert_content = ''  # Expert analysis is embedded with its Scout selection.
        sections = {'predictions': featured_content,
                    'trends': '\n\n'.join(trends) or 'No current featured trends available.',
                    'expert': expert_content,
                    'matchups': '\n\n'.join(matchups) or 'No upcoming games in the saved schedule.',
                    'bad_beats': _weekly_case_spotlight(root, now, origin, warnings),
                    'updates': ''}
    if not trends:
        warnings.append('No current featured trends met the criteria.')
    metadata = {'generated_at': now.isoformat(), 'sources': sources,
                'warnings': sorted(set(warnings)), 'published_forecast_versions': versions,
                'featured_trends': trend_ids}
    if premium:
        metadata['preview_only'] = True
    return sections, metadata


def build_premium_preview(root, now):
    """All eligible released-game picks for owner review; NEVER an email issue."""
    return build_draft(root, now, frequency='weekly', premium=True)
