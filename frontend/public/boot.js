(function () {
  try {
    var d = document.documentElement;
    var t = localStorage.getItem('astra_theme_v2') === 'light' ? 'light' : 'dark';
    d.setAttribute('data-theme', t);
    d.classList.toggle('light', t === 'light');
    d.classList.toggle('dark', t !== 'light');
    d.style.colorScheme = t;
    var m = document.querySelector('meta[name="theme-color"]');
    if (m) m.setAttribute('content', t === 'light' ? '#ffffff' : '#0a0a0b');
    if (localStorage.getItem('astra_cvd') === '1') d.setAttribute('data-cvd', 'true');
  } catch (e) {}

  // 首屏并行预热公开看板 API，与 JS/CSS 下载同时进行，消灭首屏串行瀑布
  try {
    var p = (window.location && window.location.pathname || '/').replace(/\/+$/, '') || '/';
    if (typeof window.fetch === 'function') {
      var prefetch = { ts: Date.now(), edition: null, all: null };
      prefetch.edition = window.fetch('/api/v1/system/edition').catch(function () { return null; });
      if (p === '/' || p === '/decisions' || p === '/news' || p === '/review' || p === '/ledger') {
        prefetch.all = window.fetch('/api/all', { cache: 'no-cache' }).catch(function () { return null; });
      }
      window.__ASTRA_PREFETCH__ = prefetch;
    }
  } catch (e) {}

  var gfonts = document.getElementById('astra-gfonts');
  if (gfonts) {
    if (gfonts.sheet) {
      gfonts.media = 'all';
    } else {
      gfonts.addEventListener('load', function () {
        gfonts.media = 'all';
      });
    }
  }

  document.addEventListener('error', function (ev) {
    var el = ev.target;
    if (!el || el.tagName !== 'LINK' || el.rel !== 'stylesheet') return;
    var raw = el.getAttribute('data-base-href') || el.getAttribute('href') || '';
    if (!raw || raw.indexOf('/assets/') === -1) return;
    var n = parseInt(el.getAttribute('data-retry') || '0', 10);
    if (n >= 3) return;
    el.setAttribute('data-base-href', raw);
    el.setAttribute('data-retry', String(n + 1));
    setTimeout(function () {
      var next = document.createElement('link');
      next.rel = 'stylesheet';
      if (el.crossOrigin) next.crossOrigin = el.crossOrigin;
      next.setAttribute('data-base-href', raw);
      next.setAttribute('data-retry', String(n + 1));
      next.href = raw + (raw.indexOf('?') === -1 ? '?_r=' : '&_r=') + (n + 1);
      el.parentNode && el.parentNode.insertBefore(next, el.nextSibling);
    }, [250, 700, 1500][n]);
  }, true);
})();
