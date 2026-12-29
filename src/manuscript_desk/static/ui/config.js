(() => {
  const modal = document.getElementById('configModal');
  const form = document.getElementById('configForm');
  const errorBox = document.getElementById('configFormError');
  const saveButton = document.getElementById('saveConfigButton');

  const field = (id) => document.getElementById(id);
  const showError = (message) => { errorBox.textContent = message; errorBox.hidden = false; };
  const clearError = () => { errorBox.textContent = ''; errorBox.hidden = true; };
  const policies = JSON.parse(form.dataset.providers);
  const labels = JSON.parse(form.dataset.engines);
  const filter = field('journalTagFilter');
  const rows = [...document.querySelectorAll('.config-table tr[data-tags]')];
  function filterRows() {
    if (!filter) return;
    let count = 0;
    for (const row of rows) {
      const tags = JSON.parse(row.dataset.tags);
      row.hidden = filter.value === 'untagged' ? tags.length > 0 : !!filter.value && !tags.includes(filter.value.slice(4));
      if (!row.hidden) count++;
    }
    field('tagCount').textContent = `显示 ${count} / ${rows.length} 刊`;
  }
  filter?.addEventListener('change', filterRows);
  document.querySelectorAll('[data-filter-tag]').forEach((button) => {
    button.onclick = () => {
      const value = 'tag:' + button.dataset.filterTag;
      filter.value = filter.value === value ? '' : value;
      filterRows();
    };
  });
  filterRows();
  const tagInput = field('tagInput');
  const existing = [...document.querySelectorAll('[data-existing-tag]')];
  let tags = [];
  function renderTags() {
    const chosen = field('chosenTags');
    chosen.replaceChildren();
    for (const tag of tags) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'journal-tag';
      button.textContent = tag + ' ×';
      button.setAttribute('aria-label', '移除标签 ' + tag);
      button.onclick = () => { tags = tags.filter((t) => t !== tag); renderTags(); tagInput.focus(); };
      chosen.append(button);
    }
    for (const button of existing) button.hidden = tags.includes(button.dataset.existingTag);
    if (existing.length) field('existingTags').hidden = existing.every((button) => button.hidden);
  }
  function addTags(text) {
    const values = text.split(/[,，;；]/).map((v) => v.trim().replace(/\s+/g, ' ')).filter(Boolean);
    const next = [...new Set([...tags, ...values])];
    if (next.length > 20 || next.some((v) => [...v].length > 32)) {
      showError('每刊最多 20 个标签，每个标签最多 32 个字符。');
      tagInput.focus();
      return false;
    }
    clearError();
    tags = next;
    renderTags();
    return true;
  }
  function acceptInput() {
    if (!addTags(tagInput.value)) return false;
    tagInput.value = '';
    return true;
  }
  field('addTag').onclick = () => { acceptInput(); tagInput.focus(); };
  tagInput.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.isComposing) { event.preventDefault(); acceptInput(); }
  });
  for (const button of existing) button.onclick = () => addTags(button.dataset.existingTag);

  const updateProviderHelp = (choice = '') => {
    const rule = policies[field('provider').value];
    field('journalUrl').placeholder = `https://…${rule.domain}/…`;
    field('providerHelp').textContent = `${rule.name} · 请使用 ${rule.domain} 或其子域的 HTTPS 地址`;
    const engines = field('browserEngine');
    engines.replaceChildren(new Option(`跟随系统默认（${labels[rule.effective]}）`, ''));
    for (const [key, label] of Object.entries(labels)) {
      const enabled = rule.supported.includes(key);
      const option = new Option(enabled ? label : `${label}（不支持）`, key);
      option.disabled = !enabled;
      engines.add(option);
    }
    engines.value = rule.supported.includes(choice) ? choice : '';
  };
  const resetPasswordVisibility = () => {
    field('password').type = 'password';
    field('passwordToggle').textContent = '显示';
    field('passwordToggle').setAttribute('aria-label', '显示密码');
    field('passwordToggle').setAttribute('aria-pressed', 'false');
  };
  const openAdd = () => {
    form.reset(); clearError();
    tags = []; renderTags();
    field('editId').value = '';
    field('enabled').checked = true;
    field('provider').selectedIndex = 0;
    field('password').required = true;
    field('passwordRequired').hidden = false;
    field('modalTitle').textContent = '添加期刊';
    resetPasswordVisibility(); updateProviderHelp(); modal.showModal();
  };
  const openEdit = (config) => {
    clearError();
    tags = [...config.tags]; tagInput.value = ''; renderTags();
    field('editId').value = config.id;
    field('provider').value = config.provider || 'scholarone';
    field('journalName').value = config.journal_name || '';
    field('journalUrl').value = config.journal_url || '';
    field('shortName').value = config.short_name || '';
    field('journalDesc').value = config.description || '';
    field('username').value = config.username || '';
    field('password').value = '';
    field('password').required = false;
    field('passwordRequired').hidden = true;
    field('enabled').checked = !!config.enabled;
    field('modalTitle').textContent = '编辑期刊';
    resetPasswordVisibility(); updateProviderHelp(config.browser_engine); modal.showModal();
  };

  document.getElementById('add-config-button').addEventListener('click', openAdd);
  document.querySelectorAll('.edit-config-btn').forEach((button) => button.addEventListener('click', () => openEdit(JSON.parse(button.dataset.config))));
  field('provider').addEventListener('change', () => updateProviderHelp());
  field('passwordToggle').addEventListener('click', () => {
    const showing = field('password').type === 'text';
    field('password').type = showing ? 'password' : 'text';
    field('passwordToggle').textContent = showing ? '显示' : '隐藏';
    field('passwordToggle').setAttribute('aria-label', showing ? '显示密码' : '隐藏密码');
    field('passwordToggle').setAttribute('aria-pressed', String(!showing));
  });
  modal.addEventListener('close', () => { field('password').value = ''; resetPasswordVisibility(); });

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (saveButton.disabled) return;
    clearError();
    if (!form.reportValidity() || !acceptInput()) return;
    const editId = field('editId').value;
    const data = {tags, provider: field('provider').value, browser_engine: field('browserEngine').value, journal_name: field('journalName').value.trim(), journal_url: field('journalUrl').value.trim(), short_name: field('shortName').value.trim(), description: field('journalDesc').value.trim(), username: field('username').value.trim(), password: field('password').value, enabled: field('enabled').checked};
    saveButton.disabled = true; saveButton.setAttribute('aria-busy', 'true'); saveButton.textContent = '正在保存…';
    try {
      const response = await fetch(editId ? `/api/journal-configs/${editId}` : '/api/journal-configs', {method: editId ? 'PUT' : 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)});
      const result = await response.json();
      if (!response.ok || !result.success) throw new Error(result.detail || '未知错误');
      modal.close(); location.reload();
    } catch (error) {
      showError(`保存失败：${error.message}`);
      saveButton.disabled = false; saveButton.removeAttribute('aria-busy'); saveButton.textContent = '保存';
    }
  });

  document.querySelectorAll('.toggle-config-btn').forEach((button) => button.addEventListener('click', async () => {
    button.disabled = true;
    try {
      const response = await fetch(`/api/journal-configs/${button.dataset.id}/enabled`, {method: 'PATCH', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({enabled: button.dataset.enabled !== 'true'})});
      if (!response.ok) throw new Error('操作失败');
      location.reload();
    } catch (error) { button.disabled = false; window.alert(error.message); }
  }));
  document.querySelectorAll('.delete-config-btn').forEach((button) => button.addEventListener('click', async () => {
    if (!window.confirm(`确认删除期刊「${button.dataset.name}」的配置？`)) return;
    button.disabled = true;
    try {
      const response = await fetch(`/api/journal-configs/${button.dataset.id}`, {method: 'DELETE'});
      if (!response.ok) throw new Error('删除失败');
      location.reload();
    } catch (error) { button.disabled = false; window.alert(error.message); }
  }));
})();
