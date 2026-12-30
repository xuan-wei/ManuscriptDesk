(() => {
  const sidebar = document.getElementById('app-sidebar');
  const openButton = document.querySelector('[data-sidebar-open]');
  const closeButton = document.querySelector('[data-sidebar-close]');
  const backdrop = document.querySelector('[data-sidebar-backdrop]');
  if (!sidebar || !openButton || !backdrop) return;

  let previousFocus = null;
  const focusableSelector = 'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';
  const isMobile = () => window.matchMedia('(max-width: 899px)').matches;

  function focusables() {
    return [...sidebar.querySelectorAll(focusableSelector)].filter((element) => !element.hidden && element.offsetParent !== null);
  }

  function openDrawer() {
    if (!isMobile()) return;
    previousFocus = document.activeElement;
    sidebar.classList.add('is-open');
    backdrop.hidden = false;
    document.body.classList.add('app-drawer-open');
    openButton.setAttribute('aria-expanded', 'true');
    requestAnimationFrame(() => (focusables()[0] || sidebar).focus());
  }

  function closeDrawer({ restoreFocus = true } = {}) {
    sidebar.classList.remove('is-open');
    backdrop.hidden = true;
    document.body.classList.remove('app-drawer-open');
    openButton.setAttribute('aria-expanded', 'false');
    if (restoreFocus && previousFocus instanceof HTMLElement) previousFocus.focus();
  }

  openButton.addEventListener('click', openDrawer);
  closeButton?.addEventListener('click', () => closeDrawer());
  backdrop.addEventListener('click', () => closeDrawer());
  sidebar.querySelectorAll('.app-nav-link').forEach((link) => link.addEventListener('click', () => {
    if (isMobile()) closeDrawer({ restoreFocus: false });
  }));

  document.addEventListener('keydown', (event) => {
    if (!sidebar.classList.contains('is-open')) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      closeDrawer();
      return;
    }
    if (event.key !== 'Tab') return;
    const items = focusables();
    if (!items.length) return;
    const first = items[0];
    const last = items[items.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  });

  window.addEventListener('resize', () => {
    if (!isMobile() && sidebar.classList.contains('is-open')) closeDrawer({ restoreFocus: false });
  });
})();

// Attach the session CSRF token to same-origin mutating fetch requests so the
// legacy inline page scripts (manuscripts, config) stay CSRF-protected without
// each having to read the token themselves.
(() => {
  const meta = document.querySelector('meta[name="csrf-token"]');
  const token = meta ? meta.content : '';
  if (!token || !window.fetch) return;
  const origFetch = window.fetch;
  window.fetch = function (input, init) {
    init = init || {};
    const method = (init.method || (typeof input !== 'string' && input && input.method) || 'GET').toUpperCase();
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    const sameOrigin = url.startsWith('/') || url.startsWith(location.origin);
    if (sameOrigin && !['GET', 'HEAD', 'OPTIONS'].includes(method)) {
      const headers = new Headers(init.headers || (typeof input !== 'string' && input ? input.headers : undefined) || {});
      if (!headers.has('X-CSRF-Token')) headers.set('X-CSRF-Token', token);
      init = Object.assign({}, init, { headers });
    }
    return origFetch.call(this, input, init);
  };
})();

// The initial count is rendered with the page. Recheck only while visible;
// never replace a known count with zero because of a network error.
(() => {
  const badge = document.querySelector('[data-nav-new-count]');
  if (!badge) return;
  const menu = document.querySelector('[data-sidebar-open]');
  let generation = 0;
  async function refresh() {
    if (document.hidden) return;
    const current = ++generation;
    try {
      const response = await fetch('/api/navigation/changes', { cache: 'no-store' });
      if (!response.ok && ![401, 403].includes(response.status)) return;
      const { count } = response.ok ? await response.json() : { count: 0 };
      if (current !== generation || !Number.isSafeInteger(count) || count < 0) return;
      const label = count ? `${count} 项待确认` : '';
      if (badge.title === label) return;
      badge.textContent = count > 99 ? '99+' : count || '';
      badge.hidden = !count;
      badge.title = label;
      menu.toggleAttribute('data-has-changes', count > 0);
      menu.setAttribute('aria-label', count ? `打开导航菜单，${label}` : '打开导航菜单');
    } catch (_) { /* Keep the last known value until the next check. */ }
  }
  window.setInterval(refresh, 30000);
  document.addEventListener('visibilitychange', refresh);
  document.addEventListener('desk:update-finished', refresh);
  window.addEventListener('pageshow', (event) => { if (event.persisted) refresh(); });
})();

(() => {
  const shortFormatter = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'short' });
  const secondsFormatter = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'medium' });

  function parseUtc(value) {
    if (!value) return null;
    const text = String(value).trim();
    if (!text) return null;
    const iso = text.includes('T') ? text : text.replace(' ', 'T');
    const parsed = new Date(/(?:Z|[+-]\d\d:\d\d)$/.test(iso) ? iso : `${iso}Z`);
    return Number.isNaN(parsed.valueOf()) ? null : parsed;
  }

  function formatLocal(target, withSeconds = false) {
    const date = target instanceof Date ? target : parseUtc(target);
    if (!date) return '';
    return (withSeconds ? secondsFormatter : shortFormatter).format(date);
  }

  function formatRelative(target, nowMs = Date.now(), mode = 'auto') {
    const date = target instanceof Date ? target : parseUtc(target);
    if (!date) return '';
    const diffSeconds = Math.round((nowMs - date.getTime()) / 1000);
    if (diffSeconds >= 0 && mode !== 'future') {
      if (diffSeconds < 60) return '刚刚';
      if (diffSeconds < 3600) return `${Math.floor(diffSeconds / 60)} 分钟前`;
      if (diffSeconds < 86400) return `${Math.floor(diffSeconds / 3600)} 小时前`;
      return `${Math.floor(diffSeconds / 86400)} 天前`;
    }
    if (diffSeconds < 0 && mode !== 'past') {
      const ahead = Math.abs(diffSeconds);
      if (ahead < 60) return '即将';
      if (ahead < 3600) return `${Math.ceil(ahead / 60)} 分钟后`;
      if (ahead < 86400) {
        const hours = Math.floor(ahead / 3600);
        const mins = Math.floor((ahead % 3600) / 60);
        return mins >= 15 && hours < 6 ? `${hours} 小时 ${mins} 分后` : `${hours} 小时后`;
      }
      return `${Math.floor(ahead / 86400)} 天后`;
    }
    return '';
  }

  function formatUtcNodes(root = document) {
    const nowMs = Date.now();
    root.querySelectorAll('time[data-utc]').forEach((el) => {
      const date = parseUtc(el.dataset.utc);
      if (!date) return;
      el.dateTime = date.toISOString();
      const formatted = formatLocal(date, el.dataset.precision === 'seconds');
      const rel = el.dataset.ago ? formatRelative(date, nowMs, el.dataset.ago) : '';
      el.textContent = rel ? `${formatted} (${rel})` : formatted;
      el.title = [date.toLocaleString(), rel].filter(Boolean).join(' · ');
    });
  }

  window.ManuscriptDeskTime = { parseUtc, formatLocal, formatRelative, formatUtcNodes };
  formatUtcNodes(document);
})();
