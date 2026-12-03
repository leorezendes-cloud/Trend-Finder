"""Opt-in, persistent-budget Expert drafting after sealed forecast publication.

Defaults to OpenAI. No approvals/publications or HTTP page work. Request
reservations survive restarts and ambiguous failures; only explicit 429s retry.
"""
import argparse
import fcntl
import json
import os
import re
import time
from datetime import timedelta
from pathlib import Path

from expert_beta import Store, canonical, clock, identity, instant


def refresh_expert_evidence(now=None):
    """Refresh existing NFLverse depth/injury and weather evidence at most daily.

    This runs only when a real draft is about to be requested. A failed refresh
    stops before reserving or transmitting an AI request; a six-hour failure
    cooldown prevents the five-minute worker from hammering a broken source.
    """
    now = now or clock()
    source_root = Path(__file__).resolve().parent
    context = source_root/'data'/'scout4'/'context'
    context.mkdir(parents=True, exist_ok=True)
    failure = context/'expert_refresh_failure.json'
    if failure.exists():
        saved = json.loads(failure.read_text())
        failed_at = instant(saved['failed_at'])
        marker = context/'collection.json'
        if marker.exists():
            completed_at = instant(json.loads(marker.read_text())['completed_at'])
            if completed_at > failed_at:
                failure.unlink()
        if failure.exists() and now - failed_at < timedelta(hours=6):
            raise RuntimeError('Previous Expert evidence refresh failed; cooldown remains active')
        failure.unlink(missing_ok=True)
    season = now.year if now.month >= 8 else now.year - 1
    from scout4.context_model import refresh_sources
    try:
        result = refresh_sources(season, source_root)
    except Exception as error:
        from scheduler_runtime import atomic_json
        atomic_json(failure, {'failed_at': now.isoformat(), 'error_type': type(error).__name__})
        raise
    failure.unlink(missing_ok=True)
    return result


def production_queue(store_path, now=None, *, allow_retries=False):
    """Return unhandled production imports with future kickoffs, earliest first."""
    now = now or clock()
    records = Store(store_path).records()
    published = {
        identity(row['scout']) for row in records if row.get('expert') is not None
    }
    by_game = {}
    for row in records:
        if row.get('kind') != 'production_import':
            continue
        scout = row['scout']
        if instant(scout['game']['kickoff_utc']) <= now:
            continue
        key = identity(scout)
        # Keep the latest sealed production import if more than one is present.
        previous = by_game.get(key)
        if previous is None or (row['generated_at'], row['version']) > (previous['generated_at'], previous['version']):
            by_game[key] = row
    drafts = Path(store_path) / 'drafts'
    versions_by_game = {}
    for record in records:
        versions_by_game.setdefault(identity(record['scout']), set()).add(record['version'])
    queue, counts = [], {'imported_upcoming': len(by_game), 'published': 0,
                         'draft_saved': 0, 'attempt_requires_review': 0, 'retry_wait': 0}
    for row in by_game.values():
        version = row['version']
        versions = versions_by_game[identity(row['scout'])]
        if identity(row['scout']) in published:
            counts['published'] += 1
        elif any((drafts / (v + '.json')).exists() for v in versions):
            counts['draft_saved'] += 1
        elif any((drafts / (v + '.attempt.json')).exists() for v in versions) and not (
                allow_retries and versions_with_attempts(drafts, versions) == {version}
                and retry_ready(drafts, version, now)):
            # Even a failed or timed-out attempt may have consumed quota/spend.
            if (allow_retries and versions_with_attempts(drafts, versions) == {version}
                    and retry_pending(drafts, version)):
                counts['retry_wait'] += 1
            else:
                counts['attempt_requires_review'] += 1
        else:
            queue.append(row)
    queue.sort(key=lambda r: (instant(r['scout']['game']['kickoff_utc']), identity(r['scout'])))
    counts['ready'] = len(queue)
    return queue, counts


