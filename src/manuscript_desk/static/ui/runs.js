(() => {
  'use strict';
  const $ = (selector) => document.querySelector(selector);
  const panel = $('#run-panel');
  const latest = panel.dataset.view === 'latest';
  const dateFormatter = new Intl.DateTimeFormat('sv-SE', {
    timeZone: panel.dataset.zone,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
  const timeHelper = window.ManuscriptDeskTime;
  function parseUtc(value) {
    if (timeHelper) return timeHelper.parseUtc(value) || new Date(NaN);
    const iso = String(value).replace(' ', 'T');
    return new Date(/(?:Z|[+-]\d\d:\d\d)$/.test(iso) ? iso : iso + 'Z');
  }
  let runs = [],
    busy = false,
    submitting = false,
    loading = false,
    timer;
  const phaseLabels = {
    queued: '排队中',
    claimed: '准备执行',
    running: '运行中',
    finished: '已完成',
    failed: '失败',
    cancelled: '已取消',
  };
  const scopeLabels = {
    failed: '仅失败期刊',
    mixed: '合并更新',
    selected: '所选期刊',
    journal: '单个期刊',
    starred: '标星稿件',
    working: '进行中稿件',
    all: '全部启用期刊',
  };
  const sourceLabels = {
    manual: '手动运行',
    schedule: '定时任务',
    retry: '重试运行',
  };
  const errorLabels = {
    browser_start_failed: '自动化浏览器无法启动',
    browser_tab_crashed: '浏览器会话崩溃',
    browser_timeout: '期刊页面响应超时',
    credentials_unavailable: '缺少期刊登录凭据',
    empty_result_anomaly: '期刊返回空结果，已保留上次数据',
    provider_login_failed: '期刊系统登录失败',
    provider_unavailable: '期刊网站暂时不可用',
    unsafe_provider_redirect: '检测到异常跳转，已中止',
    tracking_failed: '期刊页面处理失败',
    persistence_conflict: '期刊数据保存冲突，本次更新未保存，原有数据已保留',
    automation_failed: '任务执行失败',
    email_delivery_failed: '邮件发送失败',
    personal_smtp_unavailable: '个人 SMTP 不可用',
    system_smtp_unavailable: '系统发送通道不可用',
    no_enabled_journals: '没有启用的期刊',
  };
  const diagnosticLabels = {
    provider_login_verification: '登录遇到验证或访问限制，请到期刊网站确认',
    provider_entry_denied: '打开期刊入口时被拒绝（HTTP 403），未提交登录表单',
    provider_login_denied: '登录过程中收到 HTTP 403，已停止尝试，请到期刊网站确认',
    provider_access_denied: '期刊网站拒绝访问（HTTP 403）',
    provider_rate_limited: '期刊网站限制请求频率（HTTP 429）',
    provider_login_rejected: '期刊系统拒绝登录，请检查账号密码',
    provider_login_form_timeout: '等待或操作登录表单超时，未确认是否已提交',
    provider_login_response_timeout: '未能在规定时间内确认登录结果',
    provider_login_page_unavailable: '登录页面暂时不可用',
    provider_author_dashboard_unavailable: '作者工作台暂时不可用',
    provider_author_menu_changed: '作者菜单结构发生变化',
    provider_folder_structure_changed: '稿件文件夹结构发生变化',
    provider_table_headers_changed: '稿件列表字段发生变化',
    provider_row_data_incomplete: '稿件列表缺少必要字段',
  };
  const resultLabels = {
    success: '成功',
    partial: '部分成功',
    no_changes: '无新变化',
    failed: '失败',
    running: '运行中',
  };

  function failureReason(failure) {
    const diagnostic = failure && diagnosticLabels[failure.diagnostic_code];
    if (diagnostic) return diagnostic;
    const code = failure && errorLabels[failure.error_code || failure.code];
    return code || '更新失败';
  }

  let stageLabels = {};
  function failureLines(summary) {
    const failures = Array.isArray(summary.failures) ? summary.failures : [];
    return failures.map((item) => {
      const name = item.journal_name || '未命名期刊';
      const retry = Number.isInteger(item.retry_count) ? ` · 自动重试 ${item.retry_count} 次` : '';
      const stage = stageLabels[item.failure_stage];
      const saved = item.primary_saved ? `查询不完整，已保存主作者稿件 ${item.primary_saved} 篇。` : '';
      return `${name} — ${saved}${stage ? stage + '：' : ''}${failureReason(item)}${retry}`;
    });
  }

  function formatClock(value) {
    if (!value) return '';
    const date = parseUtc(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return dateFormatter.format(date);
  }

  function formatDuration(startedAt, finishedAt) {
    if (!startedAt) return '';
    const start = parseUtc(startedAt).getTime();
    const end = finishedAt ? parseUtc(finishedAt).getTime() : Date.now();
    if (Number.isNaN(start) || Number.isNaN(end) || end < start) return '';
    const seconds = Math.round((end - start) / 1000);
    if (seconds < 60) return `${seconds} 秒`;
    return `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`;
  }

  function esc(value) {
    const element = document.createElement('div');
    element.textContent = value ?? '';
    return element.innerHTML;
  }

  function summaryText(run) {
    const summary = run.summary || {};
    if (run.status === 'running') return '任务执行中';
    if (summary.reason === 'no_enabled_failed_journals') return '原失败期刊已停用或移除，未发起查询';
    if (summary.paused_journals && !summary.attempted_journals) return '账号暂停，本轮未查询';
    if (summary.message_code === 'historical_summary_unavailable') return '历史记录仅保留通用结果';
    if (run.kind === 'email') {
      if (summary.result === 'no_changes') return '没有需要发送的新变化';
      if (summary.result === 'success')
        return `已发送 ${Number(summary.item_count || 0)} 项，${Number(summary.new_status_count || 0)} 项为新状态`;
      return summary.error_code ? '邮件任务失败，请检查发送通道' : '邮件任务已结束';
    }
    const attempted = Number(summary.attempted_journals || 0);
    const successful = Number(summary.successful_journals || 0);
    const failed = Number(summary.failed_journals || 0);
    if (
      ['no_enabled_selected_journals', 'no_enabled_mixed_journals', 'no_enabled_journals'].includes(summary.reason)
    )
      return '没有可查询的启用期刊';
    if (summary.reason === 'no_enabled_journal') return '该期刊当前未启用';
    if (summary.reason === 'no_enabled_starred_journals') return '标星稿件所在期刊未启用';
    if (summary.reason === 'no_enabled_working_journals') return '进行中稿件所在期刊未启用';
    if (summary.result === 'success') return `更新完成：${successful}/${attempted} 个期刊成功`;
    if (summary.result === 'partial') return `部分完成：${successful}/${attempted} 个期刊成功，${failed} 个失败`;
    if (summary.result === 'no_changes')
      return attempted ? `已检查 ${attempted} 个期刊，没有发现变化` : '没有发现变化';
    const failures = Array.isArray(summary.failures) ? summary.failures : [];
    if (failures.length) {
      return `更新失败（${failed || failures.length} 项）`;
    }
    return summary.error_code ? '更新失败，请稍后重试' : '更新任务已结束';
  }

  function runRow(run) {
    const summary = run.summary || {};
    const label = resultLabels[run.status] || phaseLabels[run.status] || run.status;
    const statusClass =
      run.status === 'success'
        ? 'success'
        : run.status === 'failed'
          ? 'failed'
          : run.status === 'partial'
            ? 'active'
            : '';
    const metaParts = [];
    if (run.source) metaParts.push(sourceLabels[run.source] || run.source);
    if (run.kind !== 'email' && summary.update_scope)
      metaParts.push(scopeLabels[summary.update_scope] || summary.update_scope);

    if (run.finished_at) {
      const endText = formatClock(run.finished_at);
      if (endText) metaParts.push(`结束 ${endText}`);
    } else if (run.status === 'running') {
      metaParts.push('运行中');
    }
    const duration = formatDuration(run.started_at, run.finished_at);
    if (duration) metaParts.push(`耗时 ${duration}`);
    if (summary.automatic_retries && (summary.recovered_journals || summary.failed_journals > 1))
      metaParts.push(`自动重试 ${summary.automatic_retries} 次，恢复 ${summary.recovered_journals || 0} 刊`);
    if (summary.paused_journals) metaParts.push(`同账号暂停 ${summary.paused_journals} 刊，未发起查询`);
    if (summary.skipped_disabled_journals) metaParts.push(`已跳过 ${summary.skipped_disabled_journals} 刊`);
    const metaHtml = metaParts.length ? `<div class="run-meta">${esc(metaParts.join(' · '))}</div>` : '';
    const lines = failureLines(summary);
    const detailHtml = lines.length
      ? `<ul class="run-failures">${lines.map((line) => `<li>${esc(line)}</li>`).join('')}</ul>`
      : '';
    const timings = run.journal_timings || [];
    const engines = timings.length
      ? `<details class="run-engines"><summary>逐刊引擎与耗时（${timings.length}）</summary>${timings
          .map(
            (item) =>
              `<div><span>${esc(item.name)}</span><span>${
                item.engine === 'selenium' ? 'Selenium' : 'Playwright'
              }</span><span>${Number(item.seconds).toFixed(1)} 秒</span><span>${
                item.state === 'success' ? '成功' : '失败'
              }</span></div>`,
          )
          .join('')}</details>`
      : '';
    const count = run.retry_targets?.length || 0;
    const retry = count
      ? `<button class="retry" data-retry="${Number(run.run_id)}" ${submitting ? 'disabled' : ''}>${
          summary.paused_journals ? '重试未完成期刊' : '重试失败期刊'
        }（${count}）</button>`
      : '';
    const more = Number(summary.failed_journals || 0) - lines.length;
    const extra = more > 0 ? `<small>另有 ${more} 个失败期刊未列出</small>` : '';
    const startAgo = timeHelper ? timeHelper.formatRelative(run.started_at, Date.now(), 'past') : '';
    return `<tr><td class="run-task">${esc(run.job_name)}</td><td>${esc(
      run.kind === 'email' ? '邮件' : '更新',
    )}</td><td class="run-start">${esc(
      formatClock(run.started_at) || run.started_at,
    )}${startAgo ? `<small class="run-ago">(${esc(startAgo)})</small>` : ''}</td><td><span class="badge ${statusClass}">${esc(label)}</span></td><td class="run-summary"><span>${esc(
      summaryText(run),
    )}</span>${metaHtml}${detailHtml}${extra}${engines}${retry}</td></tr>`;
  }

  function render() {
    const kind = $('#kind')?.value,
      status = $('#result')?.value;
    const selected = latest
      ? runs
      : runs.filter((run) => (!kind || run.kind === kind) && (!status || run.status === status));
    $('#run-list').innerHTML =
      selected.map(runRow).join('') ||
      `<tr><td colspan="5">${runs.length ? '没有符合筛选条件的运行。' : '尚无运行记录。'}</td></tr>`;
    $('#run-count').textContent = latest ? '' : `显示 ${selected.length} / ${runs.length} 条`;
    $('#queue').hidden = !busy;
  }
  async function request(path, options = {}) {
    const response = await fetch(path, { cache: 'no-store', ...options });
    const data = await response.json().catch(() => null);
    if (response.status === 401 || response.status === 403) throw Error('登录已过期，请刷新页面后重新登录。');
    if (!response.ok || !data) throw Error(data?.detail || '无法读取运行记录。');
    return data;
  }
  function notice(text, error = false) {
    const n = $('#run-notice');
    n.textContent = text;
    n.classList.toggle('problem', error);
    n.hidden = !text;
  }
  async function load() {
    if (loading || submitting) return;
    clearTimeout(timer);
    loading = true;
    try {
      const data = await request('/api/automation/runs' + (latest ? '?latest=true' : ''));
      stageLabels = data.stage_labels || {};
      runs = data.runs;
      busy = data.update_active;
      if (!busy && $('#run-notice').dataset.queued) {
        notice('');
        delete $('#run-notice').dataset.queued;
      }
      render();
      if ($('#run-notice').classList.contains('problem') && !$('#run-notice').dataset.retry) notice('');
    } catch (error) {
      notice(error.message, true);
    } finally {
      loading = false;
      timer = setTimeout(load, busy || runs.some((r) => r.status === 'running') ? 3000 : 30000);
    }
  }
  $('#run-list').addEventListener('click', async (event) => {
    const b = event.target.closest('button[data-retry]');
    if (!b || b.disabled || submitting) return;
    const run = runs.find((r) => r.run_id === Number(b.dataset.retry));
    if (!run?.retry_targets?.length) return;
    const names = run.retry_targets.map((t) => t.name).join('、');
    if (
      !confirm(
        `只重新查询以下 ${run.retry_targets.length} 个期刊？\n${names}\n不会重复执行邮件任务或更新其他期刊。`,
      )
    )
      return;
    submitting = true;
    render();
    try {
      const queued = await request(`/api/automation/runs/${run.run_id}/retry`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': $('meta[name="csrf-token"]').content },
        body: JSON.stringify({ expected_ids: run.retry_targets.map((t) => t.config_id) }),
      });
      busy = true;
      $('#run-notice').dataset.queued = '1';
      notice(`新增 ${queued.count} 刊，本轮已包含 ${queued.reused} 刊。`);
      delete $('#run-notice').dataset.retry;
    } catch (error) {
      $('#run-notice').dataset.retry = '1';
      notice(error.message, true);
    } finally {
      submitting = false;
      render();
      await load();
    }
  });
  $('#reload-runs').onclick = () => {
    delete $('#run-notice').dataset.retry;
    load();
  };
  for (const select of panel.querySelectorAll('select')) select.onchange = render;
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) load();
  });
  load();
})();
