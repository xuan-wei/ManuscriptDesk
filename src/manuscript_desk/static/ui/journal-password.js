(() => {
  const byId = (id) => document.getElementById(id);
  const dialog = byId('revealDialog');
  const form = byId('revealForm');
  const input = byId('confirmIdentity');
  const submit = byId('revealSubmit');
  const error = byId('revealError');
  const result = byId('revealResult');
  const secret = byId('journalSecret');
  const copy = byId('copySecret');
  const feedback = byId('copyFeedback');
  let configId, controller, timer, deadline;

  function clear() {
    controller?.abort();
    controller = null;
    clearInterval(timer);
    deadline = 0;
    configId = null;
    input.value = '';
    secret.textContent = '';
    feedback.textContent = '';
    error.hidden = true;
    result.hidden = true;
    form.hidden = false;
    submit.disabled = false;
    submit.textContent = '验证并查看';
  }
  function dismiss() {
    clear();
    dialog.close();
  }
  dialog.addEventListener('close', () => { if (!dialog.open) clear(); });
  window.addEventListener('pagehide', dismiss);
  document.addEventListener('visibilitychange', () => { if (document.hidden) dismiss(); });
  document.querySelectorAll('[data-reveal-id]').forEach((button) => {
    button.addEventListener('click', () => {
      clear();
      configId = button.dataset.revealId;
      const row = button.closest('tr');
      byId('revealJournal').textContent = [row.querySelector('.config-journal-name'), row.querySelector('.config-username')]
        .map((element) => element.textContent).join(' · ');
      dialog.showModal();
      input.focus();
    });
  });

  function tick() {
    const seconds = Math.ceil((deadline - Date.now()) / 1000);
    if (seconds <= 0) return dismiss();
    byId('remaining').textContent = seconds;
  }
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (!dialog.open || submit.disabled || form.hidden || !configId) return;
    if (!window.isSecureContext) {
      error.textContent = '请使用 HTTPS 地址查看密码。';
      error.hidden = false;
      input.value = '';
      return;
    }
    controller = new AbortController();
    const { signal } = controller;
    error.hidden = true;
    submit.disabled = true;
    submit.textContent = '正在验证…';
    try {
      const request = fetch(`/api/auth/journal-configs/${configId}/reveal`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        cache: 'no-store', mode: 'same-origin', redirect: 'error', signal,
        body: JSON.stringify({ current_password: input.value }),
      });
      input.value = '';
      const response = await request;
      const data = await response.json();
      if (signal.aborted || !dialog.open || document.hidden) return;
      if (!response.ok || typeof data.password !== 'string' || !data.password) {
        const messages = {
          401: '登录已过期，请重新登录。',
          403: '验证失败，请检查本站登录密码，或刷新页面后重试。',
          404: '期刊配置不存在，请刷新页面。',
          429: '验证次数过多，请稍后再试。',
          503: '暂时无法读取期刊密码，请检查凭据配置。',
        };
        error.textContent = messages[response.status] || '无法查看密码，请稍后重试。';
        error.hidden = false;
        return;
      }
      deadline = Date.now() + 30000;
      secret.textContent = data.password;
      form.hidden = true;
      result.hidden = false;
      tick();
      timer = setInterval(tick, 250);
      copy.focus();
    } catch (_) {
      if (signal.aborted) return;
      error.textContent = '请求未完成，请稍后重试。';
      error.hidden = false;
    } finally {
      if (!signal.aborted) {
        input.value = '';
        submit.disabled = false;
        submit.textContent = '验证并查看';
        if (dialog.open && !form.hidden) input.focus();
      }
    }
  });
  copy.addEventListener('click', async () => {
    if (!dialog.open || result.hidden || Date.now() >= deadline) return dismiss();
    const { signal } = controller;
    try {
      await navigator.clipboard.writeText(secret.textContent);
      if (!signal.aborted) feedback.textContent = '已复制密码。';
    } catch (_) {
      if (!signal.aborted) feedback.textContent = '浏览器无法复制，请手动选中密码复制。';
    }
  });
})();
