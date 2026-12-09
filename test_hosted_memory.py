"""Concurrency/response checks with isolated Flask apps only."""
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from flask import Flask
from hosted_memory import install_memory_gate


class HostedMemoryTests(unittest.TestCase):
    def test_saved_expert_review_reads_do_not_wait_for_analytics(self):
        from flask import Blueprint, abort
        app = Flask(__name__)
        review = Blueprint('expert_review', __name__, url_prefix='/owner/expert')
        @review.before_request
        def owner_only():
            from flask import request
            if request.headers.get('X-Test-Owner') != 'yes':
                abort(403)
        @review.get('/')
        def queue(): return 'saved queue'
        @review.get('/<version>')
        def detail(version): return 'saved report'
        @review.post('/<version>/approve')
        def approve(version): return 'published'
        app.register_blueprint(review)
        install_memory_gate(app)
        gate = app.extensions['hosted_analytics_gate']
        self.assertTrue(gate.acquire(blocking=False))
        try:
            with app.test_client() as client:
                for path in ('/owner/expert/', '/owner/expert/abc'):
                    self.assertEqual(client.get(path).status_code, 403)
                    self.assertEqual(client.get(path, headers={'X-Test-Owner': 'yes'}).status_code, 200)
                self.assertEqual(client.post('/owner/expert/abc/approve',
                    headers={'X-Test-Owner': 'yes'}).status_code, 503)
            self.assertFalse(gate.acquire(blocking=False))
        finally:
            gate.release()

    def test_health_remains_available_and_reports_do_not_overlap(self):
        app = Flask(__name__)
        entered, release = threading.Event(), threading.Event()
        lock = threading.Lock()
        active = maximum = 0

        @app.get('/report')
        def report():
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
            entered.set()
            release.wait(3)
            with lock:
                active -= 1
            return 'same report'

        @app.get('/healthz', endpoint='health')
        def health():
            return 'healthy'

        install_memory_gate(app)
        install_memory_gate(app)  # duplicate installation must not deadlock
        def get(path):
            with app.test_client() as client:
                return client.get(path).data
        with ThreadPoolExecutor(max_workers=4) as pool:
            first = pool.submit(get, '/report')
            try:
                self.assertTrue(entered.wait(2))
                second = pool.submit(get, '/report')
                self.assertEqual(pool.submit(get, '/healthz').result(timeout=2), b'healthy')
            finally:
                release.set()
            self.assertEqual(first.result(timeout=2), b'same report')
            self.assertEqual(second.result(timeout=2), b'same report')
        self.assertEqual(maximum, 1)

    def test_exception_releases_gate_and_exempt_endpoints_work(self):
        app = Flask(__name__)
        app.config['TESTING'] = True
        @app.get('/broken')
        def broken():
            raise ValueError('fixture')
        @app.get('/fine')
        def fine():
            return 'fine'
        install_memory_gate(app)
        with app.test_client() as client:
            with self.assertRaises(ValueError):
                client.get('/broken')
            self.assertEqual(client.get('/fine').data, b'fine')
            self.assertEqual(client.get('/missing').status_code, 404)

    def test_saturated_four_thread_pool_can_answer_health_probe(self):
        import time
        app = Flask(__name__)
        entered, release = threading.Event(), threading.Event()
        @app.get('/slow')
        def slow():
            entered.set()
            release.wait(5)
            return 'done'
        @app.get('/healthz', endpoint='health')
        def health(): return 'healthy'
        install_memory_gate(app)
        def get(path):
            with app.test_client() as client:
                response = client.get(path)
                return response.status_code, response.headers.get('Retry-After')
        with ThreadPoolExecutor(max_workers=4) as pool:
            first = pool.submit(get, '/slow')
            try:
                self.assertTrue(entered.wait(2))
                queued = [pool.submit(get, '/slow') for _ in range(3)]
                started = time.monotonic()
                self.assertEqual(pool.submit(get, '/healthz').result(timeout=3)[0], 200)
                self.assertLess(time.monotonic()-started, 3)
                self.assertEqual([f.result(timeout=2) for f in queued], [(503,'1')]*3)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=2)[0], 200)

    def test_hosted_mutation_protection_precedes_busy_admission(self):
        from test_hosting import HostingTests
        app = HostingTests().make_app()
        entered, release = threading.Event(), threading.Event()
        @app.get('/slow')
        def slow():
            entered.set(); release.wait(3)
            return 'done'
        def get():
            with app.test_client() as client: return client.get('/slow').status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(get)
            try:
                self.assertTrue(entered.wait(2))
                def forbidden():
                    with app.test_client() as client: return client.post('/refresh').status_code
                self.assertEqual(pool.submit(forbidden).result(timeout=.8), 403)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=2), 200)


