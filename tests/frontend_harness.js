'use strict';
// 前端状态机与配置持久化回归测试：在 Node vm 中加载真实 page.js，用受控 fetch 与假定时器复现盲审场景。
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const PAGE = path.resolve(__dirname, '..', 'mobile-print/runtime/page.js');
const source = fs.readFileSync(PAGE, 'utf8');

class Element {
  constructor(id, tag) {
    this.id = id;
    this.tagName = (tag || 'div').toUpperCase();
    this.children = [];
    this.options = [];
    this.selectedIndex = -1;
    this._value = '';
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.textContent = '';
    this.className = '';
    this.files = [];
    this.open = false;
    this.onchange = null;
    this.onclick = null;
    this._listeners = {};
  }
  get firstChild() {
    return this.children.length ? this.children[0] : null;
  }
  appendChild(child) {
    this.children.push(child);
    if (this.tagName === 'SELECT') {
      this.options.push(child);
      if (this.options.length === 1) {
        this.selectedIndex = 0;
      }
    }
    return child;
  }
  removeChild(child) {
    const index = this.children.indexOf(child);
    if (index >= 0) this.children.splice(index, 1);
    if (this.tagName === 'SELECT') {
      const optIndex = this.options.indexOf(child);
      if (optIndex >= 0) this.options.splice(optIndex, 1);
      if (this.selectedIndex >= this.options.length) this.selectedIndex = this.options.length - 1;
    }
    return child;
  }
  addEventListener(type, fn) {
    (this._listeners[type] = this._listeners[type] || []).push(fn);
  }
  removeEventListener(type, fn) {
    const list = this._listeners[type];
    if (!list) return;
    const index = list.indexOf(fn);
    if (index >= 0) list.splice(index, 1);
  }
}
Object.defineProperty(Element.prototype, 'value', {
  get() {
    if (this.tagName === 'SELECT') {
      const opt = this.options[this.selectedIndex];
      return opt ? opt.value : '';
    }
    return this._value;
  },
  set(v) {
    if (this.tagName === 'SELECT') {
      const index = this.options.findIndex(o => o.value === String(v));
      if (index >= 0) this.selectedIndex = index;
    } else {
      this._value = String(v);
    }
  },
});

const BROTHER_OPTIONS = {
  color: { default: 'mono', locked: true, choices: [{ value: 'mono', label: '黑白（设备仅支持黑白）' }] },
  quality: {
    default: '600dpi',
    choices: [
      { value: '300dpi', label: '草稿 · 300 DPI' },
      { value: '600dpi', label: '标准 · 600 DPI' },
      { value: '1200dpi', label: '高清 · 1200HQ' },
    ],
  },
  paper_size: {
    default: 'A4',
    choices: [
      { value: 'A4', label: 'A4 (210×297 mm)' },
      { value: 'A5', label: 'A5 (148×210 mm)' },
    ],
  },
  paper_type: {
    default: 'PLAIN',
    choices: [{ value: 'PLAIN', label: '普通纸', qualities: ['300dpi', '600dpi', '1200dpi'] }],
  },
  fit: { default: true },
  economode: { default: false },
};

function healthBody(queues = ['brother']) {
  return {
    queues,
    printers: {
      brother: { name: 'Brother DCP-7040', slot: '1', state: 'idle', ready: queues.includes('brother'), accepting: true, link: 'ok', severity: 'ok', reasons: [], summary: '就绪', message: '就绪', options: BROTHER_OPTIONS },
      epson: { name: 'Epson L1218', slot: '0', state: 'offline', ready: queues.includes('epson'), accepting: false, link: 'port_down', severity: 'error', reasons: [], summary: '离线', message: '离线', options: null },
    },
    service_error: null,
  };
}

function pdfFile(name = 'doc.pdf') {
  const bytes = new Uint8Array([0x25, 0x50, 0x44, 0x46, 0x2d, 0x31, 0x2e, 0x34]);
  return {
    name,
    size: 1024,
    type: 'application/pdf',
    slice() {
      return { arrayBuffer: async () => bytes.buffer.slice(0) };
    },
  };
}