def recent_attempts(store_path, now, hours=24):
    """Use persistent attempt reservations, including failures, as a conservative cap."""
    recent = []
    for path in (Path(store_path) / 'drafts').glob('*.attempt.json'):
        try:
            started = instant(json.loads(path.read_text())['started_at'])
        except (ValueError, TypeError, KeyError, OSError) as error:
            # An unreadable reservation must not silently free quota capacity.
            raise ValueError('Unreadable Expert attempt record; operator review required: ' + path.name) from error
        if started > now + timedelta(minutes=1):
            raise ValueError('Future-dated Expert attempt; operator review required: ' + path.name)
        if started > now - timedelta(hours=hours):
            recent.append(started)
    return sorted(recent)


def _gemini_run(store_path, model, *, daily_limit=2, run_limit=1, execute=False):
    """Safely handle a small number of drafts without touching any Scout model."""
    store_path = Path(store_path)
    if not 1 <= daily_limit <= 16 or not 1 <= run_limit <= 4:
        raise ValueError('daily_limit must be 1..16 and run_limit must be 1..4')
    if not model or not model.strip():
        raise ValueError('Explicit Gemini model required')
    if execute and (os.environ.get('TREND_FINDAH_EXPERT_AUTO_DRAFT') != '1'
                    or os.environ.get('EXPERT_GEMINI_FREE_TIER_CONFIRMED') != '1'):
        raise ValueError('Gemini drafting disabled: explicit operator opt-in and verified free-tier billing settings required')
    if not store_path.is_dir():
        raise ValueError('Expert store does not exist: ' + str(store_path))
    # Lock across both scheduled and manual instances on this persistent disk.
    with (store_path / 'automation.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        now = clock()
        queue, counts = production_queue(store_path, now)
        used = len(recent_attempts(store_path, now))
        capacity = max(0, daily_limit - used)
        planned = min(capacity, run_limit, len(queue))
        output = {'checked_at': now.isoformat(), 'model': model, **counts,
                  'attempts_last_24h': used, 'limit_24h': daily_limit,
                  'planned_requests': planned, 'saved_drafts': 0,
                  'state': 'preview' if not execute else 'complete'}
        if execute and planned:
            refresh_expert_evidence(now)
            from expert_beta_cli import draft
            # Pace multi-game batches (one request every 75s or slower). Automatic
            # default stays at one request; operators may increase it only after
            # verifying their project's actual free-tier rate and daily limits.
            for index, row in enumerate(queue[:planned]):
                if index:
                    time.sleep(75)
                if instant(row['scout']['game']['kickoff_utc']) <= clock():
                    output['state'] = 'kickoff_reached'
                    break
                try:
                    draft(store_path, row['version'], approved=False,
                          model=model, provider_name='gemini')
                except Exception as error:
                    # The existing provider writes .attempt.json before calling
                    # Gemini. Leave it in place; never auto-retry an unknown result.
                    output['state'] = 'operator_review_required'
                    output['error_type'] = type(error).__name__
                    break
                output['saved_drafts'] += 1
        elif execute and not planned:
            output['state'] = 'nothing_due_or_budget_exhausted'
        # Atomic status update; no API keys, provider prompts or report bodies.
        if execute:
            temporary = store_path / 'automation_status.tmp'
            temporary.write_text(json.dumps(output, indent=2))
            temporary.replace(store_path / 'automation_status.json')
        return output


# Standard uncached text prices, USD / million tokens, verified 2026-10-22:
# https://developers.openai.com/api/docs/models/{gpt-4.1-mini,gpt-5-mini,gpt-4o-mini}
PRICES = {'gpt-5.4-mini': ('0.75', '4.50'),
          'gpt-5.4-mini-2026-03-17': ('0.75', '4.50'),
          'gpt-4.1-mini': ('0.40', '1.60'), 'gpt-5-mini': ('0.25', '2.00'),
          'gpt-4o-mini': ('0.15', '0.60'),
          'gpt-4.1-mini-2025-04-14': ('0.40', '1.60'),
          'gpt-5-mini-2025-08-07': ('0.25', '2.00'),
          'gpt-4o-mini-2024-07-18': ('0.15', '0.60')}


def versions_with_attempts(folder, versions):
    return {v for v in versions if (folder/(v+'.attempt.json')).exists()}


def retry_pending(folder, version):
    path = folder/(version+'.outcome.json')
    if not path.exists():
        return False
    data = json.loads(path.read_text())
    attempts = list(folder.glob(version+'*.attempt.json'))
    return (data.get('state') == 'rate_limited' and data.get('provider') == 'openai'
            and data.get('attempts') == len(attempts) == 1)


def retry_ready(folder, version, now):
    if not retry_pending(folder, version):
        return False
    data = json.loads((folder/(version+'.outcome.json')).read_text())
    return instant(data['retry_at']) <= now


def positive_decimal(value):
    from decimal import Decimal
    number = Decimal(str(value))
    if not number.is_finite() or number < 0:
        raise ValueError('Invalid nonnegative budget/rate')
    return number


def request_reserve(model, body):
    """One token/UTF-8 byte + framing, full output cap, doubled; no cache discounts."""
    from decimal import Decimal, ROUND_CEILING
    prices = PRICES.get(model)
    custom = os.environ.get('TREND_FINDAH_EXPERT_OPENAI_PRICING')
    if custom:
        custom = json.loads(custom)
        if custom.get('model') != model:
            raise ValueError('Pricing configuration must match the exact configured model')
        prices = (custom['input'], custom['output'])
    if prices is None:
        raise ValueError('Unknown model pricing; configure exact model rates before automation')
    input_rate, output_rate = map(positive_decimal, prices)
    if not input_rate or not output_rate:
        raise ValueError('Positive input/output prices required')
    input_bound = len(canonical(body)) + 1024
    if body.get('tools'):
        from expert_provider import SEARCH_CALL_FEE, SEARCH_INPUT_BOUND
        reserve = ((SEARCH_INPUT_BOUND * input_rate + body['max_output_tokens'] * output_rate)
                   / Decimal(1000000) + Decimal(SEARCH_CALL_FEE))
        return reserve.quantize(Decimal('0.000001'), rounding=ROUND_CEILING)
    return (((input_bound * input_rate + body['max_output_tokens'] * output_rate)
             * 2 / Decimal(1000000)).quantize(Decimal('0.000001'), rounding=ROUND_CEILING))


def immutable_json(path, data):
    """Durable, atomic, create-only JSON (a crash cannot leave a partial draft)."""
    import tempfile
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.expert-', delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(canonical(data)); stream.flush(); os.fsync(stream.fileno())
            os.link(temp, path)  # Fails if any writer already reserved/saved this file.
            directory = os.open(path.parent, os.O_RDONLY)
            try: os.fsync(directory)
            finally: os.close(directory)
        finally:
            temp.unlink(missing_ok=True)


def week_usage(root, records, week):
    """Never refund a reservation, even for failed, uncertain or rejected calls."""
    from decimal import Decimal
    versions = {r['version']: [int(r['scout']['game']['season']), int(r['scout']['game']['week'])]
                for r in records}
    total, requests = Decimal(0), 0
    for path in (root/'drafts').glob('*.attempt.json'):
        data = json.loads(path.read_text())
        version = data.get('version', path.name.split('.')[0])
        saved_week = data.get('nfl_week', versions.get(version))
        if (version != path.name.split('.')[0] or not isinstance(saved_week, list)
                or len(saved_week) != 2 or any(type(x) is not int for x in saved_week)
                or not 2000 <= saved_week[0] <= 2100 or not 1 <= saved_week[1] <= 22
                or (version in versions and saved_week != versions[version])):
            raise ValueError('Unattributed/inconsistent reservation needs operator review')
        if saved_week != list(week):
            continue
        requests += 1
        provider = data.get('provider')
        if provider == 'gemini':
            continue
        # Legacy paid requests without costs consume the entire initial allowance.
        reserve = positive_decimal(data.get('reserved_usd', '1'))
        if reserve <= 0:
            raise ValueError('Invalid paid reservation')
        total += reserve
    return total, requests


def openai_draft(root, row, records, model, weekly_limit, weekly_requests, daily_limit, *, replacement=False, retry_uncertain=False, second_replacement=False):
    from expert_beta import generate_draft, validate_expert
    from expert_provider import OpenAIProvider, RateLimited
    from scheduler_runtime import atomic_json
    version, scout = row['version'], row['scout']
    folder = root/'drafts'; folder.mkdir(exist_ok=True)
    attempts = list(folder.glob(version+'.replacement-*.attempt.json')) if replacement else list(folder.glob(version+'*.attempt.json'))
    if retry_uncertain:
        if not replacement or len(attempts) != 1 or not attempts[0].name.endswith('.replacement-1.attempt.json'):
            raise ValueError('Controlled retry requires exactly one original replacement attempt')
        prior_outcome = folder / (version + '.replacement.outcome.json')
        if not prior_outcome.is_file() or json.loads(prior_outcome.read_text()).get('state') != 'uncertain':
            raise ValueError('Controlled retry requires an uncertain outcome')
        if any(path.stem.rsplit('-', 1)[-1].isdigit()
               for path in folder.glob(version + '.replacement-*.json')):
            raise ValueError('A replacement response already exists; retry blocked')
    elif replacement and attempts and not (
            second_replacement and len(attempts) == 1
            and attempts[0].name.endswith('.replacement-1.attempt.json')
            and (folder/(version+'.replacement-1.json')).is_file()
            and not (folder/(version+'.replacement-2.attempt.json')).exists()):
        raise ValueError('A replacement attempt already exists; inspect its outcome before retrying')
    if not replacement and attempts and (not retry_ready(folder, version, clock())
                     or json.loads(attempts[0].read_text()).get('model') != model):
        raise ValueError('Previous request requires operator review')
    if second_replacement and not replacement:
        raise ValueError('Second replacement only applies to replacement mode')
    if second_replacement and len(attempts) != 1:
        raise ValueError('Second replacement requires one completed first replacement')
    number = len(attempts) + 1
    outcome = folder/(version+('.replacement.outcome.json' if replacement else '.outcome.json'))
    provider = OpenAIProvider(approved=True, model=model)
    if os.environ.get('TREND_FINDAH_EXPERT_WEB_SEARCH') == '1':
        provider.web_search = True
    if not provider.api_key or not provider.model:
        raise ValueError('OpenAI credentials/model missing; no request reserved')
    sent = False
    stage = 'pre_request'
    def reserved_provider(packet):
        nonlocal sent, stage
        if (instant(scout['game']['kickoff_utc'])-clock()).total_seconds() <= 125:
            raise ValueError('Insufficient pre-kickoff request window')
        body = provider.request_body(packet)
        cost = request_reserve(model, body)
        week = (int(scout['game']['season']), int(scout['game']['week']))
        spent, requests = week_usage(root, records, week)
        if spent + cost > weekly_limit or requests >= weekly_requests:
            raise BudgetExhausted('NFL week budget exhausted')
        if len(recent_attempts(root, clock())) >= daily_limit:
            raise BudgetExhausted('Daily request budget exhausted')
        name = (version + '.replacement-' + str(number) + '.attempt.json') if replacement else (version + ('' if number == 1 else '.retry-'+str(number)) + '.attempt.json')
        immutable_json(folder/name, dict(version=version, started_at=clock().isoformat(),
            model=model, provider='openai', nfl_week=list(week), reserved_usd=str(cost)))
        sent = True
        stage = 'provider_request'
        response = provider(packet)
        stage = 'response_validation'
        return response
    try:
        result = generate_draft(scout, reserved_provider)
        # Pure validation envelope only: these approval fields are NEVER persisted.
        validate_expert({**result, 'review_status':'approved', 'reviewer':'structure-check-only',
                         'reviewed_at':clock().isoformat()}, scout)
        if not isinstance(result.get('summary'), str) or not result['summary'].strip():
            raise ValueError('Nonempty report summary required')
        if clock() >= instant(scout['game']['kickoff_utc']):
            raise ValueError('Report completed after kickoff; nothing saved')
        report_name = version + ('.replacement-' + str(number) if replacement else '') + '.json'
        immutable_json(folder/report_name, result)
        atomic_json(outcome, dict(state='pending_review', provider='openai', attempts=number))
        return 'saved'
    except RateLimited as error:
        atomic_json(outcome, dict(state='rate_limited' if number < 2 else 'review_required',
            provider='openai', attempts=number,
            retry_at=(clock()+timedelta(seconds=error.retry_after)).isoformat()))
        return 'retry_wait' if number < 2 else 'operator_review_required'
    except Exception as error:
        if sent:
            # Keep only the error class and coarse phase. Raw provider messages
            # can contain user data and must not enter persistent logs.
            atomic_json(outcome, dict(state='uncertain', provider='openai',
                attempts=number, error_type=type(error).__name__, failure_stage=stage,
                previous_attempt_preserved=bool(retry_uncertain)))
        raise


class BudgetExhausted(RuntimeError):
    pass


def bounded_run(store_path, model=None, *, daily_limit=16, run_limit=1,
                execute=False, provider_name=None, weekly_limit=None, weekly_requests=None):
    provider_name = provider_name or os.environ.get('TREND_FINDAH_EXPERT_AUTO_PROVIDER', 'openai')
    if provider_name == 'gemini':
        return _gemini_run(store_path, model or os.environ.get('TREND_FINDAH_EXPERT_GEMINI_MODEL',
                           'gemini-2.5-flash'), daily_limit=daily_limit, run_limit=run_limit, execute=execute)
    if provider_name != 'openai':
        raise ValueError('Unsupported automatic Expert provider')
    # Fallback is allowed only BEFORE transmission, never after an uncertain call.
    if (not os.environ.get('OPENAI_API_KEY') and
            os.environ.get('TREND_FINDAH_EXPERT_FALLBACK_PROVIDER') == 'gemini'):
        return _gemini_run(store_path, os.environ.get('TREND_FINDAH_EXPERT_GEMINI_MODEL',
                           'gemini-2.5-flash'), daily_limit=daily_limit, run_limit=run_limit, execute=execute)
    if execute and os.environ.get('TREND_FINDAH_EXPERT_AUTO_DRAFT') != '1':
        raise ValueError('Automatic OpenAI drafting disabled: explicit opt-in required')
    model = model or os.environ.get('EXPERT_AI_MODEL')
    weekly_requests = weekly_requests if weekly_requests is not None else int(
        os.environ.get('TREND_FINDAH_EXPERT_WEEKLY_REQUEST_LIMIT', '32'))
    if not 1 <= daily_limit <= 16 or not 1 <= run_limit <= 4 or not 1 <= weekly_requests <= 32:
        raise ValueError('Request limits outside conservative bounds')
    budget = positive_decimal(weekly_limit if weekly_limit is not None else
                              os.environ.get('TREND_FINDAH_EXPERT_WEEKLY_BUDGET_USD', '1'))
    if budget > 1:
        raise ValueError('Initial automatic weekly allowance cannot exceed $1')
    root = Path(store_path)
    if not root.is_dir():
        raise ValueError('Expert store does not exist')
    with (root/'automation.lock').open('a') as lock:
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return {'state':'lock_busy', 'saved_drafts':0}
        queue, counts = production_queue(root, allow_retries=True)
        used = len(recent_attempts(root, clock()))
        planned = min(run_limit, max(0, daily_limit-used), len(queue))
        output = dict(checked_at=clock().isoformat(), provider='openai', model=model,
            **counts, attempts_last_24h=used, planned_requests=planned,
            weekly_budget_usd=str(budget), weekly_request_limit=weekly_requests,
            saved_drafts=0, state='preview' if not execute else 'nothing_due_or_budget_exhausted')
        if execute and planned:
            refresh_expert_evidence(clock())
            records = Store(root).records()
            for row in queue[:planned]:
                try:
                    state = openai_draft(root, row, records, model, budget, weekly_requests, daily_limit)
                    output['state'] = 'complete' if state == 'saved' else state
                    if state == 'saved': output['saved_drafts'] += 1
                    else: break
                except BudgetExhausted:
                    output['state'] = 'budget_exhausted'; break
                except Exception as error:
                    output.update(state='operator_review_required', error_type=type(error).__name__)
                    break
        if execute:
            from scheduler_runtime import atomic_json
            atomic_json(root/'automation_status.json', output)
        return output



def bounded_replace_week(store_path, season, week, model=None, *, daily_limit=16,
                         run_limit=2, weekly_limit=2, weekly_requests=32, execute=False, matchup=None, allow_second_replacement=False, owner_daily_override=False, owner_final_published=False):
    """Regenerate only already-drafted production games, preserving originals.

    Operator-only temporary override. Writes separate replacement files and
    never changes the scheduler's normal weekly allowance.
    """
    from decimal import Decimal
    root = Path(store_path)
    if not root.is_dir():
        raise ValueError('Expert store does not exist')
    if not 2000 <= int(season) <= 2100 or not 1 <= int(week) <= 22:
        raise ValueError('Invalid NFL season/week')
    if owner_daily_override and (int(season), int(week)) != (2026, 12):
        raise ValueError('Owner daily override is restricted to 2026 Week 12')
    maximum_daily = 32 if owner_daily_override else 16
    if not 1 <= daily_limit <= maximum_daily or not 1 <= run_limit <= 2:
        raise ValueError(f'daily_limit must be 1..{maximum_daily} and run_limit must be 1..2')
    if allow_second_replacement and run_limit != 1:
        raise ValueError('Second replacement requires --run-limit 1')
    if owner_final_published and ((int(season), int(week)) != (2026, 12)
                                  or run_limit != 1 or allow_second_replacement):
        raise ValueError('Published exception is one Week 12 first replacement only')
    budget = positive_decimal(weekly_limit)
    ceiling = Decimal('2.75') if owner_final_published else Decimal('2.50')
    if budget <= 0 or budget > ceiling:
        raise ValueError(f'Temporary weekly budget must be greater than $0 and no more than {ceiling}')
    if not 1 <= weekly_requests <= 32:
        raise ValueError('Weekly request limit must be 1..32')
    model = model or os.environ.get('EXPERT_AI_MODEL')
    if not model:
        raise ValueError('Explicit OpenAI model required')
    if execute and os.environ.get('TREND_FINDAH_EXPERT_AUTO_DRAFT') != '1':
        raise ValueError('Automatic OpenAI drafting disabled: explicit opt-in required')
    with (root/'automation.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'state':'lock_busy', 'saved_drafts':0}
        records = Store(root).records()
        published = {identity(r['scout']) for r in records if r.get('expert') is not None}
        latest = {}
        for row in records:
            if row.get('kind') != 'production_import':
                continue
            scout = row['scout']
            game = scout['game']
            if int(game['season']) != int(season) or int(game['week']) != int(week):
                continue
            if instant(game['kickoff_utc']) <= clock():
                continue
            key = identity(scout)
            if key not in latest or (row['generated_at'], row['version']) > (latest[key]['generated_at'], latest[key]['version']):
                latest[key] = row
        folder = root/'drafts'
        queue = []
        counts = {'target_games':len(latest), 'existing_drafts':0, 'already_published':0,
                  'replacement_already_attempted':0, 'ready':0}
        for key, row in latest.items():
            if key in published:
                counts['already_published'] += 1
                if not owner_final_published:
                    continue
            elif owner_final_published:
                continue
            version = row['version']
            if not (folder/(version+'.json')).is_file():
                continue
            counts['existing_drafts'] += 1
            if (list(folder.glob(version+'.replacement-*.attempt.json')) or
                    list(folder.glob(version+'.replacement-*.json'))) and not (
                        allow_second_replacement
                        and (folder/(version+'.replacement-1.json')).is_file()
                        and not (folder/(version+'.replacement-2.attempt.json')).exists()):
                counts['replacement_already_attempted'] += 1
                continue
            queue.append(row)
        queue.sort(key=lambda r:(instant(r['scout']['game']['kickoff_utc']),identity(r['scout'])))
        if allow_second_replacement and matchup is None:
            raise ValueError('Second replacement requires explicit --replace-game')
        if owner_final_published and matchup is None and len(queue) != 1:
            raise ValueError('Expected exactly one published game without a replacement; specify --replace-game')
        if matchup is not None:
            matchup = matchup.upper().replace(' ', '')
            if not re.fullmatch(r'[A-Z]{2,3}@[A-Z]{2,3}', matchup):
                raise ValueError('matchup must be AWAY@HOME (e.g. GB@LA)')
            away, home = matchup.split('@')
            queue = [row for row in queue if (
                row['scout']['game']['away_team'] == away
                and row['scout']['game']['home_team'] == home)]
        counts['ready'] = len(queue)
        now = clock()
        used = len(recent_attempts(root, now))
        spent, weekly_used = week_usage(root, records, (int(season), int(week)))
        weekly_capacity = max(0, weekly_requests-weekly_used) if spent < budget else 0
        planned = min(run_limit, max(0,daily_limit-used),len(queue),weekly_capacity)
        output = {'checked_at':now.isoformat(),'provider':'openai','model':model,
                  'season':int(season),'week':int(week),**counts,
                  'attempts_last_24h':used,'daily_limit':daily_limit,
                  'temporary_weekly_budget_usd':str(budget),
                  'weekly_spent_usd':str(spent),'weekly_requests_used':weekly_used,
                  'weekly_request_limit':weekly_requests,'planned_requests':planned,
                  'saved_drafts':0,'state':'preview' if not execute else 'nothing_due_or_budget_exhausted'}
        if execute and planned:
            refresh_expert_evidence(now)
            records = Store(root).records()
            for row in queue[:planned]:
                try:
                    state = openai_draft(root,row,records,model,budget,weekly_requests,daily_limit,replacement=True,second_replacement=allow_second_replacement)
                    if state == 'saved':
                        output['saved_drafts'] += 1
                        output['state'] = 'complete'
                    else:
                        output['state'] = state
                        break
                except BudgetExhausted:
                    output['state'] = 'budget_exhausted'
                    break
                except Exception as error:
                    output.update(state='operator_review_required',error_type=type(error).__name__)
                    break
        if execute:
            from scheduler_runtime import atomic_json
            atomic_json(root/'replacement_automation_status.json',output)
        return output



def bounded_retry_uncertain(store_path, season, week, version, model=None, *,
                            weekly_limit=2.50, daily_limit=16,
                            weekly_requests=32, execute=False):
    """One manual, budgeted second attempt for an exact uncertain replacement.

    Never discards the first attempt, alters an approved report, or enters the
    automatic queue. The operator must supply the full immutable source version.
    """
    from decimal import Decimal
    if not isinstance(version, str) or len(version) != 64 or any(c not in '0123456789abcdef' for c in version):
        raise ValueError('Full 64-character lowercase forecast version required')
    if not 2000 <= int(season) <= 2100 or not 1 <= int(week) <= 22:
        raise ValueError('Invalid season/week')
    budget = positive_decimal(weekly_limit)
    if budget <= 0 or budget > Decimal('2.50'):
        raise ValueError('Temporary weekly budget exceeds operator-only maximum')
    if not 1 <= daily_limit <= 16 or not 1 <= weekly_requests <= 32:
        raise ValueError('Request quota outside safe range')
    root = Path(store_path)
    if not root.is_dir():
        raise ValueError('Expert store does not exist')
    model = model or os.environ.get('EXPERT_AI_MODEL')
    if not model:
        raise ValueError('Explicit OpenAI model required')
    if execute and os.environ.get('TREND_FINDAH_EXPERT_AUTO_DRAFT') != '1':
        raise ValueError('Automatic OpenAI drafting disabled')
    with (root/'automation.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'state':'lock_busy','saved_drafts':0}
        records = Store(root).records()
        matches = [r for r in records if r['version'] == version and r['kind'] == 'production_import']
        if len(matches) != 1:
            raise ValueError('Exact production import not found')
        row = matches[0]
        game = row['scout']['game']
        if (int(game['season']), int(game['week'])) != (int(season), int(week)):
            raise ValueError('Forecast belongs to a different NFL week')
        if instant(game['kickoff_utc']) <= clock():
            raise ValueError('Kickoff already reached')
        if any(identity(r['scout']) == identity(row['scout']) and r.get('expert') is not None
               for r in records):
            raise ValueError('Expert already published; cannot retry')
        folder = root/'drafts'
        if not (folder/(version+'.json')).is_file():
            raise ValueError('Original Expert draft missing')
        prior = folder/(version+'.replacement-1.attempt.json')
        outcome = folder/(version+'.replacement.outcome.json')
        if not prior.is_file() or not outcome.is_file():
            raise ValueError('Original uncertain replacement evidence missing')
        if json.loads(outcome.read_text()).get('state') != 'uncertain':
            raise ValueError('Replacement not in uncertain state')
        if list(folder.glob(version+'.replacement-2*')) or any(
            p.name.endswith('.json') and not p.name.endswith('.attempt.json')
            for p in folder.glob(version+'.replacement-[0-9]*.json')):
            raise ValueError('Replacement already retried or saved')
        used = len(recent_attempts(root, clock()))
        spent, requests = week_usage(root, records, (int(season),int(week)))
        capacity = daily_limit-used > 0 and requests < weekly_requests and spent < budget
        result = {'state':'preview' if not execute else 'budget_exhausted',
                  'game':game['away_team']+' @ '+game['home_team'],
                  'version':version, 'original_attempt_preserved':True,
                  'prior_outcome':'uncertain','reserved_weekly_usd':str(spent),
                  'daily_attempts':used,'planned_requests':int(capacity),
                  'saved_drafts':0}
        if not execute or not capacity:
            return result
        try:
            refresh_expert_evidence(clock())
            state = openai_draft(root,row,records,model,budget,weekly_requests,
                                 daily_limit,replacement=True,retry_uncertain=True)
            result['state'] = 'complete' if state == 'saved' else state
            result['saved_drafts'] = int(state == 'saved')
        except BudgetExhausted:
            result['state'] = 'budget_exhausted'
        except Exception as error:
            result.update(state='operator_review_required', error_type=type(error).__name__)
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--store', required=True)
    parser.add_argument('--model')
    parser.add_argument('--provider', choices=('openai','gemini'), default=None)
    parser.add_argument('--daily-limit', type=int, default=16)
    parser.add_argument('--owner-week12-daily-override', action='store_true', help='Explicit operator-only Week 12 replacement limit up to 32 per rolling 24 hours')
    parser.add_argument('--run-limit', type=int, default=1)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--replace-season', type=int)
    parser.add_argument('--replace-week', type=int)
    parser.add_argument('--replace-game', help='Optional exact AWAY@HOME game for replacement, e.g. GB@LA')
    parser.add_argument('--second-replacement', action='store_true', help='Explicit one-time regeneration of an existing successful replacement; preserves both originals')
    parser.add_argument('--owner-final-published-week12', action='store_true', help='One-time Week 12 published game replacement; preserve live article, allow $2.75 total ceiling')
    parser.add_argument('--temporary-weekly-budget', type=positive_decimal)
    parser.add_argument('--retry-uncertain-version', help='Exact 64-character production version; one operator-only retry')
    args = parser.parse_args(argv)
    if args.owner_week12_daily_override and (args.replace_season, args.replace_week) != (2026, 12):
        parser.error('Owner daily override requires --replace-season 2026 --replace-week 12')
    if args.retry_uncertain_version is not None:
        if args.replace_season is None or args.replace_week is None or args.temporary_weekly_budget is None:
            parser.error('Retry needs --replace-season, --replace-week and --temporary-weekly-budget')
        if args.provider not in (None, 'openai'):
            parser.error('Replacement retry is OpenAI-only')
        result = bounded_retry_uncertain(args.store,args.replace_season,args.replace_week,
            args.retry_uncertain_version,args.model,weekly_limit=args.temporary_weekly_budget,
            daily_limit=args.daily_limit,execute=args.execute)
    elif args.replace_season is not None or args.replace_week is not None or args.temporary_weekly_budget is not None or args.replace_game is not None or args.second_replacement or args.owner_final_published_week12:
        if args.replace_season is None or args.replace_week is None or args.temporary_weekly_budget is None:
            parser.error('--replace-season, --replace-week and --temporary-weekly-budget must be supplied together')
        if args.provider not in (None, 'openai'):
            parser.error('Targeted replacement is OpenAI-only')
        result = bounded_replace_week(args.store,args.replace_season,args.replace_week,args.model,
            daily_limit=args.daily_limit,run_limit=args.run_limit,weekly_limit=args.temporary_weekly_budget,
            execute=args.execute,matchup=args.replace_game,allow_second_replacement=args.second_replacement,
            owner_final_published=args.owner_final_published_week12,
            owner_daily_override=args.owner_week12_daily_override)
    else:
        result = bounded_run(args.store, args.model, daily_limit=args.daily_limit,
            run_limit=args.run_limit, execute=args.execute, provider_name=args.provider)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
