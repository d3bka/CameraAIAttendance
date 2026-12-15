'use strict';
/* Hosted service layer (loaded last, shares app.js globals):
   - superadmin = business cabinet only: clients, subscriptions, payments, server, Telegram, updates.
     Client data opens only through the audited «Поддержка» mode (2 hours, one client).
   - clients: subscription banner, notifications settings, staff phones + Telegram, staff import,
     messages to latecomers (employees personally, pupils via parents). Companies see no pupil pages. */

const PLAN_NAMES = { trial: 'Пробный', start: 'Старт', standard: 'Стандарт', business: 'Бизнес', custom: 'Индивидуальный' };
const SUB_STATE = {
  trial: ['пробный', 'info'], active: ['активен', 'good'], grace: ['льгота', 'warn'], blocked: ['только чтение', 'bad'],
  suspended: ['приостановлен', 'bad'], unlimited: ['без срока', 'muted'],
};
const CLIENT_KIND_NAMES = { school: 'Школа', company: 'Компания' };
const PLATFORM_PAGES = new Set(['clients', 'applications', 'payments', 'server', 'telegram', 'updates', 'users', 'audit']);
const PUPIL_PAGES = new Set(['overview', 'attendance', 'schedule', 'students']);
const money = v => new Intl.NumberFormat('ru-RU').format(v || 0) + ' сум';
const fmtDay = v => v ? v.split('-').reverse().join('.') : '—';
const inSupport = () => isSuper() && !!(state.me && state.me.support);
const clientKind = () => (inSupport() ? state.me.support.client_kind : state.me && state.me.client_kind) || 'school';
const subTag = s => tag(...(SUB_STATE[s.state] || [s.state, 'dim']));

/* ------------------------------------------------------------------ navigation by role */
(() => {
  const i = NAV.findIndex(n => n[0] === 'schools');
  if (i >= 0) NAV.splice(i, 1, ['clients', '◉', 'Клиенты', 'super']);
  NAV.splice(NAV.findIndex(n => n[0] === 'applications') + 1, 0, ['payments', '₸', 'Оплаты', 'super']);
  NAV.splice(NAV.findIndex(n => n[0] === 'telegram'), 0, ['server', '⌁', 'Сервер', 'super']);
  NAV.splice(NAV.findIndex(n => n[0] === 'cameras') + 1, 0, ['live', '◫', 'Онлайн', 'admin']);
  NAV.splice(NAV.findIndex(n => n[0] === 'tokens'), 0, ['notify', '✈', 'Уведомления', 'admin']);
  const a = NAV.find(n => n[0] === 'applications'); if (a) a[2] = 'Заявки';
})();

function homePage() {
  if (isSuper() && !inSupport()) return 'clients';
  if (clientKind() === 'company') return isAdmin() ? 'staff' : 'events';
  return 'overview';
}

allowed = function (page) {
  const item = NAV.find(n => n[0] === page);
  if (!item || !state.me) return false;
  if (isSuper() && !inSupport()) return PLATFORM_PAGES.has(page);
  if (item[3] === 'super') return false;                       // support mode: the client's cabinet only
  if (isSuper() && (page === 'users' || page === 'audit')) return false;
  if (item[3] === 'admin' && !isAdmin()) return false;
  if (clientKind() === 'company' && PUPIL_PAGES.has(page)) return false;
  return true;
};

navigate = async function (page) {
  if (!allowed(page)) page = homePage();
  state.page = page;
  history.replaceState(null, '', '#' + page);
  document.querySelectorAll('.nav').forEach(b => b.classList.toggle('active', b.dataset.page === page));
  const item = NAV.find(n => n[0] === page);
  $('crumb').textContent = item ? item[2] : '';
  const content = $('content');
  content.replaceChildren(h('div', { class: 'loading' }, 'Загрузка…'));
  try {
    const node = await pages[page]();
    if (state.page === page) content.replaceChildren(node);
  } catch (error) {
    content.replaceChildren(panel(null, h('div', { class: 'form-error' }, error.message)));
  }
  window.scrollTo({ top: 0 });
};

loadSchools = async function () {
  const { schools } = await api('/api/schools');
  state.schools = schools;
  $('school-switch').hidden = true;                             // no silent switching between clients any more
  if (isSuper()) state.sid = inSupport() ? state.me.support.school_id : null;
  else state.sid = state.me.school_id;
  $('crumb-school').textContent = isSuper() ? (inSupport() ? 'Поддержка · ' + state.me.support.school_name : 'Платформа')
    : (schools.find(s => s.id === state.sid) || {}).name || '';
};

const _bootBase = boot;
boot = async function () {
  await _bootBase();  // the one /api/me call there also fills state.bot and state.restartNeeded
  if (state.me) renderBanner();
};

