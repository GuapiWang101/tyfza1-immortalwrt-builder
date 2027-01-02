'use strict';
// 扫描页前端状态机回归测试：在 Node vm 中加载真实 scan.js，用受控 fetch 与假定时器复现扫描、取消、恢复与复印场景。
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const SCAN = path.resolve(__dirname, '..', 'mobile-print/runtime/scan.js');
const source = fs.readFileSync(SCAN, 'utf8');
const ID = 'a'.repeat(32);
const ID2 = 'b'.repeat(32);

class Element {
  constructor(id, tag, type) {
    this.id = id;
    this.tagName = (tag || 'div').toUpperCase();
    this.type = type || '';
    this.children = [];
    this.options = this.tagName === 'SELECT' ? [] : undefined;
    this.selectedIndex = -1;
    this._value = '';
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.textContent = '';
    this.className = '';
    this.min = '';
    this.max = '';
    this.src = '';
    this.href = '';
    this.alt = '';
    this.onclick = null;
    this.oninput = null;
    this.onsubmit = null;
    this.attributes = {};
    this.clicks = 0;
  }
  get firstChild() { return this.children.length ? this.children[0] : null; }
  appendChild(child) {
    this.children.push(child);
    if (this.tagName === 'SELECT') {
      this.options.push(child);
      if (this.options.length === 1) this.selectedIndex = 0;
    }
    return child;
  }
  removeChild(child) {
    const index = this.children.indexOf(child);
    if (index >= 0) this.children.splice(index, 1);
    return child;
  }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
  removeAttribute(name) {
    delete this.attributes[name];
    if (name === 'src') this.src = '';
  }
  querySelector() { return (this.options || [])[this.options.length - 1] || null; }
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
    } else this._value = String(v);
  },
});

function createApp({ store: initial = {}, storageThrows = false } = {}) {
  const elements = new Map();
  const get = (id, tag, type) => {
    if (!elements.has(id)) elements.set(id, new Element(id, tag, type));
    return elements.get(id);
  };
  const select = (id, values, selected = 0) => {
    const el = get(id, 'select');
    values.forEach(value => {
      const opt = new Element('', 'option');
      opt.value = value;
      opt.textContent = value;
      el.appendChild(opt);
    });
    el.selectedIndex = selected;
  };
  select('source', ['Platen', 'Feeder']);
  select('paper', ['A4', 'A5', 'Letter', 'Legal']);
  select('color', ['Grayscale8', 'RGB24', 'BlackAndWhite1']);
  select('dpi', ['100', '150', '200', '300', '400', '600'], 3);
  select('format', ['pdf', 'jpg', 'png']);
  const number = (id, min, max, value, type = 'number') => {
    const el = get(id, 'input', type);
    Object.assign(el, { min: String(min), max: String(max) });
    el.value = value;
  };
  number('pages', 1, 35, '1');
  number('copies', 1, 99, '1');
  number('brightness', -50, 50, '0', 'range');
  number('contrast', -50, 50, '0', 'range');
  get('ocr', 'input', 'checkbox');
  ['device', 'result', 'feedback', 'feed-note', 'bright-value', 'contrast-value', 'options', 'print', 'scan-copy',
   'cancel', 'discard', 'output', 'copy', 'save', 'preview', 'counter', 'prev', 'next', 'pdf', 'picture', 'zip',
   'txt', 'thumbs', 'reload', 'scan'].forEach(id => get(id));

  const doc = {
    getElementById: id => get(id),
    createElement: tag => new Element('', tag),
  };
  const store = new Map(Object.entries(initial));
  const localStorage = storageThrows ? {
    getItem() { throw new Error('denied'); },
    setItem() { throw new Error('denied'); },
  } : {
    getItem: key => (store.has(key) ? store.get(key) : null),
    setItem: (key, value) => { store.set(key, String(value)); },
  };

  const timers = new Map();
  let timerSeq = 1;
  const setTimeoutFake = (fn, ms) => { const id = timerSeq++; timers.set(id, { fn, ms }); return id; };
  const clearTimeoutFake = id => { timers.delete(id); };
  const runDelayed = ms => {
    for (const [id, timer] of [...timers.entries()]) {
      if (timer.ms === ms) { timers.delete(id); timer.fn(); return true; }
    }
    return false;
  };
  const hasTimer = ms => [...timers.values()].some(t => t.ms === ms);

  const requests = [];
  const fetchFake = (url, options = {}) => {
    let resolveFn;
    let rejectFn;
    const promise = new Promise((resolve, reject) => { resolveFn = resolve; rejectFn = reject; });
    const entry = {
      url, options, aborted: false, resolved: false, resolve: resolveFn, reject: rejectFn,
      method: options.method || 'GET',
      body: options.body ? JSON.parse(options.body) : null,
    };
    if (options.signal) {
      options.signal.addEventListener('abort', () => {
        entry.aborted = true;
        rejectFn(Object.assign(new Error('aborted'), { name: 'AbortError' }));
      }, { once: true });
    }
    requests.push(entry);
    return promise;
  };

  const context = vm.createContext({
    document: doc, localStorage, fetch: fetchFake, setTimeout: setTimeoutFake, clearTimeout: clearTimeoutFake,
    AbortController, console,
  });
  vm.runInContext(source, context, { filename: SCAN });
  return { get, store, requests, runDelayed, hasTimer, timers };
}

