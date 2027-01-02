"""在离线 ARM64 容器检查后端模型、SANE 测试页和 OCR，绝不向物理设备发命令。"""
import ctypes as ct
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch
import xml.etree.ElementTree as ET
import zipfile

sys.path.insert(0, '/opt/print')
import scanner


class Model(ct.Structure):
    _fields_ = [('name', ct.c_char * 64), ('friendly', ct.c_char * 64)] + [
        (name, ct.c_int) for name in ('pid', 'vid', 'series', 'caps', 'kind', 'reader', 'writer')]


lib = ct.CDLL('/usr/lib/aarch64-linux-gnu/sane/libsane-brother.so.1')
lib.get_p_model_info_by_index.restype = ct.POINTER(Model)
m = lib.get_p_model_info_by_index(0).contents
assert (m.vid, m.pid, m.series, m.kind, m.reader, m.writer) == (0x04f9, 0x01e9, 1, 2, 131, 4)
print('DCP-7040 模型表与端点验证通过', flush=True)
client = http.client.HTTPConnection(os.environ['TY_TEST_LAN'], 8632, timeout=5)
client.request('GET', '/api/scan')
response = client.getresponse()
assert response.status == 200 and json.loads(response.read())['online'] is False
client.close()
caps = scanner.capabilities('192.0.2.1')
root_xml = ET.fromstring(caps)
uuids = [e.text for e in root_xml.iter() if e.tag.endswith('}UUID')]
assert scanner.SCANNER_UUID == '9a7c4e20-7040-4d3b-8f1a-04f901e90001' and uuids == [scanner.SCANNER_UUID], uuids
intents = {e.text for e in root_xml.iter() if e.tag.endswith('}Intent')}
assert any(e.tag.endswith('}SupportedIntents') for e in root_xml.iter()) and intents == set(scanner.INTENTS), intents
print('eSCL 固定 UUID 与 SupportedIntents 验证通过', flush=True)
ESCL = (b'<?xml version="1.0"?><scan:ScanSettings xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"'
    b' xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm"><pwg:Version>2.0</pwg:Version>'
    b'<scan:Intent>Preview</scan:Intent><pwg:InputSource>Platen</pwg:InputSource>'
    b'<scan:ColorMode>RGB24</scan:ColorMode><pwg:DocumentFormat>image/jpeg</pwg:DocumentFormat>%s</scan:ScanSettings>')
preview = scanner.parse_escl(ESCL % b'')
assert preview['dpi'] == 150 and preview['pages'] == 1, preview
capped = scanner.parse_escl(ESCL % b'<scan:XResolution>600</scan:XResolution><scan:YResolution>600</scan:YResolution>')
assert capped['dpi'] == 150, capped
print('eSCL Intent=Preview 映射 150 dpi 验证通过', flush=True)
with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
    root = Path(tmp)
    (root/'dll.conf').write_text('test\n')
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
            assert (job.folder/f'page-{page:03d}.preview.jpg').read_bytes().startswith(b'\xff\xd8')
            assert (job.folder/f'page-{page:03d}.jpg').stat().st_size > 0
        meta = subprocess.check_output(['pdfinfo', str(job.folder/'scan.pdf')], text=True)
        assert any(line.split() == ['Pages:', '2'] for line in meta.splitlines()), meta
        if ocr:
            assert (job.folder/'scan.txt').is_file()
        assert job.ready_pages == 2 and job.pdf_ready and job.available() == (2, True), job.available()
        archive_path = job.folder/'scan.zip'
        scanner.build_zip(job, archive_path)
        with zipfile.ZipFile(archive_path) as archive:
            assert archive.testzip() is None
            expected = ['page-001.jpg', 'page-002.jpg'] + (['scan.txt'] if ocr else [])
            assert archive.namelist() == expected, archive.namelist()
            assert all(archive.getinfo(n).file_size > 0 for n in expected)
        print('ZIP 导出通过', 'OCR=' + str(ocr), flush=True)
        print('SANE 合成双页与 PDF 预览通过', 'OCR=' + str(ocr), flush=True)
partial = scanner.Job(Path('/tmp'), scanner.validate(dict(source='Feeder', pages=2, dpi=100)), False)
try:
    assert partial.available() == (0, False)
    partial.ready_pages = 1
    assert partial.available() == (1, False)
    partial.ready_pages, partial.pdf_ready = 2, True
    assert partial.available() == (2, True)
finally:
    import shutil
    shutil.rmtree(partial.folder, ignore_errors=True)
print('渐进交付状态 available() 验证通过', flush=True)
