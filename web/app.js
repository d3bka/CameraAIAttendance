'use strict';
/* Кабинет CameraAI: сегодня, сотрудник, сотрудники, проверка, камеры.
   Узлы строятся только через h() и textContent, без innerHTML. Настройка в setup.js, страницы владельца в owner.js. */

const S = { me: null, csrf: '', sid: null, today: '', bot: null, setup: null, day: '', filter: 'all', q: '' };
const $ = id => document.getElementById(id);
const T = window.T || (s => s);
const WD = ['', 'пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'вс'];
const MONTHS = 'января,февраля,марта,апреля,мая,июня,июля,августа,сентября,октября,ноября,декабря'.split(',');
const DAYNAMES = ['', 'понедельник', 'вторник', 'среда', 'четверг', 'пятница', 'суббота', 'воскресенье'];

/* ------------------------------------------------------------------ helpers */
function h(tag, attrs, ...children) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === 'class') n.className = v;
    else if (k.startsWith('on')) n.addEventListener(k.slice(2), v);
    else if (k === 'css') for (const [p, x] of Object.entries(v)) p.startsWith('--') ? n.style.setProperty(p, x) : (n.style[p] = x);
    else if (k === 'value') n.value = v;
    else n.setAttribute(k, v === true ? '' : String(v));
  }
  for (const c of children.flat(Infinity)) if (c !== null && c !== undefined && c !== false) n.append(c instanceof Node ? c : String(c));
  if (attrs && 'value' in attrs && tag === 'select') n.value = attrs.value;
  return n;
}
const ICONS = {
  today: 'M10 17.500a7.500 7.500 0 1 0 0-15 7.500 7.500 0 0 0 0 15zM10 5.500V10l3 2', staff: 'M7 9a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM2 17c0-3 2-5 5-5s5 2 5 5M13 4a3 3 0 0 1 0 5M15 12c2 .5 3 2.500 3 5',
  review: 'M10 4.500c-4 0-7 5.500-7 5.500s3 5.500 7 5.500 7-5.500 7-5.500-3-5.500-7-5.500zM10 12.500a2.500 2.500 0 1 0 0-5 2.500 2.500 0 0 0 0 5z', cameras: 'M3 6h9v8H3zM12 9l5-3v8l-5-3',
  setup: 'M3 6h7M14 6h3M3 14h3M10 14h7M12 4a2 2 0 1 0 0 4 2 2 0 0 0 0-4zM8 12a2 2 0 1 0 0 4 2 2 0 0 0 0-4z', clients: 'M4 17V4h8v13M12 8h4v9M2 17h16M7 7h2M7 10h2M7 13h2', apps: 'M3 5h14v10H3zM3 5l7 6 7-6',
  payments: 'M2.500 5h15v10h-15zM2.500 8.500h15M6 12h3', server: 'M3 4h14v5H3zM3 11h14v5H3zM6 6.500v.1M6 13.500v.1', pc: 'M3 4h14v9H3zM7 17h6M10 13v4', send: 'M17.500 3.500 2.500 9.300l5 1.900 1.900 5.300 2.800-3.300 3.700 2.700zM7.500 11.200l7-5.200',
  aim: 'M10 2v3M10 15v3M2 10h3M15 10h3M10 6a4 4 0 1 0 0 8 4 4 0 0 0 0-8z', key: 'M10 9a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM4 17c0-3.300 2.700-5 6-5s6 1.700 6 5', left: 'm12 5-5 5 5 5', right: 'm8 5 5 5-5 5', down: 'm5 8 5 5 5-5', x: 'm5 5 10 10M15 5 5 15', ok: 'm4.500 10.500 3.700 3.700 7.300-8',
  help: 'M10 17.500a7.500 7.500 0 1 0 0-15 7.500 7.500 0 0 0 0 15zM7.800 7.800a2.300 2.300 0 1 1 3.100 2.100c-.6.3-.9.7-.9 1.300v.5M10 14v.1',
  moon: 'M16.500 12A7 7 0 0 1 8 3.500 7 7 0 1 0 16.500 12z', sun: 'M10 6.500a3.500 3.500 0 1 0 0 7 3.500 3.500 0 0 0 0-7zM10 2v1.500M10 16.500V18M2 10h1.500M16.500 10H18M4.300 4.300l1.100 1.100M14.600 14.600l1.100 1.100M4.300 15.700l1.100-1.100M14.600 5.400l1.100-1.100',
};
function icon(name, cls = '') {
  const ns = 'http://www.w3.org/2000/svg', s = document.createElementNS(ns, 'svg'), p = document.createElementNS(ns, 'path');
  s.setAttribute('class', 'ic ' + cls); s.setAttribute('viewBox', '0 0 20 20'); s.setAttribute('aria-hidden', 'true'); p.setAttribute('d', ICONS[name]); s.append(p);
  return s;
}
const pl = (n, a, b, c) => (n % 10 === 1 && n % 100 !== 11 ? a : n % 10 > 1 && n % 10 < 5 && (n % 100 < 10 || n % 100 > 20) ? b : c);
const D = s => new Date(s + 'T12:00:00');
const plus = (s, n) => { const d = D(s); d.setDate(d.getDate() + n); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, 0)}-${String(d.getDate()).padStart(2, 0)}`; };
const wday = s => D(s).getDay() || 7;
const ru = s => `${D(s).getDate()} ${MONTHS[D(s).getMonth()]}`;
const dmy = s => (s ? s.slice(0, 10).split('-').reverse().join('.') : '—');
const CLOCK = new Intl.DateTimeFormat('ru-RU', { timeZone: 'Asia/Tashkent', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
const hm = v => (v ? CLOCK.format(new Date(v)) : '—');
const mins = v => { const [a, b] = hm(v).split(':'); return a * 60 + +b; };
const toMin = s => { const [a, b] = s.split(':'); return a * 60 + +b; };
const span = m => (m >= 60 ? `${Math.floor(m / 60)} ч${m % 60 ? ` ${m % 60} мин` : ''}` : `${m} мин`);
const when = v => (v ? `${dmy(new Date(new Date(v).getTime() + 5 * 36e5).toISOString())} ${hm(v)}` : '—');
const path = p => `/api/s/${S.sid}${p}`;
const hue = s => ([...s].reduce((a, c) => a + c.charCodeAt(0), 0) * 47) % 360;
const initials = s => s.split(/\s+/).map(x => x[0]).join('').slice(0, 2);
const avatar = (name, src, cls = 'ph') => {
  const blank = () => h('span', { class: 'av', css: { '--h': hue(name) }, 'aria-hidden': 'true', 'data-raw': true }, initials(name));
  if (!src) return blank();
  const img = h('img', { class: cls, src, alt: '', loading: 'lazy' });
  img.addEventListener('error', () => img.replaceWith(blank()));
  return img;
};
const photo = id => (id ? path('/photos/' + id) : null);
const snap = id => (id ? path(`/snaps/${id}.jpg`) : null);
const store = (k, v) => { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch { /* приватный режим */ } return null; };

/* Подсказка живёт внутри открытого диалога, иначе он её закроет. Диалог при смене содержимого её не теряет. */
const TOAST = $('toast');
let toastTimer;
function toast(text, bad) {
  clearTimeout(toastTimer); const t = TOAST; t.textContent = owning() ? text : T(text); t.hidden = false;
  ($('dlg').open ? $('dlg') : document.body).append(t);
  toastTimer = setTimeout(() => { t.hidden = true; }, bad ? 7000 : 4000);
}
async function api(url, method = 'GET', data) {
  const o = { method, headers: {}, credentials: 'same-origin' };
  if (method !== 'GET') o.headers['X-CSRF-Token'] = S.csrf;
  if (data !== undefined) { o.headers['Content-Type'] = 'application/json'; o.body = JSON.stringify(data); }
  let r, body = {};
  try { r = await fetch(url, o); } catch { throw Error('Нет связи с сервером. Проверьте интернет.'); }
  try { body = await r.json(); } catch { /* пусто */ }
  if (r.status === 401 && url !== '/api/login') { if (S.me) { S.me = null; showGate(); } throw Error('Войдите снова: время сеанса вышло.'); }
  if (!r.ok) throw Error(body.error || 'Сервер не ответил. Попробуйте через минуту.');
  return body;
}
/* Форма: блокирует кнопку, показывает ошибку рядом с ней. */
function form(cls, onsubmit, ...children) {
  const f = h('form', { class: cls, novalidate: true }, ...children);
  f.addEventListener('submit', async e => {
    e.preventDefault();
    const b = f.querySelector('button:not([type=button])'), er = f.querySelector('.er');
    const wrong = [...f.elements].find(x => !x.checkValidity());
    if (er) er.textContent = '';
    if (wrong) { if (er) er.textContent = wrong.validity.valueMissing ? 'Заполните это поле' : 'Проверьте это поле'; wrong.focus(); return; }
    const data = {};
    for (const x of f.elements) if (x.name) { if (x.type === 'checkbox') data[x.name] = x.checked; else if (x.type !== 'radio' || x.checked) data[x.name] = x.value.trim(); }
    b.disabled = true;
    try { await onsubmit(data, f); } catch (err) { if (er) er.textContent = err.message; else toast(err.message, true); } finally { b.disabled = false; }
  });
  return f;
}
const field = (label, input, hint, wide) => h('label', { class: 'f' + (wide ? ' w2' : '') }, h('span', {}, label), input, hint ? h('small', {}, hint) : null);
const submit = (text, ...more) => h('div', { class: 'sv' }, h('button', { class: 'p' }, text), ...more, h('span', { class: 'er', role: 'alert' }));
const btn = (text, onclick, cls = 'o') => h('button', { type: 'button', class: cls, onclick }, text);
const seg = (options, value, onpick, label) => {
  const box = h('div', { class: 'sg', role: 'group', 'aria-label': label });
  for (const [v, text] of options) box.append(h('button', { type: 'button', 'aria-pressed': String(v === value), onclick: e => { for (const b of box.children) b.setAttribute('aria-pressed', String(b === e.currentTarget)); onpick(v); } }, text));
  return box;
};
/* Кнопка с действием: блокируется, ошибка всплывает. */
const run = (fn, done) => async e => { const b = e.currentTarget; b.disabled = true; try { await fn(); if (done) toast(done); } catch (err) { toast(err.message, true); } finally { b.disabled = false; } };

let onClose = null;
function dialog(title, body, wide, closed) {
  const d = $('dlg'); if (onClose) { onClose(); onClose = null; }
  d.className = wide ? 'wide' : '';
  d.replaceChildren(h('div', { class: 'dh' }, h('h2', { id: 'dlg-h' }, title), h('button', { type: 'button', class: 'o icb', 'aria-label': 'Закрыть', onclick: closeDialog }, icon('x'))), body);
  if (!TOAST.isConnected) d.append(TOAST);
  onClose = closed || null; if (!d.open) d.showModal();
}
function closeDialog() { if ($('dlg').open) $('dlg').close(); }
$('dlg').addEventListener('close', () => { document.body.append(TOAST); if (onClose) { onClose(); onClose = null; } });
$('dlg').addEventListener('click', e => { if (e.target === $('dlg')) closeDialog(); });
function ask(title, text, yes, danger) {
  return new Promise(res => {
    let ok = false;
    dialog(title, h('div', {}, h('p', {}, text), h('div', { class: 'sv', css: { marginTop: '18px' } }, btn(yes, () => { ok = true; closeDialog(); }, danger ? 'o d' : 'p'), btn('Отмена', closeDialog))), false, () => res(ok));
  });
}
function copy(text) { navigator.clipboard?.writeText(text).then(() => toast('Скопировано'), () => toast('Не удалось скопировать, выделите текст вручную', true)); }
function save(name, text) { const a = h('a', { href: URL.createObjectURL(new Blob([text], { type: 'application/json' })), download: name }); document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 5000); }
const inviteUrl = token => `${location.origin}/app#invite=${token}`;
function inviteBox(url, text) {
  return h('div', {}, h('p', {}, text), h('div', { class: 'code', 'data-raw': true }, url),
    h('div', { class: 'sv', css: { marginTop: '12px' } }, btn('Скопировать', () => copy(url), 'p'), h('a', { href: 'https://t.me/share/url?url=' + encodeURIComponent(url), target: '_blank', rel: 'noopener noreferrer' }, 'Отправить в Telegram')));
}

