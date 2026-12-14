import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import core  # noqa: E402
import telegram_bot  # noqa: E402
import updates  # noqa: E402
from core import Store  # noqa: E402

core.PBKDF2_ITERATIONS = 1000
OLD, NEW, MID = 'a' * 40, 'b' * 40, 'c' * 40
BASE = {'repo': 'd3bka/CameraAIAttendance', 'branch': 'main', 'sha': OLD}


def refs(sha):
    return (f'001e# service=git-upload-pack\n0000015b{sha} HEAD\x00multi_ack side-band-64k\n'
            f'003f{sha} refs/heads/main\n003f{"d" * 40} refs/heads/dev\n0000').encode()


ATOM = '''<?xml version="1.0" encoding="UTF-8"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><id>tag:github.com,2008:Grit::Commit/{new}</id><updated>2026-12-20T10:00:00Z</updated><title>Fix camera reconnect</title></entry>
<entry><id>tag:github.com,2008:Grit::Commit/{mid}</id><updated>2026-12-18T10:00:00Z</updated><title>Faster  gallery</title></entry>
<entry><id>tag:github.com,2008:Grit::Commit/{old}</id><updated>2026-12-01T10:00:00Z</updated><title>Old</title></entry>
</feed>'''.format(new=NEW, mid=MID, old=OLD).encode()


def fake(head, atom=ATOM, fail=False):
    def fetch(url, timeout=20):
        if fail:
            raise urllib.error.URLError('offline')
        return refs(head) if url.endswith('git-upload-pack') else atom
    return fetch


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'db.sqlite3')
        self.sid = self.store.create_school({'name': 'A'})['id']

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_up_to_date(self):
        r = updates.check(self.store, BASE, fake(OLD))
        self.assertFalse(r['available'])
        self.assertEqual(updates.notifications(self.store), [])

    def test_update_available_with_changes(self):
        r = updates.check(self.store, BASE, fake(NEW))
        self.assertTrue(r['available'])
        self.assertEqual(r['count'], 2)
        self.assertEqual([c['title'] for c in r['commits']], ['Fix camera reconnect', 'Faster gallery'])
        self.assertIn('compare/', r['url'])
        self.assertEqual(updates.status(self.store)['latest'], NEW)

    def test_branch_parsing_ignores_other_refs(self):
        self.assertEqual(updates.remote_head('x/y', 'main', fake(NEW)), NEW)
        with self.assertRaises(LookupError):
            updates.remote_head('x/y', 'release', fake(NEW))

    def test_offline_keeps_last_answer(self):
        updates.check(self.store, BASE, fake(NEW))
        r = updates.check(self.store, BASE, fake(NEW, fail=True))
        self.assertTrue(r['error'])
        self.assertTrue(r['available'])  # last good result kept

    def test_installed_file_validation(self):
        bad = Path(self.tmp.name) / 'u.json'
        bad.write_text(json.dumps({'repo': 'x/y', 'sha': 'nothex'}), encoding='utf-8')
        no_git = Path(self.tmp.name) / 'no-git'
        self.assertIsNone(updates.installed(bad, no_git))
        self.assertIsNone(updates.installed(Path(self.tmp.name) / 'missing.json', no_git))
        self.assertEqual(updates.installed()['repo'], 'd3bka/CameraAIAttendance')  # the real file of this install

    def test_installed_commit_from_git_clone(self):
        cfg = Path(self.tmp.name) / 'u.json'
        cfg.write_text(json.dumps({'repo': 'x/y', 'sha': 'a' * 40}), encoding='utf-8')
        git = Path(self.tmp.name) / '.git'
        (git / 'refs' / 'heads').mkdir(parents=True)
        (git / 'HEAD').write_text('ref: refs/heads/main\n', encoding='ascii')
        self.assertEqual(updates.installed(cfg, git)['sha'], 'a' * 40)  # no ref yet -> UPSTREAM.json
        (git / 'packed-refs').write_text(f'# pack-refs\n{"c" * 40} refs/heads/main\n', encoding='ascii')
        self.assertEqual(updates.installed(cfg, git)['sha'], 'c' * 40)
        (git / 'refs' / 'heads' / 'main').write_text('b' * 40 + '\n', encoding='ascii')
        self.assertEqual(updates.installed(cfg, git)['sha'], 'b' * 40)  # loose ref wins

    def _link(self, role, chat):
        payload = {'username': f'u{chat}', 'role': role}
        if role != 'superadmin':
            payload['school_id'] = self.sid
        user = self.store.create_user(payload)['user']
        code = self.store.tg_staff_code(user)
        self.store.tg_redeem(code, chat, 'private')

    def test_only_admins_notified_once(self):
        self._link('superadmin', 101)
        self._link('school_admin', 102)
        self._link('teacher', 103)
        updates.check(self.store, BASE, fake(NEW))
        items = updates.notifications(self.store)
        self.assertEqual(sorted(i[0] for i in items), [101])   # hosted service: clients never install updates

        sent = []

        class API:
            def __init__(self, token):
                pass

            def call(self, method, **kw):
                if method == 'sendMessage':
                    sent.append((kw['chat_id'], kw['text']))
                return {'ok': True}

        bot = telegram_bot.Bot(self.store, lambda: None, api_factory=API, update_fn=lambda: updates.notifications(self.store))
        bot.api = API('x')
        bot.run_notifications()
        bot.run_notifications()  # de-duplicated
        notices = [(c, m) for c, m in sent if 'Fix camera reconnect' in m]   # the platform channel also gets "server up"
        self.assertEqual([c for c, _ in notices], [101])

    def test_superadmin_links_platform_channel(self):
        user = self.store.create_user({'username': 'root', 'role': 'superadmin'})['user']
        code = self.store.tg_staff_code(user)
        self.assertTrue(code.startswith('a'))
        self.assertEqual(self.store.tg_redeem(code, 900, 'private')['kind'], 'platform')
        self.assertEqual(self.store.tg_platform_chats(), [(900, 'ru')])
        self.assertEqual(self.store.tg_client_admin_chats(self.sid), [])   # not a client's chat


if __name__ == '__main__':
    unittest.main()
