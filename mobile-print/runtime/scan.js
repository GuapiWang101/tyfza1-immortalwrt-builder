'use strict';
const el = id => document.getElementById(id);
const fields = ['source','paper','color','dpi','format','pages','brightness','contrast','ocr'];
const base = '/api/scan';
const saved = [...fields, 'copies'];
const TERMINAL = new Set(['ready', 'failed', 'canceled']);
const defaultColorDpi = {
  RGB24: [100, 150, 200, 300, 400, 600],
  Grayscale8: [100, 150, 200, 300, 400],
  BlackAndWhite1: [100, 150, 200, 300, 400, 600],
};
const defaultColorOptions = {
  RGB24: [],
  Grayscale8: ['brightness', 'contrast'],
  BlackAndWhite1: ['brightness'],
};
let device = {}, job = null, page = 1, busy = false, canceling = false, cancelUntil = 0;
let timer, busyTimer, generation = 0, pollSeq = 0, autoCopy = false, thumbsKey = '';
function tell(id, text, kind = '') {
  el(id).textContent = text;
  el(id).className = kind;
}
function allowedDpis(color) {
  const map = device.color_dpi || defaultColorDpi;
  return Array.isArray(map[color]) ? map[color] : defaultColorDpi.RGB24;
}
function allowedOptions(color) {
  const map = device.color_options || defaultColorOptions;
  return Array.isArray(map[color]) ? map[color] : [];
}
function options() {
  const data = {};
  const color = el('color').value;
  const activeOpts = allowedOptions(color);
  for (const k of fields) {
    const input = el(k);
    if ((k === 'brightness' || k === 'contrast') && !activeOpts.includes(k)) {
      data[k] = 0;
    } else {
      data[k] = input.type === 'checkbox' ? input.checked :
        ['pages','brightness','contrast','dpi'].includes(k) ? Number(input.value) : input.value;
    }
  }
  return data;
}
function copies() {
  const text = String(el('copies').value).trim();
  const count = /^[0-9]{1,2}$/.test(text) ? Number(text) : 0;
  return count >= 1 && count <= 99 ? count : 0;
}
function stored() { return {...options(), copies: copies() || 1}; }
function sync(changed) {
  const feeder = el('source').value === 'Feeder';
  el('paper').querySelector('[value="Legal"],option:last-child').disabled = !feeder;
  if (!feeder && el('paper').value === 'Legal') el('paper').value = 'A4';
  el('pages').disabled = !feeder;
  if (!feeder) el('pages').value = '1';
  else if (changed === 'source') el('pages').value = '35';
  const colorMode = el('color').value;
  const dpis = allowedDpis(colorMode);
  const dpiSel = el('dpi');
  if (dpiSel.options) {
    for (const opt of dpiSel.options) opt.disabled = !dpis.includes(Number(opt.value));
    if (!dpis.includes(Number(dpiSel.value)) && dpis.length) {
      const cur = Number(dpiSel.value);
      const fallback = [...dpis].reverse().find(v => v <= cur) || dpis[dpis.length - 1];
      dpiSel.value = String(fallback);
    }
  }
  const activeOpts = allowedOptions(colorMode);
  const canBright = activeOpts.includes('brightness');
  const canContrast = activeOpts.includes('contrast');
  el('brightness').disabled = !canBright;
  el('contrast').disabled = !canContrast;
  if (!canBright) el('brightness').value = '0';
  if (!canContrast) el('contrast').value = '0';
  const dpi = Number(el('dpi').value), color = colorMode === 'RGB24';
  const grayHint = colorMode === 'Grayscale8' ? ' 灰度模式最高 400 dpi。' : '';
  tell('feed-note', (feeder ? '原稿正面朝上，最多 35 张。纸尽自动结束。' : '原稿正面朝下放在玻璃平板上。') + grayHint +
    (dpi === 600 && color ? ' 600 dpi 彩色占用路由器内存与时间较多，单次建议 1–3 页；若内存不足请降至 300 dpi 或灰度。' :
      dpi > 300 ? ' 高分辨率消耗更多内存，建议少量分批。' : ''), 'opt-note');
  el('bright-value').value = el('brightness').value;
  el('contrast-value').value = el('contrast').value;
}
function active() { return job && ['scanning','processing'].includes(job.state); }
function update() {
  const running = !!active(), locked = busy || running || canceling;
  const ready = job?.state === 'ready', count = copies();
  const startable = !locked && !!device.online && !device.busy && !job;
  el('options').disabled = locked;
  el('copies').disabled = locked;
  el('print').disabled = !startable;
  el('scan-copy').disabled = !startable;
  el('cancel').hidden = !running && !canceling;
  el('cancel').disabled = busy || canceling;
  el('discard').hidden = !job || running || canceling;
  el('discard').disabled = busy;
  el('output').hidden = !ready;
  el('copy').textContent = count ? '复印 ' + count + ' 份' : '复印';
  el('copy').disabled = busy || !device.online || !ready;
  el('save').disabled = busy || !device.save || !ready;
}
function buildThumbs() {
  const box = el('thumbs'), key = job.id + ':' + job.pages;
  if (key === thumbsKey) return;
  thumbsKey = key;
  while (box.firstChild) box.removeChild(box.firstChild);
  for (let n = 1; n <= job.pages; n++) {
    const button = document.createElement('button'), image = document.createElement('img'), label = document.createElement('span');
    button.type = 'button';
    button.setAttribute('aria-label', '第 ' + n + ' 页');
    image.setAttribute('loading', 'lazy');
    image.alt = '';
    image.src = base + '/' + job.id + '/page-' + String(n).padStart(3, '0') + '.preview.jpg';
    label.textContent = String(n);
    button.appendChild(image);
    button.appendChild(label);
    button.onclick = () => { page = n; showPage(); };
    box.appendChild(button);
  }
}
function showPage() {
  const root = base + '/' + job.id + '/';
  const path = root + 'page-' + String(page).padStart(3, '0');
  el('preview').src = path + '.preview.jpg';
  el('counter').textContent = page + ' / ' + job.pages;
  el('prev').disabled = page === 1;
  el('next').disabled = page === job.pages;
  el('pdf').href = root + 'scan.pdf';
  el('picture').href = path + (job.format === 'jpg' ? '.jpg' : '.png');
  el('zip').href = root + 'scan.zip';
  el('txt').hidden = !job.ocr;
  el('txt').href = root + 'scan.txt';
  buildThumbs();
  [...el('thumbs').children].forEach((button, index) => {
    if (index + 1 === page) {
      button.setAttribute('aria-current', 'true');
      if (typeof button.scrollIntoView === 'function') button.scrollIntoView({block:'nearest', inline:'nearest'});
    } else button.removeAttribute('aria-current');
  });
}
function clearJob() {
  pollSeq += 1;
  clearTimeout(timer);
  job = null;
  canceling = false;
  cancelUntil = 0;
  autoCopy = false;
  page = 1;
  thumbsKey = '';
  remember('ty-scan-job', null);
  el('preview').removeAttribute('src');
  const box = el('thumbs');
  while (box.firstChild) box.removeChild(box.firstChild);
}
function failure(err, fallback) {
  return err.status === 507 ? '外置盘可用空间不足，请清理后重试。' :
    err.status ? err.message : fallback;
}
async function request(url, data) {
  const controller = new AbortController();
  const stop = setTimeout(() => controller.abort(), 25000);
  try {
    const res = await fetch(url, {cache:'no-store',signal:controller.signal,
      ...(data ? {method:'POST',headers:{'Content-Type':'application/json','X-Print-Request':'local'},body:JSON.stringify(data)} : {})});
    const body = await res.json();
    if (!res.ok) throw Object.assign(new Error(body.error || '设备未能完成操作'), {status:res.status});
    return body;
  } finally { clearTimeout(stop); }
}
async function refresh() {
  clearTimeout(busyTimer);
  busyTimer = null;
  const seq = ++generation;
  try {
    const info = await request(base);
    if (seq !== generation) return;
    device = info;
    if (info.color_dpi || info.color_options) sync();
    tell('device', !info.enabled ? '请先绑定兄弟 DCP-7040 并启用手机打印服务。' :
      !info.online ? '未检测到扫描接口，请检查 DCP-7040 的 USB 连接与电源。' :
      info.busy ? '兄弟 DCP-7040 · 正在处理任务' : '兄弟 DCP-7040 · 扫描接口已识别',
      info.online ? 'success' : 'warn');
    if (!job && info.online && info.busy) {
      busyTimer = setTimeout(refresh, 1500);
    }
  } catch (err) {
    if (seq !== generation) return;
    device = {};
    tell('device', '无法获取设备状态，请检查网络并刷新。', 'error');
  }
  update();
}
function remember(key, value) {
  try { localStorage.setItem(key, JSON.stringify(value)); }
  catch { tell('feedback','浏览器无法保存设置，当前页面仍可使用。','warn'); }
}
function restore(key) {
  try { return JSON.parse(localStorage.getItem(key)); }
  catch { return null; }
}
function schedule() { clearTimeout(timer); timer = setTimeout(poll, 1500); }
async function poll() {
  const id = job?.id;
  if (!id || busy) return;
  if (canceling && cancelUntil && Date.now() > cancelUntil) {
    canceling = false;
    cancelUntil = 0;
    clearTimeout(timer);
    tell('result', '取消等待超时，请稍后刷新设备状态。', 'warn');
    update();
    refresh();
    return;
  }
  const seq = ++pollSeq;
  try {
    const next = await request(base + '/' + id);
    if (seq !== pollSeq || job?.id !== id || busy) return;
    if (job && TERMINAL.has(job.state) && !TERMINAL.has(next.state)) return;
    job = next;
    if (canceling) {
      if (active()) {
        tell('result', '正在取消扫描，等待设备停止…', 'warn');
        schedule();
        update();
        return;
      }
      canceling = false;
      cancelUntil = 0;
      if (job.state === 'canceled' || job.state === 'failed') {
        const msg = job.state === 'canceled' ? '已取消扫描' : job.message;
        const kind = job.state === 'canceled' ? 'success' : 'error';
        try { await request(base + '/' + id + '/delete', {}); } catch {}
        clearJob();
        tell('feedback', msg, kind);
        tell('result', '');
        update();
        refresh();
        return;
      }
      tell('feedback', '扫描已在取消前完成。', 'warn');
    }
    const waiting = autoCopy && active();
    tell('result', job.message + (job.state === 'scanning' && job.pages ? ' · 已读 ' + job.pages + ' 页' : '') +
      (waiting ? ' · 完成后将自动复印 ' + copies() + ' 份' : ''),
      active() ? '' : job.state === 'ready' ? 'success' : 'error');
    let copyNow = false;
    if (job.state === 'ready') {
      showPage();
      copyNow = autoCopy;
    } else if (!active() && autoCopy) {
      tell('feedback', '扫描未完成，已取消自动复印，未发送复印任务。', 'warn');
    }
    if (!active()) autoCopy = false;
    if (active()) schedule();
    else refresh();
    update();
    if (copyNow) action('copy');
  } catch (err) {
    if (seq !== pollSeq || job?.id !== id || busy) return;
    if (err.status === 404) {
      const wasCanceling = canceling;
      const lost = autoCopy;
      clearJob();
      if (wasCanceling) {
        tell('feedback', '已取消扫描', 'success');
        tell('result', '');
      } else {
        tell('result','扫描已删除或过期，请重新扫描。','warn');
        if (lost) tell('feedback', '扫描已失效，已取消自动复印，未发送复印任务。', 'warn');
      }
      refresh();
    } else {
      tell('result','网络暂时中断，正在重新获取进度。','warn');
      schedule();
    }
  }
  update();
}
async function action(name) {
  if (busy || !job) return;
  let body = {};
  if (name === 'delete') autoCopy = false;
  if (name === 'copy') {
    const count = copies();
    if (!count) {
      autoCopy = false;
      tell('feedback', '复印份数需为 1–99 的整数。', 'error');
      return;
    }
    body = {copies: count};
  }
  busy = true;
  pollSeq += 1;
  clearTimeout(timer);
  update();
  try {
    const reply = await request(base + '/' + job.id + '/' + name, body);
    if (name === 'delete') {
      const stillRunning = reply.deleted === false || reply.message === '正在取消';
      if (stillRunning) {
        canceling = true;
        cancelUntil = Date.now() + 25000;
        tell('feedback', reply.message, 'warn');
        tell('result', '正在取消扫描，等待设备停止…', 'warn');
      } else {
        tell('feedback', reply.message, 'success');
        clearJob();
        tell('result','');
        update();
        await refresh();
      }
    } else {
      tell('feedback', reply.message, 'success');
    }
  } catch (err) {
    if (err.status === 404) clearJob();
    tell('feedback',failure(err, '未收到确认，请核对设备后再操作。'),'error');
  } finally {
    busy = false;
    update();
    if (active() || canceling) schedule();
  }
}
async function start(withCopy) {
  if (el('print').disabled) return;
  tell('feedback','');
  if (withCopy && !copies()) {
    tell('feedback', '复印份数需为 1–99 的整数。', 'error');
    return;
  }
  busy = true;
  pollSeq += 1;
  clearTimeout(busyTimer);
  busyTimer = null;
  update();
  try {
    const opts = options();
    job = await request(base,opts);
    canceling = false;
    cancelUntil = 0;
    autoCopy = withCopy;
    remember('ty-scan-options',stored());
    remember('ty-scan-job',job.id);
    page = 1;
    thumbsKey = '';
    tell('result',job.message + (withCopy ? ' · 完成后将自动复印 ' + copies() + ' 份' : ''));
    schedule();
  } catch (err) {
    autoCopy = false;
    tell('result',failure(err, '启动结果未知，请刷新设备状态，避免重复进稿。'),'error');
    refresh();
  } finally { busy = false; update(); }
}
el('scan').onsubmit = ev => {
  ev.preventDefault();
  return start(false);
};
el('scan-copy').onclick = () => start(true);
const prefs = restore('ty-scan-options');
for (const field of saved) {
  const input = el(field);
  if (input.type === 'checkbox') input.checked = prefs?.[field] === true;
  else if (input.options && [...input.options].some(o => o.value === String(prefs?.[field]))) input.value = String(prefs[field]);
  else if (!input.options && Number.isInteger(prefs?.[field]) && prefs[field] >= Number(input.min) && prefs[field] <= Number(input.max)) input.value = prefs[field];
  input.oninput = () => {
    if (field === 'copies') { update(); if (copies()) remember('ty-scan-options', stored()); }
    else sync(field);
  };
}
el('reload').onclick = async () => { await refresh(); if (job) poll(); };
el('prev').onclick = () => { if (page > 1) { page--; showPage(); } };
el('next').onclick = () => { if (page < job.pages) { page++; showPage(); } };
for (const name of ['copy','save','cancel','discard']) {
  el(name).onclick = () => action(['cancel','discard'].includes(name) ? 'delete' : name);
}
const id = restore('ty-scan-job');
if (typeof id === 'string' && /^[a-f0-9]{32}$/.test(id)) {
  job = {id,state:'scanning'};
  poll();
}
sync();
update();
refresh();
