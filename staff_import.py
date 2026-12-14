"""Staff (teachers / employees) import from the client's own files: CSV, XLSX (photos placed in cells are picked up)
or a Word .docx table with photos. Columns are found by their headers: ФИО, Должность, Телефон, Код (ПИНФЛ / табельный), Фото.

Stdlib only, defensive like imports.py: size limits, row limits, xml.etree (no external entities), no archive paths used.
"""
from __future__ import annotations

import hashlib
import io
import posixpath
import re
import zipfile
from xml.etree import ElementTree

import imports
from core import InputError, normalize_phone, require_code

MAX_FILE = 25 * 1024 * 1024          # a Word table with ~200 passport photos
MAX_BODY = MAX_FILE * 4 // 3 + 64 * 1024  # base64 in JSON
MAX_UNPACKED = 120 * 1024 * 1024
MAX_PEOPLE = 2000
MAX_PHOTOS_PER_PERSON = 5
TEMPLATE_CSV = '﻿ФИО;Должность;Телефон;Код\nКаримов Азиз Анварович;Учитель математики;+998 90 123 45 67;T-0001\n'

_HEADERS = {
    'full_name': ('фио', 'fio', 'fish', 'fio', 'fullname', 'ismfamiliya', 'familiyaism', 'сотрудник', 'учитель', 'employee',
                  "o'qituvchi", 'oqituvchi', 'xodim', 'name', 'имя'),
    'position': ('должность', 'lavozim', 'position', 'fan', 'предмет', 'role'),
    'phone': ('телефон', 'phone', 'tel', 'telefon', 'mobile', 'мобильный', 'номертелефона', 'telefonraqami'),
    'code': ('код', 'code', 'pinfl', 'пинфл', 'jshshir', 'табельный', 'табельныйномер', 'id', 'tabelnomer'),
    'photo': ('фото', 'photo', 'rasm', 'surat', 'фотография'),
    'num': ('№', 'n', 'tr', '#', 'п/п', 'пп'),
}

_W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
_R = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
_A = '{http://schemas.openxmlformats.org/drawingml/2006/main}'
_XDR = '{http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing}'
_REL = '{http://schemas.openxmlformats.org/package/2006/relationships}'


def _norm(text):
    return re.sub(r"[\s_\-.:'`’()]", '', (text or '').strip().lower())


def map_columns(header):
    """{field: index} from a header row; exact match first, then 'contains' for longer aliases."""
    normalized = [_norm(h) for h in header]
    cols = {}
    for field, names in _HEADERS.items():
        keys = [_norm(n) for n in names]
        for exact in (True, False):
            for i, h in enumerate(normalized):
                if field in cols or i in cols.values() or not h:
                    continue
                if (h in keys) if exact else any(len(k) > 3 and k in h for k in keys):
                    cols[field] = i
    return cols


def _zip(data):
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise imports.ImportError_('Файл повреждён или не является .xlsx/.docx') from None
    if sum(i.file_size for i in zf.infolist()) > MAX_UNPACKED or len(zf.infolist()) > 5000:
        raise imports.ImportError_('Файл слишком большой после распаковки')
    return zf


def _member(zf, base, target):
    """Resolve a relationship target against the part's folder; only members that exist in the archive."""
    if not target:
        return None
    path = posixpath.normpath(posixpath.join(base, target)) if not target.startswith('/') else target.lstrip('/')
    try:
        zf.getinfo(path)
    except KeyError:
        return None
    return path


def _rels(zf, part):
    folder, name = posixpath.split(part)
    rels_path = posixpath.join(folder, '_rels', name + '.rels')
    try:
        root = ElementTree.fromstring(zf.read(rels_path))
    except KeyError:
        return {}
    return {r.get('Id'): _member(zf, folder, r.get('Target')) for r in root.iter(_REL + 'Relationship')
            if r.get('TargetMode') != 'External'}


def _image(zf, member):
    if not member:
        return None
    if zf.getinfo(member).file_size > imports.MAX_PHOTO_BYTES:
        return None
    data = zf.read(member)
    return data if data[:3] == b'\xff\xd8\xff' or data[:8] == b'\x89PNG\r\n\x1a\n' else None


