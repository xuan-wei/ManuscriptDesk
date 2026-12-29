(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const desk = $('desk'),
    table = desk.querySelector('table'),
    tbody = table.tBodies[0];
  const detail = $('detailDialog'),
    editor = $('editor'),
    menu = $('rowMenu');
  const cards = JSON.parse($('deskData').textContent),
    F = window.ManuscriptFilters;
  const managing = desk.dataset.managing === '1';
  const prefsKey = `desk.columns.1.${desk.dataset.owner}.${managing}`;
  const handoff = `desk.reload.${desk.dataset.owner}.${desk.dataset.view}.${managing}`;
  const idPath = (m) => `/api/manuscripts/${encodeURIComponent(m.original_id)}`;
  const label = (m) => m.title || m.manuscript_id;
  const journal = (m) => m.short_name || m.journal || '—';
  const draft = (c) => ({ ids: c.members.map((m) => m.original_id), id: c.journey_id, revision: c.revision });
  const el = (tag, text, cls) => {
    const result = document.createElement(tag);
    if (text != null) result.textContent = text;
    if (cls) result.className = cls;
    return result;
  };
  const button = (text, fn) => {
    const b = el('button', text);
    b.type = 'button';
    b.onclick = fn;
    return b;
  };
  const all = (selector, parent = desk) => [...parent.querySelectorAll(selector)];
  const show = (dialog) => {
    if (!dialog.open) dialog.showModal();
    dialog.scrollTop = 0;
  };
  const keys = {
    star: '标星',
    journal: '期刊',
    title: '论文标题',
    path: '投稿路径',
    version: '版本',
    status: '当前状态',
    recent: '最近投稿',
    first: '首次投稿',
    changed: '状态变化',
    age: '状态持续天数',
    checked: '上次查到',
    count: '投稿次数',
    id: '稿件编号',
  };
  const defaults = ['star', 'title', 'journal', managing ? 'path' : 'version', 'status', 'changed', 'checked'];
  let columns = defaults,
    order = 'recent',
    direction = -1,
    shown = [],
    selected = new Set(),
    activeCard,
    member,
    pending = false,
    loadId = 0;
  let options = { stage: '', starredOnly: false, filterScope: managing ? 'any' : 'latest' };
  let inverse = null,
    restore = null;
  const narrow = matchMedia('(max-width:700px)');
  const inputs = all('.filter-section input,.filter-section select').filter((i) => i.id !== 'sort');
  try {
    const migration = prefsKey + '.dates';
    const saved = JSON.parse(localStorage.getItem(prefsKey));
    if (Array.isArray(saved) && !localStorage.getItem(migration)) {
      // Keep the user's other custom columns. The submission date remains opt-in.
      const preferred = [...new Set([...saved.filter((k) => k !== 'recent'), 'changed', 'checked'])];
      localStorage.setItem(prefsKey, JSON.stringify(preferred));
      saved.splice(0, saved.length, ...preferred);
    }
    localStorage.setItem(migration, '1');
    if (Array.isArray(saved) && saved.includes('title')) columns = saved.filter((k) => Object.hasOwn(keys, k));
  } catch {}
  try {
    const item = JSON.parse(sessionStorage.getItem(handoff));
    sessionStorage.removeItem(handoff);
    if (item && Date.now() - item.at < 30000) restore = item;
  } catch {}
  // Only retain the most recent edit for this tab, not a server-side history of paper titles.
  window.deskReload = (message = '', undo = null) => {
    const fields = Object.fromEntries(inputs.map((i) => [i.id, i.value]));
    try {
      sessionStorage.setItem(
        handoff,
        JSON.stringify({
          at: Date.now(),
          order,
          direction,
          fields,
          options,
          message,
          undo,
          advanced: !$('advancedFilters').hidden,
          scroll: desk.querySelector('.desk-wrap').scrollTop,
          y: scrollY,
        }),
      );
    } catch {}
    location.reload();
  };
  function notify(text, undo = null) {
    $('notice').hidden = false;
    $('notice').querySelector('span').textContent = text;
    inverse = undo;
    $('undo').hidden = !undo;
  }
  async function api(path, method = 'GET', body) {
    const init = { method, cache: 'no-store' };
    if (body) {
      init.headers = { 'Content-Type': 'application/json' };
      init.body = JSON.stringify(body);
    }
    const response = await fetch(path, init);
    const data = await response.json().catch(() => null);
    if ([401, 403].includes(response.status)) throw Error('登录已过期，请刷新后重新登录。');
    if (!response.ok || !data || data.success === false) throw Error(data?.detail || '操作未完成，请刷新后重试。');
    return data;
  }
  async function change(path, method, body, message, undoable = false) {
    if (pending) return;
    pending = true;
    $('commit').disabled = true;
    try {
      const res = await api(path, method, body);
      window.deskReload(message, undoable ? res.undo : null);
    } catch (e) {
      pending = false;
      $('commit').disabled = false;
      if (editor.open) $('editorError').textContent = e.message;
      else if (detail.open) $('detailFeedback').textContent = e.message;
      else notify(e.message);
    }
  }
  const dateKey = (v) => F.parseDateKey(v) || null;
  const shortDate = (key) => (key ? String(key).replace(/^(\d{4})(\d{2})(\d{2})$/, '$1-$2-$3') : '—');
  const stamp = (v) => {
    if (!v) return null;
    const iso = v.replace(' ', 'T');
    const ms = Date.parse(/(?:Z|[+-]\d\d:\d\d)$/.test(iso) ? iso : iso + 'Z');
    return Number.isFinite(ms) ? ms : null;
  };
  const collator = new Intl.Collator('zh-CN', { numeric: true, sensitivity: 'base' });
  const zone = desk.dataset.timezone;
  const clockOptions = {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  };
  let clock;
  try {
    clock = new Intl.DateTimeFormat('en-GB', { ...clockOptions, timeZone: zone });
  } catch {
    clock = new Intl.DateTimeFormat('en-GB', { ...clockOptions, timeZone: 'UTC' });
  }
  function localTime(v) {
    if (v == null) return '—';
    const fields = Object.fromEntries(clock.formatToParts(v).map(({ type, value }) => [type, value]));
    return `${fields.year}-${fields.month}-${fields.day} ${fields.hour}:${fields.minute}`;
  }
  const dayNumber = (text) => Date.parse(text.slice(0, 10)) / 86400000;
  const sourceLabels = {
    decision: '期刊决定日期',
    status: '期刊状态日期',
    submission: '无单独状态日期，按该版本投稿日计',
    observed: '系统首次观测到本次状态',
  };
  function timing(raw, precise = false) {
    const key = dateKey(raw);
    if (!key) return null;
    if (precise && /^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}/.test(raw)) {
      const ms = stamp(raw);
      if (ms !== null) return { ms, date: localTime(ms), precise: true };
    }
    const date = shortDate(key);
    return { ms: Date.parse(date), date, precise: false };
  }
  function elapsed(t, now, today) {
    if (!t) return '';
    const minutes = Math.floor((now - t.ms) / 60000);
    const days = t.precise ? Math.floor(minutes / 1440) : today - dayNumber(t.date);
    if (days < 0) return '';
    if (days) return `${days} day${days === 1 ? '' : 's'} ago`;
    if (!t.precise) return 'today';
    if (minutes < 1) return 'just now';
    if (minutes < 60) return `${minutes} min ago`;
    const hours = Math.floor(minutes / 60);
    return `${hours} hour${hours === 1 ? '' : 's'} ago`;
  }
  function showTime(cell, t, now, today, hint = '') {
    if (!t) {
      cell.textContent = '—';
      return;
    }
    const ago = elapsed(t, now, today);
    const date = el('time', t.date + (hint === sourceLabels.submission ? '*' : ''));
    date.dateTime = t.precise ? new Date(t.ms).toISOString() : t.date;
    cell.replaceChildren(date);
    if (ago) cell.append(el('small', ` (${ago})`));
    cell.title = [hint, t.date, t.precise ? clock.resolvedOptions().timeZone : '', ago]
      .filter(Boolean)
      .join(' · ');
  }
  function renderTimes() {
    const now = Date.now(),
      today = dayNumber(localTime(now));
    for (const c of cards) {
      const m = c.representative;
      for (const [k, t] of Object.entries(c.times)) {
        const hint =
          k === 'changed'
            ? sourceLabels[m.status_date_source]
            : k === 'checked'
              ? '最后一次成功获取该稿件当前版本'
              : '投稿或修回日期';
        showTime(c.row.querySelector(`[data-col="${k}"]`), t, now, today, hint);
      }
      c.values.age = c.times.changed ? Math.max(0, today - dayNumber(c.times.changed.date)) : null;
      c.row.querySelector('[data-col="age"]').textContent = c.values.age == null ? '—' : `${c.values.age} 天`;
    }
  }
  function prepare(c, index) {
    const m = c.representative,
      dates = c.members.map((x) => dateKey(x.submission_sort_date)).filter(Boolean);
    const last = c.members.map((x) => dateKey(x.latest_submitted_date)).filter(Boolean);
    c.times = {
      recent: last.length ? timing(shortDate(Math.max(...last))) : null,
      changed: timing(m.status_pair_first_seen_at, true),
      checked: timing(m.recorded_at, true),
    };
    c.row = tbody.rows[index];
    c.values = {
      star: +!!c.starred_count,
      journal: journal(m),
      title: label(m),
      path: c.members.map(journal).join(' → '),
      version: m.version_number - 1,
      status: [m.status, m.detailed_status].join(' '),
      recent: last.length ? Math.max(...last) : null,
      first: dates.length ? Math.min(...dates) : null,
      changed: c.times.changed?.ms,
      checked: c.times.checked?.ms,
      count: c.member_count,
      id: m.manuscript_id,
    };
    c.row.querySelector('[data-col="first"]').textContent = shortDate(c.values.first);
    c.filters = c.members.map(F.memberData);
    c.latest = { ...F.memberData(m), changed: !!c.unread_count && !c.hidden, starred: !!c.starred_count };
  }
  function recalcColumns() {
    const chosen = narrow.matches ? ['star', 'title', 'journal', 'status'] : columns;
    const compact = innerWidth <= 1380;
    let width = managing ? 266 : 238;
    for (const th of all('th[data-col]')) {
      const k = th.dataset.col,
        hidden = !chosen.includes(k);
      for (const cell of all(`[data-col="${k}"]`)) cell.hidden = hidden;
      if (!hidden && k !== 'title')
        width +=
          {
            star: 36,
            journal: compact ? 65 : 79,
            status: compact ? 184 : 212,
            version: compact ? 54 : 65,
            path: 170,
            id: 155,
            checked: compact ? 138 : 220,
            changed: compact ? 138 : 220,
            recent: compact ? 138 : 179,
          }[k] || 113;
    }
    table.style.minWidth = narrow.matches ? '0' : width + 'px';
  }
  function compare(a, b) {
    const x = a.values[order],
      y = b.values[order];
    if (x == null || y == null) return (x == null) - (y == null);
    return (
      direction * (typeof x === 'number' ? x - y : collator.compare(x, y)) ||
      collator.compare(a.card_key, b.card_key)
    );
  }
  function bulk() {
    $('bulk').hidden = !selected.size;
    $('selected').textContent = `已选 ${selected.size} 行`;
    $('selectAll').checked = shown.length > 0 && shown.every((c) => selected.has(c));
    $('selectAll').indeterminate = selected.size > 0 && !$('selectAll').checked;
    desk.querySelector('[data-do="batch-hide"]').hidden = [...selected].some((c) => c.hidden);
    const merge = desk.querySelector('[data-do="bulk"]');
    merge.disabled = [...selected].some((c) => c.hidden);
    merge.textContent = selected.size > 1 ? '合并为一条历程' : '整理历程';
    for (const c of cards) {
      c.row.classList.toggle('selected', selected.has(c));
      c.row.querySelector('input').checked = selected.has(c);
    }
  }
  function refresh() {
    const state = F.currentState(options),
      visibility = $('visibility')?.value;
    for (const b of all('[data-stage]')) b.setAttribute('aria-pressed', b.dataset.stage === options.stage);
    for (const b of all('[data-filter-scope]'))
      b.setAttribute('aria-pressed', b.dataset.filterScope === options.filterScope);
    $('starToggleBtn').setAttribute('aria-pressed', options.starredOnly);
    for (const th of all('th[data-col]'))
      th.setAttribute(
        'aria-sort',
        th.dataset.col === order ? (direction === 1 ? 'ascending' : 'descending') : 'none',
      );
    $('sort').value = order;
    $('direction').textContent = direction === 1 ? '↑' : '↓';
    const count =
      F.advancedCount(state) +
      Number(!!visibility) +
      Number(!!state.stage) +
      Number(state.starredOnly) +
      Number(!!state.provider);
    $('advancedFilterCount').textContent = count;
    $('advancedFilterCount').hidden = !count;
    shown = cards
      .filter((c) => {
        const hidden = c.hidden || c.members.some((m) => m.is_hidden);
        const candidates = state.filterScope === 'any' ? c.filters : [c.latest];
        const match =
          (!visibility || hidden === (visibility === 'hidden')) && candidates.some((x) => F.matches(x, state));
        c.row.hidden = !match;
        if (!match) selected.delete(c);
        return match;
      })
      .sort(compare);
    tbody.append(...shown.map((c) => c.row));
    $('summary').textContent = `${shown.length} 篇论文 · ${shown.reduce((n, c) => n + c.member_count, 0)} 次投稿`;
    $('manuscriptEmptyState').hidden = shown.length > 0;
    bulk();
  }
  function sortBy(k) {
    direction = order === k ? -direction : ['journal', 'title', 'status', 'id', 'path'].includes(k) ? 1 : -1;
    order = k;
    refresh();
  }
  function advanced(open) {
    $('advancedFilters').hidden = !open;
    $('advancedFilterToggle').setAttribute('aria-expanded', open);
  }
  function reset() {
    inputs.forEach((i) => {
      i.value = i.id === 'dateTypeFilter' ? 'submitted' : '';
    });
    options = { stage: '', starredOnly: false, filterScope: managing ? 'any' : 'latest' };
    order = 'recent';
    direction = -1;
    selected.clear();
    advanced(false);
    refresh();
  }
  function edit(name, commitText, fn) {
    $('dialogTitle').textContent = name;
    $('editorError').textContent = '';
    $('editorBody').replaceChildren();
    $('commit').textContent = commitText;
    $('commit').disabled = false;
    $('commit').onclick = fn;
    show(editor);
    return $('editorBody');
  }
  function chooseColumns() {
    const box = edit('显示列', '应用', () => {
      columns = all('input:checked', box).map((i) => i.value);
      try {
        localStorage.setItem(prefsKey, JSON.stringify(columns));
      } catch {}
      editor.close();
      recalcColumns();
    });
    const grid = el('div', null, 'column-grid');
    for (const [k, name] of Object.entries(keys)) {
      const l = el('label'),
        i = el('input');
      i.type = 'checkbox';
      i.value = k;
      i.checked = columns.includes(k);
      i.disabled = k === 'title';
      l.append(i, name);
      grid.append(l);
    }
    box.append(
      grid,
      button('恢复默认列', () => all('input', box).forEach((i) => (i.checked = defaults.includes(i.value)))),
    );
  }
  function detailButton(name) {
    return detail.querySelector(`[data-do="${name}"]`);
  }
  function pickUnread(c) {
    return c.members.find((m) => m.unread && !m.is_hidden) || c.members.at(-1);
  }
  async function openDetail(c, m) {
    if (!c) return;
    activeCard = c;
    member = m || (desk.dataset.view === 'changed' ? pickUnread(c) : c.members.at(-1));
    const current = member,
      n = shown.indexOf(c),
      id = ++loadId;
    detailButton('prev').disabled = n <= 0;
    detailButton('next').disabled = n < 0 || n === shown.length - 1;
    $('paperTitle').textContent = label(current);
    $('paperInfo').replaceChildren(
      el('span', `${current.journal} · ${current.manuscript_id} · V${current.version_number - 1}`),
    );
    const status = el(
      'span',
      [...new Set([current.status, current.detailed_status].filter(Boolean))].join(' · '),
      'desk-status',
    );
    status.dataset.status = current.status;
    $('paperInfo').append(status);
    const path = $('pathChoices');
    path.replaceChildren();
    if (c.journey_id)
      c.members.forEach((x, i) => {
        const b = button(
          `${journal(x)} · ${shortDate(dateKey(x.submission_sort_date))}${x.is_hidden ? ' · 已隐藏' : ''}${
            x.unread && !x.is_hidden && !c.hidden ? ' · NEW' : ''
          }`,
          () => openDetail(c, x),
        );
        b.title = `${label(x)} · ${x.manuscript_id} · ${x.detailed_status || x.status}`;
        b.setAttribute('aria-pressed', x === current);
        if (i) path.append(' → ');
        path.append(b);
      });
    const warn = $('checkWarning');
    warn.hidden = !current.missing_in_latest_query;
    warn.textContent = warn.hidden
      ? ''
      : `期刊上次成功查询（${localTime(
          stamp(current.last_journal_success),
        )}）未返回该稿件。此处保留上次查到的历史状态，请向通讯作者或期刊核实。`;
    const now = Date.now(),
      today = dayNumber(localTime(now));
    const summaryTime = (raw, hint = '') => {
      const span = el('span');
      showTime(span, timing(raw, true), now, today, hint);
      return span;
    };
    $('facts').replaceChildren(
      ...[
        ['首次提交', current.submitted_date],
        ['最近投稿', summaryTime(current.latest_submitted_date)],
        ['决策', current.decision_date],
        ['状态变化', summaryTime(current.status_pair_first_seen_at, sourceLabels[current.status_date_source])],
        ['上次查到', summaryTime(current.recorded_at)],
        ['负责编辑', current.editor],
        [
          '投稿系统',
          current.provider === 'scholarone'
            ? 'ScholarOne'
            : current.provider === 'editorial_manager'
              ? 'Editorial Manager'
              : current.provider,
        ],
      ]
        .filter(([, v]) => v)
        .map(([k, v]) => {
          const field = el('span', `${k}：`);
          field.append(v);
          return field;
        }),
    );
    detailButton('toggle').textContent = current.starred ? '★ 取消标星' : '☆ 标星';
    detailButton('ack').hidden = !current.unread || current.is_hidden || c.hidden;
    detailButton('hide-member').textContent = current.is_hidden ? '恢复本次投稿' : '隐藏本次投稿';
    detailButton('hide-member').hidden = c.hidden;
    detailButton('update').disabled = !member.journal_config_id;
    detailButton('organize').textContent = c.hidden ? '恢复显示' : c.journey_id ? '＋ 添加投稿' : '加入已有历程';
    detailButton('combine').textContent = c.journey_id ? '合并历程' : '新建历程';
    detailButton('combine').hidden = c.hidden;
    for (const a of ['move', 'remove']) detailButton(a).hidden = !c.journey_id || c.hidden;
    $('detailFeedback').textContent = '';
    $('timeline').textContent = '正在加载时间轴…';
    show(detail);
    try {
      const res = await api(idPath(current) + '/history');
      if (id !== loadId || !detail.open) return;
      $('timeline').innerHTML = generateManuscriptTimeline(res.history, current.original_id);
      arrangeTimeline();
    } catch (e) {
      if (id === loadId)
        $('timeline').replaceChildren(
          e.message,
          ' ',
          button('重试', () => openDetail(c, current)),
        );
    }
  }
  // Keep event dots on the original proportional scale. Stack only colliding labels.
  function arrangeTimeline() {
    const nodes = $('timeline').querySelector('.ptl-nodes');
    if (!nodes || !detail.open) return;
    let height = 110;
    const widest = Math.max(0, ...all('.ptl-n .card', nodes).map((c) => c.offsetHeight));
    for (const side of ['up', 'dn']) {
      const ends = [];
      for (const node of all('.ptl-n.' + side, nodes)) {
        const card = node.querySelector('.card'),
          x = (nodes.clientWidth * parseFloat(node.style.left)) / 100;
        const start = Math.max(0, Math.min(nodes.clientWidth - card.offsetWidth, x - card.offsetWidth / 2));
        card.style.transform = `translateX(${start + card.offsetWidth / 2 - x}px)`;
        let line = 0;
        while (ends[line] > start - 5) line++;
        ends[line] = start + card.offsetWidth;
        const stem = 12 + line * (widest + 8);
        node.querySelector('.stem').style.flexBasis = stem + 'px';
        height = Math.max(height, stem + card.offsetHeight + 22);
      }
    }
    nodes.style.height = height * 2 + 'px';
  }
  function rowMenu(c, b) {
    activeCard = c;
    member = c.members.at(-1);
    menu.replaceChildren();
    const option = (text, action) => {
      const x = button(text, () => {
        menu.hidePopover();
        act(action, c);
      });
      menu.append(x);
    };
    option('查看详情', 'detail');
    option('更新所在期刊', 'update');
    if (c.unread_count && !c.hidden) option('查看新状态', 'unread');
    if (!c.hidden) {
      if (c.journey_id) {
        option('＋ 添加投稿', 'add');
        option('合并其他历程…', 'merge');
        option('解除分组…', 'split');
      } else {
        option('加入已有历程…', 'join');
        option('和其他投稿新建历程', 'create');
      }
    }
    if (c.journey_id) {
      const a = el('a', '编辑历程成员');
      a.href = `/journeys?edit=${c.journey_id}`;
      menu.append(a);
    }
    option((c.hidden ? '恢复' : '隐藏') + (c.journey_id ? '整个历程' : '这次投稿'), 'hide');
    menu.showPopover();
    const pos = b.getBoundingClientRect();
    menu.style.left = Math.max(5, pos.right - menu.offsetWidth) + 'px';
    menu.style.top = Math.max(5, Math.min(innerHeight - menu.offsetHeight - 6, pos.bottom + 3)) + 'px';
  }
  const plans = {
    create: '新建投稿历程',
    join: '加入已有历程',
    add: '添加投稿',
    merge: '合并其他历程',
    bulk: '合并选中项',
    move: '移动本次投稿',
    remove: '移出本次投稿',
    split: '解除整个历程的分组',
  };
  function grouping(mode, start) {
    const source = mode === 'bulk' ? [...selected] : start ? [start] : [];
    const moving = member;
    const direct = ['bulk', 'split', 'remove'].includes(mode),
      radio = ['join', 'move'].includes(mode);
    const picked = new Set();
    let plan;
    const box = edit(
      plans[mode],
      '确认' +
        ({ remove: '移出', split: '解除', move: '移动', join: '加入', create: '新建', add: '添加' }[mode] ||
          '合并'),
      () => change('/api/journey-regroup', 'POST', plan, '历程已整理，原始投稿和时间轴均已保留。', true),
    );
    $('commit').disabled = true;
    if (start)
      box.append(el('strong', label(mode === 'move' || mode === 'remove' ? moving : start.representative)));
    const note = el(
      'p',
      direct
        ? '请核对变更结果。不会删除原始投稿记录。'
        : radio
          ? '选择一条目标历程。'
          : '选择同一篇论文的其他投稿，可多选。',
    );
    const search = el('input');
    search.type = 'search';
    search.placeholder = '搜索标题、期刊或稿号';
    search.setAttribute('aria-label', search.placeholder);
    const rows = el('div', null, 'choices'),
      preview = el('div', null, 'preview');
    preview.setAttribute('aria-live', 'polite');
    box.append(note);
    if (!direct) box.append(search, rows);
    box.append(preview);
    function updatePlan() {
      const list = [...source, ...picked],
        members = list.flatMap((c) => c.members);
      const ids = members.map((x) => x.original_id);
      let after = [ids];
      if (mode === 'split') after = ids.map((id) => [id]);
      if (mode === 'remove' || mode === 'move') {
        const rest = start.members.filter((x) => x !== moving).map((x) => x.original_id);
        const target = [...picked].flatMap((c) => draft(c).ids);
        after = [rest, [...target, moving.original_id]];
      }
      plan = { before: list.map(draft), after };
      const ok = direct || list.length >= 2;
      $('commit').disabled = !ok;
      preview.replaceChildren(el('strong', ok ? '变更预览' : `已选 ${list.length} 项 · 请至少选择两项`));
      if (!ok) return;
      const byId = new Map(members.map((x) => [x.original_id, x]));
      for (const part of after) {
        const sorted = part.map((id) => byId.get(id)).sort(compareSubmission);
        const latest = sorted.at(-1);
        preview.append(
          el(
            'div',
            sorted
              .map(
                (x) =>
                  `${journal(x)} · ${shortDate(dateKey(x.submission_sort_date))}${x.is_hidden ? '（隐藏）' : ''}`,
              )
              .join(' → '),
            'path-preview',
          ),
          el(
            'small',
            `${part.length > 1 ? '代表投稿' : '独立投稿'}：${label(latest)} · ${latest.manuscript_id} · ${
              latest.status
            }`,
          ),
        );
      }
      if (members.some((x) => !x.submission_sort_date))
        preview.append(el('p', '日期未知的投稿排在最前，同日按投稿标识排序。'));
    }
    if (direct) {
      updatePlan();
      return;
    }
    rows.textContent = '加载中…';
    api('/api/manuscript-cards?view=all')
      .then((res) => {
        if (!rows.isConnected || !editor.open) return;
        const candidates = res.cards.filter(
          (c) =>
            c.card_key !== start?.card_key &&
            !c.hidden &&
            !!c.journey_id === ['merge', 'move', 'join'].includes(mode),
        );
        function render() {
          rows.replaceChildren();
          const q = search.value.trim().toLowerCase();
          candidates.forEach((c) => {
            if (!c.members.some((m) => F.memberData(m).title.includes(q))) return;
            const l = el('label'),
              input = el('input'),
              info = el('span'),
              r = c.representative;
            input.type = radio ? 'radio' : 'checkbox';
            input.name = 'target';
            input.checked = picked.has(c);
            input.onchange = () => {
              if (radio) picked.clear();
              if (input.checked) picked.add(c);
              else picked.delete(c);
              updatePlan();
            };
            info.append(
              el('strong', label(r)),
              el(
                'small',
                `${c.members.map(journal).join(' → ')} · ${r.manuscript_id} · ${r.submitted_date || '日期未知'}`,
              ),
            );
            l.append(input, info);
            rows.append(l);
          });
          if (!rows.children.length)
            rows.append(el('p', q ? '没有匹配结果。' : '没有符合条件的投稿或历程。已隐藏的整条历程请先恢复。'));
        }
        search.oninput = render;
        render();
        updatePlan();
        search.focus();
      })
      .catch((e) => (rows.textContent = e.message));
  }
  function compareSubmission(a, b) {
    const left = a.submission_sort_date || '',
      right = b.submission_sort_date || '';
    if (left !== right) return left < right ? -1 : 1;
    const x = Array.from(a.original_id),
      y = Array.from(b.original_id);
    for (let i = 0; i < Math.min(x.length, y.length); i++)
      if (x[i] !== y[i]) return x[i].codePointAt(0) - y[i].codePointAt(0);
    return x.length - y.length;
  }
  function act(action, c, b) {
    if (pending) return;
    if (action === 'close') {
      b.closest('dialog').close();
      return;
    }
    if (action === 'dismiss') {
      $('notice').hidden = true;
      return;
    }
    if (action === 'menu') {
      rowMenu(c, b);
      return;
    }
    if (action === 'clear') {
      selected.clear();
      bulk();
      return;
    }
    if (action === 'bulk' && selected.size === 1) {
      c = [...selected][0];
      action = c.journey_id ? 'add' : 'join';
    }
    if (action === 'organize') action = c.hidden ? 'hide' : c.journey_id ? 'add' : 'join';
    if (action === 'combine') action = c.journey_id ? 'merge' : 'create';
    if (Object.hasOwn(plans, action)) {
      grouping(action, c);
      return;
    }
    if (action.startsWith('batch-')) {
      const op = action.slice(6),
        ids = [...selected].flatMap((c) => draft(c).ids);
      if (confirm(`将对选中行内的 ${ids.length} 次投稿执行「${b.textContent}」，继续吗？`))
        change(
          '/api/manuscript-batch',
          'POST',
          { action: op, ids, groups: [...selected].filter((c) => c.journey_id).map(draft) },
          '批量操作完成。',
        );
      return;
    }
    if (action === 'ack-all') {
      if (confirm('确认所有未隐藏稿件的变化？包括当前筛选范围以外的稿件。'))
        change('/api/manuscripts/acknowledge-all?scope=all', 'POST', null, '已确认全部变化。');
      return;
    }
    if (action === 'star') {
      const starred = b.getAttribute('aria-pressed') === 'true';
      const ids = JSON.parse(b.dataset.starIds);
      change(
        '/api/manuscript-batch',
        'POST',
        { action: starred ? 'unstar' : 'star', ids },
        starred ? '已取消标星。' : '已标星。',
      );
      return;
    }
    if (action === 'detail') {
      openDetail(c);
      return;
    }
    if (action === 'unread') {
      openDetail(c, pickUnread(c));
      return;
    }
    if (action === 'prev' || action === 'next') {
      openDetail(shown[shown.indexOf(c) + (action === 'prev' ? -1 : 1)]);
      return;
    }
    const m = detail.open ? member : c.members.at(-1);
    if (action === 'update') {
      if (m.journal_config_id) manualUpdate(m.journal_config_id, b);
      else notify('没有对应的期刊配置。');
    }
    if (action === 'ack') change(idPath(m) + '/acknowledge', 'POST', null, '已确认该投稿的新状态。');
    if (action === 'toggle') change(idPath(m) + '/star', 'POST', null, '标星已更新。');
    if (action === 'hide' || action === 'hide-member') {
      const whole = action === 'hide' && c.journey_id,
        hidden = whole ? c.hidden : m.is_hidden;
      if (
        !hidden &&
        !confirm(
          whole ? '隐藏整个历程？可在隐藏稿件中恢复。' : '隐藏这次投稿？以后仍会继续抓取，可在隐藏稿件中恢复。',
        )
      )
        return;
      change(
        (whole ? `/api/journeys/${c.journey_id}` : idPath(m)) + '/hidden',
        hidden ? 'DELETE' : 'PUT',
        null,
        hidden ? '已恢复。' : '已隐藏。',
      );
    }
  }
  document.addEventListener('click', (e) => {
    const row = e.target.closest('tr[data-index]'),
      c = row ? cards[+row.dataset.index] : null;
    const b = e.target.closest('[data-do]') || e.target.closest('td[data-col="star"]')?.querySelector('button');
    if (b) {
      act(b.dataset.do, c || (b.closest('#detailDialog') ? activeCard : null), b);
      return;
    }
    if (row && !e.target.closest('input,button,a,.pick')) openDetail(c);
  });
  for (const dialog of [detail, editor]) {
    dialog.oncancel = (e) => {
      if (pending) e.preventDefault();
    };
    dialog.addEventListener('click', (e) => {
      if (e.target !== dialog || pending) return;
      const r = dialog.getBoundingClientRect();
      if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) dialog.close();
    });
    dialog.onclose = () => {
      if (!document.querySelector('dialog[open]') && window.deskRefreshPending && !pending) window.deskReload();
    };
  }
  detail.addEventListener('keydown', (e) => {
    if (['ArrowLeft', 'ArrowRight'].includes(e.key)) {
      e.preventDefault();
      act(e.key === 'ArrowLeft' ? 'prev' : 'next', activeCard);
    }
  });
  window.addEventListener('resize', arrangeTimeline);
  $('undo').onclick = () => {
    if (inverse) change('/api/journey-regroup', 'POST', inverse, '已撤销，恢复原来的分组。');
  };
  cards.forEach(prepare);
  renderTimes();
  setInterval(() => {
    if (!document.hidden) renderTimes();
  }, 60000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) renderTimes();
  });
  F.populate(cards.flatMap((c) => c.members));
  for (const [k, name] of Object.entries(keys)) $('sort').add(new Option(`按${name}`, k));
  if (restore) {
    ({ order, direction, options } = restore);
    for (const i of inputs) i.value = restore.fields[i.id] || '';
    advanced(restore.advanced);
    if (restore.message) notify(restore.message, restore.undo);
  }
  for (const i of inputs) i.addEventListener(i.id === 'titleFilter' ? 'input' : 'change', refresh);
  for (const b of all('[data-order]')) b.onclick = () => sortBy(b.dataset.order);
  for (const b of all('[data-stage]'))
    b.onclick = () => {
      options.stage = b.dataset.stage;
      refresh();
    };
  for (const b of all('[data-filter-scope]'))
    b.onclick = () => {
      options.filterScope = b.dataset.filterScope;
      refresh();
    };
  $('sort').onchange = (e) => sortBy(e.target.value);
  $('direction').onclick = () => sortBy(order);
  $('starToggleBtn').onclick = () => {
    options.starredOnly = !options.starredOnly;
    refresh();
  };
  $('advancedFilterToggle').onclick = () => advanced($('advancedFilters').hidden);
  $('resetFiltersBtn').onclick = reset;
  $('emptyResetFiltersBtn')?.addEventListener('click', reset);
  $('chooseCols').onclick = chooseColumns;
  $('selectAll').onchange = (e) => {
    selected = new Set(e.target.checked ? shown : []);
    bulk();
  };
  tbody.onchange = (e) => {
    const c = cards[+e.target.closest('tr').dataset.index];
    if (e.target.checked) selected.add(c);
    else selected.delete(c);
    bulk();
  };
  narrow.addEventListener('change', recalcColumns);
  matchMedia('(max-width:1380px)').addEventListener('change', recalcColumns);
  recalcColumns();
  refresh();
  if (restore) {
    desk.querySelector('.desk-wrap').scrollTop = restore.scroll;
    window.scrollTo(0, restore.y);
  }
})();
