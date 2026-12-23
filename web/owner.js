'use strict';
/* Кабинет владельца платформы: клиенты, заявки, оплаты, сервер. Людей и фото клиентов здесь нет. */

const PLAN = { trial: 'Пробный', start: 'Старт', standard: 'Стандарт', business: 'Бизнес', custom: 'Индивидуальный' };
const SUB = { trial: ['Пробный период', 'acc'], active: ['Оплачен', 'ok'], grace: ['Просрочен', 'bad'], blocked: ['Только чтение', 'bad'], suspended: ['Приостановлен', 'bad'], unlimited: ['Без срока', ''] };
const money = v => new Intl.NumberFormat('ru-RU').format(v || 0) + ' сум';
const left = s => (s.days_left === null ? '' : s.days_left >= 0 ? `ещё ${s.days_left} ${pl(s.days_left, 'день', 'дня', 'дней')}` : `просрочен на ${-s.days_left} ${pl(-s.days_left, 'день', 'дня', 'дней')}`);
const facts = o => h('dl', { class: 'sm' }, o.filter(Boolean).map(([t, d, raw]) => h('div', {}, h('dt', {}, t), h('dd', { 'data-raw': raw }, d))));
const pick = (name, options, value) => h('select', { name, value }, options.map(([v, t]) => h('option', { value: v }, t)));

