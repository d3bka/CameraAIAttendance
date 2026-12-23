import http.client
import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import core  # noqa: E402
from app import ApiServer  # noqa: E402
from core import AuthError, Forbidden, InputError, NotFound, Store  # noqa: E402

core.PBKDF2_ITERATIONS = 1000


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'db.sqlite3')
        self.root = self.store.create_user({'username': 'root', 'role': 'superadmin', 'password': 'SuperSecret123'})['user']
        self.sid = self.store.create_school({'name': 'A'})['id']
        self.other = self.store.create_school({'name': 'B'})['id']

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()


class InviteTests(Base):
    def test_invite_lifecycle(self):
        inv = self.store.create_invite({'role': 'school_admin', 'school_id': self.sid, 'full_name': 'Директор'}, self.root)
        info = self.store.invite_info(inv['token'])
        self.assertEqual((info['role'], info['school_name']), ('school_admin', 'A'))
        with self.assertRaises(InputError):
            self.store.accept_invite(inv['token'], {'username': 'director', 'password': 'short'})
        user = self.store.accept_invite(inv['token'], {'username': 'director', 'password': 'DirectorPass1'})
        self.assertEqual((user['role'], user['school_id']), ('school_admin', self.sid))
        self.assertEqual(self.store.authenticate('director', 'DirectorPass1')['id'], user['id'])
        with self.assertRaises(NotFound):          # one-time
            self.store.accept_invite(inv['token'], {'username': 'director2', 'password': 'DirectorPass1'})
        with self.assertRaises(NotFound):
            self.store.invite_info('inv_forged')
        with self.store.connect() as db:            # nothing secret stored in clear text
            self.assertNotIn(inv['token'], [r[0] for r in db.execute('SELECT token_hash FROM invites')])

    def test_invite_permissions_and_expiry(self):
        admin = self.store.create_user({'username': 'adm', 'role': 'school_admin', 'school_id': self.sid})['user']
        with self.assertRaises(InputError):
            self.store.create_invite({'role': 'superadmin', 'school_id': self.sid, 'full_name': 'X'}, admin)
        with self.assertRaises(Forbidden):
            self.store.create_invite({'role': 'school_admin', 'school_id': self.other, 'full_name': 'X'}, admin)
        inv = self.store.create_invite({'role': 'school_admin', 'school_id': self.sid, 'full_name': 'Кадры'}, admin)
        with self.store.connect() as db:
            db.execute('UPDATE invites SET expires_at=?', ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),))
        with self.assertRaises(NotFound):
            self.store.accept_invite(inv['token'], {'username': 'tch', 'password': 'TeacherPass1'})

    def test_reset_link(self):
        t = self.store.create_user({'username': 'tch', 'role': 'school_admin', 'school_id': self.sid, 'password': 'OldPassword1'})['user']
        token, _ = self.store.create_session(t['id'])
        inv = self.store.create_reset_invite(t['id'], self.root)
        self.assertEqual(self.store.invite_info(inv['token'])['username'], 'tch')
        self.store.accept_invite(inv['token'], {'password': 'NewPassword1'})
        self.assertIsNone(self.store.session_user(token))            # old sessions killed
        with self.assertRaises(AuthError):
            self.store.authenticate('tch', 'OldPassword1')
        self.assertTrue(self.store.authenticate('tch', 'NewPassword1'))


class ApplicationTests(Base):
    def test_submit_and_approve(self):
        with self.assertRaises(InputError):
            self.store.submit_application({'school_name': 'Школа 7', 'contact_name': 'Иван'})          # no contact
        with self.assertRaises(InputError):
            self.store.submit_application({'school_name': 'Школа 7', 'contact_name': 'Иван', 'phone': 'call me'})
        self.store.submit_application({'school_name': 'Spam', 'contact_name': 'Bot', 'phone': '1', 'website': 'x'})
        self.assertEqual(self.store.list_applications(), [])                                          # honeypot
        self.store.submit_application({'school_name': 'Школа 7', 'contact_name': 'Иван', 'phone': '+998 90 123-45-67',
                                       'city': 'Ташкент', 'students_estimate': '800'})
        aid = self.store.list_applications()[0]['id']
        res = self.store.decide_application(aid, 'approve', self.root)
        self.assertEqual(res['school']['name'], 'Школа 7')
        self.assertEqual(self.store.invite_info(res['invite']['token'])['role'], 'school_admin')
        with self.assertRaises(NotFound):
            self.store.decide_application(aid, 'approve', self.root)
        self.store.submit_application({'school_name': 'Школа 7', 'contact_name': 'Пётр', 'email': 'p@school.uz'})
        aid2 = self.store.list_applications()[0]['id']
        self.assertNotEqual(self.store.decide_application(aid2, 'approve', self.root)['school']['name'], 'Школа 7')


class HttpOnboardingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        s = cls.store = Store(Path(cls.tmp.name) / 't.sqlite3')
        s.create_user({'username': 'root', 'role': 'superadmin', 'password': 'test-fixture-pass-1'})
        cls.sid = s.create_school({'name': 'A'})['id']
        cls.server = ApiServer(('127.0.0.1', 0), s)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.store.close()
        cls.tmp.cleanup()

    def req(self, route, method='GET', body=None, headers=None, raw=None):
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        h = dict(headers or {})
        payload = raw
        if body is not None:
            payload = json.dumps(body).encode()
            h['Content-Type'] = 'application/json'
        c.request(method, route, payload, h)
        r = c.getresponse()
        out = (r.status, {k.lower(): v for k, v in r.getheaders()}, r.read())
        c.close()
        return out

    def login(self):
        st, hd, body = self.req('/api/login', 'POST', {'username': 'root', 'password': 'test-fixture-pass-1'})
        return {'Cookie': hd['set-cookie'].split(';')[0], 'X-CSRF-Token': json.loads(body)['csrf']}

    def test_invite_flow_logs_in(self):
        auth = self.login()
        st, _, body = self.req('/api/invites', 'POST', {'role': 'school_admin', 'school_id': self.sid, 'full_name': 'T'}, auth)
        token = json.loads(body)['token']
        st, hd, body = self.req('/api/invites/accept', 'POST', {'token': token, 'username': 'newteacher', 'password': 'TeacherPass1'})
        self.assertEqual(st, 200, body)
        self.assertIn('HttpOnly', hd['set-cookie'])
        self.assertEqual(self.req('/api/invites/info', 'POST', {'token': token})[0], 404)

    def test_application_rate_limit(self):
        self.server.form_throttle.failures.clear()
        codes = [self.req('/api/applications', 'POST', {'school_name': f'S{i}', 'contact_name': 'C', 'phone': '+998901234567'})[0]
                 for i in range(7)]
        self.assertEqual(codes[:5], [200] * 5)
        self.assertEqual(codes[-1], 429)
        self.server.form_throttle.failures.clear()
        auth = self.login()
        self.assertEqual(len(json.loads(self.req('/api/applications', headers=auth)[2])['applications']), 5)
        self.assertEqual(self.req('/api/applications')[0], 401)


if __name__ == '__main__':
    unittest.main()
