"""DCP-7040 的本地扫描任务。网页和 eSCL 共用设备、流式逐页交付、超时及配额。"""
from contextlib import contextmanager
import json
import os
import re
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zlib
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

SOURCES = {'Platen': 'FlatBed', 'Feeder': 'Automatic Document Feeder'}
COLORS = {'RGB24': '24bit Color', 'Grayscale8': 'True Gray', 'BlackAndWhite1': 'Black & White'}
DPI = (100, 150, 200, 300, 400, 600)
# 驱动 brother_devinfo.c 对 True Gray >400 dpi 会降到 300 dpi 采集，因此按颜色模式如实宣告硬件档位（P1-09）。
COLOR_DPI = {
    'RGB24': (100, 150, 200, 300, 400, 600),
    'Grayscale8': (100, 150, 200, 300, 400),
    'BlackAndWhite1': (100, 150, 200, 300, 400, 600),
}
# 驱动 brother.c:106-125 仅在灰度启用亮度/对比度、黑白启用亮度、彩色均不启用（P2-02）。
COLOR_OPTIONS = {
    'RGB24': (),
    'Grayscale8': ('brightness', 'contrast'),
    'BlackAndWhite1': ('brightness',),
}
MIN_DIM = 100  # 100/300 in = 8.467 mm，安全高于驱动 8.0 mm 最小区域限制（P2-01）
PAPERS = {'A4': (2480, 3508), 'A5': (1748, 2480), 'Letter': (2550, 3300), 'Legal': (2550, 4200)}
TYPES = {'pdf': 'application/pdf', 'jpg': 'image/jpeg', 'png': 'image/png', 'txt': 'text/plain', 'zip': 'application/zip'}
OUTPUTS = ('pdf', 'jpg', 'png')
INTENTS = ('Document', 'TextAndGraphic', 'Photo', 'Preview')
SCANNER_UUID = '9a7c4e20-7040-4d3b-8f1a-04f901e90001'
SCANNER_SERIAL = 'TYFZA1-DCP7040'
ESCL_NS = 'http://schemas.hp.com/imaging/escl/2011/05/03'
PWG_NS = 'http://www.pwg.org/schemas/2010/12/sm'
ERRORS = {
    2: '扫描已取消',
    3: '设备忙，请等待当前操作完成',
    4: '设备未接受扫描参数',
    6: '进稿器卡纸，请取出卡纸后重试',
    7: '进稿器没有原稿，请装纸',
    8: '扫描盖未关好',
    9: 'USB 通信失败，请检查连接',
    10: '扫描内存不足，请降低分辨率',
    11: '无法访问扫描接口，请检查设备权限',
}
RESERVE = 256 << 20
COPY_BATCH_LIMIT = 28 << 20
TTL = 900
ROOT = Path(__file__).resolve().parent
ENV = dict(PATH='/usr/bin:/bin:/usr/sbin', LANG='C', HOME='/jobs', TMPDIR='/tmp',
           SANE_CONFIG_DIR='/opt/ty-sane', OMP_THREAD_LIMIT='1', MALLOC_ARENA_MAX='2')


class ScanError(Exception):
    def __init__(self, message, code=409, headers=None):
        super().__init__(message)
        self.code = code
        self.headers = headers


def estimate_space(opts):
    """按分辨率、颜色、最大页数与输出组合保守估算任务所需暂存字节数（P1-05）。"""
    color_factor = {'RGB24': 3.0, 'Grayscale8': 1.0, 'BlackAndWhite1': 0.25}[opts['color']]
    area_factor = (opts['width'] * opts['height']) / (2480 * 3508)
    dpi_factor = (opts['dpi'] / 300.0) ** 2
    per_page = int(max(4 << 20, (3.5 * (1 << 20)) * color_factor * max(0.25, area_factor) * dpi_factor))
    extra = 1.35 if opts['format'] == 'jpg' else 1.0
    if opts['ocr']:
        extra += 0.35
    # 合并 PDF 会短暂并存单页与合并稿，按 1.6 倍留足余量
    return int(per_page * opts['pages'] * extra * 1.6)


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
    if opts['dpi'] not in COLOR_DPI[opts['color']]:
        raise ValueError('灰度模式硬件最高支持 400 dpi，如需 600 dpi 请切换彩色或黑白')
    if type(opts['ocr']) is not bool or opts['format'] == 'txt':
        raise ValueError('不支持的输出类型')
    if any(abs(opts[k]) > 50 for k in ('brightness', 'contrast')):
        raise ValueError('亮度或对比度超出范围')
    active_opts = COLOR_OPTIONS[opts['color']]
    if opts['brightness'] and 'brightness' not in active_opts:
        raise ValueError('当前颜色模式不支持调整亮度')
    if opts['contrast'] and 'contrast' not in active_opts:
        raise ValueError('当前颜色模式不支持调整对比度')
    explicit_box = ('width' in data or 'height' in data)
    if not explicit_box and not opts['width'] and not opts['height']:
        opts['width'], opts['height'] = PAPERS[opts['paper']]
    elif not opts['width'] and not opts['height'] and not ('width' in data and data['width'] == 0) and not ('height' in data and data['height'] == 0):
        opts['width'], opts['height'] = PAPERS[opts['paper']]
    for axis, length, bound in [('x', 'width', 2550), ('y', 'height', 4200 if feeder else 3508)]:
        if opts[axis] < 0 or opts[length] < MIN_DIM or opts[axis] + opts[length] > bound:
            raise ValueError('扫描区域超出所选稿台范围或小于 8.5 mm 最小限制')
    return opts


def command(device, opts):
    if not re.fullmatch(r'brother:bus\d+;dev\d+', device):
        raise ValueError('未识别的设备地址')
    args = ['scanimage', '-d', device, '--source', SOURCES[opts['source']], '--mode', COLORS[opts['color']],
            '--resolution', str(opts['dpi']), '--format=png', '--batch=page-%03d.png',
            '--batch-count=' + str(opts['pages'])]
    for k, opt in [('x', '-l'), ('y', '-t'), ('width', '-x'), ('height', '-y')]:
        args.extend([opt, f"{opts[k] * 25.4 / 300:.3f}"])
    for k in COLOR_OPTIONS[opts['color']]:
        if opts[k]:
            args.extend(['--' + k, str(opts[k])])
    return args


