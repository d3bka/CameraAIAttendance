'use strict';
/* Staff (teachers & employees) seen by the gate / KPP cameras: daily time sheet, directory with photos, settings. */

const STAFF_STATUS = {
  present: ['Пришёл вовремя', 'good'], late: ['Опоздал', 'warn'], absent: ['Отсутствует', 'bad'], excused: ['Уваж. причина', 'info'],
  not_seen: ['Ещё не пришёл', 'warn soft'], no_data: ['Нет данных', 'dim'], needs_review: ['Проверить', 'warn'],
  upcoming: ['День не начался', 'muted'], day_off: ['Выходной', 'muted'],
};
const staffTag = s => tag(...(STAFF_STATUS[s] || [s, 'dim']));

NAV.splice(NAV.findIndex(n => n[0] === 'attendance') + 1, 0, ['staff', '♜', 'Сотрудники (КПП)', 'admin']);

pages.staff = async () => {
  const tab = state.cache.staffTab || 'sheet';
  const tabs = h('div', { class: 'toolbar' }, [['sheet', 'Табель прихода'], ['people', 'Список и фото'], ['settings', 'Рабочий день']].map(([key, label]) =>
    h('button', { class: 'btn ' + (key === tab ? 'primary' : 'secondary'), type: 'button', onclick: () => { state.cache.staffTab = key; refresh(); } }, label)));
  const body = tab === 'people' ? await staffPeople() : tab === 'settings' ? await staffSettings() : await staffSheet();
  return h('div', {}, heading('STAFF · KPP', 'Сотрудники', 'Приход и уход учителей и сотрудников по камерам КПП. Отметки ставятся автоматически; ручная отметка всегда главнее.'),
    tabs, body);
};

async function staffSheet() {
  const date = state.cache.date || state.today;
  const r = await api(sPath('/staff/attendance?date=' + date));
  const c = r.counts;
  const n = s => c[s] || 0;
  const stats = h('div', { class: 'stats' },
    statCard('Сотрудников', r.rows.length, `рабочий день ${r.staff_start}–${r.staff_end}`),
    statCard('Пришли вовремя', n('present'), `опоздание — позже ${r.staff_start} + ${r.staff_grace_min} мин`),
    statCard('Опоздали', n('late'), 'по первому появлению в кадре'),
    statCard('Нет на месте', n('absent') + n('not_seen'), `${n('excused')} по уважительной причине`));
  const alerts = [];
  if (!r.gate_cameras) alerts.push(h('div', { class: 'alert bad' }, 'Нет камер КПП. Добавьте их в «Камеры и AI» с типом «Вход» или «Выход».'));
  else if (!r.gate_worked && r.workday && date <= state.today) alerts.push(h('div', { class: 'alert warn' },
    'Камеры КПП в этот день не прислали ни одного сигнала: система не ставит «отсутствует», чтобы поломка не сделала прогульщиками всех. Проверьте AI-воркер.'));
  if (!r.workday) alerts.push(h('div', { class: 'alert' }, `${WEEKDAYS_FULL[r.weekday]} — выходной по настройкам рабочего дня.`));
  if (n('needs_review')) alerts.push(h('div', { class: 'alert warn' }, `Слабые распознавания: ${n('needs_review')}. `,
    h('button', { class: 'link-btn', type: 'button', onclick: () => navigate('reviews') }, 'Проверить →')));

  const rows = r.rows.map(row => {
    const p = row.person;
    const title = [row.source === 'manual' ? `Отмечено вручную${row.by ? ': ' + row.by : ''}` : row.source === 'camera' ? 'По камерам' : '', row.note || ''].filter(Boolean).join(' · ');
    return h('tr', {},
      h('td', {}, h('strong', {}, p.full_name), h('div', { class: 'device-meta' }, p.position || p.code)),
      h('td', { class: 'cell' }, h('button', { type: 'button', class: 'cell-btn', title, disabled: date > state.today, onclick: () => staffMarkDialog(p, row, date) },
        staffTag(row.status), row.source === 'manual' ? h('span', { class: 'manual-dot', title: 'ручная отметка' }, '✎') : null)),
      h('td', {}, row.first_seen ? h('div', {}, h('strong', {}, fmtTime(row.first_seen)), h('div', { class: 'device-meta' }, row.first_camera)) : '—'),
      h('td', {}, row.last_seen && row.last_seen !== row.first_seen ? h('div', {}, h('strong', {}, fmtTime(row.last_seen)),
        h('div', { class: 'device-meta' }, row.last_camera)) : '—', row.left_early ? tag('ушёл раньше', 'warn') : null),
      h('td', {}, row.note || ''));
  });
  const from = h('input', { type: 'date', class: 'datepick', value: date, max: state.today });
  const to = h('input', { type: 'date', class: 'datepick', value: date, max: state.today });
  const exportBtn = h('button', { class: 'btn secondary', type: 'button', onclick: () => {
    window.location.href = sPath('/export/staff.csv?' + new URLSearchParams({ from: from.value, to: to.value }));
  } }, '⬇ Скачать для Excel');
  return h('div', {},
    h('div', { class: 'toolbar' }, datePicker(date, d => { state.cache.date = d; refresh(); }),
      h('button', { class: 'btn secondary', type: 'button', onclick: refresh }, '↻ Обновить')),
    stats, alerts.length ? h('div', { class: 'alerts' }, alerts) : null,
    panel(`Табель · ${WEEKDAYS_FULL[r.weekday]}, ${r.date}`, table(['Сотрудник', 'Статус', 'Пришёл', 'Последний раз замечен', 'Комментарий'], rows,
      'Сотрудников нет — добавьте их во вкладке «Список и фото».')),
    panel('Выгрузка в Excel', h('div', { class: 'export-row' }, h('label', {}, 'С', from), h('label', {}, 'По', to), exportBtn),
      h('p', { class: 'hint' }, 'CSV открывается в Excel: дата, ФИО, должность, статус, время прихода и последнего появления. Период до 62 дней.')));
}

