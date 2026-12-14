/* 把原型界面接到真实后端：窗口控件、选择文件夹、开始/暂停/结束、进度与日志。 */

(() => {
  'use strict';

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const api = () => (window.pywebview && window.pywebview.api) || null;
  const demo = location.hash === '#demo';

  const state = {
    running: false,
    paused: false,
    percent: 0,
    batch: 0,
    batches: 0,
    folder: '',
    batchNames: [],
    counts: [],
    selection: null,
    issues: new Set(),
  };

  /* ── 窗口控件 ─────────────────────────────────────────── */

  function wireWindowControls() {
    const bar = $('.topbar');
    if (bar && !$('.drag-strip', bar)) {
      const strip = document.createElement('div');
      strip.className = 'drag-strip pywebview-drag-region';
      bar.prepend(strip);
    }
    const actions = { min: 'minimize_window', max: 'toggle_maximize', close: 'close_window' };
    $$('.window-btn').forEach((old) => {
      const btn = old.cloneNode(true);
      old.replaceWith(btn);
      const name = actions[btn.dataset.win];
      if (!name) return;
      btn.addEventListener('click', (event) => {
        event.preventDefault();
        event.stopPropagation();
        const bridge = api();
        if (bridge && typeof bridge[name] === 'function') bridge[name]();
      });
    });
  }

  /* ── 界面渲染 ─────────────────────────────────────────── */

  function setLive(text, tone) {
    const live = $('.live');
    if (!live) return;
    live.textContent = text;
    live.style.color = tone || '';
  }

  function setPercent(percent) {
    state.percent = Math.max(0, Math.min(100, Math.round(percent)));
    const label = $('.percentage');
    if (label) label.innerHTML = `${state.percent}<small>%</small>`;
    const bar = $('.meter');
    if (bar) {
      const segments = $$('span', bar);
      const filled = (state.percent / 100) * segments.length;
      segments.forEach((seg, index) => {
        const ratio = Math.max(0, Math.min(1, filled - index));
        seg.className = ratio >= 0.999 ? 'complete' : ratio > 0.001 ? 'partial' : '';
        seg.style.setProperty('--filled', `${Math.round(ratio * 100)}%`);
      });
    }
    const meterRole = $('.meter');
    if (meterRole) meterRole.setAttribute('aria-valuenow', String(state.percent));
  }

  function setBatch(index, count, name) {
    state.batch = index;
    state.batches = count;
    const fraction = $('.current .fraction');
    if (fraction) {
      const pad = (n) => String(n).padStart(2, '0');
      fraction.textContent = `${pad(index)} / ${pad(count)}`;
    }
    const dd = $('.current dd');
    if (dd) dd.textContent = name || state.folder || '待开始';
  }

  function setStage(text, count) {
    const label = $('.stage-count');
    if (label && count) label.innerHTML = `已完成 <b class="mono">${count}</b> 题`;
    const stages = $$('.stages li');
    if (text && stages.length) {
      stages.forEach((li) => li.removeAttribute('aria-current'));
      const hit = stages.find((li) => li.textContent.includes(text));
      if (hit) hit.setAttribute('aria-current', 'step');
    }
  }

  function renderBatches(names, active, completed = Math.max(0, active)) {
    const list = $('.batch-list');
    if (!list) return;
    if (!names.length) {
      list.innerHTML = '<li style="display:block;color:var(--muted);font-size:13px">' +
        (state.selection ? '该模式下未找到图片' : '选择图片文件夹后显示批次') + '</li>';
      return;
    }
    list.innerHTML = names
      .map((name, index) => {
        const current = index === active;
        const cls = current ? ' class="active-batch" aria-current="step"' : '';
        const problem = state.issues.has(index);
        const done = index < completed && !problem;
        const mark = problem ? '<b title="请检查日志" style="color:#9a521c">!</b>' : done ? '<i class="mi mi-check" aria-hidden="true"></i><span class="sr-only">已完成</span>' : current
          ? '<i class="mi mi-eq" aria-hidden="true"></i><span class="sr-only">处理中</span>'
          : '<span class="sr-only">等待处理</span>';
        return (
          `<li${cls}><span class="batch-num mono">${String(index + 1).padStart(2, '0')}</span>` +
          `<span class="chapter">${escapeHtml(name)}</span>` +
          `<span class="batch-size pages">${state.counts[index] == null ? '—' : state.counts[index] + ' 张'}</span>` +
          `<span class="state-mark${done ? ' done' : current || problem ? '' : ' waiting'}">${mark}</span></li>`
        );
      })
      .join('');
    list.querySelector('.active-batch')?.scrollIntoView({block:'nearest'});
  }

  const journal = window.qbankJournal;
  let pollDelay = 400;
  function preferences(options) {
    pollDelay = options['logs.poll'] || 400;
    journal.configure(options);
  }
  window.addEventListener('qbank-general', event => preferences(event.detail));
  window.addEventListener('qbank-models-saved', event => {
    if (event.detail?.options) window.dispatchEvent(new CustomEvent('qbank-general',{detail:event.detail.options}));
  });
  function appendLog(phase, text, level = phase === '错误' ? 'ERROR' : 'INFO', fields = {}) {
    text = String(text).replace(/\b(?:oc_sk_|sk-)[\w.-]+/gi, '[密钥已隐藏]')
      .replace(/(?:Bearer\s+|(?:api[_ -]?key|authorization)["']?\s*[:=]\s*["']?(?:bearer\s+)?)\S+/gi, '[认证信息已隐藏]');
    journal.append({kind:'log', time:Date.now()/1000, batch:0, batches:0, ...fields, phase, level, text});
  }

  // 页面、弹窗和后台任务的异常统一显示，自动轮询持续失败时只报一次。
  let disconnected = false;
  window.addEventListener('error', () => appendLog('错误', '界面运行异常，请重试当前操作。'));
  window.addEventListener('unhandledrejection', () => appendLog('错误', '后台操作未完成，请重试当前操作。'));
  window.addEventListener('qbank-error', event => {
    const hit = String(event.detail).match(/^(模型配置|获取模型|额度查询)：(.+)$/s);
    appendLog(hit ? hit[1] : '系统', hit ? hit[2] : event.detail, 'ERROR');
  });
  window.addEventListener('qbank-usage-restored', () => appendLog('额度查询','额度查询已恢复。','SUCCESS'));

  function escapeHtml(text) {
    return String(text).replace(/[&<>"']/g, (ch) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[ch]));
  }

  /* ── 业务动作 ─────────────────────────────────────────── */

  function controls(running) {
    state.running = running;
    state.paused = false;
    const [start, pause, stop] = $$('.controls .control');
    start.disabled = running || (!demo && !state.selection);
    pause.disabled = stop.disabled = !running;
    pause.lastChild.textContent = '暂停';
    $('#choose-folder').disabled = $('#split-open').disabled = $('.batch-setting input').disabled = running;
  }

  function showSelection() {
    state.issues.clear();
    const data = state.selection;
    const rows = !data ? [] : $('.batch-setting input').checked ? data.batches :
      (data.total ? [{name:data.name, images:data.total}] : []);
    state.batchNames = rows.map(r=>r.name);
    state.counts = rows.map(r=>r.images);
    $('.folder-name').textContent = data?.name || '未选择文件夹';
    $('.path').textContent = data?.path || '请选择要处理的图片目录';
    $('.file-count b').textContent = data?.total ?? 0;
    setPercent(0);
    setBatch(0, rows.length, '待开始');
    setLive('未开始');
    setStage('待开始');
    $('.stage-count').textContent = '等待处理';
    renderBatches(state.batchNames, -1);
    controls(false);
  }

  async function pickFolder() {
    const bridge = api();
    if (!bridge) return;
    const raw = await bridge.choose_folder();
    const data = JSON.parse(raw || '{}');
    if (!data.ok) {
      if (!data.cancelled) appendLog('错误', data.error || '无法选择目录');
      return;
    }
    state.folder = data.name;
    data.total = data.images;
    state.selection = data;
    showSelection();
    appendLog('图片输入', `已选择「${data.name}」，共 ${data.total} 张图片，可分批 ${data.batches.length} 组`);
  }

  async function startRun() {
    const bridge = api();
    if (!bridge || state.running) return;
    const byFolder = $('.batch-setting input')?.checked ?? false;
    controls(true);
    let data;
    try {
      data = JSON.parse(await bridge.start_run(byFolder));
    } catch {
      data = {ok:false, error:'无法启动任务，请检查配置和目录。'};
    }
    if (!data.ok) {
      controls(false);
      appendLog('错误', data.error || '无法开始');
      return;
    }
  }

  async function togglePause() {
    const bridge = api();
    if (!bridge || !state.running) return;
    const raw = await bridge.toggle_pause();
    const data = JSON.parse(raw || '{}');
    if (!data.ok) return appendLog('错误', data.error || '无法切换暂停状态');
    state.paused = Boolean(data.paused);
    if (demo) appendLog('控制', state.paused ? '已暂停' : '继续处理', state.paused ? 'PAUSE' : 'INFO');
    setLive(state.paused ? '已暂停' : '运行中');
    const button = $$('.controls .control')[1];
    if (button) button.lastChild.textContent = state.paused ? '继续' : '暂停';
  }

  async function stopRun() {
    const bridge = api();
    if (!bridge || !state.running) return;
    const result = JSON.parse(await bridge.stop_run());
    if (!result.ok) return appendLog('错误', result.error || '结束任务失败');
    if (demo) appendLog('控制', '已请求结束，正在收尾…', 'STOP');
    setLive('结束中');
    $('.control.pause').disabled = $('.control.end').disabled = true;
  }

  /* ── 事件轮询 ─────────────────────────────────────────── */

  function handleEvent(event) {
    switch (event.kind) {
      case 'started':
        state.batches = event.batches || 0;
        setPercent(0);
        if (demo || event.resume || state.batchNames.length !== event.batches) {
          state.batchNames = [];
          state.counts = [];
        }
        state.issues.clear();
        setLive(event.resume ? '断点续跑' : '运行中');
        if (demo) appendLog('任务', `开始演示，共 ${event.batches} 批。`);
        break;
      case 'batch':
        state.batchNames[event.index] = event.name;
        renderBatches(state.batchNames.filter(Boolean), event.index);
        setBatch(event.index + 1, event.count, event.name);
        setStage('图片识别');
        $('.stage-count').textContent = '准备处理';
        if (demo) appendLog('分批处理', `开始处理「${event.name}」。`, 'INFO', {batch:event.index+1,batches:event.count});
        break;
      case 'batch_done':
        if (event.partial) state.issues.add(event.index);
        break;
      case 'progress':
        setPercent(event.percent);
        if (event.batch) setBatch(event.batch, event.batches, state.batchNames?.[event.batch - 1]);
        if (event.label) {
          setStage(event.phase || (event.label.includes('讲义') ? '生成讲义' : event.label.includes('拆题') ? '题目拆分' : '图片识别'));
          const fraction = event.label;
          const label = $('.stage-count');
          if (label) label.textContent = fraction;
        }
        break;
      case 'log':
        appendLog(event.phase || (demo ? '演示' : '系统'), event.text, event.level || 'INFO', event);
        break;
      case 'finished': {
        controls(false);
        window.dispatchEvent(new Event('qbank-finished'));
        renderBatches(state.batchNames, -1, event.summary?.completed ?? (event.cancelled ? state.batch-1 : state.batchNames.length));
        setStage('结束');
        if (event.cancelled) {
          setLive('已结束');
          if (!event.summary) appendLog('结束', '任务已被手动结束', 'STOP');
        } else {
          setPercent(100);
          setLive(event.partial || event.assemble_errors?.length ? '部分完成' : '完成');
          $('.stage-count').textContent = `共提取 ${event.n_questions || 0} 道题`;
          if (!event.summary) appendLog('任务汇总', `演示完成，共 ${event.n_questions || 0} 道题。`, 'SUCCESS');
        }
        break;
      }
      case 'failed':
        controls(false);
        window.dispatchEvent(new Event('qbank-finished'));
        if (state.batch > 0) state.issues.add(state.batch - 1);
        renderBatches(state.batchNames, -1, event.summary?.completed ?? state.batch - 1);
        setLive('失败');
        if (!event.summary) appendLog('错误', event.error || '未知错误');
        break;
      case 'state':
        if (event.running !== state.running && !state.running) {
          state.running = event.running;
        }
        if (event.paused !== state.paused) {
          state.paused = event.paused;
          const button = $$('.controls .control')[1];
          if (button && state.running) button.lastChild.textContent = state.paused ? '继续' : '暂停';
        }
        break;
      default:
        break;
    }
  }

  async function pollOnce() {
    const bridge = api();
    if (!bridge) return;
    try {
      const raw = await bridge.poll();
      const events = JSON.parse(raw || '[]');
      if (disconnected) appendLog('系统', '后台连接已恢复。', 'SUCCESS');
      disconnected = false;
      for (const event of events) {
        try { handleEvent(event); }
        catch { appendLog('错误', '未能显示一条任务消息，请核对处理结果。'); }
      }
    } catch (err) {
      if (!disconnected && !document.hidden) appendLog('错误', '暂时无法读取后台状态，正在自动重连。');
      disconnected = true;
    }
  }

  /* ── 初始化 ───────────────────────────────────────────── */

  function rewireControls() {
    const [start, pause, stop] = $$('.controls .control');
    const bind = (button, handler) => {
      if (!button) return;
      const clone = button.cloneNode(true);
      button.replaceWith(clone);
      clone.addEventListener('click', (event) => {
        event.preventDefault();
        handler();
      });
      return clone;
    };
    bind(start, startRun);
    bind(pause, togglePause);
    bind(stop, stopRun);

    const chooseOld = $('#choose-folder');
    if (chooseOld) {
      const clone = chooseOld.cloneNode(true);
      chooseOld.replaceWith(clone);
      clone.addEventListener('click', (event) => {
        event.preventDefault();
        pickFolder();
      });
    }
  }

  function boot() {
    wireWindowControls();
    rewireControls();
    journal.clear();
    $$('.stages .mi-check').forEach(icon=>icon.remove());
    showSelection();
    $('.batch-setting input').addEventListener('change', showSelection);
    async function poll() {
      await pollOnce();
      setTimeout(poll, pollDelay);
    }
    poll();
    appendLog('就绪', demo ? '演示模式，不会调用模型。' : '请选择图片文件夹，然后点「开始」');
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot, {once: true});
  } else {
    boot();
  }

  window.__qbank = {state, handleEvent, pickFolder, startRun, togglePause, stopRun, showSelection};
})();
