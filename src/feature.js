/* Cinematic story pages: cover intro, sideways strip, flipbook, parallax breaks, viewer.
   Scroll never gets hijacked: each pinned section is just taller than the screen, and
   how far you are through it sets the picture. Off for visitors who reduce motion. */
(() => {
  'use strict';
  const root = document.documentElement;
  const motion = root.classList.contains('ft-motion');
  const $ = (s, p = document) => p.querySelector(s);
  const $$ = (s, p = document) => [...p.querySelectorAll(s)];
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  const clamp = (v, a, b) => Math.min(b, Math.max(a, v));
  const SAFE = '#ee6a43';

  /* ------------------------------------------------ cover */
  const hero = $('.ft-hero');
  const heroImg = $('.ft-hero picture img');
  const tl = (el, D, steps) => el.animate(steps.map(([t, p]) => ({ offset: t / D, easing: 'ease-in-out', ...p })), { duration: D });
  const brackets = () => {
    const af = document.createElement('div');
    af.className = 'ft-af';
    af.setAttribute('aria-hidden', 'true');
    af.innerHTML = '<i></i><i></i><i></i><i></i>';
    return af;
  };
  async function intro() {
    const D = 2300;
    const focus = JSON.parse(hero.dataset.focus || '{}');
    const [fx, fy, fs] = (innerWidth / innerHeight < 0.84 ? focus.tall : focus.wide) || [0.5, 0.4, 0.25];
    const vf = document.createElement('div');
    vf.className = 'ft-vf';
    vf.setAttribute('aria-hidden', 'true');
    vf.innerHTML = '<div class="guides"><i></i><i></i><i></i><i></i></div>';
    const af = brackets();
    vf.append(af);
    // Put the brackets on the subject's face, wherever the crop lands on this screen.
    const cw = hero.clientWidth, ch = hero.clientHeight, iw = heroImg.naturalWidth || 3, ih = heroImg.naturalHeight || 2;
    const sc = Math.max(cw / iw, ch / ih), rw = iw * sc, rh = ih * sc, h = fs * rh, w = h * 0.86;
    Object.assign(af.style, { left: (cw - rw) * 0.5 + fx * rw - w / 2 + 'px', top: (ch - rh) * 0.4 + fy * rh - h / 2 + 'px', width: w + 'px', height: h + 'px' });
    const soft = document.createElement('img');
    soft.className = 'soft';
    soft.alt = '';
    soft.src = heroImg.currentSrc || heroImg.src;
    hero.append(soft, vf);
    await Promise.race([soft.decode ? soft.decode().catch(() => {}) : 0, wait(450)]);
    const words = $$('.ft-title .w');
    root.classList.remove('intro-wait');
    heroImg.animate([{ opacity: 0 }, { opacity: 0, offset: 0.97 }, { opacity: 1 }], { duration: 380 });
    tl(soft, D, [[0, { opacity: 0 }], [380, { opacity: 1 }], [640, { opacity: 0.2 }], [820, { opacity: 0.6 }], [980, { opacity: 0.12 }], [1080, { opacity: 0.3 }], [1160, { opacity: 0 }], [D, { opacity: 0 }]]);
    tl($('.guides', vf), D, [[0, { opacity: 0 }], [350, { opacity: 0.45 }], [1180, { opacity: 0.45 }], [1190, { opacity: 0 }], [D, { opacity: 0 }]]);
    tl(af, D, [[0, { opacity: 0, transform: 'scale(1.25)' }], [300, { opacity: 0.9, transform: 'scale(1.06)' }], [640, { opacity: 0.4 }], [820, { opacity: 0.9 }],
      [980, { opacity: 0.45, transform: 'scale(1.02)' }], [1160, { opacity: 1, transform: 'none', color: SAFE }], [1185, { opacity: 1, color: SAFE }], [1190, { opacity: 0 }], [D, { opacity: 0 }]]);
    words.forEach((el, n) => el.animate([{ opacity: 0, transform: 'translateY(-0.3em) scale(0.94)' }, { opacity: 1, transform: 'translateY(0.03em)', offset: 0.6 }, { opacity: 1, transform: 'none' }],
      { duration: 560, delay: 1320 + n * 110, easing: 'cubic-bezier(.2,.7,.3,1.4)', fill: 'backwards' }));
    $('.ft-title p').animate([{ opacity: 0 }, { opacity: 1 }], { duration: 600, delay: 1500 + words.length * 110, fill: 'backwards' });
    const blink = document.createElement('div');
    blink.className = 'shutter-blink';
    document.body.append(blink);
    blink.animate([{ opacity: 0 }, { opacity: 0, offset: 1150 / D }, { opacity: 0.94, offset: 1200 / D }, { opacity: 0.94, offset: 1260 / D }, { opacity: 0, offset: 1440 / D }, { opacity: 0 }], { duration: D });
    await wait(D + 60);
    vf.remove(); soft.remove(); blink.remove();
  }
  if (motion) {
    let started = false;
    const go = () => { if (started) return; started = true; if (scrollY < 120) intro(); else root.classList.remove('intro-wait'); };
    if (heroImg.complete && heroImg.naturalWidth) go();
    else {
      heroImg.addEventListener('load', go, { once: true });
      heroImg.addEventListener('error', () => root.classList.remove('intro-wait'), { once: true });
      setTimeout(() => { if (!started) { started = true; root.classList.remove('intro-wait'); } }, 2500);
    }
  }

  /* ------------------------------------------------ grids: justified rows */
  function lay(grid) {
    const cs = getComputedStyle(grid);
    const width = Math.floor(grid.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight));
    if (width < 40) return;
    const gap = parseFloat(cs.columnGap) || 0;
    const target = width < 520 ? 230 : width < 900 ? 300 : width < 1500 ? 430 : 520;
    // Split the photos into rows whose heights are as close to the target as possible.
    const items = $$('.ph', grid).map((el) => ({ el, a: parseFloat(el.style.getPropertyValue('--r')) }));
    const n = items.length, best = [0], from = [0];
    for (let j = 1; j <= n; j++) {
      best[j] = Infinity;
      for (let i = j - 1, sum = 0; i >= 0; i--) {
        sum += items[i].a;
        const h = (width - gap * (j - i - 1)) / sum;
        const cost = best[i] + Math.log(h / target) ** 2 * (j - i);
        if (cost < best[j]) { best[j] = cost; from[j] = i; }
        if (h < target * 0.4) break;
      }
    }
    for (let j = n; j > 0; j = from[j]) {
      const row = items.slice(from[j], j);
      const h = (width - gap * (row.length - 1)) / row.reduce((t, r) => t + r.a, 0);
      let left = width - gap * (row.length - 1);
      row.forEach((r, i) => {
        const w = i === row.length - 1 ? left : Math.round(r.a * h);
        left -= w;
        r.el.style.width = w + 'px';
        r.el.style.height = Math.round(h) + 'px';
      });
    }
    grid.classList.add('is-laid');
  }
  const grids = $$('.ft-grid');

  /* ------------------------------------------------ scroll */
  const strips = [], flips = [], breaks = [];
  function setup() {
    grids.forEach(lay);
    if (!motion) return;
    for (const s of strips) {
      s.run = Math.max(0, s.track.scrollWidth - innerWidth);
      s.el.style.height = 'calc(100svh + ' + Math.round(s.run) + 'px)';
    }
    paint();
  }
  if (motion) {
    for (const el of $$('.ft-strip')) { el.classList.add('is-pinned'); strips.push({ el, track: $('.ft-track', el), run: 0 }); }
    for (const el of $$('.ft-flip')) {
      el.classList.add('is-pinned');
      const box = $('.ft-frames', el), shut = document.createElement('div'), af = brackets();
      shut.className = 'ft-shut';
      box.append(af, shut);
      flips.push({ el, frames: $$('.ph', el), shut, af, count: $('.ft-count', el), times: JSON.parse(el.dataset.times || '[]'), at: -1 });
    }
    for (const el of $$('.ft-full')) breaks.push({ el, img: $('img', el) });
  }
  function paint() {
    const vh = innerHeight;
    for (const s of strips) {
      const r = s.el.getBoundingClientRect();
      if (r.bottom < -50 || r.top > vh + 50) continue;
      s.track.style.transform = 'translate3d(' + -clamp(-r.top, 0, s.run).toFixed(1) + 'px,0,0)';
    }
    for (const f of flips) {
      const r = f.el.getBoundingClientRect();
      if (r.bottom < -50 || r.top > vh + 50) { if (f.at < 0) turn(f, 0); continue; }
      const p = clamp(-r.top / (r.height - vh), 0, 0.9999);
      turn(f, Math.floor(p * f.frames.length));
    }
    for (const b of breaks) {
      const r = b.el.getBoundingClientRect();
      if (r.bottom < -50 || r.top > vh + 50) continue;
      const p = clamp((vh - r.top) / (vh + r.height), 0, 1);
      b.img.style.transform = 'translate3d(0,' + ((p - 0.5) * 9).toFixed(2) + '%,0) scale(1.1)';
    }
  }
  function turn(f, i) {
    if (i === f.at) return;
    const first = f.at < 0;
    f.at = i;
    f.frames.forEach((el, n) => { el.classList.toggle('on', n === i); el.tabIndex = n === i ? 0 : -1; });
    if (f.count) f.count.textContent = f.times[i] || '';
    if (first) return;
    f.shut.animate([{ opacity: 0.95 }, { opacity: 0.95, offset: 0.25 }, { opacity: 0 }], { duration: 240, easing: 'ease-out' });
    f.af.animate([{ opacity: 0, transform: 'scale(1.1)' }, { opacity: 0.9, transform: 'scale(1.03)', offset: 0.35 }, { opacity: 1, transform: 'none', color: SAFE, offset: 0.6 }, { opacity: 0, color: SAFE }], { duration: 900, easing: 'ease-out' });
  }
  let frame = 0;
  addEventListener('scroll', () => { if (motion && !frame) frame = requestAnimationFrame(() => { frame = 0; paint(); }); }, { passive: true });
  let lastW = 0;
  addEventListener('resize', () => { if (innerWidth !== lastW) { lastW = innerWidth; setup(); } });
  lastW = innerWidth;
  setup();
  addEventListener('load', setup);
  // Focusing a photo in the pinned strip with the keyboard brings it on screen.
  for (const s of strips) s.track.addEventListener('focusin', (e) => {
    const a = e.target.closest('.ph');
    if (!a || !a.matches(':focus-visible')) return;
    $('.ft-pin', s.el).scrollLeft = 0;
    const want = clamp(a.offsetLeft - innerWidth / 2 + a.offsetWidth / 2, 0, s.run);
    scrollTo({ top: s.el.getBoundingClientRect().top + scrollY + want, behavior: 'instant' });
  });

  /* ------------------------------------------------ viewer */
  const links = $$('a.ph');
  const V = $('#viewer'), big = $('#ftv-img'), count = $('#ftv-count'), set = $('#ftv-set');
  let at = 0, opener = null;
  function show(i) {
    at = (i + links.length) % links.length;
    const a = links[at], small = $('img', a);
    big.src = small.currentSrc || small.src;
    big.alt = small.alt;
    const full = new Image(), mine = at;
    full.src = a.href;
    full.decode().catch(() => {}).then(() => { if (mine === at && V.open) big.src = a.href; });
    count.textContent = (at + 1) + ' of ' + links.length;
    set.replaceChildren(...JSON.parse(a.dataset.x || '[]').map(([k, v]) => {
      const row = document.createElement('div'), dt = document.createElement('dt'), dd = document.createElement('dd');
      row.className = 'lb-set'; dt.textContent = k; dd.textContent = v;
      row.append(dt, dd);
      return row;
    }));
    new Image().src = links[(at + 1) % links.length].href;
  }
  document.addEventListener('click', (e) => {
    const a = e.target.closest('a.ph');
    if (!a || !V.showModal || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    opener = a;
    V.showModal();
    root.classList.add('lb-open');
    show(links.indexOf(a));
  });
  $('#ftv-close').addEventListener('click', () => V.close());
  $('#ftv-prev').addEventListener('click', () => show(at - 1));
  $('#ftv-next').addEventListener('click', () => show(at + 1));
  V.addEventListener('close', () => { root.classList.remove('lb-open'); big.removeAttribute('src'); if (opener) opener.focus({ preventScroll: true }); });
  V.addEventListener('keydown', (e) => { if (e.key === 'ArrowRight') show(at + 1); if (e.key === 'ArrowLeft') show(at - 1); });
  let x0 = null, y0 = 0;
  const stage = $('#ftv-stage');
  stage.addEventListener('touchstart', (e) => { x0 = e.touches.length === 1 ? e.touches[0].clientX : null; y0 = e.touches[0].clientY; }, { passive: true });
  stage.addEventListener('touchend', (e) => {
    if (x0 === null || e.touches.length) return;
    const dx = e.changedTouches[0].clientX - x0, dy = e.changedTouches[0].clientY - y0;
    x0 = null;
    if (Math.abs(dx) > 45 && Math.abs(dx) > Math.abs(dy)) show(at + (dx < 0 ? 1 : -1));
    else if (dy > 90) V.close();
  }, { passive: true });
  stage.addEventListener('click', (e) => { if (e.target === stage) V.close(); });
})();
