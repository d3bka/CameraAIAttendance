import base64
import email.parser
import email.policy
import http.client
import http.server
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import core  # noqa: E402
import telegram_bot  # noqa: E402
from app import ApiServer  # noqa: E402
from core import Store  # noqa: E402

core.PBKDF2_ITERATIONS = 1000
JPEG = b'\xff\xd8\xff\xe0' + b'\x00' * 64
TOKEN = '123456789:' + 'x' * 35


class RecordingAPI:
    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail or {}

    def call(self, method, http_timeout=20, **params):
        if method == 'getMe':
            return {'ok': True, 'result': {'id': 1, 'username': 'cam_bot', 'first_name': 'Cam'}}
        self.calls.append((method, params, None))
        return self.fail.get(method, {'ok': True, 'result': True})

    def call_multipart(self, method, files, http_timeout=60, **params):
        self.calls.append((method, params, files))
        return self.fail.get(method, {'ok': True, 'result': True})


class SetupProfileTests(unittest.TestCase):
    def test_all_steps_for_both_languages_and_avatar(self):
        api = RecordingAPI()
        steps = telegram_bot.setup_profile(api, JPEG)
        self.assertTrue(all(s['ok'] for s in steps))
        methods = [(m, p.get('language_code'), (p.get('scope') or {}).get('type')) for m, p, _ in api.calls]
        for lang in (None, 'uz'):
            for m in ('setMyName', 'setMyDescription', 'setMyShortDescription'):
                self.assertIn((m, lang, None), methods)
            self.assertIn(('setMyCommands', lang, 'default'), methods)
            self.assertIn(('setMyCommands', lang, 'all_group_chats'), methods)
        method, params, files = api.calls[-1]
        self.assertEqual(method, 'setMyProfilePhoto')
        self.assertEqual(params['photo'], {'type': 'static', 'photo': 'attach://avatar'})
        self.assertEqual(files['avatar'][1], JPEG)

    def test_without_photo_skips_avatar(self):
        api = RecordingAPI()
        telegram_bot.setup_profile(api, None)
        self.assertNotIn('setMyProfilePhoto', [m for m, _, _ in api.calls])

    def test_failed_step_does_not_stop_the_rest(self):
        api = RecordingAPI(fail={'setMyName': {'ok': False, 'error_code': 429, 'description': 'Too Many Requests',
                                               'parameters': {'retry_after': 3600}}})
        steps = telegram_bot.setup_profile(api, JPEG)
        bad = [s for s in steps if not s['ok']]
        self.assertEqual(len(bad), 2)  # ru + uz name
        self.assertIn('60 мин', bad[0]['error'])
        self.assertTrue(any(s['step'] == 'Аватар' and s['ok'] for s in steps))

    def test_profile_texts_fit_telegram_limits(self):
        for p in telegram_bot.PROFILE.values():
            self.assertLessEqual(len(p['name']), 64)
            self.assertLessEqual(len(p['short_description']), 120)
            self.assertLessEqual(len(p['description']), 512)
            for cmd, desc in p['commands'] + p['group_commands']:
                self.assertRegex(cmd, r'^[a-z0-9_]{1,32}$')
                self.assertLessEqual(len(desc), 256)


class AutoProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'p.sqlite3')
        self.bot = telegram_bot.Bot(self.store, lambda: TOKEN)
        self.bot.status = 'running'

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_applied_once_per_version_with_shipped_avatar(self):
        self.bot.api = api = RecordingAPI()
        self.assertTrue(self.bot.ensure_profile())
        method, _, files = api.calls[-1]
        self.assertEqual(method, 'setMyProfilePhoto')
        self.assertTrue(files['avatar'][1].startswith(telegram_bot.JPEG_MAGIC))  # web/img/bot-avatar.jpg
        self.assertEqual(self.store.get_setting('telegram_profile_version'), str(telegram_bot.PROFILE_VERSION))
        n = len(api.calls)
        self.assertTrue(self.bot.ensure_profile())
        self.assertEqual(len(api.calls), n)  # nothing re-sent for the same version

    def test_rate_limited_name_does_not_block(self):
        self.bot.api = RecordingAPI(fail={'setMyName': {'ok': False, 'description': 'Too Many Requests'}})
        self.assertTrue(self.bot.ensure_profile())

    def test_other_failure_retries_later(self):
        self.bot.api = RecordingAPI(fail={'setMyDescription': {'ok': False, 'description': 'Bad Request'}})
        self.assertFalse(self.bot.ensure_profile())
        self.assertIsNone(self.store.get_setting('telegram_profile_version'))

    def test_waits_for_running_bot(self):
        self.bot.api, self.bot.status = RecordingAPI(), 'starting'
        self.assertFalse(self.bot.ensure_profile())
        self.assertEqual(self.bot.api.calls, [])