def read_docx(data):
    """[(cells_text, first_image_in_row)] of the first table that has a ФИО column."""
    zf = _zip(data)
    try:
        body = ElementTree.fromstring(zf.read('word/document.xml'))
    except KeyError:
        raise imports.ImportError_('Это не документ Word (.docx)') from None
    rels = _rels(zf, 'word/document.xml')
    for tbl in body.iter(_W + 'tbl'):
        rows = []
        for tr in tbl.iter(_W + 'tr'):
            texts, image = [], None
            for tc in tr.findall(_W + 'tc'):
                texts.append(' '.join(''.join(t.text or '' for t in tc.iter(_W + 't')).split()))
                if image is None:
                    for blip in tc.iter(_A + 'blip'):
                        image = _image(zf, rels.get(blip.get(_R + 'embed')))
                        if image:
                            break
            rows.append((texts, image))
        if rows and 'full_name' in map_columns(rows[0][0]):
            return rows
    raise imports.ImportError_('В документе нет таблицы с колонкой «ФИО»')


def xlsx_images(data):
    """{row_index (0-based): image bytes} for pictures placed over cells of the first sheet."""
    zf = _zip(data)
    sheets = sorted((n for n in zf.namelist() if re.fullmatch(r'xl/worksheets/sheet\d+\.xml', n)),
                    key=lambda n: int(re.search(r'(\d+)\.xml$', n).group(1)))
    if not sheets:
        return {}
    out = {}
    for drawing in _rels(zf, sheets[0]).values():
        if not drawing or not drawing.startswith('xl/drawings/'):
            continue
        rels = _rels(zf, drawing)
        root = ElementTree.fromstring(zf.read(drawing))
        for anchor in list(root.iter(_XDR + 'twoCellAnchor')) + list(root.iter(_XDR + 'oneCellAnchor')):
            row = anchor.find(f'{_XDR}from/{_XDR}row')
            blip = next(anchor.iter(_A + 'blip'), None)
            if row is None or blip is None or not (row.text or '').isdigit():
                continue
            image = _image(zf, rels.get(blip.get(_R + 'embed')))
            if image and int(row.text) not in out:
                out[int(row.text)] = image
    return out


def parse(filename, data):
    """-> ([{'row', 'code', 'full_name', 'position', 'phone', 'photo'}], [{'row', 'error'}])"""
    if not data:
        raise InputError('Пустой файл')
    if len(data) > MAX_FILE:
        raise InputError('Файл больше 25 МБ')
    name = (filename or '').lower()
    is_zip = data[:2] == b'PK'
    try:
        if name.endswith('.docx') or (is_zip and b'word/document.xml' in data[:4096] + data[-65536:]):
            table = read_docx(data)
        elif is_zip:  # .xlsx, possibly with photos, so the 5 MB limit of plain tables does not apply
            _zip(data)
            texts = [[(c or '').strip() for c in r] for r in imports.read_xlsx(data)]
            images = xlsx_images(data)
            table = [(row, images.get(i)) for i, row in enumerate(texts)]
        else:
            table = [(row, None) for row in imports.read_table(name if name.endswith(('.csv', '.txt')) else 'staff.csv', data)]
    except imports.ImportError_ as exc:
        raise InputError(str(exc)) from None
    except (ElementTree.ParseError, KeyError, zipfile.BadZipFile, ValueError):
        raise InputError('Не удалось прочитать файл — сохраните его заново как .xlsx, .csv или .docx') from None
    if not table:
        raise InputError('Таблица пустая')
    cols = map_columns(table[0][0])
    if 'full_name' not in cols:
        raise InputError('Не найдена колонка «ФИО» (первая строка таблицы — заголовки)')
    rows, errors = [], []
    for n, (cells, image) in enumerate(table[1:], start=2):
        get = lambda f: (cells[cols[f]] if f in cols and cols[f] < len(cells) else '').strip()  # noqa: E731
        full_name = ' '.join(get('full_name').split())
        if not full_name:
            continue
        if len(rows) >= MAX_PEOPLE:
            errors.append({'row': n, 'error': f'Не больше {MAX_PEOPLE} сотрудников за один импорт'})
            break
        item = {'row': n, 'full_name': full_name[:120], 'position': ' '.join(get('position').split())[:80],
                'code': None, 'phone': '', 'photo': image}
        try:
            code = get('code').replace(' ', '')
            item['code'] = require_code(code, 'Код') if code else None
            item['phone'] = normalize_phone(get('phone'))
        except InputError as exc:
            errors.append({'row': n, 'error': f'{full_name}: {exc}'})
            continue
        rows.append(item)
    if not rows and not errors:
        raise InputError('В таблице нет ни одного сотрудника')
    return rows, errors


