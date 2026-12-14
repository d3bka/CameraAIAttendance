"""Clients, subscriptions and the superadmin's view of the platform (stdlib only).

The superadmin works with BUSINESS data only: clients, plans, payments, camera/worker health and
counts. Pupils, photos and journals of a client are reachable only through an audited support
session (see Store.set_support), never from these functions.
"""
from __future__ import annotations

import os
import shutil
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from core import (CAMERA_ONLINE_SECONDS, CLIENT_KINDS, TRIAL_DAYS, TZ, InputError, from_iso, iso, normalize_phone, now_utc,
                  require_int, require_text, subscription)

PLANS = ('trial', 'start', 'standard', 'business', 'custom')
PLAN_NAMES = {'trial': 'Пробный', 'start': 'Старт', 'standard': 'Стандарт', 'business': 'Бизнес', 'custom': 'Индивидуальный'}
STATE_NAMES = {'trial': 'пробный период', 'active': 'активен', 'grace': 'льготный период', 'blocked': 'только чтение',
               'suspended': 'приостановлен', 'unlimited': 'бессрочно'}
WARN_DAYS = (7, 3, 1, 0)        # reminders before the end of the paid period
OFFLINE_ALERT = timedelta(minutes=30)
DAILY_REPORT_AT = '09:00'
STARTED_AT = time.time()


def add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    for day in (d.day, 30, 29, 28):
        try:
            return date(d.year + y, m + 1, day)
        except ValueError:
            continue
    raise ValueError('bad date')


def _today():
    return datetime.now(TZ).date()


# ---------------------------------------------------------------------------- clients
def list_clients(store, today=None):
    today = today or _today()
    online_after = iso(now_utc() - timedelta(seconds=CAMERA_ONLINE_SECONDS))
    with store.connect() as db:
        rows = [dict(r) for r in db.execute('''SELECT s.id,s.name,s.city,s.client_kind,s.contact_name,s.contact_phone,s.plan,
              s.paid_until,s.suspended,s.created_at,
              (SELECT COUNT(*) FROM students st JOIN classes c ON c.id=st.class_id WHERE st.school_id=s.id AND c.kind='class') AS students,
              (SELECT COUNT(*) FROM students st JOIN classes c ON c.id=st.class_id WHERE st.school_id=s.id AND c.kind='staff') AS staff,
              (SELECT COUNT(*) FROM cameras ca WHERE ca.school_id=s.id AND ca.enabled=1) AS cameras,
              (SELECT COUNT(*) FROM cameras ca WHERE ca.school_id=s.id AND ca.enabled=1 AND ca.last_ok=1
                 AND ca.last_seen_at>=?) AS cameras_online,
              (SELECT MAX(last_seen_at) FROM cameras ca WHERE ca.school_id=s.id) AS worker_seen_at,
              (SELECT MAX(created_at) FROM events e WHERE e.school_id=s.id) AS last_event_at,
              (SELECT COUNT(*) FROM users u WHERE u.school_id=s.id AND u.active=1) AS users,
              (SELECT MIN(paid_at) FROM payments p WHERE p.school_id=s.id) AS first_paid_at,
              (SELECT MAX(paid_at) FROM payments p WHERE p.school_id=s.id) AS last_paid_at,
              (SELECT COALESCE(SUM(amount),0) FROM payments p WHERE p.school_id=s.id) AS total_paid
              FROM schools s ORDER BY s.name''', (online_after,))]
    for r in rows:
        r['subscription'] = subscription(r, today)
    return rows


def dashboard(store, today=None):
    today = today or _today()
    clients = list_clients(store, today)
    month = today.replace(day=1).isoformat()
    with store.connect() as db:
        revenue = db.execute('SELECT COALESCE(SUM(amount),0) FROM payments WHERE paid_at>=?', (month,)).fetchone()[0]
        apps = db.execute("SELECT COUNT(*) FROM applications WHERE status='new'").fetchone()[0]
    by_state = {}
    for c in clients:
        by_state[c['subscription']['state']] = by_state.get(c['subscription']['state'], 0) + 1
    return {'clients': clients, 'today': today.isoformat(),
            'totals': {'clients': len(clients), 'by_state': by_state,
                       'expiring': sum(1 for c in clients if c['subscription']['expiring']),
                       'revenue_month': revenue, 'new_applications': apps,
                       'cameras': sum(c['cameras'] for c in clients),
                       'cameras_online': sum(c['cameras_online'] for c in clients)}}


