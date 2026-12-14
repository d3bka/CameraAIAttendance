"""Telegram notifications: ONE platform bot shared by all schools (stdlib only, long polling).

* Parents subscribe with a personal deep link  t.me/<bot>?start=<code>  -> only their own child.
* Staff (admins/teachers) subscribe with a one-time link from their profile.
* A school group (e.g. teachers' chat) is bound with  /link <code>  sent in the group.
* The notifier thread turns attendance changes into messages, de-duplicated in the DB.

The bot does nothing until a superadmin enables it in the panel (protects other bots that
might share a token). Nothing here stores photos; messages contain names and statuses only.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta

import billing
from core import TZ, CAMERA_ONLINE_SECONDS, InputError, NotFound, from_iso, iso, local_today, now_utc, subscription

LOG = logging.getLogger('telegram')
TOKEN_RE = re.compile(r'^\d{6,12}:[A-Za-z0-9_-]{30,50}$')

TEXT = {
    'ru': {
        'help': 'Бот посещаемости школы.\n\nЧтобы получать уведомления, откройте персональную ссылку, которую выдала школа.\n'
                '/status — посещаемость сегодня\n/stop — отписаться\n/lang — сменить язык',
        'linked_parent': '✅ Вы подписаны на уведомления о посещаемости: {name} ({cls}, {school}).',
        'linked_staff': '✅ Уведомления школы «{school}» подключены для {name}.',
        'linked_group': '✅ Группа подключена к уведомлениям школы «{school}».',
        'bad_code': '❌ Ссылка недействительна или устарела. Попросите в школе новую.',
        'stopped': 'Вы отписаны от всех уведомлений.',
        'nothing': 'Вы пока ни на что не подписаны.',
        'arrived': '🟢 {name} пришёл(ла) в школу в {time} ({lesson}).',
        'late': '🟡 {name} опоздал(а): {lesson}, отмечен(а) в {time}.',
        'absent_first': '🔴 {name} не отмечен(а) на уроке «{lesson}» ({slot}). Если ребёнок болеет — сообщите классному руководителю.',
        'absent_after': '🟠 {name} был(а) в школе, но отсутствует на уроке «{lesson}» ({slot}).',
        'camera_down': '⚠️ Камера «{camera}» не работает во время урока {cls} «{lesson}» ({slot}). Отметьте посещаемость вручную.',
        'status_line': '{name}: {status}',
        'lang_set': 'Язык: русский',
        'summary': '📊 Сводка посещаемости за {day}\n\n{text}',
        'group_only_admin': 'Команда работает только в группе.',
        'update': '🆕 Доступно обновление платформы посещаемости ({count}):\n{changes}\n\n{url}\n'
                  'Установка — вручную администратором (в установке есть свои доработки).',
        'share_phone_button': '📱 Я сотрудник — подтвердить номер',
        'ask_phone': 'Если вы сотрудник организации, нажмите кнопку ниже: бот найдёт вас в списке сотрудников по номеру телефона.',
        'phone_not_own': 'Отправьте, пожалуйста, свой собственный номер кнопкой ниже.',
        'phone_not_found': 'Номер {phone} не найден в списках сотрудников. Попросите администратора указать ваш телефон или выдать личную ссылку.',
        'linked_self': '✅ Вы подключены как сотрудник: {name} ({school}). Сюда будут приходить сообщения администрации.\n/status — ваш приход сегодня',
        'linked_platform': '✅ Канал суперадмина подключён ({name}): состояние сервера, подписки клиентов, новые заявки, обновления.',
        'staff_digest': '🕘 {school}: сотрудники сегодня (начало {start})\n\n{text}',
        'staff_late_self': '⏰ {name}, вы отмечены опоздавшим: камера КПП увидела вас в {time} (начало рабочего дня {start}).\n'
                           'Если это ошибка — сообщите администрации.',
        'message': '📩 Сообщение от администрации «{school}»:\n\n{text}',
        'message_parent': '📩 Сообщение от администрации «{school}» о {name}:\n\n{text}',
        'client_sub_warn': '⏳ Подписка на Camera Attendance заканчивается через {days} дн. ({until}). Чтобы сервис работал без перерыва, свяжитесь с нами для продления.',
        'client_sub_expired': '⛔ Подписка на Camera Attendance закончилась. До {grace} всё работает, затем кабинет перейдёт в режим только чтения и уведомления остановятся. Свяжитесь с нами для продления.',
        'srv_up': '✅ Сервер платформы запущен ({time}). Бот работает.',
        'platform_daily': '☀️ Ежедневный отчёт платформы\n\nСервер работает: {uptime} без перезапуска\nКлиентов: {clients} ({states})\n'
                          'Камеры онлайн: {cameras}\nСвободно на диске: {disk}\n\nПодписки истекают в ближайшие 7 дней:\n{soon}',
        'sub_warn': '⏳ У клиента «{client}» подписка ({plan}) заканчивается через {days} дн. — {until}. Телефон: {phone}',
        'sub_expired': '⛔ У клиента «{client}» подписка закончилась {until}. Льготный период до {grace}. Телефон: {phone}',
        'sub_blocked': '🔒 Клиент «{client}» переведён в режим только чтения (подписка не продлена).',
        'client_offline': '📵 У клиента «{client}» камеры не на связи с {since} — компьютер с AI-воркером выключен или без интернета. Телефон: {phone}',
        'new_application': '📝 Новая заявка на подключение: {school} ({city})\nКонтакт: {contact}, {phone}',
        'disk_low': '💾 На сервере мало места: свободно {free}. Почистите старые данные (manage.py purge) или увеличьте диск.',
    },
    'uz': {
        'help': 'Maktab davomat boti.\n\nXabarnomalarni olish uchun maktab bergan shaxsiy havolani oching.\n'
                '/status — bugungi davomat\n/stop — obunani bekor qilish\n/lang — tilni almashtirish',
        'linked_parent': '✅ Davomat xabarnomalariga obuna bo‘ldingiz: {name} ({cls}, {school}).',
        'linked_staff': '✅ «{school}» maktabi xabarnomalari {name} uchun ulandi.',
        'linked_group': '✅ Guruh «{school}» maktabi xabarnomalariga ulandi.',
        'bad_code': '❌ Havola yaroqsiz yoki muddati o‘tgan. Maktabdan yangisini so‘rang.',
        'stopped': 'Barcha xabarnomalardan obuna bekor qilindi.',
        'nothing': 'Hozircha hech narsaga obuna emassiz.',
        'arrived': '🟢 {name} maktabga {time} da keldi ({lesson}).',
        'late': '🟡 {name} kechikdi: {lesson}, {time} da qayd etildi.',
        'absent_first': '🔴 {name} «{lesson}» darsida ({slot}) qayd etilmadi. Farzandingiz kasal bo‘lsa, sinf rahbariga xabar bering.',
        'absent_after': '🟠 {name} maktabda edi, lekin «{lesson}» darsida ({slot}) yo‘q.',
        'camera_down': '⚠️ «{camera}» kamerasi {cls} «{lesson}» darsi ({slot}) vaqtida ishlamayapti. Davomatni qo‘lda belgilang.',
        'status_line': '{name}: {status}',
        'lang_set': 'Til: o‘zbekcha',
        'summary': '📊 {day} davomat hisoboti (rus tilida)\n\n{text}',
        'group_only_admin': 'Buyruq faqat guruhda ishlaydi.',
        'update': '🆕 Davomat platformasi uchun yangilanish mavjud ({count}):\n{changes}\n\n{url}\n'
                  'O‘rnatish administrator tomonidan qo‘lda bajariladi.',
        'share_phone_button': '📱 Men xodimman — raqamni tasdiqlash',
        'ask_phone': 'Agar tashkilot xodimi bo‘lsangiz, quyidagi tugmani bosing: bot sizni telefon raqami bo‘yicha xodimlar ro‘yxatidan topadi.',
        'phone_not_own': 'Iltimos, quyidagi tugma orqali o‘z raqamingizni yuboring.',
        'phone_not_found': '{phone} raqami xodimlar ro‘yxatida topilmadi. Administratordan telefoningizni kiritishni yoki shaxsiy havola berishni so‘rang.',
        'linked_self': '✅ Siz xodim sifatida ulandingiz: {name} ({school}). Bu yerga maʼmuriyat xabarlari keladi.\n/status — bugungi kelishingiz',
        'staff_digest': '🕘 {school}: bugungi xodimlar (boshlanish {start}) — rus tilida\n\n{text}',
        'staff_late_self': '⏰ {name}, siz kechikkan deb belgilandingiz: KPP kamerasi sizni {time} da ko‘rdi (ish kuni {start} da boshlanadi).\n'
                           'Agar bu xato bo‘lsa — maʼmuriyatga xabar bering.',
        'message': '📩 «{school}» maʼmuriyatidan xabar:\n\n{text}',
        'message_parent': '📩 «{school}» maʼmuriyatidan {name} haqida xabar:\n\n{text}',
        'client_sub_warn': '⏳ Camera Attendance obunasi {days} kundan keyin tugaydi ({until}). Uzluksiz ishlashi uchun uzaytirish bo‘yicha biz bilan bog‘laning.',
        'client_sub_expired': '⛔ Camera Attendance obunasi tugadi. {grace} gacha hammasi ishlaydi, keyin kabinet faqat o‘qish rejimiga o‘tadi va xabarnomalar to‘xtaydi.',
    },
}
STATUS_WORD = {
    'ru': {'present': 'присутствует', 'late': 'опоздал(а)', 'absent': 'отсутствует', 'excused': 'уважительная причина',
           'not_seen': 'не замечен(а)', 'no_data': 'нет данных', 'needs_review': 'проверяется', 'upcoming': 'уроки ещё не начались',
           'in_progress': 'идёт урок', 'day_off': 'выходной'},
    'uz': {'present': 'darsda', 'late': 'kechikdi', 'absent': 'yo‘q', 'excused': 'sababli', 'not_seen': 'ko‘rinmadi',
           'no_data': 'maʼlumot yo‘q', 'needs_review': 'tekshirilmoqda', 'upcoming': 'darslar boshlanmagan', 'in_progress': 'dars ketmoqda',
           'day_off': 'dam olish kuni'},
}


# ---------------------------------------------------------------- bot profile (one-click setup)
# Applied by the superadmin from the panel: name, descriptions, command menu and avatar.
# '' = default language (Russian); 'uz' = shown to users whose Telegram is in Uzbek.
PROFILE_VERSION = 2  # bump when PROFILE or the avatar changes: running servers re-apply it once on start
PROFILE = {
    '': {
        'name': 'CameraAI · Посещаемость',
        'short_description': 'Посещаемость по камерам: пришёл, опоздал, пропустил. '
                             'Для родителей, сотрудников и администрации.',
        'description': '👋 CameraAI — посещаемость по обычным камерам.\n\n'
                       'Камеры школы или компании сами отмечают, кто пришёл, а бот сразу пишет:\n'
                       '👨‍👩‍👧 родителям — пришёл, опоздал, не был на уроке\n'
                       '👔 сотрудникам — отметка об опоздании и сообщения руководства\n'
                       '🏫 администрации — опоздавшие, камеры без связи, сводка дня\n\n'
                       'Подключение: откройте ссылку от школы или организации. '
                       'Сотрудник может просто нажать «Старт» и отправить свой номер.\n\n'
                       '/status — сегодня\n/lang — o‘zbekcha\n/stop — отписаться',
        'commands': [('start', 'Начать / подключиться'), ('status', 'Посещаемость сегодня'),
                     ('lang', 'Сменить язык: русский / o‘zbekcha'), ('stop', 'Отписаться от уведомлений')],
        'group_commands': [('link', 'Подключить группу: /link КОД'), ('status', 'Посещаемость сегодня'),
                           ('stop', 'Отключить группу от уведомлений')],
    },
    'uz': {
        'name': 'CameraAI · Davomat',
        'short_description': 'Kameralar orqali davomat: keldi, kechikdi, qoldirdi. '
                             'Ota-onalar, xodimlar va rahbariyat uchun.',
        'description': '👋 CameraAI — oddiy kameralar orqali davomat.\n\n'
                       'Maktab yoki kompaniya kameralari kim kelganini o‘zi belgilaydi, bot esa darhol yozadi:\n'
                       '👨‍👩‍👧 ota-onalarga — keldi, kechikdi, darsda bo‘lmadi\n'
                       '👔 xodimlarga — kechikish haqida va rahbariyat xabarlari\n'
                       '🏫 rahbariyatga — kechikkanlar, aloqasiz kameralar, kun yakuni\n\n'
                       'Ulanish: maktab yoki tashkilot bergan havolani oching. '
                       'Xodim «Start»ni bosib, o‘z raqamini yuborishi kifoya.\n\n'
                       '/status — bugun\n/lang — русский\n/stop — obunani bekor qilish',
        'commands': [('start', 'Boshlash / ulanish'), ('status', 'Bugungi davomat'),
                     ('lang', 'Tilni almashtirish: o‘zbekcha / русский'), ('stop', 'Xabarnomalardan voz kechish')],
        'group_commands': [('link', 'Guruhni ulash: /link KOD'), ('status', 'Bugungi davomat'),
                           ('stop', 'Guruhni xabarnomalardan uzish')],
    },
}
AVATAR_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'web', 'img', 'bot-avatar.jpg')
JPEG_MAGIC = b'\xff\xd8\xff'


def _cmds(pairs):
    return [{'command': c, 'description': d} for c, d in pairs]


def setup_profile(api, photo=None):
    """Apply PROFILE (and a JPEG avatar, if given) to the bot. Returns one result per step;
    a failed step does not stop the others (e.g. setMyName is rate-limited by Telegram)."""
    steps = []

    def run(label, method, files=None, **params):
        try:
            resp = api.call_multipart(method, files, **params) if files else api.call(method, **params)
        except ConnectionError:
            resp = {'ok': False, 'description': 'нет связи с api.telegram.org'}
        err = '' if resp.get('ok') else str(resp.get('description') or 'ошибка')[:200]
        retry = (resp.get('parameters') or {}).get('retry_after')
        if retry:
            err += f' (повторить через {int(retry) // 60 or 1} мин)'
        steps.append({'step': label, 'ok': bool(resp.get('ok')), 'error': err})

    for lang, p in PROFILE.items():
        tag = f' [{lang}]' if lang else ' [ru]'
        code = lang or None
        run('Имя' + tag, 'setMyName', name=p['name'], language_code=code)
        run('Описание' + tag, 'setMyDescription', description=p['description'], language_code=code)
        run('Короткое описание' + tag, 'setMyShortDescription', short_description=p['short_description'], language_code=code)
        run('Команды (личные чаты)' + tag, 'setMyCommands', commands=_cmds(p['commands']),
            scope={'type': 'default'}, language_code=code)
        run('Команды (группы)' + tag, 'setMyCommands', commands=_cmds(p['group_commands']),
            scope={'type': 'all_group_chats'}, language_code=code)
    if photo:
        run('Аватар', 'setMyProfilePhoto', files={'avatar': ('avatar.jpg', photo, 'image/jpeg')},
            photo={'type': 'static', 'photo': 'attach://avatar'})
    return steps


def default_avatar():
    try:
        with open(AVATAR_PATH, 'rb') as fh:
            data = fh.read()
        return data if data.startswith(JPEG_MAGIC) else None
    except OSError:
        return None


def t(lang, key, **kw):
    table = TEXT.get(lang, TEXT['ru'])
    return (table[key] if key in table else TEXT['ru'][key]).format(**kw)  # platform/admin texts exist in Russian only


class TelegramAPI:
    """Minimal Bot API client. Never logs the token."""

    def __init__(self, token):
        if not TOKEN_RE.fullmatch(token or ''):
            raise InputError('Некорректный токен Telegram-бота')
        self._base = f'https://api.telegram.org/bot{token}/'

    def call(self, method, http_timeout=20, **params):
        data = urllib.parse.urlencode({k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
                                       for k, v in params.items() if v is not None}).encode()
        req = urllib.request.Request(self._base + method, data=data)
        return self._send(req, http_timeout)

    def call_multipart(self, method, files, http_timeout=60, **params):
        """POST multipart/form-data; files = {field: (filename, bytes, content_type)}."""
        boundary = 'cam' + uuid.uuid4().hex
        parts = []
        for k, v in params.items():
            if v is None:
                continue
            v = json.dumps(v) if isinstance(v, (dict, list)) else str(v)
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n'.encode() + v.encode() + b'\r\n')
        for field, (fname, data, ctype) in (files or {}).items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{fname}"\r\n'
                         f'Content-Type: {ctype}\r\n\r\n'.encode() + data + b'\r\n')
        body = b''.join(parts) + f'--{boundary}--\r\n'.encode()
        req = urllib.request.Request(self._base + method, data=body,
                                     headers={'Content-Type': f'multipart/form-data; boundary={boundary}'})
        return self._send(req, http_timeout)

    def _send(self, req, http_timeout):
        try:
            with urllib.request.urlopen(req, timeout=http_timeout) as resp:
                body = json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read())
            except ValueError:
                body = {'ok': False, 'error_code': exc.code, 'description': 'HTTP error'}
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ConnectionError(type(exc).__name__) from None
        return body


class Bot:
    def __init__(self, store, token_loader, api_factory=TelegramAPI, summary_fn=None, update_fn=None):
        self.store = store
        self.summary_fn = summary_fn  # (school_id, day) -> {'text', ...}; daily report for staff chats
        self.update_fn = update_fn  # () -> [(chat_id, lang, 'update', fields)]; platform update notices for admins
        self.token_loader = token_loader
        self.api_factory = api_factory
        self.api = None
        self.username = None
        self.offset = None
        self.stop = threading.Event()
        self.status = 'disabled'
        self.last_error = ''
        self.conflicts = 0
        self.started_at = time.time()      # the superadmin hears once per process start that the server is up
        self.outbox = queue.Queue()        # messages an admin sends now (e.g. to latecomers), not on the 60 s cycle

    # ---------------------------------------------------------------- lifecycle
    def start(self):
        threading.Thread(target=self._poll_loop, name='tg-poll', daemon=True).start()
        threading.Thread(target=self._notify_loop, name='tg-notify', daemon=True).start()
        threading.Thread(target=self._outbox_loop, name='tg-outbox', daemon=True).start()
        threading.Thread(target=self._profile_loop, name='tg-profile', daemon=True).start()

    def ensure_profile(self):
        """Fill the bot's name, descriptions, command menu and avatar once per PROFILE_VERSION, so a fresh
        deployment shows a finished bot without anyone pressing the button in the panel. Returns True when done."""
        if self.store.get_setting('telegram_profile_version') == str(PROFILE_VERSION):
            return True
        if self.api is None or self.status != 'running':
            return False
        steps = setup_profile(self.api, default_avatar())
        failed = [s for s in steps if not s['ok']]
        # the bot name is rate-limited by Telegram for hours: do not hold the rest of the profile hostage to it
        if all(s['step'].startswith('Имя') for s in failed):
            self.store.set_setting('telegram_profile_version', str(PROFILE_VERSION))
            self.store.set_setting('telegram_profile_at', iso(now_utc()))
            LOG.info('Telegram bot profile v%s applied%s', PROFILE_VERSION, ' (name pending)' if failed else '')
            return True
        LOG.warning('Telegram bot profile: %s', '; '.join(f"{s['step']}: {s['error']}" for s in failed))
        return False

    def _profile_loop(self):
        wait = 20
        while not self.stop.wait(wait):
            try:
                if self.ensure_profile():
                    return
            except Exception:
                LOG.exception('bot profile setup failed')
            wait = 3600 if self.status == 'running' else 30

    def enqueue(self, messages):
        """[(chat_id, text)] to send as soon as possible. Returns False when the bot is not running."""
        if self.api is None or self.status != 'running':
            return False
        for chat_id, text in messages:
            self.outbox.put((chat_id, text))
        return True

    def flush_outbox(self):
        sent = 0
        while True:
            try:
                chat_id, text = self.outbox.get_nowait()
            except queue.Empty:
                return sent
            if self.send(chat_id, text):
                sent += 1

    def _outbox_loop(self):
        while not self.stop.is_set():
            try:
                chat_id, text = self.outbox.get(timeout=2)
            except queue.Empty:
                continue
            try:
                self.send(chat_id, text)
            except Exception:
                LOG.exception('outbox send failed')

    def _ensure_api(self):
        if not self.store.get_setting('telegram_enabled'):
            self.api, self.status = None, 'disabled'
            return False
        if self.api is None:
            token = self.token_loader()
            if not token:
                self.status, self.last_error = 'error', 'Нет токена (ATTENDANCE_TELEGRAM_TOKEN в .env)'
                return False
            self.api = self.api_factory(token)
            me = self.api.call('getMe')
            if not me.get('ok'):
                self.api, self.status, self.last_error = None, 'error', me.get('description', 'getMe failed')
                return False
            self.username = me['result']['username']
            if self.store.get_setting('telegram_bot_username') not in (None, self.username):
                # token was swapped for another bot: stay off until a superadmin re-enables explicitly
                self.store.set_setting('telegram_enabled', '')
                self.api, self.status, self.last_error = None, 'error', 'Токен принадлежит другому боту — включите заново'
                return False
            self.status = 'starting'
        return True

    def poll_once(self):
        """One getUpdates round. Returns seconds to wait before the next round (0 = immediately)."""
        try:
            if not self._ensure_api():
                return 15
            resp = self.api.call('getUpdates', http_timeout=35, offset=self.offset, timeout=25, allowed_updates=['message'])
            if not resp.get('ok'):
                if resp.get('error_code') == 409:
                    self.conflicts += 1
                    LOG.warning('Telegram 409 Conflict #%d: another program is polling this bot', self.conflicts)
                    self.status, self.last_error = 'error', 'Этот бот уже используется другой программой (409 Conflict)'
                else:
                    self.last_error = resp.get('description', 'getUpdates failed')
                return 30
            if self.status != 'running':
                LOG.info('Telegram bot @%s is polling', self.username)
            self.status, self.last_error = 'running', ''  # (re)covered: notifications resume
            for update in resp.get('result', []):
                self.offset = update['update_id'] + 1
                try:
                    self.handle_update(update)
                except Exception:
                    LOG.exception('update handling failed')
            return 0
        except ConnectionError as exc:
            self.last_error = f'Нет связи с Telegram ({exc})'
            return 10
        except Exception:
            LOG.exception('telegram poll loop error')
            return 10

    def _poll_loop(self):
        while not self.stop.is_set():
            wait = self.poll_once()
            if wait:
                self.stop.wait(wait)

    def _notify_loop(self):
        while not self.stop.is_set():
            self.stop.wait(60)
            try:
                if self.api is not None and self.status == 'running':
                    self.run_notifications()
            except Exception:
                LOG.exception('notification cycle failed')

    # ---------------------------------------------------------------- messaging
    def send(self, chat_id, text, reply_markup=None):
        if self.api is None:
            return False
        resp = self.api.call('sendMessage', chat_id=chat_id, text=text[:4000], disable_web_page_preview='true',
                             reply_markup=reply_markup)
        if not resp.get('ok'):
            code, desc = resp.get('error_code'), str(resp.get('description', '')).lower()
            if code == 403 or (code == 400 and 'chat not found' in desc):
                self.store.tg_deactivate_chat(chat_id)  # user blocked the bot / bot removed from the group
            elif code == 429:
                time.sleep(min(30, resp.get('parameters', {}).get('retry_after', 5)))
            return False
        time.sleep(0.05)  # stay far below Telegram's 30 msg/s limit
        return True

    @staticmethod
    def phone_keyboard(lang):
        return {'keyboard': [[{'text': t(lang, 'share_phone_button'), 'request_contact': True}]],
                'resize_keyboard': True, 'one_time_keyboard': True}

    def handle_contact(self, msg, lang):
        """An employee shared a contact. Only the sender's OWN number counts (Telegram verified it for this account)."""
        chat_id = msg['chat']['id']
        contact = msg['contact']
        if msg['chat'].get('type') != 'private' or contact.get('user_id') != msg.get('from', {}).get('id'):
            self.send(chat_id, t(lang, 'phone_not_own'), reply_markup=self.phone_keyboard(lang))
            return
        found = self.store.tg_link_phone(chat_id, contact.get('phone_number', ''), lang)
        remove = {'remove_keyboard': True}
        if not found:
            digits = re.sub(r'\D', '', contact.get('phone_number', ''))
            self.send(chat_id, t(lang, 'phone_not_found', phone='+' + digits[:3] + '…' + digits[-2:] if digits else '?'), reply_markup=remove)
            return
        for f in found:
            self.send(chat_id, t(lang, 'linked_self', **f), reply_markup=remove)

    def handle_update(self, update):
        msg = update.get('message')
        if not msg:
            return
        chat = msg['chat']
        chat_id = chat['id']
        lang = self.store.tg_chat_lang(chat_id) or ('uz' if (msg.get('from', {}).get('language_code') or '').startswith('uz') else 'ru')
        if 'contact' in msg:
            self.handle_contact(msg, lang)
            return
        if 'text' not in msg:
            return
        text = msg['text'].strip()
        cmd, _, arg = text.partition(' ')
        cmd = cmd.split('@', 1)[0].lower()
        if cmd in ('/start', '/link'):
            if not arg.strip():
                self.send(chat_id, t(lang, 'help'))
                if chat.get('type') == 'private':
                    self.send(chat_id, t(lang, 'ask_phone'), reply_markup=self.phone_keyboard(lang))
                return
            try:
                info = self.store.tg_redeem(arg.strip(), chat_id, chat.get('type', 'private'), lang)
            except (NotFound, InputError):
                self.send(chat_id, t(lang, 'bad_code'))
                return
            key = {'parent': 'linked_parent', 'staff': 'linked_staff', 'group': 'linked_group', 'self': 'linked_self',
                   'platform': 'linked_platform'}[info['kind']]
            self.send(chat_id, t(lang, key, **info))
        elif cmd == '/stop':
            n = self.store.tg_unlink_chat(chat_id)
            self.send(chat_id, t(lang, 'stopped' if n else 'nothing'))
        elif cmd == '/lang':
            new = 'ru' if lang == 'uz' else 'uz'
            self.store.tg_set_lang(chat_id, new)
            self.send(chat_id, t(new, 'lang_set'))
        elif cmd == '/status':
            lines = self.store.tg_status_lines(chat_id)
            if not lines:
                self.send(chat_id, t(lang, 'nothing'))
            else:
                self.send(chat_id, '\n'.join(t(lang, 'status_line', name=n, status=STATUS_WORD[lang].get(s, s)) for n, s in lines))
        elif chat.get('type') == 'private':
            self.send(chat_id, t(lang, 'help'))

    # ---------------------------------------------------------------- notifications
    def run_notifications(self, now=None):
        """One pass: turn today's attendance into parent/staff messages exactly once."""
        sent = 0
        items = list(self.store.tg_pending_notifications(now))
        items += self.store.tg_staff_digests(now)
        items += billing.client_notifications(self.store, now)
        items += billing.platform_notifications(self.store, now, started_at=self.started_at)
        if self.summary_fn is not None:
            items += self.daily_summaries(now)
        if self.update_fn is not None:
            items += self.update_fn()
        for item in items:
            chat_id, lang, key, fields = item
            text = t(lang, key, **fields)
            if self.store.tg_mark_sent(item_key := fields['_dedupe'] + f':{chat_id}'):
                if self.send(chat_id, text):
                    sent += 1
                else:
                    self.store.tg_unmark_sent(item_key)
        return sent

    def daily_summaries(self, now=None):
        """Once per school day, at the school's summary_time, a report for staff chats and groups."""
        now = now or now_utc()
        local = now.astimezone(TZ)
        day = local.date().isoformat()
        out = []
        for sid, chats in self.store.tg_staff_chats().items():
            school = self.store.get_school(sid)
            if local.strftime('%H:%M') < school.get('summary_time', '15:00') or subscription(school, local.date())['read_only']:
                continue
            key = f'sum:{sid}:{day}'
            pending = [(chat, lang) for chat, lang in chats if not self.store.tg_was_sent(f'{key}:{chat}')]
            if not pending:
                continue
            summary = self.store.get_summary(sid, day) or self.summary_fn(sid, day)
            if 'уроков по расписанию не было' in summary['text']:
                continue
            for chat, lang in pending:
                out.append((chat, lang, 'summary', {'day': day, 'text': summary['text'], '_dedupe': key}))
        return out