function renderBanner() {
  let bar = $('platform-banner');
  if (!bar) { bar = h('div', { id: 'platform-banner' }); $('content').before(bar); }
  bar.replaceChildren();
  if (isSuper() && state.restartNeeded) {
    bar.append(h('div', { class: 'banner bad' },
      'Код на сервере обновлён (git pull), но сервер не перезапущен — работает старая версия, новые кнопки могут не работать. ' +
      'Перезапустите сервис: sudo systemctl restart attendance-web'));
  }
  if (inSupport()) {
    const s = state.me.support;
    bar.append(h('div', { class: 'banner support' },
      h('span', {}, `🛟 Режим поддержки: кабинет «${s.school_name}» открыт до ${fmtTime(s.until)}. Все действия записываются в аудит.`),
      h('button', { class: 'btn secondary small', type: 'button', onclick: () => supportExit() }, 'Выйти из кабинета')));
  }
  const sub = isSuper() ? (inSupport() ? state.me.support.subscription : null) : state.me.subscription;
  if (!sub) return;
  let text = null, kind = 'warn';
  if (sub.state === 'suspended') { text = 'Доступ приостановлен. Камеры продолжают отмечать, но кабинет только для чтения. Свяжитесь с нами.'; kind = 'bad'; }
  else if (sub.state === 'blocked') { text = `Подписка закончилась ${fmtDay(sub.paid_until)}. Кабинет в режиме только чтения, Telegram-уведомления выключены; камеры продолжают отмечать. Продлите подписку — всё включится сразу.`; kind = 'bad'; }
  else if (sub.state === 'grace') { text = `Подписка закончилась ${fmtDay(sub.paid_until)}. Всё работает до ${fmtDay(sub.grace_until)}, затем кабинет перейдёт в режим только чтения. Продлите подписку.`; kind = 'bad'; }
  else if (sub.expiring) text = `${sub.state === 'trial' ? 'Пробный период' : 'Подписка'} заканчивается ${sub.days_left === 0 ? 'сегодня' : `через ${sub.days_left} дн.`} (${fmtDay(sub.paid_until)}). Чтобы не было перерыва — продлите заранее.`;
  if (text) bar.append(h('div', { class: 'banner ' + kind }, text));
}

async function supportOpen(c) {
  if (!await confirmDialog(`Открыть кабинет «${c.name}» в режиме поддержки на 2 часа?\nДействие будет записано в аудит клиента.`)) return;
  try { await api(`/api/support/${c.id}`, 'POST', {}); state.cache = {}; history.replaceState(null, '', location.pathname); await boot(); }
  catch (e) { toast(e.message, true); }
}
async function supportExit() {
  try { await api('/api/support', 'DELETE'); } catch (e) { toast(e.message, true); }
  state.cache = {}; history.replaceState(null, '', '#clients'); await boot();
}

/* ------------------------------------------------------------------ superadmin: clients */
pages.clients = async () => {
  const d = await api('/api/clients');
  const t = d.totals;
  const st = t.by_state;
  const filter = state.cache.clientFilter || 'all';
  const pick = {
    all: () => true,
    soon: c => c.subscription.expiring && ['trial', 'active'].includes(c.subscription.state),
    overdue: c => ['grace', 'blocked', 'suspended'].includes(c.subscription.state),
    trial: c => c.subscription.state === 'trial',
  };
  const clients = d.clients.filter(pick[filter]);
  const stats = h('div', { class: 'stats' },
    statCard('Клиентов', t.clients, `платят: ${st.active || 0} · пробный: ${st.trial || 0}`),
    statCard('Скоро продление', t.expiring, '7 дней и меньше до конца оплаты'),
    statCard('Просрочено', (st.grace || 0) + (st.blocked || 0) + (st.suspended || 0), `льгота: ${st.grace || 0} · только чтение: ${(st.blocked || 0) + (st.suspended || 0)}`),
    statCard('Выручка за месяц', money(t.revenue_month), `камеры онлайн: ${t.cameras_online}/${t.cameras}`));
  const chips = h('div', { class: 'toolbar wrap' }, [['all', 'Все'], ['soon', 'Скоро продление'], ['overdue', 'Просрочены'], ['trial', 'Пробный']].map(([k, label]) =>
    h('button', { class: 'btn small ' + (k === filter ? 'primary' : 'secondary'), type: 'button', onclick: () => { state.cache.clientFilter = k; refresh(); } }, label)));
  const rows = clients.map(c => {
    const s = c.subscription;
    const left = s.days_left === null ? 'бессрочно' : s.days_left >= 0 ? `осталось ${s.days_left} дн.` : `просрочено ${-s.days_left} дн.`;
    const workerAge = c.worker_seen_at ? (Date.now() - new Date(c.worker_seen_at)) / 60000 : null;
    return h('tr', {},
      h('td', {}, h('strong', {}, c.name), h('div', { class: 'device-meta' }, [CLIENT_KIND_NAMES[c.client_kind] || c.client_kind, c.city].filter(Boolean).join(' · ')),
        h('div', { class: 'device-meta' }, [c.contact_name, c.contact_phone].filter(Boolean).join(' · ') || 'контакт не указан')),
      h('td', {}, subTag(s), h('div', { class: 'device-meta' }, PLAN_NAMES[s.plan] || s.plan)),
      h('td', {}, h('strong', {}, fmtDay(s.paid_until)), h('div', { class: 'device-meta ' + (s.days_left !== null && s.days_left < 0 ? 'bad-text' : '') }, left)),
      h('td', {}, c.first_paid_at ? fmtDay(c.first_paid_at) : '—', h('div', { class: 'device-meta' }, c.total_paid ? 'всего ' + money(c.total_paid) : 'оплат нет'),
        h('div', { class: 'device-meta' }, 'клиент с ' + fmtDate(c.created_at))),
      h('td', {}, `${c.cameras_online}/${c.cameras}`, h('div', { class: 'device-meta ' + (workerAge !== null && workerAge > 30 ? 'bad-text' : '') },
        c.worker_seen_at ? 'воркер ' + fmtDateTime(c.worker_seen_at) : 'воркер не подключался')),
      h('td', {}, c.client_kind === 'company' ? `${c.staff} сотр.` : `${c.students} уч. · ${c.staff} сотр.`, h('div', { class: 'device-meta' }, `${c.users} польз.`)),
      h('td', { class: 'actions' },
        h('button', { class: 'mini-btn neutral', type: 'button', onclick: () => paymentDialog(c) }, '+ Оплата'),
        h('button', { class: 'mini-btn neutral', type: 'button', onclick: () => clientDialog(c) }, 'Изменить'),
        h('button', { class: 'mini-btn neutral', type: 'button', onclick: () => supportOpen(c) }, 'Поддержка'),
        h('button', { class: 'mini-btn', type: 'button', onclick: () => deleteClient(c) }, 'Удалить')));
  });
  return h('div', {}, heading('PLATFORM', 'Клиенты', 'Кто подключён, статус подписки, когда купили и до какого числа оплачено. Данные клиентов (ученики, фото, журналы) здесь не показываются.',
    h('button', { class: 'btn secondary', type: 'button', onclick: refresh }, '↻'),
    h('button', { class: 'btn primary', type: 'button', onclick: () => clientDialog(null) }, '+ Новый клиент')),
  stats, t.new_applications ? h('div', { class: 'alerts' }, h('div', { class: 'alert warn' }, `Новых заявок: ${t.new_applications}. `,
    h('button', { class: 'link-btn', type: 'button', onclick: () => navigate('applications') }, 'Открыть →'))) : null,
  panel(chips, table(['Клиент', 'Статус', 'Оплачено до', 'Куплено', 'Камеры', 'Люди', ''], rows, 'Клиентов нет')),
  h('div', { class: 'note' }, h('b', {}, 'Правила: '), 'за 7, 3 и 1 день до конца оплаты клиенту и вам приходит напоминание в Telegram. После окончания — 5 дней льготы (всё работает, красный баннер), затем кабинет только для чтения: камеры продолжают отмечать, уведомления выключаются. Оплата включает всё сразу.'));
};

