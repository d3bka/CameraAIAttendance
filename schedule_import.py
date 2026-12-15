"""Schedule import (stdlib only): turn a school's existing timetable file into lessons.

Accepted inputs
* flat table (.xlsx/.csv): one lesson per row - класс; день; урок № and/or время; предмет; учитель; кабинет
* school grid (.xlsx/.csv) - the way timetables are usually printed: rows = day + lesson number,
  one column per class, cell = "Математика / Иванова / каб. 12" (lines or slashes)
* aSc Timetables XML export (File -> Export -> aSc XML)

The parser returns plain lesson dicts; matching classes/cameras and writing is done by core.Store.
"""
from __future__ import annotations

import re
from xml.etree import ElementTree

import imports
from imports import ImportError_

MAX_PERIODS = 16

_DAYS = {
    1: ('понедельник', 'пн', 'пон', 'monday', 'mon', 'mo', 'dushanba', 'du', 'душанба', 'ду'),
    2: ('вторник', 'вт', 'вто', 'tuesday', 'tue', 'tu', 'seshanba', 'se', 'сешанба', 'се'),
    3: ('среда', 'ср', 'сре', 'wednesday', 'wed', 'we', 'chorshanba', 'ch', 'чоршанба', 'чор'),
    4: ('четверг', 'чт', 'чет', 'thursday', 'thu', 'th', 'payshanba', 'pa', 'пайшанба', 'па'),
    5: ('пятница', 'пт', 'пят', 'friday', 'fri', 'fr', 'juma', 'ju', 'жума', 'жу'),
    6: ('суббота', 'сб', 'суб', 'saturday', 'sat', 'sa', 'shanba', 'sh', 'шанба', 'ша'),
    7: ('воскресенье', 'вс', 'вос', 'sunday', 'sun', 'su', 'yakshanba', 'ya', 'якшанба', 'як'),
}
DAY_NAMES = {name: n for n, names in _DAYS.items() for name in names}
DAY_SHORT = {1: 'Пн', 2: 'Вт', 3: 'Ср', 4: 'Чт', 5: 'Пт', 6: 'Сб', 7: 'Вс'}

ALIASES = {
    'class': ['класс', 'class', 'sinf', 'группа', 'guruh', 'grade', 'group'],
    'day': ['день', 'деньнедели', 'day', 'weekday', 'kun', 'haftakuni', 'хафтакуни', 'кун'],
    'period': ['урок', 'номерурока', 'урок№', '№урока', '№', 'n', 'period', 'para', 'пара', 'dars', 'darsraqami', 'дарс', 'lesson'],
    'time': ['время', 'time', 'vaqt', 'вақт', 'звонок', 'звонки', 'qongiroq'],
    'start': ['начало', 'start', 'с', 'from', 'boshlanishi', 'бошланиши'],
    'end': ['конец', 'окончание', 'end', 'по', 'to', 'tugashi', 'тугаши'],
    'subject': ['предмет', 'subject', 'fan', 'фан', 'дисциплина'],
    'teacher': ['учитель', 'преподаватель', 'teacher', 'oqituvchi', 'ўқитувчи', 'укитувчи'],
    'room': ['кабинет', 'каб', 'room', 'аудитория', 'xona', 'хона', 'classroom'],
}

_LAT = {'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'e', 'ж': 'j', 'з': 'z', 'и': 'i', 'й': 'y',
        'к': 'k', 'л': 'l', 'м': 'm', 'н': 'n', 'о': 'o', 'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u', 'ф': 'f',
        'х': 'x', 'ц': 'c', 'ч': 'ch', 'ш': 'sh', 'щ': 'sh', 'ы': 'y', 'э': 'e', 'ю': 'yu', 'я': 'ya', 'ў': 'o',
        'қ': 'q', 'ғ': 'g', 'ҳ': 'h'}
