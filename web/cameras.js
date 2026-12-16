'use strict';
/* «Камеры и AI»: cameras with their video source (NVR channel or RTSP), live health, one-click check
   with a snapshot, NVR registry with channel discovery, and the AI settings. Replaces pages.cameras from app.js. */

const STREAM_NAMES = { main: 'основной поток', sub: 'доп. поток' };

function camStatus(c) {
  const s = c.stats || {};
  if (!c.enabled) return [tag('выключена', 'muted'), 'AI не подключается к камере'];
  if (!c.seen_recently) {
    if (c.last_seen_at) return [tag('нет сигнала', 'bad'), 'последний сигнал ' + fmtDateTime(c.last_seen_at) + (c.last_error ? ' · ' + c.last_error : '')];
    return [tag('не подключалась', c.source_type ? 'warn' : 'dim'), c.source_type ? 'AI-воркер ещё не прислал сигнал' : 'источник видео не задан'];
  }
  if (s.idle) return [tag('ждёт расписания', 'info'), 'AI жив, камера включится по расписанию'];
  if (!c.online) return [tag('ошибка', 'bad'), c.last_error || 'кадров нет'];
  const bits = [];
  if (s.width) bits.push(`${s.width}×${s.height}`);
  if (s.fps !== undefined) bits.push(`${s.fps} к/с`);
  if (s.faces !== undefined) bits.push(`лиц/мин: ${s.faces}`);
  if (s.max_face) bits.push(`макс. лицо ${s.max_face}px`);
  return [tag('работает', 'good'), bits.join(' · ')];
}

function camSource(c) {
  if (c.source_type === 'nvr') return [c.nvr_name || 'регистратор', `канал D${c.nvr_channel} · ${STREAM_NAMES[c.stream] || c.stream}`
    + (c.nvr_decoder === 'sdk' ? ' · SDK Hikvision' : ' · RTSP')];
  if (c.source_type === 'rtsp') return ['RTSP', c.rtsp_url];
  return ['—', 'не задан (или в файле воркера)'];
}

/* Cyrillic names ("Кабинет 5-А") used to lose every letter and all became "5" -> duplicate-key errors. */
const TRANSLIT = { а: 'a', б: 'b', в: 'v', г: 'g', д: 'd', е: 'e', ё: 'yo', ж: 'zh', з: 'z', и: 'i', й: 'y', к: 'k', л: 'l', м: 'm', н: 'n',
  о: 'o', п: 'p', р: 'r', с: 's', т: 't', у: 'u', ф: 'f', х: 'x', ц: 'ts', ч: 'ch', ш: 'sh', щ: 'sch', ъ: '', ы: 'y', ь: '', э: 'e', ю: 'yu',
  я: 'ya', ў: 'o', қ: 'q', ғ: 'g', ҳ: 'h' };
const slug = text => [...(text || '').toLowerCase()].map(c => TRANSLIT[c] ?? c).join('')
  .replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '').slice(0, 40) || 'cam';
const guessKind = name => /vixod|vyhod|exit|выход/i.test(name) ? 'exit' : /vxod|kpp|vorota|entry|вход|кпп/i.test(name) ? 'entry' : 'observe';