function createApp({ prefs = null, session = null, storageThrows = false } = {}) {
  const elements = new Map();
  const get = (id, tag) => {
    if (!elements.has(id)) elements.set(id, new Element(id, tag));
    return elements.get(id);
  };
  ['paper-size', 'color', 'quality', 'paper-type', 'copies'].forEach(id => get(id, 'select'));
  ['fit', 'economode', 'file', 'print', 'reload', 'cancel'].forEach(id => get(id, 'input'));
  ['diag', 'diag-text', 'economode-wrap', 'quality-warn', 'opt-note', 'name', 'size', 'warn',
   'result', 'connection', 'devices', 'badge-brother', 'badge-epson', 'alert-brother',
   'alert-epson'].forEach(id => get(id));
  const copies = get('copies');
  ['1', '2', '3'].forEach(value => {
    const opt = new Element('', 'option');
    opt.value = value;
    opt.textContent = value;
    copies.appendChild(opt);
  });
  copies.value = '1';
  const radios = ['brother', 'epson'].map(name => {
    const radio = new Element('queue-' + name, 'input');
    radio.name = 'queue';
    radio.value = name;
    return radio;
  });
  const form = new Element('form', 'form');

  const doc = {
    hidden: false,
    getElementById(id) {
      return get(id);
    },
    querySelectorAll(selector) {
      if (selector === 'input[name=queue]') return radios;
      return [];
    },
    querySelector(selector) {
      if (selector === 'form') return form;
      return null;
    },
    createElement(tag) {
      return new Element('', tag);
    },
    addEventListener() {},
  };

  const store = new Map();
  if (prefs) store.set('ty-print-prefs-v1', JSON.stringify(prefs));
  const localStorage = storageThrows
    ? {
        getItem() { throw new Error('denied'); },
        setItem() { throw new Error('denied'); },
      }
    : {
        getItem(key) { return store.has(key) ? store.get(key) : null; },
        setItem(key, value) { store.set(key, String(value)); },
      };
  const sessionStore = new Map(Object.entries(session || {}));
  const sessionStorage = storageThrows
    ? {
        getItem() { throw new Error('denied'); },
        setItem() { throw new Error('denied'); },
        removeItem() { throw new Error('denied'); },
      }
    : {
        getItem(key) { return sessionStore.has(key) ? sessionStore.get(key) : null; },
        setItem(key, value) { sessionStore.set(key, String(value)); },
        removeItem(key) { sessionStore.delete(key); },
      };

  const timers = new Map();
  let timerSeq = 1;
  const setTimeoutFake = (fn, ms) => {
    const id = timerSeq++;
    timers.set(id, { fn, ms });
    return id;
  };
  const clearTimeoutFake = id => { timers.delete(id); };
  const runDelayed = ms => {
    for (const [id, timer] of [...timers.entries()]) {
      if (timer.ms === ms) {
        timers.delete(id);
        timer.fn();
        return true;
      }
    }
    return false;
  };

  const requests = [];
  const fetchFake = (url, options = {}) => {
    let resolveFn;
    let rejectFn;
    const promise = new Promise((resolve, reject) => {
      resolveFn = resolve;
      rejectFn = reject;
    });
    const entry = { url, options, aborted: false, resolved: false, resolve: resolveFn, reject: rejectFn };
    const signal = options.signal;
    if (signal) {
      const onAbort = () => {
        entry.aborted = true;
        rejectFn(Object.assign(new Error('aborted'), { name: 'AbortError' }));
      };
      if (signal.aborted) onAbort();
      else signal.addEventListener('abort', onAbort, { once: true });
    }
    requests.push(entry);
    return promise;
  };

  const context = vm.createContext({
    document: doc,
    localStorage,
    sessionStorage,
    fetch: fetchFake,
    setTimeout: setTimeoutFake,
    clearTimeout: clearTimeoutFake,
    AbortController,
    URLSearchParams,
    Uint8Array,
    Date,
    JSON,
    Promise,
    Object,
    Array,
    Math,
    Error,
    String,
    Boolean,
    Number,
    console,
  });
  vm.runInContext(source, context, { filename: PAGE });

  return {
    elements,
    get,
    radios,
    form,
    requests,
    runDelayed,
    store,
    sessionStore,
    timers,
    doc,
  };
}

function respond(entry, status, body) {
  entry.resolved = true;
  entry.resolve({
    status,
    ok: status >= 200 && status < 300,
    async json() { return body; },
    async text() { return JSON.stringify(body); },
  });
}

