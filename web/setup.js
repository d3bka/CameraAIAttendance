'use strict';
/* Камеры и настройка. Всё, что нужно для запуска, собрано в карточках с понятным состоянием. */

/* ------------------------------------------------------------------ камеры */
const KIND = { entry: 'Вход', exit: 'Выход', observe: 'Только просмотр' };
function camState(c) {
  const s = c.stats || {};
  if (!c.enabled) return ['Выключена', '', 'Приход по ней не отмечается'];
  if (!c.last_seen_at) return ['Ещё не подключалась', 'warn', c.source_type ? 'Ждём компьютер с AI' : 'Не указано, откуда брать видео'];
  if (!c.seen_recently) return ['Нет связи', 'bad', `Последний раз ${when(c.last_seen_at)}`];
  if (s.idle) return ['Готова', 'ok', 'Включится к началу рабочего дня'];
  if (!c.online) return ['Нет видео', 'bad', c.last_error || 'Кадры не приходят'];
  return ['Работает', 'ok', s.max_face && s.max_face < 60 ? 'Лица мелкие, поставьте камеру ближе' : ''];
}
function liveView(cams, big) {
  /* Компьютер с AI присылает 1-2 кадра в секунду, только пока страница открыта. Сервер их не записывает. */
  const timers = [], beat = () => { if (!document.hidden) api(path('/live'), 'POST', { camera_ids: cams.map(c => c.id), size: big ? 'large' : 'small' }).catch(() => {}); };
  const frames = cams.map(c => {
    const note = h('span', {}, 'Ждём кадр…'), img = h('img', { alt: '', hidden: true }), box = h('div', { class: 'fr' + (big ? ' big' : '') }, note, img);
    let busy = false, miss = 0, n = 0;
    timers.push(setInterval(() => {
      if (busy || document.hidden || (miss > 3 && ++n % 5)) return;
      busy = true; const next = new Image();
      next.onload = () => { img.src = next.src; img.hidden = false; miss = 0; busy = false; };
      next.onerror = () => { busy = false; if (++miss > 5) { img.hidden = true; note.textContent = T('Кадров нет. Компьютер с AI включён?'); } };
      next.src = path(`/cameras/${c.id}/live.jpg?t=${Date.now()}`);
    }, big ? 500 : 1200));
    return box;
  });
  if (cams.length) { beat(); timers.push(setInterval(beat, 10000)); }
  return [frames, () => timers.forEach(clearInterval)];
}
pages.cameras = async () => {
  const { cameras } = await api(path('/cameras'));
  if (!cameras.length) return h('div', { class: 'none' }, h('b', {}, 'Камер пока нет'), 'Нужны хотя бы две: одна видит лица входящих, другая выходящих.', h('br'), btn('Добавить камеры', () => go('setup/cameras'), 'p'));
  const on = cameras.filter(c => c.enabled).slice(0, 16), [frames, stop] = liveView(on);
  const tiles = cameras.map(c => { const [t, cls, note] = camState(c), i = on.indexOf(c); return h('button', { type: 'button', onclick: () => cameraDialog(c) }, i < 0 ? h('div', { class: 'fr' }, 'Просмотр выключен') : frames[i], h('div', { class: 'tx' }, h('b', { 'data-raw': true }, c.name), h('small', {}, KIND[c.kind]), h('span', { class: 'st ' + cls }, t), note ? h('small', {}, note) : null)); });
  leave = stop;
  return h('div', {}, h('div', { class: 'top' }, h('div', {}, h('h1', {}, 'Камеры'), h('p', {}, 'Видео идёт, пока открыта эта страница, и нигде не записывается.')), btn('Добавить камеры', () => go('setup/cameras'), 'p')), h('div', { class: 'cg' }, tiles));
};
function cameraDialog(c) {
  const [t, cls, note] = camState(c), [[frame], stop] = c.enabled ? liveView([c], true) : [[null], () => {}], check = h('div', {});
  let kind = c.kind;
  dialog(c.name, h('div', {}, frame, h('p', { class: 'st ' + cls }, note ? `${T(t)}. ${T(note)}` : t),
    h('div', { css: { margin: '14px 0' } }, form('fs', async d => { await api(path('/cameras/' + c.id), 'PUT', { name: d.name, room: d.name, kind }); closeDialog(); toast('Сохранено'); await again(); },
      field('Название', h('input', { name: 'name', required: true, maxlength: 80, value: c.name })), h('div', {}, h('span', { class: 'lb' }, 'Что видит камера'), seg(Object.entries(KIND), kind, v => { kind = v; }, 'Что видит камера')),
      submit('Сохранить', btn('Проверить лица', run(() => checkCamera(c, check))), btn(c.enabled ? 'Выключить' : 'Включить', run(async () => { await api(path('/cameras/' + c.id), 'PUT', { enabled: !c.enabled }); closeDialog(); await again(); })), h('span', { class: 'sp' }), btn('Удалить', async () => {
        if (await ask('Удалить камеру?', `${c.name}. Вместе с ней удалятся все её проходы. Если она просто не нужна, выключите её.`, 'Удалить', true)) { try { await api(path('/cameras/' + c.id), 'DELETE'); await again(); } catch (e) { toast(e.message, true); } }
      }, 'd')))), check), true, stop);
}
async function checkCamera(c, box) {
  box.replaceChildren(h('div', { class: 'nt' }, 'Встаньте перед камерой. Ждём кадр, это до 30 секунд…'));
  await api(path(`/cameras/${c.id}/check`), 'POST', {});
  for (let i = 0; i < 25; i++) {
    await new Promise(r => setTimeout(r, 2000));
    if (!document.body.contains(box)) return;
    const s = await api(path(`/cameras/${c.id}/snapshot`));
    if (s.state === 'none') break;
    if (s.state !== 'ready') continue;
    const [text, cls] = s.error ? [s.error, 'bad'] : !s.faces ? ['Видео есть, но лиц в кадре нет. Встаньте перед камерой и проверьте ещё раз.', 'warn'] : s.max_face < 60 ? [`Лицо видно, но мелко: ${s.max_face} точек, нужно от 60. Поставьте камеру ближе или ниже.`, 'warn'] : ['Лицо видно хорошо. Камера подходит.', 'ok'];
    box.replaceChildren(h('div', { class: 'nt ' + cls }, text), s.has_image ? h('img', { src: path(`/cameras/${c.id}/snapshot.jpg?t=${Date.now()}`), alt: 'Кадр с камеры', css: { width: '100%', borderRadius: '14px', marginTop: '12px' } }) : '');
    return;
  }
  box.replaceChildren(h('div', { class: 'nt bad' }, 'Компьютер с AI не ответил. Проверьте, что он включён.'));
}

