/* QuadLoom project page. No dependencies. */
(() => {
  'use strict';

  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));
  const clamp = (v, a = 0, b = 1) => Math.min(b, Math.max(a, v));
  const lerp = (a, b, t) => a + (b - a) * t;
  const smooth = (a, b, v) => { const t = clamp((v - a) / (b - a)); return t * t * (3 - 2 * t); };
  const easeOut = t => 1 - Math.pow(1 - t, 3);
  const easeInOut = t => (t < .5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2);
  const reduceMotion = matchMedia('(prefers-reduced-motion: reduce)').matches;
  const SVG = 'http://www.w3.org/2000/svg';
  const svg = (name, attrs = {}, parent) => {
    const el = document.createElementNS(SVG, name);
    for (const k in attrs) el.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(el);
    return el;
  };

  /* Run cb(entry) the first time el scrolls into view. */
  const onEnter = (el, cb, opts = {}) => {
    if (!el) return;
    const io = new IntersectionObserver(entries => {
      for (const e of entries) if (e.isIntersecting) { io.unobserve(e.target); cb(e.target); }
    }, { rootMargin: opts.margin || '0px 0px -12% 0px', threshold: opts.threshold || 0 });
    io.observe(el);
  };
  /* Track whether el is on screen. */
  const watch = (el, cb, margin = '80px') => {
    const io = new IntersectionObserver(es => es.forEach(e => cb(e.isIntersecting)), { rootMargin: margin });
    io.observe(el);
  };

  /* ───────────── Reveals ───────────── */
  function initReveals() {
    $$('.hero__title span').forEach((s, i) => s.style.setProperty('--i', i));
    $$('[data-stagger]').forEach(group => {
      Array.from(group.children).forEach((c, i) => c.style.setProperty('--i', i));
      onEnter(group, el => el.classList.add('in'));
    });
    $$('[data-reveal]').forEach(el => onEnter(el, t => t.classList.add('in')));
  }

  /* ───────────── Nav, scroll thread, scrollspy ───────────── */
  function initChrome() {
    const nav = $('.nav');
    const thread = $('.thread span');
    let ticking = false;
    const update = () => {
      ticking = false;
      const y = window.scrollY;
      nav.classList.toggle('is-stuck', y > 40);
      const max = document.documentElement.scrollHeight - innerHeight;
      thread.style.setProperty('--p', max > 0 ? clamp(y / max).toFixed(4) : 0);
    };
    addEventListener('scroll', () => { if (!ticking) { ticking = true; requestAnimationFrame(update); } }, { passive: true });
    addEventListener('resize', update);
    update();

    const map = { overview: 'overview', 'edge-flow': 'overview', method: 'method', round: 'method', process: 'method', results: 'results', start: 'start', cite: 'start' };
    const links = new Map($$('.nav__links a').map(a => [a.getAttribute('href').slice(1), a]));
    const spy = new IntersectionObserver(entries => {
      for (const e of entries) {
        if (!e.isIntersecting) continue;
        const key = map[e.target.id];
        links.forEach((a, id) => a.classList.toggle('is-here', id === key));
      }
    }, { rootMargin: '-45% 0px -50% 0px' });
    Object.keys(map).forEach(id => { const s = document.getElementById(id); if (s) spy.observe(s); });
    const top = new IntersectionObserver(es => es.forEach(e => { if (e.isIntersecting) links.forEach(a => a.classList.remove('is-here')); }), { rootMargin: '-45% 0px -50% 0px' });
    top.observe($('.hero'));
  }

  /* ───────────── Cursor spotlight on cards ───────────── */
  function initSpot() {
    if (matchMedia('(hover: none)').matches) return;
    $$('[data-spot]').forEach(el => {
      el.addEventListener('pointermove', e => {
        const r = el.getBoundingClientRect();
        el.style.setProperty('--mx', (e.clientX - r.left).toFixed(1) + 'px');
        el.style.setProperty('--my', (e.clientY - r.top).toFixed(1) + 'px');
      });
    });
  }

  /* ───────────── Statement: words light up as you scroll ───────────── */
  function initStatement() {
    const el = $('[data-words]');
    if (!el) return;
    const words = [];
    const wrap = node => {
      Array.from(node.childNodes).forEach(n => {
        if (n.nodeType === 3) {
          const frag = document.createDocumentFragment();
          n.textContent.split(/(\s+)/).forEach(part => {
            if (!part) return;
            if (/^\s+$/.test(part)) { frag.appendChild(document.createTextNode(' ')); return; }
            const s = document.createElement('span');
            s.className = 'w'; s.textContent = part;
            words.push(s); frag.appendChild(s);
          });
          n.replaceWith(frag);
        } else if (n.nodeType === 1) wrap(n);
      });
    };
    wrap(el);
    if (reduceMotion) { words.forEach(w => w.classList.add('on')); return; }
    let lit = -1, ticking = false;
    const update = () => {
      ticking = false;
      const r = el.getBoundingClientRect();
      const vh = innerHeight;
      const p = clamp((vh * .86 - r.top) / (r.height + vh * .34));
      const n = Math.round(p * words.length);
      if (n === lit) return;
      lit = n;
      words.forEach((w, i) => w.classList.toggle('on', i < n));
    };
    addEventListener('scroll', () => { if (!ticking) { ticking = true; requestAnimationFrame(update); } }, { passive: true });
    addEventListener('resize', update);
    update();
  }

  /* ───────────── Hero: a band of quads woven around the title ─────────────
     A ring of U x V quads seen in perspective. A build front travels around it:
     the middle loop leads, rows are extruded outward behind it, and the oldest
     quads dissolve before the front comes round again. */
  function initLoom() {
    const canvas = $('.hero__loom');
    const hero = $('.hero'), copy = $('.hero__copy'), film = $('.film');
    const title = $('.hero__title'), tag = $('.hero__tag');
    if (!canvas || !copy || !title || !tag) return;
    const ctx = canvas.getContext('2d');

    const U = 136, V = 4;            // columns around, rows across
    const D = 3.3;                   // camera distance, in ring radii
    let BAND = .098;                 // half width of the band, in ring radii (set in layout)
    const LAP = 24;                  // seconds per lap of the build front
    const LIFE = .93 * U, FADE = .1 * U, LAG = 3.2;
    const STAGE_LOOP = [4, 2, 0, 2, 4];   // build order of the loop lines j = 0..4
    const STAGE_SPOKE = [3, 1, 1, 3];     // spokes between loop j and j + 1
    const COOL = [213, 222, 236], HOT = [248, 205, 146];
    const NA = 14, NH = 5;                // alpha and heat buckets

    let W = 0, H = 0, dpr = 1;
    let cx = 0, cy = 0, R = 0, tilt = .45;
    let roll = 0, rollT = 0, lean = 0, leanT = 0;
    let visible = true, raf = 0, t0 = performance.now(), fade = 0;

    const px = new Float32Array((U + 1) * (V + 1));
    const py = new Float32Array((U + 1) * (V + 1));
    const pn = new Float32Array((U + 1) * (V + 1)); // nearness 0..1
    const buckets = Array.from({ length: NA * NH * 2 }, () => []);
    const styles = [];
    for (let h = 0; h < NH; h++) for (let a = 0; a < NA; a++) {
      const k = h / (NH - 1), al = (a + 1) / NA;
      const c = COOL.map((v, i) => Math.round(lerp(v, HOT[i], k)));
      styles.push(`rgba(${c[0]},${c[1]},${c[2]},${al.toFixed(3)})`);
    }

    function layout() {
      const hr = hero.getBoundingClientRect();
      const cr = copy.getBoundingClientRect();
      const fr = film.getBoundingClientRect();
      W = hr.width;
      H = Math.min(hr.height, fr.top - hr.top + fr.height * .5);
      dpr = Math.min(window.devicePixelRatio || 1, 2);
      while (W * H * dpr * dpr > 4.6e6 && dpr > 1) dpr -= .25;
      canvas.style.height = H + 'px';
      canvas.width = Math.round(W * dpr);
      canvas.height = Math.round(H * dpr);

      // Fit the hole of the ring around the text block. On a phone the block is too tall for that,
      // so the ring goes around the title and its tag line only and the rest sits below it.
      const narrow = W < 720;
      const top = (narrow ? title.getBoundingClientRect() : cr).top - hr.top;
      const bottom = (narrow ? tag.getBoundingClientRect() : cr).bottom - hr.top;
      R = narrow ? Math.max(W * .7, 250) : Math.min(W * .425, 690);
      BAND = narrow ? .084 : .098;
      const padT = narrow ? 26 : 46, padB = narrow ? 30 : 52;
      const need = bottom - top + padT + padB;
      const span = a => {
        const s = Math.sin(a), c = Math.cos(a), inner = 1 - BAND * 1.35;
        return R * inner * s * (D / (D - inner * c) + D / (D + inner * c));
      };
      let lo = .12, hi = 1.16;
      for (let i = 0; i < 24; i++) { const mid = (lo + hi) / 2; if (span(mid) < need) lo = mid; else hi = mid; }
      tilt = (lo + hi) / 2;
      const inner = 1 - BAND * 1.35;
      const back = R * inner * Math.sin(tilt) * D / (D + inner * Math.cos(tilt));
      cx = W / 2;
      cy = top - padT + back;
    }

    function project(t) {
      const ct = Math.cos(tilt + lean), st = Math.sin(tilt + lean);
      const cr = Math.cos(roll), sr = Math.sin(roll);
      const spin = t * .012;
      for (let i = 0; i <= U; i++) {
        const th = (i / U) * Math.PI * 2 + spin;
        const s = Math.sin(th), c = Math.cos(th);
        const phi = .2 + .52 * Math.sin(2 * th - t * .21) + .16 * Math.sin(3 * th + t * .13);
        const lift = .034 * Math.sin(3 * th + t * .27);
        const cp = Math.cos(phi), sp = Math.sin(phi);
        for (let j = 0; j <= V; j++) {
          const v = (j / V) * 2 - 1;
          const rad = 1 + v * BAND * cp;
          let x = s * rad, y = lift + v * BAND * sp, z = c * rad;
          const y2 = y * ct - z * st, z2 = y * st + z * ct;       // tilt about x
          const x3 = x * cr - y2 * sr, y3 = x * sr + y2 * cr;     // roll about z
          const k = D / (D - z2);
          const n = i * (V + 1) + j;
          px[n] = cx + x3 * R * k;
          py[n] = cy - y3 * R * k;
          pn[n] = clamp((z2 + 1.05) / 2.1);
        }
      }
    }

    function seg(x0, y0, x1, y1, alpha, heat, near) {
      if (alpha <= .012) return;
      const a = Math.min(NA - 1, Math.floor(alpha * NA));
      const h = Math.min(NH - 1, Math.round(heat * (NH - 1)));
      buckets[(near > .62 ? NA * NH : 0) + h * NA + a].push(x0, y0, x1, y1);
    }

    function draw(now) {
      const t = (now - t0) / 1000;
      fade = reduceMotion ? 1 : clamp(fade + .012);
      roll = lerp(roll, rollT, .04);
      lean = lerp(lean, leanT, .04);
      project(reduceMotion ? 8 : t);

      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, W, H);
      for (const b of buckets) b.length = 0;

      const scrollFade = 1 - clamp(scrollY / (H * .85)) * .75;
      const F = reduceMotion ? U * .42 : ((t / LAP) * U + U * .86) % U;
      const env = e => (e < 0 ? 0 : clamp(e / 1.2) * (1 - smooth(LIFE - FADE, LIFE, e)));
      const heatOf = e => 1 - smooth(1.5, 16, e);
      const depth = n => .2 + .78 * Math.pow(n, 1.35);
      const heads = [];

      for (let i = 0; i < U; i++) {
        const age = (F - i + U) % U;
        const a0 = i * (V + 1), a1 = (i + 1) * (V + 1);
        // loop lines
        for (let j = 0; j <= V; j++) {
          const e = age - STAGE_LOOP[j] * LAG;
          const en = env(e);
          if (en <= 0) continue;
          const n = (pn[a0 + j] + pn[a1 + j]) / 2;
          const f = clamp(e);
          const x0 = px[a0 + j], y0 = py[a0 + j];
          const x1 = lerp(x0, px[a1 + j], f), y1 = lerp(y0, py[a1 + j], f);
          const h = heatOf(e);
          seg(x0, y0, x1, y1, depth(n) * en * (1 + .5 * h) * fade * scrollFade, h, n);
          if (e < 1) heads.push(x1, y1, n, j === V / 2 ? 1 : .55);
        }
        // spokes, grown outward from the middle loop
        for (let j = 0; j < V; j++) {
          const e = age - STAGE_SPOKE[j] * LAG;
          const en = env(e);
          if (en <= 0) continue;
          const from = j < V / 2 ? j + 1 : j, to = j < V / 2 ? j : j + 1;
          const n = (pn[a0 + from] + pn[a0 + to]) / 2;
          const f = clamp(e / 1.6);
          const x0 = px[a0 + from], y0 = py[a0 + from];
          const h = heatOf(e);
          seg(x0, y0, lerp(x0, px[a0 + to], f), lerp(y0, py[a0 + to], f), depth(n) * en * (1 + .5 * h) * .86 * fade * scrollFade, h, n);
        }
      }

      // the plan: a dotted guide where the middle loop will go
      ctx.fillStyle = `rgba(213,222,236,${(.5 * fade * scrollFade).toFixed(3)})`;
      for (let i = 0; i < U; i += 2) {
        const n = i * (V + 1) + V / 2;
        const age = (F - i + U) % U;
        if (age < LIFE - FADE * .4) continue;
        ctx.globalAlpha = .2 + .6 * pn[n];
        ctx.fillRect(px[n] - .7, py[n] - .7, 1.4, 1.4);
      }
      ctx.globalAlpha = 1;

      // strokes, cool first, then a soft bloom under the hot ones
      ctx.lineCap = 'round';
      for (let w = 0; w < 2; w++) {
        ctx.lineWidth = w ? 1.5 : 1;
        for (let s = 0; s < NA * NH; s++) {
          const b = buckets[w * NA * NH + s];
          if (!b.length) continue;
          ctx.strokeStyle = styles[s];
          ctx.beginPath();
          for (let k = 0; k < b.length; k += 4) { ctx.moveTo(b[k], b[k + 1]); ctx.lineTo(b[k + 2], b[k + 3]); }
          ctx.stroke();
        }
      }
      ctx.globalCompositeOperation = 'lighter';
      for (let w = 0; w < 2; w++) {
        ctx.lineWidth = w ? 7 : 4.5;
        for (let h = 2; h < NH; h++) for (let a = 0; a < NA; a++) {
          const b = buckets[w * NA * NH + h * NA + a];
          if (!b.length) continue;
          ctx.strokeStyle = `rgba(246,190,120,${(.055 * (h / (NH - 1)) * ((a + 1) / NA) + .012).toFixed(3)})`;
          ctx.beginPath();
          for (let k = 0; k < b.length; k += 4) { ctx.moveTo(b[k], b[k + 1]); ctx.lineTo(b[k + 2], b[k + 3]); }
          ctx.stroke();
        }
      }

      // vertices on the near side
      for (let i = 0; i < U; i++) {
        const age = (F - i + U) % U;
        for (let j = 0; j <= V; j++) {
          const n = i * (V + 1) + j;
          if (pn[n] < .5) continue;
          const e = age - STAGE_LOOP[j] * LAG;
          const en = env(e);
          if (en <= 0) continue;
          const h = heatOf(e);
          const al = (pn[n] - .5) * 1.5 * en * fade * scrollFade;
          const size = 1.1 + pn[n] * 1.1 + h * .9;
          ctx.fillStyle = h > .3 ? `rgba(250,214,160,${Math.min(1, al * 1.4).toFixed(3)})` : `rgba(226,233,244,${(al * .75).toFixed(3)})`;
          ctx.fillRect(px[n] - size / 2, py[n] - size / 2, size, size);
        }
      }

      // the needles at the build front
      for (let k = 0; k < heads.length; k += 4) {
        const x = heads[k], y = heads[k + 1], n = heads[k + 2], lead = heads[k + 3];
        const r = (10 + 26 * n) * lead;
        const g = ctx.createRadialGradient(x, y, 0, x, y, r);
        g.addColorStop(0, `rgba(255,226,180,${(.85 * fade * scrollFade * (.35 + .65 * n)).toFixed(3)})`);
        g.addColorStop(.18, `rgba(246,190,120,${(.4 * fade * scrollFade * (.35 + .65 * n)).toFixed(3)})`);
        g.addColorStop(1, 'rgba(246,190,120,0)');
        ctx.fillStyle = g;
        ctx.beginPath(); ctx.arc(x, y, r, 0, Math.PI * 2); ctx.fill();
      }
      ctx.globalCompositeOperation = 'source-over';
    }

    const loop = now => { draw(now); if (visible && !reduceMotion) raf = requestAnimationFrame(loop); };
    const start = () => { cancelAnimationFrame(raf); raf = requestAnimationFrame(loop); };

    layout();
    start();
    watch(canvas, v => { visible = v; if (v) start(); }, '0px');
    let rz = 0;
    const relayout = () => { layout(); if (reduceMotion || !visible) requestAnimationFrame(draw); };
    addEventListener('resize', () => { clearTimeout(rz); rz = setTimeout(relayout, 120); });
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(relayout);
    addEventListener('load', relayout);
    if (!reduceMotion && !matchMedia('(hover: none)').matches) {
      hero.addEventListener('pointermove', e => {
        rollT = (e.clientX / innerWidth - .5) * -.07;
        leanT = (e.clientY / innerHeight - .5) * .08;
      });
      hero.addEventListener('pointerleave', () => { rollT = 0; leanT = 0; });
    }
  }

  /* ───────────── Film: play state, progress, light spill ───────────── */
  function initFilm() {
    const film = $('.film');
    if (!film) return;
    const video = $('.film__video', film);
    const bar = $('[data-film-bar]', film);
    const btn = $('[data-film-toggle]', film);
    const glow = $('.film__glow canvas', film);
    const gctx = glow.getContext('2d');
    let userPaused = false, inView = true, raf = 0, n = 0;

    const paint = src => { try { gctx.drawImage(src, 0, 0, glow.width, glow.height); } catch (_) { /* not ready */ } };
    const poster = new Image();
    poster.onload = () => { if (video.readyState < 2) paint(poster); };
    poster.src = reduceMotion ? 'media/build-final.jpg' : 'media/build-poster.jpg';

    const setState = () => {
      const paused = video.paused;
      film.classList.toggle('is-paused', paused);
      btn.setAttribute('aria-label', paused ? 'Play the video' : 'Pause the video');
    };
    const tick = () => {
      if (video.duration) bar.style.transform = `scaleX(${(video.currentTime / video.duration).toFixed(4)})`;
      if (n++ % 5 === 0 && video.readyState >= 2) paint(video);
      if (!video.paused) raf = requestAnimationFrame(tick);
    };
    const play = () => { const p = video.play(); if (p && p.catch) p.catch(() => setState()); };

    video.addEventListener('play', () => { setState(); cancelAnimationFrame(raf); raf = requestAnimationFrame(tick); });
    video.addEventListener('pause', setState);
    btn.addEventListener('click', () => {
      if (video.paused) { userPaused = false; play(); } else { userPaused = true; video.pause(); }
    });

    if (reduceMotion) {
      userPaused = true;
      video.removeAttribute('autoplay');
      video.pause();
      video.poster = 'media/build-final.jpg';
    }
    watch(film, v => {
      inView = v;
      if (!v) video.pause();
      else if (!userPaused) play();
    }, '120px');
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) video.pause(); else if (inView && !userPaused) play();
    });
    setState();
  }

  /* ───────────── Ring patches (shared by the bento art and the bench) ───────────── */
  /* n points spaced evenly by arc length on an ellipse rotated by rot. */
  function ellipseAngles(rx, ry, n) {
    const N = 720, acc = [0];
    let px0 = rx, py0 = 0;
    for (let i = 1; i <= N; i++) {
      const a = (i / N) * Math.PI * 2, x = rx * Math.cos(a), y = ry * Math.sin(a);
      acc.push(acc[i - 1] + Math.hypot(x - px0, y - py0)); px0 = x; py0 = y;
    }
    const total = acc[N], out = [];
    let k = 0;
    for (let i = 0; i < n; i++) {
      const target = (i / n) * total;
      while (acc[k + 1] < target) k++;
      const f = (target - acc[k]) / (acc[k + 1] - acc[k] || 1);
      out.push(((k + f) / N) * Math.PI * 2);
    }
    return out;
  }
  const onEllipse = (cx, cy, rx, ry, rot, a) => {
    const x = rx * Math.cos(a), y = ry * Math.sin(a), c = Math.cos(rot), s = Math.sin(rot);
    return [cx + x * c - y * s, cy + x * s + y * c];
  };
  const fmt = v => (Math.round(v * 10) / 10).toString();
  const pathOf = (pts, closed) => 'M' + pts.map(p => fmt(p[0]) + ' ' + fmt(p[1])).join('L') + (closed ? 'Z' : '');

  function initFlowArt() {
    const root = $('[data-art="flow"]');
    if (!root) return;
    const feature = (cx, cy, rx, ry, rot, n, rows, step, t0) => {
      const ang = ellipseAngles(rx, ry, n);
      const ring = r => ang.map(a => onEllipse(cx, cy, rx + r * step, ry + r * step, rot, a));
      const g = svg('g', {}, root);
      for (let r = 0; r <= rows; r++) {
        const o = Math.max(.08, 1 - r / (rows + .6));
        if (r > 0) {
          const inner = ring(r - 1), outer = ring(r);
          let d = '';
          for (let k = 0; k < n; k++) d += `M${fmt(inner[k][0])} ${fmt(inner[k][1])}L${fmt(outer[k][0])} ${fmt(outer[k][1])}`;
          svg('path', { class: 'l', d, pathLength: 1, opacity: (o * .7).toFixed(2), style: `--d:${t0 + r * 190 - 90}` }, g);
        }
        svg('path', { class: r === 0 ? 'k' : 'l', d: pathOf(ring(r), true), pathLength: 1, opacity: r === 0 ? 1 : (o * .85).toFixed(2), style: `--d:${t0 + r * 190}` }, g);
      }
      ring(0).forEach((p, k) => svg('rect', { class: 'v', x: fmt(p[0] - 1.7), y: fmt(p[1] - 1.7), width: 3.4, height: 3.4, style: `--d:${t0 + 500 + k * 40}` }, g));
    };
    feature(292, 112, 46, 30, -.14, 20, 7, 17, 200);
    feature(52, 196, 44, 17, .05, 18, 4, 15, 700);
  }

  /* ───────────── Bench: one round, replayed ───────────── */
  function initBench() {
    const bench = $('[data-bench]');
    if (!bench) return;
    const stage = $('[data-bench-stage]', bench);
    const items = $$('[data-bench-log] li', bench);
    const gates = $$('[data-bench-gate] li', bench);
    const verdict = $('[data-bench-verdict]', bench);
    const counter = $('[data-bench-step]', bench);
    const Wd = 560, Hd = 440;
    // The stage is a crop of the front render: 800 px per image unit, starting at x = .30, y = .12.
    const S = 800, X0 = .3, Y0 = .12;
    const px = x => (x - X0) * S, py = y => (y - Y0) * S;
    const C = [px(.67), py(.42)], RX = 74, RY = 54, ROT = -.1, N = 16, STEP = 28;

    // static layer: the render grid and the plan
    const base = svg('g', {}, stage);
    // Lines run past the viewBox so the grid still reaches the panel edges when the panel is taller than 560:440.
    const OVER = 260;
    for (let i = 0; i <= 10; i++) {
      const x = px(i / 10), y = py(i / 10);
      if (x > 1 && x < Wd - 1) {
        svg('line', { class: 'grid' + (i === 5 ? ' grid--bold' : ''), x1: x, y1: Math.max(py(0), -OVER), x2: x, y2: Math.min(py(1), Hd + OVER) }, base);
        svg('text', { class: 'tick', x: x + 5, y: 13 }, base).textContent = '.' + i;
      }
      if (y > -OVER && y < Hd + OVER) {
        svg('line', { class: 'grid', x1: -OVER, y1: y, x2: Wd + OVER, y2: y }, base);
        if (y > 24 && y < Hd) svg('text', { class: 'tick', x: 6, y: y - 5 }, base).textContent = '.' + i;
      }
    }
    const ghost = (cx, cy, rx, ry, rot) => svg('ellipse', { class: 'ghost', cx, cy, rx, ry, transform: `rotate(${rot * 57.3} ${cx} ${cy})` }, base);
    ghost(C[0], C[1], RX, RY, ROT);                       // the region of this round
    ghost(px(.33), C[1], RX, RY, -ROT);                   // the other eye, mostly out of frame
    ghost(px(.5), py(.63), 36, 22, 0);                    // the nose

    // geometry: ring (0..15), row 1 (16..31), row 2 (32..47), fill interior (48..56)
    const ang = ellipseAngles(RX, RY, N);
    let seed = 7;
    const rnd = () => { seed = (seed * 16807) % 2147483647; return seed / 2147483647 - .5; };
    const V = [];
    for (let r = 0; r < 3; r++) ang.forEach(a => {
      const p = onEllipse(C[0], C[1], RX + r * STEP, RY + r * STEP, ROT, a);
      const j = r === 0 ? 1.7 : 6.4 + r * 1.4;
      V.push({ fx: p[0], fy: p[1], rx: p[0] + rnd() * j, ry: p[1] + rnd() * j });
    });
    const c0 = [14, 15, 0, 1, 2], c1 = [10, 9, 8, 7, 6], d0 = [14, 13, 12, 11, 10], d1 = [2, 3, 4, 5, 6];
    const coons = (key, u, v) => {
      const g = (arr, t) => V[arr[t]][key];
      const iu = Math.round(u * 4), iv = Math.round(v * 4);
      return (1 - v) * g(c0, iu) + v * g(c1, iu) + (1 - u) * g(d0, iv) + u * g(d1, iv)
        - ((1 - u) * (1 - v) * g(c0, 0) + u * (1 - v) * g(c0, 4) + (1 - u) * v * g(c1, 0) + u * v * g(c1, 4));
    };
    const gi = (i, j) => 48 + (j - 1) * 3 + (i - 1);
    for (let j = 1; j <= 3; j++) for (let i = 1; i <= 3; i++) {
      const fx = coons('fx', i / 4, j / 4), fy = coons('fy', i / 4, j / 4);
      V.push({ fx, fy, rx: fx + rnd() * 9, ry: fy + rnd() * 9 });
    }
    V.forEach(v => { v.x = v.rx; v.y = v.ry; });

    const node = (i, j) => (j === 0 ? c0[i] : j === 4 ? c1[i] : i === 0 ? d0[j] : i === 4 ? d1[j] : gi(i, j));
    const loops = [0, 1, 2].map(r => Array.from({ length: N }, (_, k) => r * N + k));
    const spokes = [0, 1].map(r => Array.from({ length: N }, (_, k) => [r * N + k, (r + 1) * N + k]));
    const gridLines = [];
    for (let i = 1; i <= 3; i++) gridLines.push([0, 1, 2, 3, 4].map(j => node(i, j)));
    for (let j = 1; j <= 3; j++) gridLines.push([0, 1, 2, 3, 4].map(i => node(i, j)));
    const rowFaces = [0, 1].map(r => Array.from({ length: N }, (_, k) => [r * N + k, r * N + (k + 1) % N, (r + 1) * N + (k + 1) % N, (r + 1) * N + k]));
    const fillFaces = [];
    for (let j = 0; j < 4; j++) for (let i = 0; i < 4; i++) fillFaces.push([node(i, j), node(i + 1, j), node(i + 1, j + 1), node(i, j + 1)]);

    const layer = svg('g', {}, stage);
    const gF = svg('g', {}, layer), gE = svg('g', {}, layer), gV = svg('g', {}, layer), gX = svg('g', {}, layer);
    const live = [];   // { el, idx, closed }
    const pts = idx => idx.map(i => [V[i].x, V[i].y]);
    const mk = (parent, cls, idx, closed) => {
      const el = svg('path', { class: cls, d: pathOf(pts(idx), closed), pathLength: 1 }, parent);
      el.style.opacity = 0;
      live.push({ el, idx, closed });
      return el;
    };
    const el = {
      loops: loops.map(l => mk(gE, 'e', l, true)),
      spokes: spokes.map(row => row.map(s => mk(gE, 'e', s, false))),
      grid: gridLines.map(l => mk(gE, 'e', l, false)),
      rowFaces: rowFaces.map(row => row.map(f => mk(gF, 'f', f, true))),
      fillFaces: fillFaces.map(f => mk(gF, 'f', f, true)),
      verts: V.map(v => { const c = svg('circle', { class: 'v', r: 2.7, cx: fmt(v.x), cy: fmt(v.y) }, gV); c.style.opacity = 0; return c; })
    };
    const cross = svg('g', { opacity: 0 }, gX);
    svg('path', { class: 'cross', d: `M${C[0] - 17} ${C[1]}H${C[0] + 17}M${C[0]} ${C[1] - 17}V${C[1] + 17}` }, cross);
    svg('circle', { class: 'cross', cx: C[0], cy: C[1], r: 5.5 }, cross);
    svg('text', { class: 'xy', x: C[0] + 13, y: C[1] - 13 }, cross).textContent = 'xy 0.67, 0.42';
    cross.style.transition = 'opacity .5s';

    const sync = () => {
      live.forEach(o => o.el.setAttribute('d', pathOf(pts(o.idx), o.closed)));
      el.verts.forEach((c, i) => { c.setAttribute('cx', fmt(V[i].x)); c.setAttribute('cy', fmt(V[i].y)); });
    };

    let run = 0, inView = false, done = false;
    const STOP = Symbol('stop');
    const wait = (ms, id) => new Promise((res, rej) => setTimeout(() => (id === run ? res() : rej(STOP)), reduceMotion ? 0 : ms));
    const strokeIn = (p, ms, delay = 0) => {
      p.style.transition = 'none';
      p.style.strokeDasharray = 1; p.style.strokeDashoffset = 1; p.style.opacity = 1;
      p.getBoundingClientRect();
      p.style.transition = `stroke-dashoffset ${ms}ms cubic-bezier(.4,0,.2,1) ${delay}ms, stroke 1.4s`;
      p.style.strokeDashoffset = 0;
      p.classList.add('hot');
    };
    const fadeIn = (p, delay = 0, hot = true) => {
      p.style.transition = `opacity .45s ${delay}ms, fill 1.6s, stroke 1.4s`;
      p.style.opacity = 1;
      if (hot) p.classList.add('hot');
    };
    const cool = () => $$('.hot', layer).forEach(e => e.classList.remove('hot'));

    function reset() {
      run++;
      done = false;
      live.forEach(o => { o.el.style.transition = 'none'; o.el.style.opacity = 0; o.el.classList.remove('hot'); });
      el.verts.forEach(c => { c.style.transition = 'none'; c.style.opacity = 0; c.classList.remove('hot'); });
      V.forEach(v => { v.x = v.rx; v.y = v.ry; });
      sync();
      cross.style.opacity = 0;
      items.forEach(li => li.classList.remove('is-on', 'is-done', 'has-out'));
      gates.forEach(li => li.classList.remove('is-on'));
      verdict.classList.remove('is-on');
      counter.textContent = '0';
    }
    function finalState() {
      run++;
      V.forEach(v => { v.x = v.fx; v.y = v.fy; });
      sync();
      live.forEach(o => { o.el.style.transition = 'none'; o.el.style.strokeDashoffset = 0; o.el.style.opacity = 1; });
      el.verts.forEach(c => { c.style.opacity = 1; });
      items.forEach(li => li.classList.add('is-done'));
      gates.forEach(li => li.classList.add('is-on'));
      verdict.classList.add('is-on');
      counter.textContent = '5';
      done = true;
    }
    const begin = (i, id) => {
      items.forEach((li, k) => { li.classList.toggle('is-on', k === i); if (k < i) li.classList.add('is-done'); });
      counter.textContent = String(i + 1);
      return wait(440, id);
    };
    const out = async (i, id, hold = 700) => { items[i].classList.add('has-out'); await wait(hold, id); };

    async function play() {
      reset();
      const id = run;
      try {
        await wait(500, id);
        // 1. the key loop
        await begin(0, id);
        cross.style.opacity = 1;
        await wait(650, id);
        strokeIn(el.loops[0], 950);
        loops[0].forEach((v, k) => fadeIn(el.verts[v], 120 + k * 52));
        await wait(1250, id);
        cross.style.opacity = 0;
        await out(0, id);
        // 2. two extruded rows
        await begin(1, id);
        cool();
        for (let r = 0; r < 2; r++) {
          el.spokes[r].forEach((s, k) => strokeIn(s, 380, k * 16));
          await wait(520, id);
          strokeIn(el.loops[r + 1], 760);
          el.rowFaces[r].forEach((f, k) => fadeIn(f, 200 + k * 26));
          loops[r + 1].forEach((v, k) => fadeIn(el.verts[v], 160 + k * 40));
          await wait(980, id);
        }
        await out(1, id);
        // 3. fill the hole
        await begin(2, id);
        cool();
        el.grid.forEach((g, k) => strokeIn(g, 560, k * 95));
        el.fillFaces.forEach((f, k) => fadeIn(f, 380 + k * 30));
        for (let k = 48; k < 57; k++) fadeIn(el.verts[k], 520 + (k - 48) * 45);
        await wait(1500, id);
        await out(2, id);
        // 4. relax
        await begin(3, id);
        cool();
        await new Promise((res, rej) => {
          const start = performance.now(), dur = reduceMotion ? 1 : 1300;
          const step = now => {
            if (id !== run) return rej(STOP);
            const k = easeInOut(clamp((now - start) / dur));
            V.forEach(v => { v.x = lerp(v.rx, v.fx, k); v.y = lerp(v.ry, v.fy, k); });
            sync();
            if (k < 1) requestAnimationFrame(step); else res();
          };
          requestAnimationFrame(step);
        });
        await out(3, id);
        // 5. finish, gate, verdict
        await begin(4, id);
        await out(4, id, 500);
        for (const g of gates) { g.classList.add('is-on'); await wait(330, id); }
        await wait(350, id);
        verdict.classList.add('is-on');
        items[4].classList.replace('is-on', 'is-done');
        done = true;
        await wait(7000, id);
        if (inView && !reduceMotion) play();
      } catch (e) { if (e !== STOP) throw e; }
    }

    $('[data-bench-replay]', bench).addEventListener('click', () => play());
    if (reduceMotion) { finalState(); return; }
    reset();
    watch(bench, v => {
      inView = v;
      if (v && (done || !items.some(li => li.classList.contains('is-on')))) play();
    }, '-18% 0px');
  }

  /* ───────────── Tool palette ───────────── */
  function initTools() {
    const root = $('[data-tools]');
    if (!root) return;
    const desc = $('[data-tools-desc]', root);
    const btns = $$('button', root);
    const show = b => {
      btns.forEach(x => x.classList.toggle('is-on', x === b));
      desc.firstElementChild.textContent = b.textContent;
      desc.lastElementChild.textContent = b.dataset.d;
    };
    btns.forEach(b => {
      b.addEventListener('pointerenter', () => show(b));
      b.addEventListener('focus', () => show(b));
      b.addEventListener('click', () => show(b));
    });
    show(btns.find(b => b.textContent === 'add_ring') || btns[0]);
  }

  /* ───────────── Stages rail ───────────── */
  function initStages() {
    const root = $('[data-stages]');
    if (!root) return;
    const lis = $$('li', root);
    const set = P => lis.forEach((li, i) => {
      const lp = i === 0 ? clamp(P / .5) : i === lis.length - 1 ? clamp((P - (i - .5)) / .5) : clamp(P - (i - .5));
      li.style.setProperty('--lp', lp.toFixed(3));
      li.classList.toggle('is-on', P >= i - .001);
    });
    if (reduceMotion) { set(lis.length - 1); return; }
    set(-1);
    onEnter(root, () => {
      const start = performance.now(), dur = 2600, end = lis.length - 1;
      const step = now => {
        const k = clamp((now - start) / dur);
        set(easeInOut(k) * end);
        if (k < 1) requestAnimationFrame(step);
      };
      requestAnimationFrame(step);
    }, { margin: '0px 0px -30% 0px' });
  }

  /* ───────────── Tabs, copy, typed prompt, counters ───────────── */
  function initTabs() {
    $$('[data-tabs]').forEach(root => {
      const tabs = $$('[role="tab"]', root);
      const select = (tab, focus) => {
        tabs.forEach(t => {
          const on = t === tab;
          t.setAttribute('aria-selected', on);
          t.tabIndex = on ? 0 : -1;
          document.getElementById(t.getAttribute('aria-controls')).hidden = !on;
        });
        if (focus) tab.focus();
      };
      tabs.forEach((t, i) => {
        t.addEventListener('click', () => select(t));
        t.addEventListener('keydown', e => {
          if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
            e.preventDefault();
            select(tabs[(i + (e.key === 'ArrowRight' ? 1 : tabs.length - 1)) % tabs.length], true);
          }
        });
      });
    });
  }

  function initCopy() {
    $$('[data-copy]').forEach(btn => {
      btn.addEventListener('click', async () => {
        let text = btn.dataset.copy;
        if (!text) {
          const code = $('pre code', btn.parentElement);
          text = code ? code.innerText.replace(/\s+#.*$/gm, '').trim() : '';
        }
        try { await navigator.clipboard.writeText(text); }
        catch (_) {
          const ta = document.createElement('textarea');
          ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = 0;
          document.body.appendChild(ta); ta.select();
          try { document.execCommand('copy'); } catch (__) { /* ignore */ }
          ta.remove();
        }
        btn.classList.add('is-copied');
        clearTimeout(btn._t);
        btn._t = setTimeout(() => btn.classList.remove('is-copied'), 1600);
      });
    });
  }

  function initTyped() {
    const el = $('[data-typed]');
    if (!el || reduceMotion) return;
    const text = el.textContent.trim();
    el.style.minHeight = el.offsetHeight + 'px';
    el.setAttribute('aria-label', text);
    el.textContent = '';
    const body = document.createElement('span'), caret = document.createElement('span');
    body.setAttribute('aria-hidden', 'true');
    caret.className = 'caret'; caret.setAttribute('aria-hidden', 'true');
    el.append(body, caret);
    onEnter(el, () => {
      let i = 0;
      const step = () => {
        i += 1 + (Math.random() < .25 ? 1 : 0);
        body.textContent = text.slice(0, i);
        if (i < text.length) setTimeout(step, 16 + Math.random() * 30);
      };
      setTimeout(step, 500);
    }, { margin: '0px 0px -18% 0px' });
  }

  function initCounters() {
    $$('[data-count]').forEach(el => {
      const end = +el.dataset.count;
      if (reduceMotion) return;
      el.textContent = '0';
      onEnter(el, () => {
        const start = performance.now(), dur = 1500;
        const step = now => {
          const k = clamp((now - start) / dur);
          el.textContent = Math.round(easeOut(k) * end);
          if (k < 1) requestAnimationFrame(step);
        };
        requestAnimationFrame(step);
      });
    });
  }

  /* On a narrow screen the line-up is wider than the page: pan across it slowly until the reader takes over. */
  function initLineup() {
    const el = $('.lineup');
    if (!el || reduceMotion) return;
    let x = 0, dir = 1, raf = 0, last = 0, on = false, user = false, hold = 0;
    const step = now => {
      raf = 0;
      const max = el.scrollWidth - el.clientWidth;
      if (!on || user || max < 8) return;
      const dt = Math.min(64, now - (last || now)); last = now;
      if (hold > 0) hold -= dt;
      else {
        x = clamp(x + dir * dt * .022, 0, max);
        el.scrollLeft = x;
        if (x <= 0 || x >= max) { dir = -dir; hold = 1400; }
      }
      raf = requestAnimationFrame(step);
    };
    const stop = () => { user = true; cancelAnimationFrame(raf); };
    ['pointerdown', 'touchstart', 'wheel', 'keydown'].forEach(t => el.addEventListener(t, stop, { passive: true }));
    watch(el, v => {
      on = v;
      if (v && !user && !raf) { last = 0; x = el.scrollLeft; raf = requestAnimationFrame(step); }
    }, '-10% 0px');
  }

  const boot = () => {
    [initReveals, initChrome, initSpot, initStatement, initLoom, initFilm, initFlowArt, initBench, initTools, initStages, initLineup, initTabs, initCopy, initTyped, initCounters]
      .forEach(fn => { try { fn(); } catch (err) { console.error(fn.name, err); } });
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot); else boot();
})();
