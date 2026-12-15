'use strict';
/* Schedule without typing every lesson: upload the school's timetable file (Excel/CSV grid or table, aSc Timetables XML),
   or generate "Урок 1…N" for all classes from the bell times. Manual editing stays available but folded away. */

const SCHED_FORMAT = { table: 'таблица (строка = урок)', grid: 'сетка расписания (классы по столбцам)', asc: 'выгрузка aSc Timetables' };
const bellText = b => b.map((x, i) => `${i + 1}) ${x.start}–${x.end}`).join('   ');

function scheduleSummary(r) {
  return [
    h('div', { class: 'import-summary' },
      tag(`классов: ${r.classes.length}`, 'info'), tag(`уроков в неделю: ${r.total}`, 'good'),
      r.without_camera ? tag(`без камеры: ${r.without_camera}`, 'warn') : tag('камеры подобраны всем урокам', 'good'),
      r.unknown_classes && r.unknown_classes.length ? tag(`классы не найдены: ${r.unknown_classes.length}`, 'warn') : null,
      r.errors && r.errors.length ? tag(`ошибок: ${r.errors.length}`, 'bad') : null),
    r.unknown_classes && r.unknown_classes.length ? h('p', { class: 'hint' },
      'Этих классов нет в школе — их уроки пропущены (сначала импортируйте учеников): ',
      r.unknown_classes.slice(0, 12).map(u => `${u.name} (${u.lessons})`).join(', ')) : null,
    r.errors && r.errors.length ? h('div', { class: 'form-error' }, r.errors.slice(0, 8).map(e => h('div', {}, `Строка ${e.row}: ${e.error}`)),
      r.errors.length > 8 ? h('div', {}, `…и ещё ${r.errors.length - 8}`) : null) : null,
    r.classes.length ? table(['Класс', 'Уроков', 'Дней', 'Камера'], r.classes.map(c => h('tr', {},
      h('td', {}, c.name), h('td', {}, c.lessons), h('td', {}, c.days),
      h('td', {}, c.cameras.length ? c.cameras.join(', ') : tag('не найдена', 'warn'),
        c.without_camera && c.cameras.length ? [' ', tag(`без камеры: ${c.without_camera}`, 'warn')] : null)))) : null,
    r.without_camera ? h('p', { class: 'hint' }, 'Камера подбирается по кабинету урока, иначе — по названию камеры с именем класса («Кабинет 5-А»). ',
      'Уроки без камеры можно поправить вручную или переименовать камеру и загрузить ещё раз.') : null,
  ];
}