/* ------------------------------------------------------------------ карточки настройки */
const online = s => s.worker !== 'offline' || s.cameras_online > 0;
const STEPS = [
  { id: 'hours', icon: 'today', h: 'Рабочий день', done: s => s.hours_set, st: s => (s.hours_set ? `${s.school.staff_start}–${s.school.staff_end}` : 'Проверьте часы'), p: 'Когда начинается работа и что считать опозданием', body: hoursCard },
  { id: 'staff', icon: 'staff', h: 'Сотрудники', done: s => s.staff > 0 && s.staff_with_photo === s.staff, st: s => (!s.staff ? 'Список пуст' : s.staff_with_photo < s.staff ? `Без фото: ${s.staff - s.staff_with_photo}` : `${s.staff} ${pl(s.staff, 'человек', 'человека', 'человек')}`), p: 'Список и фото, по которым камера узнаёт людей', body: staffCard },
  { id: 'pc', icon: 'pc', h: 'Компьютер с AI', done: s => online(s) || !!s.worker_seen_at, st: s => (online(s) ? 'На связи' : s.worker_seen_at ? `Был на связи ${when(s.worker_seen_at)}` : 'Не подключён'), warn: s => !online(s), p: 'Стоит у вас, смотрит камеры и узнаёт лица', body: pcCard },
  { id: 'cameras', icon: 'cameras', h: 'Камеры на входе', done: s => s.gate.entry > 0 && s.gate.exit > 0, st: s => (!s.gate.entry ? 'Нет камеры на вход' : !s.gate.exit ? 'Нет камеры на выход' : `Вход: ${s.gate.entry}, выход: ${s.gate.exit}`), p: 'Одна видит входящих, другая выходящих', body: camerasCard },
  { id: 'telegram', icon: 'send', h: 'Telegram', done: s => s.telegram_chats > 0, st: s => (s.telegram_chats ? `Подключено чатов: ${s.telegram_chats}` : 'Не подключён'), p: 'Кто опоздал и кто не пришёл, одним сообщением утром', body: tgCard },
];
const EXTRA = [
  { id: 'photos', icon: 'review', h: 'Фото проходов', st: s => ({ 7: 'Хранить 7 дней', 30: 'Хранить 30 дней', 90: 'Хранить 90 дней', 365: 'Хранить год' }[s.school.snap_days] || `Хранить ${s.school.snap_days} дн.`), p: 'Сколько дней хранить фото с камеры', body: photosCard },
  { id: 'aim', icon: 'aim', h: 'Точность', st: s => LEVELS.find(x => x[0] === level(s.school))?.[1] || 'Своя', p: 'Насколько уверенной должна быть камера', body: aimCard },
  { id: 'access', icon: 'key', h: 'Доступ', st: s => `${s.admins} ${pl(s.admins, 'администратор', 'администратора', 'администраторов')}`, p: 'Кто заходит в кабинет, пароль, журнал действий', body: accessCard },
];
const setupLeft = () => STEPS.filter(x => !x.done(S.setup)).length;
pages.setup = async open => {
  await loadSetup(); nav();
  const s = S.setup, left = setupLeft(), fill = h('i'), root = h('div', { class: 'nr' });
  const card = x => {
    const ok = x.done?.(s), cls = !x.done ? '' : ok ? (x.warn?.(s) ? 'bad' : 'ok') : 'warn', body = h('div', { class: 'bd', hidden: true, id: 'b-' + x.id });
    const head = h('button', { type: 'button', 'aria-expanded': 'false', 'aria-controls': 'b-' + x.id }, h('span', { class: 'ico' }, icon(x.icon)), h('span', {}, h('h2', {}, x.h), h('small', {}, x.p)), h('span', { class: 'stt ' + cls }, x.st(s)), icon('down', 'ch'));
    const el = h('div', { class: 'cn', id: 'c-' + x.id }, head, body);
    const toggle = async on => {
      el.classList.toggle('op', on); head.setAttribute('aria-expanded', on); body.hidden = !on;
      if (on) { body.replaceChildren(h('p', {}, 'Загружаем…')); try { body.replaceChildren(await x.body(s, body)); } catch (e) { body.replaceChildren(h('p', { class: 'er' }, e.message)); } }
    };
    head.addEventListener('click', () => { const on = body.hidden; root.querySelectorAll('.cn.op>button').forEach(b => b !== head && b.click()); history.replaceState(null, '', on ? '#setup/' + x.id : '#setup'); toggle(on); });
    if (open === x.id) setTimeout(() => { toggle(true); el.scrollIntoView({ block: 'nearest' }); });
    return el;
  };
  root.append(h('div', { class: 'top' }, h('div', {}, h('h1', {}, left ? 'Настройка' : 'Всё настроено'), h('p', {}, left ? `Готово ${STEPS.length - left} из ${STEPS.length}. Когда закончите, приход и уход будут отмечаться сами.` : 'Приход и уход отмечаются сами. Здесь можно всё поменять.'))),
    h('div', { class: 'pg', role: 'progressbar', 'aria-valuemin': 0, 'aria-valuemax': STEPS.length, 'aria-valuenow': STEPS.length - left, 'aria-label': 'Готовность' }, fill), ...STEPS.map(card), h('h2', { class: 'sec' }, 'По желанию'), ...EXTRA.map(card));
  requestAnimationFrame(() => requestAnimationFrame(() => { fill.style.width = (STEPS.length - left) / STEPS.length * 100 + '%'; }));
  return root;
};
const saveSchool = (data, text = 'Сохранено') => api(`/api/s/${S.sid}`, 'PUT', data).then(() => { toast(text); return route(true); });

