"""DCP-7040 的本地扫描任务。网页和 eSCL 共用设备、超时及临时文件配额。"""
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

SOURCES = {'Platen': 'FlatBed', 'Feeder': 'Automatic Document Feeder'}
COLORS = {'RGB24': '24bit Color', 'Grayscale8': 'True Gray', 'BlackAndWhite1': 'Black & White'}
DPI = (100, 150, 200, 300, 400, 600)
PAPERS = {'A4': (2480, 3508), 'A5': (1748, 2480), 'Letter': (2550, 3300), 'Legal': (2550, 4200)}
TYPES = {'pdf': 'application/pdf', 'jpg': 'image/jpeg', 'png': 'image/png', 'txt': 'text/plain', 'zip': 'application/zip'}
OUTPUTS = ('pdf', 'jpg', 'png')
INTENTS = ('Document', 'TextAndGraphic', 'Photo', 'Preview')
SCANNER_UUID = '9a7c4e20-7040-4d3b-8f1a-04f901e90001'
ERRORS = {2: '扫描已取消', 3: '设备忙，请等待当前操作完成', 4: '设备未接受扫描参数',
          6: '进稿器卡纸，请取出卡纸后重试', 7: '进稿器没有原稿，请装纸',
          8: '扫描盖未关好', 9: 'USB 通信失败，请检查连接', 10: '扫描内存不足，请降低分辨率',
          11: '无法访问扫描接口，请检查设备权限'}
RESERVE = 256 << 20
TTL = 900
ROOT = Path(__file__).resolve().parent
ENV = dict(PATH='/usr/bin:/bin:/usr/sbin', LANG='C', HOME='/jobs', TMPDIR='/tmp',
           SANE_CONFIG_DIR='/opt/ty-sane', OMP_THREAD_LIMIT='1', MALLOC_ARENA_MAX='2')


class ScanError(Exception):
    def __init__(self, message, code=409, headers=None):
        super().__init__(message)
        self.code = code
        self.headers = headers


def validate(data):
    opts = dict(source='Platen', color='Grayscale8', dpi=300, paper='A4', pages=1,
                brightness=0, contrast=0, ocr=False, format='pdf', x=0, y=0, width=0, height=0)
    if not isinstance(data, dict) or data.keys() - opts.keys():
        raise ValueError('未知扫描选项')
    opts.update(data)
    for k in ('dpi', 'pages', 'brightness', 'contrast', 'x', 'y', 'width', 'height'):
        if type(opts[k]) is not int:
            raise ValueError('扫描数值无效')
    for k, choices in [('source', SOURCES), ('color', COLORS), ('paper', PAPERS), ('format', OUTPUTS)]:
        if not isinstance(opts[k], str) or opts[k] not in choices:
            raise ValueError('不支持的扫描参数')
    feeder = opts['source'] == 'Feeder'
    if opts['dpi'] not in DPI or not 1 <= opts['pages'] <= (35 if feeder else 1):
        raise ValueError('分辨率或扫描张数超出范围')
    if type(opts['ocr']) is not bool or opts['format'] == 'txt':
        raise ValueError('不支持的输出类型')
    if any(abs(opts[k]) > 50 for k in ('brightness', 'contrast')):
        raise ValueError('亮度或对比度超出范围')
    if not opts['width'] and not opts['height']:
        opts['width'], opts['height'] = PAPERS[opts['paper']]
    for axis, length, bound in [('x', 'width', 2550), ('y', 'height', 4200 if feeder else 3508)]:
        if opts[axis] < 0 or opts[length] < 1 or opts[axis] + opts[length] > bound:
            raise ValueError('扫描区域超出所选稿台范围')
    return opts


def command(device, opts):
    if not re.fullmatch(r'brother:bus\d+;dev\d+', device):
        raise ValueError('未识别的设备地址')
    args = ['scanimage', '-d', device, '--source', SOURCES[opts['source']], '--mode', COLORS[opts['color']],
            '--resolution', str(opts['dpi']), '--format=png', '--batch=page-%03d.png',
            '--batch-count=' + str(opts['pages'])]
    for k, opt in [('x', '-l'), ('y', '-t'), ('width', '-x'), ('height', '-y')]:
        args.extend([opt, f"{opts[k] * 25.4 / 300:.3f}"])
    for k in ('brightness', 'contrast'):
        if opts[k]:
            args.extend(['--' + k, str(opts[k])])
    return args


