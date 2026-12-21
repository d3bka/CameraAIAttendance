'use strict';
/* Обзор в стиле NotifierAPP (круг посещаемости) и обучение по кабинету. Подключается последним, после всех pages.*. */

/* ------------------------------------------------------------------ overview: attendance circle */
(() => {
  const NS = 'http://www.w3.org/2000/svg', C = 2 * Math.PI * 72;
  const svgEl = (tagName, attrs) => { const n = document.createElementNS(NS, tagName); for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v); return n; };
  const arrow = () => { const s = svgEl('svg', { class: 'ic', viewBox: '0 0 20 20', 'aria-hidden': 'true' }); s.append(svgEl('path', { d: 'm8 5 5 5-5 5' })); return s; };
  const _overview = pages.overview;
  pages.overview = async () => {
    const node = await _overview();
    if (!state.sid) return node;
    let o;
    try { o = await api(sPath('/overview?date=' + (state.cache.date || state.today))); } catch { return node; }
    const st = o.stats, total = st.students || 0;
    if (!total) return node;
    const segs = [
      { k: 'seen', n: st.seen_today, c: 'var(--okb)', h: 'Замечены', d: 'Камера, КПП или отметка учителя', go: 'attendance' },
      { k: 'not', n: st.not_seen, c: 'var(--wait)', h: 'Не замечены', d: 'Пока нигде не отмечены', go: 'attendance' },
    ];
    const svg = svgEl('svg', { viewBox: '0 0 200 200', role: 'img', 'aria-label': `Замечены ${st.seen_today} из ${total}` });
    svg.append(svgEl('circle', { class: 'bg', cx: 100, cy: 100, r: 72 }));
    let off = 0;
    const many = segs.filter(s => s.n).length > 1, arcs = [];
    for (const s of segs) {
      if (!s.n) continue;
      const len = C * s.n / total, arc = svgEl('circle', { 'data-k': s.k, cx: 100, cy: 100, r: 72, stroke: s.c, 'stroke-dasharray': `0 ${C}`, 'stroke-dashoffset': -off });
      arc.dataset.full = `${Math.max(len - (many ? 2 : 0), 0.1)} ${C}`; off += len; svg.append(arc); arcs.push(arc);
    }
    const pie = h('div', { class: 'pie', id: 'ov-pie' }, svg,
      h('div', { class: 'mid' }, h('b', {}, String(st.seen_today), h('small', {}, '/' + total)), h('span', {}, 'замечены сегодня')));
    const rows = [...segs,
      { k: 'rev', n: st.pending_reviews || 0, c: 'var(--warnb)', h: 'Ждут проверки', d: 'Неуверенные распознавания для учителя', go: 'reviews' },
      { k: 'cam', n: `${st.cameras_online}/${st.cameras}`, c: st.cameras_online < st.cameras ? 'var(--badb)' : 'var(--acc)', h: 'Камеры работают', d: 'Сигнал от AI-воркера за 3 минуты', go: 'cameras' }];
    const legend = h('div', { class: 'legend2', id: 'ov-legend' }, rows.map(r => {
      const b = h('button', { type: 'button', 'data-k': r.k, onclick: () => navigate(r.go) }, h('i', {}), h('span', {}, h('em', {}, r.h), h('small', {}, r.d)), h('b', {}, String(r.n)), arrow());
      b.style.setProperty('--c', r.c);
      return b;
    }));
    const hot = k => { svg.classList.toggle('dim', !!k && arcs.some(a => a.dataset.k == k)); arcs.forEach(a => a.classList.toggle('hot', a.dataset.k == k)); legend.querySelectorAll('button').forEach(b => b.classList.toggle('hot', b.dataset.k == k)); };
    legend.querySelectorAll('button').forEach(b => { b.addEventListener('mouseenter', () => hot(b.dataset.k)); b.addEventListener('mouseleave', () => hot('')); });
    arcs.forEach(a => { a.addEventListener('mouseenter', () => hot(a.dataset.k)); a.addEventListener('mouseleave', () => hot('')); });
    requestAnimationFrame(() => requestAnimationFrame(() => arcs.forEach(a => a.setAttribute('stroke-dasharray', a.dataset.full))));
    const hero = h('div', { class: 'ovh' }, pie, legend);
    const head = node.querySelector('.heading');
    if (head) head.after(hero); else node.prepend(hero);
    node.querySelector('.stats')?.remove();  // те же цифры теперь в круге и списке рядом
    return node;
  };
})();