def _client_fields(payload, creating=False):
    out = {}
    if 'name' in payload or creating:
        out['name'] = require_text(payload.get('name'), 'Название', 120)
    if 'city' in payload:
        out['city'] = require_text(payload['city'], 'Город', 80, allow_empty=True)
    if 'client_kind' in payload:
        if payload['client_kind'] not in CLIENT_KINDS:
            raise InputError('Тип клиента: school или company')
        out['client_kind'] = payload['client_kind']
    if 'contact_name' in payload:
        out['contact_name'] = require_text(payload['contact_name'], 'Контактное лицо', 120, allow_empty=True)
    if 'contact_phone' in payload:
        out['contact_phone'] = normalize_phone(payload['contact_phone'], 'Телефон клиента')
    if 'plan' in payload:
        if payload['plan'] not in PLANS:
            raise InputError('Тариф: ' + ', '.join(PLANS))
        out['plan'] = payload['plan']
    if 'paid_until' in payload:
        value = payload['paid_until']
        if value in (None, ''):
            out['paid_until'] = None  # unlimited (internal / demo client)
        else:
            try:
                out['paid_until'] = date.fromisoformat(str(value)).isoformat()
            except ValueError:
                raise InputError('Оплачено до: дата ГГГГ-ММ-ДД') from None
    if 'suspended' in payload:
        if payload['suspended'] not in (True, False, 0, 1):
            raise InputError('suspended: true или false')
        out['suspended'] = int(payload['suspended'])
    return out


def _apply(store, sid, fields):
    if not fields:
        return
    cols = ', '.join(f'{k}=?' for k in fields)  # keys come from _client_fields only
    with store.connect() as db:
        try:
            db.execute(f'UPDATE schools SET {cols} WHERE id=?', (*fields.values(), sid))
        except Exception as exc:
            if 'UNIQUE' in str(exc):
                raise InputError('Клиент с таким названием уже существует') from None
            raise


def create_client(store, payload, actor):
    fields = _client_fields(payload, creating=True)
    trial = require_int(payload.get('trial_days', TRIAL_DAYS), 'Пробный период (дней)', 0, 90)
    school = store.create_school({'name': fields.pop('name'), 'city': fields.pop('city', ''),
                                  'late_grace_min': payload.get('late_grace_min', 10)}, actor)
    fields.setdefault('paid_until', (_today() + timedelta(days=trial)).isoformat())
    _apply(store, school['id'], fields)
    invite = None
    if payload.get('invite_director', True):
        invite = store.create_invite({'role': 'school_admin', 'school_id': school['id'],
                                      'full_name': fields.get('contact_name') or 'Директор'}, actor)
    return {'school': store.get_school(school['id']), 'invite': invite}


def update_client(store, sid, payload, actor):
    store.get_school(sid)
    fields = _client_fields(payload)
    _apply(store, sid, fields)
    with store.connect() as db:
        store._audit(db, actor, sid, 'client.update', ', '.join(f'{k}={v}' for k, v in fields.items())[:400])
    return store.get_school(sid)


# ---------------------------------------------------------------------------- payments
def add_payment(store, sid, payload, actor):
    """Record a payment and extend the paid period by N months.

    Continuous service: the new period starts the day after the current one ends; if it lapsed long ago
    (or the client was on a trial), it starts today."""
    amount = require_int(payload.get('amount'), 'Сумма (сум)', 0, 10**12)
    months = require_int(payload.get('months'), 'Срок (мес.)', 1, 36)
    plan = payload.get('plan') or 'standard'
    if plan not in PLANS or plan == 'trial':
        raise InputError('Тариф: ' + ', '.join(p for p in PLANS if p != 'trial'))
    note = require_text(payload.get('note', ''), 'Комментарий', 200, allow_empty=True)
    try:
        paid_at = date.fromisoformat(payload.get('paid_at') or _today().isoformat())
    except ValueError:
        raise InputError('Дата оплаты: ГГГГ-ММ-ДД') from None
    school = store.get_school(sid)
    today = _today()
    current_end = date.fromisoformat(school['paid_until']) if school['paid_until'] else None
    if school['plan'] != 'trial' and current_end and current_end >= today - timedelta(days=1):
        start = current_end + timedelta(days=1)
    else:
        start = today
    end = add_months(start, months) - timedelta(days=1)
    with store.connect() as db:
        db.execute('INSERT INTO payments(school_id,amount,months,plan,paid_at,period_from,period_to,note,created_by,created_at) '
                   'VALUES(?,?,?,?,?,?,?,?,?,?)', (sid, amount, months, plan, paid_at.isoformat(), start.isoformat(),
                                                   end.isoformat(), note, (actor or {}).get('username', ''), iso(now_utc())))
        db.execute('UPDATE schools SET paid_until=?, plan=?, suspended=0 WHERE id=?', (end.isoformat(), plan, sid))
        store._audit(db, actor, sid, 'payment.add', f'{amount} сум, {months} мес., {start}..{end}')
    return {'school': store.get_school(sid), 'period_from': start.isoformat(), 'period_to': end.isoformat()}


