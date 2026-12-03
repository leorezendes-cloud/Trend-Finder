"""Season and weekly tallies for published, pregame Expert selections."""
from collections import Counter

from expert_beta import instant, settlement


def expert_record(records, finals, season, week=None):
    published = {}
    for record in records:
        expert = record.get('expert')
        if not expert or record['kind'] == 'historical_reconstruction':
            continue
        game = record['scout']['game']
        if int(game['season']) != season or week is not None and int(game['week']) != week:
            continue
        issued = instant(record['generated_at'])
        if issued >= instant(game['kickoff_utc']):
            continue
        key = game['game_id']
        rank = (issued, record['version'])
        if key not in published or rank > published[key][0]:
            published[key] = (rank, record)

    counts = {market: Counter(Win=0, Loss=0, Push=0, Pending=0)
              for market in ('ATS', 'O/U')}
    for game_id, (_, record) in published.items():
        scout = record['scout']
        final = finals.get(game_id)
        for label, market, field in (
                ('ATS', 'Spread', 'ats_side'), ('O/U', 'Total', 'total_side')):
            side = record['expert'].get(field)
            quote = scout.get('quotes', {}).get(market, {})
            if not side or side not in (quote.get('side_a'), quote.get('side_b')):
                continue
            result = settlement(side, market, scout, *final)['result'] if final is not None else 'Pending'
            counts[label][result] += 1
    return counts
