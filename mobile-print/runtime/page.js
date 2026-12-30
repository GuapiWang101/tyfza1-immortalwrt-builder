'use strict';
const byId = id => document.getElementById(id);
const choices = [...document.querySelectorAll('input[name=queue]')];
const file = byId('file'), send = byId('print'), refresh = byId('reload');
const selected = () => choices.find(r => r.checked && !r.disabled);
const cancel = byId('cancel');
let busy = false, valid = false, mime = '', receipt = '';
cancel.onclick = async () => {
  if (busy || !receipt) return;
  busy = cancel.disabled = true;
  update();
  try {
    const r = await fetch('/api/cancel', {method:'POST', headers:{
      'X-Print-Request':'local', 'X-Print-Receipt':receipt
    }});
    if (r.ok) announce('result','已取消队列任务，已送入打印机的页面可能继续打印。','success');
    else announce('result','未能取消，任务可能已完成或撤销权限已过期。','error');
    if (r.status !== 503) { receipt = ''; cancel.hidden = true; }
  } catch {
    announce('result','连接中断，取消结果未知，请核对打印机。','error');
  } finally {
    busy = cancel.disabled = false;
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
function update() {
  byId('warn').hidden = selected()?.value !== 'epson';
  send.disabled = busy || !valid || !selected();
  cancel.disabled = busy || !receipt;
}
async function queues() {
  refresh.disabled = true;
  choices.forEach(r => { r.disabled = true; });
  update();
  announce('connection', '正在获取打印队列…');
  try {
    const response = await fetch('/api/health', {cache:'no-store'});
    if (!response.ok) throw Error('offline');
    const {queues} = await response.json();
    choices.forEach(r => { r.disabled = !queues.includes(r.value); });
    const ready = choices.filter(r => !r.disabled);
    if (!ready.length) throw Error('offline');
    if (!selected()) ready[0].checked = true;
    announce('connection', ready.length + ' 个队列可接收任务', 'success');
  } catch {
    announce('connection', '未连接到打印服务，请检查设备后刷新。', 'error');
  } finally {
    refresh.disabled = false;
    update();
  }
}
file.onchange = async () => {
  const f = file.files[0];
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
choices.forEach(r => { r.onchange = update; });
refresh.onclick = queues;
document.querySelector('form').onsubmit = async e => {
  e.preventDefault();
  if (send.disabled || busy) return;
  const model = selected().value, f = file.files[0], copies = byId('copies');
  busy = true;
  [refresh,file,copies,byId('devices')].forEach(c => { c.disabled = true; });
  announce('result','正在提交，请勿重复操作…');
  update();
  try {
    const r = await fetch('/api/print/' + model + '/' + copies.value, {
      method:'POST',headers:{'X-Print-Request':'local','Content-Type':mime},body:f
    });
    if (r.status === 202) {
      const {job, receipt: issued} = await r.json();
      receipt = issued || '';
      cancel.hidden = !receipt;
      cancel.textContent = '取消任务 ' + job;
      file.value = '';
      resetFile();
      announce('result','已进入队列 ' + job + '，请在打印机确认出纸。','success');
    } else {
      const errors = {400:'文件内容为空或请求无效。',403:'请用路由器局域网 IP 打开本页。',408:'上传超时，请重试。',413:'文件超过 16 MiB。',415:'文件格式不支持。',507:'外置盘可用空间不足。'};
      announce('result',errors[r.status] || '服务未确认提交，请先检查队列，避免重复打印。','error');
    }
  } catch {
    announce('result','连接中断，任务结果未知。请先检查打印机再决定是否重试。','error');
  } finally {
    busy = false;
    [refresh,file,copies,byId('devices')].forEach(c => { c.disabled = false; });
    update();
  }
};
queues();
