'use strict';
/* Обучение: показывает разделы на месте, в конце список того, что осталось настроить. */
(() => {
  const STEPS = [
    { at: '#tabs', pad: 8, h: 'Кто сейчас где', t: 'На месте, вышли, не пришли. Нажмите на полосу, и список покажет только их.' },
    { at: '#page button.tr', h: 'День сотрудника', t: 'Зелёное: на месте. Красное: вышел и отсутствовал. Рядом фото с последнего прохода. Нажмите, чтобы увидеть неделю и фото каждого прохода.' },
    { at: '#n-staff', h: 'Сотрудники', t: 'Список и фото. Его можно загрузить целиком из Excel или Word.' },
    { at: '#n-review', h: 'Проверка', t: 'Сюда попадают случаи, когда камера не уверена. Вы сравниваете два фото и решаете.' },
    { at: '#n-cameras', h: 'Камеры', t: 'Видео с входа прямо сейчас и состояние каждой камеры.' },
    { at: '#n-setup', h: 'Настройка', t: 'Пять карточек. Когда все станут зелёными, всё работает само.' },
    { at: '.prefs', h: 'Язык и тема', t: 'O‘zbekcha или русский, светлая или тёмная. Знак вопроса снова откроет это обучение.' },
  ];
  const T = window.T || (s => s), seen = el => el && el.getClientRects().length && el.getBoundingClientRect().width > 0;
  const box = h('dialog', { id: 'tour', 'aria-labelledby': 'tu-h' });
  const hole = h('div', { class: 'tu-o' }), head = h('h2', { id: 'tu-h', tabindex: '-1' }), body = h('div', { class: 'tu-b' }), foot = h('div', { class: 'tu-f' });
  const x = h('button', { type: 'button', class: 'tu-x icb', 'data-t': 'close', 'aria-label': 'Закрыть обучение' }, icon('x'));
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
  const items = () => (S.setup ? window.setupItems() : []);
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
      body.replaceChildren(h('p', {}, T('Это займёт минуту. В конце будет список: что готово и что осталось настроить.')),
        h('div', { class: 'lng big', role: 'group', 'aria-label': 'Til / Язык' }, h('button', { type: 'button', 'data-lang': 'uz' }, 'O‘zbekcha'), h('button', { type: 'button', 'data-lang': 'ru', 'data-raw': true }, 'Русский')));
      foot.replaceChildren(btn('end', 'Сразу к списку', 'o'), btn('next', 'Показать', 'p'));
    } else plan();
    card.classList.toggle('big', n < 0 || n >= STEPS.length);
    last = ''; fit(); foot.querySelector('.p')?.focus({ preventScroll: true });
  }
  function plan() {
    const a = items(), left = a.filter(x => !x.ok).length, next = a.findIndex(x => !x.ok);
    head.textContent = left ? T(`Осталось настроить: ${left}`) : T('Всё готово');
    body.replaceChildren(h('ol', { class: 'tu-r' }, a.map((x, i) => h('li', { class: x.ok ? 'ok' : i === next ? 'now' : '' },
      h('button', { type: 'button', onclick: () => { close(); go('setup/' + x.id); } }, h('span', { class: 'tu-m' }, x.ok ? icon('ok') : String(i + 1)), h('b', {}, x.h), icon('right'))))));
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
  const begin = i => { if (current()[0] === 'today') start(i); else { go('today'); setTimeout(() => start(i), 700); } };
  document.addEventListener('click', e => { if (e.target.closest('[data-tour]')) begin(store('toured') ? STEPS.length : -1); });
  // первый вход администратора клиента: обучение открывается само
  const wait = setInterval(() => { if (!S.me) return; if (isOwner() || store('toured')) { clearInterval(wait); return; } if (current()[0] === 'today' && !$('page').querySelector('.load') && $('page').firstChild) { clearInterval(wait); start(); } }, 400);
})();