def apply(store, sid, rows, actor=None, dry_run=True, consent=False):
    """Upsert: the same code -> update; no code but the same ФИО -> update; otherwise create. Photos are added
    (duplicates skipped, at most 5 per person) and then checked by the AI worker like manually uploaded ones."""
    if not dry_run and consent is not True:
        raise InputError('Подтвердите, что письменные согласия сотрудников на обработку фото получены')
    existing = store.list_staff(sid)
    by_code = {s['code']: s for s in existing}
    by_name = {}
    for s in existing:
        by_name.setdefault(s['full_name'].casefold(), s)
    with store.connect() as db:
        foreign_codes = {r['code'] for r in db.execute("SELECT s.code FROM students s JOIN classes c ON c.id=s.class_id "
                                                       "WHERE s.school_id=? AND c.kind<>'staff'", (sid,))}
    result = {'dry_run': dry_run, 'created': 0, 'updated': 0, 'photos': 0, 'rows': [], 'errors': []}
    seen = set()
    for item in rows:
        if item['code'] and item['code'] in foreign_codes:
            result['errors'].append({'row': item['row'], 'error': f"{item['full_name']}: код {item['code']} уже занят учеником"})
            continue
        match = by_code.get(item['code']) if item['code'] else by_name.get(item['full_name'].casefold())
        key = match['id'] if match else (item['code'] or item['full_name'].casefold())
        if key in seen:
            result['errors'].append({'row': item['row'], 'error': f"{item['full_name']}: дубликат строки в файле"})
            continue
        seen.add(key)
        action = 'update' if match else 'create'
        result['rows'].append({'row': item['row'], 'action': action, 'full_name': item['full_name'], 'position': item['position'],
                               'phone': item['phone'], 'code': item['code'] or (match or {}).get('code'), 'photo': bool(item['photo'])})
        if dry_run:
            result['created' if action == 'create' else 'updated'] += 1
            continue
        try:
            if match:
                payload = {'full_name': item['full_name']}
                if item['position']:
                    payload['position'] = item['position']
                if item['phone']:
                    payload['phone'] = item['phone']
                store.update_staff(sid, match['id'], payload, actor)
                pid, photos = match['id'], match['photos']
                result['updated'] += 1
            else:
                pid = store.create_staff(sid, {'code': item['code'], 'full_name': item['full_name'], 'position': item['position'],
                                               'phone': item['phone'], 'consent_confirmed': True}, actor)['id']
                photos = []
                result['created'] += 1
        except InputError as exc:
            result['errors'].append({'row': item['row'], 'error': f"{item['full_name']}: {exc}"})
            continue
        if item['photo'] and sum(p['source'] == 'manual' for p in photos) < MAX_PHOTOS_PER_PERSON:
            with store.connect() as db:
                dup = db.execute('SELECT 1 FROM photos WHERE student_id=? AND sha256=?',
                                 (pid, hashlib.sha256(item['photo']).hexdigest())).fetchone()
            if not dup:
                try:
                    store.add_photo(sid, pid, item['photo'], actor)
                    result['photos'] += 1
                except InputError as exc:
                    result['errors'].append({'row': item['row'], 'error': f"{item['full_name']}: фото не принято — {exc}"})
    if not dry_run:
        with store.connect() as db:
            store._audit(db, actor, sid, 'staff.import',
                         f"создано {result['created']}, обновлено {result['updated']}, фото {result['photos']}")
    return result
