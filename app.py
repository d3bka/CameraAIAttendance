"""Camera Attendance AI platform: HTTP API + web panel (stdlib only).

Run behind an HTTPS reverse proxy for anything except a local test.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import gzip
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import socket
import sys
import threading
import time
import traceback
from collections import deque
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import envfile

envfile.load()  # .env must be applied before core reads ATTENDANCE_TZ at import

import billing
import imports
import nvr
import schedule_import
import staff_import
import summaries
import telegram_bot
import updates
from core import Forbidden, InputError, NotFound, Store, iso, local_today, now_utc, subscription, TZ_NAME

ROOT = Path(__file__).resolve().parent
MAX_BODY = 64 * 1024
MAX_UPLOAD_BODY = 5 * 1024 * 1024
MAX_IMPORT_BODY = 8 * 1024 * 1024
SESSION_COOKIE = 'cat_sid'
LOG = logging.getLogger('attendance')

STATIC = {'/': 'landing.html', '/landing.css': 'landing.css', '/landing.js': 'landing.js',
          '/app': 'index.html', '/index.html': 'index.html', '/app.js': 'app.js', '/features.js': 'features.js',
          '/staff.js': 'staff.js', '/updates.js': 'updates.js', '/cameras.js': 'cameras.js', '/platform.js': 'platform.js',
          '/live.js': 'live.js', '/schedule.js': 'schedule.js', '/style.css': 'style.css',
          '/i18n.js': 'i18n.js', '/uz.js': 'uz.js', '/tour.js': 'tour.js',
          '/manrope-cyrillic.woff2': 'manrope-cyrillic.woff2', '/manrope-latin.woff2': 'manrope-latin.woff2'}
CONTENT_TYPES = {'html': 'text/html; charset=utf-8', 'js': 'text/javascript; charset=utf-8', 'css': 'text/css; charset=utf-8',
                 'jpg': 'image/jpeg', 'webp': 'image/webp', 'png': 'image/png', 'woff2': 'font/woff2'}
IMAGE_PATH = re.compile(r'/img/[a-z0-9-]{1,64}\.(jpg|webp|png)')
COMPRESSIBLE = ('html', 'js', 'css')
GZIP_MIN = 1400               # smaller bodies fit in one TCP packet anyway
DRAIN_MAX = 32 * 1024 * 1024  # an unread request body up to this size is read and dropped before an error answer
PAGE_CSP =("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
            "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


class LoginThrottle:
    """In-memory per-IP limiter for failed logins (per-user lockout lives in the DB)."""

    def __init__(self, limit=20, window=900):
        self.limit, self.window = limit, window
        self.failures: dict[str, deque] = {}
        self.lock = threading.Lock()

    def blocked(self, ip):
        with self.lock:
            q = self.failures.get(ip)
            now = time.monotonic()
            while q and now - q[0] > self.window:
                q.popleft()
            return bool(q) and len(q) >= self.limit

    def fail(self, ip):
        with self.lock:
            self.failures.setdefault(ip, deque()).append(time.monotonic())
            if len(self.failures) > 10000:
                self.failures.clear()


def load_web_assets(web=ROOT / 'web'):
    """The UI is read into memory once, at start. A `git pull` without a restart used to serve the NEW
    pages to the OLD running API: new buttons then failed with "Not found". Now the UI always matches the code
    that runs, and the panel says a restart is needed (see code_version). Text files are gzipped once here."""
    assets = {}
    for path in sorted([*web.glob('*'), *(web / 'img').glob('*')]):
        ext = path.suffix[1:]
        if not path.is_file() or ext not in CONTENT_TYPES:
            continue
        data = path.read_bytes()
        packed = gzip.compress(data, 9, mtime=0) if ext in COMPRESSIBLE and len(data) >= GZIP_MIN else None
        etag = '"' + hashlib.sha256(data).hexdigest()[:20] + '"'
        assets[path.relative_to(web).as_posix()] = (data, packed, etag, CONTENT_TYPES[ext])
    return assets


def code_version():
    """Commit of the code on disk (git clone), else the newest .py change: compared with the value taken at start."""
    sha = updates.git_head()
    if sha:
        return sha
    try:
        return str(max(p.stat().st_mtime_ns for p in ROOT.glob('*.py')))
    except (OSError, ValueError):
        return None


class ApiServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64
    # On Windows SO_REUSEADDR lets another process bind the SAME port and hijack traffic.
    allow_reuse_address = os.name != 'nt'

    def server_bind(self):
        if os.name == 'nt' and hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(self, address, store: Store, secure_cookies=False, trust_proxy=False):
        self.store = store
        self.assets = load_web_assets()
        self.started_code = code_version()
        self.secure_cookies = secure_cookies
        self.trust_proxy = trust_proxy
        self.throttle = LoginThrottle()
        self.form_throttle = LoginThrottle(limit=5, window=3600)
        self.summary_throttle = LoginThrottle(limit=10, window=3600)
        self.message_throttle = LoginThrottle(limit=30, window=3600)
        self.live_audit = {}
        super().__init__(address, Handler)


ROUTES = []


def route(method, pattern, auth, limit=None, raw=False, always=False):
    """auth: public | session | super | staff | admin | token.
    staff/admin routes start with /api/s/<sid>/ and are restricted to that school (a superadmin needs a support session).
    limit: max request body; raw=True passes the body as bytes (file uploads) instead of JSON.
    always=True: allowed even when the client's subscription made the cabinet read-only."""
    regex = re.compile('^' + pattern + '$')

    def wrap(fn):
        ROUTES.append((method, regex, auth, fn, {'limit': limit, 'raw': raw, 'always': always}))
        return fn
    return wrap