function staffMarkDialog(person, row, date) {
  const note = h('input', { maxlength: 200, placeholder: 'Комментарий: больничный, командировка…', value: row.note || '' });
  const choose = status => async () => {
    try { await api(sPath('/staff/marks'), 'PUT', { staff_id: person.id, day: date, status, note: note.value }); closeDialog(); toast('Отметка сохранена'); refresh(); }
    catch (e) { toast(e.message, true); }
  };
  openDialog(person.full_name, h('div', {},
    h('p', { class: 'hint' }, `${person.position || ''} · ${date}. Сейчас: `, staffTag(row.status),
      row.first_seen ? ` · пришёл в ${fmtTime(row.first_seen)}` : ''),
    h('div', { class: 'mark-buttons' }, ['present', 'late', 'absent', 'excused'].map(s =>
      h('button', { type: 'button', class: 'btn secondary', onclick: choose(s) }, STAFF_STATUS[s][0]))),
    note,
    row.source === 'manual' ? h('button', { type: 'button', class: 'link-btn', onclick: choose('clear') }, 'Убрать ручную отметку (вернуть автоматическую)') : null));
}

async function staffPeople() {
  const { staff } = await api(sPath('/staff'));
  const rows = staff.map(s => h('tr', {},
    h('td', {}, h('strong', {}, s.full_name), h('div', { class: 'device-meta' }, s.code)),
    h('td', {}, s.position || '—'),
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
      h('button', { class: 'mini-btn', type: 'button', onclick: async () => {
        if (!await confirmDialog(`Удалить ${s.full_name}? Будут удалены все фото и события сотрудника.`)) return;
        try { await api(sPath('/staff/' + s.id), 'DELETE'); toast('Сотрудник удалён'); refresh(); } catch (e) { toast(e.message, true); }
      } }, 'Удалить'))));
  const form = submitting(h('form', {},
    field('ФИО', input('full_name', { required: true, maxlength: 120 })),
    field('Должность / предмет', input('position', { maxlength: 80, placeholder: 'Matematika' })),
    field('Код (необязательно: ПИНФЛ или табельный №)', input('code', { pattern: '[a-zA-Z0-9_.\\-]{1,50}' })),
    h('label', { class: 'checkbox-row' }, h('input', { type: 'checkbox', name: 'consent_confirmed', required: true }),
      h('span', {}, 'Письменное согласие сотрудника на обработку фото получено.')),
    h('button', { class: 'btn primary', type: 'submit' }, 'Добавить сотрудника')), async (data, f) => {
    if (!data.code) delete data.code;
    await api(sPath('/staff'), 'POST', data); f.reset(); toast('Сотрудник добавлен'); refresh();
  });
  const ready = staff.filter(s => s.ai_ready).length;
  return h('div', { class: 'twocol form-layout' },
    panel(`Сотрудники (${staff.length}, готовы для AI: ${ready})`, table(['Сотрудник', 'Должность', 'Фото (до 5)', 'AI', ''], rows, 'Сотрудников нет'),
      h('div', { class: 'note' }, 'Для КПП лучше 2–3 фото: анфас и вполоборота, хороший свет. Самообучение добавит кадры с камер автоматически.')),
    panel('Новый сотрудник', form));
}