pages.cameras = async () => {
  const [{ cameras }, schools, nvrResp] = await Promise.all([api(sPath('/cameras')), api('/api/schools'),
    isAdmin() ? api(sPath('/nvrs')) : Promise.resolve({ nvrs: [] })]);
  const school = schools.schools.find(s => s.id === state.sid);
  const nvrs = nvrResp.nvrs;
  const ctx = { cameras, nvrs };

  const rows = cameras.map(c => {
    const [st, detail] = camStatus(c);
    const [src, srcDetail] = camSource(c);
    return h('tr', {},
      h('td', {}, h('strong', {}, c.name), h('div', { class: 'device-meta' }, `${c.camera_key} · ${c.room}`)),
      h('td', {}, KIND_NAMES[c.kind]),
      h('td', {}, src, h('div', { class: 'device-meta' }, srcDetail)),
      h('td', {}, st, h('div', { class: 'device-meta' }, detail),
        c.stats && c.stats.garbled ? h('div', { class: 'device-meta bad-text' }, 'Видео искажено — шифрование потока на регистраторе') : null),
      isAdmin() ? h('td', { class: 'actions' },
        h('button', { class: 'mini-btn neutral', type: 'button', onclick: () => checkCamera(c) }, 'Проверить'),
        h('button', { class: 'mini-btn neutral', type: 'button', onclick: () => cameraDialog(ctx, c) }, 'Изменить'),
        h('button', { class: 'mini-btn neutral', type: 'button', onclick: async () => {
          try { await api(sPath('/cameras/' + c.id), 'PUT', { enabled: !c.enabled }); toast(c.enabled ? 'Камера выключена' : 'Камера включена'); refresh(); }
          catch (e) { toast(e.message, true); }
        } }, c.enabled ? 'Выкл.' : 'Вкл.'),
        h('button', { class: 'mini-btn', type: 'button', onclick: async () => {
          if (!await confirmDialog(`Удалить камеру ${c.name}? Её события будут удалены.`)) return;
          try { await api(sPath('/cameras/' + c.id), 'DELETE'); toast('Камера удалена'); refresh(); } catch (e) { toast(e.message, true); }
        } }, 'Удалить')) : null);
  });
  const working = cameras.filter(c => c.online).length;
  const broken = cameras.filter(c => c.enabled && c.last_seen_at && (!c.seen_recently || (!c.online && !(c.stats || {}).idle))).length;

  return h('div', {}, heading('DEVICES & AI', 'Камеры и распознавание',
    'Камеры добавляются здесь: из регистратора (NVR) по каналу или прямым RTSP-адресом. AI-воркер подхватывает изменения сам за ~30 секунд.',
    h('button', { class: 'btn secondary', type: 'button', onclick: refresh }, '↻ Обновить'),
    isAdmin() ? h('button', { class: 'btn primary', type: 'button', onclick: () => cameraDialog(ctx, null) }, '+ Камера') : null),
    h('div', { class: 'stats' },
      statCard('Камер', cameras.length, `${cameras.filter(c => c.enabled).length} включено`),
      statCard('Работают сейчас', working, 'кадры идут, видео в порядке'),
      statCard('С проблемой', broken, 'нет сигнала или ошибка видео'),
      statCard('Регистраторов', nvrs.length, 'NVR в сети школы')),
    panel('Камеры школы', table(['Камера', 'Тип', 'Источник видео', 'Состояние', isAdmin() ? '' : null].filter(x => x !== null), rows, 'Камер нет'),
      h('div', { class: 'note' }, '«Проверить» — AI-воркер подключится к камере и пришлёт кадр с рамками лиц: зелёная — лицо достаточно крупное для распознавания, красная — мелкое. Кадр хранится только в памяти 10 минут.')),
    h('div', { class: 'twocol form-layout' },
      isAdmin() ? nvrPanel(ctx) : null,
      h('div', {}, aiSettingsPanel(school), workerHelp())));
};

/* ------------------------------------------------------------------ check (snapshot) */
async function checkCamera(c) {
  const box = h('div', {}, h('p', { class: 'hint' }, 'Запрос отправлен. Ждём AI-воркер: он подключится к камере (до 30 секунд)…'));
  openDialog('Проверка: ' + c.name, box);
  const ticket = checkCamera.ticket = (checkCamera.ticket || 0) + 1;
  try { await api(sPath(`/cameras/${c.id}/check`), 'POST', {}); }
  catch (e) { box.replaceChildren(h('div', { class: 'alert bad' }, e.message)); return; }
  const started = Date.now();
  while (Date.now() - started < 60000) {
    await new Promise(r => setTimeout(r, 2000));
    if (ticket !== checkCamera.ticket || !$('dialog').open) return;
    let snap;
    try { snap = await api(sPath(`/cameras/${c.id}/snapshot`)); } catch (e) { box.replaceChildren(h('div', { class: 'alert bad' }, e.message)); return; }
    if (snap.state === 'ready') { box.replaceChildren(snapshotView(c, snap)); return; }
    if (snap.state === 'none') break;
  }
  if (ticket === checkCamera.ticket) box.replaceChildren(h('div', { class: 'alert warn' },
    'AI-воркер не ответил. Он запущен на компьютере в сети камер? ', h('code', {}, 'face_worker.py --config data\\cameras-school-' + state.sid + '.json')));
}

