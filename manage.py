"""Administrative CLI: superadmin bootstrap, password reset, demo data, retention purge.

    python manage.py create-superadmin --username superadmin
    python manage.py set-password --username superadmin
    python manage.py seed-demo [--reset]
    python manage.py purge --days 365
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import random
import struct
import sys
import zlib
from datetime import datetime, timedelta
from pathlib import Path

import envfile

envfile.load()  # before core reads ATTENDANCE_TZ / ATTENDANCE_PBKDF2_ITERATIONS

from core import (TZ, Store, InputError, generate_password, iso, minute_key, now_utc)

ROOT = Path(__file__).resolve().parent
DEMO_SUFFIX = ' (тест)'


def open_store(args):
    path = Path(args.db)
    path.parent.mkdir(parents=True, exist_ok=True)
    return Store(path)


def ask_password(args):
    if args.password_env:
        value = os.environ.get(args.password_env)
        if not value:
            raise SystemExit(f'Переменная окружения {args.password_env} пуста')
        return value, False
    if args.prompt:
        first = getpass.getpass('Новый пароль (10+ символов): ')
        if first != getpass.getpass('Повторите пароль: '):
            raise SystemExit('Пароли не совпадают')
        return first, False
    return generate_password(16), True


def cmd_create_superadmin(args):
    store = open_store(args)
    password, generated = ask_password(args)
    result = store.create_user({'username': args.username, 'full_name': args.full_name or 'Супер-администратор',
                                'role': 'superadmin', 'password': password})
    print(f"Супер-админ создан: {result['user']['username']}")
    if generated:
        print(f'Пароль (показывается один раз, сохраните): {password}')


def cmd_set_password(args):
    store = open_store(args)
    password, generated = ask_password(args)
    store.set_password(args.username, password)
    print(f'Пароль пользователя {args.username} обновлён, все его сессии завершены.')
    if generated:
        print(f'Новый пароль (показывается один раз): {password}')


def cmd_worker_config(args):
    """Create a device token + a ready-to-fill config with every camera of the school."""
    store = open_store(args)
    school = store.get_school(args.school_id)
    # Cameras are optional: the worker takes sources from the panel, and recorder channels are found through the
    # worker itself («Каналы»), so a new school starts with an empty list.
    cameras = [c for c in store.list_cameras(args.school_id) if c['kind'] != 'observe']
    out = Path(args.out) if args.out else ROOT / 'data' / f'cameras-school-{args.school_id}.json'
    if out.exists() and not args.force:
        raise SystemExit(f'{out} уже существует. Используйте --force, чтобы перезаписать (старый токен останется активным).')
    token = store.create_token(args.school_id, {'name': f'AI worker ({out.name})'})['token']
    config = {
        'api': args.api,
        'token': token,
        'cameras': {c['camera_key']: 'rtsp://USER:PASSWORD@CAMERA_IP:554/Streaming/Channels/101' for c in cameras},
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f"Клиент: {school['name']}")
    print(f'Конфиг: {out}  (в .gitignore; содержит токен — не пересылайте его)')
    if cameras:
        print('Камеры из панели воркер возьмёт сам. RTSP-адреса в конфиге нужны только для камер без источника в панели.')
    else:
        print('Камер пока нет: запустите воркер, затем в кабинете «Камеры» → «Добавить камеры».')
    print('Скопируйте этот файл на компьютер с AI (папка data) и запустите:')
    print(f'  .venv\\Scripts\\python face_worker.py --config "{out}"')
    print('  или автозапуск: powershell -ExecutionPolicy Bypass -File scripts\\install_autostart.ps1')


def cmd_purge(args):
    print(open_store(args).purge(args.days))


# ----------------------------------------------------------------------------- staff import from a Word table
_W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
_R = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
_A = '{http://schemas.openxmlformats.org/drawingml/2006/main}'
_HEADERS = {'num': ('№', 'n', 't/r', '#'), 'name': ('f.i.sh', 'fish', 'фио', 'f.i.o', 'fio'),
            'position': ('lavozim', 'должност', 'position', 'fan'), 'code': ('pnfl', 'pinfl', 'пинфл', 'jshshir', 'код'),
            'photo': ('rasm', 'фото', 'photo', 'surat')}


def parse_staff_docx(path):
    """Rows of the first table that has an 'F.I.Sh / ФИО' header: [{'num','name','position','code','photo': bytes|None}]."""
    import zipfile
    from xml.etree import ElementTree as ET
    with zipfile.ZipFile(path) as z:
        rels = {r.get('Id'): r.get('Target') for r in ET.fromstring(z.read('word/_rels/document.xml.rels'))}
        body = ET.fromstring(z.read('word/document.xml'))

        def cell(tc):
            text = ' '.join(''.join(t.text or '' for t in tc.iter(_W + 't')).split())
            blips = [rels.get(b.get(_R + 'embed')) for b in tc.iter(_A + 'blip')]
            image = None
            if blips and blips[0]:
                member = 'word/' + blips[0].lstrip('/').removeprefix('word/')
                info = z.getinfo(member)
                if info.file_size <= 20 * 1024 * 1024:
                    image = z.read(member)
            return text, image

        for tbl in body.iter(_W + 'tbl'):
            rows = [[cell(tc) for tc in tr.findall(_W + 'tc')] for tr in tbl.iter(_W + 'tr')]
            if not rows:
                continue
            header = [t.lower() for t, _ in rows[0]]
            cols = {}
            for key, names in _HEADERS.items():
                for i, h in enumerate(header):
                    if key not in cols and any(n == h or (len(n) > 2 and n in h) for n in names):
                        cols[key] = i
            if 'name' not in cols:
                continue
            out = []
            for r in rows[1:]:
                get = lambda k: r[cols[k]] if k in cols and cols[k] < len(r) else ('', None)  # noqa: E731
                name = get('name')[0]
                if not name:
                    continue
                photo = get('photo')[1] or next((img for _, img in r if img), None)
                out.append({'num': get('num')[0], 'name': name, 'position': get('position')[0],
                            'code': get('code')[0].replace(' ', ''), 'photo': photo})
            return out
    raise SystemExit('В документе не найдена таблица с колонкой «F.I.Sh / ФИО»')


def _parse_ranges(spec):
    picked = set()
    for part in (spec or '').split(','):
        part = part.strip()
        if '-' in part:
            a, b = part.split('-', 1)
            picked.update(range(int(a), int(b) + 1))
        elif part:
            picked.add(int(part))
    return picked


def prepare_reference_photo(data, min_height=480):
    """Small passport-style pictures (~120x160 in Word tables) are upscaled so the face is >60 px:
    the AI worker rejects smaller reference faces. Needs OpenCV (the .venv of the AI worker)."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return data
    image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None or image.shape[0] >= min_height:
        return data
    scale = min_height / image.shape[0]
    image = cv2.resize(image, (round(image.shape[1] * scale), min_height), interpolation=cv2.INTER_CUBIC)
    ok, buf = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, 95])
    return buf.tobytes() if ok else data


