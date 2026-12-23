import base64
import gzip
import http.client
import json
import sys
import tempfile
import threading
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app  # noqa: E402
import core  # noqa: E402
from app import ApiServer  # noqa: E402
from core import Store  # noqa: E402
from manage import synthetic_avatar  # noqa: E402

core.PBKDF2_ITERATIONS = 1000


class HttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        s = cls.store = Store(Path(cls.tmp.name) / 'test.sqlite3')
        s.create_user({'username': 'root', 'role': 'superadmin', 'password': 'test-fixture-pass-1'})
        cls.a = s.create_school({'name': 'A'})['id']
        cls.b = s.create_school({'name': 'B'})['id']
        s.create_user({'username': 'admin_a', 'role': 'school_admin', 'school_id': cls.a, 'password': 'AdminPassA123'})
        s.create_user({'username': 'admin_b', 'role': 'school_admin', 'school_id': cls.b, 'password': 'AdminPass1234'})
        cls.st_a = s.create_staff(cls.a, {'code': 'A1', 'full_name': 'Person A', 'consent_confirmed': True})['id']
        cls.photo_a = s.add_photo(cls.a, cls.st_a, synthetic_avatar('a'))['id']
        s.create_camera(cls.a, {'camera_key': 'a_room', 'name': 'Room', 'room': '1', 'kind': 'entry'})
        cls.token_a = s.create_token(cls.a, {'name': 'w'})['token']
        cls.server = ApiServer(('127.0.0.1', 0), s)
        cls.server.throttle.limit = 6
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(2)
        cls.store.close()
        cls.tmp.cleanup()

    def request(self, route, method='GET', body=None, headers=None, raw=None):
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        h = dict(headers or {})
        payload = raw
        if body is not None:
            payload = json.dumps(body).encode()
            h.setdefault('Content-Type', 'application/json')
        c.request(method, route, payload, h)
        r = c.getresponse()
        out = (r.status, {k.lower(): v for k, v in r.getheaders()}, r.read())
        c.close()
        return out

    def login(self, user, password):
        status, headers, body = self.request('/api/login', 'POST', {'username': user, 'password': password})
        self.assertEqual(status, 200, body)
        cookie = headers['set-cookie'].split(';')[0]
        return {'Cookie': cookie, 'X-CSRF-Token': json.loads(body)['csrf']}, headers['set-cookie']

    def support(self, auth, sid):
        status, _, body = self.request(f'/api/support/{sid}', 'POST', {}, auth)
        self.assertEqual(status, 200, body)

    def test_superadmin_sees_client_data_only_in_support_mode(self):
        auth, _ = self.login('root', 'test-fixture-pass-1')
        status, _, body = self.request(f'/api/s/{self.a}/staff', headers=auth)
        self.assertEqual(status, 403)
        self.assertTrue(json.loads(body)['support_required'])
        self.support(auth, self.a)
        self.assertEqual(self.request(f'/api/s/{self.a}/staff', headers=auth)[0], 200)
        self.assertEqual(self.request(f'/api/s/{self.b}/staff', headers=auth)[0], 403)   # only the opened client
        me = json.loads(self.request('/api/me', headers=auth)[2])
        self.assertEqual((me['user']['support']['school_id'], me['user']['support']['school_name']), (self.a, 'A'))
        self.assertTrue(any(a['action'] == 'support.open' for a in self.store.list_audit(limit=20)))
        self.assertEqual(self.request('/api/support', 'DELETE', None, auth)[0], 200)
        self.assertEqual(self.request(f'/api/s/{self.a}/staff', headers=auth)[0], 403)
        # a client's admin cannot open support mode
        tauth, _ = self.login('admin_a', 'AdminPassA123')
        self.assertEqual(self.request(f'/api/support/{self.a}', 'POST', {}, tauth)[0], 403)

    def test_login_cookie_flags_and_logout(self):
        auth, raw_cookie = self.login('root', 'test-fixture-pass-1')
        for flag in ('HttpOnly', 'SameSite=Strict', 'Path=/'):
            self.assertIn(flag, raw_cookie)
        status, _, body = self.request('/api/me', headers=auth)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)['user']['role'], 'superadmin')
        self.assertEqual(self.request('/api/logout', 'POST', {}, auth)[0], 200)
        self.assertIsNone(json.loads(self.request('/api/me', headers=auth)[2])['user'])
        self.assertEqual(self.request('/api/schools', headers=auth)[0], 401)

    def test_unauthenticated(self):
        self.assertEqual(self.request('/api/schools')[0], 401)
        self.assertEqual(self.request(f'/api/s/{self.a}/staff')[0], 401)
        self.assertEqual(self.request(f'/api/s/{self.a}/photos/{self.photo_a}')[0], 401)
        status, _, body = self.request('/api/login', 'POST', {'username': 'root', 'password': 'nope-nope-nope'})
        self.assertEqual(status, 401)
        self.assertNotIn(b'Traceback', body)

    def test_csrf_required_for_mutations(self):
        auth, _ = self.login('root', 'test-fixture-pass-1')
        no_csrf = {'Cookie': auth['Cookie']}
        self.assertEqual(self.request('/api/schools', 'POST', {'name': 'X'}, no_csrf)[0], 403)
        bad = {**no_csrf, 'X-CSRF-Token': 'forged'}
        self.assertEqual(self.request('/api/schools', 'POST', {'name': 'X'}, bad)[0], 403)

    def test_client_admin_scope(self):
        auth, _ = self.login('admin_a', 'AdminPassA123')
        self.assertEqual(self.request(f'/api/s/{self.a}/staff', headers=auth)[0], 200)
        for path in ('staff', 'staff/attendance', 'setup', 'cameras', 'export/staff.csv', 'reviews'):
            self.assertEqual(self.request(f'/api/s/{self.b}/{path}', headers=auth)[0], 404, path)
        self.assertEqual(self.request('/api/schools', 'POST', {'name': 'Z'}, auth)[0], 403)
        self.assertEqual([s['id'] for s in json.loads(self.request('/api/schools', headers=auth)[2])['schools']], [self.a])
        for gone in ('students', 'classes', 'lessons', 'attendance'):  # the pupils' part no longer exists
            self.assertEqual(self.request(f'/api/s/{self.a}/{gone}', headers=auth)[0], 404, gone)

    def test_pass_photo_is_private(self):
        tok = {'X-Ingest-Token': self.token_a}
        jpeg = b'\xff\xd8\xff\xe0' + b'\x01' * 90000
        when = (core.now_utc() - timedelta(minutes=30)).isoformat()
        status, _, body = self.request('/api/ingest', 'POST', {
            'camera_key': 'a_room', 'event_uid': 'snap1', 'event_type': 'face_match', 'verification_method': 'ai_face', 'person_code': 'A1',
            'confidence': 0.7, 'observed_at': when, 'photo_base64': base64.b64encode(jpeg).decode()}, tok)
        self.assertEqual(status, 200, body)
        eid = json.loads(body)['id']
        auth, _ = self.login('admin_a', 'AdminPassA123')
        status, headers, data = self.request(f'/api/s/{self.a}/snaps/{eid}.jpg', headers=auth)
        self.assertEqual((status, data, headers['content-type']), (200, jpeg, 'image/jpeg'))
        self.assertIn('private', headers['cache-control'])
        self.assertEqual(self.request(f'/api/s/{self.a}/snaps/{eid}.jpg')[0], 401)
        other, _ = self.login('admin_b', 'AdminPass1234')
        self.assertEqual(self.request(f'/api/s/{self.b}/snaps/{eid}.jpg', headers=other)[0], 404)
        self.assertEqual(self.request(f'/api/s/{self.a}/snaps/{eid}.jpg', headers=other)[0], 404)

    def test_worker_key_from_the_panel_works(self):
        auth, _ = self.login('admin_a', 'AdminPassA123')
        status, _, body = self.request(f'/api/s/{self.a}/worker-config', 'POST', {}, auth)
        self.assertEqual(status, 200, body)
        token = json.loads(body)['token']
        self.assertEqual(self.request('/api/worker/schedule', headers={'X-Ingest-Token': token})[0], 200)

    def test_school_admin_cannot_touch_other_school(self):
        auth, _ = self.login('admin_b', 'AdminPass1234')
        self.assertEqual(self.request(f'/api/s/{self.a}/photos/{self.photo_a}', headers=auth)[0], 404)
        self.assertEqual(self.request(f'/api/s/{self.b}/photos/{self.photo_a}', headers=auth)[0], 404)
        self.assertEqual(self.request(f'/api/s/{self.a}/staff/{self.st_a}', 'DELETE', None, auth)[0], 404)
        self.assertEqual(self.request(f'/api/s/{self.b}/staff/{self.st_a}', 'DELETE', None, auth)[0], 404)
        status, _, body = self.request('/api/users', headers=auth)
        self.assertTrue(all(u['school_id'] == self.b for u in json.loads(body)['users']))
        self.assertNotIn(b'password_hash', body)

    def test_photo_upload_and_download(self):
        auth, _ = self.login('root', 'test-fixture-pass-1')
        self.support(auth, self.a)
        png = synthetic_avatar('upload')
        status, _, body = self.request(f'/api/s/{self.a}/staff/{self.st_a}/photos', 'POST',
                                       {'data_base64': base64.b64encode(png).decode()}, auth)
        self.assertEqual(status, 200, body)
        pid = json.loads(body)['id']
        status, headers, data = self.request(f'/api/s/{self.a}/photos/{pid}', headers=auth)
        self.assertEqual((status, data), (200, png))
        self.assertEqual(headers['content-type'], 'image/png')
        self.assertEqual(headers['x-content-type-options'], 'nosniff')
        self.assertIn('no-store', headers['cache-control'])
        html = base64.b64encode(b'<html><script>alert(1)</script>').decode()
        status, _, _ = self.request(f'/api/s/{self.a}/staff/{self.st_a}/photos', 'POST', {'data_base64': html}, auth)
        self.assertEqual(status, 400)

    def test_device_token_endpoints(self):
        tok = {'X-Ingest-Token': self.token_a}
        self.assertEqual(self.request('/api/worker/roster', headers={'X-Ingest-Token': 'cat_bad'})[0], 401)
        status, _, body = self.request('/api/worker/heartbeat', 'POST', {'camera_key': 'a_room', 'ok': True, 'frames': 10}, tok)
        self.assertEqual(status, 200, body)
        status, _, body = self.request('/api/ingest', 'POST', {'camera_key': 'a_room', 'event_uid': 'h1', 'event_type': 'face_match',
                                                              'verification_method': 'ai_face', 'person_code': 'A1', 'confidence': 0.7}, tok)
        self.assertIn(json.loads(body).get('reason', 'repeat'), 'repeat')
        # a session cookie is NOT a device token and vice versa
        auth, _ = self.login('root', 'test-fixture-pass-1')
        self.assertEqual(self.request('/api/ingest', 'POST', {'camera_key': 'a_room', 'event_uid': 'h2', 'event_type': 'motion'}, auth)[0], 401)
        self.assertEqual(self.request(f'/api/s/{self.a}/staff', headers=tok)[0], 401)

    def test_security_headers(self):
        status, headers, body = self.request('/')
        self.assertEqual(status, 200)
        self.assertIn("script-src 'self'", headers['content-security-policy'])
        self.assertIn("frame-ancestors 'none'", headers['content-security-policy'])
        self.assertEqual(headers['x-frame-options'], 'DENY')
        status, headers, _ = self.request('/api/health')
        self.assertEqual(headers['cache-control'], 'no-store')
        self.assertNotIn('Python', headers.get('server', ''))

    def test_landing_cabinet_and_images(self):
        status, headers, body = self.request('/')
        self.assertIn(b'id="apply-form"', body)  # public landing with the application form
        self.assertIn(b'/landing.js', body)
        status, _, body = self.request('/app')
        self.assertEqual(status, 200)
        self.assertIn(b'/app.js', body)  # the cabinet itself
        for path in ('/landing.css', '/landing.js'):
            self.assertEqual(self.request(path)[0], 200)
        status, headers, body = self.request('/img/bot-avatar.jpg')
        self.assertEqual(status, 200)
        self.assertEqual(headers['content-type'], 'image/jpeg')
        self.assertIn('max-age', headers['cache-control'])
        self.assertTrue(body.startswith(b'\xff\xd8\xff'))
        self.assertEqual(self.request('/img/shot-today.webp')[1]['content-type'], 'image/webp')
        for bad in ('/img/missing.jpg', '/img/../core.py', '/img/x.py', '/img/../../data/x.jpg'):
            self.assertEqual(self.request(bad)[0], 404, bad)

    def test_error_before_body_is_read_still_reaches_the_browser(self):
        # A 404/401 answered without reading a big body used to reset the connection ("Failed to fetch").
        big = b'{"photo_base64":"' + b'A' * 3_000_000 + b'"}'
        for route in ('/api/no-such-route', '/api/telegram/setup'):  # unknown route; known route without login
            c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
            c.request('POST', route, big, {'Content-Type': 'application/json'})
            r = c.getresponse()
            self.assertIn(r.status, (401, 404), route)
            self.assertIn('error', json.loads(r.read()))
            c.close()

    def test_static_from_memory_with_gzip_and_etag(self):
        status, headers, body = self.request('/app.js', headers={'Accept-Encoding': 'gzip'})
        self.assertEqual((status, headers.get('content-encoding')), (200, 'gzip'))
        self.assertIn(b'async function api', gzip.decompress(body))
        self.assertEqual(headers['cache-control'], 'no-cache')
        status, headers2, body = self.request('/app.js', headers={'If-None-Match': headers['etag']})
        self.assertEqual((status, body), (304, b''))
        self.assertNotIn('content-encoding', self.request('/app.js')[1])  # plain for clients without gzip
        auth, _ = self.login('root', 'test-fixture-pass-1')
        self.support(auth, self.a)
        status, headers, body = self.request(f'/api/s/{self.a}/staff', headers={**auth, 'Accept-Encoding': 'gzip'})
        data = json.loads(gzip.decompress(body)) if headers.get('content-encoding') == 'gzip' else json.loads(body)
        self.assertEqual(data['staff'][0]['code'], 'A1')
        _, headers, _ = self.request('/api/me', headers={**auth, 'Accept-Encoding': 'gzip'})
        self.assertNotIn('content-encoding', headers)  # carries the CSRF token: never compressed

    def test_restart_needed_after_pull_without_restart(self):
        auth, _ = self.login('root', 'test-fixture-pass-1')
        self.assertFalse(json.loads(self.request('/api/me', headers=auth)[2])['restart_needed'])
        started = self.server.started_code
        self.server.started_code = 'a' * 40  # the code on disk is no longer what was started
        try:
            self.assertTrue(json.loads(self.request('/api/me', headers=auth)[2])['restart_needed'])
            if app.updates.installed():
                self.assertTrue(json.loads(self.request('/api/updates', headers=auth)[2])['installed']['restart_needed'])
        finally:
            self.server.started_code = started

    def test_bad_requests(self):
        auth, _ = self.login('root', 'test-fixture-pass-1')
        self.assertEqual(self.request('/api/schools', 'POST', None, {**auth, 'Content-Type': 'text/plain'}, raw=b'{"name":"x"}')[0], 400)
        self.assertEqual(self.request('/api/schools', 'POST', None, {**auth, 'Content-Type': 'application/json'}, raw=b'{bad')[0], 400)
        big = b'{"name":"' + b'x' * 70000 + b'"}'
        self.assertEqual(self.request('/api/schools', 'POST', None, {**auth, 'Content-Type': 'application/json'}, raw=big)[0], 400)
        self.assertEqual(self.request('/api/nope', headers=auth)[0], 404)
        self.assertEqual(self.request('/api/schools', 'DELETE', None, auth)[0], 405)
        self.assertEqual(self.request('/../core.py')[0], 404)
        self.support(auth, self.a)
        self.assertEqual(self.request(f'/api/s/{self.a}/staff/attendance?date=abc', headers=auth)[0], 400)

    def test_login_throttle(self):
        server_throttle = self.server.throttle
        server_throttle.failures.clear()
        codes = [self.request('/api/login', 'POST', {'username': 'ghost', 'password': 'wrong-password'})[0] for _ in range(8)]
        self.assertEqual(codes[-1], 429)
        server_throttle.failures.clear()


if __name__ == '__main__':
    unittest.main()