def render(path, dpi, jpeg):
    # 每次仅解码一页，子进程退出后立即释放图像内存。
    from PIL import Image
    with Image.open(path) as im:
        if im.format != 'PNG' or im.width * im.height > 45_000_000:
            raise ValueError('扫描页无效或过大')
        im.load()
        if im.mode not in ('1', 'L', 'RGB'):
            raise ValueError('扫描颜色格式无效')
        # 先写同目录临时文件再原子替换，避免 eSCL 或网页读到半成品。
        def atomic(target, fmt, **kwargs):
            tmp = target.with_name('.' + target.name + '.part')
            try:
                im.save(tmp, fmt, **kwargs)
                os.replace(tmp, target)
            finally:
                tmp.unlink(missing_ok=True)
        atomic(path.with_suffix('.pdf'), 'PDF', resolution=dpi, **({} if im.mode == '1' else {'quality': 90}))
        if jpeg:
            atomic(path.with_suffix('.jpg'), 'JPEG', dpi=(dpi, dpi), quality=92)
        im.thumbnail((800, 1000))
        atomic(path.with_suffix('.preview.jpg'), 'JPEG', quality=84)


class Job:
    def __init__(self, base, opts, native):
        self.key = uuid.uuid4().hex
        self.folder = Path(tempfile.mkdtemp(prefix='scan-', dir=base))
        self.opts = opts
        self.native = native
        self.state = 'scanning'
        self.message = '正在读取原稿'
        self.count = self.sent = 0
        self.cond = threading.Condition()
        self.ready_pages = 0
        self.pdf_ready = False
        self.error_reason = None
        self.wait_timeout = 2.0
        self.cancel = threading.Event()
        self.done = threading.Event()
        self.updated = time.monotonic()
        self.action = threading.Lock()
        self.worker = None

    def status(self):
        return dict(id=self.key, state=self.state, message=self.message, pages=self.count,
                    ocr=self.opts['ocr'], format=self.opts['format'])

    def available(self):
        # 返回 (已可取走的页数, PDF 是否就绪)；兼容直接写 state/count 的旧式完成方式。
        if self.done.is_set() and self.state == 'ready':
            return max(self.ready_pages, self.count), self.pdf_ready or (self.folder/'scan.pdf').is_file()
        return self.ready_pages, self.pdf_ready

    def check(self):
        if self.cancel.is_set():
            raise ScanError('已取消扫描')
        if shutil.disk_usage(self.folder).free < RESERVE:
            raise ScanError('外置盘可用空间不足，请清理后重试', 507)

    def run(self, args, timeout, capture=False):
        self.check()
        with tempfile.TemporaryFile(dir=self.folder) as err:
            proc = subprocess.Popen(args, cwd=self.folder, env=ENV, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=err, start_new_session=True)
            end = time.monotonic() + timeout
            try:
                while proc.poll() is None:
                    self.check()
                    if time.monotonic() > end:
                        raise ScanError('操作超时，请检查设备和原稿', 504)
                    if capture:
                        self.count = len(list(self.folder.glob('page-???.png')))
                    try:
                        proc.wait(timeout=0.4)
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if proc.poll() is None:
                    proc.send_signal(signal.SIGINT)
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
            self.check()
            if proc.returncode:
                err.seek(0)
                detail = err.read(512).decode('utf-8', 'replace').strip()
                if capture and proc.returncode == 7 and self.opts['source'] == 'Feeder' and (self.folder/'page-001.png').is_file():
                    return
                if capture and proc.returncode == 7 and not (self.folder/'page-001.png').is_file():
                    self.error_reason = 'AdfEmpty'
                elif capture and proc.returncode == 6:
                    self.error_reason = 'AdfJam'
                print('扫描子进程失败', args[0], proc.returncode, detail, file=sys.stderr)
                msg = ERRORS.get(proc.returncode, '扫描失败，请检查原稿和驱动') if capture else '扫描结果处理失败'
                raise ScanError(msg, 503)

    def acquire(self, device):
        try:
            self.run(command(device, self.opts), 180 + self.opts['pages'] * 90, capture=True)
            pages = sorted(self.folder.glob('page-???.png'))
            if not 1 <= len(pages) <= self.opts['pages']:
                raise ScanError('设备未返回有效页面')
            self.count = len(pages)
            self.state = 'processing'
            pdfs = []
            for index, page in enumerate(pages, 1):
                if page.name != f'page-{index:03d}.png' or not page.stat().st_size:
                    raise ScanError('扫描页不连续或为空')
                self.message = f'正在处理第 {index} / {self.count} 页'
                self.run([sys.executable, '-IB', str(ROOT/'scanner.py'), page.name,
                          str(self.opts['dpi']), self.opts['format']], 120)
                if self.opts['ocr']:
                    self.message = f'正在识别第 {index} / {self.count} 页文字'
                    self.run(['tesseract', page.name, page.stem, '-l', 'chi_sim+eng',
                              '--dpi', str(self.opts['dpi']), 'pdf', 'txt'], 300)
                pdfs.append(page.with_suffix('.pdf').name)
                with self.cond:
                    self.ready_pages = index
                    self.cond.notify_all()
            merged = self.folder/'.scan.pdf.part'
            try:
                if self.count == 1:
                    os.link(self.folder/pdfs[0], merged)
                else:
                    self.run(['pdfunite', *pdfs, merged.name], 180)
                os.replace(merged, self.folder/'scan.pdf')
            finally:
                merged.unlink(missing_ok=True)
            with self.cond:
                self.pdf_ready = True
                self.cond.notify_all()
            if self.opts['ocr']:
                with (self.folder/'scan.txt').open('xb') as out:
                    for page in pages:
                        out.write(page.with_suffix('.txt').read_bytes() + b'\n')
            self.check()
            self.message = f'扫描完成，共 {self.count} 页'
            self.state = 'ready'
        except (OSError, ScanError, ValueError, subprocess.SubprocessError) as exc:
            self.state = 'canceled' if self.cancel.is_set() else 'failed'
            if self.cancel.is_set():
                self.error_reason = 'JobCanceledByUser'
            elif not self.error_reason:
                self.error_reason = 'JobAborted'
            self.message = str(exc) if isinstance(exc, ScanError) else '处理失败，请检查磁盘或扫描设备'
            print('扫描任务结束', self.state, exc, file=sys.stderr)
        finally:
            self.updated = time.monotonic()
            self.done.set()
            with self.cond:
                self.cond.notify_all()


