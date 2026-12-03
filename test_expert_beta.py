import copy
import hashlib
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from app import app
from expert_beta import Store, SECTIONS, canonical, clock, generate_draft, grade, identity, validate_scout
from expert_beta_cli import feature, save_final
from membership import migrate, db
from plug_dashboard import legacy_records as read_legacy_records


def fixture(away='HOU', home='JAX', historical=False):
    cutoff = '2025-09-05T12:00:00+00:00' if historical else clock().isoformat()
    kickoff = '2025-09-07T17:00:00+00:00' if historical else (clock()+timedelta(days=2)).isoformat()
    game_id=f'{2025 if historical else 2026}_01_{away}_{home}'
    return {'game':{'game_id':game_id,'season':2025 if historical else 2026,'week':1,'away_team':away,'home_team':home,'kickoff_utc':kickoff},
            'cutoff_utc':cutoff,'model_version':'software-fixture-not-real-forecast','scores':{away:24.,home:21.},'before_scores':{away:23.,home:21.},
            'spread':{'label':'Lean','side':away},'total':{'label':'Lean','side':'Under'},'conditions':['Unknown replacement impact; no penalty invented.'], 'evidence_issues':[],
            'sources':[{'name':'fixture','url':'https://example.test/pregame','observed_at':cutoff}],
            'quotes':{market:{'game_id':game_id,'side_a':a,'side_b':b,'line_a':line,'line_b':line if market=='Total' else -line,'odds_a':-110,'odds_b':100,'captured_at_utc':cutoff,'sportsbook':'Fixture'} for market,a,b,line in [('Spread',away,home,3),('Total','Over','Under',45)]}}


def report(s):
    return {'ai_assisted':True,'provider':'TEST DOUBLE','model':'fixture','review_status':'approved','reviewer':'fixture-only','reviewed_at':s['cutoff_utc'],
            'scout_sha256':hashlib.sha256(canonical(s)).hexdigest(),'sections':[{'heading':h,'text':'PREMIUM_SECRET — test narrative only','evidence_ids':['fixture','scout']} for h in SECTIONS],
            'summary':'PRIVATE_SUMMARY','counterargument':'Fixture opposition','uncertainty':'Fixture missing personnel','betting_assessment':'Not recommended','ats_side':s['game']['away_team'],'total_side':None}


def editorial_response(evidence):
    away = evidence['game']['away_team']
    return dict(headline='Make them earn every yard',
                article_body='The visitors can keep this tight if their front holds up.\n\n'
                             'The total depends on whether either offense can turn drives into touchdowns.',
                summary='The visitors can keep this tight if their front holds up in the second half.',
                ats_side=away if away in evidence['spread_by_team'] else None,
                ats_line=evidence['spread_by_team'].get(away),
                total_side=None, total_line=evidence['sportsbook_total'],
                projected_away_score=23, projected_home_score=24)