def list_payments(store, sid=None, limit=500):
    q = ('SELECT p.*, s.name AS school_name FROM payments p JOIN schools s ON s.id=p.school_id'
         + (' WHERE p.school_id=?' if sid else '') + ' ORDER BY p.paid_at DESC, p.id DESC LIMIT ?')
    with store.connect() as db:
        return [dict(r) for r in db.execute(q, (sid, limit) if sid else (limit,))]


def delete_payment(store, pid, actor):
    """Undo a mistaken entry (only the client's latest payment): paid_until moves back to before it."""
    with store.connect() as db:
        p = db.execute('SELECT * FROM payments WHERE id=?', (pid,)).fetchone()
        if p is None:
            raise InputError('Оплата не найдена')
        if db.execute('SELECT 1 FROM payments WHERE school_id=? AND id>?', (p['school_id'], pid)).fetchone():
            raise InputError('Удалять можно только последнюю оплату клиента')
        prev_end = (date.fromisoformat(p['period_from']) - timedelta(days=1)).isoformat()
        db.execute('DELETE FROM payments WHERE id=?', (pid,))
        db.execute('UPDATE schools SET paid_until=? WHERE id=?', (prev_end, p['school_id']))
        store._audit(db, actor, p['school_id'], 'payment.delete', f"{p['amount']} сум, {p['period_from']}..{p['period_to']}")
    return {'deleted': True}


# ---------------------------------------------------------------------------- server health
def _dir_size(path: Path, limit=200000):
    total = n = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            n += 1
            if n > limit:
                return total
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def health(store, bot=None, version=None):
    db_path = Path(store.path)
    disk = shutil.disk_usage(db_path.parent)
    with store.connect() as db:
        sessions = db.execute('SELECT COUNT(*) FROM sessions WHERE expires_at>?', (iso(now_utc()),)).fetchone()[0]
        events_today = db.execute('SELECT COUNT(*) FROM events WHERE local_day=?', (_today().isoformat(),)).fetchone()[0]
        platform_chats = db.execute('SELECT COUNT(*) FROM tg_platform WHERE active=1').fetchone()[0]
    db_size = sum(p.stat().st_size for p in db_path.parent.glob(db_path.name + '*') if p.is_file())
    return {'uptime_seconds': int(time.time() - STARTED_AT), 'server_time': iso(now_utc()),
            'python': sys.version.split()[0], 'db_bytes': db_size, 'photos_bytes': _dir_size(store.photo_dir),
            'disk_total': disk.total, 'disk_free': disk.free, 'sessions': sessions, 'events_today': events_today,
            'telegram': {'status': bot.status if bot else 'disabled', 'error': bot.last_error if bot else '',
                         'platform_chats': platform_chats},
            'version': version}


# ---------------------------------------------------------------------------- Telegram: what the superadmin and client admins hear
def _fmt(d):
    return date.fromisoformat(d).strftime('%d.%m.%Y') if d else '—'