function clientDialog(c) {
  const creating = !c;
  const kind = select('client_kind', [['school', 'Школа (ученики + сотрудники)'], ['company', 'Компания (только сотрудники)']]);
  const plan = select('plan', Object.entries(PLAN_NAMES));
  if (c) { kind.value = c.client_kind || 'school'; plan.value = c.plan || 'trial'; }
  const form = submitting(h('form', {},
    field('Название', input('name', { required: true, maxlength: 120, value: c ? c.name : '' })),
    field('Тип клиента', kind),
    field('Город', input('city', { maxlength: 80, value: c ? c.city || '' : '' })),
    field('Контактное лицо', input('contact_name', { maxlength: 120, value: c ? c.contact_name || '' : '' })),
    field('Телефон', input('contact_phone', { maxlength: 25, placeholder: '+998 90 123 45 67', value: c ? c.contact_phone || '' : '' })),
    creating ? field('Пробный период, дней', input('trial_days', { type: 'number', min: 0, max: 90, value: 14 })) : null,
    creating ? h('label', { class: 'checkbox-row' }, h('input', { type: 'checkbox', name: 'invite_director', checked: true }),
      h('span', {}, 'Сразу создать ссылку-приглашение для директора (администратора клиента)')) : null,
    creating ? null : field('Тариф', plan),
    creating ? null : field('Оплачено до (пусто — бессрочно)', input('paid_until', { type: 'date', value: c.paid_until || '' })),
    creating ? null : h('label', { class: 'checkbox-row' }, h('input', { type: 'checkbox', name: 'suspended', checked: !!c.suspended }),
      h('span', {}, 'Приостановить доступ (кабинет только для чтения, уведомления выключены)')),
    h('button', { class: 'btn primary', type: 'submit' }, creating ? 'Создать клиента' : 'Сохранить')), async data => {
    if (creating) {
      data.trial_days = Number(data.trial_days || 0);
      const r = await api('/api/clients', 'POST', data);
      toast('Клиент создан');
      refresh();
      if (r.invite) linkBox(`«${r.school.name}»: приглашение директора`, inviteUrl(r.invite.token),
        'Отправьте ссылку директору: он задаст логин и пароль и сам добавит камеры, сотрудников и учеников. Ссылка одноразовая, 72 часа.');
      else closeDialog();
    } else {
      await api(`/api/clients/${c.id}`, 'PUT', data);
      closeDialog(); toast('Сохранено'); refresh();
    }
  });
  openDialog(creating ? 'Новый клиент' : c.name, form);
}

