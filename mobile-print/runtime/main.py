"""只在可信局域网内受理打印。由固件在只读 ARM64 文件系统内启动。"""
from collections import deque
import http.client
import ipaddress
import json
import os
import re
import resource
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
JOBS = Path('/jobs')
CUPS = '127.0.0.1:8631'
CUPS_HOST, CUPS_PORT = '127.0.0.1', 8631
MODELS = {'brother': 'Brother DCP-7040', 'epson': 'Epson L1218 (ESC-P-R test)'}
FORMATS = {'application/pdf': b'%PDF-', 'image/jpeg': b'\xff\xd8\xff',
           'image/png': b'\x89PNG\r\n\x1a\n'}
LIMIT = 16 * 1024 * 1024

# 严格对应真实 brother.ppd (brlaser) 与 epson.ppd (Epson L3250 ESC/P-R) 的支持选项
BROTHER_PAGE_SIZES = [
    ('A4', 'A4 (210×297 mm)'),
    ('A5', 'A5 (148×210 mm)'),
    ('A6', 'A6 (105×148 mm)'),
    ('B5', 'JIS B5 (182×257 mm)'),
    ('B6', 'JIS B6 (128×182 mm)'),
    ('Letter', 'US Letter'),
    ('Legal', 'US Legal'),
    ('Executive', 'Executive'),
    ('EnvDL', '信封 DL'),
    ('EnvC5', '信封 C5'),
    ('EnvMonarch', '信封 Monarch'),
]
BROTHER_PAPER_TYPES = [
    ('PLAIN', '普通纸'),
    ('THIN', '薄纸'),
    ('THICK', '厚纸'),
    ('THICKER', '特厚纸'),
    ('BOND', '证券/硬纸'),
    ('TRANS', '透明胶片'),
    ('ENV', '信封'),
    ('ENV-THICK', '厚信封'),
    ('ENV-THIN', '薄信封'),
]
BROTHER_QUALITIES = [
    ('300dpi', '草稿 · 300 DPI'),
    ('600dpi', '标准 · 600 DPI'),
    ('1200dpi', '高清 · 1200HQ'),
]

EPSON_PAGE_SIZES = [
    ('A4', 'A4 (210×297 mm)'),
    ('A5', 'A5 (148×210 mm)'),
    ('A6', 'A6 (105×148 mm)'),
    ('B5', 'JIS B5 (182×257 mm)'),
    ('B6', 'JIS B6 (128×182 mm)'),
    ('16K', '16K (195×270 mm)'),
    ('Letter', 'US Letter'),
    ('Legal', 'US Legal'),
    ('4X6FULL', '4×6 寸相片 (10×15 cm)'),
    ('T4X6FULL', '4×6 寸无边距'),
    ('2L', '5×7 寸相片 (13×18 cm)'),
    ('L', '3.5×5 寸相片 (9×13 cm)'),
    ('TL', '3.5×5 寸无边距'),
    ('8x10', '8×10 寸相片 (20×25 cm)'),
    ('INDEX5', '5×8 寸索引卡'),
    ('4X7', '4×7.11 寸 (16:9)'),
    ('T4X7', '4×7.11 寸无边距'),
    ('Postcard', '明信片 (100×148 mm)'),
    ('TPostcard', '明信片无边距'),
    ('ENV10', '信封 #10'),
    ('EnvDL', '信封 DL'),
    ('ENVC6', '信封 C6'),
]
EPSON_PAPER_TYPES = [
    ('PLAIN', '普通纸', ('NORMAL', 'HIGH')),
    ('SFINE', '高质量喷墨纸', ('NORMAL', 'HIGH')),
    ('PMMATT', '哑光/粗面纸', ('NORMAL', 'HIGH')),
    ('PMPHOTO', '高级光泽相片纸', ('DRAFT', 'NORMAL', 'HIGH')),
    ('LCPP', '光泽相片纸', ('DRAFT', 'NORMAL', 'HIGH')),
    ('PSGLOS', '半光泽相片纸', ('DRAFT', 'NORMAL', 'HIGH')),
    ('PLATINA', '超光泽相片纸', ('NORMAL', 'HIGH')),
    ('ENV', '信封', ('NORMAL', 'HIGH')),
]
EPSON_QUALITIES = [
    ('DRAFT', '草稿/快速'),
    ('NORMAL', '标准'),
    ('HIGH', '高质量'),
]

PRINT_OPTIONS = {
    'brother': {
        'color': {
            'default': 'mono',
            'locked': True,
            'choices': [{'value': 'mono', 'label': '黑白（设备仅支持黑白）'}],
        },
        'quality': {
            'default': '600dpi',
            'choices': [{'value': v, 'label': l} for v, l in BROTHER_QUALITIES],
        },
        'paper_size': {
            'default': 'A4',
            'choices': [{'value': v, 'label': l} for v, l in BROTHER_PAGE_SIZES],
        },
        'paper_type': {
            'default': 'PLAIN',
            'choices': [{'value': v, 'label': l, 'qualities': ['300dpi', '600dpi', '1200dpi']} for v, l in BROTHER_PAPER_TYPES],
        },
        'fit': {'default': True},
        'economode': {'default': False},
    },
    'epson': {
        'color': {
            'default': 'color',
            'locked': False,
            'choices': [
                {'value': 'color', 'label': '彩色'},
                {'value': 'mono', 'label': '黑白灰度'},
            ],
        },
        'quality': {
            'default': 'NORMAL',
            'choices': [{'value': v, 'label': l} for v, l in EPSON_QUALITIES],
        },
        'paper_size': {
            'default': 'A4',
            'choices': [{'value': v, 'label': l} for v, l in EPSON_PAGE_SIZES],
        },
        'paper_type': {
            'default': 'PLAIN',
            'choices': [{'value': v, 'label': l, 'qualities': list(qs)} for v, l, qs in EPSON_PAPER_TYPES],
        },
        'fit': {'default': True},
        'economode': None,
    },
}