class Scanner:
    def __init__(self, base, address, enabled, marker=Path('/dev/scanner-ready'), saved=Path('/scans')):
        self.base, self.address, self.enabled = base, address, enabled
        self.marker, self.saved = marker, saved
        self.lock = threading.Lock()
        self.history = {}
        self.active = None
        self.device = self.node = None
        self.next_probe = 0
        self.stopping = False

    def present(self):
        if not self.enabled:
            return None
        try:
            if abs(time.time() - self.marker.stat().st_mtime) > 15:
                return None
            name = self.marker.read_text().strip()
            if re.fullmatch(r'\d{3}/\d{3}', name) and stat.S_ISCHR((Path('/dev/bus/usb')/name).stat().st_mode):
                return name
        except FileNotFoundError:
            return None
        except OSError as exc:
            print('扫描设备状态读取失败', exc, file=sys.stderr)
        return None

    def online(self):
        return bool(self.device and self.node and self.node == self.present())

    def probe(self, node):
        try:
            result = subprocess.run(['scanimage', '-f', '%d%n'], env=ENV, timeout=8, check=True,
                                    capture_output=True, text=True)
            found = [x for x in result.stdout.splitlines() if re.fullmatch(r'brother:bus\d+;dev\d+', x)]
            if len(found) != 1:
                raise ValueError('扫描驱动未找到唯一的 DCP-7040')
            with self.lock:
                if node == self.present() and not self.stopping:
                    self.device, self.node = found[0], node
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            print('扫描接口探测失败', exc, file=sys.stderr)

    def maintain(self):
        now = time.monotonic()
        node = self.present()
        with self.lock:
            if self.node != node:
                self.device = self.node = None
                if self.active and self.active.state == 'scanning':
                    self.active.cancel.set()
            if node and not self.device and now >= self.next_probe and not self.stopping:
                self.next_probe = now + 20
                threading.Thread(target=self.probe, args=(node,), daemon=True).start()
            expired = [self.history.pop(key) for key, job in list(self.history.items())
                       if job.done.is_set() and now - job.updated > TTL and not job.action.locked()]
        for job in expired:
            try:
                shutil.rmtree(job.folder)
            except OSError as exc:
                print('清理过期扫描失败', exc, file=sys.stderr)

    def start(self, settings, native=False):
        opts = validate(settings)
        with self.lock:
            if self.stopping or not self.online():
                raise ScanError('未检测到已绑定的 DCP-7040 扫描接口', 503)
            if self.active and not self.active.done.is_set():
                raise ScanError('扫描仪正在处理另一项任务，请稍后重试', 503)
            if len(self.history) >= 16 or shutil.disk_usage(self.base).free < RESERVE * 2:
                raise ScanError('暂存空间不足，请删除已完成的扫描任务', 507)
            job = Job(self.base, opts, native)
            self.history[job.key] = self.active = job
            job.worker = threading.Thread(target=job.acquire, args=(self.device,), daemon=True)
            try:
                job.worker.start()
            except RuntimeError:
                self.active = None
                self.history.pop(job.key)
                shutil.rmtree(job.folder)
                raise ScanError('扫描线程暂时不可用', 503)
            return job

    def find(self, key):
        with self.lock:
            job = self.history.get(key)
            if not job:
                raise ScanError('任务不存在或已过期', 404)
            job.updated = time.monotonic()
            return job

    def remove(self, job):
        with self.lock:
            if not job.done.is_set():
                job.cancel.set()
                return
            if job.action.locked():
                raise ScanError('任务正在导出，请稍后删除')
            if not self.history.pop(job.key, None):
                raise ScanError('任务已删除', 404)
        shutil.rmtree(job.folder)

    def close(self):
        with self.lock:
            self.stopping = True
            active = self.active
            if active:
                active.cancel.set()
        if active:
            active.worker.join(6)

    def handle(self, handler):
        try:
            return dispatch(self, handler)
        except ScanError as exc:
            return handler.reply(exc.code, {'error': str(exc)}, headers=exc.headers)
        except (ValueError, ET.ParseError, EOFError) as exc:
            return handler.reply(400, {'error': '扫描参数无效：' + str(exc)[:120]})
        except (BrokenPipeError, ConnectionResetError):
            print('扫描客户端已断开', file=sys.stderr)
        except (OSError, subprocess.SubprocessError) as exc:
            print('扫描服务错误', exc, file=sys.stderr)
            return handler.reply(503, {'error': '扫描设备或存储暂时不可用'})