function snapshotView(c, s) {
  const facts = [];
  if (s.width) facts.push(`Разрешение: ${s.width}×${s.height}`);
  if (s.faces !== undefined) facts.push(`Лиц в кадре: ${s.faces}` + (s.max_face ? `, самое крупное ${s.max_face}px` : ''));
  if (s.frames !== undefined) facts.push(`Кадров за ${s.seconds} с: ${s.frames}`);
  const verdict = s.error ? h('div', { class: 'alert bad' }, s.error)
    : s.faces && s.max_face < 60 ? h('div', { class: 'alert warn' }, 'Видео идёт, но лица мелкие (<60px): нужен основной поток или камера ближе к проходу.')
      : h('div', { class: 'alert good' }, 'Видео идёт нормально.');
  return h('div', {}, verdict,
    s.has_image ? h('img', { src: sPath(`/cameras/${c.id}/snapshot.jpg?t=${Date.now()}`), alt: 'кадр с камеры', class: 'snapshot' }) : null,
    h('ul', { class: 'hint' }, facts.map(f => h('li', {}, f))),
    h('p', { class: 'device-meta' }, 'Снято ' + fmtDateTime(s.taken_at)));
}

/* ------------------------------------------------------------------ camera create / edit */
function cameraDialog(ctx, cam, preset = {}) {
  const v = { name: '', room: '', kind: 'entry', source_type: ctx.nvrs.length ? 'nvr' : 'rtsp', nvr_id: ctx.nvrs[0] && ctx.nvrs[0].id,
    nvr_channel: '', stream: 'main', rtsp_url: '', camera_key: '', ...(cam || {}), ...preset };
  const key = cam ? null : input('camera_key', { required: true, pattern: '[a-zA-Z0-9_.\\-]{1,50}', placeholder: 'kpp_vxod', value: v.camera_key });
  const name = input('name', { required: true, maxlength: 120, value: v.name, placeholder: 'КПП вход с улицы' });
  if (key) name.addEventListener('input', () => { if (!key.dataset.touched) key.value = slug(name.value); });
  if (key) key.addEventListener('input', () => { key.dataset.touched = '1'; });
  const kind = select('kind', [['entry', 'Вход (КПП, турникет)'], ['exit', 'Выход'], ['classroom', 'Камера в классе (AI)'], ['observe', 'Только наблюдение (без AI)']]);
  kind.value = v.kind;
  const stype = select('source_type', [['nvr', 'Канал регистратора (NVR)'], ['rtsp', 'RTSP-адрес камеры'], ['', 'Не задан (в файле воркера)']]);
  stype.value = v.source_type || '';
  const nvrSel = select('nvr_id', ctx.nvrs.map(n => [String(n.id), `${n.name} (${n.host})`]));
  if (v.nvr_id) nvrSel.value = String(v.nvr_id);
  const nvrBox = h('div', {},
    ctx.nvrs.length ? field('Регистратор', nvrSel) : h('div', { class: 'alert warn' }, 'Сначала добавьте регистратор в блоке «Регистраторы (NVR)».'),
    field('Номер канала (D1 = 1)', input('nvr_channel', { type: 'number', min: 1, max: 512, value: v.nvr_channel || '' })),
    field('Поток', (() => { const s = select('stream', [['main', 'Основной (1080p, для распознавания)'], ['sub', 'Дополнительный (слабый ПК)']]); s.value = v.stream; return s; })()));
  const rtspBox = h('div', {}, field('RTSP-адрес', input('rtsp_url', { value: v.rtsp_url || '', placeholder: 'rtsp://admin:пароль@192.168.1.64:554/Streaming/Channels/101' })),
    cam && cam.rtsp_url ? h('p', { class: 'hint' }, 'Пароль скрыт (***). Оставьте как есть, чтобы не менять.') : null);
  const sync = () => { nvrBox.hidden = stype.value !== 'nvr'; rtspBox.hidden = stype.value !== 'rtsp'; };
  stype.addEventListener('change', sync); sync();
  const form = submitting(h('form', {},
    field('Название', name), key ? field('Идентификатор (латиница, для AI)', key) : null,
    field('Зона / место', input('room', { required: true, maxlength: 80, value: v.room, placeholder: 'КПП' })),
    field('Назначение', kind), field('Источник видео', stype), nvrBox, rtspBox,
    h('button', { class: 'btn primary', type: 'submit' }, cam ? 'Сохранить' : 'Добавить камеру')), async data => {
    const body = { name: data.name, room: data.room, kind: data.kind, source_type: data.source_type, stream: data.stream };
    if (data.source_type === 'nvr') { body.nvr_id = Number(data.nvr_id); body.nvr_channel = Number(data.nvr_channel); }
    if (data.source_type === 'rtsp') body.rtsp_url = data.rtsp_url;
    if (cam) await api(sPath('/cameras/' + cam.id), 'PUT', body);
    else await api(sPath('/cameras'), 'POST', { ...body, camera_key: data.camera_key });
    closeDialog(); toast(cam ? 'Камера сохранена' : 'Камера добавлена — AI подключит её за ~30 с'); refresh();
  });
  openDialog(cam ? 'Камера: ' + cam.name : 'Новая камера', form);
}