pages.clients = async open => {
  const d = await api('/api/clients'), t = d.totals, list = h('div', {}), q = h('input', { type: 'search', placeholder: 'Найти клиента', 'aria-label': 'Найти клиента' });
  S.newApps = t.new_applications; nav();
  let only = null; const late = c => ['grace', 'blocked', 'suspended'].includes(c.subscription.state), soon = c => c.subscription.expiring && !late(c);
  const chip = (f, text) => h('button', { type: 'button', class: 'chip', 'aria-pressed': 'false', onclick: e => { const on = only !== f; only = on ? f : null; for (const b of e.currentTarget.parentNode.querySelectorAll('.chip')) b.setAttribute('aria-pressed', 'false'); e.currentTarget.setAttribute('aria-pressed', on); draw(); } }, text);
  const card = c => {
    const s = c.subscription, [name, cls] = SUB[s.state] || [s.state, ''], quiet = c.cameras > 0 && c.cameras_online < c.cameras, body = h('div', { class: 'bd', hidden: true, css: { paddingLeft: '18px' } });
    const head = h('button', { type: 'button', 'aria-expanded': 'false' }, h('span', { class: 'ico' }, icon('clients')), h('span', {}, h('h2', { 'data-raw': true }, c.name), h('small', {}, `${c.staff} ${pl(c.staff, 'сотрудник', 'сотрудника', 'сотрудников')}, камеры на связи: ${c.cameras_online} из ${c.cameras}`)), h('span', { class: 'stt ' + (cls === 'acc' ? '' : cls) }, `${T(name)}${s.days_left === null ? '' : ', ' + T(left(s))}`), icon('down', 'ch'));
    const el = h('div', { class: 'cn' }, head, body), toggle = on => { el.classList.toggle('op', on); head.setAttribute('aria-expanded', on); body.hidden = !on; if (on && !body.firstChild) body.append(clientBody(c, quiet)); };
    head.addEventListener('click', () => toggle(body.hidden)); if (+open === c.id) toggle(true);
    return el;
  };
  const draw = () => { const x = q.value.trim().toLowerCase(), rows = d.clients.filter(c => (!only || only(c)) && (!x || (c.name + c.contact_name + c.contact_phone).toLowerCase().includes(x))); list.replaceChildren(...rows.map(card), rows.length ? '' : h('div', { class: 'none' }, d.clients.length ? 'Никого не нашли' : 'Клиентов пока нет. Добавьте первого.')); };
  q.addEventListener('input', draw); draw();
  return h('div', { class: 'nr' }, h('div', { class: 'top' }, h('div', {}, h('h1', {}, 'Клиенты'), h('p', {}, 'Подписка, оплата и связь с камерами.')), btn('Новый клиент', newClient, 'p')),
    h('div', { class: 'num' }, h('div', {}, h('b', {}, t.clients), 'всего'), h('div', {}, h('b', {}, t.by_state.active || 0), 'платят'), h('div', {}, h('b', {}, money(t.revenue_month)), 'за этот месяц'), h('div', {}, h('b', {}, `${t.cameras_online}/${t.cameras}`), 'камер на связи')),
    h('div', { class: 'fl', css: { marginBottom: '16px' } }, q, chip(soon, `Скоро платить: ${d.clients.filter(soon).length}`), chip(late, `Просрочены: ${d.clients.filter(late).length}`)), list);
};
function clientBody(c, quiet) {
  const s = c.subscription;
  return h('div', {}, quiet ? h('div', { class: 'nt warn', css: { margin: '0 0 16px' } }, c.worker_seen_at ? `Не все камеры на связи. Последний сигнал ${when(c.worker_seen_at)}.` : 'Компьютер с AI ещё не подключался.') : null,
    facts([['Контакт', c.contact_name || '—', true], ['Телефон', c.contact_phone || '—', true], ['Город', c.city || '—', true], ['Тариф', PLAN[s.plan] || s.plan], ['Оплачено до', s.paid_until ? dmy(s.paid_until) : 'без срока'], ['Всего оплат', money(c.total_paid)], ['Клиент с', dmy(c.created_at)], ['Последний проход', when(c.last_event_at)]]),
    h('div', { class: 'sv' }, btn('Записать оплату', () => payDialog(c), 'p'), btn('Открыть кабинет', async () => { if (await ask('Открыть кабинет клиента?', `${c.name}. Доступ на 2 часа, клиент увидит это в своём журнале.`, 'Открыть')) { try { await api(`/api/support/${c.id}`, 'POST', {}); location.hash = ''; await boot(); } catch (e) { toast(e.message, true); } } }), btn('Изменить', () => editClient(c)),
      btn('Приглашение', run(async () => { const r = await api('/api/invites', 'POST', { role: 'school_admin', school_id: c.id, full_name: c.contact_name || 'Директор' }); dialog('Приглашение', inviteBox(inviteUrl(r.token), 'Отправьте ссылку директору. Он сам задаст логин и пароль. Работает один раз, 72 часа.')); })), h('span', { class: 'sp' }), btn('Удалить', () => dropClient(c), 'd')));
}
const clientFields = c => [field('Название', h('input', { name: 'name', required: true, maxlength: 120, value: c?.name || '' }), null, true), field('Контактное лицо', h('input', { name: 'contact_name', maxlength: 120, value: c?.contact_name || '' })), field('Телефон', h('input', { name: 'contact_phone', type: 'tel', maxlength: 20, value: c?.contact_phone || '', placeholder: '+998 90 123 45 67' })), field('Город', h('input', { name: 'city', maxlength: 80, value: c?.city || '' }))];
function newClient() {
  dialog('Новый клиент', form('fs', async d => { const r = await api('/api/clients', 'POST', { ...d, trial_days: +d.trial_days, client_kind: 'company' }); route(true); dialog('Клиент создан', inviteBox(inviteUrl(r.invite.token), 'Отправьте ссылку директору. Он сам задаст логин и пароль. Работает один раз, 72 часа.')); }, clientFields(), field('Пробный период, дней', h('input', { name: 'trial_days', type: 'number', min: 0, max: 90, value: 14, required: true })), submit('Создать и получить ссылку')));
}
function editClient(c) {
  dialog('Клиент', form('fs', async d => { await api('/api/clients/' + c.id, 'PUT', d); closeDialog(); toast('Сохранено'); route(true); }, clientFields(c), field('Тариф', pick('plan', Object.entries(PLAN), c.plan)), field('Оплачено до', h('input', { type: 'date', name: 'paid_until', value: c.paid_until || '' }), 'Пусто: без срока'),
    h('label', { class: 'ck w2' }, h('input', { type: 'checkbox', name: 'suspended', checked: !!c.suspended }), h('span', {}, h('b', {}, 'Приостановить доступ'), h('small', {}, 'Камеры отмечают, но клиент ничего не меняет'))), submit('Сохранить')));
}
function payDialog(c) {
  dialog('Записать оплату', form('fs', async d => { const r = await api(`/api/clients/${c.id}/payments`, 'POST', { ...d, amount: +d.amount, months: +d.months }); closeDialog(); toast(`Оплачено до ${dmy(r.period_to)}`); route(true); }, h('p', { class: 'w2', 'data-raw': true }, c.name),
    field('Сумма, сум', h('input', { name: 'amount', type: 'number', min: 0, required: true, inputmode: 'numeric' })), field('На сколько', pick('months', [[1, '1 месяц'], [3, '3 месяца'], [6, '6 месяцев'], [12, '12 месяцев']], 1)), field('Тариф', pick('plan', Object.entries(PLAN).filter(x => x[0] !== 'trial'), c.plan === 'trial' ? 'standard' : c.plan)), field('Дата', h('input', { name: 'paid_at', type: 'date', value: S.today, max: S.today, required: true })), field('Комментарий', h('input', { name: 'note', maxlength: 200 }), null, true), submit('Записать')));
}
function dropClient(c) {
  dialog('Удалить клиента?', form('fs', async d => { if (d.name !== c.name) throw Error('Название не совпало'); await api('/api/s/' + c.id, 'DELETE'); closeDialog(); toast('Клиент удалён'); route(true); }, h('p', { class: 'w2' }, 'Удалятся сотрудники, фото, проходы и оплаты. Вернуть их нельзя. Для подтверждения введите название:'), h('p', { class: 'w2', 'data-raw': true }, c.name), field('Название', h('input', { name: 'name', required: true, autocomplete: 'off' }), null, true), submit('Удалить навсегда')));
}