function hoursCard(s) {
  const c = s.school, days = new Set(c.staff_workdays.split(',').map(Number)), wd = h('div', { class: 'sg wd', role: 'group', 'aria-label': 'Рабочие дни' });
  for (let i = 1; i <= 7; i++) wd.append(h('button', { type: 'button', 'aria-pressed': String(days.has(i)), 'aria-label': DAYNAMES[i], onclick: e => { days.has(i) ? days.delete(i) : days.add(i); e.currentTarget.setAttribute('aria-pressed', days.has(i)); } }, WD[i]));
  return form('fs', async d => { if (!days.size) throw Error('Выберите хотя бы один рабочий день'); history.replaceState(null, '', '#setup'); await saveSchool({ staff_start: d.a, staff_end: d.b, staff_grace_min: +d.g, break_min: +d.m, staff_workdays: [...days] }); },
    h('div', { class: 'w2' }, h('span', { class: 'lb' }, 'Рабочие дни'), wd), field('Начало', h('input', { type: 'time', name: 'a', value: c.staff_start, required: true })), field('Конец', h('input', { type: 'time', name: 'b', value: c.staff_end, required: true })),
    field('Опоздание, мин', h('input', { type: 'number', name: 'g', min: 0, max: 120, value: c.staff_grace_min, required: true }), 'Пришёл в пределах этих минут, значит вовремя'), field('Короткий выход, мин', h('input', { type: 'number', name: 'm', min: 0, max: 60, value: c.break_min, required: true }), 'Вернулся быстрее, красным не покажем'), submit('Сохранить'));
}
function staffCard(s) {
  return h('div', {}, h('p', {}, s.staff ? `В списке ${s.staff}, с фото ${s.staff_with_photo}. Без фото камера человека не узнает.` : 'Загрузите готовый список из Excel или Word: ФИО, должность, телефон. Фото из файла тоже возьмём.'),
    h('div', { class: 'sv' }, btn('Загрузить списком', importDialog, 'p'), btn('Добавить одного', () => personDialog(null)), s.staff ? btn('Открыть список', () => go('staff')) : null));
}
function pcCard(s) {
  const cmd = 'powershell -ExecutionPolicy Bypass -File scripts\\setup_worker.ps1', local = ['127.0.0.1', 'localhost'].includes(location.hostname);
  return h('div', {}, online(s) ? h('div', { class: 'nt ok' }, 'Компьютер на связи. Ничего делать не нужно.') : h('p', {}, 'Подойдёт обычный компьютер с Windows 10 или 11 в той же сети, что и камеры. Он должен быть включён в рабочее время.'),
    h('ol', { class: 'stp', css: { marginTop: '18px' } },
      h('li', {}, h('b', {}, 'Поставьте Python'), h('p', {}, h('a', { href: 'https://www.python.org/downloads/', target: '_blank', rel: 'noopener noreferrer' }, 'python.org'), ', версия 3.10 или новее. При установке ничего менять не нужно.')),
      h('li', {}, h('b', {}, 'Скачайте программу и распакуйте'), h('p', {}, h('a', { href: 'https://github.com/d3bka/CameraAIAttendance/archive/refs/heads/main.zip' }, 'Скачать архив'))),
      h('li', {}, h('b', {}, 'Положите рядом ключ этого кабинета'), h('p', {}, 'Файл в папку программы, рядом с face_worker.py. Никому его не пересылайте: по нему компьютер входит в ваш кабинет.'),
        btn('Скачать ключ', run(async () => { const r = await api(path('/worker-config'), 'POST', {}); save(r.filename, JSON.stringify({ api: location.origin, token: r.token }, null, 2)); }, 'Файл скачан'), 'p')),
      h('li', {}, h('b', {}, 'Запустите установку'), h('p', {}, 'Откройте папку программы, в строке адреса наберите powershell, нажмите Enter и вставьте команду. Дальше программа включается сама вместе с компьютером.'), h('div', { class: 'code', 'data-raw': true }, cmd), btn('Скопировать команду', () => copy(cmd)))),
    local ? h('div', { class: 'nt warn' }, 'Вы открыли кабинет по локальному адресу. Ключ будет работать только на этом же компьютере.') : null, keysList());
}
function keysList() {
  const box = h('div', {}), load = async () => {
    const { tokens } = await api(path('/tokens')), on = tokens.filter(t => !t.revoked);
    box.replaceChildren(...(on.length ? [h('h3', {}, 'Выданные ключи'), h('ul', { class: 'rows' }, on.map(t => h('li', {}, h('div', {}, h('b', {}, t.name), h('small', {}, t.last_used_at ? `Был на связи ${when(t.last_used_at)}` : 'Ещё не использовался')), btn('Отключить', async () => { if (await ask('Отключить ключ?', 'Компьютер с этим ключом перестанет отмечать приход. Для него нужно будет скачать новый ключ.', 'Отключить', true)) { try { await api(path('/tokens/' + t.id), 'DELETE'); await load(); } catch (e) { toast(e.message, true); } } }, 'd'))))] : []));
  };
  load().catch(() => {});
  return box;
}

