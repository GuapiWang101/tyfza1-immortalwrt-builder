"""在离线 ARM64 容器检查后端模型、SANE 测试页、流式 ZIP 与 224 MiB 硬限额下 600 dpi 彩色 OCR，绝不向物理设备发命令。"""
import ctypes as ct
import http.client
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from unittest.mock import patch
import xml.etree.ElementTree as ET
import zipfile
import zlib

sys.path.insert(0, '/opt/print')
import scanner


class Model(ct.Structure):
    _fields_ = [('name', ct.c_char * 64), ('friendly', ct.c_char * 64)] + [
        (name, ct.c_int) for name in ('pid', 'vid', 'series', 'caps', 'kind', 'reader', 'writer')]


def write_synthetic_rgb_png(path, width, height):
    """低内存逐行生成合法 8-bit RGB24 PNG，用于实测 600 dpi 全页彩色内存上限。"""
    def chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xFFFFFFFF)

    white = b'\x00' + b'\xff' * (width * 3)
    # 加入清晰高对比横向色带与网格，确保图像非全白且可触发真实解码/缩放/OCR 管线
    stripe = bytearray(b'\x00' + b'\xff' * (width * 3))
    for x in range(width // 4, (width * 3) // 4):
        if (x // 24) % 2 == 0:
            off = 1 + x * 3
            stripe[off:off + 3] = b'\x18\x20\x30'
    stripe_b = bytes(stripe)

    comp = zlib.compressobj(level=1)
    idat = bytearray()
    for y in range(height):
        row = stripe_b if (height // 3 <= y < height // 3 + 120) else white
        idat.extend(comp.compress(row))
    idat.extend(comp.flush())

    ihdr = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    with path.open('wb') as fp:
        fp.write(b'\x89PNG\r\n\x1a\n')
        fp.write(chunk(b'IHDR', ihdr))
        fp.write(chunk(b'IDAT', bytes(idat)))
        fp.write(chunk(b'IEND', b''))


class _ZipHandler:
    def __init__(self):
        self.status = None
        self.headers = {}
        self.wfile = io.BytesIO()
        self.connection = type('Conn', (), {'settimeout': lambda _s, _t: None})()

    def send_response(self, code):
        self.status = code

    def send_header(self, k, v):
        self.headers[k] = v

    def end_headers(self):
        pass


lib = ct.CDLL('/usr/lib/aarch64-linux-gnu/sane/libsane-brother.so.1')
lib.get_p_model_info_by_index.restype = ct.POINTER(Model)
m = lib.get_p_model_info_by_index(0).contents
assert (m.vid, m.pid, m.series, m.kind, m.reader, m.writer) == (0x04f9, 0x01e9, 1, 2, 131, 4)
print('DCP-7040 模型表与端点验证通过', flush=True)

client = http.client.HTTPConnection(os.environ['TY_TEST_LAN'], 8632, timeout=5)
client.request('GET', '/api/scan')
response = client.getresponse()
scan_info = json.loads(response.read())
assert response.status == 200 and scan_info['online'] is False
assert scan_info['color_dpi']['Grayscale8'] == [100, 150, 200, 300, 400], scan_info
assert scan_info['color_options']['RGB24'] == [], scan_info
client.close()

caps = scanner.capabilities('192.0.2.1')
root_xml = ET.fromstring(caps)
uuids = [e.text for e in root_xml.iter() if e.tag.endswith('}UUID')]
assert scanner.SCANNER_UUID == '9a7c4e20-7040-4d3b-8f1a-04f901e90001' and uuids == [scanner.SCANNER_UUID], uuids
# P2-03: SupportedIntents 必须是 PlatenInputCaps / AdfSimplexInputCaps 直接子节点
for cap_name in ('PlatenInputCaps', 'AdfSimplexInputCaps'):
    cap_nodes = [e for e in root_xml.iter() if e.tag.endswith('}' + cap_name)]
    assert len(cap_nodes) == 1, cap_name
    direct_tags = [c.tag.rsplit('}', 1)[-1] for c in cap_nodes[0]]
    assert 'SupportedIntents' in direct_tags, (cap_name, direct_tags)
    min_w = [int(c.text) for c in cap_nodes[0] if c.tag.endswith('}MinWidth')]
    assert min_w == [100], (cap_name, min_w)
intents = {e.text for e in root_xml.iter() if e.tag.endswith('}Intent')}
assert intents == set(scanner.INTENTS), intents
print('eSCL UUID、SupportedIntents 层级与最小区域验证通过', flush=True)

ESCL = (b'<?xml version="1.0"?><scan:ScanSettings xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"'
        b' xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm"><pwg:Version>2.0</pwg:Version>'
        b'<scan:Intent>Preview</scan:Intent><pwg:InputSource>Platen</pwg:InputSource>'
        b'<scan:ColorMode>RGB24</scan:ColorMode><pwg:DocumentFormat>image/jpeg</pwg:DocumentFormat>%s</scan:ScanSettings>')
preview = scanner.parse_escl(ESCL % b'')
assert preview['dpi'] == 150 and preview['pages'] == 1, preview
try:
    scanner.parse_escl(ESCL % b'<scan:XResolution>600</scan:XResolution><scan:YResolution>600</scan:YResolution>')
    raise AssertionError('Preview 600 dpi 应被显式拒绝而非静默降档')
except ValueError:
    pass
print('eSCL Intent=Preview 严格校验验证通过', flush=True)

with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
    root = Path(tmp)
    (root / 'dll.conf').write_text('test\n')
    scanner.ENV['SANE_CONFIG_DIR'] = tmp
    test_command = ['scanimage', '-d', 'test:0', '--source', 'Automatic Document Feeder',
                    '--mode', 'Color', '--resolution', '100', '-x', '50', '-y', '60',
                    '--format=png', '--batch=page-%03d.png', '--batch-count=2']
    for ocr in (False, True):
        job = scanner.Job(root, scanner.validate(dict(source='Feeder', pages=2, dpi=100, ocr=ocr, format='jpg')), False)
        with patch.object(scanner, 'command', return_value=test_command):
            job.acquire('test:0')
        assert job.state == 'ready' and job.count == 2, job.status()
        for page in (1, 2):
            assert (job.folder / f'page-{page:03d}.preview.jpg').read_bytes().startswith(b'\xff\xd8')
            assert (job.folder / f'page-{page:03d}.jpg').stat().st_size > 0
            assert not (job.folder / f'page-{page:03d}.ocr.png').exists()
        meta = subprocess.check_output(['pdfinfo', str(job.folder / 'scan.pdf')], text=True)
        assert any(line.split() == ['Pages:', '2'] for line in meta.splitlines()), meta
        if ocr:
            assert (job.folder / 'scan.txt').is_file()
        assert job.ready_pages == 2 and job.pdf_ready and job.available() == (2, True), job.available()
        zh = _ZipHandler()
        scanner.stream_zip(zh, job)
        assert zh.status == 200 and int(zh.headers['Content-Length']) == len(zh.wfile.getvalue())
        with zipfile.ZipFile(io.BytesIO(zh.wfile.getvalue())) as archive:
            assert archive.testzip() is None
            expected = ['page-001.jpg', 'page-002.jpg'] + (['scan.txt'] if ocr else [])
            assert archive.namelist() == expected, archive.namelist()
            assert all(archive.getinfo(n).file_size > 0 for n in expected)
        print('流式 ZIP 导出通过', 'OCR=' + str(ocr), flush=True)
        print('SANE 合成双页与 PDF 预览通过', 'OCR=' + str(ocr), flush=True)

    # P0-02 & P3-04: 在真实 224 MiB RLIMIT_AS + 256 MiB RLIMIT_FSIZE 硬限额子进程下
    # 实测 600 dpi 全页彩色 A4 (4960x7016) 与 Legal (5100x8400) 的渲染 + JPEG + Tesseract OCR！
    rlimit_runner = (
        "import resource, sys; from pathlib import Path\n"
        "resource.setrlimit(resource.RLIMIT_AS, (224 << 20, 224 << 20))\n"
        "resource.setrlimit(resource.RLIMIT_FSIZE, (256 << 20, 256 << 20))\n"
        "sys.path.insert(0, '/opt/print')\n"
        "import scanner\n"
        "folder = Path(sys.argv[1])\n"
        "job = scanner.Job(folder.parent, scanner.validate(dict(source='Feeder', paper=sys.argv[2], color='RGB24', dpi=600, format='jpg', ocr=True, pages=1)), False)\n"
        "import shutil\n"
        "shutil.copyfile(folder / 'page-001.png', job.folder / 'page-001.png')\n"
        "job._process_page(1, job.folder / 'page-001.png')\n"
        "assert (job.folder / 'page-001.pdf').stat().st_size > 0\n"
        "assert (job.folder / 'page-001.preview.jpg').read_bytes().startswith(b'\\xff\\xd8')\n"
        "assert (job.folder / 'page-001.jpg').read_bytes().startswith(b'\\xff\\xd8')\n"
        "assert (job.folder / 'page-001.txt').is_file()\n"
        "assert not (job.folder / 'page-001.ocr.png').exists()\n"
        "shutil.rmtree(job.folder, ignore_errors=True)\n"
    )
    for label, paper, w, h in (('A4', 'A4', 4960, 7016), ('Legal', 'Legal', 5100, 8400)):
        case_dir = root / f'rlimit-{label}'
        case_dir.mkdir()
        write_synthetic_rgb_png(case_dir / 'page-001.png', w, h)
        subprocess.run([sys.executable, '-IB', '-c', rlimit_runner, str(case_dir), paper], check=True, timeout=240)
        print(f'224 MiB RLIMIT_AS 下 600 dpi 彩色 {label} ({w}x{h}) 渲染 + JPEG + OCR 通过', flush=True)

partial = scanner.Job(Path('/tmp'), scanner.validate(dict(source='Feeder', pages=2, dpi=100)), False)
try:
    assert partial.available() == (0, False)
    partial.ready_pages = 1
    assert partial.available() == (1, False)
    partial.ready_pages, partial.pdf_ready = 2, True
    assert partial.available() == (2, True)
    partial.state = 'failed'
    assert partial.available() == (0, False)
finally:
    import shutil
    shutil.rmtree(partial.folder, ignore_errors=True)
print('渐进交付与终态阻断 available() 验证通过', flush=True)