class Handler(BaseHTTPRequestHandler):
    server_version = 'CameraAttendance/2.0'
    sys_version = ''
    timeout = 30  # drop idle/slow clients; HTTP/1.0 => one request per connection

    # ------------------------------------------------------------- plumbing
    def log_message(self, fmt, *args):
        # Request lines only; tokens travel in headers/cookies and are never logged.
        line = fmt % args
        if any(p in line for p in ('/api/worker/requests ', '/api/worker/cameras ', '/api/worker/live ', '/live.jpg?', '/live ')) and '" 200 ' in line:
            return  # polled every few seconds by the AI worker: successful polls would flood the log
        LOG.info('%s %s', self.client_ip(), line)

    def client_ip(self):
        if self.server.trust_proxy:
            forwarded = self.headers.get('X-Forwarded-For', '')
            if forwarded:
                return forwarded.split(',')[-1].strip()[:64]
        return self.client_address[0]

    def common_headers(self, csp="default-src 'none'; frame-ancestors 'none'"):
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Cross-Origin-Opener-Policy', 'same-origin')
        self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
        self.send_header('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
        self.send_header('Content-Security-Policy', csp)
        if self.server.secure_cookies:
            self.send_header('Strict-Transport-Security', 'max-age=31536000')

    def accepts_gzip(self):
        return 'gzip' in self.headers.get('Accept-Encoding', '').lower()

    def discard_body(self):
        """Answering before the request body was read (401, 404, too large...) and then closing the socket makes
        the OS reset the connection: the browser shows "Failed to fetch" instead of our error. Read it first."""
        if getattr(self, 'body_consumed', True):
            return
        self.body_consumed = True
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            return
        if not 0 < length <= DRAIN_MAX or self.headers.get('Transfer-Encoding'):
            return
        try:
            while length > 0:
                chunk = self.rfile.read(min(1 << 16, length))
                if not chunk:
                    return
                length -= len(chunk)
        except OSError:
            return

    def respond(self, status, data, headers=None):
        self.discard_body()
        body = json.dumps(data, ensure_ascii=False).encode('utf-8')
        # GET lists (attendance, events, students) shrink 5-10x. Never answers that carry a secret (BREACH).
        packed = (self.command == 'GET' and len(body) >= GZIP_MIN and self.accepts_gzip()
                  and not (isinstance(data, dict) and ('csrf' in data or 'token' in data)))
        if packed:
            body = gzip.compress(body, 5)
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Vary', 'Accept-Encoding')
        if packed:
            self.send_header('Content-Encoding', 'gzip')
        self.common_headers()
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def send_bytes(self, data, content_type, csp=PAGE_CSP, cache='no-store', headers=None):
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', cache)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.common_headers(csp)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)

    def cookie_token(self):
        raw = self.headers.get('Cookie')
        if not raw:
            return None
        try:
            cookie = SimpleCookie()
            cookie.load(raw)
        except Exception:
            return None
        morsel = cookie.get(SESSION_COOKIE)
        return morsel.value if morsel else None

    def session_cookie(self, token, max_age):
        parts = [f'{SESSION_COOKIE}={token}', 'Path=/', 'HttpOnly', 'SameSite=Strict', f'Max-Age={max_age}']
        if self.server.secure_cookies:
            parts.append('Secure')
        return '; '.join(parts)

    def read_body(self, limit, raw=False):
        if self.headers.get('Transfer-Encoding'):
            raise InputError('Chunked bodies are not supported')
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            raise InputError('Invalid Content-Length') from None
        if length < 0 or length > limit:
            raise InputError('Тело запроса слишком большое')
        self.body_consumed = True
        if raw:
            data = bytearray()
            while len(data) < length:
                chunk = self.rfile.read(min(1 << 20, length - len(data)))
                if not chunk:
                    raise InputError('Загрузка прервана')
                data.extend(chunk)
            return bytes(data)
        if length == 0:
            return {}
        if self.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json':
            raise InputError('Content-Type must be application/json')
        try:
            obj = json.loads(self.rfile.read(length))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise InputError('Invalid JSON') from None
        if not isinstance(obj, dict):
            raise InputError('Expected a JSON object')
        return obj

    def query(self, name, default=None):
        return parse_qs(urlsplit(self.path).query).get(name, [default])[0]

    def query_int(self, name):
        value = self.query(name)
        if value in (None, ''):
            return None
        if not value.isdigit() or len(value) > 9:
            raise InputError(f'{name} must be a positive integer')
        return int(value)

    # ------------------------------------------------------------- dispatch
    def do_GET(self):
        self.dispatch('GET')

    def do_HEAD(self):
        self.dispatch('GET')

    def do_POST(self):
        self.dispatch('POST')

    def do_PUT(self):
        self.dispatch('PUT')

    def do_DELETE(self):
        self.dispatch('DELETE')

    def dispatch(self, method):
        path = urlsplit(self.path).path
        self.body_consumed = method not in ('POST', 'PUT', 'DELETE')
        try:
            if method == 'GET' and path in STATIC:
                return self.static(STATIC[path])
            if method == 'GET' and IMAGE_PATH.fullmatch(path):
                return self.static(path[1:], cache='public, max-age=86400')
            if not path.startswith('/api/'):
                return self.respond(404, {'error': 'Not found'})
            allowed = False
            for m, regex, auth, fn, opts in ROUTES:
                match = regex.match(path)
                if not match:
                    continue
                if m != method:
                    allowed = True
                    continue
                args = [int(g) for g in match.groups()]
                if not self.authorize(auth, method, args, opts):
                    return
                limit = opts['limit'] or (MAX_UPLOAD_BODY if path.endswith('/photos') and method == 'POST' else MAX_BODY)
                self.body = self.read_body(limit, opts['raw']) if method in ('POST', 'PUT') else {}
                result = fn(self, *args)
                if result is not None:
                    self.respond(200, result)
                return
            return self.respond(405 if allowed else 404, {'error': 'Method not allowed' if allowed else 'Not found'})
        except (NotFound, Forbidden, InputError, imports.ImportError_) as exc:
            return self.respond(getattr(exc, 'status', 400), {'error': str(exc)})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            LOG.error('Unhandled error on %s %s\n%s', method, path, traceback.format_exc())
            try:
                return self.respond(500, {'error': 'Внутренняя ошибка сервера'})
            except OSError:
                return

    def authorize(self, auth, method, args, opts=None):
        self.user = None
        self.token_sid = None
        if auth == 'public':
            return True
        if auth == 'token':
            sid = self.server.store.token_school(self.headers.get('X-Ingest-Token', ''))
            if sid is None:
                self.respond(401, {'error': 'Invalid device token'})
                return False
            self.token_sid = sid
            return True
        user = self.server.store.session_user(self.cookie_token())
        if user is None:
            self.respond(401, {'error': 'Требуется вход в систему'})
            return False
        if method in ('POST', 'PUT', 'DELETE'):
            supplied = self.headers.get('X-CSRF-Token', '')
            if not supplied or not hmac.compare_digest(supplied, user['csrf']):
                self.respond(403, {'error': 'CSRF token mismatch; обновите страницу'})
                return False
        self.user = user
        role = user['role']
        if (role != 'superadmin' and method in ('POST', 'PUT', 'DELETE') and not (opts or {}).get('always')
                and subscription(user)['read_only']):
            self.respond(402, {'error': 'Подписка закончилась: кабинет работает в режиме только чтения. '
                                        'Камеры продолжают отмечать посещаемость — после продления всё сразу заработает.',
                               'read_only': True})
            return False
        if auth == 'session':
            return True
        if auth == 'super':
            if role != 'superadmin':
                self.respond(403, {'error': 'Только для супер-администратора'})
                return False
            return True
        # staff/admin: first path arg is the school id
        sid = args[0]
        if role == 'superadmin':
            # the platform owner does not browse clients' pupils, photos and journals; support sessions are audited
            if user.get('support_school_id') != sid:
                self.respond(403, {'error': 'Данные клиента закрыты. Откройте кабинет кнопкой «Поддержка» в разделе «Клиенты».',
                                   'support_required': True})
                return False
        elif user['school_id'] != sid:
            self.respond(404, {'error': 'Школа не найдена'})
            return False
        if auth == 'admin' and role not in ('superadmin', 'school_admin'):
            self.respond(403, {'error': 'Недостаточно прав'})
            return False
        return True

    def actor(self):
        return self.user

    def static(self, name, cache='no-cache'):
        """From memory (load_web_assets). no-cache + ETag: the browser revalidates and gets a tiny 304."""
        asset = self.server.assets.get(name)
        if asset is None:
            return self.respond(404, {'error': 'Not found'})
        data, packed, etag, content_type = asset
        headers = {'ETag': etag, 'Vary': 'Accept-Encoding'}
        if etag in self.headers.get('If-None-Match', ''):
            self.send_response(304)
            for header, value in [*headers.items(), ('Cache-Control', cache)]:
                self.send_header(header, value)
            self.end_headers()
            return None
        if packed and self.accepts_gzip():
            data, headers['Content-Encoding'] = packed, 'gzip'
        self.send_bytes(data, content_type, cache=cache, headers=headers)


# ============================================================== auth & profile
@route('POST', r'/api/login', 'public')
def login(h: Handler):
    ip = h.client_ip()
    if h.server.throttle.blocked(ip):
        return h.respond(429, {'error': 'Слишком много попыток входа. Подождите 15 минут.'})
    try:
        user = h.server.store.authenticate(h.body.get('username'), h.body.get('password'), ip)
    except InputError as exc:
        h.server.throttle.fail(ip)
        return h.respond(401, {'error': str(exc)})
    token, csrf = h.server.store.create_session(user['id'], ip)
    h.respond(200, {'user': _me(user), 'csrf': csrf},
              {'Set-Cookie': h.session_cookie(token, 12 * 3600)})


@route('POST', r'/api/logout', 'session', always=True)
def logout(h: Handler):
    h.server.store.delete_session(h.cookie_token())
    h.respond(200, {'ok': True}, {'Set-Cookie': h.session_cookie('', 0)})


def _me(user):
    out = {k: user.get(k) for k in ('id', 'username', 'full_name', 'role', 'school_id', 'school_name', 'client_kind')}
    if user.get('school_id'):
        out['subscription'] = subscription(user)
    if user.get('support_school_id'):
        out['support'] = {'school_id': user['support_school_id'], 'until': user['support_until']}
    return out


@route('GET', r'/api/me', 'public')
def me(h: Handler):
    user = h.server.store.session_user(h.cookie_token())
    if user is None:
        return {'user': None}
    data = {'user': _me(user), 'csrf': user['csrf'], 'timezone': TZ_NAME, 'today': local_today()}
    store = h.server.store
    data['bot'] = store.get_setting('telegram_bot_username') if store.get_setting('telegram_enabled') == '1' else None
    if user['role'] == 'superadmin':
        data['restart_needed'] = bool((_running_version(h.server) or {}).get('restart_needed'))
    if user.get('support_school_id'):
        school = h.server.store.get_school(user['support_school_id'])
        data['user']['support'].update(school_name=school['name'], client_kind=school['client_kind'],
                                       subscription=subscription(school))
    return data


@route('POST', r'/api/me/password', 'session', always=True)
def change_password(h: Handler):
    h.server.store.change_own_password(h.user['id'], h.body.get('old_password'), h.body.get('new_password'))
    h.respond(200, {'ok': True, 'relogin': True}, {'Set-Cookie': h.session_cookie('', 0)})


# ============================================================== schools & users
@route('GET', r'/api/schools', 'session')
def schools(h: Handler):
    if h.user['role'] == 'superadmin':
        return {'schools': h.server.store.list_schools()}
    return {'schools': h.server.store.list_schools(only_id=h.user['school_id'])}


@route('POST', r'/api/schools', 'super')
def create_school(h: Handler):
    return h.server.store.create_school(h.body, h.actor())


@route('PUT', r'/api/s/(\d{1,9})', 'admin')
def update_school(h: Handler, sid):
    return h.server.store.update_school(sid, h.body, h.actor())


@route('DELETE', r'/api/s/(\d{1,9})', 'super')
def delete_school(h: Handler, sid):
    return h.server.store.delete_school(sid, h.actor())


@route('GET', r'/api/users', 'session')
def users(h: Handler):
    role = h.user['role']
    if role == 'superadmin':
        return {'users': h.server.store.list_users(h.query_int('school_id'))}
    if role == 'school_admin':
        return {'users': h.server.store.list_users(h.user['school_id'])}
    raise Forbidden('Недостаточно прав')


@route('POST', r'/api/users', 'session')
def create_user(h: Handler):
    if h.user['role'] == 'teacher':
        raise Forbidden('Недостаточно прав')
    return h.server.store.create_user(h.body, h.actor())


@route('PUT', r'/api/users/(\d{1,9})', 'session')
def update_user(h: Handler, uid):
    if h.user['role'] == 'teacher':
        raise Forbidden('Недостаточно прав')
    return h.server.store.update_user(uid, h.body, h.actor())


@route('DELETE', r'/api/users/(\d{1,9})', 'session')
def delete_user(h: Handler, uid):
    if h.user['role'] == 'teacher':
        raise Forbidden('Недостаточно прав')
    return h.server.store.delete_user(uid, h.actor())


@route('GET', r'/api/audit', 'session')
def audit(h: Handler):
    if h.user['role'] == 'superadmin':
        return {'audit': h.server.store.list_audit(h.query_int('school_id'))}
    if h.user['role'] == 'school_admin':
        return {'audit': h.server.store.list_audit(h.user['school_id'])}
    raise Forbidden('Недостаточно прав')


# ============================================================== school-scoped data
@route('GET', r'/api/s/(\d{1,9})/overview', 'staff')
def overview(h, sid):
    return h.server.store.overview(sid, h.query('date') or local_today())


@route('GET', r'/api/s/(\d{1,9})/classes', 'staff')
def classes(h, sid):
    return {'classes': h.server.store.list_classes(sid)}


@route('POST', r'/api/s/(\d{1,9})/classes', 'admin')
def create_class(h, sid):
    return h.server.store.create_class(sid, h.body, h.actor())


@route('DELETE', r'/api/s/(\d{1,9})/classes/(\d{1,9})', 'admin')
def delete_class(h, sid, cid):
    return h.server.store.delete_class(sid, cid, h.actor())


@route('GET', r'/api/s/(\d{1,9})/students', 'staff')
def students(h, sid):
    return {'students': h.server.store.list_students(sid, h.query_int('class_id'))}


@route('POST', r'/api/s/(\d{1,9})/students', 'admin')
def create_student(h, sid):
    return h.server.store.create_student(sid, h.body, h.actor())


@route('PUT', r'/api/s/(\d{1,9})/students/(\d{1,9})', 'admin')
def update_student(h, sid, stid):
    return h.server.store.update_student(sid, stid, h.body, h.actor())


@route('DELETE', r'/api/s/(\d{1,9})/students/(\d{1,9})', 'admin')
def delete_student(h, sid, stid):
    return h.server.store.delete_student(sid, stid, h.actor())


@route('POST', r'/api/s/(\d{1,9})/students/(\d{1,9})/photos', 'admin')
def upload_photo(h, sid, stid):
    data = h.body.get('data_base64')
    if not isinstance(data, str):
        raise InputError('data_base64 is required')
    if data.startswith('data:'):
        data = data.split(',', 1)[-1]
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise InputError('Некорректные данные изображения') from None
    return h.server.store.add_photo(sid, stid, raw, h.actor())


@route('GET', r'/api/s/(\d{1,9})/photos/(\d{1,9})', 'staff')
def get_photo(h, sid, pid):
    path, mime = h.server.store.photo_file(sid, pid)
    h.send_bytes(path.read_bytes(), mime, csp="default-src 'none'", cache='private, no-store')


@route('DELETE', r'/api/s/(\d{1,9})/photos/(\d{1,9})', 'admin')
def delete_photo(h, sid, pid):
    return h.server.store.delete_photo(sid, pid, h.actor())


@route('GET', r'/api/s/(\d{1,9})/cameras', 'staff')
def cameras(h, sid):
    return {'cameras': h.server.store.list_cameras(sid)}


@route('POST', r'/api/s/(\d{1,9})/cameras', 'admin')
def create_camera(h, sid):
    return h.server.store.create_camera(sid, h.body, h.actor())


@route('DELETE', r'/api/s/(\d{1,9})/cameras/(\d{1,9})', 'admin')
def delete_camera(h, sid, cam):
    return h.server.store.delete_camera(sid, cam, h.actor())


@route('PUT', r'/api/s/(\d{1,9})/cameras/(\d{1,9})', 'admin')
def update_camera(h, sid, cam):
    return h.server.store.update_camera(sid, cam, h.body, h.actor())


@route('POST', r'/api/s/(\d{1,9})/cameras/(\d{1,9})/check', 'admin')
def camera_check(h, sid, cam):
    return h.server.store.request_snapshot(sid, cam, h.actor())


@route('GET', r'/api/s/(\d{1,9})/cameras/(\d{1,9})/snapshot', 'admin')
def camera_snapshot_info(h, sid, cam):
    snap, waiting = h.server.store.get_snapshot(sid, cam)
    if snap is None:
        return {'state': 'waiting' if waiting else 'none'}
    return {'state': 'ready', 'taken_at': snap['at'].isoformat(timespec='seconds'), 'has_image': snap['image'] is not None,
            **snap['info']}


@route('GET', r'/api/s/(\d{1,9})/cameras/(\d{1,9})/snapshot\.jpg', 'admin')
def camera_snapshot_image(h, sid, cam):
    snap, _ = h.server.store.get_snapshot(sid, cam)
    if not snap or snap['image'] is None:
        raise NotFound('Снимка нет')
    h.send_bytes(snap['image'], 'image/jpeg', csp="default-src 'none'", cache='private, no-store')


# ---------------------------------------------------------------- recorders (NVR)
@route('GET', r'/api/s/(\d{1,9})/nvrs', 'admin')
def nvr_list(h, sid):
    return {'nvrs': h.server.store.list_nvrs(sid)}


@route('POST', r'/api/s/(\d{1,9})/nvrs', 'admin')
def nvr_create(h, sid):
    return h.server.store.create_nvr(sid, h.body, h.actor())


@route('PUT', r'/api/s/(\d{1,9})/nvrs/(\d{1,9})', 'admin')
def nvr_update(h, sid, nid):
    return h.server.store.update_nvr(sid, nid, h.body, h.actor())


@route('DELETE', r'/api/s/(\d{1,9})/nvrs/(\d{1,9})', 'admin')
def nvr_delete(h, sid, nid):
    return h.server.store.delete_nvr(sid, nid, h.actor())


@route('GET', r'/api/s/(\d{1,9})/nvrs/(\d{1,9})/channels', 'admin')
def nvr_channels(h, sid, nid):
    """Recorder channels. The recorder is usually in the school's LAN, out of reach of a cloud platform, so when the
    school's AI worker is online it does the scan (the panel polls: state=waiting -> ready); otherwise we try directly."""
    store = h.server.store
    rec = store.nvr_secret(sid, nid)
    worker = store.worker_status(sid)
    if worker == 'ready':
        if h.query('fresh'):
            store.request_nvr_scan(sid, nid)
            return {'state': 'waiting', 'via': 'worker'}
        data, waiting = store.get_nvr_scan(sid, nid)
        if data is None:
            if not waiting:
                store.request_nvr_scan(sid, nid)
            return {'state': 'waiting', 'via': 'worker'}
        if data['error']:
            raise InputError(data['error'] + ' (проверка с компьютера AI в школе)')
        data, via = dict(data, channels=[dict(c) for c in data['channels']]), 'worker'
    else:
        try:
            data, via = nvr.scan(rec['host'], rec['http_port'], rec['username'], rec['password']), 'platform'
        except nvr.NvrError as exc:
            msg = str(exc)
            if 'недоступен' in msg and _is_private(rec['host']):
                msg += ('. Это адрес локальной сети школы, платформа до него не достаёт. '
                        + ('AI-воркер школы подключён, но старой версии: обновите его (git pull) и перезапустите — '
                           'тогда каналы будут читаться через него.' if worker == 'old' else
                           'Запустите AI-воркер на компьютере в школе — каналы будут читаться через него.'))
            raise InputError(msg) from None
    used = {(c['nvr_id'], c['nvr_channel']): c['name'] for c in store.list_cameras(sid) if c['nvr_id']}
    for ch in data['channels']:
        ch['camera'] = used.get((nid, ch['channel']))
    return {'state': 'ready', 'via': via, 'device': data['device'], 'channels': data['channels'],
            'stream_encrypted': data['stream_encrypted']}


def _is_private(host):
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return not ('.' in host and not host.endswith(('.local', '.lan')))  # bare names resolve only inside the LAN


@route('GET', r'/api/s/(\d{1,9})/lessons', 'staff')
def lessons(h, sid):
    return {'lessons': h.server.store.list_lessons(sid, h.query_int('class_id'))}


@route('POST', r'/api/s/(\d{1,9})/lessons', 'admin')
def create_lesson(h, sid):
    return h.server.store.create_lesson(sid, h.body, h.actor())


@route('DELETE', r'/api/s/(\d{1,9})/lessons/(\d{1,9})', 'admin')
def delete_lesson(h, sid, lid):
    return h.server.store.delete_lesson(sid, lid, h.actor())


@route('GET', r'/api/s/(\d{1,9})/attendance', 'staff')
def attendance(h, sid):
    class_id = h.query_int('class_id')
    if class_id is None:
        raise InputError('class_id is required')
    return h.server.store.attendance(sid, class_id, h.query('date') or local_today())


@route('PUT', r'/api/s/(\d{1,9})/marks', 'staff')
def set_mark(h, sid):
    return h.server.store.set_mark(sid, h.body, h.actor())


@route('GET', r'/api/s/(\d{1,9})/events', 'staff')
def events(h, sid):
    return {'events': h.server.store.list_events(sid, h.query('date') or local_today())}


@route('GET', r'/api/s/(\d{1,9})/reviews', 'staff')
def reviews(h, sid):
    return {'reviews': h.server.store.list_reviews(sid)}


@route('POST', r'/api/s/(\d{1,9})/reviews/(\d{1,9})', 'staff')
def review(h, sid, eid):
    return h.server.store.review_event(sid, eid, h.body.get('decision'), h.actor())


@route('GET', r'/api/s/(\d{1,9})/tokens', 'admin')
def tokens(h, sid):
    return {'tokens': h.server.store.list_tokens(sid)}


@route('POST', r'/api/s/(\d{1,9})/tokens', 'admin')
def create_token(h, sid):
    return h.server.store.create_token(sid, h.body, h.actor())


@route('DELETE', r'/api/s/(\d{1,9})/tokens/(\d{1,9})', 'admin')
def revoke_token(h, sid, tid):
    return h.server.store.revoke_token(sid, tid, h.actor())


# ============================================================== onboarding: invitations & applications
def _throttled(h, throttle):
    if throttle.blocked(h.client_ip()):
        h.respond(429, {'error': 'Слишком много попыток. Повторите позже.'})
        return True
    return False


@route('POST', r'/api/invites/info', 'public')
def invite_info(h):
    if _throttled(h, h.server.throttle):
        return None
    try:
        return h.server.store.invite_info(h.body.get('token'))
    except NotFound:
        h.server.throttle.fail(h.client_ip())
        raise


@route('POST', r'/api/invites/accept', 'public')
def invite_accept(h):
    if _throttled(h, h.server.throttle):
        return None
    try:
        user = h.server.store.accept_invite(h.body.get('token'), h.body)
    except NotFound:
        h.server.throttle.fail(h.client_ip())
        raise
    token, csrf = h.server.store.create_session(user['id'], h.client_ip())
    h.respond(200, {'user': _me(user), 'csrf': csrf}, {'Set-Cookie': h.session_cookie(token, 12 * 3600)})


@route('POST', r'/api/invites', 'session')
def invite_create(h):
    if h.user['role'] == 'teacher':
        raise Forbidden('Недостаточно прав')
    return h.server.store.create_invite(h.body, h.actor())


@route('POST', r'/api/users/(\d{1,9})/reset-link', 'session')
def reset_link(h, uid):
    if h.user['role'] == 'teacher':
        raise Forbidden('Недостаточно прав')
    return h.server.store.create_reset_invite(uid, h.actor())


@route('POST', r'/api/applications', 'public')
def application_submit(h):
    if _throttled(h, h.server.form_throttle):
        return None
    h.server.form_throttle.fail(h.client_ip())  # every submission counts: max 5 per hour per IP
    return h.server.store.submit_application(h.body, h.client_ip())


@route('GET', r'/api/applications', 'super')
def applications(h):
    return {'applications': h.server.store.list_applications()}


@route('POST', r'/api/applications/(\d{1,9})', 'super')
def application_decide(h, aid):
    return h.server.store.decide_application(aid, h.body.get('decision'), h.actor())


# ============================================================== bulk import / export / edits
def _decode_upload(h):
    data = h.body.get('data_base64')
    if not isinstance(data, str):
        raise InputError('data_base64 is required')
    try:
        return base64.b64decode(data.split(',', 1)[-1] if data.startswith('data:') else data, validate=True)
    except (binascii.Error, ValueError):
        raise InputError('Некорректные данные файла') from None


@route('GET', r'/api/import/template.csv', 'session')
def import_template(h):
    h.send_bytes(imports.TEMPLATE_CSV.encode('utf-8'), 'text/csv; charset=utf-8', csp="default-src 'none'")


@route('POST', r'/api/s/(\d{1,9})/import/students', 'admin', limit=MAX_IMPORT_BODY)
def import_students(h, sid):
    rows, errors = imports.parse_students(str(h.body.get('filename', '')), _decode_upload(h))
    result = h.server.store.import_students(sid, rows, h.actor(), dry_run=h.body.get('dry_run', True) is not False,
                                            consent=h.body.get('consent_confirmed') is True)
    result['errors'] = errors + result['errors']
    return result


@route('POST', r'/api/s/(\d{1,9})/import/photos', 'admin', limit=imports.MAX_ZIP_BYTES, raw=True)
def import_photos(h, sid):
    if h.headers.get('Content-Type', '').split(';')[0].strip().lower() not in ('application/zip', 'application/x-zip-compressed',
                                                                               'application/octet-stream'):
        raise InputError('Ожидается ZIP-архив')
    return h.server.store.import_photos(sid, imports.photo_entries(h.body), h.actor())


@route('POST', r'/api/s/(\d{1,9})/students/bulk', 'admin')
def students_bulk(h, sid):
    return h.server.store.bulk_students(sid, h.body, h.actor())


@route('POST', r'/api/s/(\d{1,9})/lessons/copy-day', 'admin')
def lessons_copy_day(h, sid):
    return h.server.store.copy_schedule_day(sid, h.body, h.actor())


@route('GET', r'/api/s/(\d{1,9})/bells', 'staff')
def bells_get(h, sid):
    return h.server.store.get_bells(sid)


@route('PUT', r'/api/s/(\d{1,9})/bells', 'admin')
def bells_set(h, sid):
    return h.server.store.set_bells(sid, h.body, h.actor())


@route('POST', r'/api/s/(\d{1,9})/lessons/generate', 'admin')
def lessons_generate(h, sid):
    return h.server.store.generate_schedule(sid, h.body, h.actor(), dry_run=h.body.get('dry_run', True) is not False)


@route('POST', r'/api/s/(\d{1,9})/import/schedule', 'admin', limit=MAX_IMPORT_BODY)
def import_schedule(h, sid):
    lessons, errors, fmt = schedule_import.parse_schedule(str(h.body.get('filename', '')), _decode_upload(h))
    result = h.server.store.import_schedule(sid, lessons, h.actor(), dry_run=h.body.get('dry_run', True) is not False)
    result['errors'] = errors + result['errors']
    result['format'] = fmt
    return result


@route('GET', r'/api/import/schedule-template.csv', 'session')
def schedule_template(h):
    h.send_bytes(schedule_import.TEMPLATE_CSV.encode('utf-8'), 'text/csv; charset=utf-8', csp="default-src 'none'")


@route('GET', r'/api/s/(\d{1,9})/export/schedule.csv', 'staff')
def export_schedule(h, sid):
    header, rows = h.server.store.export_schedule(sid)
    h.send_bytes(imports.csv_bytes(header, rows), 'text/csv; charset=utf-8', csp="default-src 'none'",
                 headers={'Content-Disposition': 'attachment; filename="raspisanie.csv"'})


@route('GET', r'/api/s/(\d{1,9})/export/attendance.csv', 'staff')
def export_attendance(h, sid):
    today = local_today()
    header, rows = h.server.store.export_attendance(sid, h.query('from') or today, h.query('to') or today, h.query_int('class_id'))
    data = imports.csv_bytes(header, rows)
    h.send_response(200)
    h.send_header('Content-Type', 'text/csv; charset=utf-8')
    h.send_header('Content-Disposition', f'attachment; filename="attendance_{h.query("from") or today}.csv"')
    h.send_header('Content-Length', str(len(data)))
    h.send_header('Cache-Control', 'no-store')
    h.common_headers()
    h.end_headers()
    h.wfile.write(data)


# ============================================================== staff (teachers / employees at the gate cameras)
@route('GET', r'/api/s/(\d{1,9})/staff', 'admin')
def staff_list(h, sid):
    return {'staff': h.server.store.list_staff(sid)}


@route('POST', r'/api/s/(\d{1,9})/staff', 'admin')
def staff_create(h, sid):
    return h.server.store.create_staff(sid, h.body, h.actor())


@route('PUT', r'/api/s/(\d{1,9})/staff/(\d{1,9})', 'admin')
def staff_update(h, sid, pid):
    return h.server.store.update_staff(sid, pid, h.body, h.actor())


@route('DELETE', r'/api/s/(\d{1,9})/staff/(\d{1,9})', 'admin')
def staff_delete(h, sid, pid):
    return h.server.store.delete_staff(sid, pid, h.actor())


@route('GET', r'/api/s/(\d{1,9})/staff/attendance', 'admin')
def staff_attendance(h, sid):
    return h.server.store.staff_attendance(sid, h.query('date') or local_today())


@route('PUT', r'/api/s/(\d{1,9})/staff/marks', 'admin')
def staff_mark(h, sid):
    return h.server.store.set_staff_mark(sid, h.body, h.actor())


@route('GET', r'/api/s/(\d{1,9})/export/staff.csv', 'admin')
def export_staff(h, sid):
    today = local_today()
    header, rows = h.server.store.export_staff(sid, h.query('from') or today, h.query('to') or today)
    data = imports.csv_bytes(header, rows)
    h.send_response(200)
    h.send_header('Content-Type', 'text/csv; charset=utf-8')
    h.send_header('Content-Disposition', f'attachment; filename="staff_{h.query("from") or today}.csv"')
    h.send_header('Content-Length', str(len(data)))
    h.send_header('Cache-Control', 'no-store')
    h.common_headers()
    h.end_headers()
    h.wfile.write(data)


# ============================================================== telegram (one platform bot)
def _bot_username(h):
    username = h.server.store.get_setting('telegram_bot_username')
    if not (username and h.server.store.get_setting('telegram_enabled')):
        raise InputError('Telegram-бот ещё не подключён (супер-админ → раздел «Telegram»)')
    return username


def _token_loader(h):
    return getattr(h.server, 'telegram_token_loader', lambda: None)()


@route('GET', r'/api/s/(\d{1,9})/summary', 'staff')
def summary_get(h, sid):
    return {'summary': h.server.store.get_summary(sid, h.query('date') or local_today()),
            'ai_available': bool(getattr(h.server, 'deepseek_key_loader', lambda: None)())}


@route('POST', r'/api/s/(\d{1,9})/summary', 'staff')
def summary_generate(h, sid):
    key = f'summary:{sid}'
    if h.server.summary_throttle.blocked(key):
        raise InputError('Не больше 10 сводок в час — попробуйте позже')
    h.server.summary_throttle.fail(key)
    day = h.body.get('date') or local_today()
    api_key = getattr(h.server, 'deepseek_key_loader', lambda: None)()
    return summaries.generate(h.server.store, sid, day, api_key, getattr(h.server, 'deepseek_model', summaries.DEFAULT_MODEL))


@route('GET', r'/api/telegram', 'super')
def telegram_status(h):
    bot = getattr(h.server, 'bot', None)
    return {'enabled': bool(h.server.store.get_setting('telegram_enabled')),
            'username': h.server.store.get_setting('telegram_bot_username'),
            'status': bot.status if bot else 'disabled', 'last_error': bot.last_error if bot else '',
            'token_present': bool(_token_loader(h)),
            'profile_at': h.server.store.get_setting('telegram_profile_at') or None}


@route('POST', r'/api/telegram', 'super')
def telegram_control(h):
    action = h.body.get('action')
    store = h.server.store
    if action == 'disable':
        store.set_setting('telegram_enabled', '', h.actor())
        return {'enabled': False}
    if action not in ('check', 'enable'):
        raise InputError('action: check, enable или disable')
    token = _token_loader(h)
    if not token:
        raise InputError('Нет токена: укажите ATTENDANCE_TELEGRAM_TOKEN в .env на сервере (или data/telegram_token.txt)')
    try:
        me = telegram_bot.TelegramAPI(token).call('getMe')
    except ConnectionError:
        raise InputError('Нет связи с api.telegram.org') from None
    if not me.get('ok'):
        raise InputError('Telegram отклонил токен: ' + str(me.get('description', ''))[:120])
    username = me['result']['username']
    if action == 'enable':
        store.set_setting('telegram_bot_username', username, h.actor())
        store.set_setting('telegram_enabled', '1', h.actor())
        bot = getattr(h.server, 'bot', None)
        if bot:
            bot.api = None  # re-initialise with the confirmed bot
    return {'username': username, 'name': me['result'].get('first_name'), 'enabled': action == 'enable'}


@route('POST', r'/api/telegram/setup', 'super', limit=MAX_UPLOAD_BODY)
def telegram_setup(h):
    """One-click bot profile: name, descriptions, command menu (RU + UZ) and avatar."""
    token = _token_loader(h)
    if not token:
        raise InputError('Нет токена: укажите ATTENDANCE_TELEGRAM_TOKEN в .env на сервере (или data/telegram_token.txt)')
    photo = None
    data = h.body.get('photo_base64')
    if data:
        try:
            photo = base64.b64decode(data.split(',', 1)[-1] if data.startswith('data:') else data, validate=True)
        except (binascii.Error, ValueError):
            raise InputError('Аватар: некорректные данные') from None
        if not photo.startswith(telegram_bot.JPEG_MAGIC) or len(photo) > 4 * 1024 * 1024:
            raise InputError('Аватар должен быть JPG не больше 4 МБ')
    api = telegram_bot.TelegramAPI(token)
    try:
        me = api.call('getMe')
    except ConnectionError:
        raise InputError('Нет связи с api.telegram.org') from None
    if not me.get('ok'):
        raise InputError('Telegram отклонил токен: ' + str(me.get('description', ''))[:120])
    steps = telegram_bot.setup_profile(api, photo)
    h.server.store.set_setting('telegram_profile_at', iso(now_utc()), h.actor())
    h.server.store.set_setting('telegram_profile_version', str(telegram_bot.PROFILE_VERSION))  # no auto re-apply over it
    return {'username': me['result']['username'], 'steps': steps, 'ok': all(s['ok'] for s in steps)}


@route('POST', r'/api/telegram/staff-link', 'session', always=True)
def telegram_staff_link(h):
    username = _bot_username(h)
    code = h.server.store.tg_staff_code(h.user, h.body.get('school_id'))
    return {'url': f'https://t.me/{username}?start={code}'}


# ============================================================== platform updates (superadmin)
@route('GET', r'/api/updates', 'super')
def updates_status(h):
    return {'status': updates.status(h.server.store), 'installed': _running_version(h.server)}


def _running_version(server):
    """installed() reads the commit on disk; after `git pull` without a restart that is not the code that runs."""
    info = updates.installed()
    on_disk = code_version()
    restart = bool(server.started_code and on_disk and on_disk != server.started_code)
    if info and restart and updates.SHA_RE.fullmatch(server.started_code or ''):
        info = {**info, 'sha': server.started_code, 'on_disk': on_disk}
    if info is None:
        return {'restart_needed': True} if restart else None
    return {**info, 'restart_needed': restart}


@route('POST', r'/api/updates/check', 'super')
def updates_check(h):
    if _throttled(h, h.server.summary_throttle):
        return None
    h.server.summary_throttle.fail(h.client_ip())
    try:
        return {'status': updates.check(h.server.store), 'installed': updates.installed()}
    except RuntimeError as exc:
        raise InputError(str(exc)) from None


@route('POST', r'/api/s/(\d{1,9})/telegram/group-link', 'admin')
def telegram_group_link(h, sid):
    username = _bot_username(h)
    code = h.server.store.tg_group_code(sid, h.actor())
    return {'code': code, 'username': username, 'url': f'https://t.me/{username}?startgroup={code}'}


@route('POST', r'/api/s/(\d{1,9})/students/(\d{1,9})/parent-link', 'staff')
def telegram_parent_link(h, sid, stid):
    username = _bot_username(h)
    item = h.server.store.tg_parent_codes(sid, [stid], h.actor())[0]
    return {'url': f"https://t.me/{username}?start={item['tg_code']}", 'full_name': item['full_name']}


@route('POST', r'/api/s/(\d{1,9})/students/(\d{1,9})/parent-unsubscribe', 'admin')
def telegram_parent_unsubscribe(h, sid, stid):
    return h.server.store.tg_unsubscribe_student(sid, stid, h.actor())


@route('GET', r'/api/s/(\d{1,9})/classes/(\d{1,9})/parent-links.csv', 'staff')
def telegram_class_links(h, sid, cid):
    username = _bot_username(h)
    ids = [s['id'] for s in h.server.store.list_students(sid, cid)]
    items = h.server.store.tg_parent_codes(sid, ids, h.actor())
    data = imports.csv_bytes(['Код', 'Ученик', 'Ссылка для родителей (личная, не пересылать в общий чат)'],
                             [[i['code'], i['full_name'], f"https://t.me/{username}?start={i['tg_code']}"] for i in items])
    h.send_response(200)
    h.send_header('Content-Type', 'text/csv; charset=utf-8')
    h.send_header('Content-Disposition', f'attachment; filename="telegram_links_class_{cid}.csv"')
    h.send_header('Content-Length', str(len(data)))
    h.send_header('Cache-Control', 'no-store')
    h.common_headers()
    h.end_headers()
    h.wfile.write(data)


@route('GET', r'/api/s/(\d{1,9})/telegram/subscribers', 'staff')
def telegram_subscribers(h, sid):
    data = h.server.store.tg_subscribers(sid)
    data['parents'] = {str(k): v for k, v in data['parents'].items()}
    data['bot_enabled'] = bool(h.server.store.get_setting('telegram_enabled'))
    return data


# ============================================================== superadmin: clients, payments, server, support
@route('GET', r'/api/clients', 'super')
def clients_dashboard(h):
    return billing.dashboard(h.server.store)


@route('POST', r'/api/clients', 'super')
def client_create(h):
    return billing.create_client(h.server.store, h.body, h.actor())


@route('PUT', r'/api/clients/(\d{1,9})', 'super')
def client_update(h, sid):
    return billing.update_client(h.server.store, sid, h.body, h.actor())


@route('POST', r'/api/clients/(\d{1,9})/payments', 'super')
def client_payment(h, sid):
    return billing.add_payment(h.server.store, sid, h.body, h.actor())


@route('GET', r'/api/payments', 'super')
def payments(h):
    return {'payments': billing.list_payments(h.server.store, h.query_int('client_id'))}


@route('DELETE', r'/api/payments/(\d{1,9})', 'super')
def payment_delete(h, pid):
    return billing.delete_payment(h.server.store, pid, h.actor())


@route('GET', r'/api/platform/health', 'super')
def platform_health(h):
    return billing.health(h.server.store, getattr(h.server, 'bot', None), _running_version(h.server))


@route('POST', r'/api/support/(\d{1,9})', 'super')
def support_open(h, sid):
    return h.server.store.set_support(h.cookie_token(), sid, h.actor())


@route('DELETE', r'/api/support', 'super')
def support_close(h):
    return h.server.store.set_support(h.cookie_token(), None, h.actor())


# ============================================================== client: live view, messages to people, staff import
@route('POST', r'/api/s/(\d{1,9})/live', 'admin')
def live_request(h, sid):
    seen = h.server.live_audit
    key = (h.user['id'], sid)
    if time.monotonic() - seen.get(key, -1e9) > 1800:  # audit a viewing session, not every keep-alive
        seen[key] = time.monotonic()
        with h.server.store.connect() as db:
            h.server.store._audit(db, h.actor(), sid, 'camera.live', f"камеры: {h.body.get('camera_ids')}"[:200])
    return h.server.store.live_request(sid, h.body.get('camera_ids'), h.body.get('size'))


@route('GET', r'/api/s/(\d{1,9})/cameras/(\d{1,9})/live\.jpg', 'admin')
def live_image(h, sid, cam):
    frame = h.server.store.live_frame(sid, cam)
    if frame is None:
        raise NotFound('Кадра пока нет')
    h.send_bytes(frame['image'], 'image/jpeg', csp="default-src 'none'", cache='private, no-store')


@route('POST', r'/api/s/(\d{1,9})/messages', 'admin')
def people_message(h, sid):
    """Telegram message from the administration to chosen people (e.g. latecomers): employees get it themselves,
    for pupils it goes to their parents."""
    text = str(h.body.get('text') or '').strip()
    if not 1 <= len(text) <= 1000:
        raise InputError('Текст сообщения: от 1 до 1000 символов')
    ids = h.body.get('person_ids')
    if not isinstance(ids, list) or not 1 <= len(ids) <= 300:
        raise InputError('Выберите получателей (не больше 300)')
    if h.server.message_throttle.blocked(f'msg:{sid}'):
        raise InputError('Не больше 30 рассылок в час — попробуйте позже')
    bot = getattr(h.server, 'bot', None)
    if bot is None or bot.status != 'running':
        raise InputError('Telegram-бот платформы сейчас не работает — сообщение не отправлено')
    store = h.server.store
    school = store.get_school(sid)
    people = store.people_by_ids(sid, ids)
    chats = store.tg_person_chats(sid, [p['id'] for p in people])
    messages, reached, missing = [], 0, []
    for p in people:
        targets = list(dict.fromkeys(chats.get(p['id'], [])))
        if not targets:
            missing.append(p['full_name'])
            continue
        reached += 1
        for chat, lang in targets:
            key = 'message' if p['is_staff'] else 'message_parent'
            messages.append((chat, telegram_bot.t(lang, key, school=school['name'], name=p['full_name'], text=text)))
    if messages:
        h.server.message_throttle.fail(f'msg:{sid}')
        bot.enqueue(messages)
    with store.connect() as db:
        store._audit(db, h.actor(), sid, 'telegram.message', f'{reached} получателей: {text[:80]}')
    return {'reached': reached, 'chats': len(messages), 'without_telegram': missing}


@route('POST', r'/api/s/(\d{1,9})/staff/(\d{1,9})/telegram-link', 'admin')
def staff_self_link(h, sid, pid):
    username = _bot_username(h)
    return {'url': f'https://t.me/{username}?start={h.server.store.tg_self_code(sid, pid, h.actor())}'}


@route('POST', r'/api/s/(\d{1,9})/import/staff', 'admin', limit=staff_import.MAX_BODY)
def import_staff(h, sid):
    rows, errors = staff_import.parse(str(h.body.get('filename', '')), _decode_upload(h))
    result = staff_import.apply(h.server.store, sid, rows, h.actor(), dry_run=h.body.get('dry_run', True) is not False,
                                consent=h.body.get('consent_confirmed') is True)
    result['errors'] = errors + result['errors']
    return result


@route('GET', r'/api/import/staff-template.csv', 'session')
def staff_template(h):
    h.send_bytes(staff_import.TEMPLATE_CSV.encode('utf-8'), 'text/csv; charset=utf-8', csp="default-src 'none'")


# ============================================================== devices / AI worker (school token)
@route('GET', r'/api/health', 'public')
def health(h):
    return {'status': 'ok'}


@route('POST', r'/api/ingest', 'token')
def ingest(h):
    return h.server.store.ingest(h.token_sid, h.body)


@route('POST', r'/api/worker/heartbeat', 'token')
def heartbeat(h):
    return h.server.store.heartbeat(h.token_sid, h.body)


@route('GET', r'/api/worker/roster', 'token')
def worker_roster(h):
    return h.server.store.worker_roster(h.token_sid)


@route('GET', r'/api/worker/schedule', 'token')
def worker_schedule(h):
    return h.server.store.worker_schedule(h.token_sid)


@route('GET', r'/api/worker/cameras', 'token')
def worker_cameras(h):
    return h.server.store.worker_cameras(h.token_sid)


@route('GET', r'/api/worker/requests', 'token')
def worker_requests(h):
    store = h.server.store
    store.worker_polled(h.token_sid, (h.query('caps') or '').split(','))
    return {'snapshot': store.pending_snapshot_requests(h.token_sid),
            'live': store.live_requests(h.token_sid),
            'nvr_scan': store.pending_nvr_scans(h.token_sid)}


@route('POST', r'/api/worker/nvr-scan', 'token', limit=512 * 1024)
def worker_nvr_scan(h):
    return h.server.store.store_nvr_scan(h.token_sid, h.body)


@route('POST', r'/api/worker/live', 'token', limit=1024 * 1024, raw=True)
def worker_live(h):
    """One live-view JPEG from the worker; the answer tells it whether anyone is still watching."""
    if h.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'image/jpeg':
        raise InputError('Ожидается image/jpeg')
    return h.server.store.store_live_frame(h.token_sid, h.headers.get('X-Camera-Key', ''), h.body)


@route('POST', r'/api/worker/snapshot', 'token', limit=4 * 1024 * 1024)
def worker_snapshot(h):
    image = _decode_upload(h) if h.body.get('data_base64') else None
    return h.server.store.store_snapshot(h.token_sid, h.body, image)


@route('GET', r'/api/worker/photos/(\d{1,9})', 'token')
def worker_photo(h, pid):
    path, mime = h.server.store.photo_file(h.token_sid, pid)
    h.send_bytes(path.read_bytes(), mime, csp="default-src 'none'", cache='no-store')


@route('POST', r'/api/worker/auto-photo', 'token', limit=2 * 1024 * 1024)
def worker_auto_photo(h):
    return h.server.store.add_auto_photo(h.token_sid, h.body.get('code'), _decode_upload(h))


@route('POST', r'/api/worker/photos/(\d{1,9})/quality', 'token')
def worker_photo_quality(h, pid):
    return h.server.store.set_photo_quality(h.token_sid, pid, h.body.get('face_status'))


# ============================================================== entry point
def main(argv=None):
    parser = argparse.ArgumentParser(description='Camera Attendance AI platform server')
    env = os.environ.get
    parser.add_argument('--host', default=env('ATTENDANCE_HOST', '127.0.0.1'))
    parser.add_argument('--port', type=int, default=int(env('ATTENDANCE_PORT', '8080')))
    parser.add_argument('--db', default=env('ATTENDANCE_DB', str(ROOT / 'data' / 'platform.sqlite3')))
    parser.add_argument('--allow-remote', action='store_true', default=envfile.flag('ATTENDANCE_ALLOW_REMOTE'),
                        help='Bind to a non-loopback address (only behind HTTPS proxy)')
    parser.add_argument('--secure-cookies', action='store_true', default=envfile.flag('ATTENDANCE_SECURE_COOKIES'),
                        help='Mark cookies Secure and send HSTS (HTTPS proxy)')
    parser.add_argument('--trust-proxy', action='store_true', default=envfile.flag('ATTENDANCE_TRUST_PROXY'),
                        help='Use X-Forwarded-For from a trusted reverse proxy')
    parser.add_argument('--no-update-check', action='store_true', default=envfile.flag('ATTENDANCE_NO_UPDATE_CHECK'),
                        help='Do not check GitHub for platform updates')
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    if args.host not in ('127.0.0.1', 'localhost', '::1') and not args.allow_remote:
        parser.error('Non-loopback binding requires --allow-remote and an HTTPS reverse proxy')
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    db = Path(args.db)
    db.parent.mkdir(parents=True, exist_ok=True)
    store = Store(db)
    if store.count_superadmins() == 0:
        print('Нет ни одного супер-администратора. Создайте его:\n'
              '  python manage.py create-superadmin --username superadmin', file=sys.stderr)
        sys.exit(2)
    try:
        server = ApiServer((args.host, args.port), store, args.secure_cookies, args.trust_proxy)
    except OSError as exc:
        print(f'Не удалось открыть порт {args.port}: {exc}. Укажите другой: --port 8080', file=sys.stderr)
        sys.exit(1)
    token_file = db.parent / 'telegram_token.txt'

    def load_token():
        if os.environ.get('ATTENDANCE_TELEGRAM_TOKEN'):
            return os.environ['ATTENDANCE_TELEGRAM_TOKEN'].strip()
        try:
            return token_file.read_text(encoding='utf-8-sig').strip() or None
        except OSError:
            return None

    key_file = db.parent / 'deepseek_key.txt'

    def load_deepseek_key():
        if os.environ.get('ATTENDANCE_DEEPSEEK_KEY'):
            return os.environ['ATTENDANCE_DEEPSEEK_KEY'].strip()
        try:
            return key_file.read_text(encoding='utf-8-sig').strip() or None
        except OSError:
            return None

    server.deepseek_key_loader = load_deepseek_key
    server.deepseek_model = os.environ.get('ATTENDANCE_DEEPSEEK_MODEL', summaries.DEFAULT_MODEL)
    server.telegram_token_loader = load_token
    server.bot = telegram_bot.Bot(store, load_token, summary_fn=lambda sid, day: summaries.generate(
        store, sid, day, load_deepseek_key(), server.deepseek_model), update_fn=lambda: updates.notifications(store))
    server.bot.start()  # stays idle until a superadmin enables it in the panel
    if not args.no_update_check:
        updates.UpdateChecker(store).start()  # GitHub check every 6 h; admins are told via the panel and Telegram
    print(f'Camera Attendance AI → http://{args.host}:{args.port}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
