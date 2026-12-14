"""Platform update check (stdlib only): is there a newer commit of the upstream repository?

Uses git's smart-HTTP ref advertisement and the public commits Atom feed instead of the GitHub REST API:
schools usually share one public IP, and the unauthenticated API limit (60 requests/hour per IP) is often
exhausted by other computers. Nothing is downloaded or installed automatically: the installation carries
local changes, so an update is merged by a person; the platform only tells superadmins/school admins.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path
from xml.etree import ElementTree as ET

from core import iso, now_utc

LOG = logging.getLogger('updates')
ROOT = Path(__file__).resolve().parent
CHECK_EVERY = 6 * 3600
USER_AGENT = 'git/2.45 camera-attendance-update-check'
SHA_RE = re.compile(r'^[0-9a-f]{40}$')
ATOM = '{http://www.w3.org/2005/Atom}'


def git_head(git_dir=ROOT / '.git'):
    """Commit checked out in a git working copy (read from .git, no git binary needed); None if not a clone."""
    git_dir = Path(git_dir)
    try:
        head = (git_dir / 'HEAD').read_text(encoding='ascii').strip()
        if SHA_RE.fullmatch(head):
            return head  # detached HEAD
        ref = head.removeprefix('ref:').strip()
        loose = git_dir / ref
        if loose.is_file():
            sha = loose.read_text(encoding='ascii').strip()
            return sha if SHA_RE.fullmatch(sha) else None
        for line in (git_dir / 'packed-refs').read_text(encoding='ascii').splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1] == ref and SHA_RE.fullmatch(parts[0]):
                return parts[0]
    except (OSError, ValueError):
        pass
    return None


def installed(path=ROOT / 'UPSTREAM.json', git_dir=ROOT / '.git'):
    """Repo/branch from UPSTREAM.json; the installed commit from the git clone when there is one
    (a sha committed inside the repo would always lag one commit behind), else UPSTREAM.json's sha (ZIP installs)."""
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    sha = git_head(git_dir) or str(data.get('sha', ''))
    if not SHA_RE.fullmatch(sha) or not re.fullmatch(r'[\w.-]+/[\w.-]+', str(data.get('repo', ''))):
        return None
    return {'repo': data['repo'], 'branch': str(data.get('branch') or 'main'), 'sha': sha}


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(2 * 1024 * 1024)


def remote_head(repo, branch, fetch=_get):
    """Latest commit sha of the branch, from git's ref advertisement (no API quota)."""
    body = fetch(f'https://github.com/{repo}.git/info/refs?service=git-upload-pack').decode('ascii', 'replace')
    m = re.search(rf'([0-9a-f]{{40}}) refs/heads/{re.escape(branch)}(?:\x00|\n|$)', body)
    if not m:
        raise LookupError(f'branch {branch} not found')
    return m.group(1)


def recent_commits(repo, branch, fetch=_get):
    """[(sha, iso_date, title)] newest first, from the public Atom feed (best effort, ~20 entries)."""
    root = ET.fromstring(fetch(f'https://github.com/{repo}/commits/{branch}.atom'))
    out = []
    for entry in root.iter(ATOM + 'entry'):
        sha = (entry.findtext(ATOM + 'id') or '').rsplit('/', 1)[-1]
        if SHA_RE.fullmatch(sha):
            out.append((sha, entry.findtext(ATOM + 'updated') or '', ' '.join((entry.findtext(ATOM + 'title') or '').split())[:120]))
    return out


def check(store, base=None, fetch=_get):
    """Compare upstream with the installed commit, remember the result in settings and return it."""
    base = base or installed()
    if base is None:
        raise RuntimeError('UPSTREAM.json отсутствует или повреждён')
    result = {'repo': base['repo'], 'branch': base['branch'], 'installed': base['sha'], 'checked_at': iso(now_utc()),
              'latest': None, 'available': False, 'commits': [], 'count': None, 'error': ''}
    try:
        latest = remote_head(base['repo'], base['branch'], fetch)
        result['latest'] = latest
        if latest != base['sha']:
            result['available'] = True
            try:
                commits = recent_commits(base['repo'], base['branch'], fetch)
                shas = [c[0] for c in commits]
                if base['sha'] in shas:
                    commits = commits[:shas.index(base['sha'])]
                    result['count'] = len(commits)
                result['commits'] = [{'sha': s[:7], 'date': d[:10], 'title': t} for s, d, t in commits[:10]]
            except (urllib.error.URLError, OSError, ET.ParseError, TimeoutError):
                pass  # the list is a nicety; the sha comparison already decided
            result['url'] = f"https://github.com/{base['repo']}/compare/{base['sha'][:12]}...{latest[:12]}"
    except (urllib.error.URLError, OSError, LookupError, TimeoutError) as exc:
        result['error'] = f'Нет связи с GitHub: {type(exc).__name__}'
        previous = status(store)
        if previous and previous.get('installed') == base['sha']:  # keep the last good answer
            result.update({k: previous.get(k) for k in ('latest', 'available', 'commits', 'count', 'url') if k in previous})
    store.set_setting('update_status', json.dumps(result, ensure_ascii=False))
    return result


def status(store):
    raw = store.get_setting('update_status')
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def notifications(store):
    """Telegram items for admins: one message per new upstream commit sha (de-duplicated by the bot)."""
    st = status(store)
    if not st or not st.get('available') or not st.get('latest'):
        return []
    lines = '\n'.join(f"• {c['date']} {c['title']}" for c in st.get('commits', [])[:5]) or '• (список изменений недоступен)'
    count = st.get('count')
    fields = {'count': f'{count} изм.' if count else 'есть изменения', 'changes': lines, 'url': st.get('url', ''),
              '_dedupe': f"upd:{st['latest'][:12]}"}
    return [(chat, lang, 'update', dict(fields)) for chat, lang in store.tg_admin_chats()]


class UpdateChecker:
    """Background thread: first check a minute after start, then every CHECK_EVERY seconds."""

    def __init__(self, store, interval=CHECK_EVERY):
        self.store, self.interval = store, interval
        self.stop = threading.Event()

    def start(self):
        if installed() is None:
            LOG.warning('UPSTREAM.json missing: update check disabled')
            return
        threading.Thread(target=self._loop, name='update-check', daemon=True).start()

    def _loop(self):
        delay = 60
        while not self.stop.wait(delay):
            try:
                r = check(self.store)
                if r['available']:
                    LOG.info('Update available: %s -> %s', r['installed'][:7], r['latest'][:7])
            except Exception:
                LOG.exception('update check failed')
            delay = self.interval