/* ------------------------------------------------------------------ вход */
const isOwner = () => S.me?.role === 'superadmin', support = () => S.me?.support, owning = () => isOwner() && !support();
const logo = () => { const b = $('home').cloneNode(true); b.removeAttribute('id'); const d = h('div', { class: 'logo' }); d.append(...b.childNodes); return d; };
function prefs(tour) {
  return [h('div', { class: 'lng', role: 'group', 'aria-label': 'Til / Язык' }, h('button', { type: 'button', 'data-lang': 'uz' }, 'O‘z'), h('button', { type: 'button', 'data-lang': 'ru', 'data-raw': true }, 'Ру')),
    h('button', { type: 'button', class: 'icb', 'data-theme-set': true, 'aria-label': 'Сменить тему' }, icon('moon', 'moon'), icon('sun', 'sun')),
    tour ? h('button', { type: 'button', class: 'icb', 'data-tour': true, 'aria-label': 'Обучение' }, icon('help')) : null].filter(Boolean);
}
function gate(...children) {
  $('app').hidden = true; closeDialog(); const g = $('gate'); g.hidden = false;
  g.replaceChildren(...children, h('div', { class: 'prefs' }, prefs())); g.querySelector('input')?.focus();
}
function showGate() {
  if (location.hash.startsWith('#invite=')) { showInvite(decodeURIComponent(location.hash.slice(8))); return; }
  gate(form('', async d => { const r = await api('/api/login', 'POST', d); S.csrf = r.csrf; await boot(); },
    logo(), h('h1', {}, 'Вход'), field('Логин', h('input', { name: 'username', autocomplete: 'username', required: true, maxlength: 40 })),
    field('Пароль', h('input', { name: 'password', type: 'password', autocomplete: 'current-password', required: true, maxlength: 128 })), submit('Войти'),
    h('p', {}, 'Забыли пароль? Попросите ссылку у администратора.')));
}
async function showInvite(token) {
  const back = () => { history.replaceState(null, '', location.pathname); showGate(); };
  let i;
  try { i = await api('/api/invites/info', 'POST', { token }); } catch (e) { gate(h('form', {}, logo(), h('h1', {}, 'Ссылка не работает'), h('p', {}, e.message), btn('Ко входу', back, 'p'))); return; }
  const reset = i.kind === 'reset';
  gate(form('', async d => {
    if (d.password !== d.again) throw Error('Пароли не совпадают');
    const r = await api('/api/invites/accept', 'POST', { token, username: d.username, password: d.password });
    S.csrf = r.csrf; history.replaceState(null, '', location.pathname); await boot();
  }, logo(), h('h1', {}, reset ? 'Новый пароль' : 'Добро пожаловать'), h('p', { 'data-raw': true }, reset ? i.username : i.school_name),
  reset ? null : field('Придумайте логин', h('input', { name: 'username', required: true, pattern: '[a-zA-Z0-9_.@\\-]{3,40}', autocomplete: 'username' }), 'Латинские буквы и цифры, от 3 знаков'),
  field('Пароль', h('input', { name: 'password', type: 'password', required: true, minlength: 10, autocomplete: 'new-password' }), 'Не короче 10 знаков'),
  field('Пароль ещё раз', h('input', { name: 'again', type: 'password', required: true, autocomplete: 'new-password' })), submit(reset ? 'Сохранить пароль' : 'Открыть кабинет')));
}
async function boot() {
  let me;
  try { me = await api('/api/me'); } catch (e) { gate(h('form', {}, logo(), h('p', {}, e.message), btn('Повторить', boot, 'p'))); return; }
  if (!me.user) { showGate(); return; }
  Object.assign(S, { me: me.user, csrf: me.csrf, today: me.today, bot: me.bot, restart: me.restart_needed, setup: null, day: me.today, filter: 'all', q: '' });
  S.sid = support() ? support().school_id : S.me.school_id;
  $('gate').hidden = true; $('app').hidden = false;
  $('org-name').textContent = support()?.school_name || S.me.school_name || S.me.username;
  $('prefs').replaceChildren(...prefs(!owning()));
  for (const id of ['page', 'nav', 'dlg', 'banner', 'prefs']) $(id).toggleAttribute('data-raw', owning());  // страницы владельца только на русском
  $('prefs').querySelector('.lng').hidden = owning();
  banners(); if (!owning()) await loadSetup();
  nav(); route();
}
async function loadSetup() { try { S.setup = await api(path('/setup')); } catch (e) { toast(e.message, true); } }
function banners() {
  const out = [], sub = support()?.subscription || S.me.subscription;
  if (isOwner() && S.restart) out.push(h('div', { class: 'bn bad' }, h('span', {}, 'Новая версия скачана, но сервер не перезапущен: sudo systemctl restart attendance-web')));
  if (support()) out.push(h('div', { class: 'bn inf' }, h('span', {}, `Режим поддержки до ${hm(support().until)}. Все действия видны клиенту в журнале.`), btn('Выйти из кабинета', run(async () => { await api('/api/support', 'DELETE'); location.hash = ''; await boot(); }))));
  if (sub) {
    if (sub.state === 'suspended') out.push(h('div', { class: 'bn bad' }, h('span', {}, 'Доступ приостановлен. Камеры отмечают, но менять ничего нельзя. Свяжитесь с нами.')));
    else if (sub.state === 'blocked') out.push(h('div', { class: 'bn bad' }, h('span', {}, `Подписка закончилась ${dmy(sub.paid_until)}. Камеры отмечают, но менять ничего нельзя. После оплаты всё включится сразу.`)));
    else if (sub.state === 'grace') out.push(h('div', { class: 'bn bad' }, h('span', {}, `Подписка закончилась ${dmy(sub.paid_until)}. Всё работает до ${dmy(sub.grace_until)}, продлите её.`)));
    else if (sub.expiring) out.push(h('div', { class: 'bn' }, h('span', {}, `${sub.state === 'trial' ? 'Пробный период' : 'Подписка'} до ${dmy(sub.paid_until)}. Продлите заранее, чтобы не было перерыва.`)));
  }
  $('banner').replaceChildren(...out);
}