class HomeCacheTests(unittest.TestCase):
    def make_app(self):
        from flask import request, session, redirect
        from hosted_memory import home_context
        app = Flask(__name__)
        app.secret_key = 'isolated-cache-tests'
        calls = []
        entered, release = threading.Event(), threading.Event()

        def build():
            calls.append(True)
            return {'title': 'Public trends'}

        @app.route('/', methods=['GET', 'HEAD', 'POST'], endpoint='home')
        def home():
            if request.method == 'HEAD':
                return '', 200
            if request.method == 'POST':
                return redirect('/research', 307)
            context = home_context(build)
            return context['title'] + ':' + session.get('viewer', 'guest')

        @app.get('/plug', endpoint='plug_page')
        def plug():
            entered.set()
            release.wait(5)
            return 'Plug'

        install_memory_gate(app)
        return app, calls, entered, release

    def test_fresh_and_stale_home_data_remain_available_during_plug(self):
        for stale in (False, True):
            with self.subTest(stale=stale):
                app, calls, entered, release = self.make_app()
                client = app.test_client()
                self.assertEqual(client.get('/').status_code, 200)
                if stale:
                    app.extensions['hosted_home_context'] = (0, app.extensions['hosted_home_context'][1])
                def plug():
                    with app.test_client() as other:
                        return other.get('/plug').status_code
                with ThreadPoolExecutor(max_workers=2) as pool:
                    running = pool.submit(plug)
                    try:
                        self.assertTrue(entered.wait(2))
                        response = client.get('/')
                        self.assertEqual(response.status_code, 200)
                        self.assertIn(b'Public trends', response.data)
                        self.assertEqual(len(calls), 1)
                        self.assertEqual(client.head('/').status_code, 200)
                        self.assertEqual(client.post('/').status_code, 307)
                    finally:
                        release.set()
                    self.assertEqual(running.result(timeout=2), 200)

    def test_cache_does_not_share_member_rendering_and_refreshes_when_free(self):
        app, calls, _, _ = self.make_app()
        first, second = app.test_client(), app.test_client()
        with first.session_transaction() as session:
            session['viewer'] = 'first-member'
        with second.session_transaction() as session:
            session['viewer'] = 'second-member'
        self.assertEqual(first.get('/').data, b'Public trends:first-member')
        self.assertEqual(second.get('/').data, b'Public trends:second-member')
        self.assertEqual(app.test_client().get('/').data, b'Public trends:guest')
        self.assertEqual(len(calls), 1)
        app.extensions['hosted_home_context'] = (0, app.extensions['hosted_home_context'][1])
        self.assertEqual(second.get('/').status_code, 200)
        self.assertEqual(len(calls), 2)

    def test_cold_home_does_not_bypass_memory_guard(self):
        app, calls, entered, release = self.make_app()
        def plug():
            with app.test_client() as client:
                return client.get('/plug').status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            running = pool.submit(plug)
            try:
                self.assertTrue(entered.wait(2))
                response = app.test_client().get('/')
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.headers['Retry-After'], '1')
                self.assertEqual(calls, [])
            finally:
                release.set()
            self.assertEqual(running.result(timeout=2), 200)
        self.assertEqual(app.test_client().get('/').status_code, 200)
        self.assertEqual(len(calls), 1)


class ScoreNetworkAdmissionTests(unittest.TestCase):
    def test_network_wait_allows_plug_but_parsing_waits_for_gate(self):
        from hosted_memory import analytics_network_wait
        app = Flask(__name__)
        downloading, download_done = threading.Event(), threading.Event()
        plug_entered, plug_done, parsed = threading.Event(), threading.Event(), threading.Event()
        @app.get('/scores')
        def scores():
            with analytics_network_wait():
                downloading.set()
                download_done.wait(4)
            parsed.set()
            return 'scores'
        @app.get('/plug')
        def plug():
            plug_entered.set()
            plug_done.wait(4)
            return 'plug'
        install_memory_gate(app)
        def get(path):
            with app.test_client() as client:
                return client.get(path).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            score_request = pool.submit(get,'/scores')
            try:
                self.assertTrue(downloading.wait(1))
                plug_request = pool.submit(get,'/plug')
                self.assertTrue(plug_entered.wait(1))
                download_done.set()
                self.assertFalse(parsed.wait(.1))
                plug_done.set()
                self.assertEqual(plug_request.result(timeout=2),200)
                self.assertEqual(score_request.result(timeout=2),200)
                self.assertTrue(parsed.is_set())
            finally:
                download_done.set(); plug_done.set()
        self.assertEqual(app.test_client().get('/plug').status_code,200)

    def test_reacquisition_timeout_skips_parsing_and_does_not_overrelease(self):
        from hosted_memory import analytics_network_wait
        app = Flask(__name__)
        downloading, download_done, plug_entered, plug_done = (threading.Event() for _ in range(4))
        parsed = []
        @app.get('/scores')
        def scores():
            with analytics_network_wait():
                downloading.set(); download_done.wait(4)
            parsed.append(True)
            return 'scores'
        @app.get('/plug')
        def plug():
            plug_entered.set(); plug_done.wait(4)
            return 'plug'
        install_memory_gate(app)
        def get(path):
            with app.test_client() as client:
                return client.get(path).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            score_request=pool.submit(get,'/scores')
            try:
                self.assertTrue(downloading.wait(1))
                plug_request=pool.submit(get,'/plug')
                self.assertTrue(plug_entered.wait(1))
                download_done.set()
                self.assertEqual(score_request.result(timeout=2),503)
                self.assertEqual(parsed,[])
            finally:
                download_done.set(); plug_done.set()
            self.assertEqual(plug_request.result(timeout=2),200)
        self.assertEqual(app.test_client().get('/plug').status_code,200)

    def test_network_failure_releases_gate_and_local_mode_needs_no_gate(self):
        from hosted_memory import analytics_network_wait
        app=Flask(__name__)
        app.config['TESTING']=True
        @app.get('/scores')
        def scores():
            with analytics_network_wait():
                raise OSError('mock feed timeout')
        @app.get('/fine')
        def fine(): return 'ok'
        install_memory_gate(app)
        with app.test_client() as client:
            with self.assertRaises(OSError):
                client.get('/scores')
            self.assertEqual(client.get('/fine').status_code,200)
        with analytics_network_wait():
            pass


