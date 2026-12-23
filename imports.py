"""Import / export helpers (stdlib only): CSV and XLSX tables.

All parsers are defensive: size limits, row limits, no path handling of archive members,
no external XML entities (xml.etree does not resolve them), zip-bomb protection.
"""
from __future__ import annotations

import csv
import io
import re
import zipfile
from xml.etree import ElementTree

MAX_TABLE_BYTES = 5 * 1024 * 1024
MAX_ROWS = 5000
MAX_ZIP_BYTES = 200 * 1024 * 1024
MAX_ZIP_ENTRIES = 5000
MAX_ZIP_UNCOMPRESSED = 600 * 1024 * 1024
MAX_PHOTO_BYTES = 3 * 1024 * 1024


class ImportError_(ValueError):
    pass


def read_csv(data: bytes):
    text = None
    for enc in ('utf-8-sig', 'cp1251'):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ImportError_('Не удалось прочитать CSV (ожидается UTF-8 или Windows-1251)')
    sample = text[:4096]
    delimiter = ';' if sample.count(';') >= sample.count(',') else ','
    return [row for row in csv.reader(io.StringIO(text), delimiter=delimiter)]


def read_xlsx(data: bytes):
    """First worksheet of an .xlsx file as a list of rows (strings)."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ImportError_('Файл не является корректным .xlsx') from None
    ns = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
    names = zf.namelist()
    if sum(i.file_size for i in zf.infolist()) > 50 * 1024 * 1024:
        raise ImportError_('Таблица слишком большая')
    shared = []
    if 'xl/sharedStrings.xml' in names:
        root = ElementTree.fromstring(zf.read('xl/sharedStrings.xml'))
        for si in root.findall('m:si', ns):
            shared.append(''.join(t.text or '' for t in si.iter('{%s}t' % ns['m'])))
    sheets = sorted(n for n in names if re.fullmatch(r'xl/worksheets/sheet\d+\.xml', n))
    if not sheets:
        raise ImportError_('В файле нет листов')
    root = ElementTree.fromstring(zf.read(sheets[0]))
    rows = []
    for row in root.iter('{%s}row' % ns['m']):
        values = {}
        for c in row.findall('m:c', ns):
            ref = c.get('r', '')
            col = 0
            for ch in re.match(r'[A-Z]*', ref).group(0):
                col = col * 26 + (ord(ch) - 64)
            col = max(col - 1, len(values)) if not ref else col - 1
            t = c.get('t')
            v = c.find('m:v', ns)
            if t == 's' and v is not None:
                val = shared[int(v.text)] if v.text and v.text.isdigit() and int(v.text) < len(shared) else ''
            elif t == 'inlineStr':
                val = ''.join(x.text or '' for x in c.iter('{%s}t' % ns['m']))
            else:
                val = v.text if v is not None and v.text else ''
                if re.fullmatch(r'-?\d+\.0', val):
                    val = val[:-2]
            values[col] = val
        if values:
            rows.append([values.get(i, '') for i in range(max(values) + 1)])
        if len(rows) > MAX_ROWS + 1:
            break
    return rows


def read_table(filename: str, data: bytes):
    if len(data) > MAX_TABLE_BYTES:
        raise ImportError_('Файл больше 5 МБ')
    if data[:2] == b'PK' or filename.lower().endswith('.xlsx'):
        rows = read_xlsx(data)
    elif filename.lower().endswith(('.csv', '.txt')) or not data[:2] == b'PK':
        rows = read_csv(data)
    else:
        raise ImportError_('Поддерживаются .xlsx и .csv')
    rows = [[(c or '').strip() for c in r] for r in rows]  # keep blank rows so row numbers match Excel
    while rows and not any(rows[-1]):
        rows.pop()
    if not any(any(r) for r in rows):
        raise ImportError_('Таблица пустая')
    if len(rows) > MAX_ROWS + 1:
        raise ImportError_(f'Не более {MAX_ROWS} строк за один импорт')
    return rows


def csv_bytes(header, rows) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=';', lineterminator='\r\n')
    w.writerow(header)
    for r in rows:
        w.writerow(['' if v is None else v for v in r])
    return ('﻿' + buf.getvalue()).encode('utf-8')