function importScheduleDialog() {
  const file = h('input', { type: 'file', accept: '.xlsx,.csv,.xml,text/csv,text/xml,application/xml,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' });
  const out = h('div', { class: 'import-out' });
  const show = (...nodes) => out.replaceChildren(...nodes.flat().filter(Boolean));
  let payload = null;
  const apply = h('button', { class: 'btn primary', type: 'button', disabled: true, onclick: async () => {
    apply.disabled = true;
    try {
      const r = await api(sPath('/import/schedule'), 'POST', { ...payload, dry_run: false });
      closeDialog(); toast(`Расписание загружено: ${r.classes.length} кл., ${r.total} уроков`); refresh();
    } catch (e) { toast(e.message, true); apply.disabled = false; }
  } }, 'Загрузить расписание');
  file.addEventListener('change', async () => {
    const f = file.files[0];
    if (!f) return;
    show(h('div', { class: 'loading' }, 'Читаю расписание…'));
    apply.disabled = true;
    try {
      payload = { filename: f.name, data_base64: await readFileB64(f) };
      const r = await api(sPath('/import/schedule'), 'POST', { ...payload, dry_run: true });
      show(h('p', { class: 'hint' }, `Формат: ${SCHED_FORMAT[r.format] || r.format}.`),
        scheduleSummary(r),
        r.used_bells ? h('p', { class: 'hint' }, 'Время уроков по номеру взято из звонков школы: ', bellText(r.bells)) : null,
        r.total ? h('p', { class: 'note' }, h('b', {}, 'Внимание: '), 'неделя каждого класса из файла будет заменена полностью. Остальные классы не изменятся.') : null);
      apply.disabled = r.total === 0;
    } catch (e) { show(h('div', { class: 'form-error' }, e.message)); }
  });
  openDialog('Загрузить расписание из файла', h('div', { class: 'stack sched-wide' },
    h('p', { class: 'hint' }, 'Подойдёт файл, который в школе уже есть:'),
    h('ul', { class: 'hint sched-formats' },
      h('li', {}, h('b', {}, 'Excel-сетка'), ' как печатают расписание: дни и номера уроков слева, классы (5-А, 5-Б…) по столбцам, в ячейке «Предмет / Учитель / каб. 12».'),
      h('li', {}, h('b', {}, 'Таблица'), ': колонки класс, день, урок (или время), предмет, учитель, кабинет.'),
      h('li', {}, h('b', {}, 'aSc Timetables'), ': Файл → Экспорт → aSc XML (.xml).')),
    h('p', { class: 'hint' }, 'Если указан только номер урока — время берётся из звонков. Камера ставится по кабинету или по классу автоматически.'),
    h('div', { class: 'row-links' },
      h('a', { class: 'link-btn', href: '/api/import/schedule-template.csv', download: 'shablon_raspisaniya.csv' }, '⬇ Шаблон'),
      h('a', { class: 'link-btn', href: sPath('/export/schedule.csv'), download: 'raspisanie.csv' }, '⬇ Текущее расписание (для правки в Excel)')),
    file, out), [apply]);
}

async function bellsDialog(after) {
  const { bells } = await api(sPath('/bells'));
  const list = h('div', { class: 'bells-list' });
  const renumber = () => [...list.children].forEach((n, i) => { n.querySelector('.bell-n').textContent = `${i + 1} урок`; });
  const row = (b = {}) => {
    const start = h('input', { type: 'time', value: b.start || '', required: true, 'aria-label': 'Начало' });
    const end = h('input', { type: 'time', value: b.end || '', required: true, 'aria-label': 'Конец' });
    const node = h('div', { class: 'bell-row' }, h('span', { class: 'bell-n' }), start, h('span', {}, '–'), end,
      h('button', { type: 'button', class: 'x-btn', title: 'Убрать урок', onclick: () => { node.remove(); renumber(); } }, '×'));
    node.get = () => ({ start: start.value, end: end.value });
    return node;
  };
  const fill = items => { list.replaceChildren(...items.map(row)); renumber(); };
  fill(bells);
  const toMin = t => { const [a, b] = t.split(':').map(Number); return a * 60 + b; };
  const toTime = m => `${String(Math.floor(m / 60) % 24).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`;
  const first = h('input', { type: 'time', value: bells[0] ? bells[0].start : '08:00' });
  const count = h('input', { type: 'number', min: 1, max: 16, value: bells.length || 7 });
  const length = h('input', { type: 'number', min: 20, max: 120, value: 45 });
  const pause = h('input', { type: 'number', min: 0, max: 60, value: 5 });
  const bigAfter = h('input', { type: 'number', min: 0, max: 15, value: 2 });
  const bigPause = h('input', { type: 'number', min: 0, max: 90, value: 15 });
  const calc = h('button', { type: 'button', class: 'btn secondary small', onclick: () => {
    const len = Number(length.value) || 45;
    let t = toMin(first.value || '08:00');
    const items = [];
    for (let i = 1; i <= Math.min(16, Number(count.value) || 1); i++) {
      items.push({ start: toTime(t), end: toTime(t + len) });
      t += len + (i === Number(bigAfter.value) ? Number(bigPause.value) || 0 : Number(pause.value) || 0);
    }
    fill(items);
  } }, 'Рассчитать');
  const save = h('button', { class: 'btn primary', type: 'button', onclick: async () => {
    save.disabled = true;
    try {
      await api(sPath('/bells'), 'PUT', { bells: [...list.children].map(n => n.get()) });
      toast('Звонки сохранены');
      if (after) after(); else { closeDialog(); refresh(); }
    } catch (e) { toast(e.message, true); save.disabled = false; }
  } }, 'Сохранить звонки');
  openDialog('Звонки', h('div', { class: 'stack sched-wide' },
    h('p', { class: 'hint' }, 'Время уроков школы. Нужно, когда в файле расписания только номера уроков, и для автоматического расписания.'),
    h('div', { class: 'bell-calc' },
      h('label', {}, 'Начало 1-го', first), h('label', {}, 'Уроков', count), h('label', {}, 'Урок, мин', length),
      h('label', {}, 'Перемена, мин', pause), h('label', {}, 'Большая после урока', bigAfter), h('label', {}, 'Большая, мин', bigPause), calc),
    list,
    h('button', { type: 'button', class: 'link-btn', onclick: () => {
      const items = [...list.children].map(n => n.get());
      const last = items[items.length - 1];
      const s = last && last.end ? toMin(last.end) + 5 : 480;
      list.append(row({ start: toTime(s), end: toTime(s + 45) })); renumber();
    } }, '+ ещё урок')), [save]);
}