const tick = () => new Promise(resolve => setImmediate(resolve));
async function settle() {
  await tick();
  await tick();
}

function lastRequest(app, matcher) {
  for (let i = app.requests.length - 1; i >= 0; i--) {
    if (matcher(app.requests[i])) return app.requests[i];
  }
  return null;
}

function pendingRequest(app, matcher) {
  for (let i = app.requests.length - 1; i >= 0; i--) {
    const entry = app.requests[i];
    if (!entry.resolved && !entry.aborted && matcher(entry)) return entry;
  }
  return null;
}

async function loadReady(app) {
  const health = pendingRequest(app, r => r.url === '/api/health');
  assert(health, '应发起 /api/health');
  respond(health, 200, healthBody());
  await settle();
  return health;
}

async function chooseFile(app, file = pdfFile()) {
  app.get('file').files = [file];
  await app.get('file').onchange();
  await settle();
}

async function submit(app, expectRequest) {
  const promise = app.form.onsubmit({ preventDefault() {} });
  await settle();
  const request = pendingRequest(app, expectRequest);
  assert(request, '应发起提交请求');
  return { promise, request };
}

async function scenarioCancelDropsLatePoll403() {
  const app = createApp();
  await loadReady(app);
  await chooseFile(app);
  const { promise, request } = await submit(app, r => r.url.startsWith('/api/print/brother/1'));
  respond(request, 202, { job: 'brother-7', receipt: 'tok1', summary: 'A4' });
  await promise;
  await settle();
  assert(app.get('cancel').hidden === false, '收到凭据后应显示取消按钮');

  assert(app.runDelayed(1500), '应安排首次轮询');
  await settle();
  const poll = pendingRequest(app, r => r.url === '/api/job');
  assert(poll, '应发起轮询请求');

  const cancelPromise = app.get('cancel').onclick();
  await settle();
  const cancelReq = pendingRequest(app, r => r.url === '/api/cancel');
  assert(cancelReq, '应发起取消请求');
  assert(poll.aborted, '取消开始时必须中止在途轮询');

  // 迟到的轮询 403 不得覆盖取消结果
  respond(poll, 403, { message: '查询凭据无效或已过期' });
  await settle();
  respond(cancelReq, 200, { job: 'brother-7' });
  await cancelPromise;
  await settle();

  const text = app.get('result').textContent;
  assert.strictEqual(text, '已取消队列任务，已送入打印机的页面可能继续打印。');
  assert(!text.includes('查询凭据无效'), '不得保留迟到轮询的 403 提示');
  assert(app.get('cancel').hidden === true, '取消成功后隐藏取消按钮');
  assert(app.get('cancel').disabled === true, '取消成功后取消按钮禁用');
}

async function scenarioCancelFailureResumesPolling() {
  const app = createApp();
  await loadReady(app);
  await chooseFile(app);
  const { promise, request } = await submit(app, r => r.url.startsWith('/api/print/brother/1'));
  respond(request, 202, { job: 'brother-8', receipt: 'tok2', summary: 'A4' });
  await promise;
  await settle();

  const cancelPromise = app.get('cancel').onclick();
  await settle();
  const cancelReq = pendingRequest(app, r => r.url === '/api/cancel');
  respond(cancelReq, 409, { job: 'brother-8', done: false, state: 'processing', message: '打印中' });
  await cancelPromise;
  await settle();

  assert(app.get('result').textContent.includes('未能取消'), '应提示取消失败');
  assert(app.get('cancel').hidden === false, '可重试失败后保留取消按钮');
  assert(app.runDelayed(1500), '取消失败后应恢复同凭据轮询');
  await settle();
  assert(pendingRequest(app, r => r.url === '/api/job'), '恢复轮询应发起 /api/job');
}

