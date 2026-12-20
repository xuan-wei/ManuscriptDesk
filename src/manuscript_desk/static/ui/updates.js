(() => {
  const panel = document.querySelector('.updates');
  const feedback = document.getElementById('update-feedback');
  const all = panel.querySelector('#select-all');
  const selected = panel.querySelector('[data-scope=selected]');
  const boxes = [...panel.querySelectorAll('.journal-list input:enabled')];
  const rows = [...panel.querySelectorAll('[data-config]')];
  const activePosts = new Set();
  let timer,
    generation = 0,
    lastId,
    active = panel.dataset.active === 'true';
  const dateFormat = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'short' });
  function formatDates() {
    panel.querySelectorAll('time[data-utc]').forEach((el) => {
      const iso = el.dataset.utc.replace(' ', 'T');
      const date = new Date(/(?:[+-]\d\d:\d\d|Z)$/.test(iso) ? iso : iso + 'Z');
      if (!Number.isNaN(date.valueOf())) {
        el.dateTime = date.toISOString();
        el.textContent = dateFormat.format(date);
        el.title = date.toLocaleString();
      }
    });
  }
  function syncSelection() {
    if (!all) return;
    const count = boxes.filter((b) => b.checked).length;
    all.checked = count > 0 && count === boxes.length;
    all.indeterminate = count > 0 && !all.checked;
    selected.textContent = `更新所选（${count}）`;
    selected.disabled = !count || activePosts.has(selected);
  }
  panel.addEventListener('change', (e) => {
    if (e.target === all) boxes.forEach((b) => (b.checked = all.checked));
    syncSelection();
  });
  function notice(text, problem = false) {
    feedback.textContent = text;
    feedback.classList.toggle('problem', problem);
  }
  function render(status) {
    const finished = !status.active && (active || (lastId !== undefined && lastId !== status.request_id));
    if (lastId !== status.request_id && status.active) notice('');
    active = status.active;
    lastId = status.request_id;
    panel.dataset.active = String(active);
    const label = active ? '本轮' : lastId ? '最近一轮' : '队列空闲';
    panel.querySelector('#queue-state').textContent = `${label} · 并行 ${status.running} / ${status.max_workers}`;
    const items = new Map(status.journals.map((j) => [j.journal_config_id, j]));
    const detail = panel.querySelector('#queue-detail');
    const skipped = status.journals.filter((j) => j.state === 'skipped').length;
    detail.textContent = items.size
      ? `共 ${items.size} 刊　排队 ${status.queued}　成功 ${status.successful_journals}　失败 ${status.failed_journals}` +
        (skipped ? `　跳过 ${skipped}` : '')
      : status.message || '勾选期刊或直接更新';
    let position = 0;
    for (const item of items.values()) if (item.state === 'queued') item.position = ++position;
    for (const row of rows) {
      const j = items.get(Number(row.dataset.config));
      const progress = row.querySelector('.journal-progress');
      const button = row.querySelector('button');
      const covered = active && !!j;
      button.disabled = button.hasAttribute('data-unavailable') || covered || activePosts.has(button);
      button.textContent = covered ? '已加入' : '更新';
      row.dataset.state = j?.state || '';
      if (!j) {
        progress.replaceChildren();
        continue;
      }
      const title = document.createElement('strong');
      title.textContent = {
        queued: `排队 · 第 ${j.position} 位`,
        running: '更新中',
        success: `成功 · ${j.manuscripts_found} 条`,
        failed: '失败',
        skipped: '已跳过',
      }[j.state];
      const sub = document.createElement('small');
      if (j.state === 'failed') title.title = j.message;
      if (j.state === 'skipped') sub.textContent = '期刊已停用或移除';
      else if (j.state !== 'queued')
        sub.textContent =
          (j.elapsed_seconds ? `${j.elapsed_seconds} 秒` : '不足 1 秒') + (j.retry_count ? ' · 已重试 1 次' : '');
      progress.replaceChildren(title, sub);
      if (j.state === 'failed') {
        const reason = document.createElement('small');
        reason.textContent = j.message;
        progress.append(reason);
      }
    }
    if (finished) {
      notice(status.message, status.failed_journals > 0);
      refreshHistory(lastId);
    }
  }
  async function refreshHistory(id) {
    // Recalculate group counts and last-query times without losing a new selection or focus.
    try {
      const r = await fetch('/updates', { cache: 'no-store' });
      if (!r.ok || r.redirected) return;
      const fresh = new DOMParser().parseFromString(await r.text(), 'text/html');
      if (active || id !== lastId) return;
      for (const row of rows) {
        const next = fresh.querySelector(`[data-config="${row.dataset.config}"]`);
        if (!next) continue;
        for (const field of ['.journal-name', '.journal-result'])
          row.querySelector(field).replaceWith(next.querySelector(field));
      }
      for (const button of panel.querySelectorAll('.update-tools button')) {
        const next = fresh.querySelector(`[data-scope="${button.dataset.scope}"]`);
        button.querySelector('span').textContent = next.querySelector('span').textContent;
        button.toggleAttribute('data-unavailable', next.disabled);
        button.disabled = next.disabled || activePosts.has(button);
      }
      formatDates();
    } catch {
      notice('更新已结束。请刷新页面查看最新查询时间。', true);
    }
  }
  async function fetchJSON(url, options = {}) {
    const response = await fetch(url, { cache: 'no-store', ...options });
    if ([401, 403].includes(response.status)) throw Error('登录已失效，请刷新页面重新登录。');
    const result = await response.json();
    if (!response.ok) throw Error(result.detail || result.message || '未能加入队列');
    return result;
  }
  async function poll() {
    clearTimeout(timer);
    const current = ++generation;
    try {
      const result = await fetchJSON('/api/update/status');
      if (current === generation) render(result);
    } catch {
      if (current === generation) notice('暂时无法读取队列，将自动重试。', true);
    } finally {
      if (current === generation) timer = setTimeout(poll, active ? 1500 : 12000);
    }
  }
  async function submit(button) {
    if (button.disabled || activePosts.has(button)) return;
    const payload = { update_scope: button.dataset.scope };
    const chosen = boxes.filter((b) => b.checked);
    if (payload.update_scope === 'selected') payload.journal_config_ids = chosen.map((b) => Number(b.value));
    if (payload.update_scope === 'journal') payload.journal_config_ids = [Number(button.dataset.journal)];
    clearTimeout(timer);
    const current = ++generation;
    activePosts.add(button);
    button.disabled = true;
    try {
      const result = await fetchJSON('/api/update', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (button === selected) chosen.forEach((b) => (b.checked = false));
      if (current === generation) {
        render(result);
        notice(
          result.added
            ? `新增 ${result.added} 刊` + (result.reused ? `，另有 ${result.reused} 刊已在本轮中。` : '。')
            : `本轮已包含这 ${result.reused} 刊，不重复查询。`,
        );
      }
    } catch (error) {
      if (current === generation) notice(error.message, true);
    } finally {
      activePosts.delete(button);
      button.disabled =
        button.hasAttribute('data-unavailable') || (active && !!button.closest('li')?.dataset.state);
      syncSelection();
      if (!activePosts.size) poll();
    }
  }
  panel
    .querySelectorAll('button[data-scope]')
    .forEach((button) => button.addEventListener('click', () => submit(button)));
  formatDates();
  syncSelection();
  poll();
})();