_BROTHER_SIZE_MAP = dict(BROTHER_PAGE_SIZES)
_BROTHER_TYPE_MAP = dict(BROTHER_PAPER_TYPES)
_BROTHER_QUAL_MAP = dict(BROTHER_QUALITIES)
_EPSON_SIZE_MAP = dict(EPSON_PAGE_SIZES)
_EPSON_TYPE_MAP = {v: (l, set(qs)) for v, l, qs in EPSON_PAPER_TYPES}
_EPSON_QUAL_MAP = dict(EPSON_QUALITIES)


def resolve_print_options(model, raw_query=''):
    """白名单解析并校验打印参数，返回 (lp_args, summary_text)。非法参数抛 ValueError。"""
    if model not in PRINT_OPTIONS:
        raise ValueError('未知打印队列')
    parsed = parse_qs(raw_query, keep_blank_values=True, strict_parsing=False)
    allowed_keys = {'paper_size', 'color', 'quality', 'paper_type', 'fit', 'economode'}
    extra = set(parsed) - allowed_keys
    if extra:
        raise ValueError('包含不支持的打印参数')
    for k, vals in parsed.items():
        if len(vals) != 1:
            raise ValueError('打印参数重复')

    def pick(name, default):
        return parsed[name][0] if name in parsed else default

    def pick_bool(name, default):
        if name not in parsed:
            return default
        val = parsed[name][0].lower()
        if val in ('1', 'true', 'yes', 'on'):
            return True
        if val in ('0', 'false', 'no', 'off'):
            return False
        raise ValueError(f'参数 {name} 取值无效')

    fit = pick_bool('fit', True)
    opts = []
    if model == 'brother':
        paper_size = pick('paper_size', 'A4')
        color = pick('color', 'mono')
        quality = pick('quality', '600dpi')
        paper_type = pick('paper_type', 'PLAIN')
        economode = pick_bool('economode', False)
        if color != 'mono':
            raise ValueError('兄弟 DCP-7040 仅支持黑白打印')
        if paper_size not in _BROTHER_SIZE_MAP:
            raise ValueError('不支持的纸张大小')
        if quality not in _BROTHER_QUAL_MAP:
            raise ValueError('不支持的打印质量')
        if paper_type not in _BROTHER_TYPE_MAP:
            raise ValueError('不支持的纸张类型')
        opts.extend(['-o', f'PageSize={paper_size}', '-o', f'Resolution={quality}',
                     '-o', f'MediaType={paper_type}',
                     '-o', f'brlaserEconomode={"True" if economode else "False"}'])
        summary = f"{paper_size} · 黑白 · {_BROTHER_QUAL_MAP[quality]} · {_BROTHER_TYPE_MAP[paper_type]}"
        if economode:
            summary += ' · 省粉'
    else:
        if 'economode' in parsed:
            raise ValueError('爱普生 L1218 不支持激光省粉模式')
        paper_size = pick('paper_size', 'A4')
        color = pick('color', 'color')
        quality = pick('quality', 'NORMAL')
        paper_type = pick('paper_type', 'PLAIN')
        if color not in ('color', 'mono'):
            raise ValueError('不支持的色彩模式')
        if paper_size not in _EPSON_SIZE_MAP:
            raise ValueError('不支持的纸张大小')
        if paper_type not in _EPSON_TYPE_MAP:
            raise ValueError('不支持的纸张类型')
        type_label, allowed_quals = _EPSON_TYPE_MAP[paper_type]
        if quality not in allowed_quals:
            raise ValueError(f'{type_label}不支持所选打印质量档位')
        ink = 'COLOR' if color == 'color' else 'MONO'
        opts.extend(['-o', f'PageSize={paper_size}', '-o', f'Ink={ink}',
                     '-o', f'MediaType={paper_type}_{quality}'])
        summary = f"{paper_size} · {'彩色' if color == 'color' else '黑白'} · {_EPSON_QUAL_MAP[quality]} · {type_label}"
    if fit:
        opts.extend(['-o', 'fit-to-page'])
    else:
        summary += ' · 原尺寸'
    return opts, summary

PRINTER_STATES = {3: 'idle', 4: 'printing', 5: 'stopped'}
JOB_STATES = {
    3: 'pending',
    4: 'held',
    5: 'processing',
    6: 'stopped',
    7: 'canceled',
    8: 'aborted',
    9: 'completed',
}
TERMINAL_JOB_STATES = {'canceled', 'aborted', 'completed'}
JOB_STATE_ZH = {
    'pending': '排队等待打印',
    'held': '任务已挂起',
    'processing': '正在渲染或发送给打印机',
    'stopped': '任务已暂停',
    'canceled': '任务已取消',
    'aborted': '打印失败，任务已中止',
    'completed': '任务已发送完成',
    'unknown': '任务状态未知',
}