function paymentDialog(c) {
  const months = select('months', [[1, '1 месяц'], [3, '3 месяца'], [6, '6 месяцев'], [12, '12 месяцев']]);
  const plan = select('plan', Object.entries(PLAN_NAMES).filter(([k]) => k !== 'trial'));
  plan.value = c.plan && c.plan !== 'trial' ? c.plan : 'standard';
  const s = c.subscription;
  const from = s.state === 'trial' || !s.paid_until || (s.days_left !== null && s.days_left < -1) ? 'с сегодняшнего дня' : `с ${fmtDay(s.paid_until)} (продолжение без перерыва)`;
  const form = submitting(h('form', {},
    h('p', { class: 'hint' }, 'Сейчас: ', subTag(s), ` до ${fmtDay(s.paid_until)}. Новый период начнётся ${from}.`),
    field('Сумма, сум', input('amount', { type: 'number', min: 0, step: 1000, required: true })),
    field('Срок', months), field('Тариф', plan),
    field('Дата оплаты', input('paid_at', { type: 'date', value: state.today, max: state.today })),
    field('Комментарий', input('note', { maxlength: 200, placeholder: 'наличные / перечисление, № счёта' })),
    h('button', { class: 'btn primary', type: 'submit' }, 'Записать оплату')), async data => {
    const r = await api(`/api/clients/${c.id}/payments`, 'POST', { ...data, amount: Number(data.amount), months: Number(data.months) });
    closeDialog(); toast(`Оплачено до ${fmtDay(r.period_to)}`); refresh();
  });
  openDialog(`Оплата: ${c.name}`, form);
}

async function deleteClient(c) {
  const typed = window.prompt(`Удаление клиента удалит ВСЕ его данные: людей, фото, события, пользователей, оплаты.\nВведите название для подтверждения:\n${c.name}`);
  if (typed !== c.name) { if (typed !== null) toast('Название не совпало — удаление отменено', true); return; }
  try { await api(`/api/s/${c.id}`, 'DELETE'); toast('Клиент удалён'); refresh(); } catch (e) { toast(e.message, true); }
}

pages.payments = async () => {
  const { payments } = await api('/api/payments');
  const latest = new Set();
  const seen = new Set();
  for (const p of [...payments].sort((a, b) => b.id - a.id)) if (!seen.has(p.school_id)) { seen.add(p.school_id); latest.add(p.id); }
  const rows = payments.map(p => h('tr', {},
    h('td', {}, fmtDay(p.paid_at)), h('td', {}, h('strong', {}, p.school_name)), h('td', {}, money(p.amount)),
    h('td', {}, `${p.months} мес. · ${PLAN_NAMES[p.plan] || p.plan}`), h('td', {}, `${fmtDay(p.period_from)} – ${fmtDay(p.period_to)}`),
    h('td', { class: 'wrap' }, p.note || ''), h('td', {}, p.created_by || ''),
    h('td', { class: 'actions' }, latest.has(p.id) ? h('button', { class: 'mini-btn', type: 'button', onclick: async () => {
      if (!await confirmDialog(`Удалить ошибочную оплату ${money(p.amount)} клиента «${p.school_name}»? Срок оплаты откатится назад.`)) return;
      try { await api('/api/payments/' + p.id, 'DELETE'); toast('Оплата удалена'); refresh(); } catch (e) { toast(e.message, true); }
    } }, 'Удалить') : null)));
  const month = state.today.slice(0, 7);
  const sumMonth = payments.filter(p => (p.paid_at || '').startsWith(month)).reduce((a, p) => a + p.amount, 0);
  const sumYear = payments.filter(p => (p.paid_at || '').startsWith(state.today.slice(0, 4))).reduce((a, p) => a + p.amount, 0);
  return h('div', {}, heading('BILLING', 'Оплаты', 'Каждая оплата продлевает подписку клиента. Удалить можно только последнюю оплату клиента (если ошиблись).'),
    h('div', { class: 'stats' }, statCard('За этот месяц', money(sumMonth), month), statCard('За год', money(sumYear), state.today.slice(0, 4)),
      statCard('Оплат всего', payments.length, 'последние 500')),
    panel(null, table(['Дата', 'Клиент', 'Сумма', 'Срок', 'Период', 'Комментарий', 'Кто внёс', ''], rows, 'Оплат пока нет — добавьте в «Клиенты» → «+ Оплата»')));
};

