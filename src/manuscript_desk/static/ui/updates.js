(() => {
  const panel = document.querySelector('.updates');
  const feedback = document.getElementById('update-feedback');
  const buttons = panel.querySelectorAll('button[data-scope]:not([data-unavailable])');
  const dateFormat = new Intl.DateTimeFormat('zh-CN', {dateStyle:'short', timeStyle:'short'});
  panel.querySelectorAll('time[data-utc]').forEach(el => {
    const iso = el.dataset.utc.replace(' ', 'T');
    const date = new Date(/(?:[+-]\d\d:\d\d|Z)$/.test(iso) ? iso : iso + 'Z');
    if (!Number.isNaN(date.valueOf())) {
      el.dateTime = date.toISOString();
      el.textContent = dateFormat.format(date);
      el.title = date.toLocaleString();
    }
  });

  function show(text, busy, problem = false) {
    panel.dataset.active = String(busy);
    buttons.forEach(button => { button.disabled = busy; });
    feedback.textContent = text;
    feedback.classList.toggle('problem', problem);
  }

  async function request(button) {
    const options = {cache:'no-store'};
    if (button) {
      if (panel.dataset.active === 'true') return;
      show('正在提交更新请求…', true);
      const payload = {update_scope:button.dataset.scope};
      if (payload.update_scope === 'journal') payload.journal_config_ids = [Number(button.dataset.journal)];
      options.method = 'POST';
      options.headers = {'Content-Type':'application/json'};
      options.body = JSON.stringify(payload);
    }
    try {
      const response = await fetch(button ? '/api/update' : '/api/update/status', options);
      if (response.status === 401 || response.status === 403) {
        show('登录已失效，请刷新页面后重新登录。', false, true);
        return;
      }
      const result = await response.json();
      if (result.active) {
        const suffix = result.elapsed_seconds ? ` 已等待 ${result.elapsed_seconds} 秒。` : '';
        show(result.message + suffix, true, !response.ok);
        setTimeout(() => request(), 2500);
      } else if (!response.ok) {
        show(result.detail || result.message || '无法发起更新。', false, true);
      } else {
        // Reload once for the new journal results and the recalculated scope counts.
        location.reload();
      }
    } catch {
      show('未能确认任务状态，请刷新页面查看。已提交的任务不会因关闭页面而取消。', false, true);
    }
  }
  buttons.forEach(button => button.addEventListener('click', () => request(button)));
  if (panel.dataset.active === 'true') request();
})();