def cmd_import_staff(args):
    store = open_store(args)
    school = store.get_school(args.school_id)
    people = parse_staff_docx(args.file)
    if args.rows:
        wanted = _parse_ranges(args.rows)
        people = [p for p in people if p['num'].rstrip('.').isdigit() and int(p['num'].rstrip('.')) in wanted]
    if not people:
        raise SystemExit('Нет строк для импорта (проверьте --rows)')
    existing = {s['code']: s for s in store.list_staff(args.school_id)}
    print(f"Клиент: {school['name']}. Строк к импорту: {len(people)}")
    if not args.apply:
        for p in people:
            action = 'обновить' if p['code'] in existing else 'создать'
            print(f"  {p['num']:>3}  {action:8} {p['name']} — {p['position']}  фото: {'да' if p['photo'] else 'НЕТ'}")
        print('Это предпросмотр. Добавьте --apply --consent-confirmed, чтобы записать.')
        return
    if not args.consent_confirmed:
        raise SystemExit('Нужен флаг --consent-confirmed: письменные согласия сотрудников на обработку фото получены')
    created = updated = photos = 0
    for p in people:
        code = p['code'] or None
        if code and code in existing:
            pid = existing[code]['id']
            store.update_staff(args.school_id, pid, {'full_name': p['name'], 'position': p['position']})
            updated += 1
        else:
            pid = store.create_staff(args.school_id, {'code': code, 'full_name': p['name'], 'position': p['position'],
                                                      'consent_confirmed': True})['id']
            created += 1
        if p['photo']:
            data = prepare_reference_photo(p['photo'])
            known = {ph['id'] for ph in (existing.get(code) or {}).get('photos', [])}
            with store.connect() as db:
                dup = db.execute('SELECT 1 FROM photos WHERE student_id=? AND sha256=?',
                                 (pid, hashlib.sha256(data).hexdigest())).fetchone()
            if not dup and len(known) < 5:
                try:
                    store.add_photo(args.school_id, pid, data)
                    photos += 1
                except InputError as exc:
                    print(f"  ! {p['name']}: фото не принято: {exc}")
    print(f'Готово: создано {created}, обновлено {updated}, новых фото {photos}.')
    print('Проверка фото AI-воркером: .venv\\Scripts\\python face_worker.py --config data\\cameras-school-N.json --check-photos')


