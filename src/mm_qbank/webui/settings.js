/* 只在正式 WebView 窗口加载。凭据和网络请求均由 Python 管理。 */
(() => {
  'use strict';
  const $ = selector => document.querySelector(selector);
  const quota = $('#go-quota');
  const refreshButton = $('#quota-refresh');
  const periods = ['rolling', 'weekly', 'monthly'];
  const summary = [...document.querySelectorAll('.quota-period')];
  const details = [...quota.querySelectorAll('.quota-detail')];
  let last = null;
  let generation = 0;
  let fetching = false;
  let lastAttempt = 0;
  let nextRefresh = 0;
  let status = '';
  let error = '';
  let lastReported = '';
  let options = {};
  const automatic = () => options['account.auto'] !== false;
  function configure(values) {
    options = values;
    $('.quota-toggle').hidden = values['account.show'] === false;
    if (values['account.show'] === false && quota.matches(':popover-open')) quota.hidePopover();
  }

  function resetText(reset) {
    if (!reset) return '重置时间未知';
    const minutes = Math.ceil((Date.parse(reset) - Date.now()) / 60000);
    if (minutes <= 0) return '已到重置时间，待更新';
    const days = Math.floor(minutes / 1440);
    const hours = Math.floor(minutes / 60) % 24;
    const rest = minutes % 60;
    return [days && `${days} 天`, hours && `${hours} 小时`, !days && rest && `${rest} 分钟`]
      .filter(Boolean).join(' ') + '后重置';
  }

  function draw() {
    const stale = !!last && !!error;
    $('.quota-toggle').classList.toggle('quota-stale', stale);
    $('.quota-identity .quota-sample').textContent = stale ? '旧数据' : status;
    $('.quota-head .quota-sample').textContent = status || '剩余额度';
    refreshButton.disabled = fetching;
    refreshButton.textContent = fetching ? '刷新中…' : '刷新额度';
    const info = last ? `${last.source} · ${new Date(last.updated).toLocaleTimeString('zh-CN', {hour12:false})} 更新` : '';
    $('#quota-message').textContent = [error, info].filter(Boolean).join(' ');
    periods.forEach((key, index) => {
      const record = last?.meters[key];
      const remaining = record?.remaining;
      for (const node of [summary[index], details[index]]) {
        node.classList.toggle('quota-low', !!record && (record.limited || remaining <= (options['account.low'] ?? 20)));
        node.classList.toggle('quota-unknown', !record);
        node.querySelector('b').textContent = record ? `${remaining}%` : '—';
        node.querySelector('.quota-track').style.setProperty('--remaining', `${remaining ?? 0}%`);
      }
      const row = details[index].querySelector('p');
      row.firstChild.nodeValue = record ? `已用 ${record.used}%${record.limited ? ' · 已达上限' : ''}` : '暂无数据';
      const reset = row.querySelector('span');
      reset.textContent = record && options['account.reset'] !== false ? resetText(record.reset) : '';
      reset.title = record?.reset ? new Date(record.reset).toLocaleString('zh-CN', {hour12:false}) : '';
    });
    window.dispatchEvent(new Event('qbank-usage-updated'));
  }

  async function refresh(changed = false) {
    if (changed) {
      generation++;
      last = null;
      error = '';
    } else if (fetching) return;
    const current = generation;
    fetching = true;
    lastAttempt = Date.now();
    status = '查询中';
    draw();
    try {
      const response = await window.pywebview.api.go_usage();
      if (current !== generation) return;
      if (response.ok) {
        last = response;
        error = status = '';
      } else {
        status = response.status || '查询失败';
        error = response.error || '请稍后刷新。';
        if (['未配置','密钥无效','无权限','配置错误'].includes(status)) last = null;
      }
    } catch {
      if (current !== generation) return;
      status = '查询失败';
      error = '暂时无法获取额度，请稍后刷新。';
    } finally {
      if (current === generation) {
        fetching = false;
        const now = Date.now();
        const resets = Object.values(last?.meters || {}).map(m => Date.parse(m?.reset)).filter(t => t > now);
        nextRefresh = status === '未配置' || !automatic() ? Infinity : Math.min(now + (options['account.interval'] || 5)*60000, ...resets);
        const report = status === '未配置' ? '' : error;
        if (lastReported && !report && last) {
          window.dispatchEvent(new Event('qbank-usage-restored'));
        } else if (report && report !== lastReported) {
          window.dispatchEvent(new CustomEvent('qbank-error', {detail:`额度查询：${report}`}));
        }
        lastReported = report;
        draw();
      }
    }
  }

  $('.quota-info').hidden = false;
  quota.setAttribute('aria-label','OpenCode Go 额度详情');
  $('#quota-settings').addEventListener('click', () => {
    quota.hidePopover();
    window.modelEditor.open(true);
  });
  window.addEventListener('qbank-general', event => {
    configure(event.detail);
    if (automatic()) refresh(true);
    else {
      generation++; fetching=false; last=null; error=''; status='手动'; nextRefresh=Infinity;
      draw();
    }
  });
  window.qbankUsage = {get:()=>({last,status,error,fetching}),refresh:()=>refresh()};
  refreshButton.addEventListener('click', () => refresh());
  quota.addEventListener('toggle', () => {
    if (quota.matches(':popover-open') && Date.now() - lastAttempt > 60000 && nextRefresh !== Infinity) refresh();
  });
  function tick() {
    if (document.hidden || fetching) return;
    if (Date.now() >= nextRefresh) refresh();
    else if (quota.matches(':popover-open')) draw();
  }
  document.addEventListener('visibilitychange', tick);
  setInterval(tick, 15000);
  window.addEventListener('qbank-finished', () => { if (options['account.finish'] !== false && status !== '未配置') refresh(); });
  nextRefresh = Infinity;
  status = '加载中';
  draw();
})();