pages.apps = async () => {
  const { applications: a } = await api('/api/applications'), fresh = a.filter(x => x.status === 'new'), old = a.filter(x => x.status !== 'new'); S.newApps = fresh.length; nav();
  const row = x => h('li', {}, h('div', {}, h('b', { 'data-raw': true }, x.school_name), h('small', { 'data-raw': true }, [x.contact_name, x.phone, x.email, x.city].filter(Boolean).join(', ')), x.message ? h('small', { 'data-raw': true }, x.message) : null, h('small', {}, when(x.created_at))),
    x.status === 'new' ? [btn('Подключить', run(async () => { const r = await api('/api/applications/' + x.id, 'POST', { decision: 'approve' }); route(true); dialog('Клиент создан', inviteBox(inviteUrl(r.invite.token), 'Отправьте ссылку директору. Он сам задаст логин и пароль. Работает один раз, 72 часа.')); }), 'p'), btn('Отклонить', run(async () => { await api('/api/applications/' + x.id, 'POST', { decision: 'reject' }); await route(true); }))] : h('span', { class: 'st ' + (x.status === 'approved' ? 'ok' : '') }, x.status === 'approved' ? 'Подключён' : 'Отклонена'));
  return h('div', { class: 'nr' }, h('div', { class: 'top' }, h('div', {}, h('h1', {}, 'Заявки'), h('p', {}, 'Приходят с сайта. После подключения вы получите ссылку для директора.'))), fresh.length ? h('ul', { class: 'rows' }, fresh.map(row)) : h('div', { class: 'none' }, 'Новых заявок нет'), old.length ? [h('h2', { class: 'sec' }, 'Раньше'), h('ul', { class: 'rows' }, old.map(row))] : null);
};
pages.payments = async () => {
  const { payments: a } = await api('/api/payments'), last = new Set(), seen = new Set();
  for (const p of [...a].sort((x, y) => y.id - x.id)) if (!seen.has(p.school_id)) { seen.add(p.school_id); last.add(p.id); }
  const sum = k => a.filter(p => p.paid_at.startsWith(k)).reduce((t, p) => t + p.amount, 0);
  return h('div', { class: 'nr' }, h('div', { class: 'top' }, h('div', {}, h('h1', {}, 'Оплаты'), h('p', {}, 'Каждая оплата продлевает подписку. Ошибочную можно удалить, если она последняя у клиента.'))),
    h('div', { class: 'num' }, h('div', {}, h('b', {}, money(sum(S.today.slice(0, 7)))), 'за этот месяц'), h('div', {}, h('b', {}, money(sum(S.today.slice(0, 4)))), 'за этот год')),
    a.length ? h('ul', { class: 'rows' }, a.map(p => h('li', {}, h('div', {}, h('b', { 'data-raw': true }, p.school_name), h('small', {}, `${dmy(p.paid_at)}, период ${dmy(p.period_from)} – ${dmy(p.period_to)}`), p.note ? h('small', { 'data-raw': true }, p.note) : null), h('b', {}, money(p.amount)), last.has(p.id) ? btn('Удалить', async () => { if (await ask('Удалить оплату?', `${p.school_name}, ${money(p.amount)}. Срок подписки откатится назад.`, 'Удалить', true)) { try { await api('/api/payments/' + p.id, 'DELETE'); route(true); } catch (e) { toast(e.message, true); } } }, 'd') : null))) : h('div', { class: 'none' }, 'Оплат пока нет. Запишите первую в карточке клиента.'));
};
pages.server = async () => {
  const [x, tg, up, { audit }] = await Promise.all([api('/api/platform/health'), api('/api/telegram'), api('/api/updates'), api('/api/audit')]), gb = v => (v / 2 ** 30).toFixed(1).replace('.', ',') + ' ГБ', u = x.uptime_seconds, st = up.status, inst = up.installed || {};
  const box = (id, ic, title, note, state, cls, ...body) => { const b = h('div', { class: 'bd', hidden: true }, ...body), t = h('button', { type: 'button', 'aria-expanded': 'false', onclick: () => { b.hidden = !b.hidden; t.setAttribute('aria-expanded', !b.hidden); t.parentNode.classList.toggle('op', !b.hidden); } }, h('span', { class: 'ico' }, icon(ic)), h('span', {}, h('h2', {}, title), h('small', {}, note)), h('span', { class: state ? 'stt ' + cls : '' }, state), icon('down', 'ch')); return h('div', { class: 'cn' }, t, b); };
  const tgAct = (action, text) => run(async () => { await api('/api/telegram', 'POST', { action }); await route(true); }, text);
  return h('div', { class: 'nr' }, h('div', { class: 'top' }, h('div', {}, h('h1', {}, 'Сервер'), h('p', {}, 'Если что-то сломается, бот напишет вам сам.'))),
    h('div', { class: 'num' }, h('div', {}, h('b', {}, u > 86400 ? `${Math.floor(u / 86400)} ${pl(Math.floor(u / 86400), 'день', 'дня', 'дней')}` : span(Math.floor(u / 60))), 'без перезапуска'), h('div', {}, h('b', {}, gb(x.disk_free)), 'свободно на диске'), h('div', {}, h('b', {}, gb(x.db_bytes + x.photos_bytes)), 'занимают база и фото'), h('div', {}, h('b', {}, x.events_today), 'проходов сегодня')),
    x.disk_free / x.disk_total < .1 ? h('div', { class: 'nt bad', css: { marginBottom: '16px' } }, 'На диске мало места') : null,
    box('tg', 'send', 'Telegram-бот', tg.username ? '@' + tg.username : 'Один бот на всех клиентов', { running: 'Работает', error: 'Ошибка', starting: 'Запускается' }[tg.status] || 'Выключен', tg.status === 'running' ? 'ok' : tg.status === 'error' ? 'bad' : 'warn', tg.last_error ? h('div', { class: 'nt bad', css: { margin: '0 0 14px' } }, tg.last_error) : null, tg.token_present ? null : h('p', {}, 'Впишите токен в файл .env на сервере: ATTENDANCE_TELEGRAM_TOKEN'),
      h('div', { class: 'sv', css: { marginTop: '12px' } }, tg.enabled ? btn('Выключить', tgAct('disable', 'Бот выключен')) : btn('Включить бота', tgAct('enable', 'Бот включён'), 'p'), tg.enabled ? btn('Получать сообщения о платформе', run(async () => { const r = await api('/api/telegram/staff-link', 'POST', {}); dialog('Ваш Telegram', inviteBox(r.url, 'Откройте ссылку и нажмите «Старт». Бот напишет о новых заявках, оплатах и проблемах.')); })) : null, btn('Обновить описание бота', run(async () => { const r = await api('/api/telegram/setup', 'POST', {}); const bad = r.steps.filter(s => !s.ok); if (bad.length) throw Error(bad.map(s => `${s.step}: ${s.error}`).join('; ')); }, 'Описание обновлено')))),
    box('up', 'server', 'Обновления', inst.sha ? `Версия ${inst.sha.slice(0, 7)}` : 'Версия неизвестна', S.restart ? 'Нужен перезапуск' : st?.available ? 'Есть новая версия' : st ? 'Последняя версия' : 'Ещё не проверяли', S.restart ? 'bad' : st?.available ? 'warn' : 'ok', st?.error ? h('p', {}, st.error) : null, st?.available ? [h('p', {}, 'На сервере выполните:'), h('div', { class: 'code', 'data-raw': true }, 'git pull && sudo systemctl restart attendance-web'), h('ul', { class: 'rows' }, (st.commits || []).map(c => h('li', {}, h('div', {}, h('b', { 'data-raw': true }, c.title), h('small', {}, dmy(c.date))))))] : null, h('div', { class: 'sv', css: { marginTop: '12px' } }, btn('Проверить сейчас', run(async () => { await api('/api/updates/check', 'POST', {}); await route(true); })))),
    box('pw', 'key', 'Мой пароль', 'Вход владельца', '', 'ok', passwordForm()), box('au', 'apps', 'Журнал действий', 'Кто и что менял', '', 'ok', h('ul', { class: 'rows', css: { maxHeight: '420px', overflowY: 'auto', marginTop: 0 } }, audit.map(auditRow))));
};
boot();