CLASS_RE = re.compile(r'^\s*(\d{1,2})\s*[-–—\s]?\s*["«“\'(]?\s*([A-Za-zА-Яа-яЁёЎўҚқҒғҲҳ]{1,2})?\s*["»”\')]?\s*(?:класс|кл\.?|sinf)?\s*$', re.I)
ROOM_RE = re.compile(r'(?:каб(?:инет)?|ауд(?:итория)?|xona|хона|room|rm)\.?\s*№?\s*([\w\-]{1,10})', re.I)
TIME_RE = re.compile(r'(\d{1,2})[:.](\d{2})')


def _norm(header):
    return re.sub(r"[\s_\-.:'`’ʻʼ]", '', (header or '').strip().lower())


def _latin(text):
    return ''.join(_LAT.get(ch, ch) for ch in text)


def class_key(name):
    """'5-А', '5 «а»', '5A', '5-a класс' -> '5a'. Other names -> normalized latin text."""
    text = (name or '').strip()
    m = CLASS_RE.match(text)
    if m:
        return m.group(1).lstrip('0') + _latin((m.group(2) or '').lower())
    return _latin(re.sub(r'[\s\-–—_"«»“”\'.]', '', text.lower()))


def room_key(room):
    """'каб. 12', 'Кабинет №12', '12' -> '12'."""
    text = (room or '').strip().lower()
    m = ROOM_RE.search(text)
    if m:
        text = m.group(1)
    return _latin(re.sub(r'[\s№#.\-]', '', text))


def parse_day(value):
    v = _norm(value).rstrip(',')
    if not v:
        return None
    if v.isdigit():
        return int(v) if 1 <= int(v) <= 7 else None
    return DAY_NAMES.get(v)


def _hhmm(value):
    """'8:00' / '08.00' / Excel time fraction '0.333333' -> 'HH:MM' or None."""
    v = (value or '').strip()
    m = TIME_RE.fullmatch(v)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
    else:
        try:
            f = float(v.replace(',', '.'))
        except ValueError:
            return None
        if not 0 < f < 1:
            return None
        hh, mm = divmod(round(f * 1440), 60)
    if hh > 23 or mm > 59:
        return None
    return f'{hh:02d}:{mm:02d}'


def parse_span(value):
    """'08:00-08:45' / '8.00 – 8.45' -> ('08:00', '08:45') or (None, None)."""
    found = TIME_RE.findall(value or '')
    if len(found) >= 2:
        return _hhmm(f'{found[0][0]}:{found[0][1]}'), _hhmm(f'{found[1][0]}:{found[1][1]}')
    return None, None


def _period(value):
    m = re.match(r'^\s*(\d{1,2})\s*(?:[-–.)]|-?й|-?ый|-?ой|урок|dars|para)?', value or '', re.I)
    if m and 1 <= int(m.group(1)) <= MAX_PERIODS:
        return int(m.group(1))
    return None


def split_cell(text):
    """'Математика\\nИванова А.\\nкаб. 12' / 'Математика / Иванова / 12' -> (subject, teacher, room)."""
    text = (text or '').replace('\r', '\n').strip()
    room = ''
    m = ROOM_RE.search(text)
    if m:
        room = m.group(1)
        text = (text[:m.start()] + text[m.end():]).strip()
    parts = [p.strip(' ,;()') for p in re.split(r'\n|/|\|', text) if p.strip(' ,;()')]
    if not parts:
        return '', '', room
    teacher = ''
    for p in parts[1:]:
        if not room and re.fullmatch(r'\d{1,4}[A-Za-zА-Яа-я]?', p):
            room = p
        elif not teacher:
            teacher = p
    return parts[0][:80], teacher[:120], room[:20]


def _map_headers(row):
    normalized = [_norm(c) for c in row]
    mapping = {}
    for field, aliases in ALIASES.items():
        keys = {_norm(a) for a in aliases}
        for idx, h in enumerate(normalized):
            if h in keys and idx not in mapping.values():
                mapping[field] = idx
                break
    return mapping