# ----------------------------------------------------------------------------- synthetic avatars
def _png(width, height, rows):
    raw = b''.join(b'\x00' + bytes(r) for r in rows)

    def chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xffffffff)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw, 6)) + chunk(b'IEND', b''))


def synthetic_avatar(seed: str, size=128):
    """Cartoon placeholder (NOT a real face). Lets the UI be tested without photos of real people."""
    h = hashlib.sha256(seed.encode()).digest()
    bg = (60 + h[0] % 120, 80 + h[1] % 120, 110 + h[2] % 120)
    skin = [(241, 205, 170), (224, 180, 140), (198, 150, 110), (160, 115, 85)][h[3] % 4]
    hair = [(40, 30, 25), (90, 60, 35), (20, 20, 20), (150, 100, 50)][h[4] % 4]
    shirt = (h[5] % 200 + 30, h[6] % 200 + 30, h[7] % 200 + 30)
    c = size / 2
    rows = []
    for y in range(size):
        row = bytearray()
        for x in range(size):
            px = bg
            dx, dy = x - c, y - size * 0.44
            if (x - c) ** 2 + (y - size * 1.05) ** 2 < (size * 0.42) ** 2:
                px = shirt
            if dx * dx / (size * 0.27) ** 2 + dy * dy / (size * 0.32) ** 2 < 1:
                px = skin
                if dy < -size * 0.13:
                    px = hair
                if ((x - c + size * 0.1) ** 2 + (y - size * 0.42) ** 2 < (size * 0.035) ** 2 or
                        (x - c - size * 0.1) ** 2 + (y - size * 0.42) ** 2 < (size * 0.035) ** 2):
                    px = (30, 30, 40)
                if size * 0.55 < y < size * 0.58 and abs(dx) < size * 0.08:
                    px = (170, 70, 70)
            row.extend(px)
        rows.append(row)
    return _png(size, size, rows)


# ----------------------------------------------------------------------------- demo seed
DEMO_STAFF = [('Каримов Азиз', 'Менеджер'), ('Юсупова Мадина', 'Бухгалтер'), ('Рахимов Тимур', 'Инженер'), ('Алиева Севара', 'HR'),
              ('Назаров Жасур', 'Менеджер'), ('Хасанова Нилуфар', 'Юрист'), ('Турсунов Бобур', 'Инженер'), ('Абдуллаева Дилноза', 'Оператор'),
              ('Исмоилов Рустам', 'Водитель'), ('Ахмедова Камила', 'Дизайнер'), ('Сафаров Шерзод', 'Директор'), ('Мирзаева Малика', 'Оператор'),
              ('Холматов Отабек', 'Инженер'), ('Усмонова Зарина', 'Кассир')]