function respond(entry, status, body) {
  entry.resolved = true;
  entry.resolve({ status, ok: status >= 200 && status < 300, async json() { return body; } });
}
const tick = () => new Promise(resolve => setImmediate(resolve));
async function settle() { await tick(); await tick(); await tick(); }

function pending(app, matcher) {
  for (let i = app.requests.length - 1; i >= 0; i--) {
    const entry = app.requests[i];
    if (!entry.resolved && !entry.aborted && matcher(entry)) return entry;
  }
  return null;
}
const isDevice = r => r.url === '/api/scan' && r.method === 'GET';
const isStart = r => r.url === '/api/scan' && r.method === 'POST';
const isPoll = id => r => r.url === '/api/scan/' + id && r.method === 'GET';
const isAction = (id, name) => r => r.url === '/api/scan/' + id + '/' + name && r.method === 'POST';
const actionCalls = (app, name) => app.requests.filter(r => r.url.endsWith('/' + name) && r.method === 'POST');

const ONLINE = { online: true, enabled: true, busy: false, save: true };
async function loadDevice(app, info = ONLINE) {
  const entry = pending(app, isDevice);
  assert(entry, '应请求 GET /api/scan');
  respond(entry, 200, info);
  await settle();
}
const snapshot = (state, extra = {}) => ({
  id: ID, state, message: state === 'ready' ? '扫描完成' : '正在读取原稿', pages: 0, ocr: false, format: 'pdf', ...extra,
});
async function startScan(app, { copy = false, extra = {} } = {}) {
  if (copy) app.get('scan-copy').onclick();
  else app.get('scan').onsubmit({ preventDefault() {} });
  await settle();
  const entry = pending(app, isStart);
  assert(entry, '应发出 POST /api/scan');
  respond(entry, 202, snapshot('scanning', extra));
  await settle();
  return entry;
}
async function poll(app, id, status, body) {
  assert(app.runDelayed(1500), '应已安排 1.5 秒轮询');
  await settle();
  const entry = pending(app, isPoll(id));
  assert(entry, '应发出轮询请求');
  respond(entry, status, body);
  await settle();
}

async function scenarioScanOfflineDisablesActions() {
  const app = createApp();
  await loadDevice(app, { online: false, enabled: true, busy: false, save: false });
  assert.strictEqual(app.get('print').disabled, true);
  assert.strictEqual(app.get('scan-copy').disabled, true);
  assert.strictEqual(app.get('copy').disabled, true);
  assert.strictEqual(app.get('save').disabled, true);
  assert(app.get('device').textContent.includes('未检测到扫描接口'), app.get('device').textContent);
  app.get('scan-copy').onclick();
  app.get('scan').onsubmit({ preventDefault() {} });
  await settle();
  assert(!app.requests.some(isStart), '离线时不得提交扫描');
  await loadDeviceFailure();
  async function loadDeviceFailure() {
    const broken = createApp();
    const entry = pending(broken, isDevice);
    respond(entry, 500, { error: 'x' });
    await settle();
    assert(broken.get('device').textContent.includes('无法获取设备状态'));
    assert.strictEqual(broken.get('print').disabled, true);
  }
}