def _lesson(row, cls, day, period, start, end, subject, teacher='', room=''):
    return {'row': row, 'class': cls.strip()[:40], 'weekday': day, 'period': period, 'start': start, 'end': end,
            'subject': subject.strip()[:80], 'teacher': teacher.strip()[:120], 'room': room.strip()[:20]}


def _flat(rows, header_idx, mapping):
    out, errors = [], []
    for n, row in enumerate(rows[header_idx + 1:], start=header_idx + 2):
        if not any(row):
            continue
        get = lambda f: row[mapping[f]].strip() if f in mapping and mapping[f] < len(row) else ''
        cls = get('class')
        if not cls:
            errors.append({'row': n, 'error': 'нет класса'})
            continue
        day = parse_day(get('day'))
        if day is None:
            errors.append({'row': n, 'error': f'день «{get("day")[:20]}» не распознан'})
            continue
        start, end = parse_span(get('time'))
        if not start:
            start, end = _hhmm(get('start')), _hhmm(get('end'))
        period = _period(get('period'))
        if not (start and end) and period is None:
            errors.append({'row': n, 'error': 'нет ни номера урока, ни времени'})
            continue
        subject, teacher, room = split_cell(get('subject'))
        out.append(_lesson(n, cls, day, period, start, end, subject or (f'Урок {period}' if period else 'Урок'),
                           get('teacher') or teacher, get('room') or room))
    return out, errors


def _grid(rows):
    """Header row has class names as columns; the columns left of them hold day / lesson number / time."""
    best = None
    for i, row in enumerate(rows[:8]):
        cols = [j for j, c in enumerate(row) if c and not c.strip().isdigit() and CLASS_RE.match(c)]
        if cols and (best is None or len(cols) > len(best[1])):
            best = (i, cols)
    if best is None:
        return None
    header_idx, class_cols = best
    first_class = min(class_cols)
    out, errors = [], []
    day = None
    for n, row in enumerate(rows[header_idx + 1:], start=header_idx + 2):
        period, start, end = None, None, None
        for c in row[:first_class]:
            d = parse_day(c)
            if d is not None and not c.strip().isdigit():
                day = d  # merged day cells: only the first row of the day has the value - carry it forward
                continue
            s, e = parse_span(c)
            if s and e:
                start, end = s, e
            elif period is None and len(c.strip()) <= 8:
                period = _period(c)
        cells = [(j, row[j]) for j in class_cols if j < len(row) and row[j].strip() not in ('', '-', '—', '–')]
        if not cells:
            continue
        if day is None:
            errors.append({'row': n, 'error': 'не указан день недели (нужна колонка с днём левее классов)'})
            continue
        if period is None and start is None:
            errors.append({'row': n, 'error': 'нет номера урока или времени в начале строки'})
            continue
        for j, text in cells:
            subject, teacher, room = split_cell(text)
            if subject:
                out.append(_lesson(n, rows[header_idx][j], day, period, start, end, subject, teacher, room))
    return out, errors


def _asc_days(value):
    """aSc 'days' is a bitmask ('01000' = Tuesday), possibly several separated by commas, or a day number."""
    days = set()
    for mask in (value or '').split(','):
        mask = mask.strip()
        if re.fullmatch(r'[01]{2,7}', mask):
            days.update(i + 1 for i, ch in enumerate(mask) if ch == '1')
        elif mask.isdigit() and 1 <= int(mask) <= 7:
            days.add(int(mask))
    return days