pages.server = async () => {
  const x = await api('/api/platform/health');
  const gb = v => (v / 1024 ** 3).toFixed(1) + ' ГБ';
  const mb = v => (v / 1024 ** 2).toFixed(1) + ' МБ';
  const up = x.uptime_seconds;
  const uptime = up > 86400 ? `${Math.floor(up / 86400)} д ${Math.floor(up % 86400 / 3600)} ч` : `${Math.floor(up / 3600)} ч ${Math.floor(up % 3600 / 60)} мин`;
  const freePct = x.disk_free / x.disk_total;
  const tg = x.telegram;
  const v = x.version || {};
  return h('div', {}, heading('SERVER', 'Состояние сервера', 'Здоровье платформы. Тревоги (диск, клиент офлайн, оплаты) приходят вам в Telegram.',
    h('button', { class: 'btn secondary', type: 'button', onclick: refresh }, '↻')),
  h('div', { class: 'stats' },
    statCard('Работает', uptime, 'с последнего запуска · Python ' + x.python),
    statCard('Свободно на диске', gb(x.disk_free), `${Math.round(freePct * 100)}% из ${gb(x.disk_total)}`),
    statCard('База и фото', mb(x.db_bytes + x.photos_bytes), `база ${mb(x.db_bytes)} · фото ${mb(x.photos_bytes)}`),
    statCard('События сегодня', x.events_today, `активных сессий: ${x.sessions}`)),
  freePct < 0.1 ? h('div', { class: 'alerts' }, h('div', { class: 'alert bad' }, 'Мало места на диске — почистите старые события (manage.py purge) или расширьте диск.')) : null,
  h('div', { class: 'twocol' },
    panel('Telegram-бот', h('p', {}, 'Статус: ', tg.status === 'running' ? tag('работает', 'good') : tag(tg.status, tg.status === 'error' ? 'bad' : 'dim')),
      tg.error ? h('div', { class: 'alert bad' }, tg.error) : null,
      h('p', { class: 'hint' }, `Ваших чатов уведомлений платформы: ${tg.platform_chats}.`),
      tg.platform_chats ? null : h('div', { class: 'alert warn' }, 'Подключите уведомления: профиль (правый верхний угол) → «Уведомления платформы в Telegram».')),
    panel('Версия', v.sha ? h('p', {}, h('code', {}, v.sha.slice(0, 10)), v.date ? ' · ' + fmtDateTime(v.date) : '') : empty('нет данных'),
      v.restart_needed ? h('div', { class: 'alert bad' }, 'Скачана новая версия, но сервер не перезапущен: ', h('code', {}, 'sudo systemctl restart attendance-web')) : null,
      h('button', { class: 'btn secondary small', type: 'button', onclick: () => navigate('updates') }, 'Проверить обновления'))),
  panel('Что приходит вам в Telegram', h('ul', { class: 'steps' },
    h('li', {}, 'Сервер запущен (после перезагрузки или обновления).'),
    h('li', {}, 'Каждое утро в 09:00 — сводка: клиенты по статусам, у кого скоро конец оплаты, камеры онлайн, диск.'),
    h('li', {}, 'За 7, 3, 1 день и в день окончания оплаты клиента; когда клиент ушёл в льготу и в «только чтение».'),
    h('li', {}, 'AI-воркер клиента молчит больше 30 минут, когда камеры должны работать (компьютер выключен / нет интернета).'),
    h('li', {}, 'Новая заявка с сайта; мало места на диске.'))));
};

/* profile: one Telegram button (superadmin -> platform channel, client staff -> own client) */
profileDialog = function () {
  _baseProfileDialog();
  if (!isSuper() && !state.me.school_id) return;
  const label = isSuper() ? '✈ Уведомления платформы в Telegram (клиенты, оплаты, сервер)' : '✈ Получать уведомления в Telegram';
  $('dialog-body').insertBefore(h('button', { type: 'button', class: 'btn secondary', onclick: async () => {
    try { const r = await api('/api/telegram/staff-link', 'POST', {}); window.open(r.url, '_blank', 'noopener'); }
    catch (e) { toast(e.message, true); }
  } }, label), $('dialog-body').children[1] || null);
};

const _auditBase = pages.audit;
pages.audit = async () => {
  if (isSuper()) state.cache.auditAll = true;
  const node = await _auditBase();
  if (isSuper()) node.querySelectorAll('.heading .toolbar').forEach(n => n.remove());
  return node;
};