# 标准 RFC 8011 / CUPS 原因码（剥离 -error/-warning/-report 后缀后匹配）
REASONS_ZH = {
    'media-empty': ('缺纸', '缺纸，请补充 A4 纸张后重试', 'error'),
    'media-needed': ('缺纸', '等待装纸，请补充 A4 纸张', 'error'),
    'media-jam': ('卡纸', '发生卡纸，请打开打印机清理卡纸', 'error'),
    'media-low': ('纸张偏少', '纸盒纸张偏少，请及时补充', 'warn'),
    'cover-open': ('机盖未关', '机盖或前盖未关严，请合上后再试', 'error'),
    'door-open': ('机盖未关', '打印机舱门未关严，请合上后再试', 'error'),
    'interlock-open': ('机盖未关', '安全互锁开关打开，请检查机盖', 'error'),
    'toner-empty': ('缺碳粉', '碳粉已耗尽，请更换粉盒', 'error'),
    'ink-empty': ('缺墨', '墨水已耗尽，请补充墨水', 'error'),
    'marker-supply-empty': ('耗材耗尽', '碳粉或墨水已耗尽，请更换或补充', 'error'),
    'toner-low': ('碳粉偏低', '碳粉偏低，请注意备货', 'warn'),
    'ink-low': ('墨水偏低', '墨水偏低，请注意补充', 'warn'),
    'marker-supply-low': ('耗材偏低', '碳粉或墨水偏低，请注意补充', 'warn'),
    'marker-waste-full': ('废粉/废墨已满', '废粉仓或废墨垫已满，请清理或维护', 'error'),
    'waste-receptacle-full': ('废粉/废墨已满', '废粉仓或废墨垫已满，请清理或维护', 'error'),
    'marker-waste-almost-full': ('废粉/废墨将满', '废粉仓或废墨垫接近已满', 'warn'),
    'output-area-full': ('出纸托盘满', '出纸托盘已满，请先取走纸张', 'error'),
    'output-area-almost-full': ('出纸托盘将满', '出纸托盘接近已满，请及时取纸', 'warn'),
    'paused': ('已暂停', '打印队列已暂停，请在路由器端排查恢复', 'error'),
    'printer-paused': ('已暂停', '打印队列已暂停，请在路由器端排查恢复', 'error'),
    'offline': ('离线', '打印机离线或未就绪，请检查电源与 USB 线', 'error'),
    'connecting-to-device': ('连接中', '正在连接打印机，请稍候', 'warn'),
    'timed-out': ('连接超时', '连接打印机超时，请检查电源与 USB 线', 'error'),
    'stopped-partly': ('异常停机', '打印机上报异常停机状态', 'error'),
    'cups-filter-crashed': ('渲染崩溃', '文档渲染组件异常退出（可能内存不足或文件异常）', 'error'),
    'cups-missing-filter': ('缺少驱动', '缺少所需的打印驱动或滤镜组件', 'error'),
    'cups-insecure-filter': ('驱动权限异常', '打印滤镜权限异常，拒绝执行', 'error'),
    'cups-remote-stopped': ('端口异常', '后端打印服务已停止，请检查 p910nd', 'error'),
    'cups-remote-down': ('端口离线', '后端打印端口不可达，请检查 USB 连接', 'error'),
    'cups-waiting-for-job-completed': ('等待出纸', '数据已发出，等待打印机完成出纸', 'info'),
    'job-printing': ('打印中', '正在向打印机发送数据', 'info'),
    'job-incoming': ('接收中', '正在接收打印文档', 'info'),
    'job-interpreting': ('解析中', '正在解析打印文档', 'info'),
    'job-transforming': ('渲染中', '正在渲染打印页面', 'info'),
    'job-hold-until-specified': ('已挂起', '任务已挂起等待', 'warn'),
    'job-data-insufficient': ('文档异常', '文档数据不完整，无法打印', 'error'),
    'document-format-error': ('格式错误', '文档格式解析失败，请另存为标准 PDF/图片重试', 'error'),
    'document-unprintable': ('无法打印', '文档内容无法渲染，请转换后重试', 'error'),
    'job-canceled-by-user': ('已取消', '任务已取消', 'info'),
    'job-canceled-at-device': ('机端取消', '任务在打印机端被取消', 'warn'),
    'aborted-by-system': ('服务中止', '任务被打印服务中止', 'error'),
    'cups-aborted': ('服务中止', '任务被打印服务中止', 'error'),
    'processing-to-stop-point': ('正在停止', '任务正在停止', 'warn'),
    'spool-area-full': ('缓存已满', '外置打印盘缓存空间不足', 'error'),
    'other': ('设备异常', '打印机上报了未分类的异常状态', 'warn'),
}

LOG_PATTERNS = [
    (r'unable to connect|connection refused|network is unreachable|no route to host', '无法连接到本地打印端口（p910nd），请检查 USB 与打印服务'),
    (r'broken pipe|error writing|write failed|socket.*error', '向打印机发送数据时连接中断，请检查电源与 USB 线'),
    (r'no such device|device disconnected', 'USB 打印设备已断开，请重新插拔确认'),
    (r'no space left|disk full', '外置打印盘空间已满，无法继续处理任务'),
    (r'out of memory|cannot allocate|killed|oom', '打印渲染内存不足，请尝试降低 PDF 复杂度或分批打印'),
    (r'filter failed|rastertobrlaser|epson-escpr|ghostscript|gs exited', '文档渲染失败，请检查文件是否损坏或重新导出 PDF'),
    (r'media[- ]jam|paper jam', '打印机报告卡纸，请打开清理'),
    (r'out of paper|media[- ]empty|no paper', '打印机报告缺纸，请补充 A4 纸张'),
    (r'cover[- ]open|door[- ]open', '打印机机盖未关严'),
    (r'toner.*empty|ink.*empty|out of (?:toner|ink)', '碳粉或墨水已耗尽'),
    (r'offline|timed out|timeout', '打印机离线或响应超时'),
]

_SEV_RANK = {'ok': 0, 'info': 0, 'warn': 1, 'error': 2}


def document_type(declared, header):
    # 允许手机文件选择器遗漏 MIME，拒绝声明类型与文件头冲突。
    declared = {'image/jpg': 'image/jpeg'}.get(declared, declared)
    for kind, signature in FORMATS.items():
        if header.startswith(signature) and declared in (None, '', 'application/octet-stream', kind):
            return kind
    return None