async function scenarioScanPollProgressAndReady() {
  const app = createApp();
  await loadDevice(app);
  assert.strictEqual(app.get('print').disabled, false);
  await startScan(app);
  assert.strictEqual(JSON.parse(app.store.get('ty-scan-job')), ID);
  assert.strictEqual(app.get('cancel').hidden, false);
  assert.strictEqual(app.get('print').disabled, true);
  assert.strictEqual(app.get('output').hidden, true);

  await poll(app, ID, 200, snapshot('scanning', { pages: 1 }));
  assert(app.get('result').textContent.includes('已读 1 页'), app.get('result').textContent);
  assert(app.hasTimer(1500), '扫描中应继续轮询');

  await poll(app, ID, 200, snapshot('ready', { pages: 3, ocr: true, format: 'jpg' }));
  const root = '/api/scan/' + ID + '/';
  assert.strictEqual(app.get('output').hidden, false);
  assert.strictEqual(app.get('pdf').href, root + 'scan.pdf');
  assert.strictEqual(app.get('zip').href, root + 'scan.zip');
  assert.strictEqual(app.get('txt').href, root + 'scan.txt');
  assert.strictEqual(app.get('txt').hidden, false);
  assert.strictEqual(app.get('picture').href, root + 'page-001.jpg');
  assert.strictEqual(app.get('preview').src, root + 'page-001.preview.jpg');
  const thumbs = app.get('thumbs').children;
  assert.strictEqual(thumbs.length, 3);
  thumbs.forEach((button, index) => {
    assert.strictEqual(button.tagName, 'BUTTON');
    assert.strictEqual(button.type, 'button');
    assert.strictEqual(button.children[0].tagName, 'IMG');
    assert.strictEqual(button.children[0].getAttribute('loading'), 'lazy');
    assert.strictEqual(button.children[0].src, root + 'page-' + String(index + 1).padStart(3, '0') + '.preview.jpg');
    assert.strictEqual(button.children[1].textContent, String(index + 1));
  });
  assert.strictEqual(thumbs[0].getAttribute('aria-current'), 'true');
  assert.strictEqual(thumbs[1].getAttribute('aria-current'), null);
  thumbs[1].onclick();
  assert.strictEqual(app.get('counter').textContent, '2 / 3');
  assert.strictEqual(app.get('preview').src, root + 'page-002.preview.jpg');
  assert.strictEqual(app.get('picture').href, root + 'page-002.jpg');
  assert.strictEqual(thumbs[1].getAttribute('aria-current'), 'true');
  assert.strictEqual(thumbs[0].getAttribute('aria-current'), null);
  assert.strictEqual(app.get('prev').disabled, false);
  app.get('next').onclick();
  assert.strictEqual(app.get('counter').textContent, '3 / 3');
  assert.strictEqual(app.get('next').disabled, true);
  assert(!app.hasTimer(1500), 'ready 后应停止轮询');
  assert.strictEqual(actionCalls(app, 'copy').length, 0, '普通扫描不得自动复印');
  assert.strictEqual(app.get('discard').hidden, false);
  assert.strictEqual(app.get('copy').disabled, false);
}