NS = 'xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03" xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm"'
VERSION = '<pwg:Version>2.0</pwg:Version>'


def capabilities(address=None):
    colors = ''.join(f'<scan:ColorMode>{v}</scan:ColorMode>' for v in COLORS)
    formats = ''.join(f'<pwg:DocumentFormat>{TYPES[k]}</pwg:DocumentFormat>' for k in ('jpg', 'png', 'pdf'))
    res = ''.join(f'<scan:DiscreteResolution><scan:XResolution>{n}</scan:XResolution>'
                  f'<scan:YResolution>{n}</scan:YResolution></scan:DiscreteResolution>' for n in DPI)
    intents = ''.join(f'<scan:Intent>{v}</scan:Intent>' for v in INTENTS)
    def source(tag, height):
        return (f'<scan:{tag}><scan:MinWidth>1</scan:MinWidth><scan:MaxWidth>2550</scan:MaxWidth>'
                f'<scan:MinHeight>1</scan:MinHeight><scan:MaxHeight>{height}</scan:MaxHeight>'
                '<scan:SettingProfiles><scan:SettingProfile>'
                f'<scan:ColorModes>{colors}</scan:ColorModes><scan:DocumentFormats>{formats}</scan:DocumentFormats>'
                f'<scan:SupportedResolutions><scan:DiscreteResolutions>{res}</scan:DiscreteResolutions>'
                f'</scan:SupportedResolutions><scan:SupportedIntents>{intents}</scan:SupportedIntents>'
                f'</scan:SettingProfile></scan:SettingProfiles></scan:{tag}>')
    admin = f'<scan:AdminURI>http://{address}:8632/scan.html</scan:AdminURI>' if address else ''
    return (f'<scan:ScannerCapabilities {NS}>{VERSION}<pwg:MakeAndModel>Brother DCP-7040</pwg:MakeAndModel>'
            '<pwg:SerialNumber>TYFZA1-DCP7040</pwg:SerialNumber>'
            f'<scan:UUID>{SCANNER_UUID}</scan:UUID>{admin}<scan:Manufacturer>Brother</scan:Manufacturer>'
            f'<scan:Platen>{source("PlatenInputCaps", 3508)}</scan:Platen>'
            f'<scan:Adf>{source("AdfSimplexInputCaps", 4200)}</scan:Adf>'
            '</scan:ScannerCapabilities>').encode()


