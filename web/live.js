'use strict';
/* «Онлайн»: the client's cameras live, 1-2 frames/s through its own AI worker. Nothing is recorded:
   the server keeps only the latest frame of each camera in memory for a few seconds. */

const LIVE_KEEPALIVE_MS = 10000;
const LIVE_MAX = 16;
const live = { timers: [], big: null };

function liveStop() {
  live.timers.forEach(t => clearInterval(t));
  live.timers = [];
  live.big = null;
}

function liveImage(cam, img, status, everyMs) {
  /* swap the picture only after the next frame has loaded: no flicker, the last frame stays on a hiccup */
  let busy = false;
  let misses = 0;
  let tick = 0;
  return setInterval(() => {
    if (busy || document.hidden) return;
    if (misses > 3 && ++tick % 5) return;  // no frames (worker off): ask 5x less often instead of every tick
    busy = true;
    const next = new Image();
    next.onload = () => { img.src = next.src; img.hidden = false; misses = 0; status.textContent = ''; busy = false; };
    next.onerror = () => {
      busy = false;
      if (++misses > 3) { img.hidden = misses > 15 ? true : img.hidden; status.textContent = 'ждём кадр от AI-воркера…'; }
    };
    next.src = sPath(`/cameras/${cam.id}/live.jpg?t=${Date.now()}`);
  }, everyMs);
}

pages.live = async () => {
  liveStop();
  const { cameras } = await api(sPath('/cameras'));
  const usable = cameras.filter(c => c.enabled);
  const chosen = (state.cache.liveIds || usable.slice(0, 9).map(c => c.id)).filter(id => usable.some(c => c.id === id)).slice(0, LIVE_MAX);
  state.cache.liveIds = chosen;
  const shown = usable.filter(c => chosen.includes(c.id));

  const keepalive = async () => {
    if (state.page !== 'live') { liveStop(); return; }
    if (document.hidden) return;
    const small = shown.filter(c => c.id !== live.big).map(c => c.id);
    try {
      if (small.length) await api(sPath('/live'), 'POST', { camera_ids: small, size: 'small' });
      if (live.big) await api(sPath('/live'), 'POST', { camera_ids: [live.big], size: 'large' });
    } catch (e) { toast(e.message, true); liveStop(); }
  };

  const tiles = shown.map(c => {
    const img = h('img', { alt: c.name, hidden: true });
    const status = h('div', { class: 'live-status' }, c.source_type ? 'подключаемся к камере…' : 'источник видео не задан');
    live.timers.push(liveImage(c, img, status, 1000));
    return h('button', { class: 'live-tile', type: 'button', title: 'Открыть крупно', onclick: () => openBig(c, keepalive) },
      h('div', { class: 'live-frame' }, img, status),
      h('div', { class: 'live-caption' }, h('strong', {}, c.name), h('small', {}, `${KIND_NAMES[c.kind] || c.kind} · ${c.room}`),
        c.seen_recently ? tag('AI на связи', 'good') : tag('нет сигнала', 'bad')));
  });
  if (shown.length) {
    keepalive();
    live.timers.push(setInterval(keepalive, LIVE_KEEPALIVE_MS));
  }

  const picker = h('div', { class: 'live-picker' }, usable.map(c => {
    const box = h('input', { type: 'checkbox', checked: chosen.includes(c.id) });
    box.addEventListener('change', () => {
      const ids = new Set(state.cache.liveIds);
      if (box.checked) ids.add(c.id); else ids.delete(c.id);
      if (ids.size > LIVE_MAX) { box.checked = false; toast(`Не больше ${LIVE_MAX} камер одновременно`, true); return; }
      state.cache.liveIds = [...ids];
      refresh();
    });
    return h('label', { class: 'day-check' }, box, c.name);
  }));

  return h('div', {}, heading('LIVE', 'Онлайн-просмотр', 'Камеры в реальном времени (1–2 кадра в секунду). Видео идёт через AI-воркер на вашем компьютере и нигде не записывается.',
    h('button', { class: 'btn secondary', type: 'button', onclick: () => navigate('cameras') }, 'Камеры и AI')),
  usable.length ? panel('Какие камеры показывать', picker) : null,
  shown.length ? h('div', { class: 'live-grid' }, tiles)
    : panel(null, empty(usable.length ? 'Отметьте камеры выше.' : 'Камер пока нет — добавьте их в «Камеры и AI» (из регистратора или по RTSP).')),
  h('div', { class: 'note' }, 'Если кадров нет: проверьте, что компьютер с AI-воркером включён и в «Камеры и AI» камера в статусе «работает» или «ждёт расписания». ',
    'Камера открывается только пока эта страница открыта, и закрывается через ~20 секунд после ухода со страницы.'));
};

function openBig(cam, keepalive) {
  live.big = cam.id;
  keepalive();
  const img = h('img', { alt: cam.name, class: 'live-big', hidden: true });
  const status = h('div', { class: 'live-status' }, 'переключаем на крупное изображение…');
  const timer = liveImage(cam, img, status, 500);
  live.timers.push(timer);
  const dialog = $('dialog');
  const close = () => { clearInterval(timer); live.big = null; dialog.removeEventListener('close', close); };
  dialog.addEventListener('close', close);
  openDialog(`${cam.name} · ${cam.room}`, h('div', { class: 'live-frame big' }, img, status));
}

/* leaving the page stops polling (the worker closes the camera by itself when keep-alives stop) */
const _navigateBeforeLive = navigate;
navigate = async function (page) {
  if (page !== 'live') liveStop();
  return _navigateBeforeLive(page);
};
