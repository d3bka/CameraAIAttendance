'use strict';
/* Platform updates (superadmin): the server checks GitHub every 6 hours and tells admins in Telegram. */

NAV.push(['updates', '⟳', 'Обновления', 'super']);

function updatesView(data) {
  const s = data.status;
  const inst = data.installed;
  const rows = [];
  const restart = inst && inst.restart_needed ? h('div', { class: 'alert bad' },
    'Новая версия уже скачана (git pull), но сервер работает на старой. Перезапустите сервис: ', h('code', {}, 'sudo systemctl restart attendance-web')) : null;
  if (!inst || !inst.repo) return panel(null, restart, h('div', { class: 'alert bad' }, 'Файл UPSTREAM.json отсутствует — проверка обновлений выключена.'));
  if (restart) rows.push(restart);
  rows.push(h('p', {}, 'Репозиторий: ', h('code', {}, `${inst.repo} (${inst.branch})`), ' · установлена версия ', h('code', {}, inst.sha.slice(0, 7))));
  if (!s) rows.push(h('div', { class: 'alert' }, 'Проверки ещё не было. Первая — через минуту после запуска сервера, затем каждые 6 часов.'));
  else {
    rows.push(h('p', { class: 'hint' }, `Последняя проверка: ${fmtDateTime(s.checked_at)}`));
    if (s.error) rows.push(h('div', { class: 'alert warn' }, s.error));
    if (s.available) {
      rows.push(h('div', { class: 'alert warn' }, `Доступно обновление${s.count ? ` (${s.count} изм.)` : ''}: `, h('code', {}, (s.latest || '').slice(0, 7)), ' ',
        s.url ? h('a', { href: s.url, target: '_blank', rel: 'noopener noreferrer' }, 'что изменилось →') : null));
      if (s.commits && s.commits.length) rows.push(table(['Дата', 'Коммит', 'Изменение'], s.commits.map(c => h('tr', {}, h('td', {}, c.date), h('td', {}, h('code', {}, c.sha)), h('td', {}, c.title)))));
      rows.push(h('div', { class: 'note' }, 'Обновление не ставится автоматически: в этой установке есть собственные доработки (модуль сотрудников/КПП), их нужно аккуратно совместить с новой версией. Администраторы получают сообщение в Telegram один раз на каждую новую версию.'));
    } else if (!s.error) rows.push(h('div', { class: 'alert good' }, 'Установлена последняя версия.'));
  }
  return panel(null, rows);
}

pages.updates = async () => {
  const data = await api('/api/updates');
  const btn = h('button', { class: 'btn secondary', type: 'button', onclick: async () => {
    btn.disabled = true;
    try { await api('/api/updates/check', 'POST', {}); toast('Проверено'); refresh(); } catch (e) { toast(e.message, true); btn.disabled = false; }
  } }, '↻ Проверить сейчас');
  return h('div', {}, heading('PLATFORM', 'Обновления платформы',
    'Сервер сам проверяет GitHub каждые 6 часов. Если есть новая версия — сообщение в панели и в Telegram администраторам (подписка: профиль → «Уведомления в Telegram»).', btn),
  updatesView(data));
};
