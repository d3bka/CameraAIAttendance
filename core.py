"""Multi-school attendance platform: storage and business rules (stdlib only).

Every school-scoped method takes ``sid`` (school id) explicitly and filters by it,
so one school can never read or modify another school's records.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import shutil
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import schedule_import


def _load_tz():
    name = os.environ.get('ATTENDANCE_TZ', 'Asia/Tashkent')
    try:
        return name, ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        # Windows has no system tz database unless the `tzdata` package is installed.
        # Uzbekistan is UTC+5 all year (no DST), so a fixed offset is exact.
        if name == 'Asia/Tashkent':
            return name, timezone(timedelta(hours=5), 'Asia/Tashkent')
        raise


TZ_NAME, TZ = _load_tz()

ROLES = ('superadmin', 'school_admin', 'teacher')
CAMERA_KINDS = ('entry', 'exit', 'classroom', 'observe')
MARK_STATUSES = ('present', 'late', 'absent', 'excused')
EVENT_TYPES = ('motion', 'device_event', 'access_granted', 'access_denied', 'face_match')
METHODS = ('none', 'card', 'device_face', 'ai_face')
PHOTO_STATUSES = ('unchecked', 'ok', 'no_face', 'multiple_faces', 'too_small', 'unreadable', 'demo')
MAX_PHOTOS_PER_STUDENT = 5
MAX_AUTO_PHOTOS = 3  # camera-learned references per student (rotating)
MAX_PHOTO_BYTES = 3 * 1024 * 1024
SESSION_TTL = timedelta(hours=12)
LOCK_AFTER_FAILURES = 5
LOCK_DURATION = timedelta(minutes=15)
CAMERA_ONLINE_SECONDS = 180
PRE_LESSON_MINUTES = 10
MIN_CAMERA_COVERAGE = 0.6
AGGREGATE_PENDING_HITS = 2
SECOND_MODEL_ACCEPT = 0.40  # second-opinion model (ArcFace) agrees -> accept
SECOND_MODEL_REJECT = 0.20  # second-opinion model disagrees -> drop the match
LIVENESS_SUSPECT = 0.5      # anti-spoofing: below this the sighting goes to a human (possible photo/screen)
ENTRY_WINDOW_BEFORE = timedelta(minutes=90)
ENTRY_WINDOW_AFTER = timedelta(minutes=30)
STAFF_CLASS_NAME = 'Сотрудники'  # hidden service group: staff live next to students so the AI pipeline is shared
STAFF_STATUSES = ('present', 'late', 'absent', 'excused')
WORKDAYS_RE = re.compile(r'^[1-7](,[1-7]){0,6}$')
PBKDF2_ITERATIONS = int(os.environ.get('ATTENDANCE_PBKDF2_ITERATIONS', '600000'))

CODE_RE = re.compile(r'^[a-zA-Z0-9_.-]{1,50}$')
USERNAME_RE = re.compile(r'^[a-zA-Z0-9_.@-]{3,40}$')
HHMM_RE = re.compile(r'^([01]\d|2[0-3]):[0-5]\d$')
LOGIN_FAILED = 'Неверный логин или пароль (после 5 ошибок вход блокируется на 15 минут)'
INVITE_TTL = timedelta(hours=72)
PHONE_RE = re.compile(r'^\+?[0-9 ()\-]{7,20}$')
EMAIL_RE = re.compile(r'^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,20}$')
TG_PARENT_TTL = timedelta(days=30)
TG_NOTIFY_WINDOW = timedelta(hours=3)
TG_SELF_TTL = timedelta(days=30)
TRIAL_DAYS = 14             # a new client works for free this long
GRACE_DAYS = 5              # after the paid period: full service with a red banner, then read-only
SUPPORT_TTL = timedelta(hours=2)
CLIENT_KINDS = ('school', 'company')
NOTIFY_MODES = ('all', 'late', 'off')  # parent messages: every arrival / only late+absent / none
LIVE_TTL = timedelta(seconds=25)       # a live view lasts this long after the viewer's last keep-alive
LIVE_FRAME_TTL = timedelta(seconds=10)
MAX_LIVE_FRAME = 1024 * 1024
PASSWORD_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789'


class InputError(ValueError):
    status = 400


class NotFound(InputError):
    status = 404


class Forbidden(InputError):
    status = 403


class AuthError(InputError):
    status = 401


# ----------------------------------------------------------------------------- helpers

def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec='seconds')


def from_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


def minute_key(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M')


def local_today() -> str:
    return datetime.now(TZ).date().isoformat()


def parse_time(value) -> datetime:
    if value is None:
        return now_utc()
    if not isinstance(value, str):
        raise InputError('observed_at must be an ISO 8601 string')
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError as exc:
        raise InputError('observed_at must be an ISO 8601 datetime') from exc
    if dt.tzinfo is None:
        raise InputError('observed_at must contain a timezone offset')
    dt = dt.astimezone(timezone.utc)
    if not (now_utc() - timedelta(days=30) <= dt <= now_utc() + timedelta(minutes=5)):
        raise InputError('observed_at outside permitted 30-day window')
    return dt


def parse_day(value) -> date:
    try:
        d = date.fromisoformat(value)
        if d.isoformat() != value:
            raise ValueError
        return d
    except (TypeError, ValueError):
        raise InputError('date must use YYYY-MM-DD') from None


def require_code(value, field: str) -> str:
    if not isinstance(value, str) or not CODE_RE.fullmatch(value):
        raise InputError(f'{field}: 1-50 символов (латиница, цифры, _ - .)')
    return value


def require_text(value, field: str, limit: int = 120, allow_empty: bool = False) -> str:
    if value is None and allow_empty:
        return ''
    if not isinstance(value, str):
        raise InputError(f'{field}: ожидается строка')
    value = value.strip()
    if not (0 if allow_empty else 1) <= len(value) <= limit:
        raise InputError(f'{field}: длина 1-{limit} символов')
    if any(ord(ch) < 32 for ch in value):
        raise InputError(f'{field}: недопустимые символы')
    return value


def require_int(value, field: str, low: int, high: int) -> int:
    if isinstance(value, bool):
        raise InputError(f'{field}: ожидается число')
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise InputError(f'{field}: ожидается число') from None
    if not low <= number <= high:
        raise InputError(f'{field}: допустимо {low}-{high}')
    return number


def require_float(value, field: str, low: float, high: float) -> float:
    if isinstance(value, bool):
        raise InputError(f'{field}: ожидается число')
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise InputError(f'{field}: ожидается число') from None
    if not (low <= number <= high):
        raise InputError(f'{field}: допустимо {low}-{high}')
    return number


def normalize_phone(value, field: str = 'Телефон') -> str:
    """'' or '+<digits>'. Uzbek numbers may be typed without the country code (90 123 45 67)."""
    if value in (None, ''):
        return ''
    if not isinstance(value, str) or not PHONE_RE.fullmatch(value.strip()):
        raise InputError(f'{field}: номер вида +998 90 123 45 67')
    digits = re.sub(r'\D', '', value)
    if len(digits) == 9:
        digits = '998' + digits
    if not 9 <= len(digits) <= 15:
        raise InputError(f'{field}: номер вида +998 90 123 45 67')
    return '+' + digits


def phone_key(value) -> str:
    """Last 9 digits: the same person whether the number was saved with or without +998."""
    digits = re.sub(r'\D', '', str(value or ''))
    return digits[-9:] if len(digits) >= 9 else ''


def subscription(school, today=None) -> dict:
    """Billing state of a client.

    trial/active  - paid period (days_left >= 0); 'expiring' when 7 days or fewer are left
    grace         - up to GRACE_DAYS after the end: everything works, the cabinet shows a red banner
    blocked       - later: read-only cabinet, no Telegram messages; cameras keep recording attendance
    suspended     - switched off by the superadmin
    unlimited     - no end date (internal / demo)"""
    today = today or datetime.now(TZ).date()
    paid_until = school.get('paid_until')
    out = {'plan': school.get('plan') or 'trial', 'paid_until': paid_until, 'days_left': None, 'expiring': False,
           'grace_until': None, 'read_only': False}
    if school.get('suspended'):
        state = 'suspended'
    elif not paid_until:
        state = 'unlimited'
    else:
        end = date.fromisoformat(paid_until)
        left = (end - today).days
        out['days_left'] = left
        out['grace_until'] = (end + timedelta(days=GRACE_DAYS)).isoformat()
        if left >= 0:
            state = 'trial' if out['plan'] == 'trial' else 'active'
            out['expiring'] = left <= 7
        elif left >= -GRACE_DAYS:
            state = 'grace'
        else:
            state = 'blocked'
    out['state'] = state
    out['read_only'] = state in ('blocked', 'suspended')
    return out


def require_hhmm(value, field: str) -> str:
    if not isinstance(value, str) or not HHMM_RE.fullmatch(value):
        raise InputError(f'{field}: формат ЧЧ:ММ')
    return value


def require_password(value) -> str:
    if not isinstance(value, str) or not 10 <= len(value) <= 128:
        raise InputError('Пароль должен быть длиной 10-128 символов')
    return value


def generate_password(length: int = 14) -> str:
    return ''.join(secrets.choice(PASSWORD_ALPHABET) for _ in range(length))


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode('ascii')


def hash_password(password: str, iterations: int | None = None) -> str:
    iterations = iterations or PBKDF2_ITERATIONS
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, iterations)
    return f'pbkdf2_sha256${iterations}${_b64(salt)}${_b64(digest)}'


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt, digest = stored.split('$')
        if algo != 'pbkdf2_sha256':
            return False
        candidate = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'),
                                        base64.b64decode(salt), int(iterations))
        return hmac.compare_digest(candidate, base64.b64decode(digest))
    except (ValueError, TypeError):
        return False


def sha256_hex(data) -> str:
    if isinstance(data, str):
        data = data.encode('utf-8')
    return hashlib.sha256(data).hexdigest()


def redact_url(url: str) -> str:
    """rtsp://user:secret@host/... -> rtsp://user:***@host/... (for anything shown in the panel or logs)."""
    return re.sub(r'((?:rtsps?|hik)://[^:/@\s]+:)[^/\s]*@', r'\1***@', url or '')  # up to the LAST '@' (unescaped '@' in passwords)


def sniff_image(data: bytes) -> str | None:
    if data[:3] == b'\xff\xd8\xff':
        return 'image/jpeg'
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return 'image/png'
    return None


TG_CODES_DDL = '''CREATE TABLE IF NOT EXISTS tg_codes (
    code_hash TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('parent','staff','group','self','platform')),
    school_id INTEGER REFERENCES schools(id) ON DELETE CASCADE,
    student_id INTEGER REFERENCES students(id) ON DELETE CASCADE,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    uses_left INTEGER NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL
)'''

SCHEMA = '''
CREATE TABLE IF NOT EXISTS schools (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, city TEXT NOT NULL DEFAULT '',
    late_grace_min INTEGER NOT NULL DEFAULT 10,
    auto_absent INTEGER NOT NULL DEFAULT 1,
    auto_learn INTEGER NOT NULL DEFAULT 1,
    ai_summaries INTEGER NOT NULL DEFAULT 1,
    summary_time TEXT NOT NULL DEFAULT '15:00',
    face_auto_threshold REAL NOT NULL DEFAULT 0.45,
    face_review_threshold REAL NOT NULL DEFAULT 0.363,
    staff_start TEXT NOT NULL DEFAULT '08:00',
    staff_end TEXT NOT NULL DEFAULT '17:00',
    staff_grace_min INTEGER NOT NULL DEFAULT 10,
    staff_workdays TEXT NOT NULL DEFAULT '1,2,3,4,5,6',
    client_kind TEXT NOT NULL DEFAULT 'school',
    plan TEXT NOT NULL DEFAULT 'trial',
    paid_until TEXT,
    suspended INTEGER NOT NULL DEFAULT 0,
    contact_name TEXT NOT NULL DEFAULT '',
    contact_phone TEXT NOT NULL DEFAULT '',
    notify_mode TEXT NOT NULL DEFAULT 'late',
    staff_digest INTEGER NOT NULL DEFAULT 1,
    bells TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    amount INTEGER NOT NULL, months INTEGER NOT NULL, plan TEXT NOT NULL DEFAULT '', paid_at TEXT NOT NULL,
    period_from TEXT NOT NULL, period_to TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL, full_name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('superadmin','school_admin','teacher')),
    school_id INTEGER REFERENCES schools(id) ON DELETE CASCADE,
    active INTEGER NOT NULL DEFAULT 1, failed_logins INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT, last_login_at TEXT, created_at TEXT NOT NULL,
    CHECK ((role = 'superadmin') = (school_id IS NULL))
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf TEXT NOT NULL, ip TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
    support_school_id INTEGER, support_until TEXT
);
CREATE TABLE IF NOT EXISTS classes (
    id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    name TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'class' CHECK (kind IN ('class','staff')),
    created_at TEXT NOT NULL, UNIQUE (school_id, name)
);
CREATE TABLE IF NOT EXISTS students (
    id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    class_id INTEGER NOT NULL REFERENCES classes(id), code TEXT NOT NULL,
    full_name TEXT NOT NULL, position TEXT NOT NULL DEFAULT '', phone TEXT NOT NULL DEFAULT '',
    consent_at TEXT NOT NULL, created_at TEXT NOT NULL,
    UNIQUE (school_id, code)
);
CREATE TABLE IF NOT EXISTS staff_marks (
    id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    day TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('present','late','absent','excused')),
    note TEXT NOT NULL DEFAULT '', set_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    set_at TEXT NOT NULL, UNIQUE (student_id, day)
);
CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    file_name TEXT NOT NULL UNIQUE, sha256 TEXT NOT NULL, mime TEXT NOT NULL, size INTEGER NOT NULL,
    face_status TEXT NOT NULL DEFAULT 'unchecked', source TEXT NOT NULL DEFAULT 'manual', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS nvrs (
    id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    name TEXT NOT NULL, host TEXT NOT NULL, http_port INTEGER NOT NULL DEFAULT 80, rtsp_port INTEGER NOT NULL DEFAULT 554,
    username TEXT NOT NULL, password TEXT NOT NULL, created_at TEXT NOT NULL,
    decoder TEXT NOT NULL DEFAULT 'rtsp', sdk_port INTEGER NOT NULL DEFAULT 8000
);
CREATE TABLE IF NOT EXISTS cameras (
    id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    camera_key TEXT NOT NULL UNIQUE, name TEXT NOT NULL, room TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('entry','exit','classroom','observe')),
    last_seen_at TEXT, last_ok INTEGER, last_stats TEXT, created_at TEXT NOT NULL,
    source_type TEXT NOT NULL DEFAULT '', rtsp_url TEXT NOT NULL DEFAULT '',
    nvr_id INTEGER REFERENCES nvrs(id) ON DELETE SET NULL, nvr_channel INTEGER,
    stream TEXT NOT NULL DEFAULT 'main', enabled INTEGER NOT NULL DEFAULT 1, last_error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS camera_uptime (
    camera_id INTEGER NOT NULL REFERENCES cameras(id) ON DELETE CASCADE,
    minute TEXT NOT NULL, PRIMARY KEY (camera_id, minute)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS lessons (
    id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    class_id INTEGER NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
    weekday INTEGER NOT NULL CHECK (weekday BETWEEN 1 AND 7),
    start_time TEXT NOT NULL, end_time TEXT NOT NULL, subject TEXT NOT NULL,
    teacher TEXT NOT NULL DEFAULT '',
    camera_id INTEGER REFERENCES cameras(id) ON DELETE SET NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    event_uid TEXT NOT NULL,
    camera_id INTEGER NOT NULL REFERENCES cameras(id) ON DELETE CASCADE,
    student_id INTEGER REFERENCES students(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL, verification_method TEXT NOT NULL, confidence REAL,
    second_score REAL,
    liveness REAL,
    review_status TEXT NOT NULL DEFAULT 'none', verified INTEGER NOT NULL DEFAULT 0,
    reviewed_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    occurred_at TEXT NOT NULL, local_day TEXT NOT NULL, created_at TEXT NOT NULL,
    UNIQUE (school_id, event_uid)
);
CREATE TABLE IF NOT EXISTS marks (
    id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    lesson_id INTEGER NOT NULL REFERENCES lessons(id) ON DELETE CASCADE,
    day TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('present','late','absent','excused')),
    note TEXT NOT NULL DEFAULT '', set_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    set_at TEXT NOT NULL, UNIQUE (student_id, lesson_id, day)
);
CREATE TABLE IF NOT EXISTS api_tokens (
    id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, prefix TEXT NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, last_used_at TEXT
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, user_id INTEGER, username TEXT NOT NULL DEFAULT '',
    school_id INTEGER, action TEXT NOT NULL, detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS invites (
    id INTEGER PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, kind TEXT NOT NULL CHECK (kind IN ('user','reset')),
    role TEXT, school_id INTEGER REFERENCES schools(id) ON DELETE CASCADE,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE, full_name TEXT NOT NULL DEFAULT '',
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL, created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL, used_at TEXT
);
CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY, school_name TEXT NOT NULL, city TEXT NOT NULL DEFAULT '', contact_name TEXT NOT NULL,
    phone TEXT NOT NULL DEFAULT '', email TEXT NOT NULL DEFAULT '', students_estimate INTEGER, message TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new','approved','rejected')), school_id INTEGER,
    ip TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, decided_at TEXT
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS summaries (
    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE, day TEXT NOT NULL,
    text TEXT NOT NULL, source TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY (school_id, day)
);
''' + TG_CODES_DDL + ''';
CREATE TABLE IF NOT EXISTS tg_links (
    id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, chat_type TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('parent','staff','group')),
    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    student_id INTEGER REFERENCES students(id) ON DELETE CASCADE,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    lang TEXT NOT NULL DEFAULT 'ru', active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
    UNIQUE (chat_id, kind, school_id, student_id, user_id)
);
CREATE TABLE IF NOT EXISTS tg_sent (key TEXT PRIMARY KEY, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tg_people (
    id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL,
    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    via TEXT NOT NULL DEFAULT 'link', lang TEXT NOT NULL DEFAULT 'ru', active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL, UNIQUE (chat_id, student_id)
);
CREATE TABLE IF NOT EXISTS tg_platform (
    id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL UNIQUE,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    lang TEXT NOT NULL DEFAULT 'ru', active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tg_people_person ON tg_people(student_id, active);
CREATE INDEX IF NOT EXISTS idx_payments_school ON payments(school_id, paid_at);
CREATE INDEX IF NOT EXISTS idx_tg_links_school ON tg_links(school_id, kind, active);
CREATE INDEX IF NOT EXISTS idx_events_school_day ON events(school_id, local_day, occurred_at);
CREATE INDEX IF NOT EXISTS idx_events_student_day ON events(student_id, local_day);
CREATE INDEX IF NOT EXISTS idx_events_review ON events(school_id, review_status);
CREATE INDEX IF NOT EXISTS idx_students_class ON students(school_id, class_id);
CREATE INDEX IF NOT EXISTS idx_lessons_class ON lessons(school_id, class_id, weekday);
CREATE INDEX IF NOT EXISTS idx_photos_student ON photos(student_id);
CREATE INDEX IF NOT EXISTS idx_audit_school ON audit(school_id, id);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
'''


def _actor(actor):
    return (actor or {}).get('id'), (actor or {}).get('username', 'system')


