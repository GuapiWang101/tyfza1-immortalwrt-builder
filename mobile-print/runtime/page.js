'use strict';
const byId = id => document.getElementById(id);
const choices = [...document.querySelectorAll('input[name=queue]')];
const file = byId('file'), send = byId('print'), refresh = byId('reload');
const selected = () => choices.find(r => r.checked && !r.disabled);
const cancel = byId('cancel');
const diag = byId('diag'), diagText = byId('diag-text');
const paperSize = byId('paper-size'), colorSel = byId('color'), qualitySel = byId('quality');
const paperTypeSel = byId('paper-type'), fitCheck = byId('fit'), ecoCheck = byId('economode');
const ecoWrap = byId('economode-wrap'), qualityWarn = byId('quality-warn'), optNote = byId('opt-note');
const copiesSel = byId('copies');
const previousJob = byId('previous-job');
let trackedJob = '', separateJob = false;
let submitting = false, canceling = false, refreshing = false;
let valid = false, mime = '', receipt = '', pollTimer = null, pollStopAt = 0;
let jobGen = 0, pollAbort = null, healthSeq = 0, healthAbort = null;
let available = new Set();
let printerOptions = {}, lastOptModel = '';

const PREFS_KEY = 'ty-print-prefs-v1';
const RECEIPT_KEY = 'ty-print-receipt-v1';
function loadPrefs() {
  try {
    const raw = localStorage.getItem(PREFS_KEY);
    const parsed = raw ? JSON.parse(raw) : null;
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
  } catch (e) {
    return {};
  }
}
function savePrefs() {
  try {
    localStorage.setItem(PREFS_KEY, JSON.stringify(prefs));
  } catch (e) {
    // 隐私模式或存储不可用时静默降级为仅本次会话生效
  }
}
function saveReceipt(entry) {
  if (typeof sessionStorage === 'undefined') return;
  try {
    if (!entry || !entry.receipt) sessionStorage.removeItem(RECEIPT_KEY);
    else sessionStorage.setItem(RECEIPT_KEY, JSON.stringify(entry));
  } catch (e) {
    // 会话存储不可用时静默降级为仅内存态跟踪
  }
}
function loadReceipt() {
  if (typeof sessionStorage === 'undefined') return null;
  try {
    const raw = sessionStorage.getItem(RECEIPT_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return null;
    if (typeof parsed.receipt !== 'string' || !parsed.receipt) return null;
    if (typeof parsed.pollStopAt !== 'number' || !Number.isFinite(parsed.pollStopAt) || parsed.pollStopAt <= Date.now()) {
      sessionStorage.removeItem(RECEIPT_KEY);
      return null;
    }
    return {
      receipt: parsed.receipt,
      job: typeof parsed.job === 'string' ? parsed.job : '',
      pollStopAt: parsed.pollStopAt,
    };
  } catch (e) {
    return null;
  }
}
function clearReceipt() {
  receipt = '';
  cancel.hidden = true;
  saveReceipt(null);
}
let prefs = loadPrefs();
function modelPrefs(model) {
  const entry = prefs[model];
  return entry && typeof entry === 'object' && !Array.isArray(entry) ? entry : {};
}
function rememberOptions(model) {
  if (!model || !printerOptions[model]) return;
  prefs[model] = {
    paper_size: paperSize.value,
    color: colorSel.value,
    quality: qualitySel.value,
    paper_type: paperTypeSel.value,
    fit: !!fitCheck.checked,
    economode: !!ecoCheck.checked,
    copies: copiesSel.value,
  };
  savePrefs();
}

function withTimeout(timeoutMs, externalSignal) {
  const controller = new AbortController();
  const onAbort = () => controller.abort();
  if (externalSignal) {
    if (externalSignal.aborted) controller.abort();
    else externalSignal.addEventListener('abort', onAbort, { once: true });
  }
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  return {
    signal: controller.signal,
    done() {
      clearTimeout(timer);
      if (externalSignal) externalSignal.removeEventListener('abort', onAbort);
    },
  };
}

function fillSelect(sel, choices, preferred, fallback) {
  const list = Array.isArray(choices) ? choices : [];
  while (sel.firstChild) sel.removeChild(sel.firstChild);
  list.forEach(item => {
    const opt = document.createElement('option');
    opt.value = item.value;
    opt.textContent = item.label;
    sel.appendChild(opt);
  });
  const values = list.map(i => i.value);
  if (preferred && values.includes(preferred)) sel.value = preferred;
  else if (fallback && values.includes(fallback)) sel.value = fallback;
  else if (values.length) sel.value = values[0];
}

function selectedLabel(sel) {
  const opt = sel && sel.options && sel.selectedIndex >= 0 ? sel.options[sel.selectedIndex] : null;
  return opt ? opt.textContent : '';
}

function currentTypeEntry(opts) {
  const types = (opts && opts.paper_type && opts.paper_type.choices) || [];
  return types.find(t => t.value === paperTypeSel.value) || null;
}

function rebuildPaperSizes(opts, preferred) {
  const typeEntry = currentTypeEntry(opts);
  const excluded = typeEntry && Array.isArray(typeEntry.exclude_sizes) ? typeEntry.exclude_sizes : [];
  const allSizes = (opts.paper_size && opts.paper_size.choices) || [];
  const filtered = excluded.length ? allSizes.filter(s => !excluded.includes(s.value)) : allSizes;
  fillSelect(paperSize, filtered, preferred, opts.paper_size && opts.paper_size.default);
}

function rebuildQuality(opts, preferred) {
  const typeEntry = currentTypeEntry(opts);
  const allowed = typeEntry && Array.isArray(typeEntry.qualities) ? typeEntry.qualities : null;
  const qLabels = (typeEntry && typeEntry.quality_labels) || {};
  const allQuals = (opts.quality && opts.quality.choices) || [];
  const filtered = (allowed ? allQuals.filter(q => allowed.includes(q.value)) : allQuals)
    .map(q => ({ value: q.value, label: qLabels[q.value] || q.label }));
  fillSelect(qualitySel, filtered, preferred, opts.quality && opts.quality.default);
}

function updateOptNote() {
  const cur = selected();
  const model = cur ? cur.value : '';
  const opts = model ? printerOptions[model] : null;
  const isHigh = (model === 'brother' && qualitySel.value === '1200dpi') ||
                 (model === 'epson' && qualitySel.value === 'HIGH');
  qualityWarn.hidden = !isHigh;
  if (!model || !opts) {
    optNote.textContent = '单面打印 · 参数随当前打印机自动匹配';
    return;
  }
  const parts = [
    '当前：' + (paperSize.value || 'A4'),
    colorSel.value === 'color' ? '彩色' : '黑白',
    selectedLabel(qualitySel),
    selectedLabel(paperTypeSel),
    fitCheck.checked ? '适应纸张' : '原尺寸',
  ];
  if (model === 'brother' && ecoCheck.checked) parts.push('省粉');
  parts.push(copiesSel.value + ' 份');
  optNote.textContent = parts.filter(Boolean).join(' · ');
}

function syncOptions() {
  const cur = selected();
  const model = cur ? cur.value : '';
  const opts = model ? printerOptions[model] : null;
  if (!model || !opts) {
    lastOptModel = '';
    update();
    return;
  }
  const sameModel = model === lastOptModel;
  const saved = modelPrefs(model);
  const prevSize = paperSize.value;
  const prevColor = colorSel.value;
  const prevType = paperTypeSel.value;
  const prevQual = qualitySel.value;
  const pickSaved = (key, current, fallback) => (sameModel ? current : (typeof saved[key] === 'string' ? saved[key] : fallback));
  fillSelect(colorSel, opts.color && opts.color.choices,
    pickSaved('color', prevColor, opts.color && opts.color.default), opts.color && opts.color.default);
  fillSelect(paperTypeSel, opts.paper_type && opts.paper_type.choices,
    pickSaved('paper_type', prevType, undefined), opts.paper_type && opts.paper_type.default);
  rebuildPaperSizes(opts, pickSaved('paper_size', prevSize, undefined));
  rebuildQuality(opts, pickSaved('quality', prevQual, opts.quality && opts.quality.default));
  if (!sameModel) {
    fitCheck.checked = typeof saved.fit === 'boolean' ? saved.fit : (opts.fit ? !!opts.fit.default : true);
    ecoCheck.checked = typeof saved.economode === 'boolean' ? saved.economode : (opts.economode ? !!opts.economode.default : false);
    copiesSel.value = ['1', '2', '3'].includes(saved.copies) ? saved.copies : '1';
  }
  lastOptModel = model;
  update();
}

function buildPrintQuery(model) {
  const opts = printerOptions[model];
  if (!opts) return '';
  const params = new URLSearchParams();
  if (paperSize.value) params.set('paper_size', paperSize.value);
  if (colorSel.value) params.set('color', colorSel.value);
  if (qualitySel.value) params.set('quality', qualitySel.value);
  if (paperTypeSel.value) params.set('paper_type', paperTypeSel.value);
  params.set('fit', fitCheck.checked ? '1' : '0');
  if (opts.economode) params.set('economode', ecoCheck.checked ? '1' : '0');
  const qs = params.toString();
  return qs ? '?' + qs : '';
}

function setDiag(lines, open = false) {
  const clean = (lines || []).filter(Boolean);
  if (!clean.length) {
    diag.hidden = true;
    diag.open = false;
    diagText.textContent = '';
    return;
  }
  diagText.textContent = clean.join('\n');
  diag.hidden = false;
  if (open) diag.open = true;
}

function stopPoll() {
  if (pollTimer !== null) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
  if (pollAbort) {
    pollAbort.abort();
    pollAbort = null;
  }
}

function renderPrinters(printers) {
  const detailLines = [];
  choices.forEach(r => {
    const info = printers && printers[r.value];
    const badge = byId('badge-' + r.value);
    const alert = byId('alert-' + r.value);
    if (!info) {
      if (badge) { badge.textContent = '未接入'; badge.className = 'badge'; }
      if (alert) { alert.hidden = true; alert.textContent = ''; alert.className = 'printer-alert'; }
      return;
    }
    const sev = info.severity === 'error' ? 'error' : (info.severity === 'warn' ? 'warn' : 'ok');
    if (badge) {
      badge.textContent = info.summary || (sev === 'ok' ? '就绪' : '异常');
      badge.className = 'badge ' + sev;
    }
    const hasAlert = sev !== 'ok' || info.last_error || info.state === 'offline' || info.state === 'stopped';
    if (alert) {
      if (hasAlert) {
        let msg = info.message || info.last_error || '设备存在异常';
        if (info.last_error && !msg.includes(info.last_error)) {
          msg += '；近期报错：' + info.last_error;
        }
        alert.textContent = msg;
        alert.className = 'printer-alert ' + (sev === 'error' ? 'error' : 'warn');
        alert.hidden = false;
      } else {
        alert.hidden = true;
        alert.textContent = '';
        alert.className = 'printer-alert';
      }
    }
    if (hasAlert) {
      const parts = ['[' + (info.name || r.value) + '] ' + (info.summary || info.state)];
      if (info.reasons && info.reasons.length) parts.push('原因码: ' + info.reasons.join(', '));
      if (info.link && info.link !== 'unknown') parts.push('端口链路: ' + info.link);
      if (info.cups_message) parts.push('服务消息: ' + info.cups_message);
      if (info.last_error) parts.push('近期报错: ' + info.last_error + (info.error_age_s != null ? ' (' + info.error_age_s + 's前)' : ''));
      detailLines.push(parts.join(' · '));
    }
  });
  return detailLines;
}

function announceJob(message, cls) {
  if (!separateJob) return announce('result', message, cls);
  previousJob.hidden = false;
  announce('previous-job', '上一任务 ' + trackedJob + ' · ' + message, cls);
}

function showJobPayload(data) {
  const cls = data.done
    ? (data.state === 'completed'
        ? (data.severity === 'error' ? 'error' : (data.severity === 'warn' ? 'warn' : 'success'))
        : 'error')
    : (data.severity === 'error' ? 'error' : (data.severity === 'warn' ? 'warn' : ''));
  announceJob(data.message || '任务状态已更新。', cls);
  const lines = [];
  if (data.severity === 'error' || data.severity === 'warn' || data.state === 'aborted' || data.state === 'stopped' || data.last_error) {
    lines.push('[' + (data.job || '任务') + '] ' + (data.state || 'unknown'));
    if (data.reasons && data.reasons.length) lines.push('任务原因码: ' + data.reasons.join(', '));
    if (data.cups_message) lines.push('服务消息: ' + data.cups_message);
    if (data.last_error) lines.push('近期报错: ' + data.last_error);
    if (data.printer_reasons && data.printer_reasons.length) lines.push('设备原因码: ' + data.printer_reasons.join(', '));
    if (!separateJob) setDiag(lines, data.severity === 'error' || data.state === 'aborted' || data.state === 'stopped');
  }
  if (data.done) {
    stopPoll();
    clearReceipt();
    update();
    if (data.state === 'aborted' || data.printer_state === 'stopped' || data.printer_state === 'offline') {
      queues(true);
    }
  }
}

async function pollJob() {
  stopPoll();
  if (!receipt || submitting || canceling) return;
  if (Date.now() > pollStopAt) {
    clearReceipt();
    announceJob('状态跟踪已超时（5 分钟），请直接核对打印机。', 'warn');
    update();
    return;
  }
  if (document.hidden) {
    pollTimer = setTimeout(pollJob, 4000);
    return;
  }
  const myGen = jobGen;
  const myReceipt = receipt;
  const controller = new AbortController();
  const reqTimeout = withTimeout(6000, controller.signal);
  pollAbort = controller;
  try {
    const r = await fetch('/api/job', {
      cache: 'no-store',
      headers: {'X-Print-Receipt': myReceipt},
      signal: reqTimeout.signal
    });
    if (myGen !== jobGen || receipt !== myReceipt || canceling || submitting || controller.signal.aborted) return;
    if (r.status === 403 || r.status === 404) {
      let msg = r.status === 404 ? '任务记录已过期，请直接核对打印机。' : '查询凭据已过期，请直接核对打印机。';
      try {
        const body = await r.json();
        if (body && body.message) msg = body.message;
      } catch {}
      if (myGen !== jobGen || receipt !== myReceipt || canceling || submitting || controller.signal.aborted) return;
      stopPoll();
      clearReceipt();
      announceJob(msg, 'warn');
      update();
      return;
    }
    if (r.ok) {
      const data = await r.json();
      if (myGen !== jobGen || receipt !== myReceipt || canceling || submitting || controller.signal.aborted) return;
      showJobPayload(data);
      if (data.done) return;
    }
  } catch (err) {
    if (controller.signal.aborted) return;
    // 瞬时网络抖动或单次超时允许继续下一次查询
  } finally {
    reqTimeout.done();
    if (pollAbort === controller) pollAbort = null;
  }
  if (myGen === jobGen && receipt === myReceipt && !canceling && !submitting && !controller.signal.aborted) {
    if (Date.now() < pollStopAt) {
      pollTimer = setTimeout(pollJob, 2500);
    } else {
      clearReceipt();
      announceJob('状态跟踪已超时（5 分钟），请直接核对打印机。', 'warn');
      update();
    }
  }
}

document.addEventListener('visibilitychange', () => {
  if (!document.hidden && receipt && !submitting && !canceling && Date.now() < pollStopAt) pollJob();
});

cancel.onclick = async () => {
  if (submitting || canceling || !receipt) return;
  const myGen = jobGen;
  const myReceipt = receipt;
  const reqTimeout = withTimeout(10000);
  canceling = true;
  // 取消期间暂停轮询，避免迟到的轮询 403 覆盖取消结果；失败时在 finally 中恢复同一凭据轮询。
  stopPoll();
  update();
  try {
    const r = await fetch('/api/cancel', {
      method: 'POST',
      headers: {'X-Print-Request': 'local', 'X-Print-Receipt': myReceipt},
      signal: reqTimeout.signal,
    });
    if (myGen !== jobGen || receipt !== myReceipt) return;
    if (r.ok) {
      stopPoll();
      clearReceipt();
      announceJob('已取消队列任务，已送入打印机的页面可能继续打印。','success');
    } else {
      let body = null;
      let msg = '未能取消，任务可能已完成或撤销权限已过期。';
      try {
        body = await r.json();
        if (body && body.message) msg = '未能取消：' + body.message;
      } catch {}
      if (myGen !== jobGen || receipt !== myReceipt) return;
      announceJob(msg, 'error');
      const shouldClear = r.status === 403 || r.status === 404 || (r.status === 409 && body && body.done === true);
      if (shouldClear) {
        stopPoll();
        clearReceipt();
      }
    }
  } catch {
    if (myGen !== jobGen || receipt !== myReceipt) return;
    announceJob('连接中断或超时，取消结果未知，请核对打印机。','error');
  } finally {
    reqTimeout.done();
    canceling = false;
    if (myGen === jobGen && receipt === myReceipt && receipt) {
      pollTimer = setTimeout(pollJob, 1500);
    }
    update();
  }
};

async function detectType(f) {
  const head = new Uint8Array(await f.slice(0, 8).arrayBuffer());
  const types = [
    ['application/pdf', [37, 80, 68, 70, 45]],
    ['image/jpeg', [255, 216, 255]],
    ['image/png', [137, 80, 78, 71, 13, 10, 26, 10]]
  ];
  const found = types.find(([, bytes]) => bytes.every((b, i) => head[i] === b));
  if (!found) return '';
  const declared = f.type === 'image/jpg' ? 'image/jpeg' : f.type;
  return ['', 'application/octet-stream', found[0]].includes(declared) ? found[0] : '';
}

function announce(id, msg, cls = '') {
  byId(id).textContent = msg;
  byId(id).className = cls;
}

function resetFile() {
  valid = false;
  mime = '';
  byId('name').textContent = '选择 PDF 或图片';
  byId('size').textContent = 'PDF、JPEG 或 PNG，最大 16 MiB';
}

// 单一状态计算函数：提交态、取消态、刷新态统一决定所有控件禁用状态。
function update() {
  choices.forEach(r => { r.disabled = submitting || refreshing || !available.has(r.value); });
  const cur = selected();
  const model = cur ? cur.value : '';
  const opts = model ? printerOptions[model] : null;
  const hasOpts = !!opts;
  const locked = submitting;
  byId('warn').hidden = model !== 'epson';
  send.disabled = submitting || canceling || refreshing || !valid || !cur;
  cancel.disabled = submitting || canceling || !receipt;
  refresh.disabled = submitting || refreshing;
  file.disabled = submitting;
  const devices = byId('devices');
  if (devices) devices.disabled = submitting;
  copiesSel.disabled = submitting || !cur;
  paperSize.disabled = locked || !hasOpts;
  qualitySel.disabled = locked || !hasOpts;
  paperTypeSel.disabled = locked || !hasOpts;
  fitCheck.disabled = locked || !hasOpts;
  if (hasOpts) {
    colorSel.disabled = locked || !!(opts.color && opts.color.locked);
    const hasEco = !!opts.economode;
    ecoWrap.hidden = !hasEco;
    ecoCheck.disabled = locked || !hasEco;
    if (!hasEco) ecoCheck.checked = false;
  } else {
    colorSel.disabled = true;
    ecoWrap.hidden = true;
    ecoCheck.disabled = true;
  }
  updateOptNote();
}

async function queues(keepDiag = false) {
  const mySeq = ++healthSeq;
  if (healthAbort) healthAbort.abort();
  const controller = new AbortController();
  const reqTimeout = withTimeout(8000, controller.signal);
  healthAbort = controller;
  refreshing = true;
  update();
  announce('connection', '正在获取打印队列…');
  try {
    const response = await fetch('/api/health', { cache: 'no-store', signal: reqTimeout.signal });
    if (mySeq !== healthSeq || controller.signal.aborted) return;
    let data = null;
    try { data = await response.json(); } catch {}
    if (mySeq !== healthSeq || controller.signal.aborted) return;
    if (!data) throw Error('offline');
    const availableList = Array.isArray(data.queues) ? data.queues : [];
    const printers = data.printers || {};
    printerOptions = {};
    Object.keys(printers).forEach(k => {
      if (printers[k] && printers[k].options) printerOptions[k] = printers[k].options;
    });
    const lines = renderPrinters(printers);
    if (data.service_error) lines.unshift('服务状态: ' + data.service_error);
    if (!receipt && !keepDiag) setDiag(lines, !availableList.length && lines.length > 0);
    available = new Set(availableList);
    refreshing = false;
    // 先刷新控件可用状态，selected() 才能解析出可用队列
    update();
    const ready = choices.filter(r => !r.disabled);
    if (!ready.length) {
      syncOptions();
      announce('connection', data.service_error || '当前无可用打印队列，请查看上方设备报错。', 'error');
      return;
    }
    if (!selected() && file.files[0]) {
      choices.forEach(r => { r.checked = false; });
      syncOptions();
      announce('connection', '文件已保留，请重新选择可用的打印机。', 'warn');
      return;
    }
    if (!selected()) ready[0].checked = true;
    syncOptions();
    const warnCount = Object.values(printers).filter(p => p && p.severity === 'warn').length;
    const errCount = Object.values(printers).filter(p => p && p.severity === 'error').length;
    if (errCount > 0) {
      announce('connection', ready.length + ' 个队列可用，另有 ' + errCount + ' 台设备异常，请留意提示。', 'warn');
    } else if (warnCount > 0) {
      announce('connection', ready.length + ' 个队列可接收任务（含提醒，详见设备卡片）', 'warn');
    } else {
      announce('connection', ready.length + ' 个队列可接收任务', 'success');
    }
  } catch (err) {
    if (mySeq !== healthSeq || controller.signal.aborted) return;
    printerOptions = {};
    available = new Set();
    refreshing = false;
    update();
    syncOptions();
    renderPrinters({});
    if (!keepDiag) setDiag([], false);
    announce('connection', '未连接到打印服务，请检查设备后刷新。', 'error');
  } finally {
    reqTimeout.done();
    if (healthAbort === controller) healthAbort = null;
    if (mySeq === healthSeq) {
      refreshing = false;
      update();
    }
  }
}

file.onchange = async () => {
  const f = file.files[0];
  if (receipt) separateJob = true;
  valid = false;
  mime = '';
  update();
  if (f && f.size > 0 && f.size <= 16 * 1024 * 1024) {
    try {
      const detected = await detectType(f);
      if (file.files[0] !== f) return;
      mime = detected;
      valid = !!detected;
    } catch {
      if (file.files[0] === f) announce('result', '文件读取失败，请重新选择。', 'error');
      return;
    }
  }
  byId('name').textContent = f?.name || '选择 PDF 或图片';
  byId('size').textContent = f ? (f.size < 1048576 ? Math.ceil(f.size / 1024) + ' KiB' : (f.size / 1048576).toFixed(2) + ' MiB') + ' · 点击更换' : 'PDF、JPEG 或 PNG，最大 16 MiB';
  if (f && !valid) announce('result', '请使用非空的 PDF、JPEG 或 PNG，最大 16 MiB。', 'error');
  else announce('result','提交前请确认目标打印机已装纸。');
  update();
};

choices.forEach(r => { r.onchange = () => { syncOptions(); update(); }; });
paperTypeSel.onchange = () => {
  const cur = selected();
  const opts = cur ? printerOptions[cur.value] : null;
  if (opts) {
    rebuildPaperSizes(opts, paperSize.value);
    rebuildQuality(opts, qualitySel.value);
  }
  updateOptNote();
  rememberOptions(cur ? cur.value : '');
};
[paperSize, colorSel, qualitySel, fitCheck, ecoCheck, copiesSel].forEach(el => {
  el.onchange = () => {
    updateOptNote();
    const cur = selected();
    rememberOptions(cur ? cur.value : '');
  };
});
refresh.onclick = () => queues(false);

document.querySelector('form').onsubmit = async e => {
  e.preventDefault();
  if (send.disabled || submitting) return;
  const model = selected().value, f = file.files[0];
  const qs = buildPrintQuery(model);
  const reqTimeout = withTimeout(65000);
  // 发起新提交时立即递增 jobGen 并中止旧轮询，旧任务迟到响应不得覆盖新任务结果。
  jobGen += 1;
  const myGen = jobGen;
  stopPoll();
  submitting = true;
  announce('result','正在提交，请勿重复操作…');
  update();
  try {
    const r = await fetch('/api/print/' + model + '/' + copiesSel.value + qs, {
      method: 'POST',
      headers: {'X-Print-Request': 'local', 'Content-Type': mime},
      body: f,
      signal: reqTimeout.signal,
    });
    if (myGen !== jobGen) return;
    if (r.status === 202) {
      const payload = await r.json().catch(() => ({}));
      if (myGen !== jobGen) return;
      const job = payload && payload.job ? payload.job : '';
      const issued = payload && payload.receipt ? payload.receipt : '';
      const summary = payload && payload.summary ? payload.summary : '';
      setDiag([], false);
      stopPoll();
      receipt = issued;
      trackedJob = job;
      separateJob = false;
      previousJob.hidden = true;
      previousJob.textContent = '';
      cancel.hidden = !receipt;
      cancel.textContent = job ? ('取消任务 ' + job) : '取消任务';
      file.value = '';
      resetFile();
      const tail = summary ? ('（' + summary + '）') : '';
      const label = job || '（未返回编号）';
      if (receipt) {
        announce('result', '已进入队列 ' + label + tail + '，正在跟踪打印状态…', 'success');
        pollStopAt = Date.now() + 300000;
        saveReceipt({ receipt, job, pollStopAt });
        pollTimer = setTimeout(pollJob, 1500);
      } else {
        saveReceipt(null);
        announce('result', '已进入队列 ' + label + tail + '，服务未返回跟踪凭据，请直接核对打印机。', 'warn');
      }
    } else {
      let serverMsg = '';
      try {
        const body = await r.json();
        if (body && (body.error || body.detail)) {
          serverMsg = body.error || '';
          const lines = [];
          if (body.error) lines.push(body.error);
          if (body.reasons && body.reasons.length) lines.push('原因码: ' + body.reasons.join(', '));
          if (body.detail) lines.push('服务详情: ' + body.detail);
          setDiag(lines, true);
        }
      } catch {}
      const errors = {400:'文件内容为空或请求无效。',403:'请用路由器局域网 IP 打开本页。',408:'上传超时，请重试。',413:'文件超过 16 MiB。',415:'文件格式不支持。',507:'外置盘可用空间不足。'};
      announce('result', serverMsg || errors[r.status] || '服务未确认提交，请先检查队列，避免重复打印。', 'error');
      if (r.status === 503) queues(true);
    }
  } catch {
    if (myGen === jobGen) {
      announce('result','连接中断或超时，任务结果未知。请先检查打印机再决定是否重试。','error');
    }
  } finally {
    reqTimeout.done();
    submitting = false;
    if (myGen === jobGen && receipt && !pollTimer) {
      pollTimer = setTimeout(pollJob, 1500);
    }
    update();
  }
};
const restoredReceipt = loadReceipt();
if (restoredReceipt) {
  receipt = restoredReceipt.receipt;
  trackedJob = restoredReceipt.job;
  pollStopAt = restoredReceipt.pollStopAt;
  separateJob = false;
  cancel.hidden = false;
  cancel.textContent = trackedJob ? ('取消任务 ' + trackedJob) : '取消任务';
  announce('result', '正在恢复打印任务 ' + (trackedJob || '（查询中）') + ' 的状态…');
  update();
  pollJob();
}
queues();