/* ------------------------------------------------------------------ разделы */
const pages = {};
const CLIENT = [['today', 'Сегодня'], ['staff', 'Сотрудники'], ['review', 'Проверка'], ['cameras', 'Камеры'], ['setup', 'Настройка']];
const OWNER = [['clients', 'Клиенты'], ['apps', 'Заявки'], ['payments', 'Оплаты'], ['server', 'Сервер']];
const badges = () => (owning() ? { apps: S.newApps } : { review: S.setup?.pending_reviews, setup: S.setup ? setupLeft() : 0 });
function nav() {
  const b = badges(), at = current()[0];
  $('nav').replaceChildren(...(owning() ? OWNER : CLIENT).map(([id, text]) => h('button', { type: 'button', id: 'n-' + id, 'aria-current': (at === id || (at === 'person' && id === 'today')) && 'page', onclick: () => go(id) }, icon(id), text, b[id] ? h('b', {}, b[id]) : null)));
}
const current = () => { const p = decodeURIComponent(location.hash.slice(1)).split('/'); return pages[p[0]] && (OWNER.some(x => x[0] === p[0]) ? owning() : !owning()) ? p : [owning() ? 'clients' : 'today']; };
function go(hash) { if (location.hash === '#' + hash) route(); else location.hash = hash; }
let ticket = 0, leave = null;
async function route(keep) {
  if (!S.me) return;
  if (location.hash.startsWith('#invite=')) { showInvite(decodeURIComponent(location.hash.slice(8))); return; }
  const [page, ...args] = current(), mine = ++ticket, box = $('page');
  if (leave) { leave(); leave = null; }
  if (keep !== true) { closeDialog(); box.replaceChildren(h('div', { class: 'load' }, 'Загружаем…')); }
  nav();
  const y = box.scrollTop;
  try {
    const node = await pages[page](...args);
    if (mine !== ticket) return;
    box.replaceChildren(node); box.scrollTop = keep === true ? y : 0;
  } catch (e) {
    if (mine === ticket && keep !== true) box.replaceChildren(h('div', { class: 'none' }, h('b', {}, 'Не открылось'), e.message, h('br'), btn('Повторить', () => route())));
  }
}
const again = async () => { if (!owning()) await loadSetup(); return route(true); };
addEventListener('hashchange', () => route());
$('home').addEventListener('click', () => go(owning() ? 'clients' : 'today'));
$('logout').addEventListener('click', async () => { try { await api('/api/logout', 'POST', {}); } catch { /* уже вышли */ } S.me = null; history.replaceState(null, '', location.pathname); showGate(); });