class MultipartTests(unittest.TestCase):
    def test_multipart_body_is_well_formed(self):
        seen = {}

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                seen['path'] = self.path
                seen['msg'] = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
                    b'Content-Type: ' + self.headers['Content-Type'].encode() + b'\r\n\r\n' + body)
                out = b'{"ok": true, "result": true}'
                self.send_response(200)
                self.send_header('Content-Length', str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=srv.handle_request, daemon=True).start()
        api = telegram_bot.TelegramAPI(TOKEN)
        api._base = f'http://127.0.0.1:{srv.server_address[1]}/bot/'
        resp = api.call_multipart('setMyProfilePhoto', {'avatar': ('avatar.jpg', JPEG, 'image/jpeg')},
                                  photo={'type': 'static', 'photo': 'attach://avatar'})
        srv.server_close()
        self.assertTrue(resp['ok'])
        self.assertEqual(seen['path'], '/bot/setMyProfilePhoto')
        parts = {p.get_param('name', header='content-disposition'): p for p in seen['msg'].iter_parts()}
        self.assertEqual(json.loads(parts['photo'].get_content()), {'type': 'static', 'photo': 'attach://avatar'})
        self.assertEqual(parts['avatar'].get_content(), JPEG)
        self.assertEqual(parts['avatar'].get_content_type(), 'image/jpeg')


class SetupEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        s = cls.store = Store(Path(cls.tmp.name) / 'test.sqlite3')
        s.create_user({'username': 'root', 'role': 'superadmin', 'password': 'test-fixture-pass-1'})
        sid = s.create_school({'name': 'A'})['id']
        s.create_user({'username': 'adm', 'role': 'school_admin', 'school_id': sid, 'password': 'AdminPass1234'})
        cls.server = ApiServer(('127.0.0.1', 0), s)
        cls.server.telegram_token_loader = lambda: TOKEN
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

    def request(self, route, method='GET', body=None, headers=None):
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        h = dict(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            h['Content-Type'] = 'application/json'
        c.request(method, route, payload, h)
        r = c.getresponse()
        out = (r.status, r.read())
        c.close()
        return out

    def login(self, user, password):
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        c.request('POST', '/api/login', json.dumps({'username': user, 'password': password}), {'Content-Type': 'application/json'})
        r = c.getresponse()
        body = json.loads(r.read())
        cookie = r.getheader('Set-Cookie').split(';')[0]
        c.close()
        return {'Cookie': cookie, 'X-CSRF-Token': body['csrf']}

    def test_superadmin_applies_profile(self):
        auth = self.login('root', 'test-fixture-pass-1')
        api = RecordingAPI()
        with mock.patch.object(telegram_bot, 'TelegramAPI', lambda token: api):
            status, body = self.request('/api/telegram/setup', 'POST',
                                        {'photo_base64': 'data:image/jpeg;base64,' + base64.b64encode(JPEG).decode()}, auth)
        self.assertEqual(status, 200, body)
        data = json.loads(body)
        self.assertTrue(data['ok'])
        self.assertEqual(data['username'], 'cam_bot')
        self.assertIn('setMyProfilePhoto', [m for m, _, _ in api.calls])
        st = json.loads(self.request('/api/telegram', headers=auth)[1])
        self.assertTrue(st['profile_at'])

    def test_rejects_non_jpeg(self):
        auth = self.login('root', 'test-fixture-pass-1')
        with mock.patch.object(telegram_bot, 'TelegramAPI', lambda token: RecordingAPI()):
            status, body = self.request('/api/telegram/setup', 'POST',
                                        {'photo_base64': base64.b64encode(b'\x89PNG\r\n\x1a\n' + b'0' * 20).decode()}, auth)
        self.assertEqual(status, 400)
        self.assertIn('JPG', json.loads(body)['error'])

    def test_school_admin_forbidden(self):
        auth = self.login('adm', 'AdminPass1234')
        self.assertEqual(self.request('/api/telegram/setup', 'POST', {}, auth)[0], 403)


if __name__ == '__main__':
    unittest.main()