def _demo_snap(seed, moment, camera):
    """Cartoon stand-in for a pass photo (needs Pillow; without it the demo simply has no photos of passes)."""
    try:
        from io import BytesIO
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    face = Image.open(BytesIO(synthetic_avatar(seed, 200))).convert('RGB')
    shade = 214 if 'Вход' in camera else 176
    img = Image.new('RGB', (300, 380), (shade, shade, shade - 8))
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 300, 300, 380), fill=(shade - 50, shade - 52, shade - 60))
    draw.rectangle((24, 20, 70, 300), fill=(shade - 28, shade - 26, shade - 24))
    img.paste(face.resize((230, 230)), (35, 110))
    draw.text((10, 8), moment.strftime('%d.%m.%Y %H:%M:%S'), fill=(20, 20, 20))
    out = BytesIO()
    img.save(out, 'JPEG', quality=80)
    return out.getvalue()


def cmd_seed_demo(args):
    """One demo organisation with two gate cameras and three weeks of passes."""
    store = open_store(args)
    rnd = random.Random(args.random_seed)
    demo = [s for s in store.list_schools() if s['name'].endswith(DEMO_SUFFIX)]
    if demo and not args.reset:
        raise SystemExit('Тестовая организация уже существует. Запустите с --reset, чтобы пересоздать её.')
    for s in demo:
        store.delete_school(s['id'])
    name = 'Компания «Намуна»' + DEMO_SUFFIX
    sid = store.create_school({'name': name, 'city': 'Ташкент'})['id']
    store.update_school(sid, {'staff_start': '08:30', 'staff_end': '17:30', 'staff_workdays': [1, 2, 3, 4, 5]})
    cams = {}
    for key, title, kind in (('demo_in', 'Вход, 1 этаж', 'entry'), ('demo_out', 'Выход, 1 этаж', 'exit'), ('demo_hall', 'Коридор', 'observe')):
        cams[key] = store.create_camera(sid, {'camera_key': key, 'name': title, 'room': title, 'kind': kind})['id']
    for u in store.list_users():
        if u['username'].lower() == 'demo_admin':
            store.delete_user(u['id'], {'id': 0, 'role': 'superadmin', 'username': 'seed'})
    password = store.create_user({'username': 'demo_admin', 'role': 'school_admin', 'school_id': sid, 'full_name': 'Директор (тест)'})['password']
    people = []
    for n, (full_name, position) in enumerate(DEMO_STAFF):
        person = store.create_staff(sid, {'full_name': full_name, 'position': position, 'consent_confirmed': True})
        store.add_photo(sid, person['id'], synthetic_avatar(person['code']), face_status='ok')
        people.append((n, person['code']))
    now, today, uptime = now_utc(), datetime.now(TZ).date(), set()

    def at(day, hhmm, spread=0):
        return (datetime.combine(day, datetime.strptime(hhmm, '%H:%M').time(), TZ)
                + timedelta(minutes=rnd.randint(-spread, spread) if spread else 0, seconds=rnd.randint(0, 59)))

    def seen(code, cam, title, moment, confidence=None):
        if moment <= now:
            store.ingest(sid, {'camera_key': cam, 'event_uid': f'seed-{code}-{int(moment.timestamp())}', 'event_type': 'face_match',
                               'verification_method': 'ai_face', 'person_code': code, 'confidence': confidence or round(rnd.uniform(0.5, 0.8), 3),
                               'observed_at': moment.isoformat()}, _demo_snap(code, moment, title))
    for back in range(20, -1, -1):
        day = today - timedelta(days=back)
        if day.isoweekday() > 5:
            continue
        t = at(day, '06:30')
        while t < min(now, at(day, '21:00')):
            uptime.add((cams['demo_in'], minute_key(t)))
            t += timedelta(minutes=1)
        for n, code in people:
            roll = rnd.random()
            if roll < 0.05 or (n == 8 and back < 2):
                continue  # did not come
            seen(code, 'demo_in', 'Вход', at(day, '08:20', 14) + timedelta(minutes=35 if roll > 0.88 else 0))
            if rnd.random() < 0.7:  # lunch outside
                out = at(day, '12:45', 20)
                seen(code, 'demo_out', 'Выход', out)
                seen(code, 'demo_in', 'Вход', out + timedelta(minutes=rnd.randint(18, 62)))
            if roll < 0.12:
                seen(code, 'demo_out', 'Выход', at(day, '15:20', 20))  # left early
            elif rnd.random() < 0.94:
                seen(code, 'demo_out', 'Выход', at(day, '17:44', 13))
    seen(people[5][1], 'demo_in', 'Вход', now - timedelta(minutes=8), 0.39)  # one doubtful match to review
    with store.connect() as db:
        db.executemany('INSERT OR IGNORE INTO camera_uptime(camera_id,minute) VALUES(?,?)', sorted(uptime))
        db.execute("UPDATE cameras SET last_seen_at=?,last_ok=1 WHERE school_id=? AND kind<>'observe'", (iso(now), sid))
    print(f'Создано: {name}. Лица нарисованы, это не реальные люди.')
    print(f'Вход в кабинет (показывается один раз): demo_admin / {password}')


