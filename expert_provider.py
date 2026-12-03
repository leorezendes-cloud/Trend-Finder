"""Explicitly authorized, offline OpenAI Responses adapter. Never called by a page."""
import json
import math
import os
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError, URLError
from expert_beta import canonical, clock

SEARCH_MODELS = ('gpt-5.4-mini', 'gpt-5.4-mini-2026-03-17')
SEARCH_INPUT_BOUND = 400_000
SEARCH_CALL_FEE = '0.01'


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def report_schema():
    properties = {key: {'type': 'string'} for key in ('headline', 'article_body', 'summary')}
    properties.update(
        ats_side={'type': ['string', 'null']},
        ats_line={'type': ['number', 'null']},
        total_side={'type': ['string', 'null'], 'enum': ['Over', 'Under', None]},
        total_line={'type': ['number', 'null']},
        projected_away_score={'type': 'integer'},
        projected_home_score={'type': 'integer'})
    return {'type': 'object', 'additionalProperties': False,
            'properties': properties, 'required': list(properties)}


def validate_response_structure(result):
    if not isinstance(result, dict) or set(result) != set(report_schema()['properties']):
        raise ValueError('Unexpected Expert response fields')
    for key, limit in (('headline', 160), ('article_body', 6000), ('summary', 600)):
        value = result[key]
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise ValueError('Malformed Expert ' + key)
    if result['ats_side'] is not None and not isinstance(result['ats_side'], str):
        raise ValueError('Malformed Expert ATS selection')
    if result['total_side'] not in ('Over', 'Under', None):
        raise ValueError('Malformed Expert totals selection')
    for key in ('ats_line', 'total_line'):
        value = result[key]
        if value is not None and (type(value) not in (float, int) or not math.isfinite(value)):
            raise ValueError('Malformed Expert sportsbook line')
    for key in ('projected_away_score', 'projected_home_score'):
        if type(result[key]) is not int or not 0 <= result[key] <= 100:
            raise ValueError('Invalid Expert projected score')


def matchup_input(receipt, supplemental):
    game = receipt['game']
    quotes = receipt.get('quotes', {})
    spread, total = quotes.get('Spread'), quotes.get('Total')
    lines = {}
    if spread:
        lines = {spread['side_a']: float(spread['line_a']),
                 spread['side_b']: float(spread['line_b'])}
        if set(lines) != {game['away_team'], game['home_team']} or sum(lines.values()) != 0:
            raise ValueError('Expert spread does not match the teams or orientation')
    if total and ({total['side_a'], total['side_b']} != {'Over', 'Under'}
                  or float(total['line_a']) != float(total['line_b'])
                  or float(total['line_a']) <= 0):
        raise ValueError('Invalid Expert total quote')
    return {
        'game': {key: game[key] for key in ('season', 'week', 'away_team', 'home_team', 'kickoff_utc')},
        'spread_by_team': lines,
        'sportsbook_total': float(total['line_a']) if total else None,
        'pregame_research': {key: supplemental[key] for key in (
            'team_form', 'player_performances', 'observed_team_efficiency', 'personnel',
            'weather', 'expert_as_of_utc') if key in supplemental},
    }


def validate_editorial(result, receipt):
    fields = report_schema()['properties']
    validate_response_structure({key: result[key] for key in fields if key in result})
    market = matchup_input(receipt, {})
    ats = result['ats_side']
    if ((ats is not None and ats not in market['spread_by_team'])
            or result['ats_line'] != market['spread_by_team'].get(ats)):
        raise ValueError('Expert ATS selection must match the exact signed sportsbook quote')
    if (result['total_line'] != market['sportsbook_total']
            or (result['total_side'] is not None and market['sportsbook_total'] is None)):
        raise ValueError('Expert total must match the exact sportsbook quote')


class RateLimited(RuntimeError):
    """An explicit rejection, distinct from a timeout with unknown billing outcome."""
    def __init__(self, retry_after=300):
        super().__init__('OpenAI rate limited; bounded deferred retry only')
        self.retry_after = retry_after