class Store:
    def __init__(self, path, photo_dir=None):
        self.path = str(path)
        self.photo_dir = Path(photo_dir) if photo_dir else Path(path).resolve().parent / 'photos'
        self._dummy_hash = hash_password(secrets.token_urlsafe(16))
        self._pool: queue.LifoQueue = queue.LifoQueue(maxsize=8)
        # camera check snapshots live only in memory, for minutes (frames from cameras are never written to disk)
        self._snap_lock = threading.Lock()
        self._snap_requests: dict = {}
        self._snapshots: dict = {}
        self._live: dict = {}         # (sid, camera_key) -> {'until', 'size'}: someone is watching right now
        self._live_frames: dict = {}  # (sid, camera_key) -> {'at', 'image'}: latest JPEG only, never on disk
        self._nvr_jobs: dict = {}     # (sid, nvr_id) -> {'requested', 'result', 'at'}: «Каналы» scans done by the school worker
        self._worker_polls: dict = {} # sid -> {'at', 'caps'}: when the school's AI worker last asked for work
        self.setup()

    def _open(self):
        conn = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('PRAGMA busy_timeout=15000')
        conn.execute('PRAGMA synchronous=NORMAL')
        return conn

    @contextmanager
    def connect(self):
        """Transaction on a pooled connection (each connection is used by one thread at a time)."""
        try:
            conn = self._pool.get_nowait()
        except queue.Empty:
            conn = self._open()
        healthy = False
        try:
            with conn:
                yield conn
            healthy = True
        finally:
            if healthy and not conn.in_transaction:
                try:
                    self._pool.put_nowait(conn)
                    conn = None
                except queue.Full:
                    pass
            if conn is not None:
                conn.close()

    def close(self):
        while True:
            try:
                self._pool.get_nowait().close()
            except queue.Empty:
                return

    def setup(self):
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(SCHEMA)
            # lightweight migrations for databases created by earlier versions
            school_cols = {r['name'] for r in db.execute('PRAGMA table_info(schools)')}
            if 'auto_absent' not in school_cols:
                db.execute('ALTER TABLE schools ADD COLUMN auto_absent INTEGER NOT NULL DEFAULT 1')
            if 'auto_learn' not in school_cols:
                db.execute('ALTER TABLE schools ADD COLUMN auto_learn INTEGER NOT NULL DEFAULT 1')
            if 'ai_summaries' not in school_cols:
                db.execute('ALTER TABLE schools ADD COLUMN ai_summaries INTEGER NOT NULL DEFAULT 1')
            if 'summary_time' not in school_cols:
                db.execute("ALTER TABLE schools ADD COLUMN summary_time TEXT NOT NULL DEFAULT '15:00'")
            for col, ddl in (('staff_start', "TEXT NOT NULL DEFAULT '08:00'"), ('staff_end', "TEXT NOT NULL DEFAULT '17:00'"),
                             ('staff_grace_min', 'INTEGER NOT NULL DEFAULT 10'),
                             ('staff_workdays', "TEXT NOT NULL DEFAULT '1,2,3,4,5,6'")):
                if col not in school_cols:
                    db.execute(f'ALTER TABLE schools ADD COLUMN {col} {ddl}')
            if 'kind' not in {r['name'] for r in db.execute('PRAGMA table_info(classes)')}:
                db.execute("ALTER TABLE classes ADD COLUMN kind TEXT NOT NULL DEFAULT 'class'")
            cam_cols = {r['name'] for r in db.execute('PRAGMA table_info(cameras)')}
            for col, ddl in (('source_type', "TEXT NOT NULL DEFAULT ''"), ('rtsp_url', "TEXT NOT NULL DEFAULT ''"),
                             ('nvr_id', 'INTEGER REFERENCES nvrs(id) ON DELETE SET NULL'), ('nvr_channel', 'INTEGER'),
                             ('stream', "TEXT NOT NULL DEFAULT 'main'"), ('enabled', 'INTEGER NOT NULL DEFAULT 1'),
                             ('last_error', "TEXT NOT NULL DEFAULT ''")):
                if col not in cam_cols:
                    db.execute(f'ALTER TABLE cameras ADD COLUMN {col} {ddl}')
            nvr_cols = {r['name'] for r in db.execute('PRAGMA table_info(nvrs)')}
            for col, ddl in (('decoder', "TEXT NOT NULL DEFAULT 'rtsp'"), ('sdk_port', 'INTEGER NOT NULL DEFAULT 8000')):
                if col not in nvr_cols:
                    db.execute(f'ALTER TABLE nvrs ADD COLUMN {col} {ddl}')
            if 'position' not in {r['name'] for r in db.execute('PRAGMA table_info(students)')}:
                db.execute("ALTER TABLE students ADD COLUMN position TEXT NOT NULL DEFAULT ''")
            photo_cols = {r['name'] for r in db.execute('PRAGMA table_info(photos)')}
            if 'source' not in photo_cols:
                db.execute("ALTER TABLE photos ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'")
            event_cols = {r['name'] for r in db.execute('PRAGMA table_info(events)')}
            if 'second_score' not in event_cols:
                db.execute('ALTER TABLE events ADD COLUMN second_score REAL')
            if 'liveness' not in event_cols:
                db.execute('ALTER TABLE events ADD COLUMN liveness REAL')
            # v3: clients & subscriptions, staff phones, employee/superadmin Telegram, support sessions
            if 'paid_until' not in school_cols:
                for col, ddl in (('client_kind', "TEXT NOT NULL DEFAULT 'school'"), ('plan', "TEXT NOT NULL DEFAULT 'trial'"),
                                 ('paid_until', 'TEXT'), ('suspended', 'INTEGER NOT NULL DEFAULT 0'),
                                 ('contact_name', "TEXT NOT NULL DEFAULT ''"), ('contact_phone', "TEXT NOT NULL DEFAULT ''"),
                                 ('notify_mode', "TEXT NOT NULL DEFAULT 'late'"), ('staff_digest', 'INTEGER NOT NULL DEFAULT 1')):
                    db.execute(f'ALTER TABLE schools ADD COLUMN {col} {ddl}')
                # clients that existed before billing get a trial period instead of being blocked on upgrade
                db.execute('UPDATE schools SET paid_until=? WHERE paid_until IS NULL',
                           ((datetime.now(TZ).date() + timedelta(days=TRIAL_DAYS)).isoformat(),))
            if 'bells' not in school_cols:
                db.execute("ALTER TABLE schools ADD COLUMN bells TEXT NOT NULL DEFAULT ''")
            if 'phone' not in {r['name'] for r in db.execute('PRAGMA table_info(students)')}:
                db.execute("ALTER TABLE students ADD COLUMN phone TEXT NOT NULL DEFAULT ''")
            if 'support_school_id' not in {r['name'] for r in db.execute('PRAGMA table_info(sessions)')}:
                db.execute('ALTER TABLE sessions ADD COLUMN support_school_id INTEGER')
                db.execute('ALTER TABLE sessions ADD COLUMN support_until TEXT')
            tg_codes_sql = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='tg_codes'").fetchone()[0]
            if "'platform'" not in tg_codes_sql:  # widen the kind CHECK and allow codes without a school
                db.execute('ALTER TABLE tg_codes RENAME TO tg_codes_v2')
                db.execute(TG_CODES_DDL)
                db.execute('INSERT INTO tg_codes(code_hash,kind,school_id,student_id,user_id,uses_left,created_at,expires_at) '
                           'SELECT code_hash,kind,school_id,student_id,user_id,uses_left,created_at,expires_at FROM tg_codes_v2')
                db.execute('DROP TABLE tg_codes_v2')
            # superadmins used to subscribe to one school's alerts: move them to the platform channel (no client data)
            for r in db.execute("SELECT l.chat_id, l.user_id, l.lang FROM tg_links l JOIN users u ON u.id=l.user_id "
                                "WHERE l.kind='staff' AND l.active=1 AND u.role='superadmin'").fetchall():
                db.execute('INSERT OR IGNORE INTO tg_platform(chat_id,user_id,lang,created_at) VALUES(?,?,?,?)',
                           (r['chat_id'], r['user_id'], r['lang'], iso(now_utc())))
            db.execute("UPDATE tg_links SET active=0 WHERE kind='staff' AND user_id IN (SELECT id FROM users WHERE role='superadmin')")

    # ------------------------------------------------------------------ audit
    def _audit(self, db, actor, school_id, action, detail=''):
        uid, uname = _actor(actor)
        db.execute('INSERT INTO audit(at,user_id,username,school_id,action,detail) VALUES(?,?,?,?,?,?)',
                   (iso(now_utc()), uid, uname, school_id, action, str(detail)[:500]))

    def list_audit(self, school_id=None, limit=200):
        with self.connect() as db:
            if school_id is None:
                rows = db.execute('SELECT a.*, s.name AS school_name FROM audit a LEFT JOIN schools s ON s.id=a.school_id '
                                  'ORDER BY a.id DESC LIMIT ?', (limit,))
            else:
                rows = db.execute('SELECT a.*, s.name AS school_name FROM audit a LEFT JOIN schools s ON s.id=a.school_id '
                                  'WHERE a.school_id=? ORDER BY a.id DESC LIMIT ?', (school_id, limit))
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------ schools
    def _school(self, db, sid):
        row = db.execute('SELECT * FROM schools WHERE id=?', (sid,)).fetchone()
        if row is None:
            raise NotFound('Школа не найдена')
        return dict(row)

    def get_school(self, sid):
        with self.connect() as db:
            return self._school(db, sid)

    def list_schools(self, only_id=None):
        day = local_today()
        query = '''SELECT s.*,
            (SELECT COUNT(*) FROM classes c WHERE c.school_id=s.id AND c.kind='class') AS classes,
            (SELECT COUNT(*) FROM students st JOIN classes c ON c.id=st.class_id WHERE st.school_id=s.id AND c.kind='class') AS students,
            (SELECT COUNT(*) FROM students st JOIN classes c ON c.id=st.class_id WHERE st.school_id=s.id AND c.kind='staff') AS staff,
            (SELECT COUNT(*) FROM cameras ca WHERE ca.school_id=s.id) AS cameras,
            (SELECT COUNT(*) FROM users u WHERE u.school_id=s.id) AS users,
            (SELECT COUNT(DISTINCT e.student_id) FROM events e JOIN students st ON st.id=e.student_id
               JOIN classes c ON c.id=st.class_id WHERE e.school_id=s.id AND e.local_day=? AND e.verified=1
               AND c.kind='class') AS seen_today
            FROM schools s'''
        with self.connect() as db:
            if only_id is None:
                rows = db.execute(query + ' ORDER BY s.name', (day,))
            else:
                rows = db.execute(query + ' WHERE s.id=?', (day, only_id))
            return [dict(r) for r in rows]

    def _school_fields(self, payload, current=None):
        cur = current or {'late_grace_min': 10, 'face_auto_threshold': 0.45, 'face_review_threshold': 0.363, 'city': '',
                          'auto_absent': 1, 'auto_learn': 1}
        name = require_text(payload['name'], 'Название', 120) if 'name' in payload else cur.get('name')
        if name is None:
            raise InputError('Название обязательно')
        city = require_text(payload.get('city', cur['city']), 'Город', 80, allow_empty=True)
        grace = require_int(payload.get('late_grace_min', cur['late_grace_min']), 'Опоздание (мин)', 0, 60)
        auto = require_float(payload.get('face_auto_threshold', cur['face_auto_threshold']), 'Порог авто-отметки', 0.30, 0.95)
        review = require_float(payload.get('face_review_threshold', cur['face_review_threshold']), 'Порог проверки', 0.20, 0.95)
        if review > auto:
            raise InputError('Порог проверки должен быть не выше порога авто-отметки')
        auto_absent = payload.get('auto_absent', cur['auto_absent'])
        if auto_absent not in (True, False, 0, 1):
            raise InputError('auto_absent: true или false')
        auto_learn = payload.get('auto_learn', cur.get('auto_learn', 1))
        if auto_learn not in (True, False, 0, 1):
            raise InputError('auto_learn: true или false')
        return name, city, grace, auto, review, int(auto_absent), int(auto_learn)

    def create_school(self, payload, actor=None):
        name, city, grace, auto, review, auto_absent, auto_learn = self._school_fields(payload)
        with self.connect() as db:
            try:
                cur = db.execute('INSERT INTO schools(name,city,late_grace_min,auto_absent,auto_learn,face_auto_threshold,'
                                 'face_review_threshold,paid_until,created_at) VALUES(?,?,?,?,?,?,?,?,?)',
                                 (name, city, grace, auto_absent, auto_learn, auto, review,
                                  (datetime.now(TZ).date() + timedelta(days=TRIAL_DAYS)).isoformat(), iso(now_utc())))
            except sqlite3.IntegrityError:
                raise InputError('Школа с таким названием уже существует') from None
            sid = cur.lastrowid
            self._audit(db, actor, sid, 'school.create', name)
            return self._school(db, sid)

    def update_school(self, sid, payload, actor=None):
        with self.connect() as db:
            current = self._school(db, sid)
            name, city, grace, auto, review, auto_absent, auto_learn = self._school_fields(payload, current)
            try:
                db.execute('UPDATE schools SET name=?,city=?,late_grace_min=?,auto_absent=?,auto_learn=?,face_auto_threshold=?,'
                           'face_review_threshold=? WHERE id=?', (name, city, grace, auto_absent, auto_learn, auto, review, sid))
            except sqlite3.IntegrityError:
                raise InputError('Школа с таким названием уже существует') from None
            if 'summary_time' in payload:
                db.execute('UPDATE schools SET summary_time=? WHERE id=?', (require_hhmm(payload['summary_time'], 'Время сводки'), sid))
            if 'ai_summaries' in payload:
                if payload['ai_summaries'] not in (True, False, 0, 1):
                    raise InputError('ai_summaries: true или false')
                db.execute('UPDATE schools SET ai_summaries=? WHERE id=?', (int(payload['ai_summaries']), sid))
            # notification policy is the client's own choice; plan/paid_until/suspension are NOT editable here (superadmin only)
            if 'notify_mode' in payload:
                if payload['notify_mode'] not in NOTIFY_MODES:
                    raise InputError('notify_mode: all, late или off')
                db.execute('UPDATE schools SET notify_mode=? WHERE id=?', (payload['notify_mode'], sid))
            if 'staff_digest' in payload:
                if payload['staff_digest'] not in (True, False, 0, 1):
                    raise InputError('staff_digest: true или false')
                db.execute('UPDATE schools SET staff_digest=? WHERE id=?', (int(payload['staff_digest']), sid))
            if any(k in payload for k in ('staff_start', 'staff_end', 'staff_grace_min', 'staff_workdays')):
                start = require_hhmm(payload.get('staff_start', current['staff_start']), 'Начало рабочего дня')
                end = require_hhmm(payload.get('staff_end', current['staff_end']), 'Конец рабочего дня')
                if end <= start:
                    raise InputError('Конец рабочего дня должен быть позже начала')
                staff_grace = require_int(payload.get('staff_grace_min', current['staff_grace_min']), 'Опоздание сотрудников (мин)', 0, 120)
                days = payload.get('staff_workdays', current['staff_workdays'])
                if isinstance(days, list):
                    days = ','.join(str(require_int(x, 'День', 1, 7)) for x in days)
                if not isinstance(days, str) or not WORKDAYS_RE.fullmatch(days):
                    raise InputError('Рабочие дни: числа 1-7 через запятую (1 = понедельник)')
                days = ','.join(str(x) for x in sorted({int(x) for x in days.split(',')}))
                db.execute('UPDATE schools SET staff_start=?,staff_end=?,staff_grace_min=?,staff_workdays=? WHERE id=?',
                           (start, end, staff_grace, days, sid))
            self._audit(db, actor, sid, 'school.update', f'grace={grace} auto={auto} review={review} auto_absent={auto_absent}')
            return self._school(db, sid)

    def delete_school(self, sid, actor=None):
        with self.connect() as db:
            school = self._school(db, sid)
            db.execute('DELETE FROM schools WHERE id=?', (sid,))
            self._audit(db, actor, None, 'school.delete', f"{school['name']} (id={sid})")
        shutil.rmtree(self.photo_dir / str(int(sid)), ignore_errors=True)
        return {'deleted': True}

    # ------------------------------------------------------------------ users & auth
    @staticmethod
    def _public_user(row):
        if row is None:
            return None
        data = dict(row)
        data.pop('password_hash', None)
        return data

    def list_users(self, school_id=None):
        query = ('SELECT u.id,u.username,u.full_name,u.role,u.school_id,u.active,u.last_login_at,u.created_at,'
                 's.name AS school_name FROM users u LEFT JOIN schools s ON s.id=u.school_id')
        with self.connect() as db:
            if school_id is None:
                rows = db.execute(query + ' ORDER BY u.role, s.name, u.username')
            else:
                rows = db.execute(query + ' WHERE u.school_id=? ORDER BY u.role, u.username', (school_id,))
            return [dict(r) for r in rows]

    def count_superadmins(self):
        with self.connect() as db:
            return db.execute("SELECT COUNT(*) FROM users WHERE role='superadmin' AND active=1").fetchone()[0]

    def create_user(self, payload, actor=None):
        """actor=None means trusted CLI. Otherwise role rules are enforced."""
        username = payload.get('username')
        if not isinstance(username, str) or not USERNAME_RE.fullmatch(username):
            raise InputError('Логин: 3-40 символов (латиница, цифры, _ . @ -)')
        full_name = require_text(payload.get('full_name') or username, 'ФИО', 120)
        role = payload.get('role')
        if role not in ROLES:
            raise InputError('Неизвестная роль')
        school_id = payload.get('school_id')
        if role == 'superadmin':
            school_id = None
        else:
            school_id = require_int(school_id, 'Школа', 1, 2**31)
        if actor is not None and actor.get('role') != 'superadmin':
            if actor.get('role') != 'school_admin' or role != 'teacher' or school_id != actor.get('school_id'):
                raise Forbidden('Администратор школы может создавать только учителей своей школы')
        generated = None
        password = payload.get('password')
        if password in (None, ''):
            password = generated = generate_password()
        require_password(password)
        with self.connect() as db:
            if school_id is not None:
                self._school(db, school_id)
            try:
                cur = db.execute('INSERT INTO users(username,password_hash,full_name,role,school_id,created_at) VALUES(?,?,?,?,?,?)',
                                 (username, hash_password(password), full_name, role, school_id, iso(now_utc())))
            except sqlite3.IntegrityError:
                raise InputError('Пользователь с таким логином уже существует') from None
            self._audit(db, actor, school_id, 'user.create', f'{username} ({role})')
            user = self._public_user(db.execute('SELECT * FROM users WHERE id=?', (cur.lastrowid,)).fetchone())
        return {'user': user, 'password': generated}

    def _managed_user(self, db, uid, actor):
        row = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
        if row is None:
            raise NotFound('Пользователь не найден')
        if actor.get('role') != 'superadmin':
            if not (actor.get('role') == 'school_admin' and row['role'] == 'teacher' and row['school_id'] == actor.get('school_id')):
                raise NotFound('Пользователь не найден')
        return row

    def update_user(self, uid, payload, actor):
        with self.connect() as db:
            row = self._managed_user(db, uid, actor)
            result = {}
            if 'full_name' in payload:
                db.execute('UPDATE users SET full_name=? WHERE id=?', (require_text(payload['full_name'], 'ФИО'), uid))
            if 'active' in payload:
                active = bool(payload['active'])
                if not active and uid == actor.get('id'):
                    raise InputError('Нельзя отключить собственную учётную запись')
                if not active and row['role'] == 'superadmin':
                    left = db.execute("SELECT COUNT(*) FROM users WHERE role='superadmin' AND active=1 AND id<>?", (uid,)).fetchone()[0]
                    if left == 0:
                        raise InputError('Нельзя отключить последнего супер-админа')
                db.execute('UPDATE users SET active=? WHERE id=?', (int(active), uid))
                if not active:
                    db.execute('DELETE FROM sessions WHERE user_id=?', (uid,))
                self._audit(db, actor, row['school_id'], 'user.active', f"{row['username']} -> {active}")
            if payload.get('reset_password'):
                password = generate_password()
                db.execute('UPDATE users SET password_hash=?,failed_logins=0,locked_until=NULL WHERE id=?',
                           (hash_password(password), uid))
                db.execute('DELETE FROM sessions WHERE user_id=?', (uid,))
                self._audit(db, actor, row['school_id'], 'user.reset_password', row['username'])
                result['password'] = password
            result['user'] = self._public_user(db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone())
            return result

    def delete_user(self, uid, actor):
        with self.connect() as db:
            row = self._managed_user(db, uid, actor)
            if uid == actor.get('id'):
                raise InputError('Нельзя удалить собственную учётную запись')
            if row['role'] == 'superadmin':
                left = db.execute("SELECT COUNT(*) FROM users WHERE role='superadmin' AND active=1 AND id<>?", (uid,)).fetchone()[0]
                if left == 0:
                    raise InputError('Нельзя удалить последнего супер-админа')
            db.execute('DELETE FROM users WHERE id=?', (uid,))
            self._audit(db, actor, row['school_id'], 'user.delete', row['username'])
        return {'deleted': True}

    def set_password(self, username, password):
        """Trusted CLI password reset."""
        require_password(password)
        with self.connect() as db:
            cur = db.execute('UPDATE users SET password_hash=?,failed_logins=0,locked_until=NULL,active=1 WHERE username=?',
                             (hash_password(password), username))
            if not cur.rowcount:
                raise NotFound('Пользователь не найден')
            uid = db.execute('SELECT id FROM users WHERE username=?', (username,)).fetchone()[0]
            db.execute('DELETE FROM sessions WHERE user_id=?', (uid,))
            self._audit(db, None, None, 'user.cli_password', username)

    def change_own_password(self, uid, old, new):
        require_password(new)
        with self.connect() as db:
            row = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
            if row is None or not verify_password(old or '', row['password_hash']):
                raise InputError('Текущий пароль неверен')
            if old == new:
                raise InputError('Новый пароль совпадает с текущим')
            db.execute('UPDATE users SET password_hash=? WHERE id=?', (hash_password(new), uid))
            db.execute('DELETE FROM sessions WHERE user_id=?', (uid,))
            self._audit(db, dict(row), row['school_id'], 'user.change_password', row['username'])

    def authenticate(self, username, password, ip=''):
        if not isinstance(username, str) or not isinstance(password, str) or len(password) > 256 or len(username) > 64:
            raise AuthError(LOGIN_FAILED)
        now = now_utc()
        error = None
        # NB: failures must be COMMITTED, so the error is raised only after the transaction ends
        # (raising inside `with connect()` would roll back the lockout counter and the audit record).
        with self.connect() as db:
            row = db.execute('SELECT * FROM users WHERE username=?', (username,)).fetchone()
            if row is None:
                verify_password(password, self._dummy_hash)  # equalise timing
                self._audit(db, {'username': username[:40]}, None, 'login.unknown_user', ip)
                error = LOGIN_FAILED
            elif row['locked_until'] and from_iso(row['locked_until']) > now:
                verify_password(password, self._dummy_hash)
                self._audit(db, dict(row), row['school_id'], 'login.locked', ip)
                error = LOGIN_FAILED  # same message as a wrong password: no account enumeration
            elif not verify_password(password, row['password_hash']):
                failures = row['failed_logins'] + 1
                locked = iso(now + LOCK_DURATION) if failures >= LOCK_AFTER_FAILURES else None
                db.execute('UPDATE users SET failed_logins=?,locked_until=? WHERE id=?',
                           (0 if locked else failures, locked, row['id']))
                self._audit(db, dict(row), row['school_id'], 'login.failed', ip + (' locked' if locked else ''))
                error = LOGIN_FAILED
            elif not row['active']:
                error = 'Учётная запись отключена'
            else:
                db.execute('UPDATE users SET failed_logins=0,locked_until=NULL,last_login_at=? WHERE id=?', (iso(now), row['id']))
                self._audit(db, dict(row), row['school_id'], 'login.ok', ip)
        if error:
            raise AuthError(error)
        return self._public_user(row)

    def create_session(self, user_id, ip=''):
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        now = now_utc()
        with self.connect() as db:
            db.execute('DELETE FROM sessions WHERE expires_at<?', (iso(now),))
            db.execute('INSERT INTO sessions(token_hash,user_id,csrf,ip,created_at,expires_at) VALUES(?,?,?,?,?,?)',
                       (sha256_hex(token), user_id, csrf, ip[:64], iso(now), iso(now + SESSION_TTL)))
        return token, csrf

    def session_user(self, token):
        if not token or len(token) > 128:
            return None
        with self.connect() as db:
            row = db.execute('''SELECT u.id,u.username,u.full_name,u.role,u.school_id,u.active,s.csrf,s.expires_at,
                                s.support_school_id,s.support_until,
                                sc.name AS school_name,sc.client_kind,sc.plan,sc.paid_until,sc.suspended
                                FROM sessions s JOIN users u ON u.id=s.user_id LEFT JOIN schools sc ON sc.id=u.school_id
                                WHERE s.token_hash=?''', (sha256_hex(token),)).fetchone()
            if row is None:
                return None
            if from_iso(row['expires_at']) <= now_utc() or not row['active']:
                db.execute('DELETE FROM sessions WHERE token_hash=?', (sha256_hex(token),))
                return None
            user = dict(row)
            if user['support_until'] and from_iso(user['support_until']) <= now_utc():
                user['support_school_id'] = user['support_until'] = None
            return user

    def set_support(self, token, sid, actor):
        """Superadmin support mode: this session may open one client's cabinet for SUPPORT_TTL (audited)."""
        with self.connect() as db:
            if sid is None:
                db.execute('UPDATE sessions SET support_school_id=NULL, support_until=NULL WHERE token_hash=?', (sha256_hex(token),))
                return {'support': None}
            school = self._school(db, sid)
            until = now_utc() + SUPPORT_TTL
            db.execute('UPDATE sessions SET support_school_id=?, support_until=? WHERE token_hash=?',
                       (sid, iso(until), sha256_hex(token)))
            self._audit(db, actor, sid, 'support.open', f"кабинет открыт службой поддержки до {until.astimezone(TZ):%H:%M}")
        return {'support': {'school_id': sid, 'school_name': school['name'], 'until': iso(until)}}

    def delete_session(self, token):
        if token:
            with self.connect() as db:
                db.execute('DELETE FROM sessions WHERE token_hash=?', (sha256_hex(token),))

    # ------------------------------------------------------------------ device tokens
    def list_tokens(self, sid):
        with self.connect() as db:
            return [dict(r) for r in db.execute('SELECT id,name,prefix,revoked,created_at,last_used_at FROM api_tokens '
                                                'WHERE school_id=? ORDER BY id DESC', (sid,))]

    def create_token(self, sid, payload, actor=None):
        name = require_text(payload.get('name'), 'Название', 80)
        raw = 'cat_' + secrets.token_urlsafe(32)
        with self.connect() as db:
            self._school(db, sid)
            db.execute('INSERT INTO api_tokens(school_id,name,token_hash,prefix,created_at) VALUES(?,?,?,?,?)',
                       (sid, name, sha256_hex(raw), raw[:10], iso(now_utc())))
            self._audit(db, actor, sid, 'token.create', name)
        return {'token': raw, 'name': name}

    def revoke_token(self, sid, tid, actor=None):
        with self.connect() as db:
            cur = db.execute('UPDATE api_tokens SET revoked=1 WHERE id=? AND school_id=?', (tid, sid))
            if not cur.rowcount:
                raise NotFound('Токен не найден')
            self._audit(db, actor, sid, 'token.revoke', str(tid))
        return {'revoked': True}

    def token_school(self, raw):
        if not raw or not isinstance(raw, str) or len(raw) > 128:
            return None
        with self.connect() as db:
            row = db.execute('SELECT id,school_id,last_used_at FROM api_tokens WHERE token_hash=? AND revoked=0',
                             (sha256_hex(raw),)).fetchone()
            if row is None:
                return None
            now = now_utc()
            if not row['last_used_at'] or from_iso(row['last_used_at']) < now - timedelta(minutes=1):
                db.execute('UPDATE api_tokens SET last_used_at=? WHERE id=?', (iso(now), row['id']))
            return row['school_id']

    # ------------------------------------------------------------------ classes
    def list_classes(self, sid):
        with self.connect() as db:
            return [dict(r) for r in db.execute(
                'SELECT c.id,c.name,(SELECT COUNT(*) FROM students s WHERE s.class_id=c.id) AS students '
                "FROM classes c WHERE c.school_id=? AND c.kind='class' ORDER BY c.name", (sid,))]

    def _class(self, db, sid, cid):
        """A real school class (the hidden staff group is never a valid target for students or lessons)."""
        row = db.execute("SELECT * FROM classes WHERE id=? AND school_id=? AND kind='class'", (cid, sid)).fetchone()
        if row is None:
            raise NotFound('Класс не найден')
        return dict(row)

    def create_class(self, sid, payload, actor=None):
        name = require_text(payload.get('name'), 'Название класса', 40)
        with self.connect() as db:
            self._school(db, sid)
            try:
                cur = db.execute('INSERT INTO classes(school_id,name,created_at) VALUES(?,?,?)', (sid, name, iso(now_utc())))
            except sqlite3.IntegrityError:
                raise InputError('Такой класс уже существует') from None
            self._audit(db, actor, sid, 'class.create', name)
            return {'id': cur.lastrowid, 'name': name}

    def delete_class(self, sid, cid, actor=None):
        with self.connect() as db:
            cls = self._class(db, sid, cid)
            if db.execute('SELECT COUNT(*) FROM students WHERE class_id=?', (cid,)).fetchone()[0]:
                raise InputError('Сначала переведите или удалите учеников этого класса')
            db.execute('DELETE FROM classes WHERE id=?', (cid,))
            self._audit(db, actor, sid, 'class.delete', cls['name'])
        return {'deleted': True}

    # ------------------------------------------------------------------ students & photos
    def list_students(self, sid, class_id=None):
        with self.connect() as db:
            if class_id is None:
                rows = db.execute('SELECT s.id,s.code,s.full_name,s.class_id,c.name AS class_name,s.consent_at FROM students s '
                                  "JOIN classes c ON c.id=s.class_id WHERE s.school_id=? AND c.kind='class' ORDER BY c.name,s.full_name",
                                  (sid,))
            else:
                rows = db.execute('SELECT s.id,s.code,s.full_name,s.class_id,c.name AS class_name,s.consent_at FROM students s '
                                  "JOIN classes c ON c.id=s.class_id WHERE s.school_id=? AND s.class_id=? AND c.kind='class' "
                                  'ORDER BY s.full_name', (sid, class_id))
            students = [dict(r) for r in rows]
            photos = {}
            for p in db.execute('SELECT id,student_id,face_status,source FROM photos WHERE school_id=? ORDER BY id', (sid,)):
                photos.setdefault(p['student_id'], []).append({'id': p['id'], 'face_status': p['face_status'], 'source': p['source']})
        for s in students:
            s['photos'] = photos.get(s['id'], [])
            s['ai_ready'] = any(p['face_status'] == 'ok' for p in s['photos'])
        return students

    def _student(self, db, sid, stid):
        row = db.execute('SELECT * FROM students WHERE id=? AND school_id=?', (stid, sid)).fetchone()
        if row is None:
            raise NotFound('Ученик не найден')
        return dict(row)

    @staticmethod
    def _is_staff(db, person):
        return db.execute("SELECT 1 FROM classes WHERE id=? AND kind='staff'", (person['class_id'],)).fetchone() is not None

    def create_student(self, sid, payload, actor=None):
        code = payload.get('code')
        if code in (None, ''):
            with self.connect() as db:
                n = db.execute('SELECT COUNT(*) FROM students WHERE school_id=?', (sid,)).fetchone()[0]
                while True:
                    n += 1
                    code = f'S{sid}-{n:05d}'
                    if db.execute('SELECT 1 FROM students WHERE school_id=? AND code=?', (sid, code)).fetchone() is None:
                        break
        code = require_code(code, 'Код ученика')
        full_name = require_text(payload.get('full_name'), 'ФИО', 120)
        class_id = require_int(payload.get('class_id'), 'Класс', 1, 2**31)
        if payload.get('consent_confirmed') is not True:
            raise InputError('Требуется подтверждение согласия родителей/законных представителей')
        with self.connect() as db:
            self._class(db, sid, class_id)
            try:
                cur = db.execute('INSERT INTO students(school_id,class_id,code,full_name,consent_at,created_at) VALUES(?,?,?,?,?,?)',
                                 (sid, class_id, code, full_name, iso(now_utc()), iso(now_utc())))
            except sqlite3.IntegrityError:
                raise InputError('Ученик с таким кодом уже есть в этой школе') from None
            self._audit(db, actor, sid, 'student.create', code)
            return {'id': cur.lastrowid, 'code': code, 'full_name': full_name}

    def update_student(self, sid, stid, payload, actor=None):
        with self.connect() as db:
            st = self._student(db, sid, stid)
            if 'full_name' in payload:
                db.execute('UPDATE students SET full_name=? WHERE id=?', (require_text(payload['full_name'], 'ФИО'), stid))
            if 'class_id' in payload:
                if self._is_staff(db, st):
                    raise InputError('Сотрудника нельзя перевести в класс')
                cid = require_int(payload['class_id'], 'Класс', 1, 2**31)
                self._class(db, sid, cid)
                db.execute('UPDATE students SET class_id=? WHERE id=?', (cid, stid))
            self._audit(db, actor, sid, 'student.update', st['code'])
        return {'updated': True}

    def delete_student(self, sid, stid, actor=None):
        with self.connect() as db:
            st = self._student(db, sid, stid)
            files = [r['file_name'] for r in db.execute('SELECT file_name FROM photos WHERE student_id=?', (stid,))]
            db.execute('DELETE FROM students WHERE id=?', (stid,))
            self._audit(db, actor, sid, 'student.delete', st['code'])
        for name in files:
            self._remove_photo_file(sid, name)
        return {'deleted': True, 'deleted_photos': len(files)}

    def _photo_path(self, sid, file_name) -> Path:
        if not re.fullmatch(r'[0-9a-f]{32}\.(jpg|png)', file_name):
            raise NotFound('Фото не найдено')
        return self.photo_dir / str(int(sid)) / file_name

    def _remove_photo_file(self, sid, file_name):
        try:
            self._photo_path(sid, file_name).unlink(missing_ok=True)
        except (OSError, NotFound):
            pass

    def add_photo(self, sid, stid, data: bytes, actor=None, face_status='unchecked', source='manual'):
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise InputError('Пустой файл')
        if len(data) > MAX_PHOTO_BYTES:
            raise InputError('Фото больше 3 МБ')
        mime = sniff_image(data)
        if mime is None:
            raise InputError('Поддерживаются только JPEG и PNG')
        if face_status not in PHOTO_STATUSES:
            face_status = 'unchecked'
        file_name = uuid.uuid4().hex + ('.jpg' if mime == 'image/jpeg' else '.png')
        path = self._photo_path(sid, file_name)
        with self.connect() as db:
            self._student(db, sid, stid)
            count = db.execute('SELECT COUNT(*) FROM photos WHERE student_id=? AND source=?', (stid, source)).fetchone()[0]
            if count >= (MAX_PHOTOS_PER_STUDENT if source == 'manual' else MAX_AUTO_PHOTOS):
                raise InputError(f'Не более {MAX_PHOTOS_PER_STUDENT} фото на ученика')
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix('.tmp')
            tmp.write_bytes(bytes(data))
            try:
                cur = db.execute('INSERT INTO photos(school_id,student_id,file_name,sha256,mime,size,face_status,source,created_at) '
                                 'VALUES(?,?,?,?,?,?,?,?,?)',
                                 (sid, stid, file_name, sha256_hex(bytes(data)), mime, len(data), face_status, source, iso(now_utc())))
                tmp.replace(path)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
            self._audit(db, actor, sid, 'photo.add' if source == 'manual' else 'photo.auto_learn', f'student={stid}')
            return {'id': cur.lastrowid, 'face_status': face_status}

    def delete_photo(self, sid, pid, actor=None):
        with self.connect() as db:
            row = db.execute('SELECT * FROM photos WHERE id=? AND school_id=?', (pid, sid)).fetchone()
            if row is None:
                raise NotFound('Фото не найдено')
            db.execute('DELETE FROM photos WHERE id=?', (pid,))
            self._audit(db, actor, sid, 'photo.delete', f"student={row['student_id']}")
        self._remove_photo_file(sid, row['file_name'])
        return {'deleted': True}

    def photo_file(self, sid, pid):
        with self.connect() as db:
            row = db.execute('SELECT file_name,mime FROM photos WHERE id=? AND school_id=?', (pid, sid)).fetchone()
        if row is None:
            raise NotFound('Фото не найдено')
        path = self._photo_path(sid, row['file_name'])
        if not path.is_file():
            raise NotFound('Файл фото отсутствует')
        return path, row['mime']

    def set_photo_quality(self, sid, pid, status):
        if status not in PHOTO_STATUSES or status in ('unchecked', 'demo'):
            raise InputError('Неизвестный статус фото')
        with self.connect() as db:
            cur = db.execute('UPDATE photos SET face_status=? WHERE id=? AND school_id=?', (status, pid, sid))
            if not cur.rowcount:
                raise NotFound('Фото не найдено')
        return {'ok': True}

    def worker_roster(self, sid):
        with self.connect() as db:
            school = self._school(db, sid)
            students = [dict(r) for r in db.execute('SELECT id,code,full_name,class_id FROM students WHERE school_id=?', (sid,))]
            photos = {}
            for p in db.execute("SELECT id,student_id,sha256,face_status FROM photos WHERE school_id=? AND face_status<>'demo'", (sid,)):
                photos.setdefault(p['student_id'], []).append({'id': p['id'], 'sha256': p['sha256'], 'face_status': p['face_status']})
        for s in students:
            s['photos'] = photos.get(s['id'], [])
        return {'school_id': sid, 'auto_learn': bool(school['auto_learn']), 'face_auto_threshold': school['face_auto_threshold'],
                'face_review_threshold': school['face_review_threshold'],
                'students': [s for s in students if s['photos']]}

    # ------------------------------------------------------------------ cameras
    def list_cameras(self, sid):
        cutoff = now_utc() - timedelta(seconds=CAMERA_ONLINE_SECONDS)
        with self.connect() as db:
            rows = [dict(r) for r in db.execute(
                'SELECT c.id,c.camera_key,c.name,c.room,c.kind,c.last_seen_at,c.last_ok,c.last_stats,c.created_at,c.source_type,'
                'c.rtsp_url,c.nvr_id,c.nvr_channel,c.stream,c.enabled,c.last_error,n.name AS nvr_name,n.decoder AS nvr_decoder '
                'FROM cameras c LEFT JOIN nvrs n ON n.id=c.nvr_id WHERE c.school_id=? ORDER BY c.name', (sid,))]
        for r in rows:
            r['online'] = bool(r['last_seen_at'] and r['last_ok'] and from_iso(r['last_seen_at']) >= cutoff)
            r['seen_recently'] = bool(r['last_seen_at'] and from_iso(r['last_seen_at']) >= cutoff)
            r['rtsp_url'] = redact_url(r['rtsp_url'])  # passwords never leave the server towards browsers
            try:
                r['stats'] = json.loads(r.pop('last_stats') or '{}')
            except ValueError:
                r['stats'] = {}
        return rows

    def _camera_source(self, db, sid, payload, current=None):
        """Validated (source_type, rtsp_url, nvr_id, nvr_channel, stream) from a create/update payload."""
        cur = current or {'source_type': '', 'rtsp_url': '', 'nvr_id': None, 'nvr_channel': None, 'stream': 'main'}
        stype = payload.get('source_type', cur['source_type']) or ''
        if stype not in ('', 'rtsp', 'nvr'):
            raise InputError('Источник: rtsp, nvr или пусто')
        stream = payload.get('stream', cur['stream']) or 'main'
        if stream not in ('main', 'sub'):
            raise InputError('Поток: main или sub')
        url, nvr_id, channel = '', None, None
        if stype == 'rtsp':
            url = payload.get('rtsp_url', cur['rtsp_url'])
            if isinstance(url, str) and '***' in url and current:  # unchanged redacted value sent back by the panel
                url = current['rtsp_url']
            if not isinstance(url, str) or not re.fullmatch(r'rtsps?://[^\s]{3,500}', url.strip()):
                raise InputError('RTSP-адрес: rtsp://логин:пароль@IP:554/путь')
            url = url.strip()
        elif stype == 'nvr':
            nvr_id = require_int(payload.get('nvr_id', cur['nvr_id']), 'Регистратор', 1, 2**31)
            if db.execute('SELECT 1 FROM nvrs WHERE id=? AND school_id=?', (nvr_id, sid)).fetchone() is None:
                raise NotFound('Регистратор не найден')
            channel = require_int(payload.get('nvr_channel', cur['nvr_channel']), 'Канал', 1, 512)
        return stype, url, nvr_id, channel, stream

    def create_camera(self, sid, payload, actor=None):
        key = require_code(payload.get('camera_key'), 'Идентификатор камеры')
        name = require_text(payload.get('name'), 'Название', 120)
        room = require_text(payload.get('room'), 'Кабинет / зона', 80)
        kind = payload.get('kind')
        if kind not in CAMERA_KINDS:
            raise InputError('Тип камеры: entry, exit, classroom или observe')
        with self.connect() as db:
            self._school(db, sid)
            stype, url, nvr_id, channel, stream = self._camera_source(db, sid, payload)
            try:
                cur = db.execute('INSERT INTO cameras(school_id,camera_key,name,room,kind,created_at,source_type,rtsp_url,nvr_id,'
                                 'nvr_channel,stream) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                                 (sid, key, name, room, kind, iso(now_utc()), stype, url, nvr_id, channel, stream))
            except sqlite3.IntegrityError:
                raise InputError('Камера с таким идентификатором уже существует') from None
            self._audit(db, actor, sid, 'camera.create', key)
            return {'id': cur.lastrowid, 'camera_key': key}

    def update_camera(self, sid, cam_id, payload, actor=None):
        with self.connect() as db:
            row = db.execute('SELECT * FROM cameras WHERE id=? AND school_id=?', (cam_id, sid)).fetchone()
            if row is None:
                raise NotFound('Камера не найдена')
            cur = dict(row)
            name = require_text(payload.get('name', cur['name']), 'Название', 120)
            room = require_text(payload.get('room', cur['room']), 'Кабинет / зона', 80)
            kind = payload.get('kind', cur['kind'])
            if kind not in CAMERA_KINDS:
                raise InputError('Тип камеры: entry, exit, classroom или observe')
            enabled = payload.get('enabled', bool(cur['enabled']))
            if enabled not in (True, False, 0, 1):
                raise InputError('enabled: true или false')
            stype, url, nvr_id, channel, stream = self._camera_source(db, sid, payload, cur)
            db.execute('UPDATE cameras SET name=?,room=?,kind=?,enabled=?,source_type=?,rtsp_url=?,nvr_id=?,nvr_channel=?,stream=? '
                       'WHERE id=?', (name, room, kind, int(enabled), stype, url, nvr_id, channel, stream, cam_id))
            self._audit(db, actor, sid, 'camera.update', cur['camera_key'])
        return {'updated': True}

    # ------------------------------------------------------------------ recorders (NVR) and camera sources
    def list_nvrs(self, sid):
        with self.connect() as db:
            return [dict(r) for r in db.execute(
                'SELECT n.id,n.name,n.host,n.http_port,n.rtsp_port,n.sdk_port,n.decoder,n.username,n.created_at,'
                '(SELECT COUNT(*) FROM cameras c WHERE c.nvr_id=n.id) AS cameras FROM nvrs n WHERE n.school_id=? ORDER BY n.name',
                (sid,))]

    def _nvr_fields(self, payload, current=None):
        cur = current or {'name': None, 'host': None, 'http_port': 80, 'rtsp_port': 554, 'username': 'admin', 'password': None,
                          'sdk_port': 8000, 'decoder': 'rtsp'}
        name = require_text(payload.get('name', cur['name']), 'Название', 80)
        host = payload.get('host', cur['host'])
        if not isinstance(host, str) or not re.fullmatch(r'[A-Za-z0-9.-]{1,253}', host.strip()):
            raise InputError('Адрес регистратора: IP или имя хоста')
        http_port = require_int(payload.get('http_port', cur['http_port']), 'HTTP-порт', 1, 65535)
        rtsp_port = require_int(payload.get('rtsp_port', cur['rtsp_port']), 'RTSP-порт', 1, 65535)
        username = require_text(payload.get('username', cur['username']), 'Логин', 64)
        password = payload.get('password') or cur['password']
        if not isinstance(password, str) or not 1 <= len(password) <= 128:
            raise InputError('Пароль регистратора обязателен')
        sdk_port = require_int(payload.get('sdk_port', cur['sdk_port']), 'Порт SDK', 1, 65535)
        decoder = payload.get('decoder', cur['decoder']) or 'rtsp'
        if decoder not in ('rtsp', 'sdk'):
            raise InputError('Декодер: rtsp или sdk')
        return name, host.strip(), http_port, rtsp_port, username, password, sdk_port, decoder

    def create_nvr(self, sid, payload, actor=None):
        fields = self._nvr_fields(payload)
        with self.connect() as db:
            self._school(db, sid)
            cur = db.execute('INSERT INTO nvrs(school_id,name,host,http_port,rtsp_port,username,password,sdk_port,decoder,created_at) '
                             'VALUES(?,?,?,?,?,?,?,?,?,?)', (sid, *fields, iso(now_utc())))
            self._audit(db, actor, sid, 'nvr.create', f'{fields[0]} {fields[1]}')
            return {'id': cur.lastrowid}

    def update_nvr(self, sid, nid, payload, actor=None):
        with self.connect() as db:
            current = self._nvr(db, sid, nid)
            fields = self._nvr_fields(payload, current)
            db.execute('UPDATE nvrs SET name=?,host=?,http_port=?,rtsp_port=?,username=?,password=?,sdk_port=?,decoder=? WHERE id=?',
                       (*fields, nid))
            self._audit(db, actor, sid, 'nvr.update', fields[0])
        return {'updated': True}

    def delete_nvr(self, sid, nid, actor=None):
        with self.connect() as db:
            current = self._nvr(db, sid, nid)
            db.execute("UPDATE cameras SET source_type='', nvr_id=NULL, nvr_channel=NULL WHERE nvr_id=?", (nid,))
            db.execute('DELETE FROM nvrs WHERE id=?', (nid,))
            self._audit(db, actor, sid, 'nvr.delete', current['name'])
        return {'deleted': True}

    def _nvr(self, db, sid, nid):
        row = db.execute('SELECT * FROM nvrs WHERE id=? AND school_id=?', (nid, sid)).fetchone()
        if row is None:
            raise NotFound('Регистратор не найден')
        return dict(row)

    def nvr_secret(self, sid, nid):
        """Full NVR record including the password: server-side use only (ISAPI calls)."""
        with self.connect() as db:
            return self._nvr(db, sid, nid)

    def worker_cameras(self, sid):
        """{camera_key: source URL} of enabled cameras whose source is configured in the panel (school token only)."""
        from nvr import rtsp_url, sdk_url  # local import: core stays importable without the helper module
        out = {}
        with self.connect() as db:
            for r in db.execute('SELECT c.camera_key,c.source_type,c.rtsp_url,c.nvr_channel,c.stream,n.host,n.rtsp_port,n.username,'
                                'n.password,n.http_port,n.sdk_port,n.decoder FROM cameras c LEFT JOIN nvrs n ON n.id=c.nvr_id '
                                # 'observe' cameras are included for the live view only: they have no schedule window,
                                # so the worker never runs recognition on them
                                'WHERE c.school_id=? AND c.enabled=1', (sid,)):
                if r['source_type'] == 'rtsp' and r['rtsp_url']:
                    out[r['camera_key']] = r['rtsp_url']
                elif r['source_type'] == 'nvr' and r['host'] and r['nvr_channel'] and r['decoder'] == 'sdk':
                    out[r['camera_key']] = sdk_url(r['host'], r['sdk_port'], r['http_port'], r['username'], r['password'],
                                                   r['nvr_channel'], r['stream'])
                elif r['source_type'] == 'nvr' and r['host'] and r['nvr_channel']:
                    out[r['camera_key']] = rtsp_url(r['host'], r['rtsp_port'], r['username'], r['password'],
                                                    r['nvr_channel'], r['stream'])
        return {'cameras': out}

    # ------------------------------------------------------------------ on-demand camera check (snapshot), memory only
    SNAPSHOT_TTL = timedelta(minutes=10)

    def request_snapshot(self, sid, cam_id, actor=None):
        with self.connect() as db:
            row = db.execute('SELECT camera_key FROM cameras WHERE id=? AND school_id=?', (cam_id, sid)).fetchone()
            if row is None:
                raise NotFound('Камера не найдена')
        with self._snap_lock:
            self._snap_requests[(sid, row['camera_key'])] = now_utc()
            self._snapshots.pop((sid, row['camera_key']), None)
        return {'requested': True}

    def pending_snapshot_requests(self, sid):
        cutoff = now_utc() - timedelta(minutes=2)
        with self._snap_lock:
            for k in [k for k, t in self._snap_requests.items() if t < cutoff]:
                del self._snap_requests[k]
            return sorted(key for (s, key) in self._snap_requests if s == sid)

    def store_snapshot(self, sid, payload, image=None):
        key = require_code(payload.get('camera_key'), 'camera_key')
        info = {k: payload[k] for k in ('width', 'height', 'faces', 'max_face', 'garbled', 'frames', 'seconds')
                if isinstance(payload.get(k), (int, float, bool))}
        info['error'] = str(payload.get('error') or '')[:300]
        if image is not None and sniff_image(image) != 'image/jpeg':
            raise InputError('Ожидается JPEG')
        with self._snap_lock:
            self._snap_requests.pop((sid, key), None)
            self._snapshots[(sid, key)] = {'at': now_utc(), 'image': image, 'info': info}
        return {'stored': True}

    def get_snapshot(self, sid, cam_id):
        with self.connect() as db:
            row = db.execute('SELECT camera_key FROM cameras WHERE id=? AND school_id=?', (cam_id, sid)).fetchone()
        if row is None:
            raise NotFound('Камера не найдена')
        with self._snap_lock:
            snap = self._snapshots.get((sid, row['camera_key']))
            waiting = (sid, row['camera_key']) in self._snap_requests
            if snap and now_utc() - snap['at'] > self.SNAPSHOT_TTL:
                self._snapshots.pop((sid, row['camera_key']), None)
                snap = None
        return snap, waiting

    # ------------------------------------------------------------------ NVR channel scan through the school's worker, memory only
    # The recorder sits in the school's LAN (e.g. 10.10.2.250): a cloud platform cannot reach it, the worker can.
    NVR_SCAN_TTL = timedelta(minutes=2)
    WORKER_ONLINE = timedelta(seconds=30)

    def worker_polled(self, sid, caps=()):
        with self._snap_lock:
            self._worker_polls[sid] = {'at': now_utc(), 'caps': set(caps)}

    def worker_status(self, sid):
        """'offline' | 'old' (online, but cannot scan recorders) | 'ready'."""
        with self._snap_lock:
            p = self._worker_polls.get(sid)
        if not p or now_utc() - p['at'] > self.WORKER_ONLINE:
            return 'offline'
        return 'ready' if 'nvr_scan' in p['caps'] else 'old'

    def request_nvr_scan(self, sid, nid):
        self.nvr_secret(sid, nid)  # NotFound for another school's recorder
        with self._snap_lock:
            self._nvr_jobs[(sid, nid)] = {'requested': now_utc(), 'result': None, 'at': None}
        return {'requested': True}

    def pending_nvr_scans(self, sid):
        """Recorders the panel is waiting for, with credentials: sent only to this school's worker token,
        which already receives the camera URLs with the same passwords."""
        cutoff = now_utc() - self.NVR_SCAN_TTL
        with self._snap_lock:
            ids = [nid for (s, nid), j in self._nvr_jobs.items() if s == sid and j['result'] is None and j['requested'] >= cutoff]
        out = []
        for nid in ids:
            try:
                rec = self.nvr_secret(sid, nid)
            except NotFound:
                continue
            out.append({'nvr_id': nid, 'host': rec['host'], 'http_port': rec['http_port'],
                        'username': rec['username'], 'password': rec['password']})
        return out

    def store_nvr_scan(self, sid, payload):
        nid = require_int(payload.get('nvr_id'), 'nvr_id', 1, 2**31)
        error = str(payload.get('error') or '')[:300]
        result = {'error': error}
        if not error:
            device = payload.get('device') if isinstance(payload.get('device'), dict) else {}
            chans = payload.get('channels') if isinstance(payload.get('channels'), list) else []
            result['device'] = {k: str(device.get(k) or '')[:120] for k in ('deviceName', 'model', 'serialNumber', 'firmwareVersion')}
            result['channels'] = [{'channel': int(c['channel']), 'name': str(c.get('name') or '')[:120],
                                   'ip': str(c.get('ip') or '')[:64], 'online': c.get('online') if isinstance(c.get('online'), bool) else None,
                                   'model': str(c.get('model') or '')[:120]}
                                  for c in chans[:256] if isinstance(c, dict) and isinstance(c.get('channel'), int) and 0 < c['channel'] < 1000]
            result['stream_encrypted'] = payload.get('stream_encrypted') is True
        with self._snap_lock:
            job = self._nvr_jobs.get((sid, nid))
            if job is None:
                return {'stored': False}
            job['result'], job['at'] = result, now_utc()
        return {'stored': True}

    def get_nvr_scan(self, sid, nid):
        """(result or None, waiting)."""
        with self._snap_lock:
            job = self._nvr_jobs.get((sid, nid))
            if job is None:
                return None, False
            if job['result'] is not None:
                return job['result'], False
            if now_utc() - job['requested'] > self.NVR_SCAN_TTL:
                del self._nvr_jobs[(sid, nid)]
                return None, False
            return None, True

    # ------------------------------------------------------------------ live view (1-2 fps through the school's AI worker), memory only
    def live_request(self, sid, cam_ids, size='small'):
        """A viewer keeps cameras live by calling this every ~10 s; the worker streams only while it is called."""
        if not isinstance(cam_ids, list) or not 1 <= len(cam_ids) <= 16:
            raise InputError('Выберите от 1 до 16 камер')
        size = 'large' if size == 'large' else 'small'
        ids = [require_int(c, 'Камера', 1, 2**31) for c in cam_ids]
        with self.connect() as db:
            rows = db.execute(f"SELECT id, camera_key FROM cameras WHERE school_id=? AND enabled=1 AND id IN ({','.join('?' * len(ids))})",
                              (sid, *ids)).fetchall()
        now = now_utc()
        out = []
        with self._snap_lock:
            for k in [k for k, v in self._live.items() if v['until'] < now]:
                del self._live[k]
            for r in rows:
                key = (sid, r['camera_key'])
                self._live[key] = {'until': now + LIVE_TTL, 'size': size}  # the latest viewer request decides the size
                frame = self._live_frames.get(key)
                out.append({'id': r['id'], 'has_frame': bool(frame and now - frame['at'] <= LIVE_FRAME_TTL)})
        return {'cameras': out}

    def live_requests(self, sid):
        """{camera_key: 'small'|'large'} the worker must stream now."""
        now = now_utc()
        with self._snap_lock:
            return {key: v['size'] for (s, key), v in self._live.items() if s == sid and v['until'] >= now}

    def store_live_frame(self, sid, camera_key, image):
        key = require_code(camera_key, 'camera_key')
        if not image or len(image) > MAX_LIVE_FRAME or sniff_image(image) != 'image/jpeg':
            raise InputError('Ожидается JPEG до 1 МБ')
        now = now_utc()
        with self._snap_lock:
            watching = (sid, key) in self._live and self._live[(sid, key)]['until'] >= now
            if watching:
                self._live_frames[(sid, key)] = {'at': now, 'image': image}
            else:
                self._live_frames.pop((sid, key), None)
        return {'continue': watching}

    def live_frame(self, sid, cam_id):
        with self.connect() as db:
            row = db.execute('SELECT camera_key FROM cameras WHERE id=? AND school_id=?', (cam_id, sid)).fetchone()
        if row is None:
            raise NotFound('Камера не найдена')
        with self._snap_lock:
            frame = self._live_frames.get((sid, row['camera_key']))
            if frame and now_utc() - frame['at'] > LIVE_FRAME_TTL:
                self._live_frames.pop((sid, row['camera_key']), None)
                frame = None
        return frame

    def delete_camera(self, sid, cam_id, actor=None):
        with self.connect() as db:
            row = db.execute('SELECT camera_key FROM cameras WHERE id=? AND school_id=?', (cam_id, sid)).fetchone()
            if row is None:
                raise NotFound('Камера не найдена')
            db.execute('DELETE FROM cameras WHERE id=?', (cam_id,))
            self._audit(db, actor, sid, 'camera.delete', row['camera_key'])
        return {'deleted': True}

    def heartbeat(self, sid, payload):
        key = require_code(payload.get('camera_key'), 'camera_key')
        ok = payload.get('ok') is True
        idle = payload.get('idle') is True  # worker sleeps outside lesson time: alive, but not watching
        stats = {k: payload[k] for k in ('frames', 'faces', 'matches', 'small_faces', 'gallery', 'fps', 'width', 'height',
                                         'max_face', 'garbled')
                 if isinstance(payload.get(k), (int, float)) and not isinstance(payload.get(k), bool)}
        if idle:
            stats['idle'] = 1
        error = str(payload.get('error') or '')[:200]
        now = now_utc()
        with self.connect() as db:
            cam = db.execute('SELECT id FROM cameras WHERE camera_key=? AND school_id=?', (key, sid)).fetchone()
            if cam is None:
                raise InputError('Неизвестная камера; сначала добавьте её в панели')
            db.execute('UPDATE cameras SET last_seen_at=?,last_ok=?,last_stats=?,last_error=? WHERE id=?',
                       (iso(now), int(ok), json.dumps(stats)[:400], error, cam['id']))
            if ok and not idle:
                db.execute('INSERT OR IGNORE INTO camera_uptime(camera_id,minute) VALUES(?,?)', (cam['id'], minute_key(now)))
        return {'ok': True}

    def worker_schedule(self, sid, day=None):
        """When each camera must be watched today (UTC ISO windows), so workers run unattended
        and only spend CPU during lessons (classroom) or arrival/leaving time (entry/exit)."""
        d = parse_day(day) if day else datetime.now(TZ).date()
        with self.connect() as db:
            school = self._school(db, sid)
            cameras = [dict(r) for r in db.execute('SELECT id,camera_key,kind FROM cameras WHERE school_id=?', (sid,))]
            lessons = [dict(r) for r in db.execute('SELECT camera_id,start_time,end_time FROM lessons WHERE school_id=? AND weekday=?',
                                                   (sid, d.isoweekday()))]
            has_staff = db.execute("SELECT 1 FROM students s JOIN classes c ON c.id=s.class_id "
                                   "WHERE s.school_id=? AND c.kind='staff' LIMIT 1", (sid,)).fetchone() is not None

        def at(hhmm):
            return datetime.combine(d, dtime.fromisoformat(hhmm), TZ)

        first = min((at(l['start_time']) for l in lessons), default=None)
        last = max((at(l['end_time']) for l in lessons), default=None)
        staff_day = None
        if has_staff and str(d.isoweekday()) in school['staff_workdays'].split(','):
            staff_day = (at(school['staff_start']), at(school['staff_end']))
        windows = {}
        for cam in cameras:
            spans = []
            if cam['kind'] == 'classroom':
                spans = [(at(l['start_time']) - timedelta(minutes=PRE_LESSON_MINUTES), at(l['end_time']))
                         for l in lessons if l['camera_id'] == cam['id']]
            elif cam['kind'] == 'entry':
                if first:
                    spans.append((first - ENTRY_WINDOW_BEFORE, last + ENTRY_WINDOW_AFTER))
                if staff_day:  # staff arrive and leave through the same gate: cover the whole working day
                    spans.append((staff_day[0] - ENTRY_WINDOW_BEFORE, staff_day[1] + ENTRY_WINDOW_BEFORE))
            elif cam['kind'] == 'exit':
                if first:
                    spans.append((first, last + ENTRY_WINDOW_BEFORE))
                if staff_day:
                    spans.append((staff_day[0] - ENTRY_WINDOW_BEFORE, staff_day[1] + ENTRY_WINDOW_BEFORE))
            merged = []
            for a, b in sorted(spans):
                if merged and a <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], b)
                else:
                    merged.append([a, b])
            windows[cam['camera_key']] = [[iso(a), iso(b)] for a, b in merged]
        return {'date': d.isoformat(), 'windows': windows}

    # ------------------------------------------------------------------ lessons (schedule)
    def list_lessons(self, sid, class_id=None):
        query = ('SELECT l.id,l.class_id,c.name AS class_name,l.weekday,l.start_time,l.end_time,l.subject,l.teacher,'
                 'l.camera_id,ca.name AS camera_name,ca.room AS room FROM lessons l JOIN classes c ON c.id=l.class_id '
                 'LEFT JOIN cameras ca ON ca.id=l.camera_id WHERE l.school_id=?')
        with self.connect() as db:
            if class_id is None:
                rows = db.execute(query + ' ORDER BY l.weekday,l.start_time,c.name', (sid,))
            else:
                rows = db.execute(query + ' AND l.class_id=? ORDER BY l.weekday,l.start_time', (sid, class_id))
            return [dict(r) for r in rows]

    def create_lesson(self, sid, payload, actor=None):
        class_id = require_int(payload.get('class_id'), 'Класс', 1, 2**31)
        weekday = require_int(payload.get('weekday'), 'День недели', 1, 7)
        start = require_hhmm(payload.get('start_time'), 'Начало')
        end = require_hhmm(payload.get('end_time'), 'Конец')
        if end <= start:
            raise InputError('Конец урока должен быть позже начала')
        subject = require_text(payload.get('subject'), 'Предмет', 80)
        teacher = require_text(payload.get('teacher', ''), 'Учитель', 120, allow_empty=True)
        camera_id = payload.get('camera_id')
        with self.connect() as db:
            self._class(db, sid, class_id)
            if camera_id in (None, '', 0):
                camera_id = None
            else:
                camera_id = require_int(camera_id, 'Камера', 1, 2**31)
                if db.execute('SELECT 1 FROM cameras WHERE id=? AND school_id=?', (camera_id, sid)).fetchone() is None:
                    raise NotFound('Камера не найдена')
            clash = db.execute('SELECT subject,start_time,end_time FROM lessons WHERE school_id=? AND class_id=? AND weekday=? '
                               'AND start_time<? AND end_time>?', (sid, class_id, weekday, end, start)).fetchone()
            if clash:
                raise InputError(f"Пересекается с уроком «{clash['subject']}» {clash['start_time']}-{clash['end_time']}")
            cur = db.execute('INSERT INTO lessons(school_id,class_id,weekday,start_time,end_time,subject,teacher,camera_id,created_at) '
                             'VALUES(?,?,?,?,?,?,?,?,?)', (sid, class_id, weekday, start, end, subject, teacher, camera_id, iso(now_utc())))
            self._audit(db, actor, sid, 'lesson.create', f'class={class_id} d{weekday} {start}-{end} {subject}')
            return {'id': cur.lastrowid}

    def delete_lesson(self, sid, lid, actor=None):
        with self.connect() as db:
            cur = db.execute('DELETE FROM lessons WHERE id=? AND school_id=?', (lid, sid))
            if not cur.rowcount:
                raise NotFound('Урок не найден')
            self._audit(db, actor, sid, 'lesson.delete', str(lid))
        return {'deleted': True}

    # ------------------------------------------------------------------ events
    def ingest(self, sid, payload):
        """Store a device/worker event for school ``sid``.

        * access_granted from an entry/exit device with card/device_face -> verified.
        * face_match from the AI worker -> verified above the school's auto threshold,
          'pending' review between review and auto thresholds, dropped below.
        * motion/device_event/access_denied never identify a person.
        """
        camera_key = require_code(payload.get('camera_key'), 'camera_key')
        event_uid = require_code(payload.get('event_uid'), 'event_uid')
        event_type = payload.get('event_type')
        if event_type not in EVENT_TYPES:
            raise InputError('Unsupported event_type')
        method = payload.get('verification_method', 'none')
        if method not in METHODS:
            raise InputError('Unsupported verification_method')
        dt = parse_time(payload.get('observed_at'))
        local_day = dt.astimezone(TZ).date().isoformat()
        with self.connect() as db:
            school = self._school(db, sid)
            camera = db.execute('SELECT * FROM cameras WHERE camera_key=? AND school_id=?', (camera_key, sid)).fetchone()
            if camera is None:
                raise InputError('Unknown camera_key; register camera first')
            verified = False
            review = 'none'
            confidence = None
            second = None
            live = None
            student_id = None
            if event_type == 'access_granted' and method in ('card', 'device_face') and camera['kind'] in ('entry', 'exit'):
                verified, review = True, 'auto'
            elif event_type == 'face_match':
                if method != 'ai_face' or camera['kind'] == 'observe':
                    raise InputError('face_match requires verification_method=ai_face and a non-observe camera')
                confidence = require_float(payload.get('confidence'), 'confidence', 0.0, 1.0)
                if payload.get('second_score') is not None:
                    second = require_float(payload.get('second_score'), 'second_score', 0.0, 1.0)
                if confidence < school['face_review_threshold']:
                    return {'stored': False, 'reason': 'below_review_threshold'}
                if second is not None and second < SECOND_MODEL_REJECT:
                    return {'stored': False, 'reason': 'second_model_reject'}
                if payload.get('liveness') is not None:
                    live = require_float(payload.get('liveness'), 'liveness', 0.0, 1.0)
                if confidence >= school['face_auto_threshold'] or (second is not None and second >= SECOND_MODEL_ACCEPT):
                    verified, review = True, 'auto'
                else:
                    review = 'pending'
                if live is not None and live < LIVENESS_SUSPECT:
                    verified, review = False, 'pending'  # possible photo or phone screen: never auto-mark
            if event_type in ('access_granted', 'face_match') and (verified or review == 'pending'):
                code = require_code(payload.get('person_code'), 'person_code')
                st = db.execute('SELECT id FROM students WHERE code=? AND school_id=?', (code, sid)).fetchone()
                if st is None:
                    raise InputError('Unknown person_code; enrollment is required')
                student_id = st['id']
            else:
                method = 'none'
            try:
                cur = db.execute('INSERT INTO events(school_id,event_uid,camera_id,student_id,event_type,verification_method,confidence,'
                                 'second_score,liveness,review_status,verified,occurred_at,local_day,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                                 (sid, event_uid, camera['id'], student_id, event_type, method, confidence, second, live, review,
                                  int(verified), iso(dt), local_day, iso(now_utc())))
            except sqlite3.IntegrityError:
                return {'stored': False, 'duplicate': True, 'verified': False}
        return {'stored': True, 'duplicate': False, 'id': cur.lastrowid, 'verified': verified,
                'review_status': review, 'local_day': local_day}

    def list_events(self, sid, day, limit=300):
        parse_day(day)
        with self.connect() as db:
            return [dict(r) for r in db.execute(
                '''SELECT e.id,e.event_type,e.verification_method,e.confidence,e.second_score,e.liveness,e.review_status,e.verified,e.occurred_at,
                   s.code AS student_code,s.full_name,cl.name AS class_name,c.name AS camera_name,c.room,c.kind AS camera_kind
                   FROM events e JOIN cameras c ON c.id=e.camera_id LEFT JOIN students s ON s.id=e.student_id
                   LEFT JOIN classes cl ON cl.id=s.class_id
                   WHERE e.school_id=? AND e.local_day=? ORDER BY e.occurred_at DESC LIMIT ?''', (sid, day, limit))]

    def list_reviews(self, sid, limit=200):
        with self.connect() as db:
            rows = [dict(r) for r in db.execute(
                '''SELECT e.id,e.confidence,e.second_score,e.liveness,e.occurred_at,e.local_day,s.id AS student_id,s.code AS student_code,s.full_name,
                   cl.name AS class_name,c.name AS camera_name,c.room
                   FROM events e JOIN cameras c ON c.id=e.camera_id JOIN students s ON s.id=e.student_id
                   JOIN classes cl ON cl.id=s.class_id
                   WHERE e.school_id=? AND e.review_status='pending' ORDER BY e.occurred_at DESC LIMIT ?''', (sid, limit))]
            for r in rows:
                photo = db.execute("SELECT id FROM photos WHERE student_id=? ORDER BY face_status='ok' DESC, id LIMIT 1",
                                   (r['student_id'],)).fetchone()
                r['photo_id'] = photo['id'] if photo else None
            return rows

    def review_event(self, sid, eid, decision, actor=None):
        if decision not in ('confirm', 'reject'):
            raise InputError('decision: confirm или reject')
        with self.connect() as db:
            row = db.execute("SELECT id FROM events WHERE id=? AND school_id=? AND review_status='pending'", (eid, sid)).fetchone()
            if row is None:
                raise NotFound('Событие не найдено или уже проверено')
            db.execute('UPDATE events SET review_status=?,verified=?,reviewed_by=? WHERE id=?',
                       ('confirmed' if decision == 'confirm' else 'rejected', int(decision == 'confirm'), (actor or {}).get('id'), eid))
            self._audit(db, actor, sid, 'review.' + decision, str(eid))
        return {'ok': True}

    # ------------------------------------------------------------------ manual marks
    def set_mark(self, sid, payload, actor=None):
        student_id = require_int(payload.get('student_id'), 'Ученик', 1, 2**31)
        lesson_id = require_int(payload.get('lesson_id'), 'Урок', 1, 2**31)
        day = parse_day(payload.get('day'))
        status = payload.get('status')
        note = require_text(payload.get('note', ''), 'Комментарий', 200, allow_empty=True)
        with self.connect() as db:
            st = self._student(db, sid, student_id)
            lesson = db.execute('SELECT * FROM lessons WHERE id=? AND school_id=?', (lesson_id, sid)).fetchone()
            if lesson is None:
                raise NotFound('Урок не найден')
            if lesson['class_id'] != st['class_id']:
                raise InputError('Ученик не относится к классу этого урока')
            if lesson['weekday'] != day.isoweekday():
                raise InputError('Этот урок не проходит в выбранный день')
            if day > datetime.now(TZ).date():
                raise InputError('Нельзя отмечать будущие даты')
            if status == 'clear':
                db.execute('DELETE FROM marks WHERE student_id=? AND lesson_id=? AND day=?', (student_id, lesson_id, day.isoformat()))
            elif status in MARK_STATUSES:
                db.execute('INSERT INTO marks(school_id,student_id,lesson_id,day,status,note,set_by,set_at) VALUES(?,?,?,?,?,?,?,?) '
                           'ON CONFLICT(student_id,lesson_id,day) DO UPDATE SET status=excluded.status,note=excluded.note,'
                           'set_by=excluded.set_by,set_at=excluded.set_at',
                           (sid, student_id, lesson_id, day.isoformat(), status, note, (actor or {}).get('id'), iso(now_utc())))
            else:
                raise InputError('Статус: present, late, absent, excused или clear')
            self._audit(db, actor, sid, 'mark.set', f"{st['code']} lesson={lesson_id} {day} {status}")
        return {'ok': True}

    # ------------------------------------------------------------------ attendance engine
    def _coverage(self, db, camera_id, start, end):
        minutes = max(1, int((end - start).total_seconds() // 60))
        count = db.execute('SELECT COUNT(*) FROM camera_uptime WHERE camera_id=? AND minute>=? AND minute<?',
                           (camera_id, minute_key(start), minute_key(end))).fetchone()[0]
        return min(1.0, count / minutes)

    def attendance(self, sid, class_id, day, now=None):
        """Per-lesson attendance grid for one class and day.

        Priority: manual mark > AI/ACS evidence > camera-health-aware automatic decision.
        * seen with high confidence, or >= AGGREGATE_PENDING_HITS medium-confidence sightings
          in the lesson window -> present / late (fully automatic);
        * a single medium-confidence sighting -> needs_review;
        * camera verifiably worked (coverage >= MIN_CAMERA_COVERAGE) but child never seen
          -> 'absent' when the school's auto_absent is on, otherwise 'not_seen';
        * camera offline / no evidence source -> 'no_data': the system cannot know, so it never
          guesses (a broken camera must not turn a whole class "absent").
        """
        d = parse_day(day)
        now = now or now_utc()
        with self.connect() as db:
            school = self._school(db, sid)
            cls = self._class(db, sid, class_id)
            students = [dict(r) for r in db.execute('SELECT id,code,full_name FROM students WHERE school_id=? AND class_id=? '
                                                    'ORDER BY full_name', (sid, class_id))]
            lessons = [dict(r) for r in db.execute(
                'SELECT l.id,l.start_time,l.end_time,l.subject,l.teacher,l.camera_id,c.name AS camera_name,c.room '
                'FROM lessons l LEFT JOIN cameras c ON c.id=l.camera_id '
                'WHERE l.school_id=? AND l.class_id=? AND l.weekday=? ORDER BY l.start_time', (sid, class_id, d.isoweekday()))]
            events = db.execute(
                'SELECT e.student_id,e.camera_id,e.occurred_at,e.verified,e.review_status,c.kind FROM events e '
                'JOIN cameras c ON c.id=e.camera_id JOIN students s ON s.id=e.student_id '
                'WHERE e.school_id=? AND e.local_day=? AND s.class_id=?', (sid, d.isoformat(), class_id)).fetchall()
            marks = {(m['student_id'], m['lesson_id']): dict(m) for m in db.execute(
                'SELECT m.student_id,m.lesson_id,m.status,m.note,u.full_name AS set_by_name FROM marks m '
                'LEFT JOIN users u ON u.id=m.set_by JOIN students s ON s.id=m.student_id '
                'WHERE m.school_id=? AND m.day=? AND s.class_id=?', (sid, d.isoformat(), class_id))}
            has_entry_devices = db.execute("SELECT COUNT(*) FROM cameras WHERE school_id=? AND kind='entry'", (sid,)).fetchone()[0] > 0
            # entry devices (turnstiles) send no heartbeat: treat them as working if they reported anyone that day
            entry_worked = db.execute("SELECT COUNT(*) FROM events e JOIN cameras c ON c.id=e.camera_id WHERE e.school_id=? "
                                      "AND e.local_day=? AND c.kind='entry' AND e.verified=1", (sid, d.isoformat())).fetchone()[0] > 0
            auto_absent = bool(school['auto_absent'])
            grace = timedelta(minutes=school['late_grace_min'])
            for lesson in lessons:
                start = datetime.combine(d, dtime.fromisoformat(lesson['start_time']), TZ)
                end = datetime.combine(d, dtime.fromisoformat(lesson['end_time']), TZ)
                lesson['_start'], lesson['_end'] = start, end
                lesson['state'] = 'upcoming' if now < start else ('in_progress' if now < end else 'finished')
                lesson['coverage'] = None
                if lesson['camera_id'] and now >= start:
                    lesson['coverage'] = round(self._coverage(db, lesson['camera_id'], start, min(now, end)), 2)

        by_student = {}
        entry_first = {}
        for e in events:
            t = from_iso(e['occurred_at'])
            by_student.setdefault(e['student_id'], []).append((e['camera_id'], t, e['verified'], e['review_status']))
            if e['verified'] and e['kind'] == 'entry':
                if e['student_id'] not in entry_first or t < entry_first[e['student_id']]:
                    entry_first[e['student_id']] = t

        def cell(lesson, student):
            mark = marks.get((student['id'], lesson['id']))
            if mark:
                return {'status': mark['status'], 'source': 'manual', 'note': mark['note'], 'by': mark['set_by_name']}
            start, end = lesson['_start'], lesson['_end']
            if now < start:
                return {'status': 'upcoming', 'source': None}
            evs = by_student.get(student['id'], [])
            if lesson['camera_id']:
                window = start - timedelta(minutes=PRE_LESSON_MINUTES)
                in_window = [(t, ok, rs) for cam, t, ok, rs in evs if cam == lesson['camera_id'] and window <= t <= end]
                seen = [t for t, ok, _ in in_window if ok]
                pending = [t for t, _, rs in in_window if rs == 'pending']
                if not seen and len(pending) >= AGGREGATE_PENDING_HITS:
                    seen = pending  # repeated medium-confidence sightings of the same child -> accept automatically
                if seen:
                    first = min(seen)
                    return {'status': 'present' if first <= start + grace else 'late', 'source': 'ai', 'first_seen': iso(first)}
                if pending:
                    return {'status': 'needs_review', 'source': 'ai'}
                if now < end:
                    return {'status': 'in_progress', 'source': None}
                if (lesson['coverage'] or 0) >= MIN_CAMERA_COVERAGE:
                    return {'status': 'absent' if auto_absent else 'not_seen', 'source': 'ai'}
                return {'status': 'no_data', 'source': None}
            first_in = entry_first.get(student['id'])
            if first_in and first_in <= start + grace:
                return {'status': 'present', 'source': 'entry', 'first_seen': iso(first_in)}
            if first_in and first_in <= end:
                return {'status': 'late', 'source': 'entry', 'first_seen': iso(first_in)}
            if now < end:
                return {'status': 'in_progress', 'source': None}
            if has_entry_devices and entry_worked:
                return {'status': 'absent' if auto_absent else 'not_seen', 'source': 'entry'}
            return {'status': 'no_data', 'source': None}

        rows = []
        for st in students:
            rows.append({'student': st, 'cells': {str(l['id']): cell(l, st) for l in lessons}})
        out_lessons = []
        for l in lessons:
            counts = {}
            for r in rows:
                s = r['cells'][str(l['id'])]['status']
                counts[s] = counts.get(s, 0) + 1
            out_lessons.append({k: v for k, v in l.items() if not k.startswith('_')} | {'counts': counts})
        return {'date': d.isoformat(), 'weekday': d.isoweekday(), 'timezone': TZ_NAME,
                'class': cls, 'late_grace_min': school['late_grace_min'],
                'lessons': out_lessons, 'rows': rows}

    def overview(self, sid, day=None, now=None):
        day = day or local_today()
        d = parse_day(day)
        now = now or now_utc()
        with self.connect() as db:
            school = self._school(db, sid)
            pupils = "SELECT s.id FROM students s JOIN classes c ON c.id=s.class_id WHERE s.school_id=? AND c.kind='class'"
            total = db.execute(f'SELECT COUNT(*) FROM ({pupils})', (sid,)).fetchone()[0]
            seen = db.execute(f'''SELECT COUNT(*) FROM (
                    SELECT student_id FROM events WHERE school_id=? AND local_day=? AND verified=1 AND student_id IN ({pupils})
                    UNION SELECT student_id FROM marks WHERE school_id=? AND day=? AND status IN ('present','late'))''',
                              (sid, day, sid, sid, day)).fetchone()[0]
            pending = db.execute("SELECT COUNT(*) FROM events WHERE school_id=? AND review_status='pending'", (sid,)).fetchone()[0]
            ai_ready = db.execute(f"SELECT COUNT(DISTINCT student_id) FROM photos WHERE school_id=? AND face_status='ok' "
                                  f'AND student_id IN ({pupils})', (sid, sid)).fetchone()[0]
            no_photo = db.execute(f'SELECT COUNT(*) FROM ({pupils}) s WHERE NOT EXISTS '
                                  '(SELECT 1 FROM photos p WHERE p.student_id=s.id)', (sid,)).fetchone()[0]
            lessons = [dict(r) for r in db.execute(
                'SELECT l.id,l.class_id,c.name AS class_name,l.start_time,l.end_time,l.subject,l.teacher,l.camera_id,'
                'ca.name AS camera_name,ca.room FROM lessons l JOIN classes c ON c.id=l.class_id '
                'LEFT JOIN cameras ca ON ca.id=l.camera_id WHERE l.school_id=? AND l.weekday=? ORDER BY l.start_time,c.name',
                (sid, d.isoweekday()))]
        cameras = self.list_cameras(sid)
        cam_online = {c['id']: c['online'] for c in cameras}
        for l in lessons:
            start = datetime.combine(d, dtime.fromisoformat(l['start_time']), TZ)
            end = datetime.combine(d, dtime.fromisoformat(l['end_time']), TZ)
            l['state'] = 'upcoming' if now < start else ('in_progress' if now < end else 'finished')
            l['camera_online'] = cam_online.get(l['camera_id']) if l['camera_id'] else None
        events = self.list_events(sid, day, limit=12)
        return {'school': school, 'date': day, 'timezone': TZ_NAME,
                'stats': {'students': total, 'seen_today': seen, 'not_seen': max(0, total - seen),
                          'pending_reviews': pending, 'ai_ready': ai_ready, 'no_photo': no_photo,
                          'cameras': len(cameras), 'cameras_online': sum(c['online'] for c in cameras),
                          'lessons_today': len(lessons)},
                'lessons': lessons, 'cameras': cameras, 'events': events}

    # ------------------------------------------------------------------ staff: teachers & employees seen by gate (KPP) cameras
    # Staff are stored as people of a hidden 'staff' group, so photos, the AI worker, self-learning and the
    # review queue work for them unchanged; everything student-facing filters that group out.
    STAFF_STATUS_TEXT = {'present': 'пришёл вовремя', 'late': 'опоздал', 'absent': 'отсутствует', 'excused': 'уважительная причина',
                         'not_seen': 'ещё не пришёл', 'no_data': 'нет данных (камеры КПП не работали)', 'needs_review': 'требует проверки',
                         'upcoming': 'рабочий день не начался', 'day_off': 'выходной'}

    def _staff_group(self, db, sid, create=False):
        row = db.execute("SELECT id FROM classes WHERE school_id=? AND kind='staff'", (sid,)).fetchone()
        if row is not None:
            return row['id']
        if not create:
            return None
        name, n = STAFF_CLASS_NAME, 1
        while db.execute('SELECT 1 FROM classes WHERE school_id=? AND name=?', (sid, name)).fetchone():
            n += 1
            name = f'{STAFF_CLASS_NAME} ({n})'
        return db.execute("INSERT INTO classes(school_id,name,kind,created_at) VALUES(?,?,'staff',?)",
                          (sid, name, iso(now_utc()))).lastrowid

    def _staff_member(self, db, sid, pid):
        row = db.execute("SELECT s.* FROM students s JOIN classes c ON c.id=s.class_id "
                         "WHERE s.id=? AND s.school_id=? AND c.kind='staff'", (pid, sid)).fetchone()
        if row is None:
            raise NotFound('Сотрудник не найден')
        return dict(row)

    def _staff_rows(self, db, sid):
        return [dict(r) for r in db.execute(
            "SELECT s.id,s.code,s.full_name,s.position,s.phone,s.consent_at,"
            "(SELECT COUNT(*) FROM tg_people t WHERE t.student_id=s.id AND t.active=1) AS telegram "
            "FROM students s JOIN classes c ON c.id=s.class_id "
            "WHERE s.school_id=? AND c.kind='staff' ORDER BY s.full_name", (sid,))]

    def list_staff(self, sid):
        with self.connect() as db:
            self._school(db, sid)
            rows = self._staff_rows(db, sid)
            photos = {}
            for p in db.execute("SELECT p.id,p.student_id,p.face_status,p.source FROM photos p JOIN students s ON s.id=p.student_id "
                                "JOIN classes c ON c.id=s.class_id WHERE p.school_id=? AND c.kind='staff' ORDER BY p.id", (sid,)):
                photos.setdefault(p['student_id'], []).append({'id': p['id'], 'face_status': p['face_status'], 'source': p['source']})
        for r in rows:
            r['photos'] = photos.get(r['id'], [])
            r['ai_ready'] = any(p['face_status'] == 'ok' for p in r['photos'])
        return rows

    def create_staff(self, sid, payload, actor=None):
        full_name = require_text(payload.get('full_name'), 'ФИО', 120)
        position = require_text(payload.get('position', ''), 'Должность', 80, allow_empty=True)
        phone = normalize_phone(payload.get('phone', ''))
        if payload.get('consent_confirmed') is not True:
            raise InputError('Требуется письменное согласие сотрудника на обработку фото')
        code = payload.get('code')
        with self.connect() as db:
            self._school(db, sid)
            if code in (None, ''):
                n = db.execute('SELECT COUNT(*) FROM students WHERE school_id=?', (sid,)).fetchone()[0]
                while True:
                    n += 1
                    code = f'T{sid}-{n:04d}'
                    if db.execute('SELECT 1 FROM students WHERE school_id=? AND code=?', (sid, code)).fetchone() is None:
                        break
            code = require_code(code, 'Код сотрудника')
            group = self._staff_group(db, sid, create=True)
            try:
                cur = db.execute('INSERT INTO students(school_id,class_id,code,full_name,position,phone,consent_at,created_at) '
                                 'VALUES(?,?,?,?,?,?,?,?)', (sid, group, code, full_name, position, phone, iso(now_utc()), iso(now_utc())))
            except sqlite3.IntegrityError:
                raise InputError('Этот код уже занят (ученик или сотрудник)') from None
            self._audit(db, actor, sid, 'staff.create', code)
            return {'id': cur.lastrowid, 'code': code, 'full_name': full_name, 'position': position, 'phone': phone}

    def update_staff(self, sid, pid, payload, actor=None):
        with self.connect() as db:
            member = self._staff_member(db, sid, pid)
            if 'full_name' in payload:
                db.execute('UPDATE students SET full_name=? WHERE id=?', (require_text(payload['full_name'], 'ФИО', 120), pid))
            if 'position' in payload:
                db.execute('UPDATE students SET position=? WHERE id=?',
                           (require_text(payload['position'], 'Должность', 80, allow_empty=True), pid))
            if 'phone' in payload:
                phone = normalize_phone(payload['phone'])
                if phone_key(phone) != phone_key(member['phone']):  # a new number: links made via the old one end
                    db.execute("UPDATE tg_people SET active=0 WHERE student_id=? AND via='phone'", (pid,))
                db.execute('UPDATE students SET phone=? WHERE id=?', (phone, pid))
            self._audit(db, actor, sid, 'staff.update', member['code'])
        return {'updated': True}

    def delete_staff(self, sid, pid, actor=None):
        with self.connect() as db:
            self._staff_member(db, sid, pid)
        return self.delete_student(sid, pid, actor)

    def set_staff_mark(self, sid, payload, actor=None):
        pid = require_int(payload.get('staff_id'), 'Сотрудник', 1, 2**31)
        day = parse_day(payload.get('day'))
        status = payload.get('status')
        note = require_text(payload.get('note', ''), 'Комментарий', 200, allow_empty=True)
        if day > datetime.now(TZ).date():
            raise InputError('Нельзя отмечать будущие даты')
        with self.connect() as db:
            member = self._staff_member(db, sid, pid)
            if status == 'clear':
                db.execute('DELETE FROM staff_marks WHERE student_id=? AND day=?', (pid, day.isoformat()))
            elif status in STAFF_STATUSES:
                db.execute('INSERT INTO staff_marks(school_id,student_id,day,status,note,set_by,set_at) VALUES(?,?,?,?,?,?,?) '
                           'ON CONFLICT(student_id,day) DO UPDATE SET status=excluded.status,note=excluded.note,'
                           'set_by=excluded.set_by,set_at=excluded.set_at',
                           (sid, pid, day.isoformat(), status, note, (actor or {}).get('id'), iso(now_utc())))
            else:
                raise InputError('Статус: present, late, absent, excused или clear')
            self._audit(db, actor, sid, 'staff.mark', f"{member['code']} {day} {status}")
        return {'ok': True}

    def staff_attendance(self, sid, day, now=None):
        """Arrival / last sighting of every staff member for one day.

        Any camera counts as evidence (gate cameras first of all, but a teacher seen by a classroom camera is
        certainly at school). Like the student journal, the system never guesses: 'absent' is set only when
        the gate (entry/exit) cameras demonstrably worked that day; otherwise 'no_data'."""
        d = parse_day(day)
        now = now or now_utc()
        with self.connect() as db:
            school = self._school(db, sid)
            people = self._staff_rows(db, sid)
            events = db.execute(
                "SELECT e.student_id,e.occurred_at,e.verified,c.name AS camera_name,c.kind FROM events e "
                "JOIN cameras c ON c.id=e.camera_id JOIN students s ON s.id=e.student_id JOIN classes cl ON cl.id=s.class_id "
                "WHERE e.school_id=? AND e.local_day=? AND cl.kind='staff' AND (e.verified=1 OR e.review_status='pending') "
                "ORDER BY e.occurred_at", (sid, d.isoformat())).fetchall()
            marks = {m['student_id']: dict(m) for m in db.execute(
                'SELECT m.student_id,m.status,m.note,u.full_name AS set_by_name FROM staff_marks m '
                'LEFT JOIN users u ON u.id=m.set_by WHERE m.school_id=? AND m.day=?', (sid, d.isoformat()))}
            gate = [r['id'] for r in db.execute("SELECT id FROM cameras WHERE school_id=? AND kind IN ('entry','exit')", (sid,))]
            day_start = datetime.combine(d, dtime(0, 0), TZ)
            gate_q = ','.join('?' * len(gate))
            gate_worked = bool(gate) and (
                db.execute(f'SELECT 1 FROM camera_uptime WHERE camera_id IN ({gate_q}) AND minute>=? AND minute<? LIMIT 1',
                           (*gate, minute_key(day_start), minute_key(day_start + timedelta(days=1)))).fetchone() is not None
                or db.execute(f'SELECT 1 FROM events WHERE camera_id IN ({gate_q}) AND local_day=? AND verified=1 LIMIT 1',
                              (*gate, d.isoformat())).fetchone() is not None)
        start = datetime.combine(d, dtime.fromisoformat(school['staff_start']), TZ)
        end = datetime.combine(d, dtime.fromisoformat(school['staff_end']), TZ)
        grace = timedelta(minutes=school['staff_grace_min'])
        workday = str(d.isoweekday()) in school['staff_workdays'].split(',')
        by_person = {}
        for e in events:
            by_person.setdefault(e['student_id'], []).append(e)

        rows, counts = [], {}
        for p in people:
            evs = by_person.get(p['id'], [])
            confirmed = [e for e in evs if e['verified']]
            pending = [e for e in evs if not e['verified']]
            seen = confirmed or (pending if len(pending) >= AGGREGATE_PENDING_HITS else [])
            row = {'person': p, 'source': None, 'first_seen': None, 'first_camera': None, 'last_seen': None,
                   'last_camera': None, 'sightings': len(seen), 'left_early': False}
            if seen:
                first, last = seen[0], seen[-1]
                row.update(first_seen=first['occurred_at'], first_camera=first['camera_name'],
                           last_seen=last['occurred_at'], last_camera=last['camera_name'])
                last_t = from_iso(last['occurred_at'])
                row['left_early'] = (workday and now >= end and last['kind'] == 'exit' and last_t < end - grace)
            mark = marks.get(p['id'])
            if mark:
                row.update(status=mark['status'], source='manual', note=mark['note'], by=mark['set_by_name'])
            elif seen:
                late = workday and from_iso(seen[0]['occurred_at']) > start + grace
                row.update(status='late' if late else 'present', source='camera')
            elif pending:
                row['status'] = 'needs_review'
            elif not workday:
                row['status'] = 'day_off'
            elif now < start + grace:
                row['status'] = 'upcoming'
            elif not gate_worked:
                row['status'] = 'no_data'
            else:
                row['status'] = 'not_seen' if now < end else 'absent'
            counts[row['status']] = counts.get(row['status'], 0) + 1
            rows.append(row)
        return {'date': d.isoformat(), 'weekday': d.isoweekday(), 'workday': workday, 'timezone': TZ_NAME,
                'staff_start': school['staff_start'], 'staff_end': school['staff_end'], 'staff_grace_min': school['staff_grace_min'],
                'staff_workdays': school['staff_workdays'], 'gate_cameras': len(gate), 'gate_worked': gate_worked,
                'counts': counts, 'rows': rows}

    def export_staff(self, sid, date_from, date_to):
        d1, d2 = parse_day(date_from), parse_day(date_to)
        if d2 < d1 or (d2 - d1).days > 62:
            raise InputError('Период: не более 62 дней, «с» не позже «по»')

        def hhmm(v):
            return from_iso(v).astimezone(TZ).strftime('%H:%M') if v else ''
        rows = []
        d = d1
        while d <= d2:
            report = self.staff_attendance(sid, d.isoformat())
            for r in report['rows']:
                p = r['person']
                rows.append([d.isoformat(), p['full_name'], p['position'], p['code'],
                             self.STATUS_LETTER.get(r['status'], ''), self.STAFF_STATUS_TEXT.get(r['status'], r['status']),
                             hhmm(r['first_seen']), r['first_camera'] or '', hhmm(r['last_seen']), r['last_camera'] or '',
                             'ушёл раньше' if r['left_early'] else '',
                             {'manual': 'вручную', 'camera': 'камера'}.get(r['source'], ''), r.get('note', '')])
            d += timedelta(days=1)
        header = ['Дата', 'ФИО', 'Должность', 'Код', 'Отметка', 'Статус', 'Пришёл', 'Камера прихода',
                  'Последний раз', 'Камера', 'Примечание', 'Источник', 'Комментарий']
        return header, rows

    # ------------------------------------------------------------------ maintenance
    def purge(self, days: int):
        days = require_int(days, 'days', 7, 3650)
        cutoff = (datetime.now(TZ).date() - timedelta(days=days)).isoformat()
        with self.connect() as db:
            ev = db.execute('DELETE FROM events WHERE local_day<?', (cutoff,)).rowcount
            mk = db.execute('DELETE FROM marks WHERE day<?', (cutoff,)).rowcount
            mk += db.execute('DELETE FROM staff_marks WHERE day<?', (cutoff,)).rowcount
            up = db.execute('DELETE FROM camera_uptime WHERE minute<?', (cutoff,)).rowcount
            au = db.execute('DELETE FROM audit WHERE at<?', (cutoff,)).rowcount
            db.execute('DELETE FROM sessions WHERE expires_at<?', (iso(now_utc()),))
            self._audit(db, None, None, 'maintenance.purge', f'before {cutoff}: events={ev} marks={mk}')
        return {'events': ev, 'marks': mk, 'uptime': up, 'audit': au, 'cutoff': cutoff}

    # ------------------------------------------------------------------ invitations (no passwords sent around)
    def create_invite(self, payload, actor):
        """One-time 72 h link that lets a person set their own login and password."""
        role = payload.get('role')
        if role not in ('school_admin', 'teacher'):
            raise InputError('Приглашать можно администратора школы или учителя')
        sid = require_int(payload.get('school_id'), 'Школа', 1, 2**31)
        full_name = require_text(payload.get('full_name'), 'ФИО', 120)
        if actor.get('role') != 'superadmin' and (actor.get('role') != 'school_admin' or role != 'teacher'
                                                  or sid != actor.get('school_id')):
            raise Forbidden('Администратор школы может приглашать только учителей своей школы')
        token = 'inv_' + secrets.token_urlsafe(24)
        now = now_utc()
        with self.connect() as db:
            self._school(db, sid)
            db.execute('INSERT INTO invites(token_hash,kind,role,school_id,full_name,created_by,created_at,expires_at) '
                       'VALUES(?,?,?,?,?,?,?,?)', (sha256_hex(token), 'user', role, sid, full_name, actor.get('id'),
                                                   iso(now), iso(now + INVITE_TTL)))
            self._audit(db, actor, sid, 'invite.create', f'{role} {full_name}')
        return {'token': token, 'expires_at': iso(now + INVITE_TTL)}

    def create_reset_invite(self, uid, actor):
        with self.connect() as db:
            row = self._managed_user(db, uid, actor)
            token = 'inv_' + secrets.token_urlsafe(24)
            now = now_utc()
            db.execute('INSERT INTO invites(token_hash,kind,user_id,school_id,full_name,created_by,created_at,expires_at) '
                       'VALUES(?,?,?,?,?,?,?,?)', (sha256_hex(token), 'reset', uid, row['school_id'], row['full_name'],
                                                   actor.get('id'), iso(now), iso(now + INVITE_TTL)))
            self._audit(db, actor, row['school_id'], 'invite.reset', row['username'])
        return {'token': token, 'expires_at': iso(now + INVITE_TTL)}

    def _invite(self, db, token):
        if not isinstance(token, str) or not token.startswith('inv_') or len(token) > 80:
            raise NotFound('Ссылка недействительна')
        row = db.execute('SELECT i.*, s.name AS school_name, u.username FROM invites i LEFT JOIN schools s ON s.id=i.school_id '
                         'LEFT JOIN users u ON u.id=i.user_id WHERE i.token_hash=?', (sha256_hex(token),)).fetchone()
        if row is None or row['used_at'] or from_iso(row['expires_at']) <= now_utc():
            raise NotFound('Ссылка недействительна или уже использована. Попросите новую.')
        return row

    def invite_info(self, token):
        with self.connect() as db:
            row = self._invite(db, token)
        return {'kind': row['kind'], 'role': row['role'], 'school_name': row['school_name'],
                'full_name': row['full_name'], 'username': row['username']}

    def accept_invite(self, token, payload):
        password = require_password(payload.get('password'))
        with self.connect() as db:
            row = self._invite(db, token)
            if row['kind'] == 'reset':
                db.execute('UPDATE users SET password_hash=?,failed_logins=0,locked_until=NULL,active=1 WHERE id=?',
                           (hash_password(password), row['user_id']))
                db.execute('DELETE FROM sessions WHERE user_id=?', (row['user_id'],))
                uid = row['user_id']
            else:
                username = payload.get('username')
                if not isinstance(username, str) or not USERNAME_RE.fullmatch(username):
                    raise InputError('Логин: 3-40 символов (латиница, цифры, _ . @ -)')
                try:
                    uid = db.execute('INSERT INTO users(username,password_hash,full_name,role,school_id,created_at) '
                                     'VALUES(?,?,?,?,?,?)', (username, hash_password(password), row['full_name'],
                                                             row['role'], row['school_id'], iso(now_utc()))).lastrowid
                except sqlite3.IntegrityError:
                    raise InputError('Такой логин уже занят, выберите другой') from None
            db.execute('UPDATE invites SET used_at=?, user_id=? WHERE id=?', (iso(now_utc()), uid, row['id']))
            user = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
            self._audit(db, dict(user), user['school_id'], 'invite.accept', user['username'])
            return self._public_user(user)

    # ------------------------------------------------------------------ applications from schools (public form)
    def submit_application(self, payload, ip=''):
        if payload.get('website'):  # honeypot field, invisible to humans
            return {'ok': True}
        school_name = require_text(payload.get('school_name'), 'Название школы', 120)
        contact = require_text(payload.get('contact_name'), 'Контактное лицо', 120)
        city = require_text(payload.get('city', ''), 'Город', 80, allow_empty=True)
        phone = require_text(payload.get('phone', ''), 'Телефон', 20, allow_empty=True)
        email = require_text(payload.get('email', ''), 'E-mail', 200, allow_empty=True)
        if not phone and not email:
            raise InputError('Укажите телефон или e-mail для связи')
        if phone and not PHONE_RE.fullmatch(phone):
            raise InputError('Телефон: только цифры, +, пробелы и скобки')
        if email and not EMAIL_RE.fullmatch(email):
            raise InputError('Некорректный e-mail')
        estimate = payload.get('students_estimate')
        estimate = None if estimate in (None, '') else require_int(estimate, 'Количество учеников', 1, 20000)
        message = require_text(payload.get('message', ''), 'Комментарий', 1000, allow_empty=True)
        with self.connect() as db:
            if db.execute("SELECT COUNT(*) FROM applications WHERE status='new'").fetchone()[0] >= 500:
                raise InputError('Слишком много необработанных заявок, попробуйте позже')
            db.execute('INSERT INTO applications(school_name,city,contact_name,phone,email,students_estimate,message,ip,created_at) '
                       'VALUES(?,?,?,?,?,?,?,?,?)', (school_name, city, contact, phone, email, estimate, message, ip[:64], iso(now_utc())))
        return {'ok': True}

    def list_applications(self):
        with self.connect() as db:
            return [dict(r) for r in db.execute('SELECT * FROM applications ORDER BY status=\'new\' DESC, id DESC LIMIT 300')]

    def decide_application(self, aid, decision, actor):
        if decision not in ('approve', 'reject'):
            raise InputError('decision: approve или reject')
        with self.connect() as db:
            app = db.execute("SELECT * FROM applications WHERE id=? AND status='new'", (aid,)).fetchone()
            if app is None:
                raise NotFound('Заявка не найдена или уже обработана')
        if decision == 'reject':
            with self.connect() as db:
                db.execute("UPDATE applications SET status='rejected', decided_at=? WHERE id=?", (iso(now_utc()), aid))
                self._audit(db, actor, None, 'application.reject', app['school_name'])
            return {'ok': True}
        name = app['school_name']
        existing = {s['name'] for s in self.list_schools()}
        if name in existing:
            name = f"{name} ({app['city'] or aid})"
        school = self.create_school({'name': name, 'city': app['city']}, actor)
        invite = self.create_invite({'role': 'school_admin', 'school_id': school['id'], 'full_name': app['contact_name']}, actor)
        with self.connect() as db:
            db.execute('UPDATE schools SET contact_name=?, contact_phone=? WHERE id=?',
                       (app['contact_name'][:120], (app['phone'] or '')[:20], school['id']))
            db.execute("UPDATE applications SET status='approved', decided_at=?, school_id=? WHERE id=?",
                       (iso(now_utc()), school['id'], aid))
            self._audit(db, actor, school['id'], 'application.approve', name)
        return {'school': school, 'invite': invite, 'contact': {k: app[k] for k in ('contact_name', 'phone', 'email')}}

    # ------------------------------------------------------------------ bulk import
    def import_students(self, sid, rows, actor=None, dry_run=True, consent=False):
        """rows: parsed table rows [{'row', 'code', 'full_name', 'class'}].
        Existing code -> update name/class; new -> create (code generated if empty); classes auto-created."""
        if not dry_run and consent is not True:
            raise InputError('Подтвердите, что согласия родителей на обработку фото получены')
        with self.connect() as db:
            self._school(db, sid)
            classes = {r['name']: r['id'] for r in db.execute("SELECT id,name FROM classes WHERE school_id=? AND kind='class'", (sid,))}
            staff_groups = {r['name'] for r in db.execute("SELECT name FROM classes WHERE school_id=? AND kind='staff'", (sid,))}
            students = {r['code']: dict(r) for r in db.execute('SELECT id,code,full_name,class_id FROM students WHERE school_id=?', (sid,))}
            staff_codes = {r['code'] for r in db.execute("SELECT s.code FROM students s JOIN classes c ON c.id=s.class_id "
                                                         "WHERE s.school_id=? AND c.kind='staff'", (sid,))}
            used_codes = set(students)
            seq = db.execute('SELECT COUNT(*) FROM students WHERE school_id=?', (sid,)).fetchone()[0]
        plan, errors, seen = [], [], set()
        for r in rows:
            if r['class'] in staff_groups:
                errors.append({'row': r['row'], 'error': f'«{r["class"]}» — служебная группа сотрудников, не класс'})
        rows = [r for r in rows if r['class'] not in staff_groups]
        new_classes = sorted({r['class'] for r in rows if r['class'] not in classes})
        for r in rows:
            code = r['code']
            if code is not None and not CODE_RE.fullmatch(code):
                errors.append({'row': r['row'], 'error': f'код «{code[:30]}»: только латиница, цифры, _ - .'})
                continue
            if code in staff_codes:
                errors.append({'row': r['row'], 'error': f'код {code} принадлежит сотруднику'})
                continue
            if not code:
                while True:
                    seq += 1
                    code = f'S{sid}-{seq:05d}'
                    if code not in used_codes:
                        break
            if code in seen:
                errors.append({'row': r['row'], 'error': f'код {code} повторяется в файле'})
                continue
            seen.add(code)
            used_codes.add(code)
            current = students.get(code)
            if current is None:
                action = 'create'
            elif current['full_name'] == r['full_name'] and classes.get(r['class']) == current['class_id']:
                action = 'same'
            else:
                action = 'update'
            plan.append({**r, 'code': code, 'action': action})
        summary = {'create': sum(p['action'] == 'create' for p in plan), 'update': sum(p['action'] == 'update' for p in plan),
                   'same': sum(p['action'] == 'same' for p in plan), 'new_classes': new_classes, 'errors': errors,
                   'preview': plan[:100], 'total': len(plan)}
        if dry_run:
            return summary
        with self.connect() as db:
            for name in new_classes:
                classes[name] = db.execute('INSERT INTO classes(school_id,name,created_at) VALUES(?,?,?)',
                                           (sid, name, iso(now_utc()))).lastrowid
            for p in plan:
                if p['action'] == 'create':
                    db.execute('INSERT INTO students(school_id,class_id,code,full_name,consent_at,created_at) VALUES(?,?,?,?,?,?)',
                               (sid, classes[p['class']], p['code'], p['full_name'], iso(now_utc()), iso(now_utc())))
                elif p['action'] == 'update':
                    db.execute('UPDATE students SET full_name=?, class_id=? WHERE school_id=? AND code=?',
                               (p['full_name'], classes[p['class']], sid, p['code']))
            self._audit(db, actor, sid, 'student.import',
                        f"create={summary['create']} update={summary['update']} classes={len(new_classes)}")
        summary['applied'] = True
        return summary

    def import_photos(self, sid, entries, actor=None):
        """entries: iterable of (student_code, bytes|None, member_name). Never aborts on one bad file."""
        with self.connect() as db:
            self._school(db, sid)
            by_code = {r['code']: r['id'] for r in db.execute('SELECT id,code FROM students WHERE school_id=?', (sid,))}
            known = {r['sha256'] for r in db.execute('SELECT sha256 FROM photos WHERE school_id=?', (sid,))}
        result = {'added': 0, 'duplicates': 0, 'unknown_code': [], 'rejected': []}
        for code, data, name in entries:
            if data is None:
                result['rejected'].append(f'{name}: больше 3 МБ')
                continue
            if code not in by_code:
                result['unknown_code'].append(name)
                continue
            if sha256_hex(data) in known:
                result['duplicates'] += 1
                continue
            try:
                self.add_photo(sid, by_code[code], data, None)
                known.add(sha256_hex(data))
                result['added'] += 1
            except InputError as exc:
                result['rejected'].append(f'{name}: {exc}')
        with self.connect() as db:
            self._audit(db, actor, sid, 'photo.import', f"added={result['added']} rejected={len(result['rejected'])}")
        result['unknown_code'] = result['unknown_code'][:50]
        result['rejected'] = result['rejected'][:50]
        return result

    # ------------------------------------------------------------------ bulk edits
    def bulk_students(self, sid, payload, actor=None):
        ids = payload.get('student_ids')
        if not isinstance(ids, list) or not ids or len(ids) > 2000:
            raise InputError('Выберите учеников')
        ids = [require_int(i, 'student_id', 1, 2**31) for i in ids]
        action = payload.get('action')
        if action == 'move':
            cid = require_int(payload.get('class_id'), 'Класс', 1, 2**31)
            with self.connect() as db:
                self._class(db, sid, cid)
                n = db.execute(f'UPDATE students SET class_id=? WHERE school_id=? AND id IN ({",".join("?" * len(ids))}) '
                               "AND class_id IN (SELECT id FROM classes WHERE kind='class')", (cid, sid, *ids)).rowcount
                self._audit(db, actor, sid, 'student.bulk_move', f'{n} -> class {cid}')
            return {'moved': n}
        if action == 'delete':
            n = 0
            for stid in ids:
                try:
                    self.delete_student(sid, stid, actor)
                    n += 1
                except NotFound:
                    pass
            return {'deleted': n}
        raise InputError('action: move или delete')

    def copy_schedule_day(self, sid, payload, actor=None):
        """Copy one weekday of a class to other weekdays (replacing them) - typical 'same bells every day' setup."""
        cid = require_int(payload.get('class_id'), 'Класс', 1, 2**31)
        src = require_int(payload.get('from_weekday'), 'День-образец', 1, 7)
        targets = payload.get('to_weekdays')
        if not isinstance(targets, list) or not targets:
            raise InputError('Выберите дни для копирования')
        targets = sorted({require_int(t, 'День', 1, 7) for t in targets} - {src})
        with self.connect() as db:
            self._class(db, sid, cid)
            lessons = db.execute('SELECT start_time,end_time,subject,teacher,camera_id FROM lessons WHERE school_id=? AND class_id=? '
                                 'AND weekday=?', (sid, cid, src)).fetchall()
            if not lessons:
                raise InputError('В выбранном дне нет уроков')
            for wd in targets:
                db.execute('DELETE FROM lessons WHERE school_id=? AND class_id=? AND weekday=?', (sid, cid, wd))
                for l in lessons:
                    db.execute('INSERT INTO lessons(school_id,class_id,weekday,start_time,end_time,subject,teacher,camera_id,created_at) '
                               'VALUES(?,?,?,?,?,?,?,?,?)', (sid, cid, wd, l['start_time'], l['end_time'], l['subject'],
                                                             l['teacher'], l['camera_id'], iso(now_utc())))
            self._audit(db, actor, sid, 'lesson.copy_day', f'class={cid} {src} -> {targets}')
        return {'copied_to': targets, 'lessons': len(lessons)}

    # ------------------------------------------------------------------ schedule without manual entry
    DEFAULT_BELLS = (('08:00', '08:45'), ('08:50', '09:35'), ('09:45', '10:30'), ('10:45', '11:30'),
                     ('11:35', '12:20'), ('12:25', '13:10'), ('13:15', '14:00'))
    CLASS_IN_TEXT = re.compile(r'(?<!\d)(\d{1,2})\s*[-–]?\s*["«]?([A-Za-zА-Яа-яЁёЎўҚқҒғҲҳ])["»]?(?![A-Za-zА-Яа-яЁёЎўҚқҒғҲҳ])')

    @staticmethod
    def _bells(school):
        out = []
        for part in (school['bells'] or '').split(','):
            a, _, b = part.partition('-')
            if HHMM_RE.fullmatch(a) and HHMM_RE.fullmatch(b):
                out.append((a, b))
        return out or list(Store.DEFAULT_BELLS)

    def get_bells(self, sid):
        with self.connect() as db:
            school = self._school(db, sid)
        return {'bells': [{'start': a, 'end': b} for a, b in self._bells(school)], 'custom': bool(school['bells'])}

    def set_bells(self, sid, payload, actor=None):
        items = payload.get('bells')
        if not isinstance(items, list) or not 1 <= len(items) <= schedule_import.MAX_PERIODS:
            raise InputError(f'Звонки: от 1 до {schedule_import.MAX_PERIODS} уроков')
        parts, prev_end = [], None
        for i, it in enumerate(items, start=1):
            it = it if isinstance(it, dict) else {}
            a, b = require_hhmm(it.get('start'), f'Урок {i}: начало'), require_hhmm(it.get('end'), f'Урок {i}: конец')
            if b <= a:
                raise InputError(f'Урок {i}: конец должен быть позже начала')
            if prev_end and a < prev_end:
                raise InputError(f'Урок {i} начинается раньше, чем заканчивается урок {i - 1}')
            prev_end = b
            parts.append(f'{a}-{b}')
        with self.connect() as db:
            self._school(db, sid)
            db.execute('UPDATE schools SET bells=? WHERE id=?', (','.join(parts), sid))
            self._audit(db, actor, sid, 'bells.update', ','.join(parts))
        return self.get_bells(sid)

    def _schedule_context(self, db, sid):
        """Classes by normalized name, and the classroom camera to use for a room / for a class."""
        key = schedule_import.class_key
        classes = {}
        for r in db.execute("SELECT id,name FROM classes WHERE school_id=? AND kind='class' ORDER BY name", (sid,)):
            classes.setdefault(key(r['name']), dict(r))
        cameras = {r['id']: dict(r) for r in db.execute("SELECT id,name,room FROM cameras WHERE school_id=? AND kind='classroom' "
                                                        'ORDER BY id', (sid,))}
        by_room, by_class = {}, {}
        for c in cameras.values():
            rk = schedule_import.room_key(c['room'])
            if rk:
                by_room.setdefault(rk, c['id'])
            for text in (c['room'], c['name']):
                for m in self.CLASS_IN_TEXT.finditer(text or ''):
                    by_class.setdefault(key(m.group(1) + m.group(2)), c['id'])
        totals = dict(db.execute('SELECT class_id,COUNT(*) FROM lessons WHERE school_id=? GROUP BY class_id', (sid,)).fetchall())
        usual = {}  # the camera a class already has for at least half of its lessons = its home room
        for r in db.execute('SELECT class_id,camera_id,COUNT(*) AS n FROM lessons WHERE school_id=? AND camera_id IS NOT NULL '
                            'GROUP BY class_id,camera_id ORDER BY n DESC', (sid,)):
            if r['class_id'] not in usual and r['n'] * 2 >= totals.get(r['class_id'], 0):
                usual[r['class_id']] = r['camera_id']
        return {'classes': classes, 'cameras': cameras, 'by_room': by_room, 'by_class': by_class, 'usual': usual}

    @staticmethod
    def _home_camera(ctx, cls):
        return ctx['by_class'].get(schedule_import.class_key(cls['name'])) or ctx['usual'].get(cls['id'])

    def _write_week(self, db, sid, plan):
        """plan: {class_id: [lesson dicts]} - each listed class gets exactly these lessons (its old week is replaced)."""
        created = iso(now_utc())
        for cid, items in plan.items():
            db.execute('DELETE FROM lessons WHERE school_id=? AND class_id=?', (sid, cid))
            db.executemany('INSERT INTO lessons(school_id,class_id,weekday,start_time,end_time,subject,teacher,camera_id,created_at) '
                           'VALUES(?,?,?,?,?,?,?,?,?)', [(sid, cid, l['weekday'], l['start'], l['end'], l['subject'], l['teacher'],
                                                         l['camera_id'], created) for l in items])

    def _schedule_summary(self, ctx, plan):
        names = {c['id']: c['name'] for c in ctx['classes'].values()}
        classes = []
        for cid, items in sorted(plan.items(), key=lambda kv: names.get(kv[0], '')):
            cams = sorted({ctx['cameras'][l['camera_id']]['name'] for l in items if l['camera_id'] in ctx['cameras']})
            classes.append({'id': cid, 'name': names.get(cid, '?'), 'lessons': len(items), 'days': len({l['weekday'] for l in items}),
                            'without_camera': sum(l['camera_id'] is None for l in items), 'cameras': cams})
        preview = [{'class': names.get(cid, '?'), 'weekday': l['weekday'], 'start': l['start'], 'end': l['end'],
                    'subject': l['subject'], 'teacher': l['teacher'],
                    'camera': ctx['cameras'][l['camera_id']]['name'] if l['camera_id'] in ctx['cameras'] else ''}
                   for cid, items in sorted(plan.items(), key=lambda kv: names.get(kv[0], '')) for l in items]
        return {'classes': classes, 'total': len(preview), 'without_camera': sum(c['without_camera'] for c in classes),
                'preview': preview[:60]}

    def import_schedule(self, sid, lessons, actor=None, dry_run=True):
        """lessons: parsed by schedule_import. Lesson numbers without times take the school's bells; each class found
        in the file gets its whole week replaced; classes not in the file stay untouched."""
        with self.connect() as db:
            school = self._school(db, sid)
            ctx = self._schedule_context(db, sid)
        bells = self._bells(school)
        slots, errors, unknown, used_bells = {}, [], {}, False
        for l in lessons:
            cls = ctx['classes'].get(schedule_import.class_key(l['class']))
            if cls is None:
                unknown[l['class']] = unknown.get(l['class'], 0) + 1
                continue
            start, end = l['start'], l['end']
            if not (start and end):
                if l['period'] and l['period'] <= len(bells):
                    start, end = bells[l['period'] - 1]
                    used_bells = True
                else:
                    errors.append({'row': l['row'], 'error': f"{l['class']}: урок №{l['period']} — нет такого урока в звонках"})
                    continue
            if end <= start:
                errors.append({'row': l['row'], 'error': f"{l['class']}: конец урока {end} раньше начала {start}"})
                continue
            camera_id = ctx['by_room'].get(schedule_import.room_key(l['room'])) if l['room'] else None
            camera_id = camera_id or self._home_camera(ctx, cls)
            slot = slots.setdefault(cls['id'], {}).get((l['weekday'], start, end))
            if slot:  # the class is split into groups for this lesson: one lesson with both subjects
                if l['subject'] not in slot['subject'].split(' / '):
                    slot['subject'] = (slot['subject'] + ' / ' + l['subject'])[:80]
                if l['teacher'] and l['teacher'] not in slot['teacher']:
                    slot['teacher'] = ', '.join(x for x in (slot['teacher'], l['teacher']) if x)[:120]
                slot['camera_id'] = slot['camera_id'] or camera_id
                continue
            slots[cls['id']][(l['weekday'], start, end)] = {'row': l['row'], 'weekday': l['weekday'], 'start': start, 'end': end,
                                                            'subject': l['subject'] or 'Урок', 'teacher': l['teacher'],
                                                            'camera_id': camera_id}
        plan = {}
        for cid, by_slot in slots.items():
            items = []
            for les in sorted(by_slot.values(), key=lambda x: (x['weekday'], x['start'])):
                prev = items[-1] if items else None
                if prev and prev['weekday'] == les['weekday'] and les['start'] < prev['end']:
                    errors.append({'row': les['row'], 'error': f"урок {les['start']}–{les['end']} пересекается с "
                                                               f"«{prev['subject']}» {prev['start']}–{prev['end']}"})
                    continue
                items.append(les)
            plan[cid] = items
        summary = self._schedule_summary(ctx, plan)
        summary.update({'unknown_classes': [{'name': k, 'lessons': v} for k, v in sorted(unknown.items())],
                        'errors': errors, 'used_bells': used_bells, 'bells': [{'start': a, 'end': b} for a, b in bells]})
        if dry_run or not plan:
            return summary
        with self.connect() as db:
            self._write_week(db, sid, plan)
            self._audit(db, actor, sid, 'lesson.import', f"classes={len(plan)} lessons={summary['total']}")
        summary['applied'] = True
        return summary

    def generate_schedule(self, sid, payload, actor=None, dry_run=True):
        """'Урок 1..N' every chosen weekday for the chosen classes at the school's bell times, camera matched to the class."""
        weekdays = payload.get('weekdays')
        if not isinstance(weekdays, list) or not weekdays:
            raise InputError('Выберите учебные дни')
        weekdays = sorted({require_int(d, 'День', 1, 7) for d in weekdays})
        with self.connect() as db:
            school = self._school(db, sid)
            ctx = self._schedule_context(db, sid)
        bells = self._bells(school)
        per_day = require_int(payload.get('lessons_per_day'), 'Уроков в день', 1, len(bells))
        wanted = payload.get('class_ids', 'all')
        by_id = {c['id']: c for c in ctx['classes'].values()}
        if wanted == 'all':
            chosen = list(by_id.values())
        elif isinstance(wanted, list) and wanted:
            ids = {require_int(c, 'Класс', 1, 2**31) for c in wanted}
            missing = ids - set(by_id)
            if missing:
                raise NotFound('Класс не найден')
            chosen = [by_id[i] for i in sorted(ids)]
        else:
            raise InputError('Выберите классы')
        if not chosen:
            raise InputError('В школе ещё нет классов — сначала импортируйте учеников')
        plan = {}
        for cls in chosen:
            cam = self._home_camera(ctx, cls)
            plan[cls['id']] = [{'weekday': d, 'start': a, 'end': b, 'subject': f'Урок {n}', 'teacher': '', 'camera_id': cam}
                               for d in weekdays for n, (a, b) in enumerate(bells[:per_day], start=1)]
        summary = self._schedule_summary(ctx, plan)
        summary['bells'] = [{'start': a, 'end': b} for a, b in bells[:per_day]]
        if dry_run:
            return summary
        with self.connect() as db:
            self._write_week(db, sid, plan)
            self._audit(db, actor, sid, 'lesson.generate', f'classes={len(plan)} days={weekdays} per_day={per_day}')
        summary['applied'] = True
        return summary

    def export_schedule(self, sid):
        """The whole school's week in the same columns the import reads (edit in Excel -> upload back)."""
        header = ['класс', 'день', 'урок', 'время', 'предмет', 'учитель', 'кабинет']
        lessons = sorted(self.list_lessons(sid), key=lambda l: (l['class_name'], l['weekday'], l['start_time']))
        rows, counter = [], {}
        for l in lessons:
            n = counter[(l['class_id'], l['weekday'])] = counter.get((l['class_id'], l['weekday']), 0) + 1
            rows.append([l['class_name'], schedule_import.DAY_SHORT[l['weekday']], n, f"{l['start_time']}-{l['end_time']}",
                         l['subject'], l['teacher'], l['room'] or ''])
        return header, rows

    # ------------------------------------------------------------------ export
    STATUS_LETTER = {'present': 'П', 'late': 'О', 'absent': 'Н', 'excused': 'У', 'not_seen': '?', 'no_data': '-',
                     'needs_review': '?', 'upcoming': '', 'in_progress': ''}
    STATUS_TEXT = {'present': 'присутствует', 'late': 'опоздал', 'absent': 'отсутствует', 'excused': 'уважительная причина',
                   'not_seen': 'не замечен', 'no_data': 'нет данных', 'needs_review': 'требует проверки',
                   'upcoming': 'урок не начался', 'in_progress': 'идёт урок'}

    def export_attendance(self, sid, date_from, date_to, class_id=None):
        d1, d2 = parse_day(date_from), parse_day(date_to)
        if d2 < d1 or (d2 - d1).days > 62:
            raise InputError('Период: не более 62 дней, «с» не позже «по»')
        class_ids = [class_id] if class_id else [c['id'] for c in self.list_classes(sid)]
        rows = []
        d = d1
        while d <= d2:
            for cid in class_ids:
                grid = self.attendance(sid, cid, d.isoformat())
                for n, lesson in enumerate(grid['lessons'], start=1):
                    for r in grid['rows']:
                        c = r['cells'][str(lesson['id'])]
                        rows.append([d.isoformat(), grid['class']['name'], n, f"{lesson['start_time']}-{lesson['end_time']}",
                                     lesson['subject'], r['student']['code'], r['student']['full_name'],
                                     self.STATUS_LETTER.get(c['status'], ''), self.STATUS_TEXT.get(c['status'], c['status']),
                                     {'manual': 'учитель', 'ai': 'камера', 'entry': 'вход/СКУД'}.get(c.get('source'), ''),
                                     c.get('first_seen', '') and from_iso(c['first_seen']).astimezone(TZ).strftime('%H:%M')])
            d += timedelta(days=1)
        header = ['Дата', 'Класс', 'Урок №', 'Время', 'Предмет', 'Код ученика', 'Ученик', 'Отметка', 'Статус', 'Источник', 'Замечен в']
        return header, rows

    # ------------------------------------------------------------------ settings
    def get_setting(self, key):
        with self.connect() as db:
            row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        return row['value'] if row and row['value'] != '' else None

    def set_setting(self, key, value, actor=None):
        with self.connect() as db:
            db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                       (key, '' if value is None else str(value)))
            if actor is not None:
                self._audit(db, actor, None, 'setting.' + key, str(value)[:60])

    # ------------------------------------------------------------------ telegram: link codes
    def _tg_code(self, db, kind, sid, student_id=None, user_id=None, uses=1, ttl=INVITE_TTL):
        code = {'parent': 'p', 'staff': 's', 'group': 'g', 'self': 'e', 'platform': 'a'}[kind] + secrets.token_urlsafe(18)
        now = now_utc()
        db.execute('INSERT INTO tg_codes(code_hash,kind,school_id,student_id,user_id,uses_left,created_at,expires_at) '
                   'VALUES(?,?,?,?,?,?,?,?)', (sha256_hex(code), kind, sid, student_id, user_id, uses, iso(now), iso(now + ttl)))
        return code

    def tg_parent_codes(self, sid, student_ids, actor=None):
        """Personal deep-link codes (valid 30 days, up to 4 parents/guardians each)."""
        out = []
        with self.connect() as db:
            for stid in student_ids:
                st = self._student(db, sid, stid)
                if self._is_staff(db, st):
                    raise NotFound('Ученик не найден')
                out.append({'student_id': stid, 'code': st['code'], 'full_name': st['full_name'],
                            'tg_code': self._tg_code(db, 'parent', sid, student_id=stid, uses=4, ttl=TG_PARENT_TTL)})
            self._audit(db, actor, sid, 'telegram.parent_links', f'{len(out)} student(s)')
        return out

    def tg_staff_code(self, user, school_id=None):
        """Staff are bound to their school. A superadmin gets the platform channel instead: server health,
        subscriptions, new applications, updates — never a client's attendance data."""
        with self.connect() as db:
            if user.get('role') == 'superadmin':
                return self._tg_code(db, 'platform', None, user_id=user['id'])
            sid = user.get('school_id')
            if not sid:
                raise InputError('Пользователь не привязан к школе')
            self._school(db, sid)
            return self._tg_code(db, 'staff', sid, user_id=user['id'])

    def tg_self_code(self, sid, pid, actor=None):
        """Personal one-time link of an employee (when Telegram's phone differs from the one in the staff list)."""
        with self.connect() as db:
            member = self._staff_member(db, sid, pid)
            code = self._tg_code(db, 'self', sid, student_id=pid, uses=1, ttl=TG_SELF_TTL)
            self._audit(db, actor, sid, 'telegram.self_link', member['code'])
        return code

    def tg_platform_chats(self):
        """[(chat_id, lang)] of the superadmins' platform channel."""
        with self.connect() as db:
            rows = db.execute('SELECT p.chat_id, p.lang FROM tg_platform p LEFT JOIN users u ON u.id=p.user_id '
                              "WHERE p.active=1 AND (u.id IS NULL OR (u.active=1 AND u.role='superadmin'))").fetchall()
        return [(r['chat_id'], r['lang']) for r in rows]

    def tg_admin_chats(self):
        """Platform update notices: superadmins only (clients of the hosted service never install updates)."""
        return self.tg_platform_chats()

    def tg_client_admin_chats(self, sid):
        """[(chat_id, lang)] of a client's school admins (subscription reminders go to them, not to teachers)."""
        with self.connect() as db:
            rows = db.execute("SELECT l.chat_id, MAX(l.lang) AS lang FROM tg_links l JOIN users u ON u.id=l.user_id "
                              "WHERE l.active=1 AND l.kind='staff' AND l.school_id=? AND u.active=1 AND u.role='school_admin' "
                              "GROUP BY l.chat_id", (sid,)).fetchall()
        return [(r['chat_id'], r['lang']) for r in rows]

    def tg_person_chats(self, sid, person_ids):
        """{person_id: [(chat_id, lang)]}: an employee's own chats, a pupil's parents' chats."""
        ids = [int(i) for i in person_ids]
        out = {i: [] for i in ids}
        if not ids:
            return out
        q = ','.join('?' * len(ids))
        with self.connect() as db:
            for r in db.execute(f'SELECT student_id, chat_id, lang FROM tg_people WHERE school_id=? AND active=1 AND student_id IN ({q})',
                                (sid, *ids)):
                out[r['student_id']].append((r['chat_id'], r['lang']))
            for r in db.execute(f"SELECT student_id, chat_id, lang FROM tg_links WHERE school_id=? AND kind='parent' AND active=1 "
                                f'AND student_id IN ({q})', (sid, *ids)):
                out[r['student_id']].append((r['chat_id'], r['lang']))
        return out

    def people_by_ids(self, sid, person_ids):
        """[{id, full_name, is_staff}] of this school's people (unknown or foreign ids are dropped)."""
        ids = sorted({require_int(i, 'Получатель', 1, 2**31) for i in person_ids})
        if not ids:
            return []
        with self.connect() as db:
            self._school(db, sid)
            rows = db.execute(f"SELECT s.id, s.full_name, c.kind='staff' AS is_staff FROM students s JOIN classes c ON c.id=s.class_id "
                              f"WHERE s.school_id=? AND s.id IN ({','.join('?' * len(ids))})", (sid, *ids)).fetchall()
        return [{'id': r['id'], 'full_name': r['full_name'], 'is_staff': bool(r['is_staff'])} for r in rows]

    def tg_link_phone(self, chat_id, phone, lang='ru'):
        """The bot received the user's OWN contact (Telegram-verified number): link every employee record with it."""
        key = phone_key(phone)
        if not key:
            return []
        lang = lang if lang in ('ru', 'uz') else 'ru'
        found = []
        with self.connect() as db:
            rows = db.execute("SELECT s.id, s.school_id, s.full_name, s.phone, sc.name AS school_name FROM students s "
                              "JOIN classes c ON c.id=s.class_id JOIN schools sc ON sc.id=s.school_id "
                              "WHERE c.kind='staff' AND s.phone<>''").fetchall()
            for r in rows:
                if phone_key(r['phone']) != key:
                    continue
                db.execute("INSERT INTO tg_people(chat_id,school_id,student_id,via,lang,created_at) VALUES(?,?,?,'phone',?,?) "
                           "ON CONFLICT(chat_id,student_id) DO UPDATE SET active=1, via='phone', lang=excluded.lang",
                           (chat_id, r['school_id'], r['id'], lang, iso(now_utc())))
                self._audit(db, {'username': f'telegram:{chat_id}'}, r['school_id'], 'telegram.link_self', r['full_name'])
                found.append({'name': r['full_name'], 'school': r['school_name']})
        return found

    def tg_group_code(self, sid, actor=None):
        with self.connect() as db:
            self._school(db, sid)
            code = self._tg_code(db, 'group', sid)
            self._audit(db, actor, sid, 'telegram.group_link', '')
            return code

    def tg_redeem(self, code, chat_id, chat_type, lang='ru'):
        if not isinstance(code, str) or not re.fullmatch(r'[psgea][A-Za-z0-9_-]{20,40}', code):
            raise NotFound('bad code')
        lang = lang if lang in ('ru', 'uz') else 'ru'
        with self.connect() as db:
            row = db.execute('SELECT c.*, s.name AS school_name FROM tg_codes c LEFT JOIN schools s ON s.id=c.school_id '
                             'WHERE c.code_hash=?', (sha256_hex(code),)).fetchone()
            if row is None or row['uses_left'] < 1 or from_iso(row['expires_at']) <= now_utc():
                raise NotFound('expired')
            is_group = chat_type in ('group', 'supergroup')
            if (row['kind'] == 'group') != is_group:
                raise InputError('wrong chat type')  # parent/staff links only in private chats (child data stays private)
            db.execute('UPDATE tg_codes SET uses_left=uses_left-1 WHERE code_hash=?', (sha256_hex(code),))
            now = iso(now_utc())
            if row['kind'] == 'platform':
                user = db.execute("SELECT full_name FROM users WHERE id=? AND role='superadmin' AND active=1", (row['user_id'],)).fetchone()
                if user is None:
                    raise NotFound('expired')
                db.execute('INSERT INTO tg_platform(chat_id,user_id,lang,created_at) VALUES(?,?,?,?) '
                           'ON CONFLICT(chat_id) DO UPDATE SET active=1, user_id=excluded.user_id', (chat_id, row['user_id'], lang, now))
                self._audit(db, {'username': f'telegram:{chat_id}'}, None, 'telegram.link_platform', user['full_name'])
                return {'kind': 'platform', 'school': '', 'name': user['full_name'], 'cls': ''}
            if row['kind'] == 'self':
                st = db.execute('SELECT full_name FROM students WHERE id=?', (row['student_id'],)).fetchone()
                db.execute("INSERT INTO tg_people(chat_id,school_id,student_id,via,lang,created_at) VALUES(?,?,?,'link',?,?) "
                           "ON CONFLICT(chat_id,student_id) DO UPDATE SET active=1, lang=excluded.lang",
                           (chat_id, row['school_id'], row['student_id'], lang, now))
                self._audit(db, {'username': f'telegram:{chat_id}'}, row['school_id'], 'telegram.link_self', st['full_name'])
                return {'kind': 'self', 'school': row['school_name'], 'name': st['full_name'], 'cls': ''}
            db.execute('INSERT INTO tg_links(chat_id,chat_type,kind,school_id,student_id,user_id,lang,created_at) VALUES(?,?,?,?,?,?,?,?) '
                       'ON CONFLICT(chat_id,kind,school_id,student_id,user_id) DO UPDATE SET active=1, lang=excluded.lang',
                       (chat_id, chat_type, row['kind'], row['school_id'], row['student_id'], row['user_id'], lang, now))
            info = {'kind': row['kind'], 'school': row['school_name'], 'name': '', 'cls': ''}
            if row['student_id']:
                st = db.execute('SELECT s.full_name, c.name FROM students s JOIN classes c ON c.id=s.class_id WHERE s.id=?',
                                (row['student_id'],)).fetchone()
                info.update(name=st['full_name'], cls=st['name'])
            elif row['user_id']:
                info['name'] = db.execute('SELECT full_name FROM users WHERE id=?', (row['user_id'],)).fetchone()['full_name']
            self._audit(db, {'username': f'telegram:{chat_id}'}, row['school_id'], f"telegram.link_{row['kind']}", info['name'])
        return info

    def tg_unlink_chat(self, chat_id):
        with self.connect() as db:
            return sum(db.execute(f'UPDATE {table} SET active=0 WHERE chat_id=? AND active=1', (chat_id,)).rowcount
                       for table in ('tg_links', 'tg_people', 'tg_platform'))

    tg_deactivate_chat = tg_unlink_chat

    def tg_chat_lang(self, chat_id):
        with self.connect() as db:
            for table in ('tg_links', 'tg_people', 'tg_platform'):
                row = db.execute(f'SELECT lang FROM {table} WHERE chat_id=? ORDER BY active DESC, id DESC LIMIT 1', (chat_id,)).fetchone()
                if row:
                    return row['lang']
        return None

    def tg_set_lang(self, chat_id, lang):
        with self.connect() as db:
            for table in ('tg_links', 'tg_people', 'tg_platform'):
                db.execute(f'UPDATE {table} SET lang=? WHERE chat_id=?', ('uz' if lang == 'uz' else 'ru', chat_id))

    def tg_subscribers(self, sid):
        with self.connect() as db:
            parents = {r['student_id']: r['n'] for r in db.execute(
                "SELECT student_id, COUNT(*) AS n FROM tg_links WHERE school_id=? AND kind='parent' AND active=1 GROUP BY student_id", (sid,))}
            staff = db.execute("SELECT COUNT(*) FROM tg_links WHERE school_id=? AND kind IN ('staff','group') AND active=1", (sid,)).fetchone()[0]
        return {'parents': parents, 'staff_chats': staff}

    def tg_unsubscribe_student(self, sid, stid, actor=None):
        with self.connect() as db:
            self._student(db, sid, stid)
            n = db.execute("UPDATE tg_links SET active=0 WHERE school_id=? AND student_id=? AND kind='parent'", (sid, stid)).rowcount
            db.execute("DELETE FROM tg_codes WHERE school_id=? AND student_id=?", (sid, stid))
            self._audit(db, actor, sid, 'telegram.unsubscribe_student', str(stid))
        return {'unsubscribed': n}

    def _day_status(self, grid, student_id):
        cells = next((r['cells'] for r in grid['rows'] if r['student']['id'] == student_id), {})
        order = [str(l['id']) for l in grid['lessons']]
        seen = [cells[k]['status'] for k in order if cells[k]['status'] in ('present', 'late')]
        if seen:
            return seen[0]
        done = [cells[k]['status'] for k in order if cells[k]['status'] not in ('upcoming',)]
        return done[-1] if done else 'upcoming'

    def tg_status_lines(self, chat_id):
        with self.connect() as db:
            links = [dict(r) for r in db.execute('SELECT * FROM tg_links WHERE chat_id=? AND active=1', (chat_id,))]
        lines, today = [], local_today()
        for link in links:
            if link['kind'] == 'parent':
                with self.connect() as db:
                    st = db.execute('SELECT id, full_name, class_id FROM students WHERE id=?', (link['student_id'],)).fetchone()
                grid = self.attendance(link['school_id'], st['class_id'], today)
                lines.append((st['full_name'], self._day_status(grid, st['id'])))
            else:
                o = self.overview(link['school_id'], today)
                lines.append((o['school']['name'], f"{o['stats']['seen_today']}/{o['stats']['students']}"))
        with self.connect() as db:
            people = [dict(r) for r in db.execute('SELECT school_id, student_id FROM tg_people WHERE chat_id=? AND active=1', (chat_id,))]
        for p in people:  # an employee asks about themselves
            sheet = self.staff_attendance(p['school_id'], today)
            row = next((r for r in sheet['rows'] if r['person']['id'] == p['student_id']), None)
            if row:
                name = row['person']['full_name']
                if row['first_seen']:
                    name += ' · ' + from_iso(row['first_seen']).astimezone(TZ).strftime('%H:%M')
                lines.append((name, row['status']))
        return lines

    # ------------------------------------------------------------------ telegram: what to send
    def tg_pending_notifications(self, now=None):
        """[(chat_id, lang, template_key, fields)] for today; caller de-duplicates via tg_mark_sent."""
        now = now or now_utc()
        day = now.astimezone(TZ).date().isoformat()
        horizon = now - TG_NOTIFY_WINDOW
        out = []
        with self.connect() as db:
            schools = {r['id']: dict(r) for r in db.execute('SELECT * FROM schools')}
            links = [dict(r) for r in db.execute('SELECT l.*, s.class_id, s.full_name FROM tg_links l LEFT JOIN students s ON s.id=l.student_id '
                                                 'WHERE l.active=1')]
            sent = {r['key'] for r in db.execute('SELECT key FROM tg_sent WHERE key LIKE ?', (f'%{day}%',))}
        today = now.astimezone(TZ).date()
        silent = {sid for sid, s in schools.items() if subscription(s, today)['read_only']}  # blocked/suspended clients
        links = [l for l in links if l['school_id'] not in silent]
        by_class = {}
        for link in links:
            if link['kind'] == 'parent' and schools[link['school_id']]['notify_mode'] != 'off':
                by_class.setdefault((link['school_id'], link['class_id']), []).append(link)
        for (sid, cid), plinks in by_class.items():
            grid = self.attendance(sid, cid, day, now=now)
            lessons = grid['lessons']
            only_late = schools[sid]['notify_mode'] == 'late'  # no "arrived on time" messages: parents hear only about problems
            for link in plinks:
                row = next((r for r in grid['rows'] if r['student']['id'] == link['student_id']), None)
                if row is None:
                    continue
                name, chat, lang = link['full_name'], link['chat_id'], link['lang']
                present_before = False
                for n, lesson in enumerate(lessons, start=1):
                    c = row['cells'][str(lesson['id'])]
                    title = f"{n}. {lesson['subject']}"
                    slot = f"{lesson['start_time']}–{lesson['end_time']}"
                    end = datetime.combine(datetime.fromisoformat(day).date(), datetime.strptime(lesson['end_time'], '%H:%M').time(), TZ)
                    if c['status'] in ('present', 'late'):
                        if only_late and c['status'] == 'present' and not present_before:
                            present_before = True
                            continue
                        if not present_before and c.get('first_seen') and from_iso(c['first_seen']) >= horizon:
                            key = f"arr:{link['student_id']}:{day}"
                            fields = {'name': name, 'lesson': title, 'time': from_iso(c['first_seen']).astimezone(TZ).strftime('%H:%M')}
                            out.append((chat, lang, 'arrived' if c['status'] == 'present' else 'late', {**fields, '_dedupe': key}))
                        present_before = True
                    elif c['status'] == 'absent' and end >= horizon:
                        if present_before:
                            key = f"abs:{link['student_id']}:{lesson['id']}:{day}"
                            out.append((chat, lang, 'absent_after', {'name': name, 'lesson': title, 'slot': slot, '_dedupe': key}))
                        else:
                            key = f"absday:{link['student_id']}:{day}"
                            out.append((chat, lang, 'absent_first', {'name': name, 'lesson': title, 'slot': slot, '_dedupe': key}))
        # cameras that went blind during a running lesson -> school staff and groups
        staff = {}
        for link in links:
            if link['kind'] in ('staff', 'group'):
                staff.setdefault(link['school_id'], []).append(link)
        cutoff = now - timedelta(seconds=CAMERA_ONLINE_SECONDS + 120)
        for sid, slinks in staff.items():
            o = self.overview(sid, day, now=now)
            cams = {c['id']: c for c in o['cameras']}
            for l in o['lessons']:
                cam = cams.get(l['camera_id'])
                start = datetime.combine(datetime.fromisoformat(day).date(), datetime.strptime(l['start_time'], '%H:%M').time(), TZ)
                if l['state'] != 'in_progress' or cam is None or now - start < timedelta(minutes=5):
                    continue
                if cam['last_seen_at'] and from_iso(cam['last_seen_at']) >= cutoff and cam['last_ok']:
                    continue
                key = f"cam:{l['id']}:{day}"
                for link in slinks:
                    out.append((link['chat_id'], link['lang'], 'camera_down', {'camera': cam['name'], 'cls': l['class_name'],
                                                                               'lesson': l['subject'], 'slot': f"{l['start_time']}–{l['end_time']}",
                                                                               '_dedupe': key}))
        return [item for item in out if f"{item[3]['_dedupe']}:{item[0]}" not in sent]

    STAFF_DIGEST_DELAY = timedelta(minutes=20)  # after "start + grace": late people have had time to show up on camera

    def tg_staff_digests(self, now=None):
        """One message per client and workday for its admins and group: who of the staff is late / not here yet."""
        now = now or now_utc()
        local = now.astimezone(TZ)
        day = local.date().isoformat()
        out = []
        with self.connect() as db:
            schools = [dict(r) for r in db.execute('SELECT * FROM schools WHERE staff_digest=1')]
            groups = {}
            for r in db.execute("SELECT school_id, chat_id, lang FROM tg_links WHERE active=1 AND kind='group'"):
                groups.setdefault(r['school_id'], []).append((r['chat_id'], r['lang']))
        for school in schools:
            sid = school['id']
            if subscription(school, local.date())['read_only'] or str(local.isoweekday()) not in school['staff_workdays'].split(','):
                continue
            start = datetime.combine(local.date(), dtime.fromisoformat(school['staff_start']), TZ)
            if now < start + timedelta(minutes=school['staff_grace_min']) + self.STAFF_DIGEST_DELAY:
                continue
            if now >= datetime.combine(local.date(), dtime.fromisoformat(school['staff_end']), TZ):
                continue  # too late to be useful (e.g. the server was down in the morning)
            chats = list(dict.fromkeys(self.tg_client_admin_chats(sid) + groups.get(sid, [])))
            with self.connect() as db:
                has_people = db.execute('SELECT 1 FROM tg_people WHERE school_id=? AND active=1 LIMIT 1', (sid,)).fetchone()
            if not chats and not has_people:
                continue
            sheet = self.staff_attendance(sid, day, now=now)
            if not sheet['rows'] or not sheet['gate_worked']:
                continue  # never report people as missing when the gate cameras did not work
            late = [r for r in sheet['rows'] if r['status'] == 'late']
            hhmm = lambda v: from_iso(v).astimezone(TZ).strftime('%H:%M') if v else '—'  # noqa: E731
            # the late employee hears it personally (once a day); nobody is messaged for being on time
            own = self.tg_person_chats(sid, [r['person']['id'] for r in late]) if late and has_people else {}
            for r in late:
                for chat, lang in own.get(r['person']['id'], []):
                    out.append((chat, lang, 'staff_late_self', {
                        'name': r['person']['full_name'], 'time': hhmm(r['first_seen']),
                        'start': school['staff_start'], '_dedupe': f"slate:{r['person']['id']}:{day}"}))
            missing = [r for r in sheet['rows'] if r['status'] in ('not_seen', 'absent')]
            lines = []
            if late:
                lines.append(f'Опоздали ({len(late)}):')
                lines += [f"• {r['person']['full_name']} — {hhmm(r['first_seen'])}" for r in late[:40]]
            if missing:
                lines.append(f'Ещё не пришли ({len(missing)}):')
                lines += [f"• {r['person']['full_name']}" for r in missing[:40]]
            text = '\n'.join(lines) if lines else f"Все сотрудники на месте вовремя ✅ ({len(sheet['rows'])})"
            for chat, lang in chats:
                out.append((chat, lang, 'staff_digest', {'school': school['name'], 'start': school['staff_start'], 'text': text,
                                                         '_dedupe': f'sdig:{sid}:{day}'}))
        return out

    def tg_mark_sent(self, key):
        with self.connect() as db:
            try:
                db.execute('INSERT INTO tg_sent(key,created_at) VALUES(?,?)', (key, iso(now_utc())))
                return True
            except sqlite3.IntegrityError:
                return False

    def tg_unmark_sent(self, key):
        with self.connect() as db:
            db.execute('DELETE FROM tg_sent WHERE key=?', (key,))

    # ------------------------------------------------------------------ self-learning from classroom cameras
    def add_auto_photo(self, sid, code, data: bytes):
        """Head crop of a confidently recognised child, sent by the AI worker. Rotating, at most one per day."""
        code = require_code(code, 'code')
        today = datetime.now(TZ).date().isoformat()
        with self.connect() as db:
            school = self._school(db, sid)
            if not school['auto_learn']:
                return {'stored': False, 'reason': 'disabled'}
            st = db.execute('SELECT id FROM students WHERE school_id=? AND code=?', (sid, code)).fetchone()
            if st is None:
                raise NotFound('Ученик не найден')
            autos = db.execute("SELECT id, file_name, created_at FROM photos WHERE student_id=? AND source='auto' ORDER BY id",
                               (st['id'],)).fetchall()
            if any(from_iso(a['created_at']).astimezone(TZ).date().isoformat() == today for a in autos):
                return {'stored': False, 'reason': 'already_today'}
        if len(autos) >= MAX_AUTO_PHOTOS:  # rotate: forget the oldest camera-learned photo
            self.delete_photo(sid, autos[0]['id'])
        res = self.add_photo(sid, st['id'], data, {'username': 'ai-worker'}, source='auto')
        return {'stored': True, 'id': res['id']}

    # ------------------------------------------------------------------ daily summaries
    def save_summary(self, sid, day, text, source):
        with self.connect() as db:
            db.execute('INSERT INTO summaries(school_id,day,text,source,created_at) VALUES(?,?,?,?,?) '
                       'ON CONFLICT(school_id,day) DO UPDATE SET text=excluded.text, source=excluded.source, created_at=excluded.created_at',
                       (sid, day, text, source, iso(now_utc())))

    def get_summary(self, sid, day):
        parse_day(day)
        with self.connect() as db:
            row = db.execute('SELECT day,text,source,created_at FROM summaries WHERE school_id=? AND day=?', (sid, day)).fetchone()
        return dict(row) if row else None

    def tg_staff_chats(self):
        """{school_id: [(chat_id, lang), ...]} of active staff/group subscriptions."""
        out = {}
        with self.connect() as db:
            for r in db.execute("SELECT school_id, chat_id, lang FROM tg_links WHERE active=1 AND kind IN ('staff','group')"):
                out.setdefault(r['school_id'], []).append((r['chat_id'], r['lang']))
        return out

    def tg_was_sent(self, key):
        with self.connect() as db:
            return db.execute('SELECT 1 FROM tg_sent WHERE key=?', (key,)).fetchone() is not None