def main(argv=None):
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    parser = argparse.ArgumentParser(description='Camera Attendance AI administration')
    parser.add_argument('--db', default=str(ROOT / 'data' / 'platform.sqlite3'))
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('create-superadmin')
    p.add_argument('--username', required=True)
    p.add_argument('--full-name')
    p.add_argument('--prompt', action='store_true', help='Ввести пароль вручную (иначе генерируется)')
    p.add_argument('--password-env', help='Взять пароль из переменной окружения')
    p.set_defaults(fn=cmd_create_superadmin)
    p = sub.add_parser('set-password')
    p.add_argument('--username', required=True)
    p.add_argument('--prompt', action='store_true')
    p.add_argument('--password-env')
    p.set_defaults(fn=cmd_set_password)
    p = sub.add_parser('seed-demo', help='Создать тестовую организацию с сотрудниками и проходами')
    p.add_argument('--reset', action='store_true', help='Удалить и пересоздать ранее созданную тестовую организацию')
    p.add_argument('--random-seed', type=int, default=None)
    p.set_defaults(fn=cmd_seed_demo)
    p = sub.add_parser('worker-config', help='Создать токен и конфиг AI-воркера со всеми камерами клиента')
    p.add_argument('--school-id', type=int, required=True)
    p.add_argument('--api', default='http://127.0.0.1:8080')
    p.add_argument('--out')
    p.add_argument('--force', action='store_true')
    p.set_defaults(fn=cmd_worker_config)
    p = sub.add_parser('purge', help='Удалить проходы и отметки старше N дней')
    p.add_argument('--days', type=int, default=365)
    p.set_defaults(fn=cmd_purge)
    p = sub.add_parser('import-staff', help='Импорт сотрудников (ФИО, должность, ПИНФЛ, фото) из таблицы Word .docx')
    p.add_argument('--school-id', type=int, required=True)
    p.add_argument('--file', required=True, help='Путь к .docx')
    p.add_argument('--rows', help='Номера строк по колонке №, например 11-36 или 1,3,5-9')
    p.add_argument('--apply', action='store_true', help='Записать (без флага — только предпросмотр)')
    p.add_argument('--consent-confirmed', action='store_true', help='Письменные согласия сотрудников получены')
    p.set_defaults(fn=cmd_import_staff)
    args = parser.parse_args(argv)
    try:
        args.fn(args)
    except InputError as exc:
        raise SystemExit(f'Ошибка: {exc}')


if __name__ == '__main__':
    main()
