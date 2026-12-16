"""Load settings from a .env file into os.environ (stdlib only).

The file sits next to app.py (or at ATTENDANCE_ENV_FILE). Format: one KEY=VALUE per line,
'#' comments, optional 'export ' prefix, optional single or double quotes around the value.
Variables already set in the real environment win over the file, so systemd or the shell
can still override anything.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
_KEY = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
_loaded: set[str] = set()


def parse(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('export '):
            line = line[len('export '):].lstrip()
        key, sep, value = line.partition('=')
        key = key.strip()
        if not sep or not _KEY.match(key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
            value = value[1:-1]
        else:
            value = re.sub(r'\s+#.*$', '', value)  # inline comment after an unquoted value
        values[key] = value
    return values


def load(path: str | os.PathLike | None = None, override: bool = False) -> dict[str, str]:
    """Read the .env file and put its values into os.environ. Returns what was applied."""
    env_path = Path(path or os.environ.get('ATTENDANCE_ENV_FILE') or ROOT / '.env')
    if str(env_path) in _loaded and path is None:
        return {}
    _loaded.add(str(env_path))
    try:
        raw = env_path.read_bytes()
    except OSError:
        return {}
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        # Windows PowerShell 5 writes Add-Content / Set-Content in the ANSI code page: read it instead of crashing
        import locale
        text = raw.decode(locale.getpreferredencoding(False) or 'cp1251', errors='replace')
        sys.stderr.write(f'{env_path}: not UTF-8, read in the system code page; save it as UTF-8\n')
    applied = {}
    for key, value in parse(text).items():
        if override or key not in os.environ:
            os.environ[key] = value
            applied[key] = value
    return applied


def flag(name: str) -> bool:
    """True for 1/true/yes/on (any case)."""
    return os.environ.get(name, '').strip().lower() in ('1', 'true', 'yes', 'on')