async function scenarioRefreshOverlapDoesNotLeaveButtonsDisabled() {
  const app = createApp();
  await loadReady(app);
  await chooseFile(app);
  const { promise, request } = await submit(app, r => r.url.startsWith('/api/print/brother/1'));
  respond(request, 202, { job: 'brother-9', receipt: 'tok3', summary: 'A4' });
  await promise;
  await settle();

  app.get('reload').onclick();
  await settle();
  const health = pendingRequest(app, r => r.url === '/api/health');
  assert(health, '应发起刷新请求');
  assert.strictEqual(app.get('reload').disabled, true, '刷新期间刷新按钮禁用');

  const cancelPromise = app.get('cancel').onclick();
  await settle();
  const cancelReq = pendingRequest(app, r => r.url === '/api/cancel');
  respond(cancelReq, 200, { job: 'brother-9' });
  await cancelPromise;
  await settle();

  respond(health, 200, healthBody());
  await settle();

  assert.strictEqual(app.get('reload').disabled, false, '刷新结束后刷新按钮必须恢复可用');
  assert.strictEqual(app.get('cancel').disabled, true, '取消完成后取消按钮禁用');
  assert.strictEqual(app.get('print').disabled, true, '提交后清空文件，提交按钮禁用');
}

async function scenarioNewSubmitFailureNotOverwrittenByOldCompletion() {
  const app = createApp();
  await loadReady(app);
  await chooseFile(app);
  const first = await submit(app, r => r.url.startsWith('/api/print/brother/1'));
  respond(first.request, 202, { job: 'brother-1', receipt: 'tokA', summary: 'A4' });
  await first.promise;
  await settle();

  assert(app.runDelayed(1500), '应安排旧任务轮询');
  await settle();
  const oldPoll = pendingRequest(app, r => r.url === '/api/job');
  assert(oldPoll, '旧任务轮询应在途');

  // 新提交 B：立即递增 jobGen 并中止旧轮询
  await chooseFile(app, pdfFile('second.pdf'));
  const second = await submit(app, r => r.url.startsWith('/api/print/brother/1'));
  assert(oldPoll.aborted, '新提交开始必须中止旧轮询');
  respond(second.request, 507, { error: '外置盘可用空间不足 256 MiB' });
  await second.promise;
  await settle();
  assert(app.get('result').textContent.includes('外置盘可用空间不足'), '应显示新任务 B 的失败原因');

  // 旧任务 A 的完成响应随后到达，不得覆盖 B 的报错
  respond(oldPoll, 200, { done: true, state: 'completed', message: '任务已发送完成，请到打印机确认取纸', job: 'brother-1' });
  await settle();
  assert(app.get('result').textContent.includes('外置盘可用空间不足'), '旧任务迟到响应不得覆盖新任务报错');
  assert(!app.get('result').textContent.includes('任务已发送完成'), '不得显示旧任务完成提示');
  assert(app.runDelayed(1500));
  const resumed = pendingRequest(app, r => r.url === '/api/job');
  respond(resumed, 200, { done: true, state: 'completed', message: '队列已发送', job: 'brother-1' });
  await settle();
  assert(app.get('result').textContent.includes('外置盘可用空间不足'));
  assert(app.get('previous-job').textContent.includes('brother-1'));
  assert(app.get('previous-job').textContent.includes('队列已发送'));
}

async function scenarioExplicitSwitchWithFile() {
  const app = createApp();
  await loadReady(app);
  app.get('copies').value = '3';
  app.get('copies').onchange();
  await chooseFile(app);
  const reload = app.get('reload').onclick();
  const health = healthBody(['epson']);
  health.printers.epson.options = { ...BROTHER_OPTIONS, economode: null };
  respond(pendingRequest(app, r => r.url === '/api/health'), 200, health);
  await reload;
  assert(app.radios.every(r => !r.checked));
  assert(app.get('print').disabled);
  app.radios[1].checked = true;
  app.radios[1].onchange();
  assert.strictEqual(app.get('copies').value, '1');
  const next = await submit(app, r => r.url.startsWith('/api/print/epson/1'));
  respond(next.request, 202, { job: 'epson-2', receipt: 'tokB' });
  await next.promise;
  assert(!app.get('quality').disabled);
  assert(!app.get('warn').hidden);
}