async function scenarioScanCancelClearsJob() {
  const app = createApp();
  await loadDevice(app);
  await startScan(app);
  assert(app.runDelayed(1500));
  await settle();
  const inFlight = pending(app, isPoll(ID));
  assert(inFlight, '取消前有一次轮询在途');
  app.get('cancel').onclick();
  await settle();
  const del = pending(app, isAction(ID, 'delete'));
  assert(del, '应调用 /delete');
  respond(inFlight, 200, snapshot('scanning', { pages: 2 }));
  await settle();
  assert(!app.get('result').textContent.includes('已读 2 页'), '取消期间迟到的轮询结果应被丢弃');
  respond(del, 200, { message: '已取消扫描' });
  await settle();
  assert.strictEqual(JSON.parse(app.store.get('ty-scan-job')), null);
  assert.strictEqual(app.get('cancel').hidden, true);
  assert.strictEqual(app.get('output').hidden, true);
  assert(!app.hasTimer(1500), '取消后不应再轮询');
  assert.strictEqual(app.get('result').textContent, '');
  assert.strictEqual(app.get('feedback').textContent, '已取消扫描');
  assert.strictEqual(app.get('thumbs').children.length, 0);
  const refresh = pending(app, isDevice);
  assert(refresh, '取消后应刷新设备状态');
  respond(refresh, 200, ONLINE);
  await settle();
  assert.strictEqual(app.get('print').disabled, false, '取消后可重新扫描');
  assert.strictEqual(app.requests.filter(isPoll(ID)).length, 1);
}

async function scenarioScanRefreshRecovery() {
  const app = createApp({ store: { 'ty-scan-job': JSON.stringify(ID) } });
  const entry = pending(app, isPoll(ID));
  assert(entry, '刷新页面后应自动轮询已保存的任务');
  respond(entry, 200, snapshot('ready', { pages: 2 }));
  await loadDevice(app);
  assert.strictEqual(app.get('output').hidden, false);
  assert.strictEqual(app.get('thumbs').children.length, 2);
  assert.strictEqual(app.get('zip').href, '/api/scan/' + ID + '/scan.zip');
  assert.strictEqual(app.get('counter').textContent, '1 / 2');
  assert.strictEqual(app.get('discard').hidden, false);
  assert(!app.hasTimer(1500));

  const active = createApp({ store: { 'ty-scan-job': JSON.stringify(ID2) } });
  respond(pending(active, isPoll(ID2)), 200, snapshot('processing', { id: ID2, message: '正在处理第 1 / 2 页' }));
  await loadDevice(active);
  assert.strictEqual(active.get('cancel').hidden, false);
  assert(active.hasTimer(1500), '恢复进行中任务后应继续轮询');
  const junk = createApp({ store: { 'ty-scan-job': JSON.stringify('../etc/passwd') } });
  assert(!pending(junk, r => r.url.startsWith('/api/scan/')), '非法任务 ID 不得发请求');
}

async function scenarioScanExpired404Cleanup() {
  const app = createApp({ store: { 'ty-scan-job': JSON.stringify(ID) } });
  respond(pending(app, isPoll(ID)), 404, { error: '扫描结果不存在' });
  await loadDevice(app);
  assert.strictEqual(JSON.parse(app.store.get('ty-scan-job')), null);
  assert(app.get('result').textContent.includes('重新扫描'), app.get('result').textContent);
  assert.strictEqual(app.get('output').hidden, true);
  assert.strictEqual(app.get('discard').hidden, true);
  assert(!app.hasTimer(1500));
  await loadDevice(app);
  assert.strictEqual(app.get('print').disabled, false);

  const live = createApp();
  await loadDevice(live);
  await startScan(live);
  await poll(live, ID, 404, { error: '过期' });
  assert.strictEqual(JSON.parse(live.store.get('ty-scan-job')), null);
  assert(live.get('result').textContent.includes('重新扫描'));
  assert(!live.hasTimer(1500));
}

