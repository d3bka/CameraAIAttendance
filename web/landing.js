'use strict';
/* CameraAI landing. The page reads fine without this script: it only animates ready blocks and sends the form. */

// Old invite links pointed at /#invite=…; the cabinet now lives at /app. A hash that is not a landing section
// (invite, cabinet pages) belongs to the cabinet.
(() => {
  const hash = location.hash.slice(1);
  if (hash && !document.getElementById(decodeURIComponent(hash))) location.replace('/app' + location.hash);
})();

const still = matchMedia('(prefers-reduced-motion: reduce)').matches;
const $ = (s) => document.querySelector(s), clamp = (x) => Math.min(1, Math.max(0, x));
const seen = (el, fn, part = 0.35) => new IntersectionObserver((e, o) => { if (e[0].isIntersecting) { o.disconnect(); fn(); } }, { threshold: part }).observe(el);
const pause = (ms) => new Promise((r) => setTimeout(r, ms));

document.addEventListener('DOMContentLoaded', () => {
  // Signed-in visitors see a link to their cabinet.
  fetch('/api/me', { credentials: 'same-origin' }).then((r) => (r.ok ? r.json() : {})).then((me) => {
    if (me && me.user) for (const id of ['login-link', 'foot-login']) { const a = document.getElementById(id); if (a) a.textContent = 'Открыть кабинет'; }
  }).catch(() => {});

  // Paper roll call: 30 pupils, a hand ticks them one by one while the hours lost grow with the scroll.
  const ticks = $('#ticks'), marks = [];
  for (let i = 0; i < 30; i++) { const m = document.createElement('i'); m.textContent = [4, 11, 23].includes(i) ? 'н' : '✓'; if ([4, 11, 23].includes(i)) m.className = 'no'; ticks.append(m); marks.push(m); }
  if (still) { marks.forEach((m) => m.classList.add('on')); } else {
    const year = $('.year'), flip = $('.flip'), hours = $('#hours');
    const scroll = () => {
      const h = innerHeight, p = clamp(-year.getBoundingClientRect().top / (1.4 * h));
      hours.textContent = Math.round(p * 85);
      marks.forEach((m, i) => m.classList.toggle('on', i < p * 30));
      const c = clamp(-flip.getBoundingClientRect().top / (0.9 * h));
      const st = flip.querySelector('.stick'); st.style.setProperty('--c', c * c * 120 + '%'); st.style.setProperty('--o', clamp((c - 0.45) * 4));
    };
    let wait; addEventListener('scroll', () => { wait ??= requestAnimationFrame(() => { wait = null; scroll(); }); }, { passive: true });
    addEventListener('resize', scroll); scroll();

    // Lesson facts fill in like a fresh mark.
    const facts = [...document.querySelectorAll('.facts dd')], texts = facts.map((f) => f.textContent);
    facts.forEach((f) => { f.textContent = '…'; });
    seen($('.facts'), () => facts.forEach((f, i) => setTimeout(() => {
      f.textContent = texts[i]; f.parentNode.classList.add('on'); setTimeout(() => f.parentNode.classList.remove('on'), 60);
    }, 500 + i * 900)), 0.6);

    // Telegram: notices arrive one by one.
    const phone = $('#phone'), say = [...phone.querySelectorAll('.msgs p')];
    phone.classList.add('play');
    seen(phone, async () => { for (const p of say) { await pause(700); p.classList.add('in'); await pause(600 + p.textContent.length * 14); } });

    // Gate: staff walk in, in order of arrival.
    const gate = $('#gate'), rows = [...gate.querySelectorAll('p:not(.gh)')];
    gate.classList.add('wait');
    seen(gate, () => { gate.classList.remove('wait'); rows.forEach((r, i) => { r.style.transitionDelay = i * 0.35 + 's'; }); }, 0.5);
  }

  // Application form -> POST /api/applications (lands in the superadmin's «Заявки» and Telegram).
  const form = $('#apply-form'), msg = $('#form-msg');
  form.addEventListener('input', (e) => e.target.classList.remove('bad'));
  form.addEventListener('submit', async (e) => {
    e.preventDefault(); msg.textContent = '';
    const bad = [...form.querySelectorAll('input[required]')].filter((el) => !el.value.trim());
    bad.forEach((el) => el.classList.add('bad'));
    if (bad.length) { msg.textContent = 'Заполните организацию, имя и телефон.'; bad[0].focus(); return; }
    const data = {}; for (const el of form.elements) if (el.name) data[el.name] = el.value.trim();
    const button = form.querySelector('button'); button.disabled = true; button.textContent = 'Отправляем…';
    try {
      const r = await fetch('/api/applications', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) });
      const body = await r.json().catch(() => ({}));
      if (r.status === 429) throw Error('Слишком много заявок с этого адреса. Попробуйте через час.');
      if (!r.ok) throw Error(body.error || 'Не удалось отправить заявку. Попробуйте ещё раз.');
      const h = document.createElement('p'); h.className = 'ok-msg'; h.tabIndex = -1; h.setAttribute('role', 'status'); h.textContent = 'Заявка отправлена!';
      const p = document.createElement('p'); p.textContent = 'Свяжемся с вами в ближайшее время и договоримся о бесплатном тесте на ваших камерах.';
      form.replaceChildren(h, p); h.focus();
    } catch (err) {
      msg.textContent = err instanceof TypeError ? 'Нет связи с сервером. Попробуйте ещё раз.' : err.message;
      button.disabled = false; button.textContent = 'Отправить заявку';
    }
  });
});