def parse_escl(body):
    xml = body.decode('utf-8-sig')
    if '<!' in xml or '\0' in xml:
        raise ValueError('扫描请求含不支持的 XML 声明')
    root = ET.fromstring(xml)
    if root.tag.split('}')[-1] != 'ScanSettings':
        raise ValueError('需要 ScanSettings')
    fields = {}
    for item in root.iter():
        name = item.tag.split('}')[-1]
        if len(item) == 0 and item.text:
            value = item.text.strip()
            if name in fields and fields[name] != value:
                raise ValueError('同一选项值冲突')
            fields[name] = value
    source = fields.get('InputSource', 'Platen')
    intent = fields.get('Intent')
    if intent is not None and intent not in INTENTS:
        raise ValueError('不支持的扫描用途')
    dpi = int(fields.get('XResolution', 150 if intent == 'Preview' else 300))
    fmt = fields.get('DocumentFormatExt', fields.get('DocumentFormat', 'image/jpeg'))
    if fields.get('Duplex', 'false').lower() not in ('false', '0') or int(fields.get('YResolution', dpi)) != dpi:
        raise ValueError('仅支持单面和等比例分辨率')
    if intent == 'Preview':
        dpi = min(dpi, 150)
    if fields.get('ContentRegionUnits', 'escl:ThreeHundredthsOfInches').split(':')[-1] != 'ThreeHundredthsOfInches':
        raise ValueError('区域单位应为 1/300 英寸')
    return validate(dict(source=source, color=fields.get('ColorMode', 'RGB24'), dpi=dpi,
                         format=next((k for k, v in TYPES.items() if v == fmt), ''),
                         pages=35 if source == 'Feeder' else 1,
                         x=int(fields.get('XOffset', 0)), y=int(fields.get('YOffset', 0)),
                         width=int(fields.get('Width', 0)), height=int(fields.get('Height', 0))))


def request_body(h):
    lengths = h.headers.get_all('Content-Length', [])
    if h.headers.get('Transfer-Encoding') or len(lengths) != 1 or not re.fullmatch(r'[0-9]{1,5}', lengths[0]):
        raise ValueError('请提供唯一有效的请求长度')
    size = int(lengths[0])
    if not 1 <= size <= 16384:
        raise ValueError('扫描参数长度超出范围')
    return h._read_exact(size, time.monotonic() + 8)


def send_file(h, path, download=False):
    with path.open('rb') as src:
        h.connection.settimeout(20)
        h.send_response(200)
        h.send_header('Content-Type', TYPES[path.suffix[1:]])
        h.send_header('Content-Length', str(os.fstat(src.fileno()).st_size))
        h.send_header('Cache-Control', 'no-store')
        h.send_header('X-Content-Type-Options', 'nosniff')
        if download:
            h.send_header('Content-Disposition', f'attachment; filename="{path.name}"')
        h.end_headers()
        shutil.copyfileobj(src, h.wfile, 65536)