/* ------------------------------------------------------------------ client: notifications settings */
pages.notify = async () => {
  const school = (await api('/api/schools')).schools.find(s => s.id === state.sid) || {};
  const isSchool = clientKind() === 'school';
  const modes = [['late', 'Только проблемы (рекомендуется)', 'Опоздал, не отмечен на 1-м уроке, был в школе, но пропустил урок. О приходе вовремя — тишина.'],
    ['all', 'Всё', 'Плюс «пришёл в 08:03» каждый день — родители иногда считают это спамом.'],
    ['off', 'Выключено', 'Родители ничего не получают.']];
  const modeBox = h('div', { class: 'radio-list' }, modes.map(([v, title, hint]) => h('label', { class: 'radio-row' },
    h('input', { type: 'radio', name: 'notify_mode', value: v, checked: (school.notify_mode || 'late') === v }),
    h('span', {}, h('b', {}, title), h('small', {}, hint)))));
  const form = submitting(h('form', {},
    isSchool ? h('div', {}, h('div', { class: 'hint' }, 'Родителям учеников'), modeBox) : null,
    h('label', { class: 'checkbox-row' }, h('input', { type: 'checkbox', name: 'staff_digest', checked: school.staff_digest !== 0 }),
      h('span', {}, `Сводка по сотрудникам администрации: кто опоздал и кто ещё не пришёл — один раз в рабочий день, через 20 минут после «начало + порог» (${school.staff_start || '08:00'} + ${school.staff_grace_min ?? 10} мин).`)),
    h('button', { class: 'btn primary', type: 'submit' }, 'Сохранить')), async (data, f) => {
    const payload = { staff_digest: !!data.staff_digest };
    const mode = f.querySelector('input[name=notify_mode]:checked');
    if (mode) payload.notify_mode = mode.value;
    await api(`/api/s/${state.sid}`, 'PUT', payload); toast('Сохранено');
  });
  const bot = state.bot ? h('a', { href: `https://t.me/${state.bot}`, target: '_blank', rel: 'noopener noreferrer' }, '@' + state.bot) : h('code', {}, 'бот платформы');
  return h('div', {}, heading('NOTIFICATIONS', 'Уведомления в Telegram', 'Не спамим: сообщения получают только те, кого это касается.'),
    h('div', { class: 'twocol form-layout' }, panel('Настройки', form),
      h('div', {},
        panel('Кто и что получает', h('ul', { class: 'steps' },
          h('li', {}, h('b', {}, 'Сотрудник опоздал'), ' — получает личное сообщение «вы отмечены опоздавшим в 08:47». Пришёл вовремя — ничего.'),
          h('li', {}, h('b', {}, 'Администрация'), ' — одна сводка в день: кто опоздал и кто ещё не пришёл. Подключение: профиль → «Получать уведомления в Telegram».'),
          isSchool ? h('li', {}, h('b', {}, 'Родители'), ' — только о своём ребёнке. Ссылку для родителя выдаёт кнопка ✈ у ученика.') : null,
          h('li', {}, h('b', {}, 'Кнопка «✉ Написать»'), ' в табеле сотрудников', isSchool ? ' и в журнале' : '', ' — ваше сообщение выбранным людям («Зайдите в кабинет директора»).'))),
        panel('Как сотруднику подключиться', h('ol', { class: 'steps' },
          h('li', {}, 'В «Сотрудники → Список и фото» у человека должен быть указан телефон.'),
          h('li', {}, 'Сотрудник открывает ', bot, ', жмёт «Старт» и «📱 Поделиться номером».'),
          h('li', {}, 'Бот сверяет номер (Telegram подтверждает, что он принадлежит этому аккаунту) и подключает сотрудника.'),
          h('li', {}, 'Номер в Telegram другой? Кнопка «TG-ссылка» у сотрудника даёт личную ссылку на 30 дней.'))))));
};

/* ------------------------------------------------------------------ staff: phone, Telegram, import, message latecomers */
staffPeople = async function () {
  const { staff } = await api(sPath('/staff'));
  const rows = staff.map(s => h('tr', {},
    h('td', {}, h('strong', {}, s.full_name), h('div', { class: 'device-meta' }, [s.position, s.code].filter(Boolean).join(' · '))),
    h('td', {}, s.phone || h('span', { class: 'device-meta' }, 'нет телефона'),
      h('div', {}, s.telegram ? tag('Telegram ✓', 'good') : tag('нет Telegram', 'dim'))),
    h('td', {}, h('div', { class: 'thumbs' }, s.photos.map(p => h('div', { class: 'thumb' },
      h('img', { src: photoUrl(p.id), alt: 'фото', loading: 'lazy' }), tag(...PHOTO_STATUS[p.face_status] || [p.face_status, 'dim']),
      h('button', { class: 'x-btn', type: 'button', title: 'Удалить фото', onclick: async () => {
        if (!await confirmDialog('Удалить это фото?')) return;
        try { await api(sPath('/photos/' + p.id), 'DELETE'); toast('Фото удалено'); refresh(); } catch (e) { toast(e.message, true); }
      } }, '×'))),
    s.photos.filter(p => p.source !== 'auto').length < 5 ? uploadButton(s) : null)),
    h('td', {}, s.ai_ready ? tag('Готов', 'good') : s.photos.some(p => p.face_status === 'unchecked') ? tag('Ждёт проверки AI', 'dim') : tag('Нужны фото', 'bad')),
    h('td', { class: 'actions' },
      h('button', { class: 'mini-btn neutral', type: 'button', onclick: () => editStaffDialog(s) }, 'Изменить'),
      h('button', { class: 'mini-btn neutral', type: 'button', title: 'Личная ссылка на бота (если номер в Telegram другой)', onclick: async () => {
        try {
          const r = await api(sPath(`/staff/${s.id}/telegram-link`), 'POST', {});
          linkBox(`Telegram: ${s.full_name}`, r.url, 'Личная ссылка сотрудника на бота уведомлений: одноразовая, 30 дней. Отправьте её только ему.');
        } catch (e) { toast(e.message, true); }
      } }, 'TG-ссылка'),
      h('button', { class: 'mini-btn', type: 'button', onclick: async () => {
        if (!await confirmDialog(`Удалить ${s.full_name}? Будут удалены все фото и события сотрудника.`)) return;
        try { await api(sPath('/staff/' + s.id), 'DELETE'); toast('Сотрудник удалён'); refresh(); } catch (e) { toast(e.message, true); }
      } }, 'Удалить'))));
  const form = submitting(h('form', {},
    field('ФИО', input('full_name', { required: true, maxlength: 120 })),
    field('Должность / предмет', input('position', { maxlength: 80, placeholder: 'Учитель математики' })),
    field('Телефон (для Telegram)', input('phone', { maxlength: 25, placeholder: '+998 90 123 45 67' })),
    field('Код (необязательно: ПИНФЛ или табельный №)', input('code', { pattern: '[a-zA-Z0-9_.\\-]{1,50}' })),
    h('label', { class: 'checkbox-row' }, h('input', { type: 'checkbox', name: 'consent_confirmed', required: true }),
      h('span', {}, 'Письменное согласие сотрудника на обработку фото получено.')),
    h('button', { class: 'btn primary', type: 'submit' }, 'Добавить сотрудника')), async (data, f) => {
    if (!data.code) delete data.code;
    await api(sPath('/staff'), 'POST', data); f.reset(); toast('Сотрудник добавлен'); refresh();
  });
  const ready = staff.filter(s => s.ai_ready).length;
  const linked = staff.filter(s => s.telegram).length;
  return h('div', { class: 'twocol form-layout' },
    panel(h('div', { class: 'panel-title-row' }, h('h2', {}, `Сотрудники (${staff.length}; AI: ${ready}; Telegram: ${linked})`),
      h('button', { class: 'btn secondary small', type: 'button', onclick: importStaffDialog }, '⬆ Импорт Excel / Word')),
    table(['Сотрудник', 'Телефон', 'Фото (до 5)', 'AI', ''], rows, 'Сотрудников нет — добавьте вручную или импортом из Excel / Word'),
    h('div', { class: 'note' }, 'Для КПП лучше 2–3 фото: анфас и вполоборота, хороший свет. Самообучение добавит кадры с камер автоматически.')),
    panel('Новый сотрудник', form));
};