async function scenarioScanAndCopyAutoSubmits() {
  const app = createApp();
  await loadDevice(app);
  app.get('copies').value = '3';
  await startScan(app, { copy: true });
  assert(app.get('result').textContent.includes('自动复印 3 份'), app.get('result').textContent);
  await poll(app, ID, 200, snapshot('scanning', { pages: 1 }));
  assert.strictEqual(actionCalls(app, 'copy').length, 0, '扫描未就绪前不得复印');
  await poll(app, ID, 200, snapshot('ready', { pages: 1 }));
  const copy = pending(app, isAction(ID, 'copy'));
  assert(copy, 'ready 后应自动发起复印');
  assert.deepStrictEqual(copy.body, { copies: 3 });
  respond(copy, 200, { message: '已加入复印队列' });
  await settle();
  assert.strictEqual(app.get('feedback').textContent, '已加入复印队列');
  assert.strictEqual(actionCalls(app, 'copy').length, 1);
  assert.strictEqual(app.get('copy').disabled, false);
  app.get('copy').onclick();
  await settle();
  assert.strictEqual(actionCalls(app, 'copy').length, 2, '自动复印只触发一次，手动按钮仍可再次复印');

  // 扫描中手动取消：绝不复印
  const canceled = createApp();
  await loadDevice(canceled);
  canceled.get('copies').value = '2';
  await startScan(canceled, { copy: true });
  canceled.get('cancel').onclick();
  await settle();
  respond(pending(canceled, isAction(ID, 'delete')), 200, { message: '已取消扫描' });
  await settle();
  assert(!canceled.runDelayed(1500), '取消后不得残留轮询');
  await loadDevice(canceled);
  assert.strictEqual(actionCalls(canceled, 'copy').length, 0);

  // 设备端取消 / 失败：提示并不复印
  for (const state of ['canceled', 'failed']) {
    const dead = createApp();
    await loadDevice(dead);
    await startScan(dead, { copy: true });
    await poll(dead, ID, 200, snapshot(state, { message: '扫描未完成' }));
    assert.strictEqual(actionCalls(dead, 'copy').length, 0, state + ' 不得复印');
    assert(dead.get('feedback').textContent.includes('自动复印'), dead.get('feedback').textContent);
  }

  // 404 过期：提示并不复印
  const gone = createApp();
  await loadDevice(gone);
  await startScan(gone, { copy: true });
  await poll(gone, ID, 404, { error: '过期' });
  assert.strictEqual(actionCalls(gone, 'copy').length, 0);
  assert(gone.get('feedback').textContent.includes('自动复印'));

  // 非法份数：不启动扫描
  const bad = createApp();
  await loadDevice(bad);
  for (const value of ['0', '100', '', '1.5', 'abc']) {
    bad.get('copies').value = value;
    bad.get('scan-copy').onclick();
    await settle();
    assert(!bad.requests.some(isStart), '份数 ' + JSON.stringify(value) + ' 不得启动扫描');
    assert(bad.get('feedback').textContent.includes('1–99'));
  }

  // 普通扫描之后手动复印校验份数
  const manual = createApp();
  await loadDevice(manual);
  await startScan(manual);
  await poll(manual, ID, 200, snapshot('ready', { pages: 1 }));
  manual.get('copies').value = '120';
  manual.get('copy').onclick();
  await settle();
  assert.strictEqual(actionCalls(manual, 'copy').length, 0);
  assert(manual.get('feedback').textContent.includes('1–99'));
  manual.get('copies').value = '99';
  manual.get('copy').onclick();
  await settle();
  assert.deepStrictEqual(pending(manual, isAction(ID, 'copy')).body, { copies: 99 });
}