/* ------------------------------------------------------------------ NVR registry */
function nvrPanel(ctx) {
  const rows = ctx.nvrs.map(n => h('tr', {},
    h('td', {}, h('strong', {}, n.name), h('div', { class: 'device-meta' }, `${n.host} · ${n.username} · ${n.decoder === 'sdk' ? 'SDK Hikvision' : 'RTSP'}`)),
    h('td', {}, n.cameras),
    h('td', { class: 'actions' },
      h('button', { class: 'mini-btn neutral', type: 'button', onclick: () => channelsDialog(ctx, n) }, 'Каналы'),
      h('button', { class: 'mini-btn neutral', type: 'button', onclick: () => nvrDialog(n) }, 'Изменить'),
      h('button', { class: 'mini-btn', type: 'button', onclick: async () => {
        if (!await confirmDialog(`Удалить регистратор ${n.name}? Камеры останутся, но без источника видео.`)) return;
        try { await api(sPath('/nvrs/' + n.id), 'DELETE'); toast('Регистратор удалён'); refresh(); } catch (e) { toast(e.message, true); }
      } }, 'Удалить'))));
  return panel('Регистраторы (NVR)', table(['Регистратор', 'Камер', ''], rows, 'Нет регистраторов'),
    h('button', { class: 'btn secondary', type: 'button', onclick: () => nvrDialog(null) }, '+ Регистратор'),
    h('p', { class: 'hint' }, 'Hikvision: платформа сама читает список каналов (ISAPI) и строит RTSP-адреса. Пароль хранится только на сервере и в браузер не отдаётся.'));
}