/* ------------------------------------------------------------------ шкала времени */
const STATUS = { present: ['Вовремя', 'ok'], late: ['Опоздание', 'warn'], absent: ['Не было', 'bad'], excused: ['Уважительная причина', 'acc'], not_seen: ['Ещё нет', ''],
  no_data: ['Нет данных: камеры молчали', ''], needs_review: ['Нужна проверка', 'warn'], upcoming: ['День не начался', ''], day_off: ['Выходной', ''] };
function range(rows, o) {
  let a = toMin(o.staff_start) - 60, b = toMin(o.staff_end) + 60;
  for (const r of rows) for (const [x, y] of r.segments) { a = Math.min(a, mins(x) - 15); b = Math.max(b, mins(y) + 15); }
  return [Math.max(0, Math.floor(a / 60) * 60), Math.min(1440, Math.ceil(b / 60) * 60)];
}
const pos = (m, [a, b]) => Math.min(100, Math.max(0, (m - a) / (b - a) * 100)) + '%';
const wid = (x, y, [a, b]) => Math.max(0, (Math.min(y, b) - Math.max(x, a)) / (b - a) * 100) + '%';
function hours(rg) {
  const box = h('div', { class: 'tl' }), step = innerWidth < 680 ? 180 : innerWidth < 1100 ? 120 : 60;
  for (let m = Math.ceil(rg[0] / step) * step; m <= rg[1]; m += step) if (m > rg[0] && m < rg[1]) box.append(h('span', { css: { left: pos(m, rg) } }, String(m / 60).padStart(2, '0') + ':00'));
  return box;
}
const NAMES = { in: 'На месте', out: 'Вне здания', unknown: 'Уход не виден' };
function bar(r, rg, o, day, empty) {
  const box = h('div', { class: 'tl' }), grid = h('div', { class: 'g' }), s = r.segments, a = toMin(o.staff_start), b = toMin(o.staff_end);
  for (let m = Math.ceil(rg[0] / 60) * 60 + 0; m < rg[1]; m += 60) if (m > rg[0]) grid.append(h('i', { css: { left: pos(m, rg) } }));
  box.append(grid);
  if (r.status !== 'day_off') box.append(h('div', { class: 'day', css: { left: pos(a, rg), width: wid(a, b, rg) } }));
  s.forEach(([x, y, k], i) => {
    const m1 = mins(x), m2 = Math.max(mins(y), m1 + 1);
    box.append(h('div', { class: `s ${k}${i ? '' : ' f'}${i === s.length - 1 ? ' l' : ''}`, title: k === 'unknown' ? `${T(NAMES[k])}, ${T('последний проход')} ${hm(x)}` : `${T(NAMES[k])} ${hm(x)}–${hm(y)}, ${T(span(m2 - m1))}`, css: { left: pos(m1, rg), width: wid(m1, m2, rg) } }));
  });
  if (!s.length && empty) box.append(h('em', {}, empty));
  if (day === S.today) { const n = mins(new Date()); if (n > rg[0] && n < rg[1]) box.append(h('div', { class: 'now', css: { left: pos(n, rg) } })); }
  return box;
}
const clock = m => `${Math.floor(m / 60)}:${String(m % 60).padStart(2, 0)}`;
function total(r) {
  if (!r.first_seen) return h('div', { class: 'hm' });
  return h('div', { class: 'hm' }, r.worked_min === null ? h('small', {}, 'уход не виден') : clock(r.worked_min), r.out_min ? h('small', { class: 'red' }, `вне здания ${clock(r.out_min)}`) : null);
}
const legend = () => h('div', { class: 'lgd' }, [['in', 'На месте'], ['out', 'Вне здания'], ['unknown', 'Камера не видела ухода']].map(([k, t]) => h('span', {}, h('i', { class: 's ' + k }), t)));