def build_zip(job, target):
    job.check()
    ext = 'jpg' if job.opts['format'] == 'jpg' else 'png'
    names = [f'page-{i:03d}.{ext}' for i in range(1, job.count + 1)]
    if (job.folder / 'scan.txt').is_file():
        names.append('scan.txt')
    if not job.count or any(not (job.folder / n).is_file() for n in names):
        raise ScanError('无此页面', 404)
    tmp = job.folder / '.scan.zip.part'
    try:
        with zipfile.ZipFile(tmp, 'w', compression=zipfile.ZIP_STORED) as archive:
            for name in names:
                archive.write(job.folder / name, name)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def handle_escl(h, scanner, route):
    method = h.command
    host = h.headers.get('Host', '').lower()
    if h.headers.get('Origin') or not (host == scanner.address + ':8632' or
                                       re.fullmatch(r'[a-z0-9-]+\.local\.?:8632', host)):
        raise ScanError('请从扫描客户端访问', 403)
    if method == 'GET' and route == '/eSCL/ScannerCapabilities':
        if not scanner.online():
            raise ScanError('扫描仪离线', 503)
        return h.reply(200, capabilities(scanner.address), 'text/xml; charset=utf-8')
    if method == 'GET' and route == '/eSCL/ScannerStatus':
        job = scanner.active
        state = 'Stopped' if not scanner.online() else ('Processing' if job and not job.done.is_set() else 'Idle')
        jobs = ''
        if job and job.native:
            status = {'ready': 'Completed', 'canceled': 'Canceled', 'failed': 'Aborted'}.get(job.state, 'Processing')
            reason = {'ready': 'JobCompletedSuccessfully', 'canceled': 'JobCanceledByUser',
                      'failed': job.error_reason or 'JobAborted'}.get(job.state, 'JobScanning')
            if job.state in ('canceled', 'failed'):
                remaining = 0
            elif job.opts['format'] == 'pdf':
                remaining = max(0, 1 - job.sent)
            else:
                remaining = max(0, max(job.count, job.ready_pages) - job.sent)
            jobs = (f'<scan:Jobs><scan:JobInfo><pwg:JobUri>/eSCL/ScanJobs/{job.key}</pwg:JobUri>'
                    f'<pwg:JobUuid>{job.key}</pwg:JobUuid>'
                    f'<scan:ImagesCompleted>{job.sent}</scan:ImagesCompleted>'
                    f'<scan:ImagesToTransfer>{remaining}</scan:ImagesToTransfer>'
                    f'<pwg:JobState>{status}</pwg:JobState><pwg:JobStateReasons>'
                    f'<pwg:JobStateReason>{reason}</pwg:JobStateReason></pwg:JobStateReasons>'
                    '</scan:JobInfo></scan:Jobs>')
        body = f'<scan:ScannerStatus {NS}>{VERSION}<pwg:State>{state}</pwg:State>{jobs}</scan:ScannerStatus>'
        return h.reply(200, body.encode(), 'text/xml; charset=utf-8')
    if method == 'POST' and route == '/eSCL/ScanJobs':
        if h.headers.get_content_type() not in ('application/xml', 'text/xml'):
            raise ValueError('需要 XML 扫描参数')
        job = scanner.start(parse_escl(request_body(h)), native=True)
        h.send_response(201)
        h.send_header('Location', f'http://{scanner.address}:8632/eSCL/ScanJobs/{job.key}')
        h.send_header('Content-Length', '0')
        h.end_headers()
        return
    match = re.fullmatch(r'/eSCL/ScanJobs/([a-f0-9]{32})(/NextDocument)?', route)
    if not match:
        raise ScanError('无此扫描接口', 404)
    job = scanner.find(match[1])
    if not job.native:
        raise ScanError('无此任务', 404)
    if method == 'DELETE' and not match[2]:
        scanner.remove(job)
        return h.reply(200, b'', 'text/plain')
    if method != 'GET' or not match[2]:
        raise ScanError('请求方法无效', 405)
    fmt, retry = job.opts['format'], {'Retry-After': '1'}
    if fmt == 'pdf':
        if job.sent >= 1:
            raise ScanError('无更多页面', 404)
        with job.cond:
            job.cond.wait_for(lambda: job.available()[1] or job.done.is_set(), job.wait_timeout)
        if not job.available()[1]:
            if not job.done.is_set():
                raise ScanError('正在扫描', 503, retry)
            raise ScanError(job.message, 409) if job.state != 'ready' else ScanError('无更多页面', 404)
        with job.action:
            if job.sent >= 1:
                raise ScanError('无更多页面', 404)
            send_file(h, job.folder / 'scan.pdf')
            job.sent = 1
        return
    with job.cond:
        job.cond.wait_for(lambda: job.available()[0] > job.sent or job.done.is_set(), job.wait_timeout)
    if job.available()[0] <= job.sent:
        if not job.done.is_set():
            raise ScanError('正在扫描', 503, retry)
        raise ScanError('无更多页面', 404) if job.state == 'ready' else ScanError(job.message, 409)
    with job.action:
        if job.available()[0] <= job.sent:
            raise ScanError('无更多页面', 404)
        send_file(h, job.folder / f'page-{job.sent+1:03d}.{fmt}')
        job.sent += 1