editStaffDialog = function (s) {
  const form = submitting(h('form', {},
    field('ФИО', input('full_name', { required: true, maxlength: 120, value: s.full_name })),
    field('Должность / предмет', input('position', { maxlength: 80, value: s.position || '' })),
    field('Телефон (для Telegram)', input('phone', { maxlength: 25, value: s.phone || '', placeholder: '+998 90 123 45 67' })),
    h('p', { class: 'hint' }, 'Новый номер отключает Telegram, подключённый по старому номеру.'),
    h('button', { class: 'btn primary', type: 'submit' }, 'Сохранить')), async data => {
    await api(sPath('/staff/' + s.id), 'PUT', data); closeDialog(); toast('Сохранено'); refresh();
  });
  openDialog('Сотрудник', form);
};

function importStaffDialog() {
  const file = h('input', { type: 'file', accept: '.xlsx,.csv,.docx' });
  const consent = h('input', { type: 'checkbox' });
  const out = h('div', { class: 'import-out' });
  let payload = null;
  const show = (r, applied) => {
    const errors = r.errors.map(e => h('div', { class: 'device-meta bad-text' }, `строка ${e.row}: ${e.error}`));
    out.replaceChildren(h('div', { class: 'import-summary' },
      tag(`${applied ? 'создано' : 'будет создано'}: ${r.created}`, 'good'), tag(`${applied ? 'обновлено' : 'будет обновлено'}: ${r.updated}`, 'info'),
      applied ? tag(`фото: ${r.photos}`, 'good') : tag(`с фото: ${r.rows.filter(x => x.photo).length}`, 'dim'), r.errors.length ? tag(`ошибок: ${r.errors.length}`, 'bad') : null),
    applied ? null : table(['Стр.', 'Действие', 'ФИО', 'Должность', 'Телефон', 'Фото'], r.rows.slice(0, 300).map(x => h('tr', {},
      h('td', {}, x.row), h('td', {}, x.action === 'create' ? tag('новый', 'good') : tag('обновить', 'info')), h('td', {}, x.full_name),
      h('td', {}, x.position || '—'), h('td', {}, x.phone || '—'), h('td', {}, x.photo ? '✓' : '—')))), errors);
  };
  const apply = h('button', { class: 'btn primary', type: 'button', disabled: true, onclick: async () => {
    if (!consent.checked) { toast('Подтвердите согласия сотрудников', true); return; }
    apply.disabled = true;
    try { const r = await api(sPath('/import/staff'), 'POST', { ...payload, dry_run: false, consent_confirmed: true }); show(r, true); toast('Импорт выполнен'); refresh(); }
    catch (e) { toast(e.message, true); apply.disabled = false; }
  } }, '2. Импортировать');
  const preview = h('button', { class: 'btn secondary', type: 'button', onclick: async () => {
    if (!file.files[0]) { toast('Выберите файл', true); return; }
    if (file.files[0].size > 25 * 1024 * 1024) { toast('Файл больше 25 МБ', true); return; }
    try {
      payload = { filename: file.files[0].name, data_base64: await readFileB64(file.files[0]) };
      show(await api(sPath('/import/staff'), 'POST', { ...payload, dry_run: true }), false);
      apply.disabled = false;
    } catch (e) { out.replaceChildren(h('div', { class: 'form-error' }, e.message)); }
  } }, '1. Проверить файл');
  openDialog('Импорт сотрудников', h('div', {},
    h('p', { class: 'hint' }, 'Excel (.xlsx), CSV или таблица Word (.docx). Первая строка — заголовки: ФИО, Должность, Телефон, Код (ПИНФЛ / табельный, необязательно), Фото. ',
      'Фото, вставленные в ячейки Excel или таблицы Word, загружаются автоматически. Тот же код или ФИО — обновление, а не дубль.'),
    h('a', { href: '/api/import/staff-template.csv', class: 'link-btn' }, '⬇ Шаблон CSV'),
    file, h('label', { class: 'checkbox-row' }, consent, h('span', {}, 'Письменные согласия сотрудников на обработку фото получены и хранятся у нас.')),
    h('div', { class: 'toolbar' }, preview, apply), out));
}