/* ------------------------------------------------------------------ сегодня */
const came = r => ['present', 'late'].includes(r.status);
const dayOver = (r, d) => d.date < S.today || mins(new Date()) >= toMin(d.staff_end);
function groups(d) {
  const live = d.date === S.today;
  if (live) return [
    ['here', 'На месте', 'var(--okb)', r => r.inside],
    ['out', 'Вышли', 'var(--badb)', r => came(r) && !r.inside && !!r.first_seen && !dayOver(r, d)],
    ['gone', 'Закончили', 'var(--fill)', r => came(r) && !r.inside && (!r.first_seen || dayOver(r, d))],
    ['none', 'Не пришли', 'var(--wait)', r => !came(r)]];
  return [['ontime', 'Вовремя', 'var(--okb)', r => r.status === 'present'], ['late', 'Опоздали', 'var(--warnb)', r => r.status === 'late'], ['none', 'Не пришли', 'var(--wait)', r => !came(r)]];
}
function say(r, d) {
  if (r.inside) return [r.status === 'late' ? `Опоздание, на месте с ${hm(r.first_seen)}` : `На месте с ${hm(r.first_seen)}`, r.status === 'late' ? 'warn' : 'ok'];
  if (came(r) && r.first_seen) {
    if (d.date === S.today && !dayOver(r, d) && r.left_at) return [`Нет на месте с ${hm(r.left_at)}`, 'bad'];
    if (r.left_early) return [`Уход раньше, в ${hm(r.left_at)}`, 'bad'];
    return [r.status === 'late' ? `Опоздание, приход в ${hm(r.first_seen)}` : `Приход в ${hm(r.first_seen)}`, r.status === 'late' ? 'warn' : 'ok'];
  }
  return STATUS[r.status] || [r.status, ''];
}
const dayTitle = s => (s === S.today ? 'Сегодня' : s === plus(S.today, -1) ? 'Вчера' : ru(s));
function dayNav(day, step, text, pick) {
  const input = h('input', { type: 'date', value: day, max: S.today, 'aria-label': 'Выбрать день' });
  input.addEventListener('change', () => { if (input.value) pick(input.value > S.today ? S.today : input.value); });
  input.addEventListener('click', () => { try { input.showPicker(); } catch { /* старый браузер */ } });
  return h('div', { class: 'dn' }, h('button', { type: 'button', 'aria-label': 'Назад', onclick: () => pick(plus(day, -step)) }, icon('left')), h('label', {}, text, input),
    h('button', { type: 'button', 'aria-label': 'Вперёд', disabled: plus(day, step) > S.today && step === 1 || (step === 7 && plus(day, 8 - wday(day)) > S.today), onclick: () => { const n = plus(day, step); pick(n > S.today ? S.today : n); } }, icon('right')));
}
pages.today = async () => {
  const d = await api(path('/staff/attendance?date=' + S.day)), rg = range(d.rows, d), G = groups(d), live = d.date === S.today;
  if (!d.rows.length) return h('div', { class: 'none' }, h('b', {}, 'Добавьте сотрудников'), 'Загрузите список из Excel или Word. Потом подключите камеры на входе, и здесь появится, кто пришёл.', h('br'), btn('Открыть настройку', () => go('setup'), 'p'));
  if (!['all', 'late', 'left'].includes(S.filter) && !G.some(g => g[0] === S.filter)) S.filter = 'all';
  const root = h('div', {}), list = h('div', {}), late = d.rows.filter(r => r.status === 'late'), outs = d.rows.filter(r => r.out_min > 0);
  const tabs = h('div', { id: 'tabs', role: 'group', 'aria-label': 'Кто где' }, G.map(([k, name, c, f]) => {
    const n = d.rows.filter(f).length;
    return h('button', { type: 'button', 'data-k': k, css: { '--w': Math.max(n, .01), '--c': c }, onclick: () => { S.filter = S.filter === k ? 'all' : k; draw(); } }, h('i'), h('b', {}, n), h('span', {}, name));
  }));
  const chip = (k, text) => h('button', { type: 'button', class: 'chip', 'data-k': k, onclick: () => { S.filter = S.filter === k ? 'all' : k; draw(); } }, text);
  const q = h('input', { type: 'search', placeholder: 'Найти сотрудника', 'aria-label': 'Найти сотрудника', value: S.q }); q.addEventListener('input', () => { S.q = q.value; draw(); });
  const bars = h('div', { class: 'fl' }, q, live && late.length ? chip('late', `Опоздали: ${late.length}`) : null, outs.length ? chip('left', `Выходили: ${outs.length}`) : null,
    h('span', { class: 'sp' }), late.length && live && S.bot ? btn('Написать опоздавшим', () => writeTo(late.map(r => r.person))) : null, btn('Табель в Excel', exportDialog));
  function draw() {
    const f = S.filter === 'late' ? r => r.status === 'late' : S.filter === 'left' ? r => r.out_min > 0 : G.find(g => g[0] === S.filter)?.[3] || (() => true), s = S.q.trim().toLowerCase();
    root.querySelectorAll('[data-k]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.k === S.filter)));
    const rows = d.rows.filter(r => f(r) && (!s || (r.person.full_name + ' ' + r.person.position).toLowerCase().includes(s)));
    list.replaceChildren(h('div', { class: 'tr hr', 'aria-hidden': 'true' }, h('div', { class: 'wh' }), hours(rg), h('div', { class: 'hm' }, 'На месте')), ...rows.map(r => {
      const [text, cls] = say(r, d);
      return h('button', { type: 'button', class: 'tr', onclick: () => go(`person/${r.person.id}/${d.date}`) },
        h('div', { class: 'wh' }, avatar(r.person.full_name, snap(r.snap_id) || photo(r.person.photo_id)), h('div', {}, h('b', { 'data-raw': true }, r.person.full_name), h('small', { class: 'st ' + cls }, text))), bar(r, rg, d, d.date), total(r));
    }), rows.length ? legend() : h('div', { class: 'none' }, 'Здесь никого нет'));
  }
  const wd = DAYNAMES[wday(d.date)], notes = [];
  if (!d.gate_cameras) notes.push(h('div', { class: 'nt warn' }, 'Камер на входе пока нет, поэтому приход не отмечается. ', h('button', { type: 'button', class: 'lk', onclick: () => go('setup/cameras') }, 'Добавить камеры')));
  else if (d.workday && !d.gate_worked && (!live || mins(new Date()) > toMin(d.staff_start))) notes.push(h('div', { class: 'nt warn' }, 'Камеры на входе в этот день молчали. Прогул никому не ставим. ', h('button', { type: 'button', class: 'lk', onclick: () => go('cameras') }, 'Проверить камеры')));
  if (!d.workday) notes.push(h('div', { class: 'nt' }, 'По вашему графику это выходной.'));
  root.append(h('div', { class: 'top' }, h('div', {}, h('h1', {}, dayTitle(d.date)), h('p', {}, `${live ? ru(d.date) + ', ' : ''}${wd}, рабочий день ${d.staff_start}–${d.staff_end}`)),
    live ? null : btn('Сегодня', () => { S.day = S.today; route(); }), dayNav(S.day, 1, live ? ru(S.day) : dmy(S.day), v => { S.day = v; S.filter = 'all'; route(); })), ...notes.map(n => { n.style.margin = '0 0 16px'; return n; }), tabs, bars, list);
  draw();
  if (live) { const t = setInterval(() => { if (!document.hidden && !$('dlg').open && document.activeElement !== q) route(true); }, 30000); leave = () => clearInterval(t); }
  return root;
};

function exportDialog() {
  const first = S.day.slice(0, 8) + '01';
  dialog('Табель в Excel', form('fs', async d => { location.href = path('/export/staff.csv?' + new URLSearchParams({ from: d.from, to: d.to })); closeDialog(); },
    field('С', h('input', { type: 'date', name: 'from', value: first, max: S.today, required: true })), field('По', h('input', { type: 'date', name: 'to', value: S.day, max: S.today, required: true })),
    h('p', { class: 'w2' }, 'По каждому дню: когда пришёл и ушёл, сколько был на месте и сколько выходил. Не больше 62 дней.'), submit('Скачать')));
}
function writeTo(people) {
  dialog(people.length === 1 ? 'Написать сотруднику' : 'Написать опоздавшим', form('fs', async d => {
    const r = await api(path('/messages'), 'POST', { person_ids: people.map(p => p.id), text: d.text });
    dialog('Готово', h('div', {}, h('p', {}, `Отправлено: ${r.reached}`), r.without_telegram.length ? h('div', { class: 'nt warn' }, 'Не подключены к Telegram: ', h('span', { 'data-raw': true }, r.without_telegram.join(', '))) : null));
  }, h('p', { class: 'w2', 'data-raw': true }, people.map(p => p.full_name).join(', ')), field('Сообщение в Telegram', h('textarea', { name: 'text', rows: 3, required: true, maxlength: 1000, placeholder: 'Зайдите, пожалуйста, к директору' }), null, true), submit('Отправить')));
}
function markDialog(p, r, day) {
  const note = h('input', { maxlength: 200, value: r.note || '', placeholder: 'Больничный, командировка' });
  const set = status => run(async () => { await api(path('/staff/marks'), 'PUT', { staff_id: p.id, day, status, note: note.value }); closeDialog(); route(true); }, 'Отметка сохранена');
  dialog(`Отметка за ${ru(day)}`, h('div', {}, h('p', {}, 'Ваша отметка главнее камеры. Время проходов не меняется.'), h('div', { class: 'mk' }, [['present', 'Вовремя'], ['late', 'Опоздание'], ['absent', 'Не было'], ['excused', 'Уважительная причина']].map(([k, t]) => h('button', { type: 'button', class: r.status === k ? 'p' : 'o', onclick: set(k) }, t))),
    h('div', { class: 'fs' }, field('Комментарий', note, null, true)), r.source === 'manual' ? h('div', { class: 'sv', css: { marginTop: '14px' } }, btn('Вернуть отметку камеры', set('clear'))) : null));
}

/* ------------------------------------------------------------------ один сотрудник */
pages.person = async (id, day) => {
  day = /^\d{4}-\d\d-\d\d$/.test(day || '') ? day : S.today;
  const w = await api(path(`/staff/${+id}/week?date=${day}`)), p = w.person, rg = range(w.days, w), goDay = d => { history.replaceState(null, '', `#person/${p.id}/${d}`); route(true); };
  const cur = w.days.find(x => x.date === day), past = w.days.filter(x => x.date <= S.today), sum = k => past.reduce((a, x) => a + (x[k] || 0), 0);
  const line = x => {
    const [text, cls] = x.date > S.today ? ['', ''] : x.first_seen || x.source === 'manual' ? (x.left_early ? ['Уход раньше', 'bad'] : STATUS[x.status]) : STATUS[x.status];
    return h('button', { type: 'button', class: 'tr' + (x.workday ? '' : ' off'), 'aria-pressed': String(x.date === day), disabled: x.date > S.today, onclick: () => goDay(x.date) },
      h('div', { class: 'wh' }, h('b', {}, `${WD[x.weekday]}, ${ru(x.date)}`), h('small', { class: text ? 'st ' + cls : '' }, text)), bar(x, rg, w, x.date), total(x));
  };
  const cards = cur.pass_list.map(e => {
    const out = e.kind === 'exit', im = e.has_snap ? h('img', { class: 'im', src: snap(e.id), alt: `Фото прохода в ${hm(e.occurred_at)}`, loading: 'lazy' }) : h('div', { class: 'im' }, 'Фото нет');
    return h('button', { type: 'button', onclick: () => passDialog(p, e, day) }, im, h('div', { class: 'tx' }, h('b', {}, hm(e.occurred_at)), h('span', { class: 'tg ' + (e.review_status === 'pending' ? 'warn' : out ? 'out' : 'in') }, e.review_status === 'pending' ? 'Проверить' : out ? 'Выход' : 'Вход'), h('small', { 'data-raw': true }, e.camera_name)));
  });
  return h('div', {}, h('button', { type: 'button', class: 'bk', onclick: () => { S.day = day; go('today'); } }, icon('left'), 'Все сотрудники'),
    h('div', { class: 'top' }, h('div', { class: 'pr' }, avatar(p.full_name, photo(p.photo_id)), h('div', {}, h('h1', { 'data-raw': true }, p.full_name), h('p', { 'data-raw': true }, p.position || p.code))),
      btn('Карточка', () => personDialog(p.id)), p.telegram && S.bot ? btn('Написать', () => writeTo([p])) : null, dayNav(day, 7, `${dmy(w.from).slice(0, 5)} – ${dmy(w.to).slice(0, 5)}`, goDay)),
    h('div', { class: 'wk' }, h('div', { class: 'tr hr', 'aria-hidden': 'true' }, h('div', { class: 'wh' }), hours(rg), h('div', { class: 'hm' }, 'На месте')), w.days.map(line)),
    h('div', { class: 'tot' }, h('div', {}, h('b', {}, span(sum('worked_min'))), 'на месте за неделю'), h('div', {}, h('b', {}, span(sum('out_min'))), 'вне здания в рабочее время'), h('div', {}, h('b', {}, past.filter(x => x.status === 'late').length), 'опозданий')),
    h('div', { class: 'top', css: { marginBottom: '0' } }, h('div', {}, h('h2', {}, `Проходы за ${ru(day)}: ${cur.pass_list.length}`), cur.note ? h('p', { 'data-raw': true }, cur.note) : null), btn('Исправить отметку', () => markDialog(p, cur, day))),
    cards.length ? h('div', { class: 'ps' }, cards) : h('div', { class: 'none' }, 'В этот день проходов нет'));
};
function passDialog(p, e, day) {
  const fig = (el, cap) => h('figure', {}, el, h('figcaption', {}, cap));
  dialog(`${hm(e.occurred_at)}, ${T(e.kind === 'exit' ? 'выход' : 'вход')}`, h('div', {}, h('div', { class: 'two', css: { display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '10px' } },
    fig(avatar(p.full_name, photo(p.photo_id)), 'Фото из карточки'), fig(e.has_snap ? h('img', { src: snap(e.id), alt: 'Фото прохода' }) : h('div', { class: 'im' }, 'Фото нет'), 'Фото с камеры')),
  h('dl', { class: 'sm', css: { marginTop: '16px' } }, h('div', {}, h('dt', {}, 'Камера'), h('dd', { 'data-raw': true }, e.camera_name)), h('div', {}, h('dt', {}, 'Дата'), h('dd', {}, ru(day))), e.confidence ? h('div', {}, h('dt', {}, 'Сходство'), h('dd', {}, Math.round(e.confidence * 100) + '%')) : null),
  e.review_status === 'pending' ? h('div', { class: 'sv' }, decide(e.id, 'confirm', 'Да, это он', 'p'), decide(e.id, 'reject', 'Нет, не он')) : null), true);
}

/* ------------------------------------------------------------------ проверка */
const decide = (id, decision, text, cls = 'o') => btn(text, run(async () => { await api(path('/reviews/' + id), 'POST', { decision }); closeDialog(); await again(); }), cls);
pages.review = async () => {
  const { reviews } = await api(path('/reviews'));
  return h('div', {}, h('div', { class: 'top' }, h('div', {}, h('h1', {}, 'Проверка'), h('p', {}, 'Камера не уверена, кто это. Сравните два фото и решите. Остальных она отмечает сама.'))),
    reviews.length ? h('div', { class: 'rv' }, reviews.map(e => h('article', {}, h('div', { class: 'two' },
      h('figure', {}, avatar(e.full_name, photo(e.photo_id)), h('figcaption', {}, 'Из карточки')), h('figure', {}, e.has_snap ? h('img', { src: snap(e.id), alt: 'Фото прохода', loading: 'lazy' }) : h('div', { class: 'im' }, 'Фото нет'), h('figcaption', {}, 'С камеры'))),
    h('b', { 'data-raw': true }, e.full_name), h('small', {}, `${ru(e.local_day)}, ${hm(e.occurred_at)}`), h('small', { 'data-raw': true }, e.camera_name), e.liveness !== null && e.liveness < .5 ? h('div', { class: 'nt warn' }, 'Похоже на фото или экран телефона') : null,
    h('div', { class: 'bt' }, decide(e.id, 'confirm', 'Да, это он', 'p'), decide(e.id, 'reject', 'Нет, не он')))))
      : h('div', { class: 'none' }, h('b', {}, 'Всё проверено'), 'Если камера засомневается, случай появится здесь.'));
};

/* ------------------------------------------------------------------ сотрудники */
const FACE = { ok: 'Подходит', unchecked: 'Проверяется', no_face: 'Лица не видно', multiple_faces: 'Несколько лиц', too_small: 'Лицо мелкое', unreadable: 'Файл не открылся', demo: 'Рисунок' };
const ready = s => (s.ai_ready ? ['Камера узнает', 'ok'] : !s.photos.length ? ['Нужно фото', 'bad'] : s.photos.some(p => p.face_status === 'unchecked') ? ['Фото проверяется', ''] : ['Фото не подошло', 'bad']);
const mainPhoto = s => (s.photos.find(p => p.source !== 'auto') || s.photos[0])?.id;
pages.staff = async () => {
  const { staff } = await api(path('/staff')), list = h('div', {}), q = h('input', { type: 'search', placeholder: 'Найти сотрудника', 'aria-label': 'Найти сотрудника' });
  let only = false; const bad = staff.filter(s => !s.ai_ready).length;
  const draw = () => { const s = q.value.trim().toLowerCase(), rows = staff.filter(x => (!only || !x.ai_ready) && (!s || (x.full_name + x.position + x.phone).toLowerCase().includes(s)));
    list.replaceChildren(...rows.map(x => { const [t, c] = ready(x); return h('button', { type: 'button', class: 'li', onclick: () => personDialog(x.id) }, h('div', { class: 'wh' }, avatar(x.full_name, photo(mainPhoto(x))), h('div', {}, h('b', { 'data-raw': true }, x.full_name), h('small', { 'data-raw': true }, x.position))), h('span', { 'data-raw': true }, x.phone || ''), h('span', { class: 'st ' + c }, t), icon('right')); }), rows.length ? '' : h('div', { class: 'none' }, 'Никого не нашли')); };
  q.addEventListener('input', draw); draw();
  const top = h('div', { class: 'top' }, h('div', {}, h('h1', {}, 'Сотрудники'), h('p', {}, staff.length ? `${staff.length} ${pl(staff.length, 'человек', 'человека', 'человек')}, камера узнает ${staff.length - bad}` : 'Кого камеры должны узнавать на входе.')), btn('Загрузить списком', importDialog), btn('Добавить', () => personDialog(null), 'p'));
  if (!staff.length) return h('div', {}, top, h('div', { class: 'none' }, h('b', {}, 'Список пуст'), 'Проще всего загрузить файл Excel или Word. Фото из файла тоже возьмём.', h('br'), btn('Загрузить списком', importDialog, 'p')));
  const chip = h('button', { type: 'button', class: 'chip', 'aria-pressed': 'false', onclick: () => { only = !only; chip.setAttribute('aria-pressed', only); draw(); } }, `Камера не узнает: ${bad}`);
  return h('div', {}, top, h('div', { class: 'fl' }, q, bad ? chip : null), list);
};
/* Фото с телефона весит 5-10 МБ: уменьшаем прямо в браузере. */
async function shrink(file) {
  let bmp; try { bmp = await createImageBitmap(file, { imageOrientation: 'from-image' }); } catch { throw Error('Не удалось открыть фото. Подойдут JPG и PNG.'); }
  const k = Math.min(1, 1400 / Math.max(bmp.width, bmp.height)), c = h('canvas', { width: Math.round(bmp.width * k), height: Math.round(bmp.height * k) });
  c.getContext('2d').drawImage(bmp, 0, 0, c.width, c.height); return c.toDataURL('image/jpeg', .9);
}
const readFile = file => new Promise((ok, no) => { const r = new FileReader(); r.onload = () => ok(r.result); r.onerror = () => no(Error('Файл не прочитался')); r.readAsDataURL(file); });
function drop(text, hint, accept, onfiles, multiple) {
  const input = h('input', { type: 'file', accept, multiple, 'aria-label': text }), box = h('div', { class: 'drop' }, h('b', {}, text), hint ? h('small', {}, hint) : null, input);
  input.addEventListener('change', async () => { const f = [...input.files]; input.value = ''; if (f.length) { box.style.opacity = .5; try { await onfiles(f); } catch (e) { toast(e.message, true); } box.style.opacity = ''; } });
  box.addEventListener('dragover', () => box.classList.add('on')); for (const e of ['dragleave', 'drop']) box.addEventListener(e, () => box.classList.remove('on'));
  return box;
}
async function personDialog(id) {
  const s = id ? (await api(path('/staff'))).staff.find(x => x.id === id) : null, queue = [], pics = h('div', { class: 'fts' });
  const send = async (pid, url) => api(path(`/staff/${pid}/photos`), 'POST', { data_base64: url });
  const redraw = () => pics.replaceChildren(...(s ? s.photos.map(p => h('figure', {}, h('img', { src: photo(p.id), alt: 'Фото сотрудника' }), h('button', { type: 'button', 'aria-label': 'Удалить фото', onclick: run(async () => { await api(path('/photos/' + p.id), 'DELETE'); personDialog(id); route(true); }) }, icon('x')), h('figcaption', {}, p.source === 'auto' ? 'С камеры' : FACE[p.face_status])))
    : queue.map((u, i) => h('figure', {}, h('img', { src: u, alt: 'Новое фото' }), h('button', { type: 'button', 'aria-label': 'Удалить фото', onclick: () => { queue.splice(i, 1); redraw(); } }, icon('x'))))),
  (s ? s.photos.filter(p => p.source !== 'auto').length : queue.length) < 5 ? drop('+ Фото', null, 'image/*', async files => { for (const f of files.slice(0, 5)) { const u = await shrink(f); if (s) await send(id, u); else if (queue.length < 5) queue.push(u); } if (s) { toast('Фото добавлено'); personDialog(id); route(true); } else redraw(); }, true) : '');
  redraw();
  const f = form('fs', async d => {
    if (s) { await api(path('/staff/' + id), 'PUT', { full_name: d.full_name, position: d.position, phone: d.phone }); toast('Сохранено'); } else {
      if (!d.ok) throw Error('Отметьте, что согласие сотрудника получено');
      const r = await api(path('/staff'), 'POST', { full_name: d.full_name, position: d.position, phone: d.phone, consent_confirmed: true });
      for (const u of queue) await send(r.id, u);
      toast('Сотрудник добавлен');
    }
    closeDialog(); await again();
  }, h('div', { class: 'w2' }, h('span', { class: 'lb' }, 'Фото'), pics, h('small', {}, '2–3 фото лица при хорошем свете: прямо и чуть сбоку.')),
  field('Фамилия и имя', h('input', { name: 'full_name', required: true, maxlength: 120, value: s?.full_name || '' }), null, true), field('Должность', h('input', { name: 'position', maxlength: 80, value: s?.position || '' })),
  field('Телефон', h('input', { name: 'phone', type: 'tel', maxlength: 20, placeholder: '+998 90 123 45 67', value: s?.phone || '' }), 'По нему сотрудник подключит Telegram'),
  s ? null : h('label', { class: 'ck w2' }, h('input', { type: 'checkbox', name: 'ok' }), h('span', {}, 'Сотрудник письменно согласился на обработку фото')),
  submit(s ? 'Сохранить' : 'Добавить', s ? btn('Приход и уход', () => { closeDialog(); go(`person/${id}/${S.today}`); }) : null, s && S.bot && !s.telegram ? btn('Ссылка на Telegram', async () => { try { const r = await api(path(`/staff/${id}/telegram-link`), 'POST', {}); dialog('Личная ссылка', inviteBox(r.url, 'Отправьте её сотруднику. Он нажмёт «Старт» и будет получать сообщения.')); } catch (e) { toast(e.message, true); } }) : null, s ? h('span', { class: 'sp' }) : null, s ? btn('Удалить', async () => {
    if (await ask('Удалить сотрудника?', `${s.full_name}. Удалятся его фото, проходы и отметки. Вернуть их нельзя.`, 'Удалить', true)) { try { await api(path('/staff/' + id), 'DELETE'); toast('Сотрудник удалён'); if (current()[0] === 'person') go('today'); else await again(); } catch (e) { toast(e.message, true); } }
  }, 'd') : null));
  dialog(s ? 'Карточка сотрудника' : 'Новый сотрудник', f);
}
function importDialog() {
  const box = h('div', {}, h('p', { css: { marginBottom: '16px' } }, 'Нужна колонка с ФИО. Должность, телефон и фото возьмём, если они есть в файле.'), drop('Выберите файл или перетащите сюда', 'Excel, Word или CSV, до 5 МБ', '.xlsx,.docx,.csv', async ([file]) => {
    const body = { filename: file.name, data_base64: await readFile(file) }, r = await api(path('/import/staff'), 'POST', { ...body, dry_run: true }), errors = h('ul', { class: 'rows' }, r.errors.slice(0, 20).map(e => h('li', {}, h('small', {}, `Строка ${e.row}: `), h('small', {}, e.error))));
    dialog('Проверьте список', form('', async d => {
      if (!d.ok) throw Error('Отметьте, что согласия сотрудников получены');
      const x = await api(path('/import/staff'), 'POST', { ...body, dry_run: false, consent_confirmed: true });
      closeDialog(); toast(`Добавлено: ${x.created}, обновлено: ${x.updated}, фото: ${x.photos}`); await again();
    }, h('div', { class: 'num' }, h('div', {}, h('b', {}, r.created), 'новых'), h('div', {}, h('b', {}, r.updated), 'обновим'), h('div', {}, h('b', {}, r.rows.filter(x => x.photo).length), 'с фото')),
    h('ul', { class: 'rows', css: { maxHeight: '260px', overflowY: 'auto', marginBottom: '16px' } }, r.rows.map(x => h('li', {}, h('div', {}, h('b', { 'data-raw': true }, x.full_name), h('small', { 'data-raw': true }, [x.position, x.phone].filter(Boolean).join(', '))), x.photo ? h('span', { class: 'tg in' }, 'с фото') : null))),
    r.errors.length ? h('div', { class: 'nt warn', css: { marginBottom: '16px' } }, 'Эти строки пропустим', errors) : null,
    h('label', { class: 'ck', css: { marginBottom: '16px' } }, h('input', { type: 'checkbox', name: 'ok' }), h('span', {}, 'Сотрудники письменно согласились на обработку фото')), submit(`Загрузить: ${r.rows.length}`)));
  }), h('p', { css: { marginTop: '14px' } }, 'Нет готового файла? ', h('a', { href: '/api/import/staff-template.csv' }, 'Скачайте образец')));
  dialog('Загрузить списком', box);
}