async function generateScheduleDialog() {
  const [classes, { bells }, { lessons }] = await Promise.all([classesList(), api(sPath('/bells')), api(sPath('/lessons'))]);
  if (!classes.length) { toast('Сначала импортируйте учеников — классы создадутся сами', true); return; }
  const filled = new Set(lessons.map(l => l.class_id));
  const allFilled = filled.size >= classes.length;
  const classBoxes = classes.map(c => h('label', { class: 'day-check' },
    h('input', { type: 'checkbox', value: c.id, checked: allFilled || !filled.has(c.id) }), c.name, filled.has(c.id) ? ' ✓' : ''));
  const boxInputs = () => classBoxes.map(b => b.querySelector('input'));
  const all = h('input', { type: 'checkbox', checked: boxInputs().every(i => i.checked) });
  all.addEventListener('change', () => boxInputs().forEach(i => { i.checked = all.checked; }));
  const dayBoxes = [1, 2, 3, 4, 5, 6].map(d => h('label', { class: 'day-check' }, h('input', { type: 'checkbox', value: d, checked: true }), WEEKDAYS[d]));
  const perDay = h('select', { class: 'auto-width' }, bells.map((b, i) => h('option', { value: i + 1 }, `${i + 1} — до ${b.end}`)));
  perDay.value = String(Math.min(6, bells.length));
  const out = h('div', { class: 'import-out' });
  const body = () => ({
    class_ids: boxInputs().filter(i => i.checked).map(i => Number(i.value)),
    weekdays: dayBoxes.map(b => b.querySelector('input')).filter(i => i.checked).map(i => Number(i.value)),
    lessons_per_day: Number(perDay.value),
  });
  const create = h('button', { class: 'btn primary', type: 'button', disabled: true, onclick: async () => {
    const b = body();
    const replaced = classes.filter(c => b.class_ids.includes(c.id) && filled.has(c.id)).map(c => c.name);
    if (replaced.length && !await confirmDialog(`У классов ${replaced.join(', ')} уже есть расписание — оно будет заменено. Продолжить?`)) return;
    create.disabled = true;
    try {
      const r = await api(sPath('/lessons/generate'), 'POST', { ...b, dry_run: false });
      closeDialog(); toast(`Готово: ${r.classes.length} кл., ${r.total} уроков`); refresh();
    } catch (e) { toast(e.message, true); create.disabled = false; }
  } }, 'Создать расписание');
  let timer = null;
  const preview = () => {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      const b = body();
      if (!b.class_ids.length || !b.weekdays.length) { out.replaceChildren(h('p', { class: 'hint' }, 'Отметьте классы и дни.')); create.disabled = true; return; }
      try {
        const r = await api(sPath('/lessons/generate'), 'POST', { ...b, dry_run: true });
        out.replaceChildren(...scheduleSummary(r).flat().filter(Boolean));
        create.disabled = false;
      } catch (e) { out.replaceChildren(h('div', { class: 'form-error' }, e.message)); create.disabled = true; }
    }, 250);
  };
  [...classBoxes, ...dayBoxes, all].forEach(n => n.addEventListener('change', preview));
  perDay.addEventListener('change', preview);
  openDialog('Автоматическое расписание по звонкам', h('div', { class: 'stack sched-wide' },
    h('p', { class: 'hint' }, 'Каждому классу создаются уроки «Урок 1…N» по звонкам школы. Для AI важны время и камера кабинета — ',
      'названия предметов можно не вводить. Камера подбирается по названию («Кабинет 5-А» → класс 5-А).'),
    h('div', { class: 'bell-line' }, h('span', { class: 'hint' }, 'Звонки: ', bellText(bells)),
      h('button', { type: 'button', class: 'link-btn', onclick: () => bellsDialog(generateScheduleDialog) }, 'Изменить звонки')),
    h('label', { class: 'checkbox-row' }, all, h('span', {}, 'Все классы (✓ — расписание уже есть)')),
    h('div', { class: 'copy-day' }, classBoxes),
    h('div', { class: 'copy-day' }, h('span', {}, 'Учебные дни'), dayBoxes),
    h('div', { class: 'copy-day' }, h('span', {}, 'Уроков в день'), perDay),
    out), [create]);
  preview();
}