const MSG_TEMPLATES_STAFF = ['Зайдите, пожалуйста, в кабинет директора.', 'Объясните, пожалуйста, причину опоздания администрации.',
  'Напоминаем: рабочий день начинается вовремя. Пожалуйста, не опаздывайте.'];
const MSG_TEMPLATES_PARENTS = ['Ваш ребёнок сегодня опоздал. Пожалуйста, проследите, чтобы он приходил вовремя.',
  'Ваш ребёнок отсутствовал на уроке. Свяжитесь, пожалуйста, с классным руководителем.', 'Просим вас зайти в школу к директору.'];

function messageDialog(title, people, templates, hint) {
  const boxes = people.map(p => ({ p, box: h('input', { type: 'checkbox', checked: p.checked !== false }) }));
  const text = h('textarea', { maxlength: 1000, rows: 4, placeholder: 'Текст сообщения', class: 'msg-text' });
  text.value = templates[0];
  const send = h('button', { class: 'btn primary', type: 'button', onclick: async () => {
    const ids = boxes.filter(b => b.box.checked).map(b => b.p.id);
    if (!ids.length) { toast('Выберите получателей', true); return; }
    send.disabled = true;
    try {
      const r = await api(sPath('/messages'), 'POST', { person_ids: ids, text: text.value.trim() });
      closeDialog();
      toast(`Отправлено: ${r.reached}` + (r.without_telegram.length ? `. Без Telegram: ${r.without_telegram.join(', ')}` : ''), !r.reached);
    } catch (e) { toast(e.message, true); send.disabled = false; }
  } }, '✉ Отправить');
  openDialog(title, h('div', { class: 'msg-dialog' },
    h('p', { class: 'hint' }, hint),
    people.length ? h('div', { class: 'msg-people' }, boxes.map(({ p, box }) => h('label', { class: 'checkbox-row' }, box,
      h('span', {}, h('b', {}, p.full_name), p.note ? h('small', {}, ' · ' + p.note) : null)))) : empty('Некому писать: опоздавших и отсутствующих нет'),
    h('div', { class: 'chips' }, templates.map(t => h('button', { class: 'chip', type: 'button', onclick: () => { text.value = t; } }, t.length > 42 ? t.slice(0, 40) + '…' : t))),
    text), people.length ? [send] : []);
}

async function messageLateStaff() {
  const date = state.cache.date || state.today;
  try {
    const r = await api(sPath('/staff/attendance?date=' + date));
    const people = r.rows.filter(x => ['late', 'not_seen', 'absent'].includes(x.status)).map(x => ({
      id: x.person.id, full_name: x.person.full_name, checked: x.status === 'late',
      note: x.status === 'late' ? `опоздал, ${fmtTime(x.first_seen)}` : STAFF_STATUS[x.status][0].toLowerCase(),
    }));
    messageDialog('Написать сотрудникам', people, MSG_TEMPLATES_STAFF,
      `${date}: опоздавшие уже отмечены. Сообщение придёт сотруднику в Telegram лично (если он подключён).`);
  } catch (e) { toast(e.message, true); }
}

const _staffSheetBase = staffSheet;
staffSheet = async function () {
  const node = await _staffSheetBase();
  const bar = node.querySelector('.toolbar');
  if (bar) bar.append(h('button', { class: 'btn primary', type: 'button', onclick: messageLateStaff }, '✉ Написать опоздавшим'));
  return node;
};

async function messageLatePupils() {
  const date = state.cache.date || state.today;
  try {
    const a = await api(sPath(`/attendance?class_id=${state.cache.classId}&date=${date}`));
    const people = [];
    for (const r of a.rows) {
      const bad = a.lessons.map(l => [l, r.cells[String(l.id)]]).filter(([, c]) => c && ['late', 'absent'].includes(c.status));
      if (bad.length) people.push({ id: r.student.id, full_name: r.student.full_name, checked: true,
        note: bad.map(([l, c]) => `${l.start_time} ${c.status === 'late' ? 'опоздал' : 'отсутствовал'}`).join(', ') });
    }
    messageDialog(`Написать родителям · ${a.class.name}`, people, MSG_TEMPLATES_PARENTS,
      `${date}: ученики с опозданием или пропуском. Сообщение получат подключённые родители этого ученика.`);
  } catch (e) { toast(e.message, true); }
}

const _attendanceBase = pages.attendance;
pages.attendance = async () => {
  const node = await _attendanceBase();
  const bar = node.querySelector('.heading .toolbar');
  if (bar && isAdmin() && state.cache.classId) bar.append(h('button', { class: 'btn primary', type: 'button', onclick: messageLatePupils }, '✉ Родителям'));
  return node;
};