async function scenarioScanLocalStoragePrefsAndFallback() {
  // P2-02: 仅 Grayscale8 同时支持亮度与对比度，RGB24 会自动禁用并归零
  const good = {
    source: 'Feeder', paper: 'Legal', color: 'Grayscale8', dpi: '400', format: 'png', pages: 12,
    brightness: -10, contrast: 20, ocr: true, copies: 7,
  };
  const app = createApp({ store: { 'ty-scan-options': JSON.stringify({ ...good, dpi: 400 }) } });
  await loadDevice(app);
  assert.strictEqual(app.get('source').value, 'Feeder');
  assert.strictEqual(app.get('paper').value, 'Legal');
  assert.strictEqual(app.get('color').value, 'Grayscale8');
  assert.strictEqual(app.get('dpi').value, '400');
  assert.strictEqual(app.get('format').value, 'png');
  assert.strictEqual(app.get('pages').value, '12');
  assert.strictEqual(app.get('brightness').value, '-10');
  assert.strictEqual(app.get('contrast').value, '20');
  assert.strictEqual(app.get('ocr').checked, true);
  assert.strictEqual(app.get('copies').value, '7');
  assert.strictEqual(app.get('copy').textContent, '复印 7 份');
  // dpi 在存储中为字符串时（旧数据）属于选择项，按选项值恢复
  const legacy = createApp({ store: { 'ty-scan-options': JSON.stringify({ dpi: '200' }) } });
  assert.strictEqual(legacy.get('dpi').value, '200');

  // 非法值回退默认
  const bad = createApp({ store: { 'ty-scan-options': JSON.stringify({
    source: 'Bogus', paper: 'B5', color: 1, dpi: 'x', format: 'txt', pages: 99, brightness: 999, contrast: 1.5,
    ocr: 'yes', copies: 100,
  }) } });
  assert.strictEqual(bad.get('source').value, 'Platen');
  assert.strictEqual(bad.get('paper').value, 'A4');
  assert.strictEqual(bad.get('color').value, 'Grayscale8');
  assert.strictEqual(bad.get('dpi').value, '300');
  assert.strictEqual(bad.get('format').value, 'pdf');
  assert.strictEqual(bad.get('pages').value, '1');
  assert.strictEqual(bad.get('brightness').value, '0');
  assert.strictEqual(bad.get('contrast').value, '0');
  assert.strictEqual(bad.get('ocr').checked, false);
  assert.strictEqual(bad.get('copies').value, '1');
  for (const copies of [0, -3, 2.5, '5', null]) {
    const odd = createApp({ store: { 'ty-scan-options': JSON.stringify({ copies }) } });
    assert.strictEqual(odd.get('copies').value, '1', 'copies=' + JSON.stringify(copies));
  }
  const garbage = createApp({ store: { 'ty-scan-options': '{not json' } });
  assert.strictEqual(garbage.get('dpi').value, '300');
  assert.strictEqual(garbage.get('copies').value, '1');

  // 提交时保存，且 copies 不发送给后端 POST /api/scan
  const save = createApp();
  await loadDevice(save);
  save.get('copies').value = '5';
  save.get('dpi').value = '200';
  await startScan(save);
  const post = save.requests.find(isStart);
  assert.strictEqual(post.body.copies, undefined, 'copies 不属于扫描请求体');
  assert.deepStrictEqual(Object.keys(post.body).sort(),
    ['brightness', 'color', 'contrast', 'dpi', 'format', 'ocr', 'pages', 'paper', 'source']);
  assert.strictEqual(post.body.dpi, 200);
  const stored = JSON.parse(save.store.get('ty-scan-options'));
  assert.strictEqual(stored.copies, 5);
  assert.strictEqual(stored.dpi, 200);
  // 修改份数即持久化，非法值不覆盖
  save.get('copies').value = '9';
  save.get('copies').oninput();
  assert.strictEqual(JSON.parse(save.store.get('ty-scan-options')).copies, 9);
  save.get('copies').value = '0';
  save.get('copies').oninput();
  assert.strictEqual(JSON.parse(save.store.get('ty-scan-options')).copies, 9);

  // localStorage 抛错：安全降级，页面仍可用
  const blocked = createApp({ storageThrows: true });
  await loadDevice(blocked);
  assert.strictEqual(blocked.get('dpi').value, '300');
  assert.strictEqual(blocked.get('print').disabled, false);
  await startScan(blocked);
  assert(blocked.get('feedback').textContent.includes('无法保存'), blocked.get('feedback').textContent);
  assert(blocked.hasTimer(1500), '存储失败不应中断轮询');
  await poll(blocked, ID, 200, snapshot('ready', { pages: 1 }));
  assert.strictEqual(blocked.get('output').hidden, false);
  const blockedJob = createApp({ storageThrows: true });
  assert(!pending(blockedJob, r => r.url.startsWith('/api/scan/')), '存储异常时不应恢复任务');
}

