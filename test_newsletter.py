import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from flask import Flask
from membership import init_membership, db
from newsletter import send_issue, signer


class NewsletterTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        with patch.dict('os.environ', {'TREND_FINDAH_DATABASE':str(Path(self.temp.name)/'members.sqlite3'),
            'TREND_FINDAH_SECRET_KEY':'test-secret', 'TREND_FINDAH_NEWSLETTER_ENABLED':'false'}):
            self.app=Flask(__name__,instance_path=self.temp.name)
            self.app.add_url_rule('/', 'home',lambda:'public')
            self.app.add_url_rule('/_test/community', endpoint='community.discussion', view_func=lambda: 'public')
            for endpoint in ['expert_review.queue','huddle_leaderboard.index','trend_finder','plug_page','trends_page','sunday_page','sunday_results_page','conspiracy_dungeon_page','scout4.teams_page','scout4.players_page','scout4.ratings_page','sunday_scout.sunday_scout_page','fans.fantasy']:
                self.app.add_url_rule('/'+endpoint,endpoint,lambda:'public')
            self.app.add_url_rule('/matchup/<game_id>','fans.matchup',lambda game_id:'public')
            init_membership(self.app)
        self.app.config.update(NEWSLETTER_AUTO_DRAFT_ENABLED=False,TESTING=True,RESEND_API_KEY='fake-test-key',NEWSLETTER_ADDRESS='Test address only',NEWSLETTER_ENABLED=False)
        with self.app.app_context():
            with db():
                for email,opt,frequency in [('owner@example.com',1,'weekly'),('weekly@example.com',1,'weekly'),('monthly@example.com',1,'monthly'),('out@example.com',0,'weekly')]:
                    db().execute('INSERT INTO members(email,password_hash,newsletter_opt_in,newsletter_frequency) VALUES(?,?,?,?)',(email,'unused',opt,frequency))
                db().execute('INSERT INTO site_owners VALUES(1)')
        self.client=self.app.test_client()
        self.login_owner()

    def tearDown(self):
        self.temp.cleanup()

    def login_owner(self):
        with self.client.session_transaction() as session:
            session['member_id']=1
            session['member_version']=0

    def csrf(self,path='/newsletter/manage'):
        response=self.client.get(path)
        return re.search('name="csrf_token" value="([^"]+)"',response.text).group(1)

    def draft(self,**changes):
        data={'subject':'Weekly prediction highlights','frequency':'weekly','predictions':'Published prediction highlights with saved evidence.','matchups':'Upcoming games','trends':'Notable trends','csrf_token':self.csrf()}
        data.update(changes)
        return self.client.post('/newsletter/manage',data=data)

    def approved_issue(self):
        response=self.draft();issue_id=int(response.location.rsplit('/',1)[1])
        token=self.csrf('/newsletter/issues/'+str(issue_id))
        self.assertEqual(self.client.post(f'/newsletter/issues/{issue_id}/approve',data={'csrf_token':token}).status_code,302)
        return issue_id

    def test_owner_can_choose_eligible_feature_without_sending(self):
        response=self.draft()
        issue_id=int(response.location.rsplit('/',1)[1])
        token=self.csrf('/newsletter/issues/'+str(issue_id))
        choice={'key':'verified-game','label':'BUF @ KC','pick':'Plug: ATS: BUF +3',
                'content':"BUF @ KC\nPlug: ATS: BUF +3\nExpert: BUF\nThe Expert's Take: Saved approved report.\nhttps://example.com/game",'versions':['v1']}
        with patch('newsletter.featured_choices',return_value=[choice]):
            response=self.client.post(f'/newsletter/issues/{issue_id}/featured',
                data={'csrf_token':token,'featured_game':'verified-game'})
        self.assertEqual(response.status_code,302)
        with self.app.app_context():
            issue=db().execute('SELECT * FROM newsletter_issues WHERE id=?',(issue_id,)).fetchone()
            sections=json.loads(issue['sections'])
            self.assertEqual(sections['predictions'],choice['content'])
            self.assertEqual(sections['trends'],'Notable trends')
            self.assertEqual(issue['status'],'draft')
            self.assertEqual(db().execute('SELECT COUNT(*) FROM newsletter_deliveries').fetchone()[0],0)
        with patch('newsletter.featured_choices',return_value=[]):
            response=self.client.post(f'/newsletter/issues/{issue_id}/featured',
                data={'csrf_token':token,'featured_game':'verified-game'})
        self.assertEqual(response.status_code,409)

    def test_feature_selector_cannot_change_approved_issue(self):
        issue_id=self.approved_issue()
        token=self.csrf('/newsletter/issues/'+str(issue_id))
        response=self.client.post(f'/newsletter/issues/{issue_id}/featured',
            data={'csrf_token':token,'featured_game':'anything'})
        self.assertEqual(response.status_code,409)

    def provider(self):
        from io import BytesIO
        return BytesIO(b'{"id":"provider-123"}')



    def test_editorial_revision_preserves_sent_issue_and_avoids_duplicates(self):
        issue_id = self.approved_issue()
        with self.app.app_context():
            original = db().execute(
                'SELECT sections, subject FROM newsletter_issues WHERE id=?',
                (issue_id,)).fetchone()
            with db():
                db().execute(
                    'INSERT INTO newsletter_generated(frequency,period,issue_id,metadata) '
                    'VALUES(?,?,?,?)',
                    ('weekly','test-week',issue_id,'{}'))
        featured = ('IND @ HOU\\nScout: receipt pending\\nExpert: ATS: IND · Total: Over\\n'
                    "Expert's take: Indianapolis can pressure Houston's quarterback "
                    'while the Texans protect the pocket.\\nhttps://trendfindah.com/the-plug/2026/11/IND-HOU')
        with patch('newsletter_draft.period_key',return_value='test-week'), \
             patch('newsletter_draft.build_draft',
                   return_value=({'predictions':featured},{})):
            preview = self.app.test_cli_runner().invoke(args=['newsletter-editorial-revision'])
            self.assertEqual(preview.exit_code,0,preview.output)
            self.assertIn('PREVIEW ONLY',preview.output)
            with self.app.app_context():
                self.assertEqual(db().execute('SELECT COUNT(*) FROM newsletter_issues').fetchone()[0],1)
            saved = self.app.test_cli_runner().invoke(args=['newsletter-editorial-revision','--execute'])
            self.assertEqual(saved.exit_code,0,saved.output)
            repeat = self.app.test_cli_runner().invoke(args=['newsletter-editorial-revision','--execute'])
            self.assertEqual(repeat.exit_code,0,repeat.output)
            self.assertIn('no duplicate created',repeat.output)
        with self.app.app_context():
            rows = db().execute('SELECT * FROM newsletter_issues ORDER BY id').fetchall()
            self.assertEqual(len(rows),2)
            self.assertEqual(rows[0]['sections'],original['sections'])
            self.assertEqual(rows[0]['status'],'approved')
            self.assertEqual(rows[1]['status'],'draft')
            self.assertEqual(json.loads(rows[1]['sections'])['predictions'],featured)
            self.assertEqual(db().execute('SELECT COUNT(*) FROM newsletter_generated').fetchone()[0],1)


    def test_weekly_preview_formats_plug_and_expert_consistently(self):
        sections = {
            'predictions': (
                'IND @ HOU · Thu Nov 19, 08:15 PM ET\\n'
                'Plug: ATS: Unavailable (receipt pending) · Total: Unavailable (receipt pending)\\n'
                'Expert: ATS: IND · Total: Over\\n'
                "Expert's take: The Colts can keep the chains moving.\\n"
                'https://trendfindah.com/the-plug/2026/11/IND-HOU'
            ),
            'trends':'', 'matchups':'', 'expert':'', 'updates':''
        }
        response = self.draft(**sections)
        self.assertEqual(response.status_code,302)
        preview = self.client.get(response.location+'/preview')
        self.assertEqual(preview.status_code,200)
        self.assertIn('<strong>Plug:</strong>',preview.text)
        self.assertIn('<strong>Expert:</strong>',preview.text)
        self.assertNotIn('>Plug: ATS:',preview.text)
        self.assertNotIn('font-size:14px;line-height:1.55;margin:7px 0">Plug:',preview.text)

    def test_weekly_preview_clickable_legacy_and_modern_links(self):
        origin = self.app.config['PUBLIC_ORIGIN'].rstrip('/')
        old_url = origin + '/matchup/2026_07_NE_CHI'
        new_url = origin + '/matchup/2026_08_DAL_PHI'
        trend_url = origin + '/trend-finder?research_team=MIN'

        old = 'NE @ CHI · Thursday night\n' + old_url
        modern = (
            'SUNDAY NIGHT · DAL at PHI\n'
            'Sun, Oct 25 · 8:20 PM ET\n'
            'The Cowboys visit the Eagles.\n' + new_url
        )
        trends = 'MIN — SU: 10 Straight Wins\n' + trend_url

        response = self.draft(
            matchups=old + '\n\n' + modern,
            trends=trends,
        )
        self.assertEqual(response.status_code, 302)

        preview = self.client.get(response.location + '/preview')
        self.assertEqual(preview.status_code, 200)

        for url in (old_url, new_url, trend_url):
            self.assertIn('href="' + url + '"', preview.text)
            self.assertNotIn('>' + url + '</p>', preview.text)

        headings = (
            '01 / THE PLUG',
            '02 / HOT RIGHT NOW',
            '03 / AROUND THE LEAGUE',
            '04 / THE HUDDLE',
        )
        positions = [preview.text.index(h) for h in headings]
        self.assertEqual(positions, sorted(positions))


    def test_weekly_live_preview_is_read_only(self):
        sections = {
            'predictions': 'The featured Expert pick is being prepared.',
            'trends': 'No current trends',
            'matchups': 'No scheduled matchups',
            'expert': '', 'updates': ''
        }
        with patch('newsletter_draft.build_draft',
                   return_value=(sections, {'warnings': []})) as builder:
            response = self.client.get('/newsletter/weekly/preview')
        self.assertEqual(response.status_code, 200)
        self.assertIn('THE WEEKLY PLUG', response.text)
        self.assertEqual(builder.call_count, 1)
        with self.app.app_context():
            self.assertEqual(
                db().execute('SELECT COUNT(*) FROM newsletter_generated')
                    .fetchone()[0], 0
            )

    def test_monthly_editorial_layout_and_huddle_promo(self):
        origin = self.app.config['PUBLIC_ORIGIN'].rstrip('/')
        archive = origin + '/newsletter/results/2026/10?at=1793000000'
        matchup = origin + '/matchup/2026_07_NE_CHI'
        issue = self.draft(
            frequency='monthly',
            subject='The Monthly Plug · October 2026',
            predictions='October 2026 · Verified results.\n'
                        + archive + '\n\n'
                        + 'Oct 22: NE 24 – CHI 30\n' + matchup,
            matchups='THURSDAY NIGHT FOOTBALL · NE at CHI\n'
                     'Thursday night in Chicago.\n' + matchup
        )
        self.assertEqual(issue.status_code, 302)
        preview = self.client.get(issue.location + '/preview')
        self.assertEqual(preview.status_code, 200)
        for expected in ('THE MONTHLY PLUG', '01 / MONTH IN REVIEW',
                         '02 / TREND SPOTLIGHT', '03 / LOOKING AHEAD',
                         '04 / THE HUDDLE', 'Create a free league'):
            self.assertIn(expected, preview.text)
        for url in (archive, matchup,
                    origin + '/huddle/leagues/start/create',
                    origin + '/huddle/leagues/start/join'):
            self.assertIn('href="' + url + '"', preview.text)

    def test_closed_month_result_archive_links_remain_valid(self):
        from datetime import datetime, timezone
        at = int(datetime(2025, 11, 1, 13, tzinfo=timezone.utc).timestamp())
        self.assertEqual(self.client.get(f'/newsletter/results/2025/10?at={at}').status_code, 200)
        self.assertEqual(self.client.get(f'/newsletter/results/2025/11?at={at}').status_code, 200)
        self.assertEqual(self.client.get(f'/newsletter/results/2025/09?at={at}').status_code, 400)


    def test_monthly_archive_uses_reported_month_and_dynamic_dates(self):
        from datetime import datetime, timezone

        cases = [
            (2025, 10, datetime(2025, 11, 1, 13, tzinfo=timezone.utc),
             "October 2025", "Oct 1 – Oct 31, 2025"),
            (2025, 10, datetime(2025, 10, 24, 13, tzinfo=timezone.utc),
             "October 2025", "Oct 1 – Oct 24, 2025"),
            (2025, 12, datetime(2026, 1, 1, 14, tzinfo=timezone.utc),
             "December 2025", "Dec 1 – Dec 31, 2025"),
        ]

        with patch('newsletter_draft.completed_month_games', return_value=[]):
            for year, month, date, heading, coverage in cases:
                with self.subTest(year=year, month=month, date=date):
                    at = int(date.timestamp())
                    response = self.client.get(
                        f'/newsletter/results/{year}/{month}?at={at}'
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(
                        heading + " — Recorded NFL Results", response.text
                    )
                    self.assertIn(coverage, response.text)
                    self.assertNotIn("Weeks 4–7", response.text)

    def test_owner_only_and_csrf(self):
        self.assertEqual(self.client.post('/newsletter/manage',data={}).status_code,400)
        self.client=self.app.test_client()
        self.assertEqual(self.client.get('/newsletter/manage').status_code,403)
        with self.client.session_transaction() as session:session['member_id']=2
        self.assertEqual(self.client.get('/newsletter/manage').status_code,403)

    def test_draft_validation_preview_order_and_escape(self):
        self.assertEqual(self.draft(frequency='daily').status_code,400)
        self.assertEqual(self.draft(predictions='short').status_code,400)
        response=self.draft(predictions='<script>alert(1)</script> Prediction evidence.')
        preview=self.client.get(response.location+'/preview')
        self.assertEqual(preview.status_code,200)
        self.assertIn('&lt;script&gt;',preview.text)
        self.assertNotIn('<script>',preview.text)
        self.assertLess(preview.text.index('&lt;script&gt;'), preview.text.index('Upcoming games'))
        self.assertEqual(preview.headers['Cache-Control'],'no-store')

    def test_opt_in_frequency_and_duplicate_protection(self):
        issue_id=self.approved_issue()
        with self.app.app_context(),patch('newsletter.urlopen',side_effect=lambda *a,**k:self.provider()) as provider,patch('newsletter.time.sleep'):
            self.app.config['NEWSLETTER_ENABLED']=True
            self.assertEqual(send_issue(issue_id),(2,0,0))
            self.assertEqual(send_issue(issue_id),(0,0,0))
            self.assertEqual(provider.call_count,2)
            emails=[json.loads(call.args[0].data)['to'][0] for call in provider.call_args_list]
            self.assertEqual(set(emails),{'owner@example.com','weekly@example.com'})
            payload=json.loads(provider.call_args.args[0].data)
            self.assertIn('List-Unsubscribe-Post',payload['headers'])
            self.assertIn('Test address only',payload['text'])

    def test_drafts_edit_until_approved(self):
        response=self.draft();path=response.location
        csrf=self.csrf(path+'/edit')
        updated=self.client.post(path+'/edit',data={'subject':'Updated prediction highlights','frequency':'monthly','predictions':'Updated published prediction evidence.','csrf_token':csrf})
        self.assertEqual(updated.status_code,302)
        self.assertIn('Updated prediction highlights',self.client.get(path).text)
        self.client.post(path+'/approve',data={'csrf_token':self.csrf(path)})
        self.assertEqual(self.client.get(path+'/edit').status_code,409)

    def test_manual_unsubscribe_requires_csrf(self):
        with self.app.app_context():token=signer().dumps(2)
        path='/newsletter/unsubscribe/'+token
        response=self.client.get(path)
        csrf=re.search('name="csrf_token" value="([^\"]+)"',response.text).group(1)
        self.assertEqual(self.client.post(path,data={'csrf_token':csrf}).status_code,200)
        with self.app.app_context():
            self.assertEqual(db().execute('SELECT newsletter_opt_in FROM members WHERE id=2').fetchone()[0],0)

    def test_disabled_sending_dry_run_and_no_email_on_approval(self):
        with patch('newsletter.urlopen') as provider:
            issue_id=self.approved_issue()
            with self.app.app_context():
                with self.assertRaises(ValueError):send_issue(issue_id)
            result=self.app.test_cli_runner().invoke(args=['newsletter-send',str(issue_id)])
            self.assertEqual(result.exit_code,0)
            self.assertIn('No email sent',result.output)
            self.assertEqual(provider.call_count,0)
        self.app.config.update(NEWSLETTER_ENABLED=True,NEWSLETTER_ADDRESS='')
        result=self.app.test_cli_runner().invoke(args=['newsletter-send',str(issue_id),'--send'])
        self.assertNotEqual(result.exit_code,0)

    def test_unsubscribe_get_is_safe_and_post_suppresses_without_login(self):
        with self.app.app_context():token=signer().dumps(2)
        client=self.app.test_client();path='/newsletter/unsubscribe/'+token
        self.assertEqual(client.get(path).status_code,200)
        with self.app.app_context():self.assertEqual(db().execute('SELECT newsletter_opt_in FROM members WHERE id=2').fetchone()[0],1)
        self.assertEqual(client.post(path,data={}).status_code,400)
        self.assertEqual(client.post(path,data={'List-Unsubscribe':'One-Click'}).status_code,200)
        self.assertEqual(client.post(path,data={'List-Unsubscribe':'One-Click'}).status_code,200)
        with self.app.app_context():self.assertEqual(db().execute('SELECT newsletter_opt_in FROM members WHERE id=2').fetchone()[0],0)
        self.assertEqual(client.get('/newsletter/unsubscribe/bad-token').status_code,400)

    def test_uncertain_retry_uses_identical_key_and_payload(self):
        from urllib.error import URLError
        issue_id=self.approved_issue();self.app.config['NEWSLETTER_ENABLED']=True
        with self.app.app_context(),patch('newsletter.time.sleep'):
            with patch('newsletter.urlopen',side_effect=URLError('test outage')) as failed:
                self.assertEqual(send_issue(issue_id),(0,0,2))
                request_before=failed.call_args_list[0].args[0]
            with patch('newsletter.urlopen',side_effect=lambda *a,**k:self.provider()) as retried:
                self.assertEqual(send_issue(issue_id),(2,0,0))
                request_after=retried.call_args_list[0].args[0]
            self.assertEqual(request_before.data,request_after.data)
            self.assertEqual(request_before.get_header('Idempotency-key'),request_after.get_header('Idempotency-key'))

    def test_opt_out_rechecked_before_retry_and_audience_is_frozen(self):
        from urllib.error import URLError
        issue_id=self.approved_issue();self.app.config['NEWSLETTER_ENABLED']=True
        with self.app.app_context(),patch('newsletter.time.sleep'):
            with patch('newsletter.urlopen',side_effect=URLError('test outage')):send_issue(issue_id)
            with db():
                db().execute('UPDATE members SET newsletter_opt_in=0 WHERE id=2')
                db().execute('INSERT INTO members(email,password_hash,newsletter_opt_in) VALUES("late@example.com","unused",1)')
            with patch('newsletter.urlopen',side_effect=lambda *a,**k:self.provider()) as provider:
                self.assertEqual(send_issue(issue_id),(1,1,0))
                self.assertEqual(provider.call_count,1)

    def test_cancellation_and_expired_idempotency_window(self):
        from urllib.error import URLError
        issue_id=self.approved_issue();self.app.config['NEWSLETTER_ENABLED']=True
        with self.app.app_context(),patch('newsletter.time.sleep'):
            with patch('newsletter.urlopen',side_effect=URLError('test outage')):send_issue(issue_id)
            with db():db().execute('UPDATE newsletter_deliveries SET attempted_at=0')
            with patch('newsletter.urlopen') as provider:
                self.assertEqual(send_issue(issue_id),(0,0,2));self.assertEqual(provider.call_count,0)
        token=self.csrf('/newsletter/issues/'+str(issue_id))
        self.client.post(f'/newsletter/issues/{issue_id}/cancel',data={'csrf_token':token})
        with self.app.app_context():
            with self.assertRaises(ValueError):send_issue(issue_id)

    def test_live_cli_works_without_request_context(self):
        issue_id=self.approved_issue();self.app.config['NEWSLETTER_ENABLED']=True
        with patch('newsletter.urlopen',side_effect=lambda *a,**k:self.provider()),patch('newsletter.time.sleep'):
            result=self.app.test_cli_runner().invoke(args=['newsletter-send',str(issue_id),'--send'])
        self.assertEqual(result.exit_code,0,result.output)
        self.assertIn('Provider accepted: 2',result.output)


if __name__=='__main__':unittest.main()