class OpenAIProvider:
    def __init__(self, *, approved=False, model=None, api_key=None, web_search=False):
        self.approved = approved
        self.web_search = web_search
        self.model = model or os.environ.get('EXPERT_AI_MODEL')
        self.api_key = api_key or os.environ.get('OPENAI_API_KEY')

    def request_body(self, packet):
        evidence = canonical(packet['evidence'])
        if len(evidence) > 40000:
            raise ValueError('Evidence exceeds bounded request size; review rather than truncate')
        body = {'model': self.model, 'store': False, 'service_tier': 'default',
                'max_output_tokens': 2500, 'instructions': packet['instruction'],
                'input': evidence.decode(),
                'text': {'format': {'type': 'json_schema', 'name': 'expert_report',
                                    'strict': True, 'schema': report_schema()}}}
        if self.web_search:
            if self.model not in SEARCH_MODELS:
                raise ValueError('Expert search requires an explicitly supported model')
            body.update(tools=[{'type': 'web_search', 'search_context_size': 'low'}],
                        max_tool_calls=1, include=['web_search_call.action.sources'],
                        truncation='disabled')
        if len(canonical(body)) > 64000:
            raise ValueError('AI request exceeds bounded body size')
        return body


    def __call__(self, packet):
        if not self.approved:
            raise RuntimeError('Paid AI calls require explicit operator approval')
        if not self.api_key or not self.model:
            raise RuntimeError('Configure OPENAI_API_KEY and EXPERT_AI_MODEL locally; never paste keys in chat')
        body = self.request_body(packet)
        request = Request('https://api.openai.com/v1/responses', data=canonical(body),
                          headers={'Authorization': 'Bearer '+self.api_key, 'Content-Type': 'application/json'}, method='POST')
        try:
            with build_opener(NoRedirect()).open(request, timeout=120) as response:
                raw = response.read(2_000_001)
        except HTTPError as error:
            code = error.code
            delay = error.headers.get('Retry-After', '300') if error.headers else '300'
            error.close()  # Never read/log provider error bodies or credentials.
            if code == 429:
                # Excessive/unparseable delays require operator review, not an early retry.
                try:
                    delay = int(delay)
                    if not 0 <= delay <= 3600:
                        raise ValueError()
                except (ValueError, TypeError):
                    raise RuntimeError('OpenAI retry delay needs operator review') from None
                raise RateLimited(max(300, delay)) from None
            raise RuntimeError('AI request failed; no automatic retry or publication') from None
        except (URLError, TimeoutError):
            raise RuntimeError('AI request failed; no automatic retry or publication') from None
        if len(raw) > 2_000_000:
            raise ValueError('AI response too large')
        response = json.loads(raw)
        if response.get('status') != 'completed':
            raise ValueError('AI response incomplete; nothing published')
        parts = [content for item in response.get('output', []) for content in item.get('content', [])]
        if any(part.get('type') == 'refusal' for part in parts):
            raise ValueError('AI declined the request; nothing published')
        result = json.loads(''.join(part['text'] for part in parts if part.get('type') == 'output_text'))
        validate_response_structure(result)
        result.update(provider='OpenAI', model=response.get('model', self.model), generated_at=clock().isoformat(),
                      provider_response_id=response.get('id'), usage=response.get('usage'))
        if self.web_search:
            urls = {source['url'] for item in response.get('output', [])
                    if item.get('type') == 'web_search_call'
                    for source in item.get('action', {}).get('sources', [])
                    if isinstance(source.get('url'), str)
                    and source['url'].startswith('https://') and len(source['url']) <= 2048}
            result['research_urls'] = sorted(urls)[:30]
        return result


class GeminiProvider:
    """Free-tier project only. Billing status must be checked in AI Studio by owner.

    An API key does not reveal its project's billing tier. The confirmation is an
    operator assertion, not a server-side billing check or monetary guarantee.
    """
    MODELS = ('gemini-3.8-flash', 'gemini-2.5-flash', 'gemini-2.5-flash-lite')

    def __init__(self, *, model=None, api_key=None, free_tier_confirmed=None):
        self.model = model or 'gemini-2.5-flash'
        self.api_key = api_key or os.environ.get('GEMINI_API_KEY')
        local = {}
        if not self.api_key:
            from expert_credentials import load_local
            local = load_local()
            self.api_key = local.get('api_key')
        self.free_tier_confirmed = ((os.environ.get('EXPERT_GEMINI_FREE_TIER_CONFIRMED') == '1'
                                     or local.get('free_tier_confirmed') is True)
                                    if free_tier_confirmed is None else free_tier_confirmed)

    def __call__(self, packet):
        if not self.free_tier_confirmed:
            raise RuntimeError('Confirm this Gemini project is on Free Tier with billing disabled before use')
        if not self.api_key:
            raise RuntimeError('Configure GEMINI_API_KEY locally; never paste keys in chat')
        if self.model not in self.MODELS:
            raise ValueError('Model is not on the reviewed free-tier allowlist')
        if len(canonical(packet['evidence'])) > 40000:
            raise ValueError('Evidence exceeds bounded request size; do not truncate')
        body = {'systemInstruction': {'parts': [{'text': packet['instruction']}]},
                'contents': [{'role': 'user', 'parts': [{'text': canonical(packet['evidence']).decode()}]}],
                'generationConfig': {'candidateCount': 1, 'maxOutputTokens': 2500,
                                     'responseMimeType': 'application/json',
                                     'responseJsonSchema': report_schema()}}
        request = Request('https://generativelanguage.googleapis.com/v1beta/models/'+self.model+':generateContent',
                          data=canonical(body), headers={'x-goog-api-key': self.api_key, 'Content-Type': 'application/json'}, method='POST')
        try:
            with build_opener(NoRedirect()).open(request, timeout=120) as response:
                raw = response.read(2_000_001)
        except HTTPError as error:
            code = error.code
            diagnostic = ''
            if code in (400, 404):
                try:
                    diagnostic = json.loads(error.read(16000)).get('error', {}).get('message', '')
                    diagnostic = str(diagnostic).replace(self.api_key, '[redacted]')[:1500]
                except (ValueError, TypeError):
                    pass
            error.close()
            if code == 429:
                raise RuntimeError('Gemini quota exhausted; stopped with no retry or paid fallback') from None
            raise RuntimeError(f'Gemini request failed (HTTP {code}); no retry or provider fallback. {diagnostic}') from None
        except (URLError, TimeoutError):
            raise RuntimeError('Gemini unavailable; no retry or provider fallback') from None
        if len(raw) > 2_000_000:
            raise ValueError('Gemini response too large')
        response = json.loads(raw)
        candidates = response.get('candidates', [])
        if response.get('promptFeedback', {}).get('blockReason') or len(candidates) != 1 or candidates[0].get('finishReason') != 'STOP':
            raise ValueError('Gemini blocked or incomplete; nothing published')
        parts = candidates[0].get('content', {}).get('parts', [])
        result = json.loads(''.join(p['text'] for p in parts if 'text' in p and not p.get('thought')))
        validate_response_structure(result)
        result.update(provider='Google Gemini', model=response.get('modelVersion', self.model),
                      generated_at=clock().isoformat(), provider_response_id=response.get('responseId'),
                      usage=response.get('usageMetadata'))
        return result