function nvrDialog(n) {
  const form = submitting(h('form', {},
    field('Название', input('name', { required: true, maxlength: 80, value: n ? n.name : 'NVR', placeholder: 'NVR КПП' })),
    field('IP-адрес', input('host', { required: true, value: n ? n.host : '', placeholder: '192.168.1.250' })),
    field('HTTP-порт', input('http_port', { type: 'number', min: 1, max: 65535, value: n ? n.http_port : 80 })),
    field('RTSP-порт', input('rtsp_port', { type: 'number', min: 1, max: 65535, value: n ? n.rtsp_port : 554 })),
    field('Декодер видео', (() => { const s = select('decoder', [['rtsp', 'RTSP (обычный поток)'], ['sdk', 'SDK Hikvision (если включено шифрование потока)']]);
      s.value = n ? n.decoder : 'rtsp'; return s; })()),
    field('Порт SDK (для декодера SDK)', input('sdk_port', { type: 'number', min: 1, max: 65535, value: n ? n.sdk_port : 8000 })),
    field('Логин', input('username', { required: true, maxlength: 64, value: n ? n.username : 'admin' })),
    field(n ? 'Пароль (пусто — не менять)' : 'Пароль', input('password', { type: 'password', autocomplete: 'new-password', required: !n, maxlength: 128 })),
    h('button', { class: 'btn primary', type: 'submit' }, n ? 'Сохранить' : 'Добавить')), async data => {
    const body = { ...data, http_port: Number(data.http_port), rtsp_port: Number(data.rtsp_port), sdk_port: Number(data.sdk_port) };
    if (!body.password) delete body.password;
    if (n) await api(sPath('/nvrs/' + n.id), 'PUT', body); else await api(sPath('/nvrs'), 'POST', body);
    closeDialog(); toast('Регистратор сохранён'); refresh();
  });
  openDialog(n ? 'Регистратор: ' + n.name : 'Новый регистратор', form);
}

async function channelsDialog(ctx, n) {
  const box = h('div', {}, h('p', { class: 'hint' }, `Подключаемся к ${n.host}…`));
  openDialog('Каналы: ' + n.name, box);
  let r;
  try {
    // The recorder is usually in the school's LAN: the school's AI computer reads it and the panel waits for the answer.
    r = await api(sPath(`/nvrs/${n.id}/channels?fresh=1`));
    const until = Date.now() + 45000;
    while (r.state === 'waiting') {
      box.replaceChildren(h('p', { class: 'hint' }, `Компьютер AI в школе подключается к ${n.host}…`));
      if (Date.now() > until) throw new Error('Компьютер AI в школе не ответил за 45 с. Проверьте, что AI-воркер запущен и видит регистратор.');
      await new Promise(res => setTimeout(res, 1500));
      if (!document.body.contains(box)) return;  // dialog closed
      r = await api(sPath(`/nvrs/${n.id}/channels`));
    }
  } catch (e) { box.replaceChildren(h('div', { class: 'alert bad' }, e.message)); return; }
  const free = ctx.cameras.filter(c => !c.source_type);
  const rows = r.channels.map(ch => h('tr', {},
    h('td', {}, 'D' + ch.channel), h('td', {}, h('strong', {}, ch.name || '—'), h('div', { class: 'device-meta' }, ch.ip)),
    h('td', {}, ch.online === true ? tag('онлайн', 'good') : ch.online === false ? tag('офлайн', 'bad') : tag('?', 'dim')),
    h('td', { class: 'actions' }, ch.camera ? tag('уже: ' + ch.camera, 'info') : [
      h('button', { class: 'mini-btn neutral', type: 'button', onclick: () => cameraDialog(ctx, null,
        { name: ch.name, room: ch.name, kind: guessKind(ch.name), camera_key: slug(ch.name), source_type: 'nvr', nvr_id: n.id, nvr_channel: ch.channel }) }, 'Добавить'),
      free.length ? linkSelect(free, n, ch) : null])));
  box.replaceChildren(
    h('p', { class: 'hint' }, [r.device.model, r.device.deviceName, r.device.firmwareVersion, r.via === 'worker' ? 'через компьютер AI в школе' : null].filter(Boolean).join(' · ')),
    r.stream_encrypted && n.decoder !== 'sdk' ? h('div', { class: 'alert bad' }, 'На регистраторе включено шифрование потока (Hik-Connect): по RTSP AI получит искажённое (зелёное) видео. ',
      'Выберите декодер «SDK Hikvision» в настройках регистратора («Изменить») — ключ AI возьмёт с регистратора сам.') : null,
    r.stream_encrypted && n.decoder === 'sdk' ? h('div', { class: 'alert good' }, 'Шифрование потока включено, видео расшифровывает SDK Hikvision.') : null,
    table(['Канал', 'Камера', 'Связь', ''], rows, 'IP-каналов нет'));
}