function editStaffDialog(s) {
  const form = submitting(h('form', {},
    field('ФИО', input('full_name', { required: true, maxlength: 120, value: s.full_name })),
    field('Должность / предмет', input('position', { maxlength: 80, value: s.position || '' })),
    h('button', { class: 'btn primary', type: 'submit' }, 'Сохранить')), async data => {
    await api(sPath('/staff/' + s.id), 'PUT', data); closeDialog(); toast('Сохранено'); refresh();
  });
  openDialog('Сотрудник', form);
}

async function staffSettings() {
  const school = (await api('/api/schools')).schools.find(x => x.id === state.sid) || {};
  const days = (school.staff_workdays || '1,2,3,4,5,6').split(',').map(Number);
  const boxes = [1, 2, 3, 4, 5, 6, 7].map(d => h('label', { class: 'day-check' },
    h('input', { type: 'checkbox', value: d, checked: days.includes(d) }), WEEKDAYS[d]));
  const form = submitting(h('form', {},
    field('Начало рабочего дня', input('staff_start', { type: 'time', required: true, value: school.staff_start || '08:00' })),
    field('Конец рабочего дня', input('staff_end', { type: 'time', required: true, value: school.staff_end || '17:00' })),
    field('Опоздание — позже начала на, мин', input('staff_grace_min', { type: 'number', min: 0, max: 120, value: school.staff_grace_min ?? 10 })),
    h('div', {}, h('div', { class: 'hint' }, 'Рабочие дни'), h('div', { class: 'copy-day' }, boxes)),
    h('button', { class: 'btn primary', type: 'submit' }, 'Сохранить')), async data => {
    const workdays = boxes.map(b => b.querySelector('input')).filter(i => i.checked).map(i => Number(i.value));
    if (!workdays.length) throw new Error('Отметьте хотя бы один рабочий день');
    await api(`/api/s/${state.sid}`, 'PUT', { staff_start: data.staff_start, staff_end: data.staff_end,
      staff_grace_min: Number(data.staff_grace_min), staff_workdays: workdays });
    toast('Настройки сохранены');
  });
  return h('div', { class: 'twocol form-layout' }, panel('Рабочий день сотрудников', form),
    panel('Как это работает', h('ol', { class: 'steps' },
      h('li', {}, 'Камеры КПП добавляются в «Камеры и AI» с типом «Вход» или «Выход».'),
      h('li', {}, 'AI-воркер включает камеры КПП за 1,5 часа до начала рабочего дня и выключает через 1,5 часа после конца.'),
      h('li', {}, 'Первое появление сотрудника в кадре любой камеры — время прихода; позже начала + порог — «опоздал».'),
      h('li', {}, '«Отсутствует» ставится, только если камеры КПП в этот день реально работали; иначе — «нет данных».'))));
}