class NavigationLoadingTests(unittest.TestCase):
    def test_html_navigation_gets_private_loading_page_without_template_work(self):
        app=Flask(__name__)
        entered,release=threading.Event(),threading.Event()
        @app.get('/',endpoint='home')
        def home(): return 'home'
        @app.get('/slow')
        def slow():
            entered.set(); release.wait(8)
            return 'heavy'
        @app.get('/research')
        def research(): return 'results'
        @app.context_processor
        def expensive_context():
            self.fail('Loading page ran expensive template processors')
        install_memory_gate(app)
        def heavy():
            with app.test_client() as client:return client.get('/slow').status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            running=pool.submit(heavy)
            try:
                self.assertTrue(entered.wait(1))
                response=app.test_client().get('/research?window=5&private=do-not-echo',headers={'Accept':'text/html'})
                self.assertEqual(response.status_code,503)
                self.assertEqual(response.mimetype,'text/html')
                self.assertIn(b'Loading your page',response.data)
                self.assertNotIn(b'This report is busy',response.data)
                self.assertNotIn(b'do-not-echo',response.data)
                self.assertIn(b'analytics_loading.js',response.data)
                self.assertEqual(response.headers['Retry-After'],'2')
                self.assertIn('no-store',response.headers['Cache-Control'])
                self.assertIn('noindex',response.headers['X-Robots-Tag'])
            finally:release.set()
            self.assertEqual(running.result(timeout=2),200)
        self.assertEqual(app.test_client().get('/research',headers={'Accept':'text/html'}).data,b'results')

    def test_api_download_and_post_requests_do_not_get_navigation_retries(self):
        app=Flask(__name__)
        entered,release=threading.Event(),threading.Event()
        @app.get('/slow')
        def slow():
            entered.set();release.wait(12)
            return 'heavy'
        @app.route('/research',methods=['GET','POST'])
        def research():return 'results'
        @app.get('/api/research')
        def api():return 'json'
        install_memory_gate(app)
        def heavy():
            with app.test_client() as client:return client.get('/slow').status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            running=pool.submit(heavy)
            try:
                self.assertTrue(entered.wait(1))
                client=app.test_client()
                for path,headers,method in [('/research',{'Accept':'application/json'},'GET'),
                        ('/api/research',{'Accept':'text/html'},'GET'),
                        ('/research?download=1',{'Accept':'text/html'},'GET'),
                        ('/research',{'Accept':'text/html'},'POST')]:
                    response=client.open(path,headers=headers,method=method)
                    self.assertEqual(response.status_code,503)
                    self.assertEqual(response.headers['Retry-After'],'1')
                    self.assertNotIn(b'analytics_loading.js',response.data)
            finally:release.set()
            self.assertEqual(running.result(timeout=2),200)
class DeferredHomeAnalyticsTests(unittest.TestCase):
    def test_slate_loads_while_fragment_is_busy_then_trends_recover(self):
        from unittest.mock import patch
        from wsgi import app

        gate = app.extensions['hosted_analytics_gate']
        with patch.dict(app.extensions, {'hosted_home_context': None}), \
                patch('active_trends.load_highlights', return_value=[]) as trends, \
                patch('emerging_alerts.home_dog_alert', return_value=None), \
                patch('fan_views.data_freshness', return_value={}):
            client = app.test_client()
            self.assertTrue(gate.acquire(blocking=False))
            try:
                home = client.get('/')
                self.assertEqual(home.status_code, 200)
                self.assertIn('NFL Scores &amp; Matchups', home.text)
                self.assertIn('data-url="/api/home-analytics"', home.text)
                fragment = client.get('/api/home-analytics')
                self.assertEqual(fragment.status_code, 503)
                self.assertEqual(fragment.headers['Retry-After'], '1')
                trends.assert_not_called()
            finally:
                gate.release()
            fragment = client.get('/api/home-analytics')
            self.assertEqual(fragment.status_code, 200)
            self.assertIn('See All Hot Trends', fragment.text)
            self.assertEqual(fragment.headers['Cache-Control'], 'no-store')
            self.assertEqual(client.get('/api/home-analytics').status_code, 200)
            trends.assert_called_once()