async function scenarioLocalStoragePrefs() {
  const app = createApp({
    prefs: { brother: { paper_size: 'A5', quality: '1200dpi', fit: false, copies: '2' } },
  });
  await loadReady(app);
  assert.strictEqual(app.get('paper-size').value, 'A5', '应恢复保存的纸张尺寸');
  assert.strictEqual(app.get('quality').value, '1200dpi', '应恢复保存的打印质量');
  assert.strictEqual(app.get('fit').checked, false, '应恢复保存的适应纸张开关');
  assert.strictEqual(app.get('copies').value, '2', '应恢复保存的份数');

  app.get('paper-size').value = 'A4';
  app.get('paper-size').onchange();
  const saved = JSON.parse(app.store.get('ty-print-prefs-v1'));
  assert.strictEqual(saved.brother.paper_size, 'A4', '修改后应持久化到 localStorage');
  assert.strictEqual(saved.brother.quality, '1200dpi');

  // 非法偏好值回退默认，不破坏默认兼容
  const fallback = createApp({
    prefs: { brother: { paper_size: 'ZZZ', quality: '999dpi', copies: '9', fit: 'yes', color: 'color' } },
  });
  await loadReady(fallback);
  assert.strictEqual(fallback.get('paper-size').value, 'A4');
  assert.strictEqual(fallback.get('quality').value, '600dpi');
  assert.strictEqual(fallback.get('copies').value, '1');
  assert.strictEqual(fallback.get('fit').checked, true);
  assert.strictEqual(fallback.get('color').value, 'mono');

  // localStorage 不可用时安全降级
  const blocked = createApp({ storageThrows: true });
  await loadReady(blocked);
  assert.strictEqual(blocked.get('paper-size').value, 'A4', '存储异常时回退默认值');
  blocked.get('paper-size').value = 'A5';
  blocked.get('paper-size').onchange();
}

async function scenarioSessionReceiptRecovery() {
  // P3-03: 提交打印后回执写入 sessionStorage；刷新后自动恢复查询并可取消；完成或过期后自动清除
  const app = createApp();
  await loadReady(app);
  await chooseFile(app);
  const sub = await submit(app, r => r.url.startsWith('/api/print/brother/1'));
  respond(sub.request, 202, { job: 'brother-42', receipt: 'tok42', summary: 'A4' });
  await sub.promise;
  await settle();
  const savedRaw = app.sessionStore.get('ty-print-receipt-v1');
  assert(savedRaw, '提交 202 后应保存打印回执到 sessionStorage');
  const saved = JSON.parse(savedRaw);
  assert.strictEqual(saved.receipt, 'tok42');
  assert.strictEqual(saved.job, 'brother-42');
  assert(saved.pollStopAt > Date.now());

  // 模拟刷新页面：新实例从 sessionStorage 自动恢复跟踪与取消按钮
  const reloaded = createApp({ session: { 'ty-print-receipt-v1': savedRaw } });
  const restoredPoll = pendingRequest(reloaded, r => r.url === '/api/job');
  assert(restoredPoll, '页面刷新后应立即向后端确认打印任务状态');
  assert.strictEqual(restoredPoll.options.headers['X-Print-Receipt'], 'tok42');
  assert.strictEqual(reloaded.get('cancel').hidden, false);
  await loadReady(reloaded);
  respond(restoredPoll, 200, { done: true, state: 'completed', message: '已打印完成', job: 'brother-42' });
  await settle();
  assert.strictEqual(reloaded.sessionStore.has('ty-print-receipt-v1'), false, '任务完成后应清除回执');
  assert.strictEqual(reloaded.get('cancel').hidden, true);

  // 已过期的 sessionStorage 回执自动丢弃，不发 /api/job
  const expired = createApp({
    session: {
      'ty-print-receipt-v1': JSON.stringify({ receipt: 'oldTok', job: 'brother-1', pollStopAt: Date.now() - 1000 }),
    },
  });
  await loadReady(expired);
  assert(!expired.requests.some(r => r.url === '/api/job'), '过期回执不应发查询请求');
  assert.strictEqual(expired.sessionStore.has('ty-print-receipt-v1'), false, '过期回执应被清理');
}

async function main() {
  const scenarios = [
    scenarioCancelDropsLatePoll403,
    scenarioCancelFailureResumesPolling,
    scenarioRefreshOverlapDoesNotLeaveButtonsDisabled,
    scenarioNewSubmitFailureNotOverwrittenByOldCompletion,
    scenarioExplicitSwitchWithFile,
    scenarioLocalStoragePrefs,
    scenarioSessionReceiptRecovery,
  ];
  for (const scenario of scenarios) {
    await scenario();
    console.log('ok -', scenario.name);
  }
}

main().catch(err => {
  console.error(err);
  process.exit(1);
});
