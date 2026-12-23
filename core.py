"""Multi-client staff attendance platform: storage and business rules (stdlib only).

Every client-scoped method takes ``sid`` (client id; `schools` is the historical table name) explicitly and filters by it,
so one client can never read or modify another client's records.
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

ROLES = ('superadmin', 'school_admin')
CAMERA_KINDS = ('entry', 'exit', 'observe')
EVENT_TYPES = ('motion', 'device_event', 'access_granted', 'access_denied', 'face_match')
METHODS = ('none', 'card', 'device_face', 'ai_face')
PHOTO_STATUSES = ('unchecked', 'ok', 'no_face', 'multiple_faces', 'too_small', 'unreadable', 'demo')
MAX_PHOTOS_PER_STUDENT = 5
MAX_AUTO_PHOTOS = 3  # camera-learned references per student (rotating)
MAX_PHOTO_BYTES = 3 * 1024 * 1024
MAX_SNAP_BYTES = 300 * 1024      # photo of one pass: a crop of the person, not the whole frame
SNAP_DAYS = (7, 30, 90, 365)     # how long a client may keep photos of passes
REPEAT_WINDOW = timedelta(minutes=5)  # the same person at the same camera again: still the same pass
SESSION_TTL = timedelta(hours=12)
LOCK_AFTER_FAILURES = 5
LOCK_DURATION = timedelta(minutes=15)
CAMERA_ONLINE_SECONDS = 180
AGGREGATE_PENDING_HITS = 2
SECOND_MODEL_ACCEPT = 0.40  # second-opinion model (ArcFace) agrees -> accept
SECOND_MODEL_REJECT = 0.20  # second-opinion model disagrees -> drop the match
LIVENESS_SUSPECT = 0.5      # anti-spoofing: below this the sighting goes to a human (possible photo/screen)
WATCH_BEFORE = timedelta(hours=2)   # gate cameras start this long before the working day
WATCH_AFTER = timedelta(hours=4)    # and keep watching after it: people who stay late must still get their exit time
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
TG_SELF_TTL = timedelta(days=30)
TRIAL_DAYS = 14             # a new client works for free this long
GRACE_DAYS = 5              # after the paid period: full service with a red banner, then read-only
SUPPORT_TTL = timedelta(hours=2)
CLIENT_KINDS = ('school', 'company')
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

# `students` is the historical name of the people table: since the staff-only version it holds employees,
# all of them in one hidden `classes` row of kind 'staff'.
SCHEMA = '''
CREATE TABLE IF NOT EXISTS schools (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, city TEXT NOT NULL DEFAULT '',
    auto_learn INTEGER NOT NULL DEFAULT 1,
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
    staff_digest INTEGER NOT NULL DEFAULT 1,
    break_min INTEGER NOT NULL DEFAULT 3,
    snap_days INTEGER NOT NULL DEFAULT 30,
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
    snap TEXT NOT NULL DEFAULT '',
    occurred_at TEXT NOT NULL, local_day TEXT NOT NULL, created_at TEXT NOT NULL,
    UNIQUE (school_id, event_uid)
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
        self.snap_dir = self.photo_dir.parent / 'snaps'
        self._dummy_hash = hash_password(secrets.token_urlsafe(16))
        self._pool: queue.LifoQueue = queue.LifoQueue(maxsize=8)
        # camera check snapshots live only in memory, for minutes; only crops of recognised employees reach the disk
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
            if 'auto_learn' not in school_cols:
                db.execute('ALTER TABLE schools ADD COLUMN auto_learn INTEGER NOT NULL DEFAULT 1')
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
                                 ('staff_digest', 'INTEGER NOT NULL DEFAULT 1')):
                    db.execute(f'ALTER TABLE schools ADD COLUMN {col} {ddl}')
                # clients that existed before billing get a trial period instead of being blocked on upgrade
                db.execute('UPDATE schools SET paid_until=? WHERE paid_until IS NULL',
                           ((datetime.now(TZ).date() + timedelta(days=TRIAL_DAYS)).isoformat(),))
            for col, ddl in (('break_min', 'INTEGER NOT NULL DEFAULT 3'), ('snap_days', 'INTEGER NOT NULL DEFAULT 30')):
                if col not in school_cols:
                    db.execute(f'ALTER TABLE schools ADD COLUMN {col} {ddl}')
            if 'snap' not in event_cols:
                db.execute("ALTER TABLE events ADD COLUMN snap TEXT NOT NULL DEFAULT ''")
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
        self._drop_pupils()

    def _drop_pupils(self):
        """One-time upgrade to the staff-only version: pupils, classes, lessons and parents' chats are removed for good.
        First a full copy of the database and the pupils' photo files goes to data/backup-before-staff-only-<time>/."""
        with self.connect() as db:
            old = {r['name'] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                                 "AND name IN ('lessons','marks','summaries')")}
            if not old:
                return
            files = db.execute("SELECT p.school_id, p.file_name FROM photos p JOIN students s ON s.id=p.student_id "
                               "JOIN classes c ON c.id=s.class_id WHERE c.kind='class'").fetchall()
            pupils = db.execute("SELECT COUNT(*) FROM students s JOIN classes c ON c.id=s.class_id WHERE c.kind='class'").fetchone()[0]
        backup = Path(self.path).resolve().parent / f"backup-before-staff-only-{datetime.now(TZ):%Y%m%d-%H%M%S}"
        backup.mkdir(parents=True, exist_ok=True)
        source, target = self._open(), sqlite3.connect(backup / Path(self.path).name)
        try:
            source.backup(target)  # raises on failure: then nothing below runs and no data is lost
        finally:
            target.close()
            source.close()
        with self.connect() as db:
            for table in ('marks', 'lessons', 'summaries'):
                db.execute(f'DROP TABLE IF EXISTS {table}')
            db.execute("DELETE FROM tg_links WHERE kind='parent'")
            db.execute("DELETE FROM tg_codes WHERE kind='parent'")
            db.execute("DELETE FROM students WHERE class_id IN (SELECT id FROM classes WHERE kind='class')")
            db.execute("DELETE FROM classes WHERE kind='class'")
            # teachers' logins only opened the pupils' journal; employees themselves stay in the staff list
            db.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE role='teacher')")
            db.execute("DELETE FROM invites WHERE role='teacher' OR user_id IN (SELECT id FROM users WHERE role='teacher')")
            db.execute("DELETE FROM users WHERE role='teacher'")
            db.execute("UPDATE cameras SET kind='observe' WHERE kind='classroom'")
            self._audit(db, None, None, 'maintenance.staff_only', f'удалено учеников: {pupils}, копия: {backup.name}')
        for f in files:
            try:
                path = self._photo_path(f['school_id'], f['file_name'])
                dest = backup / 'photos' / str(f['school_id'])
                dest.mkdir(parents=True, exist_ok=True)
                shutil.move(str(path), str(dest / path.name))
            except (OSError, NotFound):
                pass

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
            raise NotFound('Организация не найдена')
        return dict(row)

    def get_school(self, sid):
        with self.connect() as db:
            return self._school(db, sid)

    def list_schools(self, only_id=None):
        query = '''SELECT s.*,
            (SELECT COUNT(*) FROM students st WHERE st.school_id=s.id) AS staff,
            (SELECT COUNT(*) FROM cameras ca WHERE ca.school_id=s.id) AS cameras,
            (SELECT COUNT(*) FROM users u WHERE u.school_id=s.id) AS users
            FROM schools s'''
        with self.connect() as db:
            if only_id is None:
                rows = db.execute(query + ' ORDER BY s.name')
            else:
                rows = db.execute(query + ' WHERE s.id=?', (only_id,))
            return [dict(r) for r in rows]

    def create_school(self, payload, actor=None):
        name = require_text(payload.get('name'), 'Название', 120)
        city = require_text(payload.get('city', ''), 'Город', 80, allow_empty=True)
        with self.connect() as db:
            try:
                cur = db.execute('INSERT INTO schools(name,city,paid_until,created_at) VALUES(?,?,?,?)',
                                 (name, city, (datetime.now(TZ).date() + timedelta(days=TRIAL_DAYS)).isoformat(), iso(now_utc())))
            except sqlite3.IntegrityError:
                raise InputError('Организация с таким названием уже существует') from None
            sid = cur.lastrowid
            self._audit(db, actor, sid, 'school.create', name)
            return self._school(db, sid)

    def update_school(self, sid, payload, actor=None):
        """The client's own settings. Plan, paid_until and suspension are NOT editable here (superadmin only)."""
        out = {}
        with self.connect() as db:
            cur = self._school(db, sid)
            if 'name' in payload:
                out['name'] = require_text(payload['name'], 'Название', 120)
            if 'city' in payload:
                out['city'] = require_text(payload['city'], 'Город', 80, allow_empty=True)
            if 'face_auto_threshold' in payload or 'face_review_threshold' in payload:
                auto = require_float(payload.get('face_auto_threshold', cur['face_auto_threshold']), 'Порог авто-отметки', 0.30, 0.95)
                review = require_float(payload.get('face_review_threshold', cur['face_review_threshold']), 'Порог проверки', 0.20, 0.95)
                if review > auto:
                    raise InputError('Порог проверки должен быть не выше порога авто-отметки')
                out.update(face_auto_threshold=auto, face_review_threshold=review)
            for key in ('auto_learn', 'staff_digest'):
                if key in payload:
                    if payload[key] not in (True, False, 0, 1):
                        raise InputError(f'{key}: true или false')
                    out[key] = int(payload[key])
            if 'snap_days' in payload:
                out['snap_days'] = require_int(payload['snap_days'], 'Срок хранения фото', 1, 365)
                if out['snap_days'] not in SNAP_DAYS:
                    raise InputError('Срок хранения фото: 7, 30, 90 или 365 дней')
            if 'break_min' in payload:
                out['break_min'] = require_int(payload['break_min'], 'Короткий выход (мин)', 0, 60)
            if 'staff_grace_min' in payload:
                out['staff_grace_min'] = require_int(payload['staff_grace_min'], 'Опоздание (мин)', 0, 120)
            if 'staff_start' in payload or 'staff_end' in payload:
                start = require_hhmm(payload.get('staff_start', cur['staff_start']), 'Начало рабочего дня')
                end = require_hhmm(payload.get('staff_end', cur['staff_end']), 'Конец рабочего дня')
                if end <= start:
                    raise InputError('Конец рабочего дня должен быть позже начала')
                out.update(staff_start=start, staff_end=end)
            if 'staff_workdays' in payload:
                days = payload['staff_workdays']
                if isinstance(days, list):
                    days = ','.join(str(require_int(x, 'День', 1, 7)) for x in days)
                if not isinstance(days, str) or not WORKDAYS_RE.fullmatch(days):
                    raise InputError('Выберите хотя бы один рабочий день')
                out['staff_workdays'] = ','.join(str(x) for x in sorted({int(x) for x in days.split(',')}))
            if out:
                try:
                    db.execute(f"UPDATE schools SET {', '.join(k + '=?' for k in out)} WHERE id=?", (*out.values(), sid))
                except sqlite3.IntegrityError:
                    raise InputError('Организация с таким названием уже существует') from None
                self._audit(db, actor, sid, 'school.update', ', '.join(f'{k}={v}' for k, v in out.items()))
            return self._school(db, sid)

    def delete_school(self, sid, actor=None):
        with self.connect() as db:
            school = self._school(db, sid)
            db.execute('DELETE FROM schools WHERE id=?', (sid,))
            self._audit(db, actor, None, 'school.delete', f"{school['name']} (id={sid})")
        shutil.rmtree(self.photo_dir / str(int(sid)), ignore_errors=True)
        shutil.rmtree(self.snap_dir / str(int(sid)), ignore_errors=True)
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
            if actor.get('role') != 'school_admin' or role != 'school_admin' or school_id != actor.get('school_id'):
                raise Forbidden('Можно добавлять только администраторов своей организации')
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
            if not (actor.get('role') == 'school_admin' and row['role'] == 'school_admin' and row['school_id'] == actor.get('school_id')):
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

    # ------------------------------------------------------------------ students & photos

    def _student(self, db, sid, stid):
        row = db.execute('SELECT * FROM students WHERE id=? AND school_id=?', (stid, sid)).fetchone()
        if row is None:
            raise NotFound('Сотрудник не найден')
        return dict(row)

    def delete_student(self, sid, stid, actor=None):
        with self.connect() as db:
            st = self._student(db, sid, stid)
            files = [r['file_name'] for r in db.execute('SELECT file_name FROM photos WHERE student_id=?', (stid,))]
            snaps = [r['snap'] for r in db.execute("SELECT snap FROM events WHERE student_id=? AND snap<>''", (stid,))]
            db.execute('DELETE FROM students WHERE id=?', (stid,))
            self._audit(db, actor, sid, 'staff.delete', st['code'])
        for name in files:
            self._remove_photo_file(sid, name)
        for name in snaps:
            self._remove_snap(sid, name)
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
                raise InputError(f'Не более {MAX_PHOTOS_PER_STUDENT} фото на человека')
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
            self._audit(db, actor, sid, 'photo.add' if source == 'manual' else 'photo.auto_learn', f'staff={stid}')
            return {'id': cur.lastrowid, 'face_status': face_status}

    def delete_photo(self, sid, pid, actor=None):
        with self.connect() as db:
            row = db.execute('SELECT * FROM photos WHERE id=? AND school_id=?', (pid, sid)).fetchone()
            if row is None:
                raise NotFound('Фото не найдено')
            db.execute('DELETE FROM photos WHERE id=?', (pid,))
            self._audit(db, actor, sid, 'photo.delete', f"staff={row['student_id']}")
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
            raise InputError('Тип камеры: entry, exit или observe')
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
                raise InputError('Тип камеры: entry, exit или observe')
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
        idle = payload.get('idle') is True  # worker sleeps outside the working day: alive, but not watching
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
        """When each gate camera must be watched today (UTC ISO windows): the worker runs unattended and spends CPU
        only around the working day. 'observe' cameras get no window: they are for the live view only."""
        d = parse_day(day) if day else datetime.now(TZ).date()
        with self.connect() as db:
            school = self._school(db, sid)
            cameras = [dict(r) for r in db.execute('SELECT camera_key,kind FROM cameras WHERE school_id=?', (sid,))]
            has_staff = db.execute('SELECT 1 FROM students WHERE school_id=? LIMIT 1', (sid,)).fetchone() is not None
        window = []
        if has_staff and str(d.isoweekday()) in school['staff_workdays'].split(','):
            midnight = datetime.combine(d, dtime(0, 0), TZ)
            start = datetime.combine(d, dtime.fromisoformat(school['staff_start']), TZ) - WATCH_BEFORE
            end = datetime.combine(d, dtime.fromisoformat(school['staff_end']), TZ) + WATCH_AFTER
            window = [[iso(max(start, midnight)), iso(min(end, midnight + timedelta(hours=23, minutes=59)))]]
        return {'date': d.isoformat(), 'windows': {c['camera_key']: window if c['kind'] in ('entry', 'exit') else [] for c in cameras}}

    # ------------------------------------------------------------------ events
    def ingest(self, sid, payload, image=None):
        """Store a device/worker event of organisation ``sid``; ``image`` is a JPEG crop of the person (optional).

        * access_granted from an entry/exit device with card/device_face -> verified.
        * face_match from the AI worker -> verified above the auto threshold,
          'pending' review between review and auto thresholds, dropped below.
        * the same person at the same camera within REPEAT_WINDOW, with nothing in between -> one pass, not two.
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
        if image is not None and (len(image) > MAX_SNAP_BYTES or sniff_image(image) != 'image/jpeg'):
            image = None  # a bad picture must not lose the pass itself
        dt = parse_time(payload.get('observed_at'))
        local_day = dt.astimezone(TZ).date().isoformat()
        snap = ''
        with self.connect() as db:
            school = self._school(db, sid)
            camera = db.execute('SELECT * FROM cameras WHERE camera_key=? AND school_id=?', (camera_key, sid)).fetchone()
            if camera is None:
                raise InputError('Unknown camera_key; register camera first')
            if db.execute('SELECT 1 FROM events WHERE school_id=? AND event_uid=?', (sid, event_uid)).fetchone():
                return {'stored': False, 'duplicate': True, 'verified': False}  # the worker resends after a lost answer
            verified, review = False, 'none'
            confidence = second = live = student_id = None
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
                prev = db.execute("SELECT camera_id,occurred_at,verified FROM events WHERE student_id=? AND local_day=? AND occurred_at<=? "
                                  "AND (verified=1 OR review_status='pending') ORDER BY occurred_at DESC, id DESC LIMIT 1",
                                  (student_id, local_day, iso(dt))).fetchone()
                near = prev and prev['camera_id'] == camera['id'] and dt - from_iso(prev['occurred_at']) < REPEAT_WINDOW
                if near and not prev['verified'] and not verified:  # keep a second doubtful sighting (two of them count), not a third
                    near = db.execute("SELECT COUNT(*) FROM events WHERE student_id=? AND camera_id=? AND review_status='pending' "
                                      'AND occurred_at>?', (student_id, camera['id'], iso(dt - REPEAT_WINDOW))).fetchone()[0] >= AGGREGATE_PENDING_HITS
                elif near:
                    near = prev['verified']
                if near:
                    return {'stored': False, 'reason': 'repeat'}
                if image is not None:
                    snap = f'{local_day}/{uuid.uuid4().hex}.jpg'
            else:
                method = 'none'
            try:
                cur = db.execute('INSERT INTO events(school_id,event_uid,camera_id,student_id,event_type,verification_method,confidence,'
                                 'second_score,liveness,review_status,verified,snap,occurred_at,local_day,created_at) '
                                 'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                                 (sid, event_uid, camera['id'], student_id, event_type, method, confidence, second, live, review,
                                  int(verified), snap, iso(dt), local_day, iso(now_utc())))
            except sqlite3.IntegrityError:
                return {'stored': False, 'duplicate': True, 'verified': False}
            if snap:
                try:
                    path = self._snap_path(sid, snap)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(bytes(image))
                except OSError:  # e.g. disk full: keep the pass, lose only its picture
                    db.execute("UPDATE events SET snap='' WHERE id=?", (cur.lastrowid,))
        return {'stored': True, 'duplicate': False, 'id': cur.lastrowid, 'verified': verified,
                'review_status': review, 'local_day': local_day}

    # ------------------------------------------------------------------ photos of passes
    def _snap_path(self, sid, name) -> Path:
        if not re.fullmatch(r'\d{4}-\d\d-\d\d/[0-9a-f]{32}\.jpg', name or ''):
            raise NotFound('Фото нет')
        return self.snap_dir / str(int(sid)) / name

    def _remove_snap(self, sid, name):
        try:
            self._snap_path(sid, name).unlink(missing_ok=True)
        except (OSError, NotFound):
            pass

    def snap_file(self, sid, eid):
        with self.connect() as db:
            row = db.execute('SELECT snap FROM events WHERE id=? AND school_id=?', (eid, sid)).fetchone()
        path = self._snap_path(sid, row['snap'] if row else '')
        if not path.is_file():
            raise NotFound('Фото нет')
        return path

    def purge_snaps(self, today=None):
        """Delete photos of passes older than each client's own limit. The passes themselves (time, camera) stay."""
        today = today or datetime.now(TZ).date()
        removed = 0
        with self.connect() as db:
            limits = {r['id']: r['snap_days'] for r in db.execute('SELECT id,snap_days FROM schools')}
        for sid, days in limits.items():
            cutoff = (today - timedelta(days=days)).isoformat()
            with self.connect() as db:
                db.execute("UPDATE events SET snap='' WHERE school_id=? AND local_day<? AND snap<>''", (sid, cutoff))
            base = self.snap_dir / str(sid)
            for folder in sorted(base.glob('????-??-??')) if base.is_dir() else []:
                if folder.name < cutoff:
                    shutil.rmtree(folder, ignore_errors=True)
                    removed += 1
        return removed

    def list_reviews(self, sid, limit=200):
        with self.connect() as db:
            rows = [dict(r) for r in db.execute(
                """SELECT e.id,e.confidence,e.second_score,e.liveness,e.occurred_at,e.local_day,e.snap<>'' AS has_snap,
                   s.id AS staff_id,s.full_name,s.position,c.name AS camera_name,c.kind AS camera_kind,
                   (SELECT p.id FROM photos p WHERE p.student_id=s.id ORDER BY p.source='manual' DESC, p.face_status='ok' DESC, p.id LIMIT 1) AS photo_id
                   FROM events e JOIN cameras c ON c.id=e.camera_id JOIN students s ON s.id=e.student_id
                   WHERE e.school_id=? AND e.review_status='pending' ORDER BY e.occurred_at DESC LIMIT ?""", (sid, limit))]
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
                raise InputError('Этот код уже занят другим сотрудником') from None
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

    @staticmethod
    def _timeline(passes, break_min, day_end, now):
        """Bars of one day from the ordered confirmed passes [(datetime, kind)].

        Returns (segments, info). Segments are [start, end, 'in'|'out'|'unknown']:
        * 'in'  - inside: from an entry (or the first sighting) to the last exit camera before the next entry;
        * 'out' - outside during the working day (red in the panel); shorter than break_min counts as inside;
        * 'unknown' - the last pass was an entry and the day is over: nobody saw the person leave, so no hours are invented.
        A missed pass never turns into an accusation: of two exits in a row the later one counts."""
        segs, inside, since, last_exit = [], False, None, None
        for t, kind in passes:
            if kind == 'exit':
                if since is None:
                    since = t
                inside, last_exit = False, t
            else:
                if last_exit is not None and t - last_exit >= timedelta(minutes=break_min) and last_exit < day_end:
                    if last_exit > since:
                        segs.append([since, last_exit, 'in'])
                    segs.append([last_exit, min(t, max(day_end, last_exit)), 'out'])
                    since = t
                elif last_exit is not None and last_exit >= day_end:  # came back after hours: not an absence
                    segs.append([since, last_exit, 'in'])
                    since = t
                elif since is None:
                    since = t
                inside, last_exit = True, None
        info = {'inside': False, 'left_at': None, 'no_exit': False}
        if since is None:
            return segs, info
        if inside:
            if now < day_end or (now - passes[-1][0] < timedelta(hours=1) and now.astimezone(TZ).date() == since.astimezone(TZ).date()):
                segs.append([since, max(now, since), 'in'])
                info['inside'] = True
            else:
                last = passes[-1][0]
                if last > since:
                    segs.append([since, last, 'in'])
                segs.append([last, max(day_end, last), 'unknown'])
                info['no_exit'] = True
        else:
            segs.append([since, last_exit, 'in'])
            info['left_at'] = last_exit
            until = min(now, day_end)
            if until - last_exit >= timedelta(minutes=break_min):  # left before the end of the day and did not return
                segs.append([last_exit, until, 'out'])
        return [x for x in segs if x[1] > x[0]], info

    def _staff_days(self, db, sid, days, staff_id=None, now=None):
        """{day: {'workday', 'gate_worked', 'rows': [...]}} for one or all employees."""
        now = now or now_utc()
        school = self._school(db, sid)
        people = [p for p in self._staff_rows(db, sid) if staff_id is None or p['id'] == staff_id]
        first, last = min(days).isoformat(), max(days).isoformat()
        who, args = ('', ()) if staff_id is None else (' AND e.student_id=?', (staff_id,))
        events = {}
        for e in db.execute("SELECT e.id,e.student_id,e.local_day,e.occurred_at,e.verified,e.snap<>'' AS has_snap,c.kind,c.name AS camera_name "
                            "FROM events e JOIN cameras c ON c.id=e.camera_id WHERE e.school_id=? AND e.local_day BETWEEN ? AND ? "
                            f"AND e.student_id IS NOT NULL AND (e.verified=1 OR e.review_status='pending'){who} ORDER BY e.occurred_at,e.id",
                            (sid, first, last, *args)):
            events.setdefault((e['student_id'], e['local_day']), []).append(e)
        marks = {(m['student_id'], m['day']): m for m in db.execute(
            'SELECT m.student_id,m.day,m.status,m.note,u.full_name AS set_by_name FROM staff_marks m LEFT JOIN users u ON u.id=m.set_by '
            'WHERE m.school_id=? AND m.day BETWEEN ? AND ?', (sid, first, last))}
        gate = [r['id'] for r in db.execute("SELECT id FROM cameras WHERE school_id=? AND kind IN ('entry','exit')", (sid,))]
        gate_q = ','.join('?' * len(gate))
        out = {}
        for d in days:
            key = d.isoformat()
            midnight = datetime.combine(d, dtime(0, 0), TZ)
            gate_worked = bool(gate) and (
                db.execute(f'SELECT 1 FROM camera_uptime WHERE camera_id IN ({gate_q}) AND minute>=? AND minute<? LIMIT 1',
                           (*gate, minute_key(midnight), minute_key(midnight + timedelta(days=1)))).fetchone() is not None
                or db.execute(f'SELECT 1 FROM events WHERE school_id=? AND camera_id IN ({gate_q}) AND local_day=? AND verified=1 LIMIT 1',
                              (sid, *gate, key)).fetchone() is not None)
            workday = str(d.isoweekday()) in school['staff_workdays'].split(',')
            start = datetime.combine(d, dtime.fromisoformat(school['staff_start']), TZ)
            end = datetime.combine(d, dtime.fromisoformat(school['staff_end']), TZ)
            grace = timedelta(minutes=school['staff_grace_min'])
            rows = []
            for p in people:
                evs = events.get((p['id'], key), [])
                confirmed = [e for e in evs if e['verified']]
                pending = [e for e in evs if not e['verified']]
                seen = confirmed or (pending if len(pending) >= AGGREGATE_PENDING_HITS else [])
                segs, info = self._timeline([(from_iso(e['occurred_at']), e['kind']) for e in seen], school['break_min'],
                                            end if workday else midnight, now)
                minutes = lambda kind: round(sum((b - a).total_seconds() for a, b, k in segs if k == kind) / 60)  # noqa: E731
                snaps = [e['id'] for e in seen if e['has_snap']]
                row = {'person': p, 'source': None, 'passes': len(evs), 'pending': len(pending),
                       'first_seen': seen[0]['occurred_at'] if seen else None, 'first_camera': seen[0]['camera_name'] if seen else None,
                       'last_seen': seen[-1]['occurred_at'] if seen else None, 'last_camera': seen[-1]['camera_name'] if seen else None,
                       'segments': [[iso(a), iso(b), k] for a, b, k in segs], 'inside': info['inside'],
                       'left_at': iso(info['left_at']) if info['left_at'] else None, 'no_exit': info['no_exit'],
                       'worked_min': None if info['no_exit'] else minutes('in'), 'out_min': minutes('out'),
                       'left_early': bool(workday and info['left_at'] and now >= end and info['left_at'] < end - grace),
                       'snap_id': snaps[-1] if snaps else None}
                mark = marks.get((p['id'], key))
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
                rows.append(row)
            out[key] = {'date': key, 'weekday': d.isoweekday(), 'workday': workday, 'gate_worked': gate_worked, 'rows': rows}
        return out

    def staff_attendance(self, sid, day, now=None):
        """One day of the whole staff. The system never guesses: 'absent' is set only when the gate cameras
        demonstrably worked that day; otherwise 'no_data'."""
        d = parse_day(day)
        with self.connect() as db:
            sheet = self._staff_days(db, sid, [d], now=now)[d.isoformat()]
            school = self._school(db, sid)
            photos = self._avatars(db, sid)
            sheet['gate_cameras'] = db.execute("SELECT COUNT(*) FROM cameras WHERE school_id=? AND kind IN ('entry','exit')", (sid,)).fetchone()[0]
            sheet['pending_reviews'] = db.execute("SELECT COUNT(*) FROM events WHERE school_id=? AND review_status='pending'", (sid,)).fetchone()[0]
        counts = {}
        for r in sheet['rows']:
            r['person']['photo_id'] = photos.get(r['person']['id'])
            counts[r['status']] = counts.get(r['status'], 0) + 1
        return {**sheet, 'timezone': TZ_NAME, 'counts': counts,
                **{k: school[k] for k in ('staff_start', 'staff_end', 'staff_grace_min', 'staff_workdays', 'break_min')}}

    def staff_week(self, sid, pid, day, now=None):
        """Monday to Sunday of one employee, with every pass (and whether it has a photo)."""
        d = parse_day(day)
        monday = d - timedelta(days=d.isoweekday() - 1)
        days = [monday + timedelta(days=i) for i in range(7)]
        with self.connect() as db:
            self._staff_member(db, sid, pid)
            sheets = self._staff_days(db, sid, days, staff_id=pid, now=now)
            school = self._school(db, sid)
            passes = {}
            for e in db.execute("SELECT e.id,e.local_day,e.occurred_at,e.confidence,e.liveness,e.verification_method,e.review_status,"
                                "e.snap<>'' AS has_snap,c.name AS camera_name,c.kind FROM events e JOIN cameras c ON c.id=e.camera_id "
                                "WHERE e.school_id=? AND e.student_id=? AND e.local_day BETWEEN ? AND ? AND e.review_status<>'rejected' "
                                "ORDER BY e.occurred_at DESC,e.id DESC", (sid, pid, days[0].isoformat(), days[-1].isoformat())):
                passes.setdefault(e['local_day'], []).append({k: e[k] for k in e.keys() if k != 'local_day'})
            photo = self._avatars(db, sid).get(pid)
        out, person = [], None
        for key, sheet in sheets.items():
            row = sheet['rows'][0]
            person = {**row.pop('person'), 'photo_id': photo}
            out.append({**{k: sheet[k] for k in ('date', 'weekday', 'workday')}, **row, 'pass_list': passes.get(key, [])})
        return {'person': person, 'from': days[0].isoformat(), 'to': days[-1].isoformat(), 'days': out,
                **{k: school[k] for k in ('staff_start', 'staff_end', 'staff_grace_min', 'break_min')}}

    @staticmethod
    def _avatars(db, sid):
        """{person_id: photo_id}: the uploaded portrait first, a camera-learned one only when there is no other."""
        out = {}
        for p in db.execute("SELECT id,student_id FROM photos WHERE school_id=? ORDER BY source='manual' DESC, face_status='ok' DESC, id", (sid,)):
            out.setdefault(p['student_id'], p['id'])
        return out

    def export_staff(self, sid, date_from, date_to):
        d1, d2 = parse_day(date_from), parse_day(date_to)
        if d2 < d1 or (d2 - d1).days > 62:
            raise InputError('Период: не более 62 дней, «с» не позже «по»')

        def hhmm(v):
            return from_iso(v).astimezone(TZ).strftime('%H:%M') if v else ''

        def span(minutes):
            return '' if minutes is None else f'{minutes // 60}:{minutes % 60:02d}'
        rows = []
        with self.connect() as db:
            sheets = self._staff_days(db, sid, [d1 + timedelta(days=i) for i in range((d2 - d1).days + 1)])
        for key, sheet in sheets.items():
            for r in sheet['rows']:
                p = r['person']
                notes = [x for x in ('ушёл раньше' if r['left_early'] else '', 'выход не виден' if r['no_exit'] else '') if x]
                rows.append([key, p['full_name'], p['position'], p['code'], self.STATUS_LETTER.get(r['status'], ''),
                             self.STAFF_STATUS_TEXT.get(r['status'], r['status']), hhmm(r['first_seen']), hhmm(r['left_at']),
                             span(r['worked_min']) if r['first_seen'] else '', span(r['out_min']) if r['out_min'] else '',
                             ', '.join(notes), {'manual': 'вручную', 'camera': 'камера'}.get(r['source'], ''), r.get('note', '')])
        header = ['Дата', 'ФИО', 'Должность', 'Код', 'Отметка', 'Статус', 'Пришёл', 'Ушёл', 'На месте, ч:мм', 'Выходил, ч:мм',
                  'Примечание', 'Источник', 'Комментарий']
        return header, rows

    def setup_state(self, sid):
        """What is already done in the cabinet's setup (the panel shows it as a checklist)."""
        cameras = self.list_cameras(sid)
        with self.connect() as db:
            school = self._school(db, sid)
            count = lambda q: db.execute(q, (sid,)).fetchone()[0]  # noqa: E731
            staff = count('SELECT COUNT(*) FROM students WHERE school_id=?')
            ready = count("SELECT COUNT(DISTINCT student_id) FROM photos WHERE school_id=? AND face_status='ok'")
            with_photo = count('SELECT COUNT(DISTINCT student_id) FROM photos WHERE school_id=?')
            tokens = count('SELECT COUNT(*) FROM api_tokens WHERE school_id=? AND revoked=0')
            chats = count("SELECT COUNT(*) FROM tg_links WHERE school_id=? AND kind IN ('staff','group') AND active=1")
            people_chats = count('SELECT COUNT(DISTINCT student_id) FROM tg_people WHERE school_id=? AND active=1')
            admins = count('SELECT COUNT(*) FROM users WHERE school_id=? AND active=1')
            pending = count("SELECT COUNT(*) FROM events WHERE school_id=? AND review_status='pending'")
            hours_set = db.execute("SELECT 1 FROM audit WHERE school_id=? AND action='school.update' AND detail LIKE '%staff_start%' LIMIT 1",
                                   (sid,)).fetchone() is not None
        seen = max((c['last_seen_at'] for c in cameras if c['last_seen_at']), default=None)
        return {'school': school, 'staff': staff, 'staff_with_photo': with_photo, 'staff_ready': ready, 'cameras': len(cameras),
                'gate': {k: sum(1 for c in cameras if c['kind'] == k and c['enabled']) for k in ('entry', 'exit')},
                'cameras_online': sum(1 for c in cameras if c['seen_recently']), 'tokens': tokens, 'worker': self.worker_status(sid),
                'worker_seen_at': seen, 'telegram_chats': chats, 'telegram_people': people_chats, 'admins': admins, 'hours_set': hours_set, 'pending_reviews': pending}

    # ------------------------------------------------------------------ maintenance

    def purge(self, days: int):
        days = require_int(days, 'days', 7, 3650)
        cutoff = (datetime.now(TZ).date() - timedelta(days=days)).isoformat()
        with self.connect() as db:
            snaps = [(r['school_id'], r['snap']) for r in db.execute("SELECT school_id,snap FROM events WHERE local_day<? AND snap<>''", (cutoff,))]
            ev = db.execute('DELETE FROM events WHERE local_day<?', (cutoff,)).rowcount
            mk = db.execute('DELETE FROM staff_marks WHERE day<?', (cutoff,)).rowcount
            up = db.execute('DELETE FROM camera_uptime WHERE minute<?', (cutoff,)).rowcount
            au = db.execute('DELETE FROM audit WHERE at<?', (cutoff,)).rowcount
            db.execute('DELETE FROM sessions WHERE expires_at<?', (iso(now_utc()),))
            self._audit(db, None, None, 'maintenance.purge', f'before {cutoff}: events={ev} marks={mk}')
        for sid, name in snaps:
            self._remove_snap(sid, name)
        return {'events': ev, 'marks': mk, 'uptime': up, 'audit': au, 'cutoff': cutoff}

    # ------------------------------------------------------------------ invitations (no passwords sent around)
    def create_invite(self, payload, actor):
        """One-time 72 h link that lets a person set their own login and password."""
        role = payload.get('role')
        if role != 'school_admin':
            raise InputError('Приглашать можно только администратора организации')
        sid = require_int(payload.get('school_id'), 'Школа', 1, 2**31)
        full_name = require_text(payload.get('full_name'), 'ФИО', 120)
        if actor.get('role') != 'superadmin' and (actor.get('role') != 'school_admin' or sid != actor.get('school_id')):
            raise Forbidden('Приглашать можно только в свою организацию')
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
        school_name = require_text(payload.get('school_name'), 'Название организации', 120)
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
        estimate = None if estimate in (None, '') else require_int(estimate, 'Количество сотрудников', 1, 20000)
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

    STATUS_LETTER = {'present': 'П', 'late': 'О', 'absent': 'Н', 'excused': 'У', 'not_seen': '?', 'no_data': '-',
                     'needs_review': '?', 'upcoming': '', 'in_progress': ''}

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

    def tg_staff_code(self, user, school_id=None):
        """Staff are bound to their school. A superadmin gets the platform channel instead: server health,
        subscriptions, new applications, updates — never a client's attendance data."""
        with self.connect() as db:
            if user.get('role') == 'superadmin':
                return self._tg_code(db, 'platform', None, user_id=user['id'])
            sid = user.get('school_id')
            if not sid:
                raise InputError('Пользователь не привязан к организации')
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
        """[(chat_id, lang)] of a client's school admins (subscription reminders go to them)."""
        with self.connect() as db:
            rows = db.execute("SELECT l.chat_id, MAX(l.lang) AS lang FROM tg_links l JOIN users u ON u.id=l.user_id "
                              "WHERE l.active=1 AND l.kind='staff' AND l.school_id=? AND u.active=1 AND u.role='school_admin' "
                              "GROUP BY l.chat_id", (sid,)).fetchall()
        return [(r['chat_id'], r['lang']) for r in rows]

    def tg_person_chats(self, sid, person_ids):
        """{person_id: [(chat_id, lang)]}: an employee's own chats."""
        ids = [int(i) for i in person_ids]
        out = {i: [] for i in ids}
        if not ids:
            return out
        q = ','.join('?' * len(ids))
        with self.connect() as db:
            for r in db.execute(f'SELECT student_id, chat_id, lang FROM tg_people WHERE school_id=? AND active=1 AND student_id IN ({q})',
                                (sid, *ids)):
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
                raise InputError('wrong chat type')  # personal links only in private chats
            db.execute('UPDATE tg_codes SET uses_left=uses_left-1 WHERE code_hash=?', (sha256_hex(code),))
            now = iso(now_utc())
            if row['kind'] == 'platform':
                user = db.execute("SELECT full_name FROM users WHERE id=? AND role='superadmin' AND active=1", (row['user_id'],)).fetchone()
                if user is None:
                    raise NotFound('expired')
                db.execute('INSERT INTO tg_platform(chat_id,user_id,lang,created_at) VALUES(?,?,?,?) '
                           'ON CONFLICT(chat_id) DO UPDATE SET active=1, user_id=excluded.user_id', (chat_id, row['user_id'], lang, now))
                self._audit(db, {'username': f'telegram:{chat_id}'}, None, 'telegram.link_platform', user['full_name'])
                return {'kind': 'platform', 'school': '', 'name': user['full_name']}
            if row['kind'] == 'self':
                st = db.execute('SELECT full_name FROM students WHERE id=?', (row['student_id'],)).fetchone()
                db.execute("INSERT INTO tg_people(chat_id,school_id,student_id,via,lang,created_at) VALUES(?,?,?,'link',?,?) "
                           "ON CONFLICT(chat_id,student_id) DO UPDATE SET active=1, lang=excluded.lang",
                           (chat_id, row['school_id'], row['student_id'], lang, now))
                self._audit(db, {'username': f'telegram:{chat_id}'}, row['school_id'], 'telegram.link_self', st['full_name'])
                return {'kind': 'self', 'school': row['school_name'], 'name': st['full_name']}
            db.execute('INSERT INTO tg_links(chat_id,chat_type,kind,school_id,student_id,user_id,lang,created_at) VALUES(?,?,?,?,?,?,?,?) '
                       'ON CONFLICT(chat_id,kind,school_id,student_id,user_id) DO UPDATE SET active=1, lang=excluded.lang',
                       (chat_id, chat_type, row['kind'], row['school_id'], row['student_id'], row['user_id'], lang, now))
            info = {'kind': row['kind'], 'school': row['school_name'], 'name': ''}
            if row['user_id']:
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

    # ------------------------------------------------------------------ telegram: what to send

    def tg_status_lines(self, chat_id):
        today, lines = local_today(), []
        with self.connect() as db:
            links = [r['school_id'] for r in db.execute("SELECT DISTINCT school_id FROM tg_links WHERE chat_id=? AND active=1 "
                                                        "AND kind IN ('staff','group')", (chat_id,))]
            people = [dict(r) for r in db.execute('SELECT school_id, student_id FROM tg_people WHERE chat_id=? AND active=1', (chat_id,))]
        for sid in links:
            sheet = self.staff_attendance(sid, today)
            came = sum(1 for r in sheet['rows'] if r['status'] in ('present', 'late'))
            lines.append((self.get_school(sid)['name'], f"{came}/{len(sheet['rows'])}"))
        for p in people:  # an employee asks about themselves
            row = next((r for r in self.staff_attendance(p['school_id'], today)['rows'] if r['person']['id'] == p['student_id']), None)
            if row:
                name = row['person']['full_name']
                if row['first_seen']:
                    name += ' · ' + from_iso(row['first_seen']).astimezone(TZ).strftime('%H:%M')
                lines.append((name, row['status']))
        return lines

    def tg_pending_notifications(self, now=None):
        """[(chat_id, lang, template_key, fields)]: gate cameras that went blind during the working day, once a day each.
        The caller de-duplicates via tg_mark_sent."""
        now = now or now_utc()
        local = now.astimezone(TZ)
        day = local.date().isoformat()
        with self.connect() as db:
            schools = [dict(r) for r in db.execute('SELECT * FROM schools')]
            chats = {}
            for r in db.execute("SELECT school_id,chat_id,lang FROM tg_links WHERE active=1 AND kind IN ('staff','group')"):
                chats.setdefault(r['school_id'], []).append((r['chat_id'], r['lang']))
            sent = {r['key'] for r in db.execute('SELECT key FROM tg_sent WHERE key LIKE ?', (f'cam:%{day}%',))}
        out = []
        cutoff = now - timedelta(seconds=CAMERA_ONLINE_SECONDS + 120)
        for school in schools:
            sid = school['id']
            if sid not in chats or subscription(school, local.date())['read_only'] or str(local.isoweekday()) not in school['staff_workdays'].split(','):
                continue
            if not school['staff_start'] <= local.strftime('%H:%M') <= school['staff_end']:
                continue
            for cam in self.list_cameras(sid):
                # a camera that never worked is an unfinished setup, not an outage
                if cam['kind'] == 'observe' or not cam['enabled'] or not cam['last_seen_at']:
                    continue
                if from_iso(cam['last_seen_at']) >= cutoff and cam['last_ok']:
                    continue
                key = f"cam:{cam['id']}:{day}"
                out += [(chat, lang, 'camera_down', {'camera': cam['name'], '_dedupe': key}) for chat, lang in chats[sid]]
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

    # ------------------------------------------------------------------ self-learning from cameras
    def add_auto_photo(self, sid, code, data: bytes):
        """Head crop of a confidently recognised person, sent by the AI worker. Rotating, at most one per day."""
        code = require_code(code, 'code')
        today = datetime.now(TZ).date().isoformat()
        with self.connect() as db:
            school = self._school(db, sid)
            if not school['auto_learn']:
                return {'stored': False, 'reason': 'disabled'}
            st = db.execute('SELECT id FROM students WHERE school_id=? AND code=?', (sid, code)).fetchone()
            if st is None:
                raise NotFound('Сотрудник не найден')
            autos = db.execute("SELECT id, file_name, created_at FROM photos WHERE student_id=? AND source='auto' ORDER BY id",
                               (st['id'],)).fetchall()
            if any(from_iso(a['created_at']).astimezone(TZ).date().isoformat() == today for a in autos):
                return {'stored': False, 'reason': 'already_today'}
        if len(autos) >= MAX_AUTO_PHOTOS:  # rotate: forget the oldest camera-learned photo
            self.delete_photo(sid, autos[0]['id'])
        res = self.add_photo(sid, st['id'], data, {'username': 'ai-worker'}, source='auto')
        return {'stored': True, 'id': res['id']}