async function scenarioScan600DpiColorHint() {
  const app = createApp();
  await loadDevice(app);
  // P1-09: 灰度模式下 600 dpi 被禁用，强制回落 400 dpi
  app.get('dpi').value = '600';
  app.get('dpi').oninput();
  assert.strictEqual(app.get('dpi').value, '400', '灰度模式不允许 600 dpi');
  assert.strictEqual(app.get('dpi').options.find(o => o.value === '600').disabled, true);
  assert(app.get('feed-note').textContent.includes('灰度模式最高 400 dpi'));
  assert(app.get('feed-note').textContent.includes('高分辨率消耗更多内存'));

  // 切换到彩色后 600 dpi 解锁，亮度与对比度自动禁用归零（P2-02）
  app.get('brightness').value = '15';
  app.get('contrast').value = '-20';
  app.get('color').value = 'RGB24';
  app.get('color').oninput();
  assert.strictEqual(app.get('dpi').options.find(o => o.value === '600').disabled, false);
  assert.strictEqual(app.get('brightness').disabled, true);
  assert.strictEqual(app.get('contrast').disabled, true);
  assert.strictEqual(app.get('brightness').value, '0');
  assert.strictEqual(app.get('contrast').value, '0');

  app.get('dpi').value = '600';
  app.get('dpi').oninput();
  const note = app.get('feed-note').textContent;
  assert(note.includes('600 dpi 彩色占用路由器内存与时间较多，单次建议 1–3 页；若内存不足请降至 300 dpi 或灰度'), note);
  assert.strictEqual(app.get('print').disabled, false, '不禁用提交');
  assert.strictEqual(app.get('scan-copy').disabled, false);
  assert.strictEqual(app.get('dpi').value, '600');

  // 切换到黑白后，仅亮度可用、对比度禁用（P2-02）
  app.get('color').value = 'BlackAndWhite1';
  app.get('color').oninput();
  assert.strictEqual(app.get('brightness').disabled, false);
  assert.strictEqual(app.get('contrast').disabled, true);

  app.get('dpi').value = '400';
  app.get('dpi').oninput();
  assert(!app.get('feed-note').textContent.includes('600 dpi 彩色'));
  assert(app.get('feed-note').textContent.includes('高分辨率消耗更多内存'));
  app.get('dpi').value = '300';
  app.get('dpi').oninput();
  assert(!app.get('feed-note').textContent.includes('高分辨率'));
}

async function scenarioScanSpaceAndBusyErrors() {
  const app = createApp();
  await loadDevice(app);
  app.get('scan').onsubmit({ preventDefault() {} });
  await settle();
  respond(pending(app, isStart), 507, { error: 'raw' });
  await settle();
  assert(app.get('result').textContent.includes('空间不足'), app.get('result').textContent);
  assert.strictEqual(JSON.parse(app.store.get('ty-scan-job') || 'null'), null);
  assert.strictEqual(actionCalls(app, 'copy').length, 0);
  respond(pending(app, isDevice), 200, { ...ONLINE, busy: true });
  await settle();
  assert(app.get('device').textContent.includes('正在处理任务'));
  assert.strictEqual(app.get('print').disabled, true, '设备忙时禁用');
  assert.strictEqual(app.get('scan-copy').disabled, true);
  // P2-11: 设备忙时自动轮询恢复，设备空闲后自动解锁开始按钮
  assert(app.hasTimer(1500), '设备忙时应自动安排状态恢复轮询');
  assert(app.runDelayed(1500));
  await settle();
  respond(pending(app, isDevice), 200, ONLINE);
  await settle();
  assert.strictEqual(app.get('print').disabled, false, '设备空闲后应自动解锁');

  const net = createApp();
  await loadDevice(net);
  net.get('scan').onsubmit({ preventDefault() {} });
  await settle();
  pending(net, isStart).reject(new TypeError('network'));
  await settle();
  assert(net.get('result').textContent.includes('启动结果未知'), net.get('result').textContent);
}

