'use strict';
/* CameraAI landing: invite redirect, scroll reveal, hero tilt, spotlight, Telegram chat animation, application form. */

// Old invite links pointed at /#invite=… — the cabinet now lives at /app. Any hash that is not a landing
// section (invite, cabinet pages) belongs to the cabinet.
(() => {
  const hash = location.hash.slice(1);
  if (hash && !document.getElementById(decodeURIComponent(hash))) location.replace('/app' + location.hash);
})();

const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

document.addEventListener('DOMContentLoaded', () => {
  // nav background after scrolling
  const nav = document.querySelector('.nav');
  const onScroll = () => nav.classList.toggle('scrolled', window.scrollY > 24);
  onScroll();
  window.addEventListener('scroll', onScroll, { passive: true });

  // signed-in visitors go straight to their cabinet
  fetch('/api/me', { credentials: 'same-origin' }).then(r => (r.ok ? r.json() : {})).then(me => {
    if (!me || !me.user) return;
    for (const id of ['login-link', 'foot-login']) {
      const a = document.getElementById(id);
      if (a) a.textContent = id === 'login-link' ? 'Открыть кабинет' : 'Открыть кабинет →';
    }
  }).catch(() => {});

  // marquee: duplicate the items so the loop is seamless
  const track = document.getElementById('track');
  if (track) track.append(...[...track.children].map(n => n.cloneNode(true)));

  // reveal on scroll + counters
  const counters = new WeakSet();
  const countUp = el => {
    if (counters.has(el)) return;
    counters.add(el);
    const target = Number(el.dataset.count);
    const t0 = performance.now();
    const tick = t => {
      const k = Math.min(1, (t - t0) / 1400);
      el.textContent = String(Math.round(target * (1 - Math.pow(1 - k, 3))));
      if (k < 1) requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
  };
  const io = new IntersectionObserver(entries => {
    for (const e of entries) {
      if (!e.isIntersecting) continue;
      e.target.classList.add('in');
      e.target.querySelectorAll('[data-count]').forEach(countUp);
      io.unobserve(e.target);
    }
  }, { threshold: 0.12, rootMargin: '0px 0px -40px 0px' });
  document.querySelectorAll('.reveal').forEach(el => io.observe(el));

  // hero 3D tilt follows the pointer
  const tilt = document.getElementById('tilt');
  if (tilt && !reduced && window.matchMedia('(hover: hover) and (min-width: 641px)').matches) {
    window.addEventListener('pointermove', e => {
      const x = e.clientX / window.innerWidth - 0.5, y = e.clientY / window.innerHeight - 0.5;
      tilt.style.setProperty('--ry', (-12 + x * 10).toFixed(2) + 'deg');
      tilt.style.setProperty('--rx', (6 - y * 8).toFixed(2) + 'deg');
    }, { passive: true });
  }

  // spotlight under the cursor on cards
  document.querySelectorAll('.spot').forEach(el => el.addEventListener('pointermove', e => {
    const r = el.getBoundingClientRect();
    el.style.setProperty('--mx', (e.clientX - r.left) + 'px');
    el.style.setProperty('--my', (e.clientY - r.top) + 'px');
  }));

  // Telegram chat: messages arrive one by one with a typing indicator, then loop
  const phone = document.getElementById('phone');
  const chat = document.getElementById('chat');
  if (phone && chat && !reduced) {
    const msgs = [...chat.querySelectorAll('.msg')];
    const typing = document.createElement('div');
    typing.className = 'typing';
    for (let i = 0; i < 3; i++) typing.appendChild(document.createElement('i'));
    phone.classList.add('anim');
    let i = 0, timer = null;
    const step = () => {
      if (i >= msgs.length) {
        timer = setTimeout(() => { msgs.forEach(m => m.classList.remove('show')); i = 0; step(); }, 4500);
        return;
      }
      chat.appendChild(typing);
      timer = setTimeout(() => {
        typing.remove();
        chat.appendChild(msgs[i]);
        msgs[i].classList.add('show');
        // keep the newest messages in view: drop the oldest when more than three are shown
        const shown = msgs.filter(m => m.classList.contains('show'));
        if (shown.length > 3) shown[0].classList.remove('show');
        i += 1;
        timer = setTimeout(step, 1300);
      }, 900);
    };
    new IntersectionObserver((entries, obs) => {
      if (entries.some(e => e.isIntersecting)) { obs.disconnect(); step(); }
    }, { threshold: 0.3 }).observe(phone);
    window.addEventListener('pagehide', () => clearTimeout(timer));
  }

  // application form -> POST /api/applications (lands in the superadmin's «Заявки» + Telegram notice)
  const form = document.getElementById('apply-form');
  const msg = document.getElementById('form-msg');
  if (!form) return;
  form.addEventListener('submit', async e => {
    e.preventDefault();
    msg.className = 'form-msg full';
    msg.textContent = '';
    let firstBad = null;
    for (const el of form.querySelectorAll('input[required]')) {
      const bad = !el.value.trim();
      el.classList.toggle('bad', bad);
      if (bad && !firstBad) firstBad = el;
    }
    if (firstBad) {
      msg.className = 'form-msg full err';
      msg.textContent = 'Заполните отмеченные поля.';
      firstBad.focus();
      return;
    }
    const data = {};
    for (const el of form.elements) if (el.name) data[el.name] = el.value.trim();
    const button = form.querySelector('button[type=submit]');
    button.disabled = true;
    button.textContent = 'Отправляю…';
    try {
      const r = await fetch('/api/applications', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
      });
      let body = {};
      try { body = await r.json(); } catch { /* empty */ }
      if (r.status === 429) throw new Error('Слишком много заявок с этого адреса. Попробуйте через час.');
      if (!r.ok) throw new Error(body.error || 'Не удалось отправить заявку. Попробуйте ещё раз.');
      const done = document.createElement('div');
      done.className = 'done';
      const check = document.createElement('div'); check.className = 'check'; check.textContent = '✓';
      const h = document.createElement('h3'); h.textContent = 'Заявка отправлена!';
      const p = document.createElement('p'); p.textContent = 'Мы свяжемся с вами в ближайшее время и договоримся о бесплатном тесте на ваших камерах.';
      done.append(check, h, p);
      form.replaceChildren(done);
    } catch (err) {
      msg.className = 'form-msg full err';
      msg.textContent = err.message;
      button.disabled = false;
      button.textContent = 'Отправить заявку';
    }
  });
  form.addEventListener('input', e => e.target.classList.remove('bad'));
});