def parse_asc_xml(data: bytes):
    if b'<!doctype' in data[:8192].lower() or b'<!entity' in data.lower():
        raise ImportError_('XML с DOCTYPE/ENTITY не поддерживается')
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        raise ImportError_('Файл XML повреждён') from None
    if root.tag.lower() != 'timetable':
        raise ImportError_('Это не выгрузка aSc Timetables (нет <timetable>)')

    def index(tag):
        return {e.get('id'): e for e in root.iter(tag) if e.get('id') is not None}

    periods = {p.get('period') or p.get('name'): p for p in root.iter('period')}
    subjects, teachers, classes, rooms, lessons = (index(t) for t in ('subject', 'teacher', 'class', 'classroom', 'lesson'))
    daysdefs = index('daysdef')
    out, errors = [], []
    for n, card in enumerate(root.iter('card'), start=1):
        lesson = lessons.get(card.get('lessonid'))
        if lesson is None:
            continue
        days = _asc_days(card.get('days') or card.get('day'))
        if not days and lesson.get('daysdefid') in daysdefs:
            days = _asc_days(daysdefs[lesson.get('daysdefid')].get('days'))
        if not days:
            errors.append({'row': n, 'error': 'карточка без дня недели'})
            continue
        subj = subjects.get(lesson.get('subjectid'))
        subject = (subj.get('name') or subj.get('short') or '') if subj is not None else ''
        tnames = [teachers[t].get('name') or teachers[t].get('short') or ''
                  for t in (lesson.get('teacherids') or '').split(',') if t in teachers]
        rid = (card.get('classroomids') or lesson.get('classroomids') or '').split(',')[0]
        room = (rooms[rid].get('short') or rooms[rid].get('name') or '') if rid in rooms else ''
        try:
            length = max(1, min(4, int(lesson.get('durationperiods') or lesson.get('periodspercard') or 1)))
        except ValueError:
            length = 1
        first = card.get('period') or ''
        for cid in (lesson.get('classids') or '').split(','):
            cls = classes.get(cid)
            if cls is None:
                continue
            cname = cls.get('name') or cls.get('short') or ''
            for d in sorted(days):
                for k in range(length):
                    key = str(int(first) + k) if first.isdigit() else first
                    p = periods.get(key)
                    out.append(_lesson(n, cname, d, _period(key),
                                       _hhmm(p.get('starttime', '')) if p is not None else None,
                                       _hhmm(p.get('endtime', '')) if p is not None else None,
                                       subject or 'Урок', ', '.join(t for t in tnames if t), room))
                    if not first.isdigit():
                        break
    if not out and not errors:
        raise ImportError_('В выгрузке aSc нет карточек расписания (<cards>)')
    return out, errors


def parse_schedule(filename: str, data: bytes):
    """-> (lessons, errors, format). lesson: row, class, weekday, period|None, start|None, end|None, subject, teacher, room."""
    if len(data) > imports.MAX_TABLE_BYTES:
        raise ImportError_('Файл больше 5 МБ')
    sniff = data[:512].lstrip(b'\xef\xbb\xbf \r\n\t').lower()
    if filename.lower().endswith('.xml') or sniff.startswith(b'<?xml') or sniff.startswith(b'<timetable'):
        lessons, errors = parse_asc_xml(data)
        return lessons, errors, 'asc'
    rows = imports.read_table(filename, data)
    for i, row in enumerate(rows[:8]):
        mapping = _map_headers(row)
        if 'class' in mapping and 'day' in mapping and ({'period', 'time', 'start'} & set(mapping)):
            lessons, errors = _flat(rows, i, mapping)
            return lessons, errors, 'table'
    grid = _grid(rows)
    if grid is None:
        raise ImportError_('Не удалось понять таблицу. Нужны колонки «Класс», «День», «Урок» (или «Время»), «Предмет» — '
                           'или сетка, где классы (5-А, 5-Б …) идут по столбцам. Скачайте шаблон.')
    return grid[0], grid[1], 'grid'


TEMPLATE_CSV = ('﻿класс;день;урок;время;предмет;учитель;кабинет\n'
                '5-А;Пн;1;08:00-08:45;Математика;Иванова А.;12\n'
                '5-А;Пн;2;08:50-09:35;Русский язык;Петрова М.;12\n'
                '5-Б;Пн;1;08:00-08:45;Английский язык;Ким Е.;14\n')