def _atomic_write_bytes(target, writer):
    tmp = target.with_name('.' + target.name + '.part')
    try:
        writer(tmp)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _write_lossless_png_pdf(target, width, height, color_type, dpi, idat_bytes):
    """直接将 8 位非交错 PNG 的 IDAT 压缩流封装为标准 PDF 1.4，零像素解压，内存占用极低（P0-02）。"""
    cs = '/DeviceRGB' if color_type == 2 else '/DeviceGray'
    colors = 3 if color_type == 2 else 1
    w_pt = width * 72.0 / dpi
    h_pt = height * 72.0 / dpi
    content = f'q {w_pt:.2f} 0 0 {h_pt:.2f} 0 0 cm /Im0 Do Q\n'.encode('ascii')
    objs = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {w_pt:.2f} {h_pt:.2f}] '
        f'/Resources << /XObject << /Im0 4 0 R >> >> /Contents 5 0 R >>'.encode('ascii'),
        (f'<< /Type /XObject /Subtype /Image /Width {width} /Height {height} '
         f'/ColorSpace {cs} /BitsPerComponent 8 /Filter /FlateDecode '
         f'/DecodeParms << /Predictor 15 /Colors {colors} /BitsPerComponent 8 /Columns {width} >> '
         f'/Length {len(idat_bytes)} >>\nstream\n').encode('ascii') + idat_bytes + b'\nendstream',
        f'<< /Length {len(content)} >>\nstream\n'.encode('ascii') + content + b'endstream',
    ]

    def write(tmp):
        with tmp.open('wb') as out:
            out.write(b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n')
            offsets = [0]
            for idx, body in enumerate(objs, 1):
                offsets.append(out.tell())
                out.write(f'{idx} 0 obj\n'.encode('ascii'))
                out.write(body)
                out.write(b'\nendobj\n')
            xref = out.tell()
            out.write(f'xref\n0 {len(objs) + 1}\n0000000000 65535 f \n'.encode('ascii'))
            for off in offsets[1:]:
                out.write(f'{off:010d} 00000 n \n'.encode('ascii'))
            out.write(f'trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'.encode('ascii'))

    _atomic_write_bytes(target, write)


def _unfilter_row(ftype, raw, prev, bpp):
    row = bytearray(raw)
    n = len(row)
    if ftype == 0:
        return row
    if ftype == 1:
        for i in range(bpp, n):
            row[i] = (row[i] + row[i - bpp]) & 0xFF
        return row
    if ftype == 2:
        for i in range(n):
            row[i] = (row[i] + prev[i]) & 0xFF
        return row
    if ftype == 3:
        for i in range(bpp):
            row[i] = (row[i] + (prev[i] >> 1)) & 0xFF
        for i in range(bpp, n):
            row[i] = (row[i] + ((row[i - bpp] + prev[i]) >> 1)) & 0xFF
        return row
    if ftype == 4:
        for i in range(n):
            a = row[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            p = a + b - c
            pa = abs(p - a)
            pb = abs(p - b)
            pc = abs(p - c)
            pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
            row[i] = (row[i] + pr) & 0xFF
        return row
    raise ValueError(f'不支持的 PNG 行滤波类型 {ftype}')


def _stream_render_large_png(path, dpi, jpeg, ocr):
    """在 224 MiB 进程地址上限内流式处理 400/600 dpi 大幅面彩色 PNG，避免整图 RGBX 驻留内存（P0-02）。"""
    from PIL import Image

    idat_parts = []
    width = height = bit_depth = color_type = interlace = None
    with path.open('rb') as fp:
        if fp.read(8) != b'\x89PNG\r\n\x1a\n':
            raise ValueError('扫描页不是有效 PNG')
        while True:
            hdr = fp.read(8)
            if len(hdr) < 8:
                break
            length, ctype = struct.unpack('>I4s', hdr)
            data = fp.read(length)
            crc = fp.read(4)
            if len(data) != length or len(crc) != 4:
                raise ValueError('PNG 数据块不完整')
            if ctype == b'IHDR':
                if length != 13:
                    raise ValueError('PNG IHDR 无效')
                width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack('>IIBBBBB', data)
                if comp != 0 or filt != 0 or interlace != 0:
                    return False
                if bit_depth != 8 or color_type not in (0, 2):
                    return False
                if width < 1 or height < 1 or width * height > 45_000_000:
                    raise ValueError('扫描页无效或过大')
            elif ctype == b'IDAT':
                idat_parts.append(data)
            elif ctype == b'IEND':
                break
    if width is None or not idat_parts:
        raise ValueError('扫描页缺少图像数据')

    idat = b''.join(idat_parts)
    del idat_parts
    # 1. 无损直封 PDF（零解压）
    pdf_path = path.with_suffix('.pdf')
    _write_lossless_png_pdf(pdf_path, width, height, color_type, dpi, idat)

    # 2. 若需要 JPEG（高分辨率彩色），调用原生流式 pdftoppm，避免 Pillow 163 MiB RGBX 缓冲
    has_pdftoppm = bool(shutil.which('pdftoppm', path=ENV['PATH']))
    if jpeg and has_pdftoppm:
        tmp_base = path.with_name('.' + path.stem + '.jpgpart')
        tmp_jpg = path.with_name(tmp_base.name + '.jpg')
        try:
            subprocess.run(
                ['pdftoppm', '-jpeg', '-jpegopt', 'quality=92', '-r', str(dpi), '-singlefile',
                 str(pdf_path), str(tmp_base)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=90, env=ENV,
            )
            os.replace(tmp_jpg, path.with_suffix('.jpg'))
        finally:
            tmp_jpg.unlink(missing_ok=True)

    # 3. 优先使用原生 C++ pdftoppm 生成预览图与 <=300 dpi 灰度 OCR 图（ARM64 速度极快且内存可控）
    if has_pdftoppm:
        prev_base = path.with_name('.' + path.stem + '.prevpart')
        prev_jpg = path.with_name(prev_base.name + '.jpg')
        try:
            subprocess.run(
                ['pdftoppm', '-jpeg', '-jpegopt', 'quality=84', '-scale-to', '800', '-singlefile',
                 str(pdf_path), str(prev_base)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=60, env=ENV,
            )
            os.replace(prev_jpg, path.with_suffix('.preview.jpg'))
        finally:
            prev_jpg.unlink(missing_ok=True)
        if ocr:
            ocr_dpi = min(dpi, 300)
            ocr_base = path.with_name('.' + path.stem + '.ocrpart')
            ocr_png = path.with_name(ocr_base.name + '.png')
            try:
                subprocess.run(
                    ['pdftoppm', '-gray', '-png', '-r', str(ocr_dpi), '-singlefile',
                     str(pdf_path), str(ocr_base)],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=90, env=ENV,
                )
                os.replace(ocr_png, path.with_suffix('.ocr.png'))
            finally:
                ocr_png.unlink(missing_ok=True)
        return True

    if jpeg:
        return False

    # 4. 无 pdftoppm 时回退到纯 Python 逐行流式解压（保证离线单元测试可覆盖）
    bpp = 3 if color_type == 2 else 1
    stride = width * bpp
    prev_scale = min(1.0, 800.0 / width, 1000.0 / height)
    pw = max(1, round(width * prev_scale))
    ph = max(1, round(height * prev_scale))
    prev_xs = [min(width - 1, (x * width) // pw) for x in range(pw)]
    prev_buf = bytearray(pw * ph * bpp)

    # OCR 目标尺寸（<= 300 dpi 灰度）
    ocr_dpi = min(dpi, 300)
    ow = max(1, round(width * ocr_dpi / dpi)) if ocr else 0
    oh = max(1, round(height * ocr_dpi / dpi)) if ocr else 0
    ocr_xs = [min(width - 1, (x * width) // ow) for x in range(ow)] if ocr else []
    ocr_ys = {}
    if ocr:
        for oy in range(oh):
            sy = min(height - 1, (oy * height) // oh)
            ocr_ys.setdefault(sy, []).append(oy)
    ocr_buf = bytearray(ow * oh) if ocr else None

    prev_y_map = {}
    for py in range(ph):
        sy = min(height - 1, (py * height) // ph)
        prev_y_map.setdefault(sy, []).append(py)

    decomp = zlib.decompressobj()
    buf = bytearray()
    prev_row = bytearray(stride)
    row_len = stride + 1
    pos = 0
    chunk_size = 65536
    row_idx = 0
    mv = memoryview(idat)
    while row_idx < height:
        while len(buf) < row_len:
            if pos >= len(mv):
                tail = decomp.flush()
                if tail:
                    buf.extend(tail)
                break
            part = decomp.decompress(mv[pos:pos + chunk_size])
            pos += chunk_size
            if part:
                buf.extend(part)
        if len(buf) < row_len:
            raise ValueError('PNG 图像行数据不完整')
        ftype = buf[0]
        raw = buf[1:row_len]
        del buf[:row_len]
        cur = _unfilter_row(ftype, raw, prev_row, bpp)
        prev_row = cur

        p_targets = prev_y_map.get(row_idx)
        if p_targets:
            if bpp == 3:
                sampled = bytearray(pw * 3)
                for idx, sx in enumerate(prev_xs):
                    off = sx * 3
                    doff = idx * 3
                    sampled[doff:doff + 3] = cur[off:off + 3]
            else:
                sampled = bytes(cur[sx] for sx in prev_xs)
            for py in p_targets:
                dst = py * pw * bpp
                prev_buf[dst:dst + pw * bpp] = sampled

        if ocr:
            o_targets = ocr_ys.get(row_idx)
            if o_targets:
                if bpp == 3:
                    gs = bytes((77 * cur[sx * 3] + 150 * cur[sx * 3 + 1] + 29 * cur[sx * 3 + 2]) >> 8 for sx in ocr_xs)
                else:
                    gs = bytes(cur[sx] for sx in ocr_xs)
                for oy in o_targets:
                    dst = oy * ow
                    ocr_buf[dst:dst + ow] = gs
        row_idx += 1

    del idat, buf, prev_row
    mode = 'RGB' if bpp == 3 else 'L'
    prev_im = Image.frombytes(mode, (pw, ph), bytes(prev_buf))
    _atomic_write_bytes(path.with_suffix('.preview.jpg'), lambda t: prev_im.save(t, 'JPEG', quality=84))
    prev_im.close()
    del prev_buf

    if ocr:
        ocr_im = Image.frombytes('L', (ow, oh), bytes(ocr_buf))
        _atomic_write_bytes(path.with_suffix('.ocr.png'), lambda t: ocr_im.save(t, 'PNG', dpi=(ocr_dpi, ocr_dpi)))
        ocr_im.close()
        del ocr_buf
    return True


def render(path, dpi, jpeg, ocr=False):
    # 每次仅解码一页，子进程退出后立即释放图像内存。
    from PIL import Image
    with Image.open(path) as probe:
        if probe.format != 'PNG' or probe.width * probe.height > 45_000_000:
            raise ValueError('扫描页无效或过大')
        large = (probe.width * probe.height > 16_000_000) and probe.mode in ('RGB', 'L')
    if large and _stream_render_large_png(path, dpi, jpeg, ocr):
        return
    with Image.open(path) as im:
        if im.format != 'PNG' or im.width * im.height > 45_000_000:
            raise ValueError('扫描页无效或过大')
        im.load()
        if im.mode not in ('1', 'L', 'RGB'):
            raise ValueError('扫描颜色格式无效')

        def atomic(img, target, fmt, **kwargs):
            _atomic_write_bytes(target, lambda tmp: img.save(tmp, fmt, **kwargs))

        atomic(im, path.with_suffix('.pdf'), 'PDF', resolution=dpi, **({} if im.mode == '1' else {'quality': 90}))
        if jpeg:
            atomic(im, path.with_suffix('.jpg'), 'JPEG', dpi=(dpi, dpi), quality=92)
        if ocr:
            # OCR 统一使用 <=300 dpi 灰度输入，保证 Tesseract 始终远低于 224 MiB 内存上限（P0-02）。
            ocr_dpi = min(dpi, 300)
            ocr_im = im if im.mode in ('1', 'L') else im.convert('L')
            if dpi > 300:
                tw = max(1, round(im.width * ocr_dpi / dpi))
                th = max(1, round(im.height * ocr_dpi / dpi))
                ocr_im = ocr_im.resize((tw, th), Image.Resampling.BILINEAR)
            atomic(ocr_im, path.with_suffix('.ocr.png'), 'PNG', dpi=(ocr_dpi, ocr_dpi))
            if ocr_im is not im:
                ocr_im.close()
        im.thumbnail((800, 1000))
        atomic(im, path.with_suffix('.preview.jpg'), 'JPEG', quality=84)


def _kill_proc_group(proc, gentle=signal.SIGINT, wait_s=2.0):
    """终止整个子进程组，防止 scanimage / tesseract / pdfunite 孤儿残留（P1-06）。"""
    if proc.poll() is not None:
        return
    for sig, timeout in ((gentle, wait_s), (signal.SIGTERM, 1.5), (signal.SIGKILL, 1.5)):
        if proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        except OSError:
            try:
                proc.send_signal(sig)
            except OSError:
                return
        try:
            proc.wait(timeout=timeout)
            return
        except subprocess.TimeoutExpired:
            continue


class Job:
    def __init__(self, base, opts, native, owner_scanner=None):
        self.key = uuid.uuid4().hex
        self.folder = Path(tempfile.mkdtemp(prefix='scan-', dir=base))
        self.opts = opts
        self.native = native
        self.owner_scanner = owner_scanner
        self.state = 'scanning'
        self.message = '正在读取原稿'
        self.count = self.sent = 0
        self.captured_pages = 0
        self.cond = threading.Condition()
        self.ready_pages = 0
        self.pdf_ready = False
        self.error_reason = None
        self.wait_timeout = 2.0
        self.cancel = threading.Event()
        self.done = threading.Event()
        self.updated = time.monotonic()
        self.action = threading.Lock()
        self.copy_lock = threading.Lock()
        self._rw_lock = threading.Lock()
        self._readers = 0
        self._deleting = False
        self._procs_lock = threading.Lock()
        self._procs = set()
        self.worker = None

    @contextmanager
    def read_guard(self):
        """允许并发只读预览、下载与存盘，仅在删除任务时互斥（P2-10）。"""
        with self._rw_lock:
            if self._deleting:
                raise ScanError('任务正在删除', 409)
            self._readers += 1
        try:
            yield
        finally:
            with self._rw_lock:
                self._readers -= 1

    def busy_for_delete(self):
        with self._rw_lock:
            return self._readers > 0 or self.action.locked() or self.copy_lock.locked()

    def mark_deleting(self):
        with self._rw_lock:
            if self._readers > 0 or self.action.locked() or self.copy_lock.locked():
                return False
            self._deleting = True
            return True

    def status(self):
        return dict(id=self.key, state=self.state, message=self.message,
                    pages=max(self.count, self.ready_pages),
                    captured=self.captured_pages, ready_pages=self.ready_pages,
                    ocr=self.opts['ocr'], format=self.opts['format'])

    def available(self):
        # 失败、取消或已发起取消后严禁继续交付任何页面或 PDF（P1-10）。
        if self.state in ('failed', 'canceled') or self.cancel.is_set():
            return 0, False
        if self.done.is_set() and self.state == 'ready':
            return max(self.ready_pages, self.count), self.pdf_ready or (self.folder / 'scan.pdf').is_file()
        return self.ready_pages, self.pdf_ready

    def check(self, extra=0):
        if self.cancel.is_set():
            raise ScanError('已取消扫描')
        if shutil.disk_usage(self.folder).free < RESERVE + extra:
            raise ScanError('外置盘可用空间不足，请清理后重试', 507)

    def _register_proc(self, proc):
        with self._procs_lock:
            self._procs.add(proc)

    def _unregister_proc(self, proc):
        with self._procs_lock:
            self._procs.discard(proc)

    def kill_active_procs(self):
        with self._procs_lock:
            procs = list(self._procs)
        for proc in procs:
            _kill_proc_group(proc, gentle=signal.SIGTERM, wait_s=1.0)

    def _map_capture_error(self, code, detail):
        low = detail.lower()
        if code == 4 and 'requested flatbed' in low and 'adf' in low:
            return '进稿器(ADF)内放有原稿，选择平板扫描前请先取出进稿器纸张，或改选“进稿器(ADF)”'
        if code == 7 and not (self.folder / 'page-001.png').is_file():
            self.error_reason = 'AdfEmpty'
            if self.owner_scanner:
                self.owner_scanner.set_adf_state('ScannerAdfEmpty')
        elif code == 6:
            self.error_reason = 'AdfJam'
            if self.owner_scanner:
                self.owner_scanner.set_adf_state('ScannerAdfJam')
        elif code == 8 and self.owner_scanner:
            self.owner_scanner.set_adf_state('ScannerAdfDoorOpen')
        if code in (9, 11) and self.owner_scanner:
            # USB 通信或权限失败后使设备探测缓存失效，由 maintain 限频重探（P2-13）。
            self.owner_scanner.invalidate_device()
        return ERRORS.get(code, '扫描失败，请检查原稿和驱动')

    def run(self, args, timeout, capture=False):
        self.check()
        with tempfile.TemporaryFile(dir=self.folder) as err:
            proc = subprocess.Popen(args, cwd=self.folder, env=ENV, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=err, start_new_session=True)
            self._register_proc(proc)
            end = time.monotonic() + timeout
            try:
                while proc.poll() is None:
                    self.check()
                    if time.monotonic() > end:
                        raise ScanError('操作超时，请检查设备和原稿', 504)
                    if capture:
                        self.captured_pages = len(list(self.folder.glob('page-???.png')))
                        self.count = self.captured_pages
                    try:
                        proc.wait(timeout=0.3)
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                _kill_proc_group(proc, gentle=signal.SIGINT, wait_s=2.5)
                self._unregister_proc(proc)
            self.check()
            if proc.returncode:
                err.seek(0)
                detail = err.read(512).decode('utf-8', 'replace').strip()
                if capture and proc.returncode == 7 and self.opts['source'] == 'Feeder' and (self.folder / 'page-001.png').is_file():
                    return
                print('扫描子进程失败', args[0], proc.returncode, detail, file=sys.stderr)
                msg = self._map_capture_error(proc.returncode, detail) if capture else '扫描结果处理失败'
                raise ScanError(msg, 503)

    def _process_page(self, index, page):
        if page.name != f'page-{index:03d}.png' or not page.is_file() or not page.stat().st_size:
            raise ScanError('扫描页不连续或为空')
        self.message = f'正在处理第 {index} 页'
        self.run([sys.executable, '-IB', str(ROOT / 'scanner.py'), page.name,
                  str(self.opts['dpi']), self.opts['format'], '1' if self.opts['ocr'] else '0'], 180)
        if self.opts['ocr']:
            ocr_img = page.with_suffix('.ocr.png')
            ocr_dpi = min(self.opts['dpi'], 300)
            try:
                self.message = f'正在识别第 {index} 页文字'
                self.run(['tesseract', ocr_img.name, page.stem, '-l', 'chi_sim+eng',
                          '--dpi', str(ocr_dpi), 'pdf', 'txt'], 300)
            finally:
                ocr_img.unlink(missing_ok=True)
        with self.cond:
            self.ready_pages = index
            self.count = max(self.count, index)
            self.cond.notify_all()

    def _cleanup_failed_files(self):
        """失败或取消后立即回收临时页面文件，避免耗尽外置盘空间（P1-05）。"""
        for pat in ('page-*.png', 'page-*.pdf', 'page-*.jpg', 'page-*.txt', 'page-*.part',
                    'scan.pdf', 'scan.txt', '.scan.*.part'):
            for item in self.folder.glob(pat):
                item.unlink(missing_ok=True)

    def acquire(self, device):
        capture_done = threading.Event()
        capture_err = []

        def run_capture():
            proc = None
            try:
                self.check()
                args = command(device, self.opts)
                timeout = 180 + self.opts['pages'] * 90
                with tempfile.TemporaryFile(dir=self.folder) as err:
                    proc = subprocess.Popen(args, cwd=self.folder, env=ENV, stdin=subprocess.DEVNULL,
                                            stdout=subprocess.DEVNULL, stderr=err, start_new_session=True)
                    self._register_proc(proc)
                    end = time.monotonic() + timeout
                    last_seen = 0
                    try:
                        while proc.poll() is None:
                            self.check()
                            if time.monotonic() > end:
                                raise ScanError('操作超时，请检查设备和原稿', 504)
                            seen = len(list(self.folder.glob('page-???.png')))
                            if seen != last_seen:
                                last_seen = seen
                                with self.cond:
                                    self.captured_pages = seen
                                    self.count = max(self.count, seen)
                                    self.cond.notify_all()
                            try:
                                proc.wait(timeout=0.25)
                            except subprocess.TimeoutExpired:
                                continue
                    finally:
                        _kill_proc_group(proc, gentle=signal.SIGINT, wait_s=2.5)
                        self._unregister_proc(proc)
                    self.check()
                    seen = len(list(self.folder.glob('page-???.png')))
                    with self.cond:
                        self.captured_pages = seen
                        self.count = max(self.count, seen)
                        self.cond.notify_all()
                    if proc.returncode:
                        err.seek(0)
                        detail = err.read(512).decode('utf-8', 'replace').strip()
                        if proc.returncode == 7 and self.opts['source'] == 'Feeder' and (self.folder / 'page-001.png').is_file():
                            return
                        print('扫描子进程失败', args[0], proc.returncode, detail, file=sys.stderr)
                        raise ScanError(self._map_capture_error(proc.returncode, detail), 503)
            except BaseException as exc:
                capture_err.append(exc)
            finally:
                capture_done.set()
                with self.cond:
                    self.cond.notify_all()

        cap_thread = threading.Thread(target=run_capture, daemon=True)
        try:
            # 边采集边逐页处理交付，避免 35 页 ADF 在首张送达前超时（P1-03）。
            cap_thread.start()
            next_idx = 1
            pdfs = []
            while True:
                if self.cancel.is_set():
                    raise ScanError('已取消扫描')
                if capture_err:
                    raise capture_err[0]
                page = self.folder / f'page-{next_idx:03d}.png'
                part = self.folder / f'page-{next_idx:03d}.png.part'
                if page.is_file() and not part.exists() and page.stat().st_size > 0:
                    if next_idx > self.opts['pages']:
                        raise ScanError('设备返回页数超出上限')
                    if self.state == 'scanning' and capture_done.is_set():
                        self.state = 'processing'
                    self._process_page(next_idx, page)
                    pdfs.append(page.with_suffix('.pdf').name)
                    next_idx += 1
                    continue
                if capture_done.is_set():
                    break
                with self.cond:
                    self.cond.wait(timeout=0.25)

            cap_thread.join(5)
            if capture_err:
                raise capture_err[0]
            pages = sorted(self.folder.glob('page-???.png'))
            if not 1 <= len(pages) <= self.opts['pages']:
                raise ScanError('设备未返回有效页面')
            if len(pages) != len(pdfs):
                # 兜底处理 scanimage 退出瞬间刚落盘的末尾页
                for idx in range(len(pdfs) + 1, len(pages) + 1):
                    self._process_page(idx, self.folder / f'page-{idx:03d}.png')
                    pdfs.append(f'page-{idx:03d}.pdf')
            self.count = self.captured_pages = len(pages)
            self.state = 'processing'
            merged = self.folder / '.scan.pdf.part'
            total_pdf_size = sum((self.folder / name).stat().st_size for name in pdfs)
            self.check(extra=total_pdf_size)
            try:
                if self.count == 1:
                    os.link(self.folder / pdfs[0], merged)
                else:
                    self.run(['pdfunite', *pdfs, merged.name], 180)
                os.replace(merged, self.folder / 'scan.pdf')
            finally:
                merged.unlink(missing_ok=True)
            if self.opts['ocr']:
                txt_part = self.folder / '.scan.txt.part'
                try:
                    with txt_part.open('wb') as out:
                        for page in pages:
                            out.write(page.with_suffix('.txt').read_bytes() + b'\n')
                    os.replace(txt_part, self.folder / 'scan.txt')
                finally:
                    txt_part.unlink(missing_ok=True)
            self.check()
            with self.cond:
                self.pdf_ready = True
                self.message = f'扫描完成，共 {self.count} 页'
                self.state = 'ready'
                self.cond.notify_all()
        except (OSError, ScanError, ValueError, subprocess.SubprocessError) as exc:
            self.kill_active_procs()
            cap_thread.join(3)
            with self.cond:
                self.state = 'canceled' if self.cancel.is_set() else 'failed'
                if self.cancel.is_set():
                    self.error_reason = 'JobCanceledByUser'
                elif not self.error_reason:
                    self.error_reason = 'JobAborted'
                self.message = str(exc) if isinstance(exc, ScanError) else '处理失败，请检查磁盘或扫描设备'
                self.ready_pages = 0
                self.pdf_ready = False
                self.cond.notify_all()
            self._cleanup_failed_files()
            print('扫描任务结束', self.state, exc, file=sys.stderr)
        finally:
            self.updated = time.monotonic()
            self.done.set()
            with self.cond:
                self.cond.notify_all()


class Scanner:
    def __init__(self, base, address, enabled, marker=Path('/dev/scanner-ready'),
                 saved=Path('/scans'), scanner_uuid=None, serial=None):
        self.base, self.address, self.enabled = base, address, enabled
        self.marker, self.saved = marker, saved
        self.uuid = scanner_uuid or os.environ.get('TY_SCANNER_UUID') or SCANNER_UUID
        self.serial = serial or os.environ.get('TY_SCANNER_SERIAL') or SCANNER_SERIAL
        self.lock = threading.Lock()
        self.history = {}
        self.active = None
        self.device = self.node = None
        self.adf_state = 'ScannerAdfLoaded'
        self.next_probe = 0
        self.stopping = False

    def set_adf_state(self, state):
        with self.lock:
            self.adf_state = state

    def invalidate_device(self):
        with self.lock:
            self.device = None
            self.next_probe = time.monotonic() + 5

    def present(self):
        if not self.enabled:
            return None
        try:
            if abs(time.time() - self.marker.stat().st_mtime) > 15:
                return None
            name = self.marker.read_text().strip()
            if re.fullmatch(r'\d{3}/\d{3}', name) and stat.S_ISCHR((Path('/dev/bus/usb') / name).stat().st_mode):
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
            # 执行真实设备打开与选项探测，防止仅枚举成功但 USB 无法打开时误报在线（P2-13）。
            subprocess.run(['scanimage', '-d', found[0], '-A'], env=ENV, timeout=8, check=True,
                           capture_output=True, text=True)
            with self.lock:
                if node == self.present() and not self.stopping:
                    self.device, self.node = found[0], node
                    self.adf_state = 'ScannerAdfLoaded'
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            print('扫描接口探测失败', exc, file=sys.stderr)

    def maintain(self):
        now = time.monotonic()
        node = self.present()
        with self.lock:
            if self.node != node:
                self.device = self.node = None
                self.adf_state = 'ScannerAdfLoaded'
                if self.active and self.active.state == 'scanning':
                    self.active.cancel.set()
            if node and not self.device and now >= self.next_probe and not self.stopping:
                self.next_probe = now + 20
                threading.Thread(target=self.probe, args=(node,), daemon=True).start()
            expired = []
            for key, job in list(self.history.items()):
                if job.done.is_set() and now - job.updated > TTL and job.mark_deleting():
                    self.history.pop(key, None)
                    if self.active is job:
                        self.active = None
                    expired.append(job)
        for job in expired:
            try:
                shutil.rmtree(job.folder)
            except OSError as exc:
                print('清理过期扫描失败', exc, file=sys.stderr)

    def start(self, settings, native=False):
        opts = validate(settings)
        need = max(RESERVE * 2, RESERVE + estimate_space(opts))
        with self.lock:
            if self.stopping or not self.online():
                raise ScanError('未检测到已绑定的 DCP-7040 扫描接口', 503)
            if self.active and not self.active.done.is_set():
                raise ScanError('扫描仪正在处理另一项任务，请稍后重试', 503)
            free = shutil.disk_usage(self.base).free
            if len(self.history) >= 16 or free < need:
                raise ScanError(f'暂存空间不足（需约 {need >> 20} MiB，当前剩余 {free >> 20} MiB），请清理或降低页数/分辨率', 507)
            self.adf_state = 'ScannerAdfLoaded'
            job = Job(self.base, opts, native)
            job.owner_scanner = self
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
            if not job.mark_deleting():
                raise ScanError('任务正在导出，请稍后删除')
            if not self.history.pop(job.key, None):
                raise ScanError('任务已删除', 404)
            if self.active is job:
                self.active = None
        shutil.rmtree(job.folder, ignore_errors=True)

    def close(self, timeout=4.0):
        with self.lock:
            self.stopping = True
            active = self.active
            if active:
                active.cancel.set()
        if active:
            active.kill_active_procs()
            if active.worker:
                active.worker.join(timeout)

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


NS = f'xmlns:scan="{ESCL_NS}" xmlns:pwg="{PWG_NS}"'
VERSION = '<pwg:Version>2.0</pwg:Version>'


def capabilities(address=None, scanner_uuid=None, serial=None):
    formats = ''.join(f'<pwg:DocumentFormat>{TYPES[k]}</pwg:DocumentFormat>' for k in ('jpg', 'png', 'pdf'))

    def res_xml(dpis):
        return ''.join(
            f'<scan:DiscreteResolution><scan:XResolution>{n}</scan:XResolution>'
            f'<scan:YResolution>{n}</scan:YResolution></scan:DiscreteResolution>'
            for n in dpis
        )

    # 分颜色档位宣告真实硬件分辨率：彩色/黑白至 600 dpi，灰度至 400 dpi（P1-09）。
    profile_hi = (
        '<scan:SettingProfile>'
        '<scan:ColorModes><scan:ColorMode>RGB24</scan:ColorMode>'
        '<scan:ColorMode>BlackAndWhite1</scan:ColorMode></scan:ColorModes>'
        f'<scan:DocumentFormats>{formats}</scan:DocumentFormats>'
        f'<scan:SupportedResolutions><scan:DiscreteResolutions>{res_xml(COLOR_DPI["RGB24"])}</scan:DiscreteResolutions></scan:SupportedResolutions>'
        '</scan:SettingProfile>'
    )
    profile_gray = (
        '<scan:SettingProfile>'
        '<scan:ColorModes><scan:ColorMode>Grayscale8</scan:ColorMode></scan:ColorModes>'
        f'<scan:DocumentFormats>{formats}</scan:DocumentFormats>'
        f'<scan:SupportedResolutions><scan:DiscreteResolutions>{res_xml(COLOR_DPI["Grayscale8"])}</scan:DiscreteResolutions></scan:SupportedResolutions>'
        '</scan:SettingProfile>'
    )
    intents = ''.join(f'<scan:Intent>{v}</scan:Intent>' for v in INTENTS)

    def source(tag, height):
        # SupportedIntents 与 SettingProfiles 同层，直接挂在输入能力节点下（P2-03）；MinWidth/MinHeight=100（P2-01）。
        return (f'<scan:{tag}><scan:MinWidth>{MIN_DIM}</scan:MinWidth><scan:MaxWidth>2550</scan:MaxWidth>'
                f'<scan:MinHeight>{MIN_DIM}</scan:MinHeight><scan:MaxHeight>{height}</scan:MaxHeight>'
                f'<scan:SettingProfiles>{profile_hi}{profile_gray}</scan:SettingProfiles>'
                f'<scan:SupportedIntents>{intents}</scan:SupportedIntents>'
                f'</scan:{tag}>')

    uid = scanner_uuid or SCANNER_UUID
    ser = serial or SCANNER_SERIAL
    admin = f'<scan:AdminURI>http://{address}:8632/scan.html</scan:AdminURI>' if address else ''
    return (f'<scan:ScannerCapabilities {NS}>{VERSION}<pwg:MakeAndModel>Brother DCP-7040</pwg:MakeAndModel>'
            f'<pwg:SerialNumber>{ser}</pwg:SerialNumber>'
            f'<scan:UUID>{uid}</scan:UUID>{admin}<scan:Manufacturer>Brother</scan:Manufacturer>'
            f'<scan:Platen>{source("PlatenInputCaps", 3508)}</scan:Platen>'
            f'<scan:Adf>{source("AdfSimplexInputCaps", 4200)}</scan:Adf>'
            '</scan:ScannerCapabilities>').encode()


def _split_tag(tag):
    if tag.startswith('{'):
        ns, local_name = tag[1:].split('}', 1)
        return ns, local_name
    return '', tag


def parse_escl(body):
    xml = body.decode('utf-8-sig')
    if '<!' in xml or '\0' in xml:
        raise ValueError('扫描请求含不支持的 XML 声明')
    root = ET.fromstring(xml)
    root_ns, root_local = _split_tag(root.tag)
    if root_local != 'ScanSettings' or root_ns not in ('', ESCL_NS):
        raise ValueError('需要有效命名空间的 ScanSettings')
    fields = {}
    region_count = 0
    for item in root.iter():
        ns, name = _split_tag(item.tag)
        if ns not in ('', ESCL_NS, PWG_NS):
            raise ValueError(f'不支持的 XML 命名空间：{ns}')
        if name == 'ScanRegion':
            region_count += 1
            if region_count > 1:
                raise ValueError('仅支持单个扫描区域')
        if len(item) == 0 and item.text is not None:
            value = item.text.strip()
            if not value:
                continue
            if name in fields and fields[name] != value:
                raise ValueError('同一选项值冲突')
            fields[name] = value
    ver = fields.get('Version')
    if ver is not None and not re.fullmatch(r'2\.\d+', ver):
        raise ValueError('仅支持 eSCL 2.x 协议版本')
    source = fields.get('InputSource', 'Platen')
    intent = fields.get('Intent')
    if intent is not None and intent not in INTENTS:
        raise ValueError('不支持的扫描用途')
    if 'DocumentFormat' in fields and 'DocumentFormatExt' in fields:
        if fields['DocumentFormat'] != fields['DocumentFormatExt']:
            raise ValueError('DocumentFormat 与 DocumentFormatExt 冲突')
    fmt = fields.get('DocumentFormatExt', fields.get('DocumentFormat', 'image/jpeg'))
    default_dpi = 150 if intent == 'Preview' else 300
    dpi = int(fields.get('XResolution', default_dpi))
    if fields.get('Duplex', 'false').lower() not in ('false', '0') or int(fields.get('YResolution', dpi)) != dpi:
        raise ValueError('仅支持单面和等比例分辨率')
    if intent == 'Preview' and dpi > 150:
        raise ValueError('预览模式最高支持 150 dpi')
    if fields.get('ContentRegionUnits', 'escl:ThreeHundredthsOfInches').split(':')[-1] != 'ThreeHundredthsOfInches':
        raise ValueError('区域单位应为 1/300 英寸')
    max_pages = 1 if (source != 'Feeder' or intent == 'Preview') else 35
    if 'ImagesToTransfer' in fields:
        req_pages = int(fields['ImagesToTransfer'])
        if not 1 <= req_pages <= max_pages:
            raise ValueError('请求扫描页数超出当前来源或用途上限')
        pages = req_pages
    else:
        pages = max_pages
    payload = dict(
        source=source,
        color=fields.get('ColorMode', 'RGB24'),
        dpi=dpi,
        format=next((k for k, v in TYPES.items() if v == fmt), ''),
        pages=pages,
        x=int(fields.get('XOffset', 0)),
        y=int(fields.get('YOffset', 0)),
    )
    if 'Width' in fields or 'Height' in fields:
        if 'Width' not in fields or 'Height' not in fields:
            raise ValueError('扫描区域必须同时提供宽度和高度')
        payload['width'] = int(fields['Width'])
        payload['height'] = int(fields['Height'])
    return validate(payload)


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


def _file_crc32(path):
    crc = 0
    size = 0
    with path.open('rb') as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            crc = zlib.crc32(chunk, crc)
            size += len(chunk)
    return crc & 0xFFFFFFFF, size


def stream_zip(h, job):
    """零落盘流式输出标准 ZIP_STORED 归档，避免触发 RLIMIT_FSIZE 且不额外占用磁盘空间（P1-04）。"""
    ext = 'jpg' if job.opts['format'] == 'jpg' else 'png'
    names = [f'page-{i:03d}.{ext}' for i in range(1, job.count + 1)]
    if (job.folder / 'scan.txt').is_file():
        names.append('scan.txt')
    if not job.count or any(not (job.folder / n).is_file() for n in names):
        raise ScanError('无此页面', 404)
    entries = []
    offset = 0
    cd_size = 0
    for name in names:
        path = job.folder / name
        crc, size = _file_crc32(path)
        name_b = name.encode('utf-8')
        entries.append((path, name_b, crc, size, offset))
        offset += 30 + len(name_b) + size
        cd_size += 46 + len(name_b)
    if offset >= 0xFFFFFFFF or (offset + cd_size) >= 0xFFFFFFFF:
        raise ScanError('归档总容量超出标准 ZIP32 限制，请分页下载', 413)
    total_len = offset + cd_size + 22
    h.connection.settimeout(30)
    h.send_response(200)
    h.send_header('Content-Type', TYPES['zip'])
    h.send_header('Content-Length', str(total_len))
    h.send_header('Cache-Control', 'no-store')
    h.send_header('X-Content-Type-Options', 'nosniff')
    h.send_header('Content-Disposition', 'attachment; filename="scan.zip"')
    h.end_headers()
    for path, name_b, crc, size, _off in entries:
        lheader = struct.pack(
            '<IHHHHHIIIHH',
            0x04034B50, 20, 0x0800, 0, 0, 0x21, crc, size, size, len(name_b), 0,
        )
        h.wfile.write(lheader)
        h.wfile.write(name_b)
        with path.open('rb') as fp:
            shutil.copyfileobj(fp, h.wfile, 65536)
    for _path, name_b, crc, size, off in entries:
        cheader = struct.pack(
            '<IHHHHHHIIIHHHHHII',
            0x02014B50, 20, 20, 0x0800, 0, 0, 0x21, crc, size, size, len(name_b), 0, 0, 0, 0, 0, off,
        )
        h.wfile.write(cheader)
        h.wfile.write(name_b)
    eocd = struct.pack('<IHHHHIIH', 0x06054B50, 0, 0, len(entries), len(entries), cd_size, offset, 0)
    h.wfile.write(eocd)


def _submit_copy(job, copies):
    """提交复印任务；单份超大合并稿自动分批提交 <=28 MiB 子稿（P1-04）。"""
    pdf = job.folder / 'scan.pdf'
    if pdf.stat().st_size <= 31 << 20:
        res = subprocess.run(['lp', '-h', '127.0.0.1:8631', '-d', 'brother', '-n', str(copies), str(pdf)],
                             capture_output=True, text=True, timeout=20, check=True, env=ENV)
        return res.stdout.strip()
    if copies > 1:
        raise ScanError('多份合并复印文件超过 31 MiB 队列上限，请改选 1 份分批复印或降低分辨率', 413)
    pages = [job.folder / f'page-{i:03d}.pdf' for i in range(1, job.count + 1)]
    if not pages or any(not p.is_file() for p in pages):
        raise ScanError('复印单页文件缺失', 404)
    if any(p.stat().st_size > 31 << 20 for p in pages):
        raise ScanError('单页复印文件超过 31 MiB 队列上限，请降低分辨率', 413)
    batches = []
    cur, cur_size = [], 0
    for p in pages:
        sz = p.stat().st_size
        if cur and cur_size + sz > COPY_BATCH_LIMIT:
            batches.append(cur)
            cur, cur_size = [p], sz
        else:
            cur.append(p)
            cur_size += sz
    if cur:
        batches.append(cur)
    outputs = []
    for idx, batch in enumerate(batches, 1):
        if len(batch) == 1:
            target = batch[0]
            tmp = None
        else:
            tmp = job.folder / f'.copy-batch-{idx}.pdf'
            job.run(['pdfunite', *[p.name for p in batch], tmp.name], 120)
            target = tmp
        try:
            res = subprocess.run(['lp', '-h', '127.0.0.1:8631', '-d', 'brother', '-n', '1', str(target)],
                                 capture_output=True, text=True, timeout=20, check=True, env=ENV)
            if res.stdout.strip():
                outputs.append(res.stdout.strip())
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
    return f'已分 {len(batches)} 批提交：' + '；'.join(outputs)


def handle_escl(h, scanner, route):
    method = h.command
    host = h.headers.get('Host', '').lower()
    if h.headers.get('Origin') or not (host == scanner.address + ':8632' or
                                       re.fullmatch(r'[a-z0-9-]+\.local\.?:8632', host)):
        raise ScanError('请从扫描客户端访问', 403)
    if method == 'GET' and route == '/eSCL/ScannerCapabilities':
        if not scanner.online():
            raise ScanError('扫描仪离线', 503)
        return h.reply(200, capabilities(scanner.address, scanner.uuid, scanner.serial), 'text/xml; charset=utf-8')
    if method == 'GET' and route == '/eSCL/ScannerStatus':
        job = scanner.active
        state = 'Stopped' if not scanner.online() else ('Processing' if job and not job.done.is_set() else 'Idle')
        jobs = ''
        if job and job.native:
            status = {'ready': 'Completed', 'canceled': 'Canceled', 'failed': 'Aborted'}.get(job.state, 'Processing')
            reason = {'ready': 'JobCompletedSuccessfully', 'canceled': 'JobCanceledByUser',
                      'failed': job.error_reason or 'JobAborted'}.get(job.state, 'JobScanning')
            ready_cnt, pdf_ok = job.available()
            if job.state in ('canceled', 'failed') or job.cancel.is_set():
                remaining = 0
            elif job.opts['format'] == 'pdf':
                remaining = 1 if (pdf_ok and job.sent == 0) else 0
            else:
                remaining = max(0, ready_cnt - job.sent)
            jobs = (f'<scan:Jobs><scan:JobInfo><pwg:JobUri>/eSCL/ScanJobs/{job.key}</pwg:JobUri>'
                    f'<pwg:JobUuid>{job.key}</pwg:JobUuid>'
                    f'<scan:ImagesCompleted>{job.sent}</scan:ImagesCompleted>'
                    f'<scan:ImagesToTransfer>{remaining}</scan:ImagesToTransfer>'
                    f'<pwg:JobState>{status}</pwg:JobState><pwg:JobStateReasons>'
                    f'<pwg:JobStateReason>{reason}</pwg:JobStateReason></pwg:JobStateReasons>'
                    '</scan:JobInfo></scan:Jobs>')
        adf_xml = f'<scan:AdfState>{scanner.adf_state}</scan:AdfState>'
        body = f'<scan:ScannerStatus {NS}>{VERSION}<pwg:State>{state}</pwg:State>{adf_xml}{jobs}</scan:ScannerStatus>'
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
            job.cond.wait_for(lambda: job.available()[1] or job.done.is_set() or job.cancel.is_set(), job.wait_timeout)
        if job.state in ('failed', 'canceled') or job.cancel.is_set():
            raise ScanError(job.message, 409)
        if not job.available()[1]:
            if not job.done.is_set():
                raise ScanError('正在扫描', 503, retry)
            raise ScanError(job.message, 409) if job.state != 'ready' else ScanError('无更多页面', 404)
        with job.action:
            if job.state in ('failed', 'canceled') or job.cancel.is_set():
                raise ScanError(job.message, 409)
            if job.sent >= 1 or not job.available()[1]:
                raise ScanError('无更多页面', 404)
            send_file(h, job.folder / 'scan.pdf')
            job.sent = 1
        return
    with job.cond:
        job.cond.wait_for(lambda: job.available()[0] > job.sent or job.done.is_set() or job.cancel.is_set(), job.wait_timeout)
    if job.state in ('failed', 'canceled') or job.cancel.is_set():
        raise ScanError(job.message, 409)
    if job.available()[0] <= job.sent:
        if not job.done.is_set():
            raise ScanError('正在扫描', 503, retry)
        raise ScanError('无更多页面', 404) if job.state == 'ready' else ScanError(job.message, 409)
    with job.action:
        if job.state in ('failed', 'canceled') or job.cancel.is_set():
            raise ScanError(job.message, 409)
        if job.available()[0] <= job.sent:
            raise ScanError('无更多页面', 404)
        send_file(h, job.folder / f'page-{job.sent + 1:03d}.{fmt}')
        job.sent += 1


def dispatch(scanner, h):
    route = urlsplit(h.path).path.rstrip('/')
    if route.startswith('/eSCL/'):
        return handle_escl(h, scanner, route)
    if route == '/api/scan':
        if h.command == 'GET':
            job = scanner.active
            return h.reply(200, dict(
                online=scanner.online(),
                enabled=scanner.enabled,
                busy=bool(job and not job.done.is_set()),
                save=os.access(scanner.saved, os.W_OK),
                color_dpi=COLOR_DPI,
                color_options=COLOR_OPTIONS,
            ))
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
        done = job.done.is_set()
        scanner.remove(job)
        return h.reply(200, {'message': '已删除' if done else '正在取消', 'deleted': done})
    if job.state != 'ready':
        raise ScanError('扫描尚未完成')
    with job.read_guard():
        if h.command == 'GET' and action and '.' in action:
            if action == 'scan.zip':
                return stream_zip(h, job)
            path = job.folder / action
            if not path.is_file():
                raise ScanError('无此页面', 404)
            return send_file(h, path, not action.endswith('.preview.jpg'))
        pdf = job.folder / 'scan.pdf'
        if h.command == 'POST' and action == 'save':
            if not os.access(scanner.saved, os.W_OK):
                raise ScanError('扫描存盘目录不可用', 503)
            pdf_size = pdf.stat().st_size
            if shutil.disk_usage(scanner.saved).free < RESERVE + pdf_size:
                raise ScanError('外置盘可用空间不足以保存扫描件，请清理后重试', 507)
            name = 'scan-' + job.key + '.pdf'
            dest = scanner.saved / name
            if not dest.exists():
                with tempfile.NamedTemporaryFile(dir=scanner.saved) as tmp:
                    with pdf.open('rb') as src:
                        shutil.copyfileobj(src, tmp, 65536)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    try:
                        os.link(tmp.name, dest)
                    except FileExistsError:
                        pass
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
            if not job.copy_lock.acquire(blocking=False):
                raise ScanError('正在提交复印，请稍候')
            try:
                detail = _submit_copy(job, copies)
            finally:
                job.copy_lock.release()
            return h.reply(202, {'message': '复印已交给打印队列。' + detail})
        raise ScanError('请求方法无效', 405)


if __name__ == '__main__':
    render(Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3] == 'jpg', len(sys.argv) > 4 and sys.argv[4] == '1')