/* Подключение камер: регистратор показывает список, человек отмечает вход и выход. */
async function camerasCard(s, body) {
  const [{ nvrs }, { cameras }] = await Promise.all([api(path('/nvrs')), api(path('/cameras'))]), box = h('div', {});
  let way = 'nvr';
  const redraw = async () => { body.replaceChildren(await camerasCard(S.setup, body)); };
  const draw = () => box.replaceChildren(way === 'nvr' ? nvrPart(nvrs, cameras, redraw) : rtspPart());
  draw();
  return h('div', {}, online(s) ? null : h('div', { class: 'nt warn', css: { margin: '0 0 16px' } }, 'Сначала подключите компьютер с AI. Кабинет видит ваши камеры через него.'),
    h('p', {}, 'Камера на вход смотрит в лицо тем, кто входит. Камера на выход тем, кто выходит. По этой паре считается время вне здания.'),
    cameras.length ? h('ul', { class: 'rows', css: { marginBottom: '18px' } }, cameras.map(c => { const [t, cls] = camState(c); return h('li', {}, h('div', {}, h('b', { 'data-raw': true }, c.name), h('small', {}, KIND[c.kind])), h('span', { class: 'st ' + cls }, t), btn('Открыть', () => cameraDialog(c))); })) : null,
    h('h3', {}, cameras.length ? 'Добавить ещё' : 'Как подключены камеры?'), h('div', { css: { margin: '10px 0 16px' } }, seg([['nvr', 'Через регистратор'], ['rtsp', 'Камера отдельно']], way, v => { way = v; draw(); }, 'Как подключены камеры')), box);
}
function nvrForm(n, done) {
  let decoder = n?.decoder || 'rtsp';
  return form('fs', async d => {
    const data = { name: d.name || `Регистратор ${d.host}`, host: d.host, username: d.username, decoder }; if (d.password) data.password = d.password;
    if (d.http_port) data.http_port = +d.http_port; if (d.rtsp_port) data.rtsp_port = +d.rtsp_port;
    const r = n ? (await api(path('/nvrs/' + n.id), 'PUT', data), n) : await api(path('/nvrs'), 'POST', data);
    await done(r.id);
  }, field('Адрес регистратора', h('input', { name: 'host', required: true, value: n?.host || '', placeholder: '192.168.1.250' }), 'IP в вашей сети'), field('Название', h('input', { name: 'name', maxlength: 80, value: n?.name || '', placeholder: 'Регистратор на входе' })),
  field('Логин', h('input', { name: 'username', required: true, value: n?.username || 'admin', autocomplete: 'off' })), field('Пароль', h('input', { name: 'password', type: 'password', required: !n, autocomplete: 'new-password' }), n ? 'Пусто: оставить прежний' : 'Хранится на сервере, в кабинете не показывается'),
  h('details', { class: 'w2' }, h('summary', {}, 'Порты и шифрование'), h('div', { class: 'fs', css: { marginTop: '12px' } }, field('HTTP-порт', h('input', { name: 'http_port', type: 'number', min: 1, max: 65535, value: n?.http_port || 80 })), field('RTSP-порт', h('input', { name: 'rtsp_port', type: 'number', min: 1, max: 65535, value: n?.rtsp_port || 554 })),
    h('div', { class: 'w2' }, h('span', { class: 'lb' }, 'Видео'), seg([['rtsp', 'Обычное'], ['sdk', 'Зашифровано Hik-Connect']], decoder, v => { decoder = v; }, 'Видео'), h('small', {}, 'Второй вариант нужен, если картинка зелёная.')))), submit(n ? 'Сохранить' : 'Показать камеры'));
}
function nvrPart(nvrs, cameras, redraw) {
  const box = h('div', {}), chans = h('div', {});
  const show = async (id, name) => {
    chans.replaceChildren(h('div', { class: 'nt' }, 'Читаем список камер. Это до 45 секунд…'));
    try {
      let r = await api(path(`/nvrs/${id}/channels?fresh=1`)); const until = Date.now() + 45000;
      while (r.state === 'waiting') { if (Date.now() > until) throw Error('Компьютер с AI не ответил. Проверьте, что он включён и видит регистратор.'); await new Promise(x => setTimeout(x, 1500)); if (!document.body.contains(chans)) return; r = await api(path(`/nvrs/${id}/channels`)); }
      const picks = new Map(), free = r.channels.filter(c => !c.camera);
      chans.replaceChildren(h('h3', {}, 'Отметьте камеры на входе'), h('p', {}, 'Остальные трогать не нужно.'), r.stream_encrypted && nvrs.find(n => n.id === id)?.decoder !== 'sdk' ? h('div', { class: 'nt warn' }, 'На регистраторе включено шифрование Hik-Connect. Выключите его или выберите «Зашифровано» в настройках регистратора, иначе картинка будет зелёной.') : '',
        h('ul', { class: 'rows', css: { maxHeight: '420px', overflowY: 'auto' } }, r.channels.map(c => {
          const kind = /vixod|vyhod|chiqish|exit|выход/i.test(c.name) ? 'exit' : /vxod|kirish|kpp|entry|вход|кпп/i.test(c.name) ? 'entry' : ''; if (!c.camera && kind) picks.set(c.channel, kind);
          const sel = h('select', { value: kind, 'aria-label': c.name || `D${c.channel}` }, h('option', { value: '' }, 'Не нужна'), Object.entries(KIND).map(([k, t]) => h('option', { value: k }, t)));
          sel.addEventListener('change', () => { sel.value ? picks.set(c.channel, sel.value) : picks.delete(c.channel); });
          return h('li', {}, h('div', {}, h('b', { 'data-raw': true }, c.name || `D${c.channel}`), h('small', { 'data-raw': true }, `D${c.channel}${c.ip ? ', ' + c.ip : ''}`)), c.online === false ? h('span', { class: 'st bad' }, 'Нет связи') : null, c.camera ? h('span', { class: 'tg in' }, 'Уже добавлена') : sel);
        })), free.length ? h('div', { class: 'sv', css: { marginTop: '14px' } }, btn('Добавить отмеченные', run(async () => {
          if (!picks.size) throw Error('Отметьте хотя бы одну камеру');
          for (const [channel, kind] of picks) { const c = r.channels.find(x => x.channel === channel), title = (c.name || `D${channel}`).slice(0, 80); await api(path('/cameras'), 'POST', { camera_key: `c${S.sid}_n${id}_d${channel}_${Date.now().toString(36)}`, name: title, room: title, kind, source_type: 'nvr', nvr_id: id, nvr_channel: channel }); }
          toast(`Добавлено камер: ${picks.size}`); await again();
        }), 'p')) : '');
    } catch (e) { chans.replaceChildren(h('div', { class: 'nt bad' }, e.message)); }
  };
  if (!nvrs.length) box.append(nvrForm(null, async id => { await show(id); }));
  else box.append(h('ul', { class: 'rows' }, nvrs.map(n => h('li', {}, h('div', {}, h('b', { 'data-raw': true }, n.name), h('small', { 'data-raw': true }, n.host)), btn('Показать камеры', () => show(n.id), 'p'), btn('Изменить', () => dialog('Регистратор', h('div', {}, nvrForm(n, async () => { closeDialog(); toast('Сохранено'); await redraw(); }), h('div', { class: 'sv', css: { marginTop: '14px' } }, btn('Удалить регистратор', async () => { if (await ask('Удалить регистратор?', 'Камеры останутся в списке, но без видео.', 'Удалить', true)) { try { await api(path('/nvrs/' + n.id), 'DELETE'); await redraw(); } catch (e) { toast(e.message, true); } } }, 'd')))))))),
    h('div', { class: 'sv', css: { marginTop: '12px' } }, btn('Ещё один регистратор', () => dialog('Новый регистратор', nvrForm(null, async id => { closeDialog(); await redraw(); })))));
  box.append(chans); return box;
}
function rtspPart() {
  let kind = 'entry';
  return form('fs', async d => { await api(path('/cameras'), 'POST', { camera_key: `c${S.sid}_${Date.now().toString(36)}`, name: d.name, room: d.name, kind, source_type: 'rtsp', rtsp_url: d.url }); toast('Камера добавлена'); await again(); },
    field('Название', h('input', { name: 'name', required: true, maxlength: 80, placeholder: 'Вход, 1 этаж' })), h('div', {}, h('span', { class: 'lb' }, 'Что видит камера'), seg(Object.entries(KIND), kind, v => { kind = v; }, 'Что видит камера')),
    field('RTSP-адрес', h('input', { name: 'url', required: true, pattern: 'rtsps?://.+', placeholder: 'rtsp://admin:пароль@192.168.1.64:554/Streaming/Channels/101' }), 'У Hikvision замените в примере пароль и IP', true), submit('Добавить камеру'));
}
function tgCard(s) {
  if (!S.bot) return h('p', {}, 'Бот пока выключен на нашей стороне. Напишите нам, мы его включим.');
  const link = (url, title, text) => run(async () => { const r = await api(url, 'POST', {}); dialog(title, inviteBox(r.url, text)); });
  return h('div', {}, h('p', {}, 'В начале рабочего дня придёт одно сообщение: кто опоздал и кого ещё нет. И отдельно, если камера на входе перестала работать.'),
    h('div', { class: 'sv' }, btn('Подключить мой Telegram', link('/api/telegram/staff-link', 'Ваш Telegram', 'Откройте ссылку на телефоне и нажмите «Старт».'), 'p'), btn('Подключить группу', link(path('/telegram/group-link'), 'Группа администрации', 'Откройте ссылку и выберите группу. Бот будет писать туда.'))),
    h('h3', {}, 'Сообщения'), h('label', { class: 'ck', css: { marginTop: '10px' } }, h('input', { type: 'checkbox', checked: !!s.school.staff_digest, onchange: e => saveSchool({ staff_digest: e.target.checked }).catch(x => toast(x.message, true)) }), h('span', {}, h('b', {}, 'Утреннее сообщение'), h('small', {}, 'Опоздавшим бот тоже напишет лично, если они подключены'))),
    h('h3', {}, 'Сотрудники'), h('p', {}, `Подключились: ${s.telegram_people} из ${s.staff}. Сотрудник открывает бота, нажимает «Старт» и отправляет свой номер. Номер должен быть в его карточке.`), h('div', { class: 'code', 'data-raw': true }, `https://t.me/${S.bot}`));
}
function photosCard(s) {
  return h('div', {}, h('p', {}, 'При каждом проходе сохраняется фото человека, а не весь кадр. Через выбранный срок фото удаляется, время прохода остаётся.'), seg([[7, '7 дней'], [30, '30 дней'], [90, '90 дней'], [365, 'Год']], s.school.snap_days, async v => {
    if (v < S.setup.school.snap_days && !await ask('Хранить меньше?', 'Фото старше этого срока удалятся в течение 6 часов. Вернуть их нельзя.', 'Хранить меньше', true)) return route(true);
    return saveSchool({ snap_days: v }).catch(e => toast(e.message, true));
  }, 'Сколько хранить фото'));
}
const LEVELS = [['strict', 'Строже', .55, .42, 'Меньше ошибок, но чаще просит проверить'], ['normal', 'Обычно', .45, .363, 'Подходит почти всем'], ['soft', 'Мягче', .40, .34, 'Если камера часто не узнаёт своих']];
const level = c => LEVELS.find(x => Math.abs(x[2] - c.face_auto_threshold) < .001 && Math.abs(x[3] - c.face_review_threshold) < .001)?.[0];
function aimCard(s) {
  return h('div', {}, h('p', {}, 'Если камера сомневается, она не отмечает человека сама, а спрашивает вас в разделе «Проверка».'), LEVELS.map(([k, t, a, b, hint]) => h('label', { class: 'ck' }, h('input', { type: 'radio', name: 'lv', checked: level(s.school) === k, onchange: () => saveSchool({ face_auto_threshold: a, face_review_threshold: b }).catch(e => toast(e.message, true)) }), h('span', {}, h('b', {}, t), h('small', {}, hint)))),
    h('label', { class: 'ck', css: { marginTop: '22px' } }, h('input', { type: 'checkbox', checked: !!s.school.auto_learn, onchange: e => saveSchool({ auto_learn: e.target.checked }).catch(x => toast(x.message, true)) }), h('span', {}, h('b', {}, 'Учиться на удачных кадрах'), h('small', {}, 'Добавляет в карточку до 3 фото с камеры, когда уверена, кто это'))));
}
async function accessCard() {
  if (isOwner()) return h('p', {}, 'В режиме поддержки доступ клиента не меняют.');
  const { users } = await api('/api/users'), { audit } = await api('/api/audit');
  return h('div', {}, h('ul', { class: 'rows' }, users.map(u => h('li', {}, h('div', {}, h('b', { 'data-raw': true }, u.full_name), h('small', {}, `${u.username}, ${T(u.last_login_at ? `заходил ${when(u.last_login_at)}` : 'ещё не заходил')}`)), u.id === S.me.id ? h('span', { class: 'tg in' }, 'Это вы') : [btn('Новый пароль', run(async () => { const r = await api(`/api/users/${u.id}/reset-link`, 'POST', {}); dialog('Ссылка для нового пароля', inviteBox(inviteUrl(r.token), 'Отправьте её лично. Работает один раз, 72 часа.')); })), btn('Удалить', async () => { if (await ask('Закрыть доступ?', `${u.full_name} больше не сможет войти в кабинет.`, 'Закрыть доступ', true)) { try { await api('/api/users/' + u.id, 'DELETE'); await again(); } catch (e) { toast(e.message, true); } } }, 'd')]))),
    h('h3', {}, 'Дать доступ ещё одному'), form('fs', async d => { const r = await api('/api/invites', 'POST', { role: 'school_admin', school_id: S.sid, full_name: d.name }); dialog('Приглашение', inviteBox(inviteUrl(r.token), 'Отправьте ссылку. Человек сам придумает логин и пароль. Работает один раз, 72 часа.')); }, field('Имя', h('input', { name: 'name', required: true, maxlength: 120, placeholder: 'Зарина, отдел кадров' })), submit('Создать ссылку')),
    h('h3', {}, 'Мой пароль'), passwordForm(), h('details', { css: { marginTop: '24px' } }, h('summary', {}, 'Журнал действий'), h('ul', { class: 'rows', css: { maxHeight: '360px', overflowY: 'auto' } }, audit.slice(0, 100).map(auditRow))));
}
const auditRow = a => h('li', {}, h('div', {}, h('b', { 'data-raw': true }, a.action), h('small', { 'data-raw': true }, [a.school_name && owning() ? a.school_name : '', a.detail].filter(Boolean).join(', '))), h('small', { 'data-raw': true }, `${a.username || '—'}, ${when(a.at)}`));
const passwordForm = () => form('fs', async d => { await api('/api/me/password', 'POST', { old_password: d.a, new_password: d.b }); S.me = null; showGate(); toast('Пароль изменён, войдите с новым'); }, field('Текущий', h('input', { type: 'password', name: 'a', required: true, autocomplete: 'current-password' })), field('Новый', h('input', { type: 'password', name: 'b', required: true, minlength: 10, autocomplete: 'new-password' }), 'Не короче 10 знаков'), submit('Сменить пароль'));
window.setupItems = () => STEPS.map(x => ({ id: x.id, h: x.h, ok: x.done(S.setup) }));