def dispatch(scanner, h):
    route = urlsplit(h.path).path.rstrip('/')
    if route.startswith('/eSCL/'):
        return handle_escl(h, scanner, route)
    if route == '/api/scan':
        if h.command == 'GET':
            job = scanner.active
            return h.reply(200, dict(online=scanner.online(), enabled=scanner.enabled,
                                     busy=bool(job and not job.done.is_set()), save=os.access(scanner.saved, os.W_OK)))
        if h.headers.get_content_type() != 'application/json':
            raise ValueError('需要 JSON 扫描参数')
        return h.reply(202, scanner.start(json.loads(request_body(h))).status())
    match = re.fullmatch(r'/api/scan/([a-f0-9]{32})(?:/(delete|save|copy|scan\.pdf|scan\.txt|scan\.zip|page-\d{3}\.(?:png|jpg|preview\.jpg)))?', route)
    if not match:
        raise ScanError('无此扫描任务', 404)
    job = scanner.find(match[1])
    if job.native:
        raise ScanError('无此任务', 404)
    action = match[2]
    if h.command == 'GET' and not action:
        return h.reply(200, job.status())
    if h.command == 'POST' and action == 'delete':
        scanner.remove(job)
        return h.reply(200, {'message': '已删除' if job.done.is_set() else '正在取消'})
    if job.state != 'ready':
        raise ScanError('扫描尚未完成')
    if not job.action.acquire(blocking=False):
        raise ScanError('正在导出，请稍后重试')
    try:
        if h.command == 'GET' and action and '.' in action:
            path = job.folder / action
            if action == 'scan.zip' and not path.exists():
                build_zip(job, path)
            if not path.is_file():
                raise ScanError('无此页面', 404)
            return send_file(h, path, not action.endswith('.preview.jpg'))
        pdf = job.folder/'scan.pdf'
        if h.command == 'POST' and action == 'save':
            if not os.access(scanner.saved, os.W_OK):
                raise ScanError('扫描存盘目录不可用', 503)
            job.check()
            name = 'scan-' + job.key + '.pdf'
            dest = scanner.saved / name
            if not dest.exists():
                with tempfile.NamedTemporaryFile(dir=scanner.saved) as tmp:
                    with pdf.open('rb') as src:
                        shutil.copyfileobj(src, tmp, 65536)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    os.link(tmp.name, dest)
            return h.reply(200, {'message': '已保存到扫描盘 Scans/' + name})
        if h.command == 'POST' and action == 'copy':
            copies = 1
            if h.headers.get('Transfer-Encoding') or h.headers.get_all('Content-Length', []) not in ([], ['0']):
                data = json.loads(request_body(h))
                if not isinstance(data, dict) or data.keys() - {'copies'}:
                    raise ValueError('未知复印选项')
                copies = data.get('copies', 1)
                if type(copies) is not int or not 1 <= copies <= 99:
                    raise ValueError('复印份数应为 1 到 99')
            if not scanner.online():
                raise ScanError('兄弟一体机离线')
            if pdf.stat().st_size > 31 << 20:
                raise ScanError('复印文件超过队列上限，请减少页数或分辨率', 413)
            result = subprocess.run(['lp', '-h', '127.0.0.1:8631', '-d', 'brother', '-n', str(copies), str(pdf)],
                                    capture_output=True, text=True, timeout=20, check=True, env=ENV)
            return h.reply(202, {'message': '复印已交给打印队列。' + result.stdout.strip()})
        raise ScanError('请求方法无效', 405)
    finally:
        job.action.release()


if __name__ == '__main__':
    render(Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3] == 'jpg')