/* ------------------------------------------------------------------ tour */
(() => {
  const STEPS = [
    { at: '#ov-pie', pad: 12, h: 'Кто сегодня пришёл', t: 'Зелёные уже замечены камерой, турникетом или учителем. Нажмите на строку справа, чтобы открыть журнал или проверку.' },
    { at: '.checklist', panel: true, h: 'Ваш план подключения', t: 'Шаги до полной автоматики. Готовые отмечаются сами, нажмите на шаг, чтобы перейти к нему.' },
    { at: '[data-page=attendance]', h: 'Журнал', t: 'Посещаемость по урокам. Камера ставит отметки сама, учитель может исправить любую одним нажатием.' },
    { at: '[data-page=staff]', h: 'Сотрудники и КПП', t: 'Кто когда пришёл и ушёл, табель за месяц и выгрузка в Excel.' },
    { at: '[data-page=schedule]', h: 'Расписание', t: 'Загрузите файл, который уже есть в школе, и система будет знать, какой урок в каком кабинете.' },
    { at: '[data-page=students]', h: 'Классы и ученики', t: 'Импорт из Excel и по 1–5 фото каждого ребёнка. Без фото AI его не узнает.' },
    { at: '[data-page=reviews]', h: 'Проверка AI', t: 'Сюда попадают только неуверенные случаи. Последнее слово всегда за человеком.' },
    { at: '[data-page=cameras]', h: 'Камеры и AI', t: 'Камеры кабинетов и КПП из регистратора или по RTSP. Здесь видно, какая работает.' },
    { at: '[data-page=notify]', h: 'Telegram', t: 'Родители получают «пришёл», «опоздал», «нет на уроке». Директор получает сводку за день.' },
    { at: '.prefs', h: 'Язык и тема', t: 'O‘zbekcha или русский, светлая или тёмная тема. Кнопка «?» снова откроет это обучение.' },
  ];
  const T = window.T || (s => s), seen = el => el && el.getClientRects().length && el.getBoundingClientRect().width > 0;
  const pl = (n, a, b, c) => (n % 10 == 1 && n % 100 != 11 ? a : n % 10 >= 2 && n % 10 <= 4 && (n % 100 < 10 || n % 100 >= 20) ? b : c);
  const NS = 'http://www.w3.org/2000/svg';
  const icon = d => { const s = document.createElementNS(NS, 'svg'); s.setAttribute('class', 'ic'); s.setAttribute('viewBox', '0 0 20 20'); s.setAttribute('aria-hidden', 'true'); const p = document.createElementNS(NS, 'path'); p.setAttribute('d', d); s.append(p); return s; };

  const box = h('dialog', { id: 'tour', 'aria-labelledby': 'tu-h' });
  const hole = h('div', { class: 'tu-o' }), head = h('h2', { id: 'tu-h', tabindex: '-1' }), body = h('div', { class: 'tu-b' }), foot = h('div', { class: 'tu-f' });
  const x = h('button', { type: 'button', class: 'tu-x', 'data-t': 'close', 'aria-label': 'Закрыть обучение' }, icon('m5 5 10 10M15 5 5 15'));
  const card = h('div', { class: 'tu-c' }, head, body, foot, x);
  box.append(hole, card); document.body.append(box);
  let n = -1, timer, last = '';
  const target = () => {
    const s = STEPS[n]; if (!s) return null;
    let el = [...document.querySelectorAll(s.at)].find(seen) || null;
    if (el && s.panel) el = el.closest('.panel') || el;
    return el;
  };
  function fit() {
    const el = target(), W = innerWidth, H = innerHeight, small = W < 680, cw = card.offsetWidth, ch = card.offsetHeight;
    const r = el && el.getBoundingClientRect(), key = [n, W, H, ch, r && [r.left, r.top, r.width, r.height].map(Math.round)].join();
    if (key == last) return; last = key;
    let left = (W - cw) / 2, top = (H - ch) / 2, q = { left: W / 2, top: H / 2, width: 0, height: 0 };
    if (r) {
      const p = STEPS[n].pad ?? 8, l = Math.max(6, r.left - p), t = Math.max(6, r.top - p);
      q = { left: l, top: t, width: Math.min(W - 6, r.right + p) - l, height: Math.min(H - 6, r.bottom + p) - t };
      const R = q.left + q.width, B = q.top + q.height, g = 16, mid = (a, size, max) => Math.min(Math.max(a, 12), max - size - 12);
      if (small) { top = q.top + q.height / 2 > H / 2 ? 12 : H - ch - 12; left = 12; if (q.height > H - ch - 60) top = H - ch - 12; }
      else if (H - B > ch + g) { top = B + g; left = mid(q.left, cw, W); }
      else if (q.top > ch + g) { top = q.top - ch - g; left = mid(q.left, cw, W); }
      else if (W - R > cw + g) { left = R + g; top = mid(q.top, ch, H); }
      else if (q.left > cw + g) { left = q.left - cw - g; top = mid(q.top, ch, H); }
      else { left = W - cw - 24; top = H - ch - 24; }
    }
    for (const k in q) hole.style[k] = q[k] + 'px';
    hole.classList.toggle('nil', !r); card.style.left = left + 'px'; card.style.top = top + 'px';
  }
  const btn = (act, text, cls) => h('button', { type: 'button', class: cls, 'data-t': act }, T(text));
  const items = () => [...document.querySelectorAll('.checklist .check-item')].map(b => ({ ok: b.classList.contains('ok'), n: b.lastChild.textContent, el: b }));
  function show(i) {
    const step = i - n; n = i;
    if (n >= 0 && n < STEPS.length) {
      const s = STEPS[n], el = target();
      if (!el) return show(n + (step < 0 ? -1 : 1));  // этого раздела у роли или на этом экране нет
      el.scrollIntoView({ block: 'center', inline: 'center' });
      head.textContent = T(s.h); body.replaceChildren(h('p', {}, T(s.t)));
      foot.replaceChildren(h('span', { class: 'tu-n' }, STEPS.map((_, k) => h('i', { class: k <= n ? 'on' : '' }))), btn('prev', 'Назад', 'o'), btn('next', 'Дальше', 'p'));
    } else if (n < 0) {
      head.textContent = T('Покажем, где что находится');
      body.replaceChildren(h('p', {}, T('Минута, и вы знаете весь кабинет. В конце будет список: что уже готово и что осталось до автоматической посещаемости.')),
        h('div', { class: 'lng big', role: 'group', 'aria-label': 'Til / Язык' }, h('button', { type: 'button', 'data-lang': 'uz' }, 'O‘zbekcha'), h('button', { type: 'button', 'data-lang': 'ru', 'data-raw': true }, 'Русский')));
      foot.replaceChildren(btn('end', 'Сразу к списку', 'o'), btn('next', 'Показать', 'p'));
    } else plan();
    card.classList.toggle('big', n < 0 || n >= STEPS.length);
    last = ''; fit(); foot.querySelector('.p')?.focus({ preventScroll: true });
  }
  function plan() {
    const a = items(), left = a.filter(x => !x.ok).length, next = a.findIndex(x => !x.ok);
    head.textContent = !a.length ? T('Всё готово, посещаемость идёт сама') : T(`До автоматики: ${left} ${pl(left, 'шаг', 'шага', 'шагов')}`);
    const check = () => icon('m4.5 10.5 3.7 3.7 7.3-8');
    body.replaceChildren(a.length ? h('ol', { class: 'tu-r' }, a.map((x, i) => h('li', { class: x.ok ? 'ok' : i == next ? 'now' : '' },
      h('button', { type: 'button', onclick: () => { close(); x.el.click(); } }, h('span', { class: 'tu-m' }, x.ok ? check() : String(i + 1)),
        h('span', {}, h('b', {}, x.n), h('small', {}, T(x.ok ? 'Готово' : 'Нажмите, чтобы перейти'))), icon('m8 5 5 5-5 5')))))
      : h('p', {}, T('Классы, фото, камеры, расписание и учителя на месте. Загляните в «Проверку AI», если там что-то есть.')));
    foot.replaceChildren(btn('again', 'Показать ещё раз', 'o'), btn('close', 'Закрыть', 'p'));
  }
  function start(i = -1) {
    if (box.open) return;
    n = i > 0 ? i : -2; box.showModal(); show(i); timer = setInterval(fit, 200);
  }
  function close() { clearInterval(timer); box.close(); store('toured', '1'); }
  box.addEventListener('cancel', e => { e.preventDefault(); close(); });
  box.addEventListener('keydown', e => { if (n < 0 || n >= STEPS.length) return; if (e.key == 'ArrowRight') show(n + 1); else if (e.key == 'ArrowLeft') show(n - 1); });
  box.addEventListener('click', e => {
    const b = e.target.closest('[data-t]'); if (!b) return; const t = b.dataset.t;
    if (t == 'next') show(n + 1); else if (t == 'prev') show(n - 1); else if (t == 'end') show(STEPS.length); else if (t == 'again') show(0); else close();
  });
  addEventListener('resize', fit);
  const ready = (fn, tries = 60) => { if (document.querySelector('#ov-pie') || (state.page == 'overview' && document.querySelector('.content .heading'))) fn(); else if (tries) setTimeout(() => ready(fn, tries - 1), 150); };
  document.addEventListener('click', e => {
    if (!e.target.closest('[data-tour]')) return;
    const go = () => ready(() => start(store('toured') ? STEPS.length : -1));
    if (state.page != 'overview') { navigate('overview'); setTimeout(go, 300); } else go();
  });
  // первый вход админа школы: обучение открывается само на обзоре
  const auto = () => { if (!store('toured') && state.me && isAdmin() && !isSuper() && state.page == 'overview') ready(() => start()); };
  new MutationObserver(() => { if (document.querySelector('#ov-pie') || document.querySelector('.content .checklist')) auto(); }).observe(document.body, { childList: true, subtree: true });
})();
