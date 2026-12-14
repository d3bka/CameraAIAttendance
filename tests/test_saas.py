"""Hosted-service (SaaS) rules: subscriptions, payments, read-only block, Telegram for the platform owner and for
clients' employees, staff digest, messages to latecomers, live view and staff import."""
import base64
import http.client
import io
import json
import sys
import tempfile
import threading
import unittest
import zipfile
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import billing  # noqa: E402
import core  # noqa: E402
import staff_import  # noqa: E402
import telegram_bot  # noqa: E402
from app import ApiServer  # noqa: E402
from core import TZ, InputError, Store, minute_key, subscription  # noqa: E402
from test_telegram import FakeAPI  # noqa: E402

core.PBKDF2_ITERATIONS = 1000
TODAY = datetime.now(TZ).date()
JPEG = b'\xff\xd8\xff\xe0' + b'\x00' * 64 + b'\xff\xd9'
PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 64


def contact(chat_id, phone, user_id=None, from_id=None):
    return {'update_id': 1, 'message': {'chat': {'id': chat_id, 'type': 'private'}, 'from': {'id': from_id or chat_id},
                                        'contact': {'phone_number': phone, 'user_id': user_id or chat_id}}}


class SubscriptionTests(unittest.TestCase):
    def test_states(self):
        def state(until, plan='standard', **kw):
            return subscription({'plan': plan, 'paid_until': until and until.isoformat(), **kw}, TODAY)
        self.assertEqual(state(TODAY + timedelta(days=30))['state'], 'active')
        s = state(TODAY + timedelta(days=5))
        self.assertTrue(s['expiring'])
        self.assertEqual(s['days_left'], 5)
        self.assertEqual(state(TODAY + timedelta(days=3), plan='trial')['state'], 'trial')
        g = state(TODAY - timedelta(days=2))
        self.assertEqual((g['state'], g['read_only']), ('grace', False))
        self.assertEqual(state(TODAY - timedelta(days=5))['state'], 'grace')
        b = state(TODAY - timedelta(days=6))
        self.assertEqual((b['state'], b['read_only']), ('blocked', True))
        self.assertEqual(state(None)['state'], 'unlimited')
        self.assertTrue(state(TODAY + timedelta(days=99), suspended=1)['read_only'])

    def test_add_months(self):
        self.assertEqual(billing.add_months(date(2026, 1, 31), 1), date(2026, 2, 28))
        self.assertEqual(billing.add_months(date(2026, 11, 15), 3), date(2027, 2, 15))


class BillingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'db.sqlite3')
        self.root = self.store.create_user({'username': 'root', 'role': 'superadmin'})['user']

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_new_client_gets_trial_and_director_invite(self):
        out = billing.create_client(self.store, {'name': 'Школа 5', 'client_kind': 'school', 'contact_name': 'Директор',
                                                 'contact_phone': '90 123 45 67'}, self.root)
        school = out['school']
        self.assertEqual(school['paid_until'], (TODAY + timedelta(days=core.TRIAL_DAYS)).isoformat())
        self.assertEqual((school['plan'], school['contact_phone']), ('trial', '+998901234567'))
        self.assertTrue(out['invite']['token'])
        company = billing.create_client(self.store, {'name': 'ООО Ромашка', 'client_kind': 'company', 'invite_director': False},
                                        self.root)
        self.assertEqual(company['school']['client_kind'], 'company')
        self.assertIsNone(company['invite'])
        with self.assertRaises(InputError):
            billing.create_client(self.store, {'name': 'X', 'client_kind': 'bank'}, self.root)

    def test_payments_extend_and_undo(self):
        sid = billing.create_client(self.store, {'name': 'A'}, self.root)['school']['id']
        p1 = billing.add_payment(self.store, sid, {'amount': 500000, 'months': 1, 'plan': 'start'}, self.root)
        self.assertEqual(p1['period_from'], TODAY.isoformat())   # a trial is not continued: paid time starts today
        p2 = billing.add_payment(self.store, sid, {'amount': 1500000, 'months': 3, 'plan': 'standard'}, self.root)
        self.assertEqual(p2['period_from'], (date.fromisoformat(p1['period_to']) + timedelta(days=1)).isoformat())
        school = self.store.get_school(sid)
        self.assertEqual((school['plan'], school['paid_until']), ('standard', p2['period_to']))
        pays = billing.list_payments(self.store, sid)
        self.assertEqual(len(pays), 2)
        with self.assertRaises(InputError):
            billing.delete_payment(self.store, pays[1]['id'], self.root)        # only the latest one
        billing.delete_payment(self.store, pays[0]['id'], self.root)
        self.assertEqual(self.store.get_school(sid)['paid_until'], p1['period_to'])
        dash = billing.dashboard(self.store)
        self.assertEqual(dash['totals']['revenue_month'], 500000)
        self.assertEqual(dash['clients'][0]['total_paid'], 500000)
        with self.assertRaises(InputError):
            billing.add_payment(self.store, sid, {'amount': 1, 'months': 0}, self.root)

    def test_lapsed_client_restarts_today_and_unsuspends(self):
        sid = billing.create_client(self.store, {'name': 'A'}, self.root)['school']['id']
        billing.update_client(self.store, sid, {'plan': 'start', 'paid_until': (TODAY - timedelta(days=40)).isoformat(),
                                                'suspended': True}, self.root)
        p = billing.add_payment(self.store, sid, {'amount': 1, 'months': 1, 'plan': 'start'}, self.root)
        self.assertEqual(p['period_from'], TODAY.isoformat())
        self.assertEqual(self.store.get_school(sid)['suspended'], 0)

    def test_platform_notifications(self):
        sid = billing.create_client(self.store, {'name': 'Скоро', 'contact_phone': '+998901112233'}, self.root)['school']['id']
        billing.update_client(self.store, sid, {'paid_until': (TODAY + timedelta(days=3)).isoformat()}, self.root)
        gone = billing.create_client(self.store, {'name': 'Просрочен'}, self.root)['school']['id']
        billing.update_client(self.store, gone, {'paid_until': (TODAY - timedelta(days=2)).isoformat()}, self.root)
        self.assertEqual(billing.platform_notifications(self.store), [])           # nobody linked the platform channel
        self.store.tg_redeem(self.store.tg_staff_code(self.root), 700, 'private')
        now = datetime.combine(TODAY, time(10, 0), TZ)
        items = billing.platform_notifications(self.store, now, started_at=now.timestamp())
        keys = {i[2] for i in items}
        self.assertTrue({'srv_up', 'sub_warn', 'sub_expired', 'platform_daily'} <= keys, keys)
        warn = next(i for i in items if i[2] == 'sub_warn')
        self.assertEqual((warn[0], warn[3]['client'], warn[3]['days']), (700, 'Скоро', 3))
        for chat, lang, key, fields in items:                                        # every template renders
            self.assertTrue(telegram_bot.t(lang, key, **{k: v for k, v in fields.items() if not k.startswith('_')}))
        # a client's own admins get their reminders
        adm = self.store.create_user({'username': 'dir', 'role': 'school_admin', 'school_id': sid})['user']
        self.store.tg_redeem(self.store.tg_staff_code(adm), 701, 'private')
        mine = billing.client_notifications(self.store, now)
        self.assertEqual([(i[0], i[2]) for i in mine], [(701, 'client_sub_warn')])


class TelegramPeopleTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(telegram_bot.time, 'sleep', lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        s = self.store = Store(Path(self.tmp.name) / 'db.sqlite3')
        self.sid = s.create_school({'name': 'Школа 1'})['id']
        s.update_school(self.sid, {'staff_start': '08:00', 'staff_end': '17:00', 'staff_grace_min': 10,
                                   'staff_workdays': '1,2,3,4,5,6,7', 'staff_digest': True})
        s.create_camera(self.sid, {'camera_key': 'kpp', 'name': 'КПП', 'room': 'KPP', 'kind': 'entry'})
        self.t1 = s.create_staff(self.sid, {'code': 'T1', 'full_name': 'Каримов Азиз', 'phone': '+998 90 111 22 33',
                                            'consent_confirmed': True})['id']
        self.t2 = s.create_staff(self.sid, {'code': 'T2', 'full_name': 'Юсупова Мадина', 'phone': '901112244',
                                            'consent_confirmed': True})['id']
        self.admin = s.create_user({'username': 'adm', 'role': 'school_admin', 'school_id': self.sid})['user']
        s.set_setting('telegram_enabled', '1')
        s.set_setting('telegram_bot_username', 'test_bot')
        self.api = FakeAPI()
        self.bot = telegram_bot.Bot(s, lambda: '123456789:' + 'x' * 35, api_factory=lambda token: self.api)
        self.assertTrue(self.bot._ensure_api())

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_employee_links_by_own_phone_only(self):
        self.bot.handle_update(contact(501, '998901112233', user_id=999))           # someone else's contact card
        self.assertEqual(self.store.tg_person_chats(self.sid, [self.t1])[self.t1], [])
        self.bot.handle_update(contact(501, '+998 90 111 22 33'))
        self.assertIn('Каримов Азиз', self.api.sent[-1][1])
        self.assertEqual(self.store.tg_person_chats(self.sid, [self.t1])[self.t1], [(501, 'ru')])
        self.bot.handle_update(contact(502, '+998 99 000 00 00'))                   # unknown number
        self.assertNotIn('Каримов', self.api.sent[-1][1])
        # a new phone in the staff list ends the link made through the old one
        self.store.update_staff(self.sid, self.t1, {'phone': '+998 93 000 00 01'})
        self.assertEqual(self.store.tg_person_chats(self.sid, [self.t1])[self.t1], [])

    def test_personal_link_code(self):
        code = self.store.tg_self_code(self.sid, self.t2, self.admin)
        self.assertTrue(code.startswith('e'))
        self.bot.handle_update({'update_id': 1, 'message': {'chat': {'id': 600, 'type': 'private'}, 'from': {'id': 600},
                                                            'text': f'/start {code}'}})
        self.assertIn('Юсупова Мадина', self.api.sent[-1][1])
        self.assertEqual(self.store.tg_person_chats(self.sid, [self.t2])[self.t2], [(600, 'ru')])

    def test_staff_digest_and_personal_late_notice(self):
        self.bot.handle_update(contact(501, '+998901112233'))
        self.store.tg_redeem(self.store.tg_staff_code(self.admin), 800, 'private')   # director's chat
        day = TODAY - timedelta(days=1)
        at = lambda h, m: datetime.combine(day, time(h, m), TZ)  # noqa: E731
        with self.store.connect() as db:
            cam = db.execute("SELECT id FROM cameras WHERE camera_key='kpp'").fetchone()['id']
            t = at(7, 30)
            while t < at(9, 30):
                db.execute('INSERT INTO camera_uptime(camera_id,minute) VALUES(?,?)', (cam, minute_key(t)))
                t += timedelta(minutes=1)
        self.store.ingest(self.sid, {'camera_key': 'kpp', 'event_uid': 'x1', 'event_type': 'face_match', 'verification_method': 'ai_face',
                                     'person_code': 'T1', 'confidence': 0.7, 'observed_at': at(8, 25).isoformat()})
        self.assertEqual(self.store.tg_staff_digests(at(8, 20)), [])               # too early: wait start+grace+20 min
        items = self.store.tg_staff_digests(at(8, 45))
        by_chat = {i[0]: i for i in items}
        self.assertEqual(by_chat[800][2], 'staff_digest')
        self.assertIn('Каримов Азиз — 08:25', by_chat[800][3]['text'])
        self.assertIn('Юсупова Мадина', by_chat[800][3]['text'])                   # not here yet
        self.assertEqual(by_chat[501][2], 'staff_late_self')
        self.assertEqual(by_chat[501][3]['time'], '08:25')
        self.assertEqual(self.store.tg_staff_digests(at(17, 30)), [])              # after the working day: useless
        self.store.update_school(self.sid, {'staff_digest': False})
        self.assertEqual(self.store.tg_staff_digests(at(8, 45)), [])

    def test_parents_hear_only_problems_by_default(self):
        self.assertEqual(self.store.get_school(self.sid)['notify_mode'], 'late')
        cid = self.store.create_class(self.sid, {'name': '5-А'})['id']
        a = self.store.create_student(self.sid, {'code': 'A', 'full_name': 'Алиев Азиз', 'class_id': cid, 'consent_confirmed': True})['id']
        b = self.store.create_student(self.sid, {'code': 'B', 'full_name': 'Бакирова Лола', 'class_id': cid,
                                                 'consent_confirmed': True})['id']
        cam = self.store.create_camera(self.sid, {'camera_key': 'room', 'name': 'Каб. 1', 'room': '1', 'kind': 'classroom'})['id']
        day = TODAY - timedelta(days=1)
        at = lambda h, m: datetime.combine(day, time(h, m), TZ)  # noqa: E731
        self.store.create_lesson(self.sid, {'class_id': cid, 'weekday': day.isoweekday(), 'start_time': '10:00', 'end_time': '10:45',
                                            'subject': 'Математика', 'camera_id': cam})
        self.store.ingest(self.sid, {'camera_key': 'room', 'event_uid': 'e1', 'event_type': 'face_match', 'verification_method': 'ai_face',
                                     'person_code': 'A', 'confidence': 0.7, 'observed_at': at(10, 3).isoformat()})
        with self.store.connect() as db:
            t = at(10, 0)
            while t < at(10, 45):
                db.execute('INSERT INTO camera_uptime(camera_id,minute) VALUES(?,?)', (cam, minute_key(t)))
                t += timedelta(minutes=1)
        for pid, chat in ((a, 111), (b, 333)):
            code = self.store.tg_parent_codes(self.sid, [pid])[0]['tg_code']
            self.store.tg_redeem(code, chat, 'private')
        items = [i for i in self.store.tg_pending_notifications(at(11, 0)) if i[0] in (111, 333)]
        self.assertEqual([(i[0], i[2]) for i in items], [(333, 'absent_first')])    # on time -> silence
        self.store.update_school(self.sid, {'notify_mode': 'off'})
        self.assertEqual([i for i in self.store.tg_pending_notifications(at(11, 0)) if i[0] in (111, 333)], [])


class HttpSaasTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        s = cls.store = Store(Path(cls.tmp.name) / 'db.sqlite3')
        s.create_user({'username': 'root', 'role': 'superadmin', 'password': 'test-fixture-pass-1'})
        cls.sid = s.create_school({'name': 'A'})['id']
        s.create_user({'username': 'dir_a', 'role': 'school_admin', 'school_id': cls.sid, 'password': 'DirectorPass1'})
        s.create_user({'username': 'teach_a', 'role': 'teacher', 'school_id': cls.sid, 'password': 'TeacherPass123'})
        cls.cam = s.create_camera(cls.sid, {'camera_key': 'kpp', 'name': 'КПП', 'room': 'KPP', 'kind': 'entry'})['id']
        cls.t1 = s.create_staff(cls.sid, {'code': 'T1', 'full_name': 'Каримов Азиз', 'consent_confirmed': True})['id']
        cls.token = s.create_token(cls.sid, {'name': 'w'})['token']
        cls.server = ApiServer(('127.0.0.1', 0), s)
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

    def login(self, user, password):
        st, hd, body = self.req('/api/login', 'POST', {'username': user, 'password': password})
        self.assertEqual(st, 200, body)
        return {'Cookie': hd['set-cookie'].split(';')[0], 'X-CSRF-Token': json.loads(body)['csrf']}

    def set_paid_until(self, d):
        with self.store.connect() as db:
            db.execute('UPDATE schools SET paid_until=? WHERE id=?', (d and d.isoformat(), self.sid))

    def test_clients_dashboard_is_superadmin_only(self):
        root = self.login('root', 'test-fixture-pass-1')
        st, _, body = self.req('/api/clients', headers=root)
        self.assertEqual(st, 200, body)
        self.assertEqual(json.loads(body)['clients'][0]['name'], 'A')
        st, _, body = self.req(f'/api/clients/{self.sid}/payments', 'POST', {'amount': 100, 'months': 1, 'plan': 'start'}, root)
        self.assertEqual(st, 200, body)
        self.assertEqual(self.req('/api/platform/health', headers=root)[0], 200)
        director = self.login('dir_a', 'DirectorPass1')
        self.assertEqual(self.req('/api/clients', headers=director)[0], 403)
        self.assertEqual(self.req('/api/payments', headers=director)[0], 403)

    def test_blocked_subscription_is_read_only(self):
        director = self.login('dir_a', 'DirectorPass1')
        try:
            self.set_paid_until(TODAY - timedelta(days=core.GRACE_DAYS + 1))
            me = json.loads(self.req('/api/me', headers=director)[2])
            self.assertTrue(me['user']['subscription']['read_only'])
            self.assertEqual(self.req(f'/api/s/{self.sid}/staff', headers=director)[0], 200)        # reading still works
            st, _, body = self.req(f'/api/s/{self.sid}/staff', 'POST', {'full_name': 'X', 'consent_confirmed': True}, director)
            self.assertEqual(st, 402)
            self.assertTrue(json.loads(body)['read_only'])
            tok = {'X-Ingest-Token': self.token}                                                   # cameras keep working
            st, _, body = self.req('/api/worker/heartbeat', 'POST', {'camera_key': 'kpp', 'ok': True, 'frames': 1}, tok)
            self.assertEqual(st, 200, body)
            self.set_paid_until(TODAY - timedelta(days=1))                                         # grace: everything works
            self.assertFalse(json.loads(self.req('/api/me', headers=director)[2])['user']['subscription']['read_only'])
        finally:
            self.set_paid_until(TODAY + timedelta(days=30))

    def test_live_view_through_worker(self):
        director = self.login('dir_a', 'DirectorPass1')
        tok = {'X-Ingest-Token': self.token}
        self.assertEqual(self.req(f'/api/s/{self.sid}/cameras/{self.cam}/live.jpg', headers=director)[0], 404)
        st, _, body = self.req(f'/api/s/{self.sid}/live', 'POST', {'camera_ids': [self.cam], 'size': 'small'}, director)
        self.assertEqual(st, 200, body)
        self.assertEqual(json.loads(self.req('/api/worker/requests', headers=tok)[2])['live'], {'kpp': 'small'})
        st, _, body = self.req('/api/worker/live', 'POST', None, {**tok, 'Content-Type': 'image/jpeg', 'X-Camera-Key': 'kpp'}, raw=JPEG)
        self.assertEqual((st, json.loads(body)), (200, {'continue': True}))
        st, hd, data = self.req(f'/api/s/{self.sid}/cameras/{self.cam}/live.jpg', headers=director)
        self.assertEqual((st, data, hd['content-type']), (200, JPEG, 'image/jpeg'))
        self.assertIn('no-store', hd['cache-control'])
        teacher = self.login('teach_a', 'TeacherPass123')
        self.assertEqual(self.req(f'/api/s/{self.sid}/cameras/{self.cam}/live.jpg', headers=teacher)[0], 403)

    def test_message_to_people(self):
        director = self.login('dir_a', 'DirectorPass1')
        body = {'person_ids': [self.t1], 'text': 'Зайдите в кабинет директора'}
        st, _, out = self.req(f'/api/s/{self.sid}/messages', 'POST', body, director)
        self.assertEqual(st, 400)                                                   # no running bot here
        self.assertIn('бот', json.loads(out)['error'])
        sent = []

        class Bot:
            status = 'running'

            def enqueue(self, messages):
                sent.extend(messages)
                return True

        self.store.update_staff(self.sid, self.t1, {'phone': '+998905550000'})
        self.store.tg_link_phone(4242, '+998905550000', 'ru')
        self.server.bot = Bot()
        try:
            st, _, out = self.req(f'/api/s/{self.sid}/messages', 'POST', body, director)
            self.assertEqual(st, 200, out)
            self.assertEqual(json.loads(out)['reached'], 1)
            self.assertEqual(sent[0][0], 4242)
            self.assertIn('Зайдите в кабинет директора', sent[0][1])
            self.assertEqual(self.req(f'/api/s/{self.sid}/messages', 'POST', {'person_ids': [self.t1], 'text': ''}, director)[0], 400)
        finally:
            del self.server.bot

    def test_staff_import_endpoint(self):
        director = self.login('dir_a', 'DirectorPass1')
        csv_data = 'ФИО;Должность;Телефон;Код\nКаримов Азиз;Учитель;+998 90 777 66 55;T1\nНовый Сотрудник;Охрана;;\n'
        payload = {'filename': 'staff.csv', 'data_base64': base64.b64encode(csv_data.encode()).decode()}
        st, _, out = self.req(f'/api/s/{self.sid}/import/staff', 'POST', {**payload, 'dry_run': True}, director)
        self.assertEqual(st, 200, out)
        res = json.loads(out)
        self.assertEqual((res['created'], res['updated']), (1, 1))
        self.assertEqual(len(self.store.list_staff(self.sid)), 1)                  # preview writes nothing
        st, _, out = self.req(f'/api/s/{self.sid}/import/staff', 'POST', {**payload, 'dry_run': False}, director)
        self.assertEqual(st, 400)                                                   # consent required
        st, _, out = self.req(f'/api/s/{self.sid}/import/staff', 'POST',
                              {**payload, 'dry_run': False, 'consent_confirmed': True}, director)
        self.assertEqual(st, 200, out)
        staff = {s['full_name']: s for s in self.store.list_staff(self.sid)}
        self.assertEqual(staff['Каримов Азиз']['phone'], '+998907776655')
        self.assertIn('Новый Сотрудник', staff)


def make_xlsx_with_photo():
    """Minimal .xlsx: header + 1 row, a picture anchored to row 2 (index 1)."""
    ns = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    sheet = (f'<worksheet xmlns="{ns}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheetData>'
             '<row r="1"><c r="A1" t="inlineStr"><is><t>ФИО</t></is></c><c r="B1" t="inlineStr"><is><t>Телефон</t></is></c></row>'
             '<row r="2"><c r="A2" t="inlineStr"><is><t>Фото Человек</t></is></c><c r="B2" t="inlineStr"><is><t>901234567</t></is></c></row>'
             '</sheetData><drawing r:id="rId1"/></worksheet>')
    rel = 'http://schemas.openxmlformats.org/package/2006/relationships'
    drawing = ('<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
               'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
               'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
               '<xdr:twoCellAnchor><xdr:from><xdr:col>2</xdr:col><xdr:row>1</xdr:row></xdr:from>'
               '<xdr:pic><xdr:blipFill><a:blip r:embed="rId1"/></xdr:blipFill></xdr:pic></xdr:twoCellAnchor></xdr:wsDr>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr('xl/worksheets/sheet1.xml', sheet)
        z.writestr('xl/worksheets/_rels/sheet1.xml.rels',
                   f'<Relationships xmlns="{rel}"><Relationship Id="rId1" Target="../drawings/drawing1.xml"/></Relationships>')
        z.writestr('xl/drawings/drawing1.xml', drawing)
        z.writestr('xl/drawings/_rels/drawing1.xml.rels',
                   f'<Relationships xmlns="{rel}"><Relationship Id="rId1" Target="../media/image1.png"/></Relationships>')
        z.writestr('xl/media/image1.png', PNG)
    return buf.getvalue()


def make_docx():
    w = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'

    def row(*cells):
        return '<w:tr>' + ''.join(f'<w:tc><w:p><w:r><w:t>{c}</w:t></w:r></w:p></w:tc>' for c in cells) + '</w:tr>'
    doc = (f'<w:document xmlns:w="{w}"><w:body><w:tbl>' + row('№', 'F.I.Sh', 'Lavozim', 'PINFL')
           + row('1', 'Rahimov Anvar', "O'qituvchi", '3021 0892 9400 28') + '</w:tbl></w:body></w:document>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr('word/document.xml', doc)
    return buf.getvalue()


class StaffImportParseTests(unittest.TestCase):
    def test_xlsx_with_photo(self):
        rows, errors = staff_import.parse('staff.xlsx', make_xlsx_with_photo())
        self.assertEqual(errors, [])
        self.assertEqual((rows[0]['full_name'], rows[0]['phone'], rows[0]['photo']), ('Фото Человек', '+998901234567', PNG))

    def test_docx_table(self):
        rows, _ = staff_import.parse('staff.docx', make_docx())
        self.assertEqual((rows[0]['full_name'], rows[0]['position'], rows[0]['code']),
                         ('Rahimov Anvar', "O'qituvchi", '30210892940028'))

    def test_bad_rows_and_files(self):
        rows, errors = staff_import.parse('s.csv', 'ФИО;Телефон\nА Б;12\nВ Г;+998901234567\n'.encode())
        self.assertEqual([r['full_name'] for r in rows], ['В Г'])
        self.assertEqual(errors[0]['row'], 2)
        with self.assertRaises(InputError):
            staff_import.parse('s.csv', 'Имя ученика;Класс\nx;y\n'.encode())        # no ФИО column
        with self.assertRaises(InputError):
            staff_import.parse('s.xlsx', b'PK\x03\x04garbage')


if __name__ == '__main__':
    unittest.main()