class ExpertBetaTests(unittest.TestCase):
    def setUp(self):
        legacy=patch('plug_dashboard.legacy_records',return_value=[])
        legacy.start();self.addCleanup(legacy.stop)
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.old={key:app.config.get(key) for key in ('EXPERT_BETA_ENABLED','EXPERT_BETA_STORE','EXPERT_PREMIUM_MEMBER_IDS','MEMBERSHIP_DATABASE','TESTING','EXPERT_BETA_ALL_FREE')}
        app.config.update(EXPERT_BETA_ENABLED=True,EXPERT_BETA_STORE=str(self.root),EXPERT_PREMIUM_MEMBER_IDS=['1'],MEMBERSHIP_DATABASE=str(self.root/'members.db'),TESTING=True,EXPERT_BETA_ALL_FREE=False)
        with app.app_context():
            migrate()
            with db():
                db().execute("INSERT INTO members(id,email,password_hash) VALUES(1,'premium@example.test','unused'),(2,'free@example.test','unused')")
        self.store=Store(self.root)
        self.games=[fixture(),fixture('CHI','ATL'),fixture('BUF','NYJ')]
        def fixture_slate(rows, now=None):
            from expert_beta import instant
            from site_week import EASTERN
            schedule=[]
            for scout in self.games:
                game=scout['game'];ko=instant(game['kickoff_utc']).astimezone(EASTERN)
                schedule.append(dict(game, game_type='REG', gameday=ko.date().isoformat(),
                                     gametime=ko.strftime('%H:%M:%S.%f'),away_score='',home_score=''))
            return (2026,'REG',1),schedule
        slate_patch=patch('site_week.active_slate',side_effect=fixture_slate)
        slate_patch.start();self.addCleanup(slate_patch.stop)
        for s in self.games:self.store.append(s,expert=report(s))
        feature(self.root,2026,1,['HOU-JAX','CHI-ATL'])
        self.client=app.test_client()

    def tearDown(self):
        app.config.update(self.old);self.tmp.cleanup()

    def login(self, member):
        with self.client.session_transaction() as session:
            session['member_id']=member;session['member_version']=0

    def test_plug_reuses_scout_sources_and_totals_across_cards(self):
        with patch('plug_dashboard.legacy_records', wraps=read_legacy_records), \
                patch('forecast_history.official_sources', return_value={}) as forecasts, \
                patch('scout5_totals.load_bundle', return_value={}) as totals:
            response = self.client.get('/the-plug')
        self.assertEqual(response.status_code, 200)
        for scout in self.games:
            self.assertIn(scout['game']['game_id'], response.text)
        forecasts.assert_called_once()
        self.assertEqual(len(forecasts.call_args.kwargs['slate']), len(self.games))
        totals.assert_called_once()

    def test_plug_landing_page_defers_historical_cards(self):
        old = fixture('DET', 'MIN', historical=True)
        self.store.append(old, expert=report(old))
        featured = self.client.get('/the-plug')
        self.assertEqual(featured.status_code, 200)
        self.assertIn('/the-plug?history=1', featured.text)
        self.assertNotIn('game-2025_01_DET_MIN', featured.text)
        history = self.client.get('/the-plug?history=1')
        self.assertEqual(history.status_code, 200)
        self.assertIn('game-2025_01_DET_MIN', history.text)

    def test_active_scope_ignores_unrelated_files_but_checks_active_integrity(self):
        archive = self.root / 'forecasts'
        old_dir = archive / '2025/1/DET-MIN'
        old_dir.mkdir(parents=True)
        (old_dir / ('a' * 64 + '.json')).write_text('invalid archive')
        self.assertEqual(self.client.get('/the-plug').status_code, 200)
        self.assertEqual(self.client.get('/the-plug?history=1').status_code, 503)
        active_dir = archive / identity(self.games[0])
        (active_dir / ('b' * 64 + '.json')).write_text('invalid archive')
        self.assertEqual(self.client.get('/the-plug').status_code, 503)

    def test_comparison_uses_reviewed_exact_scout_and_respects_pinned_versions(self):
        from expert_beta import matchup_prediction
        from flask import g
        scout = self.games[0]
        game_id = scout['game']['game_id']
        original = self.store.append(scout)
        with patch('forecast_history.official_sources',
                   return_value={game_id: {'_archive_version': original}}):
            with app.test_request_context('/matchup/' + game_id):
                g.member = None
                selected = matchup_prediction(game_id)
                self.assertTrue(selected['expert_access'])
                self.assertEqual(selected['assessment'], 'PRIVATE_SUMMARY')
                self.assertEqual(selected['expert_picks']['ats_side'], scout['game']['away_team'])
                self.assertNotEqual(selected['version'], original)
                pinned = matchup_prediction(game_id, version=original)
                self.assertIsNone(pinned['expert_picks'])
                self.assertEqual(pinned['version'], original)

    def test_comparison_keeps_reviewed_forecast_after_rollover(self):
        from expert_beta import matchup_prediction
        from flask import g
        other = copy.deepcopy(self.games[0])
        other['scores'][other['game']['away_team']] += 1.0
        game_id = other['game']['game_id']
        original = self.store.append(other)
        with patch('forecast_history.official_sources',
                   return_value={game_id: {'_archive_version': original}}):
            with app.test_request_context('/matchup/' + game_id):
                g.member = None
                selected = matchup_prediction(game_id)
                self.assertNotEqual(selected['version'], original)
                self.assertTrue(selected['expert_available'])
                self.assertEqual(selected['expert_picks']['ats_side'], self.games[0]['game']['away_team'])
                pinned = matchup_prediction(game_id, version=original)
                self.assertEqual(pinned['version'], original)
                self.assertFalse(pinned['expert_available'])
                self.assertIsNone(pinned['expert_picks'])

    def test_comparison_never_leaks_unfeatured_expert_analysis(self):
        from expert_beta import matchup_prediction
        from flask import g
        scout = self.games[2]  # BUF–NYJ: not one of the two free features.
        game_id = scout['game']['game_id']
        original = self.store.append(scout)
        with patch('forecast_history.official_sources',
                   return_value={game_id: {'_archive_version': original}}):
            with app.test_request_context('/matchup/' + game_id):
                g.member = None
                selected = matchup_prediction(game_id)
                self.assertTrue(selected['expert_available'])
                self.assertFalse(selected['expert_access'])
                self.assertIsNone(selected['expert_picks'])
                self.assertIsNone(selected['assessment'])

    def test_actual_app_dashboard_dynamic_and_no_private_leak(self):
        response=self.client.get('/the-plug');self.assertEqual(response.status_code,200)
        self.assertEqual(response.text.count('class="expert-card"'),3)
        self.assertNotIn('PREMIUM_SECRET',response.text)
        payload=self.client.get('/api/the-plug').json
        restricted=next(x for x in payload['games'] if x['scout']['game']['away_team']=='BUF')
        self.assertIsNone(restricted['expert']);self.assertIsNone(restricted['assessment'])
        self.assertEqual(response.headers['Cache-Control'],'private, no-store')

    def test_two_featured_and_restricted_html_api(self):
        for slug in ('HOU-JAX','CHI-ATL'):
            self.assertIn('PREMIUM_SECRET',self.client.get('/the-plug/2026/1/'+slug).text)
        self.assertNotIn('PREMIUM_SECRET',self.client.get('/the-plug/2026/1/BUF-NYJ').text)
        self.assertEqual(self.client.get('/api/the-plug/2026/1/BUF-NYJ/expert').status_code,403)
        self.login(2);self.assertEqual(self.client.get('/api/the-plug/2026/1/BUF-NYJ/expert').status_code,403)
        self.login(1);self.assertEqual(self.client.get('/api/the-plug/2026/1/BUF-NYJ/expert').status_code,200)
        self.assertIn('PREMIUM_SECRET',self.client.get('/the-plug/2026/1/BUF-NYJ').text)

    def test_revoked_session_denied(self):
        self.login(1)
        with app.app_context(), db():db().execute('UPDATE members SET session_version=1 WHERE id=1')
        self.assertEqual(self.client.get('/api/the-plug/2026/1/BUF-NYJ/expert').status_code,403)

    def test_expired_quotes_not_current_no_projection_mutation(self):
        with patch('expert_beta.clock',return_value=clock()+timedelta(minutes=16)):
            row=self.client.get('/api/the-plug').json['games'][0]
            self.assertFalse(row['market_current']);self.assertEqual(row['scout']['quotes'],{})
            self.assertIsNone(row['scout']['spread']['side'])
        self.assertEqual(self.store.records()[0]['scout']['spread']['label'],'Lean')

    def test_future_quotes_and_hindsight_rejected(self):
        s=fixture();s['quotes']['Spread']['captured_at_utc']=(clock()+timedelta(hours=1)).isoformat()
        with self.assertRaises(ValueError):validate_scout(s)
        s=fixture();s['sources'][0]['observed_at']=(clock()+timedelta(days=1)).isoformat()
        with self.assertRaises(ValueError):validate_scout(s)

    def test_immutable_versions_and_tamper_fail_closed(self):
        before={p:p.read_bytes() for p in self.root.glob('forecasts/**/*.json')}
        s=copy.deepcopy(self.games[0]);s['scores']['HOU']=25
        self.store.append(s)
        for p,raw in before.items():self.assertEqual(p.read_bytes(),raw)
        self.assertEqual(len(self.store.records()),4)
        p=next(iter(before));p.write_text('{}')
        self.assertEqual(self.client.get('/api/the-plug').status_code,503)

    def test_provider_unavailable_and_draft_not_publishable(self):
        with self.assertRaises(RuntimeError):generate_draft(self.games[0])
        draft=generate_draft(self.games[0],lambda payload: {**editorial_response(payload['evidence']),
                                                       'provider':'test', 'model':'fixture'})
        self.assertEqual(draft['review_status'],'pending')
        with self.assertRaises(ValueError):self.store.append(self.games[0],expert=draft)

    def test_grounding_rejects_unsupported_reference_and_projection_change(self):
        r=report(self.games[0]);r['sections'][0]['evidence_ids']=['invented']
        with self.assertRaises(ValueError):self.store.append(self.games[0],expert=r)
        r=report(self.games[0]);r['scout_sha256']='wrong'
        with self.assertRaises(ValueError):self.store.append(self.games[0],expert=r)

    def test_editorial_personnel_sources_can_be_newer_than_scout_but_not_kickoff(self):
        from expert_beta import validate_expert
        s=fixture()
        r=report(s)
        observed=(clock()+timedelta(minutes=1)).isoformat()
        generated=(clock()+timedelta(minutes=2)).isoformat()
        r["generated_at"]=generated
        r["editorial_sources"]=[{
            "name":"nflverse_personnel",
            "url":"https://github.com/nflverse/nflreadpy",
            "observed_at":observed,
        }]
        r["sections"][0]["evidence_ids"].append("nflverse_personnel")
        validate_expert(r,s)
        r["editorial_sources"][0]["observed_at"]=s["game"]["kickoff_utc"]
        with self.assertRaises(ValueError):
            validate_expert(r,s)

    def test_total_disagreement_requires_an_explanation(self):
        from expert_beta import validate_expert
        s=fixture()
        r=report(s)
        r["decision_policy"]="expected-personnel-independent-v1"
        r["total_side"]="Over"
        r["disagreement_reason"]=""
        with self.assertRaisesRegex(ValueError,"disagreement"):
            validate_expert(r,s)
        r["disagreement_reason"]="The independent matchup evidence supports a different total."
        validate_expert(r,s)
        r["total_side"]=None
        r["betting_assessment"]="The ATS lean remains defensible; totals Pass because the current injury evidence is incomplete."
        validate_expert(r,s)
        r["betting_assessment"]="The ATS lean remains defensible; the total is uncertain."
        with self.assertRaisesRegex(ValueError,"pass must be explicit"):
            validate_expert(r,s)

    def test_independent_v2_requires_explicit_pass_at_publication(self):
        from expert_beta import validate_expert
        scout = fixture()
        draft = report(scout)
        draft["decision_policy"] = "independent-before-scout-v2"
        draft["ats_side"] = None
        draft["total_side"] = None
        draft["betting_assessment"] = "Markets uncertain."
        with self.assertRaisesRegex(ValueError, "pass must be explicit"):
            validate_expert(draft, scout)
        draft["betting_assessment"] = "ATS Pass and Total Pass: evidence incomplete."
        validate_expert(draft, scout)

    def test_historical_fixture_grading_and_no_backfill(self):
        s=fixture(historical=True)
        with self.assertRaises(ValueError):self.store.append(s,kind='prospective',generated_at=s['cutoff_utc'])
        self.store.append(s,kind='historical_reconstruction')
        final={'game_id':s['game']['game_id'],'status':'final','away_score':24,'home_score':21,'source_url':'https://example.test/final','observed_at':'2025-09-08T00:00:00+00:00'}
        save_final(self.root,final)
        r=next(r for r in self.store.records() if r['kind']=='historical_reconstruction')
        result=grade(r,final)
        self.assertEqual(result['scout']['Spread']['result'],'Win')
        self.assertAlmostEqual(result['scout']['Spread']['return_units'],100/110)
        self.assertEqual(result['scout']['Total']['result'],'Push')
        self.assertEqual(result['team_score_mae'],0)
        page=self.client.get('/the-plug/2025/1/HOU-JAX')
        self.assertEqual(page.status_code,200);self.assertIn('historical_reconstruction',page.text)
        self.assertIn('24–21',page.text)

    def test_ties_missing_odds_invalid_finals(self):
        s=fixture(historical=True);s['scores']['HOU']=21.;s['quotes']['Spread'].pop('odds_a')
        r={'scout':s,'kind':'historical_reconstruction','expert':None}
        final={'game_id':s['game']['game_id'],'status':'final','away_score':21,'home_score':21,'source_url':'https://example.test/final','observed_at':'2025-09-08T00:00:00+00:00'}
        result=grade(r,final);self.assertEqual(result['straight_up'],'Tie');self.assertIsNone(result['scout']['Spread']['return_units'])
        final['away_score']=True
        with self.assertRaises(ValueError):grade(r,final)

    def test_disabled_endpoints_and_legacy_route(self):
        app.config['EXPERT_BETA_ENABLED']=False
        self.assertEqual(self.client.get('/api/the-plug').status_code,404)
        with patch.dict(app.view_functions,{'sunday_scout.sunday_scout_page':lambda:'legacy'}):
            self.assertEqual(self.client.get('/the-plug').text,'legacy')

    def test_feature_choices_frozen_and_version_route_protected(self):
        with self.assertRaises(ValueError):feature(self.root,2026,1,['BUF-NYJ','CHI-ATL'])
        r=next(r for r in self.store.records() if r['scout']['game']['away_team']=='BUF')
        self.assertNotIn('PREMIUM_SECRET',self.client.get('/the-plug/2026/1/BUF-NYJ?version='+r['version']).text)
        self.assertEqual(self.client.get('/the-plug/2026/1/BUF-NYJ?version=bad').status_code,404)

    def test_archive_is_read_once_per_request(self):
        original = Path.read_bytes
        count = 0

        def monitored(path):
            nonlocal count
            if 'forecasts' in path.parts:
                count += 1
            return original(path)

        with patch.object(Path, 'read_bytes', monitored):
            first = self.client.get('/api/the-plug')
            self.assertEqual(first.status_code, 200)
            self.assertEqual(count, len(self.games))

            second = self.client.get('/api/the-plug')
            self.assertEqual(second.status_code, 200)
            self.assertEqual(count, 2 * len(self.games))

if __name__=='__main__':unittest.main()