def sanitize_detail(text, limit=160):
    """脱敏服务报错文本：移除路径、IP、内部用户名和可打印外字符。"""
    if not text:
        return ''
    cleaned = str(text)
    cleaned = re.sub(r'\bweb-[0-9a-f]{8,}\b', '[user]', cleaned, flags=re.I)
    cleaned = re.sub(r'(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?', '[ip]', cleaned)
    cleaned = re.sub(r'/(?:jobs|tmp|usr|var|etc|dev)(?:/[^\s"\')\]>,;]*)?', '[path]', cleaned)
    cleaned = re.sub(r'\b(?:job-name|title|document-name)\s*[:=]\s*(?:"[^"]*"|\'[^\']*\'|\S+)', '[doc]', cleaned, flags=re.I)
    cleaned = ''.join(ch if ch.isprintable() and ch not in '\r\n\t' else ' ' for ch in cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    return cleaned[:limit]


def reason_info(raw):
    """解析单个 IPP state-reason，返回 (base, short, desc, severity) 或 None。"""
    if not raw or raw == 'none':
        return None
    suffix_sev = None
    base = raw
    for suffix, sev in (('-error', 'error'), ('-warning', 'warn'), ('-report', 'info')):
        if raw.endswith(suffix):
            base = raw[:-len(suffix)]
            suffix_sev = sev
            break
    hit = REASONS_ZH.get(base)
    if hit:
        short, desc, sev = hit
        if suffix_sev == 'error' and sev != 'error':
            sev = 'error'
        elif suffix_sev == 'warn' and sev == 'info':
            sev = 'warn'
        return base, short, desc, sev
    if suffix_sev == 'error':
        return base, '设备报错', f'打印机上报错误：{sanitize_detail(raw, 48)}', 'error'
    if suffix_sev == 'warn':
        return base, '设备提醒', f'打印机上报提醒：{sanitize_detail(raw, 48)}', 'warn'
    return None


def translate_log_line(line):
    lower = line.lower()
    for pattern, zh in LOG_PATTERNS:
        if re.search(pattern, lower):
            return zh
    return ''


def ipp_attr(tag, name, value):
    raw_name = name.encode('utf-8') if isinstance(name, str) else name
    raw_val = value.encode('utf-8') if isinstance(value, str) else value
    return struct.pack('>BH', tag, len(raw_name)) + raw_name + struct.pack('>H', len(raw_val)) + raw_val


def ipp_request(op_id, printer_uri, extra_attrs=(), requested=(), user=None, req_id=1):
    body = bytearray(struct.pack('>BBHIB', 2, 0, op_id, req_id, 0x01))
    body += ipp_attr(0x47, b'attributes-charset', b'utf-8')
    body += ipp_attr(0x48, b'attributes-natural-language', b'en')
    body += ipp_attr(0x45, b'printer-uri', printer_uri)
    for tag, name, value in extra_attrs:
        body += ipp_attr(tag, name, value)
    if user:
        body += ipp_attr(0x42, b'requesting-user-name', user)
    for idx, attr_name in enumerate(requested):
        body += ipp_attr(0x44, b'requested-attributes' if idx == 0 else b'', attr_name)
    body += b'\x03'
    return bytes(body)


def parse_ipp(data):
    """安全解析 IPP 响应，返回 (status_code, {attr_name: [values]})。"""
    if len(data) < 8:
        raise ValueError('IPP 响应过短')
    status = struct.unpack_from('>H', data, 2)[0]
    pos = 8
    limit = len(data)
    attrs = {}
    last_name = None
    while pos < limit:
        tag = data[pos]
        pos += 1
        if tag == 0x03:  # end-of-attributes-tag
            break
        if tag <= 0x0f:  # delimiter tag
            last_name = None
            continue
        if pos + 2 > limit:
            raise ValueError('IPP 属性名长度越界')
        nlen = struct.unpack_from('>H', data, pos)[0]
        pos += 2
        if pos + nlen + 2 > limit:
            raise ValueError('IPP 属性内容越界')
        name = data[pos:pos + nlen].decode('utf-8', 'replace') if nlen else last_name
        pos += nlen
        vlen = struct.unpack_from('>H', data, pos)[0]
        pos += 2
        if pos + vlen > limit:
            raise ValueError('IPP 属性值越界')
        raw = data[pos:pos + vlen]
        pos += vlen
        if name is None:
            continue
        last_name = name
        if tag in (0x21, 0x23) and vlen == 4:
            val = struct.unpack('>I', raw)[0]
        elif tag == 0x22 and vlen == 1:
            val = bool(raw[0])
        elif tag in (0x41, 0x42, 0x44, 0x45, 0x47, 0x48, 0x49):
            val = raw.decode('utf-8', 'replace')
        elif tag in (0x10, 0x11, 0x12, 0x13, 0x15):
            continue
        else:
            val = raw
        attrs.setdefault(name, []).append(val)
    return status, attrs


def ipp_call(op_id, printer_name, extra_attrs=(), requested=(), user=None, timeout=2.5):
    uri = f'ipp://{CUPS_HOST}:{CUPS_PORT}/printers/{printer_name}'
    payload = ipp_request(op_id, uri, extra_attrs=extra_attrs, requested=requested, user=user)
    conn = http.client.HTTPConnection(CUPS_HOST, CUPS_PORT, timeout=timeout)
    try:
        conn.request('POST', f'/printers/{printer_name}', payload,
                     {'Content-Type': 'application/ipp'})
        resp = conn.getresponse()
        body = resp.read(262144)
        if resp.status != 200:
            raise OSError(f'HTTP {resp.status}')
        return parse_ipp(body)
    finally:
        conn.close()


def port_listening(port, tcp_path='/proc/net/tcp'):
    """只读检测 /proc/net/tcp 确认本地打印端口是否 LISTEN，绝不建连抢占 p910nd。"""
    path = Path(tcp_path)
    if not path.is_file():
        return None
    target = f'{int(port):04X}'
    try:
        lines = path.read_text(encoding='ascii', errors='ignore').splitlines()[1:]
    except OSError:
        return None
    for line in lines:
        parts = line.split()
        if len(parts) < 4 or parts[3] != '0A':
            continue
        local = parts[1]
        if ':' not in local:
            continue
        addr_hex, port_hex = local.rsplit(':', 1)
        if port_hex.upper() == target and addr_hex.upper() in ('00000000', '0100007F'):
            return True
    return False


class CupsLogWatch:
    """拦截 cupsd stderr 错误摘要供上位机查询，同时原样透传给系统 stderr。"""
    def __init__(self, max_entries=24, ttl=180):
        self.lock = threading.Lock()
        self.entries = deque(maxlen=max_entries)
        self.by_queue = {}
        self.by_job = {}
        self.job_to_queue = {}
        self.global_error = None
        self.ttl = ttl

    def register_job(self, job_id, queue):
        with self.lock:
            self.job_to_queue[int(job_id)] = queue
            if len(self.job_to_queue) > 64:
                self.job_to_queue.pop(next(iter(self.job_to_queue)))

    def ingest_line(self, line, now=None):
        now = time.monotonic() if now is None else now
        stripped = line.strip()
        if not stripped:
            return
        # 仅保留 E/W 级别或匹配关键故障词的行，防止正常日志冲刷缓冲区
        is_err = bool(re.match(r'^[EW]\s+\[', stripped))
        zh = translate_log_line(stripped)
        if not is_err and not zh:
            return
        # 忽略无关的启动噪音
        if is_err and re.search(r'Unknown directive|No limit for|Scheduler is running', stripped, re.I) and not zh:
            return
        job_match = re.search(r'\[Job\s+(\d+)\]', stripped)
        job_id = int(job_match.group(1)) if job_match else None
        q_match = re.search(r'\b(brother|epson)(?:-\d+)?\b', stripped, re.I)
        queue = q_match.group(1).lower() if q_match else None
        detail = sanitize_detail(re.sub(r'^[EWI]\s+\[[^\]]+\]\s*(?:\[Job\s+\d+\]\s*)?', '', stripped))
        entry = {
            'ts': now,
            'zh': zh or '打印服务报告错误',
            'detail': detail,
            'queue': queue,
            'job_id': job_id,
        }
        with self.lock:
            if queue is None and job_id is not None:
                queue = self.job_to_queue.get(job_id)
                entry['queue'] = queue
            self.entries.append(entry)
            if job_id is not None:
                self.by_job[job_id] = entry
                if len(self.by_job) > 64:
                    self.by_job.pop(next(iter(self.by_job)))
            if queue:
                self.by_queue[queue] = entry
            elif is_err and zh:
                self.global_error = entry

    def recent_for_queue(self, queue, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            entry = self.by_queue.get(queue)
            if not entry or now - entry['ts'] > self.ttl:
                return None
            return {'zh': entry['zh'], 'detail': entry['detail'], 'age_s': max(0, int(now - entry['ts']))}

    def recent_for_job(self, job_id, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            entry = self.by_job.get(int(job_id))
            if not entry or now - entry['ts'] > self.ttl:
                return None
            return {'zh': entry['zh'], 'detail': entry['detail'], 'age_s': max(0, int(now - entry['ts']))}

    def recent_global(self, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            entry = self.global_error
            if not entry or now - entry['ts'] > self.ttl:
                return None
            return {'zh': entry['zh'], 'detail': entry['detail'], 'age_s': max(0, int(now - entry['ts']))}

    def pump(self, stream, sink=None):
        sink = sys.stderr if sink is None else sink
        try:
            for raw in iter(stream.readline, b''):
                text = raw.decode('utf-8', 'replace')
                try:
                    sink.write(text)
                    sink.flush()
                except OSError:
                    pass
                self.ingest_line(text)
        except OSError:
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass


def prepare(address, queues):
    for name in ('etc/ppd', 'spool/tmp', 'state', 'cache'):
        (JOBS / name).mkdir(parents=True, exist_ok=True)
    entries = []
    for key, slot in queues.items():
        if key not in MODELS or slot not in ('0', '1', '2'):
            raise ValueError('未识别的打印槽位')
        shutil.copyfile(ROOT / (key + '.ppd'), JOBS / 'etc/ppd' / (key + '.ppd'))
        entries.append(f"""<Printer {key}>
Info {MODELS[key]}
Type {12 if key == "epson" else 4}
DeviceURI socket://127.0.0.1:910{slot}/?waiteof=false
State Idle
Accepting Yes
Shared Yes
ErrorPolicy abort-job
JobSheets none none
</Printer>
""")
    (JOBS / 'etc/printers.conf').write_text(''.join(entries))
    (JOBS / 'etc/cupsd.conf').write_text((ROOT / 'cupsd.conf').read_text().replace('LAN_ADDRESS', address))
    shutil.copyfile(ROOT / 'cups-files.conf', JOBS / 'etc/cups-files.conf')


def _build_printer_health(key, slot, ipp_attrs, logwatch=None, tcp_path='/proc/net/tcp'):
    state_code = (ipp_attrs.get('printer-state') or [0])[0]
    state = PRINTER_STATES.get(state_code, 'unknown')
    accepting = bool((ipp_attrs.get('printer-is-accepting-jobs') or [False])[0])
    raw_reasons = [str(r) for r in ipp_attrs.get('printer-state-reasons', []) if r and r != 'none']
    cups_msg = sanitize_detail((ipp_attrs.get('printer-state-message') or [''])[0])
    listening = port_listening(9100 + int(slot), tcp_path=tcp_path)
    link = 'unknown' if listening is None else ('ok' if listening else 'port_down')

    severity = 'ok'
    summaries = []
    messages = []
    for raw in raw_reasons:
        info = reason_info(raw)
        if not info:
            continue
        _, short, desc, sev = info
        if _SEV_RANK[sev] > _SEV_RANK[severity]:
            severity = sev
        if short not in summaries:
            summaries.append(short)
        if desc not in messages:
            messages.append(desc)

    log_entry = logwatch.recent_for_queue(key) if logwatch else None
    ready = accepting and state != 'stopped' and link != 'port_down'

    if link == 'port_down':
        state = 'offline'
        severity = 'error'
        summaries.insert(0, '端口未监听')
        messages.insert(0, f'USB 打印端口 910{slot} 未监听，请检查打印机电源、USB 线或 p910nd 服务')
    elif not accepting:
        severity = 'error'
        if '已停止接收' not in summaries:
            summaries.insert(0, '已停止接收')
        messages.insert(0, '打印队列当前不接收新任务')
    elif state == 'stopped':
        severity = 'error'
        if not summaries:
            summaries.append('已暂停')
            messages.append('打印队列已暂停或停机，请检查打印机状态')

    # 若状态已停机/有错，或者存在 180 秒内的 CUPS 日志报错，则附带给上位机看
    last_error = None
    error_age = None
    if log_entry:
        last_error = f"{log_entry['zh']}" + (f"（{log_entry['detail']}）" if log_entry['detail'] else '')
        error_age = log_entry['age_s']
        if state == 'stopped' and not messages:
            messages.append(log_entry['zh'])

    if ready:
        if severity == 'error':
            summary = summaries[0] if summaries else '就绪'
            message = '；'.join(messages) if messages else '就绪'
        elif severity == 'warn':
            summary = summaries[0] if summaries else '提醒'
            message = '；'.join(messages) if messages else '可打印，但设备有提醒'
        elif state == 'printing':
            summary = '打印中'
            message = '正在打印当前任务，新任务将排队等待'
        else:
            summary = '就绪'
            message = '就绪，可接收打印任务'
    else:
        summary = summaries[0] if summaries else ('离线' if state == 'offline' else '不可用')
        message = '；'.join(messages) if messages else '当前队列不可用，请检查打印机'

    return ready, {
        'name': MODELS.get(key, key),
        'slot': slot,
        'state': state,
        'accepting': accepting,
        'link': link,
        'severity': severity,
        'reasons': raw_reasons,
        'summary': summary,
        'message': message,
        'cups_message': cups_msg,
        'last_error': last_error,
        'error_age_s': error_age,
        'options': PRINT_OPTIONS.get(key),
    }


def collect_health(queues, logwatch=None, tcp_path='/proc/net/tcp'):
    """查询各队列 IPP 状态与端口连通性，返回 (ready_list, printers_dict, service_error)。"""
    ready = []
    printers = {}
    errors = []
    for key, slot in queues.items():
        try:
            st, attrs = ipp_call(
                0x000b,
                key,
                requested=(
                    'printer-state',
                    'printer-state-reasons',
                    'printer-state-message',
                    'printer-is-accepting-jobs',
                ),
                timeout=2.0,
            )
            if st >= 0x0400:
                raise OSError(f'IPP 0x{st:04x}')
            ok, detail = _build_printer_health(key, slot, attrs, logwatch=logwatch, tcp_path=tcp_path)
            printers[key] = detail
            if ok:
                ready.append(key)
        except (OSError, ValueError, http.client.HTTPException) as err:
            errors.append(sanitize_detail(str(err), 64))
            log_entry = logwatch.recent_for_queue(key) if logwatch else None
            printers[key] = {
                'name': MODELS.get(key, key),
                'slot': slot,
                'state': 'unknown',
                'accepting': False,
                'link': 'unknown',
                'severity': 'error',
                'reasons': [],
                'summary': '状态未知',
                'message': '无法从打印调度服务读取该队列状态',
                'cups_message': sanitize_detail(str(err), 80),
                'last_error': (log_entry['zh'] + (f"（{log_entry['detail']}）" if log_entry['detail'] else '')) if log_entry else None,
                'error_age_s': log_entry['age_s'] if log_entry else None,
                'options': PRINT_OPTIONS.get(key),
            }
    global_err = logwatch.recent_global() if logwatch else None
    service_error = None
    if len(errors) == len(queues) and queues:
        service_error = '打印调度服务暂未响应，请稍后刷新或检查路由器状态'
    elif global_err and not ready:
        service_error = global_err['zh'] + (f"（{global_err['detail']}）" if global_err['detail'] else '')
    return ready, printers, service_error


def status():
    response = subprocess.run(['lpstat', '-h', CUPS, '-a'], capture_output=True,
                              text=True, timeout=4, check=True)
    return {line.split()[0] for line in response.stdout.splitlines() if ' accepting requests' in line
            and ' not accepting' not in line}


def _unpack_receipt(record):
    """兼容旧版 3 元组 (expires, owner, job) 与新版字典记录。"""
    if isinstance(record, dict):
        return record
    expires, owner, job = record
    m = re.fullmatch(r'(brother|epson)-([0-9]+)', job)
    return {
        'expires': expires,
        'owner': owner,
        'job': job,
        'queue': m.group(1) if m else None,
        'job_id': int(m.group(2)) if m else None,
        'terminal': None,
    }


def _build_job_status(record, ipp_attrs, printer_info=None, logwatch=None):
    state_code = (ipp_attrs.get('job-state') or [0])[0]
    state = JOB_STATES.get(state_code, 'unknown')
    raw_reasons = [str(r) for r in ipp_attrs.get('job-state-reasons', []) if r and r != 'none']
    cups_msg = sanitize_detail((ipp_attrs.get('job-state-message') or [''])[0])
    pages = (ipp_attrs.get('job-impressions-completed') or [None])[0]
    if not isinstance(pages, int):
        pages = None

    severity = 'ok' if state == 'completed' else ('error' if state in ('aborted', 'stopped') else 'info')
    messages = []
    for raw in raw_reasons:
        info = reason_info(raw)
        if not info:
            continue
        _, _, desc, sev = info
        if _SEV_RANK[sev] > _SEV_RANK[severity]:
            severity = sev
        if desc not in messages:
            messages.append(desc)

    log_entry = logwatch.recent_for_job(record['job_id']) if (logwatch and record.get('job_id')) else None
    last_error = None
    if log_entry:
        last_error = log_entry['zh'] + (f"（{log_entry['detail']}）" if log_entry['detail'] else '')
        if state in ('aborted', 'stopped') and log_entry['zh'] not in messages:
            messages.append(log_entry['zh'])

    # 若任务受阻或中止，叠加目标打印机当前故障原因（如缺纸/卡纸/开盖/端口断开）
    if state in ('pending', 'processing', 'stopped', 'aborted') and printer_info:
        if printer_info.get('severity') == 'error' and printer_info.get('message'):
            if severity != 'error' and printer_info.get('state') in ('stopped', 'offline'):
                severity = 'error'
            if printer_info['message'] not in messages:
                messages.append(printer_info['message'])

    base_msg = JOB_STATE_ZH.get(state, '任务状态未知')
    if state == 'aborted':
        message = f"{base_msg}：" + ('；'.join(messages) if messages else '请展开设备报错详情或检查打印机')
    elif state in ('stopped', 'held'):
        message = f"{base_msg}：" + ('；'.join(messages) if messages else '请检查打印机状态')
    elif state == 'completed':
        message = base_msg + (f'（已处理 {pages} 页）' if pages else '') + '，请到打印机确认取纸'
        if messages and severity != 'ok':
            message += '；提醒：' + '；'.join(messages)
    elif messages:
        message = f"{base_msg} · " + '；'.join(messages)
    else:
        message = base_msg

    return {
        'job': record['job'],
        'queue': record.get('queue'),
        'state': state,
        'done': state in TERMINAL_JOB_STATES,
        'severity': severity,
        'reasons': raw_reasons,
        'pages_done': pages,
        'message': message,
        'cups_message': cups_msg,
        'last_error': last_error,
        'printer_state': printer_info.get('state') if printer_info else None,
        'printer_summary': printer_info.get('summary') if printer_info else None,
        'printer_reasons': printer_info.get('reasons') if printer_info else [],
    }


def query_job_status(record, queues, logwatch=None):
    """查询单条任务状态；若 CUPS 已过期清理则回退到内存缓存的终态。"""
    rec = _unpack_receipt(record)
    printer_info = None
    queue = rec.get('queue')
    if queue and queue in queues:
        try:
            st, pattrs = ipp_call(
                0x000b,
                queue,
                requested=('printer-state', 'printer-state-reasons', 'printer-state-message', 'printer-is-accepting-jobs'),
                timeout=1.5,
            )
            if st < 0x0400:
                _, printer_info = _build_printer_health(queue, queues[queue], pattrs, logwatch=logwatch)
        except (OSError, ValueError, http.client.HTTPException):
            printer_info = None

    if not queue or rec.get('job_id') is None:
        return 404, {'job': rec['job'], 'state': 'unknown', 'done': True, 'message': '无法定位任务编号'}

    try:
        st, jattrs = ipp_call(
            0x0009,
            queue,
            extra_attrs=[(0x21, b'job-id', struct.pack('>I', rec['job_id']))],
            requested=('job-state', 'job-state-reasons', 'job-state-message', 'job-impressions-completed'),
            user=rec['owner'],
            timeout=2.0,
        )
        if st >= 0x0400:
            if rec.get('terminal'):
                return 200, rec['terminal']
            log_entry = logwatch.recent_for_job(rec['job_id']) if logwatch else None
            if log_entry:
                return 200, {
                    'job': rec['job'],
                    'queue': queue,
                    'state': 'unknown',
                    'done': True,
                    'severity': 'warn',
                    'reasons': [],
                    'pages_done': None,
                    'message': '任务已移出队列，最近报错：' + log_entry['zh'],
                    'cups_message': log_entry['detail'],
                    'last_error': log_entry['zh'] + (f"（{log_entry['detail']}）" if log_entry['detail'] else ''),
                    'printer_state': printer_info.get('state') if printer_info else None,
                    'printer_summary': printer_info.get('summary') if printer_info else None,
                    'printer_reasons': printer_info.get('reasons') if printer_info else [],
                }
            return 404, {'job': rec['job'], 'state': 'unknown', 'done': True, 'message': '任务记录已过期，请直接核对打印机'}
        payload = _build_job_status(rec, jattrs, printer_info=printer_info, logwatch=logwatch)
        if isinstance(record, dict) and payload['done']:
            record['terminal'] = payload
        return 200, payload
    except (OSError, ValueError, http.client.HTTPException):
        if rec.get('terminal'):
            return 200, rec['terminal']
        return 503, {'job': rec['job'], 'state': 'unknown', 'done': False, 'message': '暂时无法读取任务状态，请稍后重试'}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        # 不记录文件名、地址和用户请求内容。
        return

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def reply(self, code, payload, mime='application/json'):
        body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        for name, value in [('Content-Type', mime), ('Content-Length', str(len(body))),
                            ('Cache-Control', 'no-store'), ('X-Content-Type-Options', 'nosniff'),
                            ('Content-Security-Policy', "default-src 'self'; img-src 'self' data:; "
                             "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")]:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        host = self.headers.get('Host', '')
        return host in self.server.hosts and self.headers.get('Origin', 'http://' + host) == 'http://' + host

    def job_status(self):
        ticket = self.headers.get('X-Print-Receipt', '')
        raw = self.server.receipts.get(ticket)
        if not raw:
            return self.reply(403, {'message': '查询凭据无效或已过期'})
        rec = _unpack_receipt(raw)
        if rec['expires'] < time.monotonic():
            self.server.receipts.pop(ticket, None)
            return self.reply(403, {'message': '查询凭据已过期'})
        code, payload = query_job_status(raw, self.server.queues, getattr(self.server, 'logwatch', None))
        return self.reply(code, payload)

    def do_GET(self):
        if not self.allowed():
            return self.reply(403, {})
        route = urlsplit(self.path).path
        if route == '/api/health':
            logwatch = getattr(self.server, 'logwatch', None)
            ready, printers, service_error = collect_health(self.server.queues, logwatch=logwatch)
            return self.reply(200 if ready else 503, {
                'queues': ready,
                'printers': printers,
                'service_error': service_error,
            })
        if route == '/api/job':
            return self.job_status()
        mime = {'/': 'text/html; charset=utf-8', '/page.js': 'text/javascript; charset=utf-8',
                '/style.css': 'text/css', '/tokens.css': 'text/css'}.get(route)
        if not mime:
            return self.reply(404, {})
        return self.reply(200, (ROOT / (route[1:] or 'index.html')).read_bytes(), mime)

    def cancel(self):
        # 仅接受当前浏览器持有的随机凭据。任务编号及 CUPS 身份均取自服务端。
        ticket = self.headers.get('X-Print-Receipt', '')
        raw = self.server.receipts.get(ticket)
        if not raw:
            return self.reply(403, {})
        rec = _unpack_receipt(raw)
        if rec['expires'] < time.monotonic():
            self.server.receipts.pop(ticket, None)
            return self.reply(403, {})
        owner, job = rec['owner'], rec['job']
        try:
            subprocess.run(['cancel', '-h', CUPS, '-U', owner, job], check=True,
                           timeout=5, capture_output=True, stdin=subprocess.DEVNULL)
        except subprocess.CalledProcessError:
            detail = {'job': job}
            queues = getattr(self.server, 'queues', {})
            if rec.get('queue') in queues and rec.get('job_id') is not None:
                code, jstatus = query_job_status(raw, queues, getattr(self.server, 'logwatch', None))
                if code == 200:
                    detail.update({'state': jstatus.get('state'), 'message': jstatus.get('message')})
            self.server.receipts.pop(ticket, None)
            return self.reply(409, detail)
        except (OSError, subprocess.TimeoutExpired):
            return self.reply(503, {})
        self.server.receipts.pop(ticket, None)
        return self.reply(200, {'job': job})

    def do_POST(self):
        if not self.allowed() or self.headers.get('X-Print-Request') != 'local':
            return self.reply(403, {})
        parsed_url = urlsplit(self.path)
        route = parsed_url.path
        if route == '/api/cancel':
            return self.cancel()
        match = re.fullmatch(r'/api/print/(brother|epson)/([1-3])', route)
        if not match or match[1] not in self.server.queues:
            return self.reply(404, {})
        try:
            lp_opts, opts_summary = resolve_print_options(match[1], parsed_url.query)
        except ValueError as opt_err:
            return self.reply(400, {'error': str(opt_err)})
        if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1:
            return self.reply(400, {})
        length = self.headers['Content-Length'].strip()
        if not re.fullmatch(r'[0-9]+', length):
            return self.reply(400, {})
        size = int(length)
        if size == 0:
            return self.reply(400, {})
        if size > LIMIT:
            return self.reply(413, {})
        declared = self.headers.get_content_type() if self.headers.get('Content-Type') else None
        if len(self.headers.get_all('Content-Type', [])) > 1:
            return self.reply(400, {})
        deadline = time.monotonic() + 30
        prefix = self.rfile.read(min(8, size))
        mime = document_type(declared, prefix)
        if not mime:
            return self.reply(415, {})
        try:
            if shutil.disk_usage(JOBS).free < 256 * 1024 * 1024:
                return self.reply(507, {'error': '外置打印盘可用空间不足 256 MiB'})
            logwatch = getattr(self.server, 'logwatch', None)
            ready, printers, service_error = collect_health({match[1]: self.server.queues[match[1]]}, logwatch=logwatch)
            if match[1] not in ready:
                info = printers.get(match[1], {})
                return self.reply(503, {
                    'error': info.get('message') or service_error or '目标打印队列当前不可用',
                    'reasons': info.get('reasons', []),
                    'state': info.get('state', 'unknown'),
                })
            with tempfile.NamedTemporaryFile(dir=JOBS) as spool:
                spool.write(prefix)
                remaining = size - len(prefix)
                while remaining:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        return self.reply(408, {})
                    self.connection.settimeout(min(15.0, left))
                    part = self.rfile.read(min(65536, remaining))
                    if not part:
                        return self.reply(400, {})
                    spool.write(part)
                    remaining -= len(part)
                spool.flush()
                # 网页任务不能共享系统账户 lp 作为取消身份。
                owner = 'web-' + uuid.uuid4().hex
                job = subprocess.run(['lp', '-h', CUPS, '-U', owner, '-d', match[1], '-n', match[2],
                                      '-t', 'Mobile', *lp_opts,
                                      '-o', 'document-format=' + mime, spool.name],
                                     timeout=30, check=True, capture_output=True, text=True)
                ident = re.search(r'\b(brother|epson)-([0-9]+)\b', job.stdout)
                if not ident:
                    return self.reply(202, {'job': '', 'summary': opts_summary})
                job_name, queue_name, job_id = ident[0], ident[1], int(ident[2])
                if logwatch:
                    logwatch.register_job(job_id, queue_name)
                tickets = self.server.receipts
                now = time.monotonic()
                for key in list(tickets):
                    if _unpack_receipt(tickets[key])['expires'] < now:
                        del tickets[key]
                if len(tickets) >= 32:
                    del tickets[next(iter(tickets))]
                ticket = uuid.uuid4().hex
                tickets[ticket] = {
                    'expires': now + 300,
                    'owner': owner,
                    'job': job_name,
                    'queue': queue_name,
                    'job_id': job_id,
                    'terminal': None,
                }
                return self.reply(202, {'job': job_name, 'receipt': ticket, 'summary': opts_summary})
        except TimeoutError:
            return self.reply(408, {})
        except subprocess.CalledProcessError as error:
            detail = sanitize_detail(error.stderr or '')
            zh = translate_log_line(detail)
            print('打印提交失败', type(error).__name__, detail, file=sys.stderr)
            return self.reply(503, {'error': zh or '打印服务拒绝了该任务', 'detail': detail})
        except (subprocess.SubprocessError, OSError) as error:
            print('打印提交异常', type(error).__name__, file=sys.stderr)
            return self.reply(503, {'error': '打印服务异常，请检查队列状态'})


def main():
    address = str(ipaddress.IPv4Address(sys.argv[1]))
    queues = dict(arg.split('=', 1) for arg in sys.argv[2:])
    if not queues or len(set(queues.values())) != len(queues):
        raise ValueError('槽位缺失或重复')
    os.umask(0o077)
    os.chdir(JOBS)
    if os.getuid() == 0:
        os.setgroups([])
        os.setgid(7)
        os.setuid(7)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_AS, (224 << 20, 224 << 20))
    resource.setrlimit(resource.RLIMIT_FSIZE, (96 << 20, 96 << 20))
    os.environ.clear()
    os.environ.update(PATH='/usr/sbin:/usr/bin:/sbin:/bin', HOME='/jobs', LANG='C', MALLOC_ARENA_MAX='2', TMPDIR='/jobs/spool/tmp')
    prepare(address, queues)
    args = ['/usr/sbin/cupsd', '-s', '/jobs/etc/cups-files.conf', '-c', '/jobs/etc/cupsd.conf']
    subprocess.run(args + ['-t'], check=True)
    def terminate(*_):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, terminate)
    logwatch = CupsLogWatch()
    cups = subprocess.Popen(args + ['-f'], stderr=subprocess.PIPE, start_new_session=True)
    watcher = threading.Thread(target=logwatch.pump, args=(cups.stderr,), daemon=True)
    watcher.start()
    try:
        with HTTPServer((address, 8632), Handler) as web:
            web.receipts = {}
            web.queues = queues
            web.logwatch = logwatch
            web.hosts = {address + ':8632'}
            web.timeout = 1
            while cups.poll() is None:
                web.handle_request()
        raise RuntimeError('CUPS 意外退出')
    finally:
        if cups.poll() is None:
            os.killpg(cups.pid, signal.SIGTERM)
            try:
                cups.wait(timeout=6)
            except subprocess.TimeoutExpired:
                os.killpg(cups.pid, signal.SIGKILL)
                cups.wait()


if __name__ == '__main__':
    main()
