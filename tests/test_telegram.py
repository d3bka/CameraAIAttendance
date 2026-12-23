import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import core  # noqa: E402
import telegram_bot  # noqa: E402
from core import TZ, Store  # noqa: E402

core.PBKDF2_ITERATIONS = 1000


class FakeAPI:
    """Stands in for api.telegram.org."""

    def __init__(self, username='test_bot'):
        self.username = username
        self.sent = []
        self.fail_chats = {}

    def call(self, method, http_timeout=20, **params):
        if method == 'getMe':
            return {'ok': True, 'result': {'id': 1, 'username': self.username, 'first_name': 'Test'}}
        if method == 'sendMessage':
            if params['chat_id'] in self.fail_chats:
                return {'ok': False, 'error_code': self.fail_chats[params['chat_id']], 'description': 'Forbidden: bot was blocked'}
            self.sent.append((params['chat_id'], params['text']))
            return {'ok': True, 'result': {}}
        return {'ok': True, 'result': []}


def update(chat_id, text, chat_type='private', lang='ru'):
    return {'update_id': 1, 'message': {'chat': {'id': chat_id, 'type': chat_type}, 'text': text,
                                         'from': {'language_code': lang}}}


class TelegramTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(telegram_bot.time, 'sleep', lambda s: None)  # no rate-limit pauses in tests
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        s = self.store = Store(Path(self.tmp.name) / 'db.sqlite3')
        self.sid = s.create_school({'name': 'Компания 1'})['id']
        s.update_school(self.sid, {'staff_workdays': '1,2,3,4,5,6,7', 'staff_digest': False})
        self.admin = s.create_user({'username': 'adm', 'role': 'school_admin', 'school_id': self.sid})['user']
        s.create_camera(self.sid, {'camera_key': 'gate', 'name': 'Вход', 'room': 'Вход', 'kind': 'entry'})
        self.a = s.create_staff(self.sid, {'code': 'A', 'full_name': 'Алиев Азиз', 'consent_confirmed': True})['id']
        s.set_setting('telegram_enabled', '1')
        s.set_setting('telegram_bot_username', 'test_bot')
        self.api = FakeAPI()
        self.bot = telegram_bot.Bot(s, lambda: '123456789:' + 'x' * 35, api_factory=lambda token: self.api)
        self.assertTrue(self.bot._ensure_api())
        self.noon = datetime.now(TZ).replace(hour=12, minute=0, second=0, microsecond=0)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_recovers_after_conflict(self):
        answers = [{'ok': False, 'error_code': 409, 'description': 'Conflict'}, {'ok': True, 'result': []}]
        orig = self.api.call
        self.api.call = lambda method, **p: answers.pop(0) if method == 'getUpdates' else orig(method, **p)
        self.assertEqual(self.bot.poll_once(), 30)
        self.assertEqual((self.bot.status, self.bot.conflicts), ('error', 1))
        self.assertEqual(self.bot.poll_once(), 0)
        self.assertEqual((self.bot.status, self.bot.last_error), ('running', ''))   # notifications resume

    def test_disabled_and_token_swap(self):
        self.store.set_setting('telegram_enabled', '')
        self.assertFalse(self.bot._ensure_api())
        self.store.set_setting('telegram_enabled', '1')
        self.store.set_setting('telegram_bot_username', 'another_bot')          # token now belongs to a different bot
        bot = telegram_bot.Bot(self.store, lambda: '123456789:' + 'x' * 35, api_factory=lambda token: self.api)
        self.assertFalse(bot._ensure_api())
        self.assertIsNone(self.store.get_setting('telegram_enabled'))
        with self.assertRaises(core.InputError):
            telegram_bot.TelegramAPI('not-a-token')

    def test_commands_and_blocking(self):
        code = self.store.tg_staff_code(self.admin)
        self.bot.handle_update(update(111, f'/start {code}'))
        self.assertIn('Компания 1', self.api.sent[-1][1])
        self.bot.handle_update(update(222, f'/start {code}'))                     # one-time link
        self.assertIn('недействительна', self.api.sent[-1][1])
        self.bot.handle_update(update(111, '/status'))
        self.assertIn('Компания 1: 0/1', self.api.sent[-1][1])
        self.bot.handle_update(update(111, '/lang'))
        self.assertIn('o‘zbekcha', self.api.sent[-1][1])
        self.bot.handle_update(update(111, '/stop'))
        self.assertEqual(self.store.tg_client_admin_chats(self.sid), [])

    def test_group_hears_about_a_dead_gate_camera_once(self):
        code = self.store.tg_group_code(self.sid)
        self.bot.handle_update(update(-5, f'/link {code}', 'group'))
        self.assertEqual(self.store.tg_pending_notifications(self.noon), [])      # never connected: unfinished setup, not an outage
        with self.store.connect() as db:
            db.execute('UPDATE cameras SET last_seen_at=?, last_ok=1', (core.iso(self.noon - timedelta(hours=1)),))
        items = self.store.tg_pending_notifications(self.noon)
        self.assertEqual([(i[0], i[2], i[3]['camera']) for i in items], [(-5, 'camera_down', 'Вход')])
        self.api.sent.clear()
        self.bot.run_notifications(self.noon)
        self.bot.run_notifications(self.noon)
        self.assertEqual(len([1 for chat, text in self.api.sent if 'не работает' in text]), 1)
        self.assertEqual(self.store.tg_pending_notifications(self.noon.replace(hour=22)), [])  # not at night

    def test_both_languages_have_the_same_messages(self):
        only_ru = set(telegram_bot.TEXT['ru']) - set(telegram_bot.TEXT['uz'])
        self.assertFalse({k for k in only_ru if not k.startswith(('sub_', 'platform_', 'linked_platform', 'srv_', 'disk_', 'new_', 'client_offline'))})


if __name__ == '__main__':
    unittest.main()
