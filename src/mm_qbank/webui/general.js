/* Windows 正式桌面偏好。独立预览页不加载此脚本。 */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const api = window.pywebview.api, desk = window.__qbank;
  const write = (text, level='INFO', phase='微信分章') => window.qbankJournal.append({level, phase, text});
  const style = document.createElement('style');
  style.textContent = `
    #split-feedback { overflow-wrap:anywhere; line-height:1.6; }
    #split-confirm:not(:disabled), #split-review button { cursor:pointer; }
    #split-review { width:min(470px,calc(100vw - 28px)); }
    #split-review p { padding: 12px var(--pad) 22px; font-size:14px; line-height:1.65; white-space:pre-line; overflow-wrap:anywhere; }
    #split-review footer { justify-content:flex-end; }
    #split-review .danger { background:#9a3829; color:white; border-color:#9a3829; }
    html.night { color-scheme:dark; --canvas:#131c19; --paper:#1d2925; --ink:#eff6ed; --muted:#b2c2b9; --line:#40534b; --rule:#32463c; --accent-ink:#aed693; --tint:#2a4233; --forest:#172e25; --forest-deep:#15271f; }
    .night :is(.app-shell,.topbar,.journal,.sheet,#go-quota,.quota-toggle,.quota-toggle:hover,.journal-scroll,.journal-head,.journal th,.split-foot,.selection,.local-note,.folder-art,.prefs-aside) { background-color:var(--paper) !important; color:var(--ink); border-color:var(--rule); }
    .night :is(.choose,.bare,.dismiss,.icon-btn,.split-guide,.destination,.journal-actions button,.journal-filters button,.quota-label,.quota-toggle,.quota-identity,.quota-detail p,.quota-label b,.window-btn,.state-mark,.state-mark.done,.form-switch,.source-actions button,.key-control .replace-key,.pref-help,.prefs-route li b,.order-tools button,.log-actions button,#settings-nav button) { color:var(--muted); border-color:var(--line); }
    .night :is(.choose,.source-actions button,.dismiss,.icon-btn,.dlg-btn:not(.primary),.quota-sample,.journal-filters,.log-details pre,.app-shell .journal-scroll thead th,.log-actions button,.sheet .prefs-card,.sheet .config,.sheet .go-credentials,.sheet .prefs-preview figure,.sheet .prefs-preview figcaption,#settings-quota,#split-choose) { background-color:#24332e !important; color:var(--ink); border-color:var(--line); }
    .night .sheet :is(input:not([type=checkbox],[type=range]),select,textarea,.key-preview,.preview,.model-card,.effort-map,.discover-name,.discovered-item) { background-color:#15231e !important; border-color:#4d6358; color:var(--ink); }
    .night :is(.dlg-btn.primary,.journal-filters button[aria-pressed=true],.journal tr.latest td,.batch-list li.active-batch,.prefs-route li em,.bare:hover,#settings-nav button[aria-selected=true],#settings-nav button:hover,.window-btn:not([data-win=close]):hover,.discovered-item:hover) { background-color:#37593e !important; color:#ecffdf; border-color:#648665; }
    .night #split-feedback,.night .journal tr[data-level=WARNING] td,.night .quota-low b { color:#ffcd86; }
    .night .journal tr[data-level=WARNING] td { background:#403425 !important; }
    .night .journal tr[data-level=ERROR] td { background:#422b29 !important; color:#ffbaaa; }
    .night :is(.journal .log-status svg,.journal .log-status) { color:inherit; }
    .night .journal tr[data-level=SUCCESS] .log-status,.night .quota-info button,.night .split-head h2 .mi { color:#a5d98a; }
    .night .sheet .bare:not(.replace-key)[data-action=clear-key],.night .sheet #go-clear {color:#ffa794;}
    .night .sheet button:disabled { opacity:.55; }
  `;
  document.head.append(style);
  const system = matchMedia('(prefers-color-scheme: dark)');
  const batch = document.querySelector('.batch-setting input');
  let options, deferredBatch;
  function theme() {
    const choice = options?.['general.theme'];
    document.documentElement.classList.toggle('night', choice === 'dark' || (choice === 'system' && system.matches));
  }
  system.addEventListener('change',theme);
  function select(data) {
    desk.state.folder = data.name;
    desk.state.selection = {...data,total:data.images};
    desk.showSelection();
  }
  function configure(next) {
    const changed = options?.['general.by_folder'] !== next['general.by_folder'];
    options = next;
    theme();
    if (changed) {
      const value = next['general.by_folder'] !== false;
      if (desk.state.running) deferredBatch = value;
      else if (batch.checked !== value) {
        batch.checked = value;
        desk.showSelection();
      }
    }
    const recursive = options['split.recursive'] ? '（含子文件夹）' : '';
    dialog.querySelector('.split-guide').textContent = `选择微信图片所在目录${recursive}，粘贴聊天记录后核对匹配结果。图片后的章节消息决定分组。`;
    dialog.querySelector('.local-note').textContent = options['split.mode']==='move'
      ? '确认移动后会移除原图，请仔细核对。' : '确认后复制到新的分章目录，保留原图。';
    if (dialog.open) queuePreview();
  }
  window.addEventListener('qbank-general', event => configure(event.detail));
  window.addEventListener('qbank-finished', () => {
    if (deferredBatch === undefined) return;
    // 保留刚完成的统计，选下个目录时再刷新列表。
    batch.checked = deferredBatch;
    deferredBatch = undefined;
  });

  const dialog = $('split-dialog'), chat = $('split-chat'), pick = $('split-choose'), paste = $('split-paste');
  const feedback = $('split-feedback'), preview = $('split-preview'), note = $('split-preview-note');
  const confirm = $('split-confirm'), cancel = $('split-cancel'), close = $('split-close');
  const review = document.createElement('dialog');
  review.id = 'split-review'; review.className = 'sheet'; review.setAttribute('aria-labelledby','split-review-title');
  review.innerHTML = `<header class="split-head"><h2 id="split-review-title">确认分章</h2></header>
    <p></p><footer class="split-foot"><button type="button" class="dlg-btn" id="split-back" autofocus>返回核对</button>
    <button type="button" class="dlg-btn primary" id="split-apply">确认复制</button></footer>`;
  document.body.append(review);
  const apply = $('split-apply');
  let chosen = false, revision = 0, timer, plan, busy = false;
  function show(text = '') { feedback.textContent = text; feedback.hidden = !text; }
  function reset(text) {
    clearTimeout(timer);
    ++revision;
    plan = null;
    confirm.disabled = true;
    confirm.textContent = '确认分章';
    note.textContent = text;
    preview.replaceChildren();
    show();
  }
  function empty(message) {
    const node = document.createElement('p');
    node.className = 'empty'; node.textContent = message;
    preview.replaceChildren(node);
  }
  function render(data) {
    plan = data;
    const summary = `${data.groups.length} 组 · ${data.count} 张待处理`;
    note.textContent = summary;
    const fragment = document.createDocumentFragment();
    for (const group of data.groups) {
      const details = document.createElement('details');
      details.innerHTML = '<summary class="destination"><i class="mi mi-folder" aria-hidden="true"></i><strong></strong><b></b></summary><ul></ul>';
      details.querySelector('strong').textContent = group.folder;
      details.querySelector('b').textContent = `${group.images.length} 张`;
      const list = details.querySelector('ul');
      for (const name of group.images) {
        const row = document.createElement('li');
        row.textContent = name;
        list.append(row);
      }
      details.open = !fragment.firstChild;
      fragment.append(details);
    }
    preview.replaceChildren(fragment);
    if (!data.images) empty('未识别到图片消息，请检查聊天记录。');
    const counts = `匹配 ${data.matched} 张，缺少 ${data.missing} 张，未使用 ${data.unused} 张。`;
    show((data.byTime ? '文件名未匹配，已按文件时间排序，请核对。' : '') + counts +
      (data.kept ? `未归类 ${data.kept} 张保留在原处。` : ''));
    confirm.disabled = !data.token || !data.count;
    confirm.textContent = data.mode === 'move' ? '核对并移动' : '核对并复制';
  }
  function queuePreview() {
    reset('等待核对');
    if (!chosen || !chat.value.trim()) {
      note.textContent = !chosen ? '等待选择' : '等待粘贴';
      empty(!chosen ? '请选择微信图片所在文件夹。' : '粘贴聊天记录后，这里会逐章列出图片。');
      return;
    }
    const key = revision;
    timer = setTimeout(async () => {
      try {
        const data = await api.preview_split(chat.value);
        if (key !== revision) return;
        if (!data.ok) { note.textContent = '核对失败'; show(data.error); return; }
        render(data);
      } catch {
        if (key === revision) { note.textContent = '核对失败'; show('无法核对图片，请重新选择目录。'); }
      }
    }, 180);
  }
  function take(node, type, fn) {
    node.addEventListener(type, event => { event.stopImmediatePropagation(); if (!busy) fn(); }, true);
  }
  take($('split-open'),'click', () => {dialog.showModal();queuePreview(); chat.focus();});
  take(chat,'input',queuePreview);
  take(pick,'click', async () => {
    pick.disabled = confirm.disabled = true;
    try {
      const data = await api.choose_split_folder();
      if (data.cancelled) { confirm.disabled = !plan?.token; return; }
      if (!data.ok) {show(data.error);return;}
      chosen = true;
      $('split-folder').title = $('split-folder').textContent = data.path;
      $('split-files').textContent = `${data.images} 张图片`;
      pick.textContent = '重新选择';
      queuePreview();
      if (!data.images) show('此范围内没有可处理图片，请重新选择目录。');
    } catch { show('无法打开目录选择器，请重试。'); }
    finally {pick.disabled = false;}
  });
  take(paste,'click',async () => {
    const before = chat.value;
    paste.disabled = true;
    try {
      const text = await navigator.clipboard.readText();
      if (!dialog.open || chat.value !== before || busy || review.open) return;
      if (!text.trim()) return show('剪贴板中没有文本，请先复制微信聊天记录。');
      chat.value = text;
      queuePreview();
    } catch {show('无法读取剪贴板，请在聊天记录框内按 Ctrl+V 粘贴。');}
    finally {paste.disabled = false; if (dialog.open) chat.focus();}
  });
  dialog.addEventListener('cancel', event => {if (busy) event.preventDefault();});
  dialog.addEventListener('click', event => {if (busy) event.stopImmediatePropagation();},true);
  dialog.addEventListener('close', () => reset('等待选择'));
  take(confirm,'click', () => {
    if (!plan?.token || !plan.count || busy) return;
    const move = plan.mode === 'move';
    $('split-review-title').textContent = move ? '确定移动原图？' : '确认复制分章';
    review.querySelector('p').textContent = (plan.byTime ? '文件名未匹配，本次按时间顺序分章。\n' : '') +
      `将${move?'移动':'复制'} ${plan.count} 张图片至\n${plan.target}\n\n` +
      (move ? '复制完成后会删除对应的源文件，请确认原图可以移除。' : '原文件及未匹配的图片将保留在原处。');
    apply.classList.toggle('danger',move);
    apply.textContent = move ? '确认移动原图' : '确认复制';
    review.showModal();
  });
  $('split-back').onclick = () => review.close();
  apply.onclick = async () => {
    if (busy || !plan?.token || !review.open) return;
    busy = true;
    const current = plan;
    review.close();
    for (const el of [chat,pick,paste,cancel,close,confirm]) el.disabled = true;
    show('正在整理图片，请稍候…');
    try {
      const result = await api.apply_split(current.token, current.mode === 'move');
      if (!result.ok) {
        reset('分章未完成');show(result.error);write(result.error,'ERROR');return;
      }
      const action = result.mode === 'move' ? '移动' : '复制';
      write(`已${action} ${result.images} 张图片至 ${result.path}`, 'SUCCESS');
      if (result.selection && !desk.state.running) {
        batch.checked = true;
        select(result.selection);
      }
      dialog.close();
      chat.value = '';
      chosen = false;
      $('split-folder').textContent = '尚未选择图片文件夹'; $('split-folder').removeAttribute('title');
      $('split-files').textContent = '';pick.textContent = '选择文件夹';
    } catch {
      reset('请检查目录');
      show('未能确认分章结果，请核对输出文件夹后再操作。');write(feedback.textContent,'ERROR');
    } finally {
      for (const el of [chat,pick,paste,cancel,close]) el.disabled = false;
      busy = false;
    }
  };
  api.general_state().then(data => {
    if (!options) window.dispatchEvent(new CustomEvent('qbank-general',{detail:data.options || {}}));
    if (data.selection?.ok && !desk.state.selection && !desk.state.running) select(data.selection);
  }).catch(() => write('无法载入窗口偏好，请重新打开软件。','WARNING','通用设置'));
})();