const _schedulePage = pages.schedule;
pages.schedule = async () => {
  const node = await _schedulePage();
  if (!state.cache.classId) return node;  // no classes yet: the base page already says what to do
  const [{ lessons }, classes] = await Promise.all([api(sPath('/lessons')), classesList()]);
  const exportLink = h('a', { class: 'btn secondary', href: sPath('/export/schedule.csv'), download: 'raspisanie.csv' }, '⬇ Скачать (Excel)');
  if (!isAdmin()) {
    node.querySelector('.heading .toolbar')?.append(exportLink);
    return node;
  }
  const withLessons = new Set(lessons.map(l => l.class_id)).size;
  const status = withLessons >= classes.length
    ? tag(`расписание есть у всех классов (${classes.length})`, 'good')
    : tag(`расписание есть у ${withLessons} из ${classes.length} классов`, withLessons ? 'warn' : 'bad');
  const fillPanel = panel(h('div', { class: 'panel-title-row' }, h('h2', {}, 'Заполнить расписание'), status),
    h('div', { class: 'sched-actions' },
      h('button', { class: 'sched-card main', type: 'button', onclick: importScheduleDialog },
        h('b', {}, '⬆ Загрузить файл'), h('span', {}, 'Excel / CSV-расписание школы или выгрузка aSc Timetables — все классы сразу')),
      h('button', { class: 'sched-card', type: 'button', onclick: generateScheduleDialog },
        h('b', {}, '⚡ Автоматически'), h('span', {}, 'Уроки по звонкам для всех классов, камеры подберутся сами')),
      h('button', { class: 'sched-card', type: 'button', onclick: () => bellsDialog() },
        h('b', {}, '🔔 Звонки'), h('span', {}, 'Время уроков: начало, длительность, перемены'))),
    h('div', { class: 'row-links' }, exportLink));
  // adding a lesson by hand and copying a day are for small corrections: fold them under the week
  const manual = [...node.children].filter(p => p.querySelector('form.inline-form, .copy-day'));
  manual.forEach(p => p.remove());
  node.insertBefore(fillPanel, node.children[1] || null);
  if (manual.length) node.append(h('details', { class: 'panel manual-edit' }, h('summary', {}, 'Поправить вручную: добавить урок, скопировать день'), manual));
  return node;
};
