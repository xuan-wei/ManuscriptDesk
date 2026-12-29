(() => {
  const panel = document.querySelector('.updates');
  const feedback = document.getElementById('update-feedback');
  const all = panel.querySelector('#select-all');
  const selected = panel.querySelector('[data-scope=selected]');
  const boxes = [...panel.querySelectorAll('.journal-list input:enabled')];
  const rows = [...panel.querySelectorAll('[data-config]')];
  const activePosts = new Set();
  const tagFilter = panel.querySelector('#journalTagFilter');
  const visibleBoxes = () => boxes.filter((box) => !box.closest('li').hidden);
  const scopeIds = (scope) => visibleBoxes()
    .filter((box) => scope === 'all' || box.closest('li').dataset[scope] === '1')
    .map((box) => Number(box.value));
  function filterRows() {
    if (!tagFilter) return;
    const tag = tagFilter.value;
    for (const row of rows) {
      const tags = JSON.parse(row.dataset.tags);
      row.hidden = tag === 'untagged' ? !!tags.length : !!tag && !tags.includes(tag.slice(4));
      if (row.hidden) row.querySelector('input').checked = false;
    }
    panel.querySelector('#update-tag-hint').textContent = tag
      ? `筛选结果中有 ${visibleBoxes().length} 刊已启用。下方更新按钮仅作用于筛选结果。` : '';
    for (const button of panel.querySelectorAll('.update-tools button')) {
      const count = scopeIds(button.dataset.scope).length;
      button.querySelector('span').textContent = `${count} 刊`;
      button.toggleAttribute('data-unavailable', !count);
      button.disabled = !count || activePosts.has(button);
    }
    syncSelection();
  }
  tagFilter?.addEventListener('change', filterRows);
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
    const available = visibleBoxes();
    const count = available.filter((b) => b.checked).length;
    all.disabled = !available.length;
    all.checked = count > 0 && count === available.length;
    all.indeterminate = count > 0 && !all.checked;
    selected.textContent = `更新所选（${count}）`;
    selected.disabled = !count || activePosts.has(selected);
  }
  panel.addEventListener('change', (e) => {
    if (e.target === all) visibleBoxes().forEach((b) => (b.checked = all.checked));
    syncSelection();
  });
  function notice(text, problem = false) {
    feedback.textContent = text;
    feedback.classList.toggle('problem', problem);
  }
  const limitsForm = panel.querySelector('#limits-form');
  const limitsFeedback = panel.querySelector('#limits-feedback');
  const fields = [...limitsForm.querySelectorAll('select')];
  let editingLimits = false;
  let savingLimits = false;
  function renderLimits(status) {
    const labels = [`总计最多 ${status.max_workers} 刊`];
    for (const [key, rule] of Object.entries(status.providers)) {
      labels.push(`${rule.name} ${status.provider_limits[key]} 刊` + (rule.gap ? `，间隔 ${rule.gap} 秒` : ''));
    }
    panel.querySelector('#limits-summary').textContent = labels.join(' · ');
    if (editingLimits || savingLimits) return;
    for (const field of fields) {
      const max = status.ceilings[field.name];
      if (Number(field.dataset.ceiling) !== max) {
        field.replaceChildren(new Option('', ''));
        for (let n = 1; n <= max; n++) field.add(new Option(`${n} 刊`, String(n)));
        field.dataset.ceiling = max;
      }
      if (field.name !== 'total') field.dataset.default = status.defaults[field.name];
      field.options[0].textContent = field.name === 'total' ? '自动（按平台合计）' : `跟随系统（${status.defaults[field.name]} 刊）`;
      field.value = status.preferences[field.name] ?? '';
    }
  }
  limitsForm.addEventListener('change', () => {
    editingLimits = true;
    const values = Object.fromEntries(fields.map((f) => [f.name, Number(f.value) || (f.name === 'total' ? Number(f.dataset.ceiling) : Number(f.dataset.default))]));
    const { total, ...platforms } = values;
    const effective = Math.min(total, Object.values(platforms).reduce((a, b) => a + b, 0));
    limitsFeedback.textContent = `尚未保存 · 按当前选择最多并行 ${effective} 刊`;
    limitsFeedback.classList.remove('problem');
  });
  async function saveLimits(limits) {
    if (savingLimits) return;
    savingLimits = true;
    for (const field of limitsForm.elements) field.disabled = true;
    limitsFeedback.textContent = '正在保存…';
    limitsFeedback.classList.remove('problem');
    try {
      const status = await fetchJSON('/api/update/limits', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(limits),
      });
      editingLimits = false;
      savingLimits = false;
      renderLimits(status);
      limitsFeedback.textContent = `已保存，同时最多更新 ${status.max_workers} 刊。`;
    } catch (error) {
      limitsFeedback.classList.add('problem');
      limitsFeedback.textContent = error.message;
    } finally {
      savingLimits = false;
      for (const field of limitsForm.elements) field.disabled = false;
      if (!activePosts.size) poll();
    }
  }
  limitsForm.addEventListener('submit', (event) => {
    event.preventDefault();
    const limits = Object.fromEntries(fields.filter((f) => f.value).map((f) => [f.name, Number(f.value)]));
    saveLimits(limits);
  });
  panel.querySelector('#limits-reset').addEventListener('click', () => saveLimits({}));

  function render(status) {
    renderLimits(status);
    const finished = !status.active && (active || (lastId !== undefined && lastId !== status.request_id));
    if (lastId !== status.request_id && status.active) notice('');
    active = status.active;
    lastId = status.request_id;
    panel.dataset.active = String(active);
    const label = active ? '本轮' : lastId ? '最近一轮' : '队列空闲';
    const progress = status.running > status.max_workers
      ? `运行中 ${status.running} 刊，待降至 ${status.max_workers} 刊`
      : `并行 ${status.running} / ${status.max_workers}`;
    panel.querySelector('#queue-state').textContent = `${label} · ${progress}`;
    const byProvider = new Map(rows.map((row) => [Number(row.dataset.config), row.dataset.provider]));
    const items = new Map(status.journals.map((j) => [j.journal_config_id, j]));
    const detail = panel.querySelector('#queue-detail');
    const skipped = status.journals.filter((j) => j.state === 'skipped').length;
    detail.textContent = items.size
      ? `共 ${items.size} 刊　排队 ${status.queued}　成功 ${status.successful_journals}　失败 ${status.failed_journals}` +
        (status.paused_journals ? `　暂停 ${status.paused_journals}` : '') +
        (skipped ? `　跳过 ${skipped}` : '')
      : status.message || '勾选期刊或直接更新';
    const positions = new Map();
    for (const item of items.values()) {
      if (item.state !== 'queued') continue;
      const platform = byProvider.get(item.journal_config_id);
      item.position = (positions.get(platform) || 0) + 1;
      positions.set(platform, item.position);
    }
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
        queued: `平台排队 · 第 ${j.position} 位`,
        running: '更新中',
        success: `成功 · ${j.manuscripts_found} 条`,
        failed: j.primary_saved ? '查询不完整' : '失败',
        skipped: '已跳过',
        paused: '暂停 · 未查询',
      }[j.state];
      const sub = document.createElement('small');
      if (j.state === 'failed') title.title = j.message;
      if (j.state === 'paused') {
        sub.textContent = '该轮未查询，可手动重试';
      } else if (j.state === 'skipped') sub.textContent = '期刊已停用或移除';
      else if (j.state !== 'queued')
        sub.textContent =
          (j.elapsed_seconds ? `${j.elapsed_seconds} 秒` : '不足 1 秒') + (j.retry_count ? ' · 已重试 1 次' : '');
      if (j.engine)
        sub.textContent = `${j.engine === 'selenium' ? 'Selenium' : 'Playwright'} · ${sub.textContent}`;
      progress.replaceChildren(title, sub);
      if (j.state === 'failed') {
        const reason = document.createElement('small');
        reason.textContent = j.message;
        progress.append(reason);
      }
    }
    if (finished) {
      notice(status.message, status.failed_journals > 0 || status.paused_journals > 0);
      document.dispatchEvent(new Event('desk:update-finished'));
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
        for (const key of ['tags', 'working', 'starred']) row.dataset[key] = next.dataset[key];
        for (const field of ['.journal-name', '.journal-result'])
          row.querySelector(field).replaceWith(next.querySelector(field));
      }
      for (const button of panel.querySelectorAll('.update-tools button')) {
        const next = fresh.querySelector(`[data-scope="${button.dataset.scope}"]`);
        button.querySelector('span').textContent = next.querySelector('span').textContent;
        button.toggleAttribute('data-unavailable', next.disabled);
        button.disabled = next.disabled || activePosts.has(button);
      }
      filterRows();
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
    const chosen = visibleBoxes().filter((b) => b.checked);
    if (tagFilter?.value && button.closest('.update-tools')) {
      payload.journal_config_ids = scopeIds(payload.update_scope);
      if (!payload.journal_config_ids.length) return;
      payload.update_scope = 'selected';
    }
    if (button === selected) payload.journal_config_ids = chosen.map((b) => Number(b.value));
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
  filterRows();
  syncSelection();
  poll();
})();