def platform_notifications(store, now=None, started_at=None):
    """[(chat_id, lang, template, fields)] for superadmins (de-duplicated by the bot through _dedupe)."""
    now = now or now_utc()
    local = now.astimezone(TZ)
    today = local.date()
    chats = store.tg_platform_chats()
    if not chats:
        return []
    items = []

    def to_all(key, fields):
        items.extend((chat, lang, key, dict(fields)) for chat, lang in chats)

    if started_at:
        to_all('srv_up', {'time': datetime.fromtimestamp(started_at, TZ).strftime('%d.%m %H:%M'),
                          '_dedupe': f'srvup:{int(started_at)}'})
    clients = list_clients(store, today)
    for c in clients:
        sub = c['subscription']
        left = sub['days_left']
        if sub['state'] in ('trial', 'active') and left in WARN_DAYS:
            to_all('sub_warn', {'client': c['name'], 'days': left, 'until': _fmt(sub['paid_until']),
                                'plan': PLAN_NAMES.get(sub['plan'], sub['plan']), 'phone': c['contact_phone'] or '—',
                                '_dedupe': f"subw:{c['id']}:{sub['paid_until']}:{left}"})
        elif sub['state'] == 'grace':
            to_all('sub_expired', {'client': c['name'], 'until': _fmt(sub['paid_until']), 'grace': _fmt(sub['grace_until']),
                                   'phone': c['contact_phone'] or '—', '_dedupe': f"sube:{c['id']}:{sub['paid_until']}"})
        elif sub['state'] == 'blocked':
            to_all('sub_blocked', {'client': c['name'], '_dedupe': f"subb:{c['id']}:{sub['paid_until']}"})
        # the worker is silent while some camera should be watching -> the school PC is off or offline
        if c['cameras'] and not sub['read_only']:
            try:
                windows = store.worker_schedule(c['id'])['windows']
            except Exception:  # noqa: BLE001 - one broken client must not stop the report
                windows = {}
            should_watch = any(from_iso(a) <= now <= from_iso(b) for spans in windows.values() for a, b in spans)
            seen = from_iso(c['worker_seen_at']) if c['worker_seen_at'] else None
            if should_watch and (seen is None or now - seen > OFFLINE_ALERT):
                to_all('client_offline', {'client': c['name'], 'phone': c['contact_phone'] or '—',
                                          'since': seen.astimezone(TZ).strftime('%d.%m %H:%M') if seen else 'никогда',
                                          '_dedupe': f"off:{c['id']}:{today}"})
    with store.connect() as db:
        apps = db.execute("SELECT * FROM applications WHERE status='new' AND created_at>=?",
                          (iso(now - timedelta(days=3)),)).fetchall()
    for a in apps:
        to_all('new_application', {'school': a['school_name'], 'city': a['city'] or '—', 'contact': a['contact_name'],
                                   'phone': a['phone'] or '—', '_dedupe': f"app:{a['id']}"})
    disk = shutil.disk_usage(Path(store.path).parent)
    if disk.free < 2 * 1024 ** 3 or disk.free / disk.total < 0.1:
        to_all('disk_low', {'free': f'{disk.free / 1024 ** 3:.1f} ГБ', '_dedupe': f'disk:{today}'})
    if local.strftime('%H:%M') >= DAILY_REPORT_AT:
        by_state = {}
        for c in clients:
            by_state[c['subscription']['state']] = by_state.get(c['subscription']['state'], 0) + 1
        soon = [f"• {c['name']} — до {_fmt(c['subscription']['paid_until'])}" for c in clients
                if c['subscription']['expiring'] and c['subscription']['state'] in ('trial', 'active')]
        cams = sum(c['cameras'] for c in clients)
        online = sum(c['cameras_online'] for c in clients)
        states = ', '.join(f'{STATE_NAMES.get(k, k)}: {v}' for k, v in sorted(by_state.items())) or 'нет'
        to_all('platform_daily', {'uptime': f'{(time.time() - STARTED_AT) / 3600:.1f} ч', 'clients': len(clients),
                                  'states': states, 'cameras': f'{online}/{cams}', 'soon': '\n'.join(soon) if soon else 'нет',
                                  'disk': f'{disk.free / 1024 ** 3:.1f} ГБ', '_dedupe': f'daily:{today}'})
    return items


def client_notifications(store, now=None):
    """Subscription reminders for each client's own admins (7/3/1/0 days before, then once when it lapsed)."""
    now = now or now_utc()
    today = now.astimezone(TZ).date()
    items = []
    for c in list_clients(store, today):
        sub = c['subscription']
        left = sub['days_left']
        if sub['state'] in ('trial', 'active') and left in WARN_DAYS:
            key, fields = 'client_sub_warn', {'days': left, 'until': _fmt(sub['paid_until']),
                                              '_dedupe': f"csubw:{c['id']}:{sub['paid_until']}:{left}"}
        elif sub['state'] == 'grace':
            key, fields = 'client_sub_expired', {'grace': _fmt(sub['grace_until']), '_dedupe': f"csube:{c['id']}:{sub['paid_until']}"}
        else:
            continue
        for chat, lang in store.tg_client_admin_chats(c['id']):
            items.append((chat, lang, key, dict(fields)))
    return items