function linkSelect(free, n, ch) {
  const s = h('select', { class: 'mini-select', title: 'Привязать канал к уже созданной камере' },
    h('option', { value: '' }, 'привязать к…'), free.map(c => h('option', { value: c.id }, c.name)));
  s.addEventListener('change', async () => {
    if (!s.value) return;
    try {
      await api(sPath('/cameras/' + s.value), 'PUT', { source_type: 'nvr', nvr_id: n.id, nvr_channel: ch.channel, stream: 'main' });
      closeDialog(); toast('Канал привязан'); refresh();
    } catch (e) { toast(e.message, true); }
  });
  return s;
}

/* ------------------------------------------------------------------ AI settings & worker help */
function aiSettingsPanel(school) {
  if (!isAdmin() || !school) return null;
  const form = submitting(h('form', {},
    field('Опоздание после начала урока, мин', input('late_grace_min', { type: 'number', min: 0, max: 60, value: school.late_grace_min })),
    field('Авто-отметка при уверенности от', input('face_auto_threshold', { type: 'number', step: 'any', min: 0.3, max: 0.95, value: school.face_auto_threshold })),
    field('На проверку учителю при уверенности от', input('face_review_threshold', { type: 'number', step: 'any', min: 0.2, max: 0.95, value: school.face_review_threshold })),
    h('label', { class: 'checkbox-row' }, h('input', { type: 'checkbox', name: 'auto_absent', checked: !!school.auto_absent }),
      h('span', {}, 'Автоматически ставить «Отсутствует», если камера работала весь урок, а ребёнка не было в кадре')),
    h('label', { class: 'checkbox-row' }, h('input', { type: 'checkbox', name: 'auto_learn', checked: school.auto_learn !== 0 }),
      h('span', {}, 'Самообучение: AI сам добавляет до 3 удачных кадров человека с камеры, когда уверенно его узнал')),
    field('Время ежедневной сводки для директора (Telegram)', input('summary_time', { type: 'time', value: school.summary_time || '15:00' })),
    h('label', { class: 'checkbox-row' }, h('input', { type: 'checkbox', name: 'ai_summaries', checked: school.ai_summaries !== 0 }),
      h('span', {}, 'Сводку пишет AI (DeepSeek). В сервис уходят только обезличенные цифры, без имён и фото')),
    h('button', { class: 'btn primary', type: 'submit' }, 'Сохранить')), async data => {
    await api(`/api/s/${state.sid}`, 'PUT', { late_grace_min: Number(data.late_grace_min), face_auto_threshold: Number(data.face_auto_threshold),
      face_review_threshold: Number(data.face_review_threshold), auto_absent: data.auto_absent, auto_learn: data.auto_learn,
      summary_time: data.summary_time, ai_summaries: data.ai_summaries });
    toast('Настройки сохранены');
  });
  return panel('Параметры AI и опозданий', form,
    h('div', { class: 'note' }, 'Рекомендуемо: авто 0.45, проверка 0.363. Выше порог — меньше ошибок, но больше ручной проверки.'));
}

function workerHelp() {
  return panel('AI-воркер', h('ol', { class: 'steps' },
    h('li', {}, 'Один раз: ', h('code', {}, `py -3 manage.py worker-config --school-id ${state.sid}`), ' — токен и файл настроек воркера.'),
    h('li', {}, 'Запуск: ', h('code', {}, `py -3 face_worker.py --config data\\cameras-school-${state.sid}.json`),
      ' — камеры берутся из этой страницы; добавленные и изменённые подхватываются сами.'),
    h('li', {}, 'Автозапуск: ', h('code', {}, 'powershell -ExecutionPolicy Bypass -File scripts\\install_autostart.ps1'))),
    h('div', { class: 'note' }, 'Статус «работает» — кадры идут и видео не искажено; «ждёт расписания» — камера выключена до уроков или рабочего дня; сигнал приходит раз в минуту.'));
}