async function scenarioScanCancelPendingAndRecovery() {
  // P2-11: 取消进行中任务时，服务端返回 deleted:false / 正在取消，页面保留取消中状态直至终态和设备空闲
  const app = createApp();
  await loadDevice(app);
  await startScan(app);
  app.get('cancel').onclick();
  await settle();
  respond(pending(app, isAction(ID, 'delete')), 200, { message: '正在取消', deleted: false });
  await settle();
  assert.strictEqual(app.get('print').disabled, true, '取消等待期间不得允许重复开始');
  assert.strictEqual(app.get('cancel').hidden, false);
  assert.strictEqual(app.get('cancel').disabled, true);
  assert(app.hasTimer(1500), '取消等待期间必须继续轮询终态');

  // 第一次轮询仍处于 scanning：继续等待
  await poll(app, ID, 200, snapshot('scanning', { pages: 1 }));
  assert(app.get('result').textContent.includes('正在取消扫描'));
  assert(app.hasTimer(1500));

  // 第二次轮询确认终态 canceled：自动清理并刷新设备直到空闲
  assert(app.runDelayed(1500));
  await settle();
  respond(pending(app, isPoll(ID)), 200, snapshot('canceled', { message: '扫描已取消' }));
  await settle();
  const cleanup = pending(app, isAction(ID, 'delete'));
  assert(cleanup, '终态后应发送清理删除请求');
  respond(cleanup, 200, { message: '已删除', deleted: true });
  await settle();
  const refBusy = pending(app, isDevice);
  assert(refBusy, '终态清理后应刷新设备状态');
  respond(refBusy, 200, { ...ONLINE, busy: true });
  await settle();
  assert.strictEqual(app.get('print').disabled, true);
  assert(app.hasTimer(1500), '设备尚未空闲时继续定时刷新');
  assert(app.runDelayed(1500));
  await settle();
  respond(pending(app, isDevice), 200, ONLINE);
  await settle();
  assert.strictEqual(app.get('print').disabled, false, '设备真正空闲后恢复可扫描');
}

async function scenarioScanOutOfOrderPollNoRollback() {
  // P2-12: 手动刷新与定时轮询并发时，后到达的旧响应不得将已 ready 结果回退为 scanning
  const app = createApp();
  await loadDevice(app);
  await startScan(app);
  assert(app.runDelayed(1500));
  await settle();
  const stalePoll = pending(app, isPoll(ID));
  assert(stalePoll, '第一次定时轮询在途');

  // 用户手动点击刷新，触发较新的 poll
  app.get('reload').onclick();
  await settle();
  respond(pending(app, isDevice), 200, ONLINE);
  await settle();
  const freshPoll = pending(app, isPoll(ID));
  assert(freshPoll && freshPoll !== stalePoll, '手动刷新触发了更新的轮询请求');

  // 新请求先返回 ready
  respond(freshPoll, 200, snapshot('ready', { pages: 2 }));
  await settle();
  assert.strictEqual(app.get('output').hidden, false, '应显示扫描结果');
  assert.strictEqual(app.get('counter').textContent, '1 / 2');

  // 旧请求随后迟到返回 scanning
  respond(stalePoll, 200, snapshot('scanning', { pages: 1 }));
  await settle();
  assert.strictEqual(app.get('output').hidden, false, '旧响应绝不能隐藏已完成的结果');
  assert.strictEqual(app.get('counter').textContent, '1 / 2');
  assert(!app.hasTimer(1500), '不得被旧响应重新拉起轮询');
}

const scenarios = [
  scenarioScanOfflineDisablesActions,
  scenarioScanPollProgressAndReady,
  scenarioScanCancelClearsJob,
  scenarioScanRefreshRecovery,
  scenarioScanExpired404Cleanup,
  scenarioScanAndCopyAutoSubmits,
  scenarioScanLocalStoragePrefsAndFallback,
  scenarioScan600DpiColorHint,
  scenarioScanSpaceAndBusyErrors,
  scenarioScanCancelPendingAndRecovery,
  scenarioScanOutOfOrderPollNoRollback,
];

(async () => {
  for (const scenario of scenarios) {
    try {
      await scenario();
      console.log('ok - ' + scenario.name);
    } catch (err) {
      console.error('not ok - ' + scenario.name);
      console.error(err && err.stack || err);
      process.exitCode = 1;
      return;
    }
  }
})();
