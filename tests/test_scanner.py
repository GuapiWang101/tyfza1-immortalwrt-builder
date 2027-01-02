"""只用合成数据检查扫描任务、USB 隔离和客户端协议。"""
import http.client
import importlib.util
import io
import json
import subprocess
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]


def module(name):
    path = ROOT / 'mobile-print/runtime' / (name + '.py')
    spec = importlib.util.spec_from_file_location('ty_' + name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


scan, app = module('scanner'), module('main')
XML = b'<ScanSettings><InputSource>Feeder</InputSource><ColorMode>Grayscale8</ColorMode><XResolution>200</XResolution></ScanSettings>'


class ScannerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve()
        self.scanner = scan.Scanner(self.path, '127.0.0.1', True, saved=self.path)
        self.addCleanup(self.scanner.close)

    def test_supported_options(self):
        settings = scan.parse_escl(XML)
        self.assertEqual(settings['pages'], 35)
        args = scan.command('brother:bus1;dev1', settings)
        self.assertIn('Automatic Document Feeder', args)
        self.assertIn('--batch-count=35', args)
        self.assertIn('True Gray', args)
        self.assertIn('FlatBed', scan.command('brother:bus1;dev1', scan.validate({})))
        self.assertIn('AdfSimplexInputCaps', scan.capabilities().decode())
        ET.fromstring(scan.capabilities())
        for bad in [dict(pages=2), dict(pages=True), dict(dpi=1200), dict(source='Feeder', pages=36),
                    dict(paper='Legal'), dict(width=2100, height=3509), dict(format='txt'),
                    dict(source='ADF'), dict(device='test:0'), dict(x=-1), dict(ocr=1)]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                scan.validate(bad)
        for bad in [b'<!DOCTYPE ScanSettings><ScanSettings/>', b'<invalid/>',
                    b'<ScanSettings><Duplex>true</Duplex></ScanSettings>',
                    b'<ScanSettings><XResolution>300</XResolution><YResolution>400</YResolution></ScanSettings>']:
            with self.assertRaises(ValueError):
                scan.parse_escl(bad)

    def test_busy_and_cancel(self):
        def wait_cancel(job, device):
            job.cancel.wait(3)
            job.done.set()
        with patch.object(self.scanner, 'online', return_value=True), patch.object(scan.Job, 'acquire', wait_cancel):
            job = self.scanner.start({})
            with self.assertRaises(scan.ScanError):
                self.scanner.start({}, native=True)
            self.scanner.remove(job)
            self.assertTrue(job.done.wait(1))
            self.assertTrue(job.cancel.is_set())
            self.scanner.remove(job)
            self.assertFalse(job.folder.exists())

    def test_offline_disk_and_age(self):
        with self.assertRaises(scan.ScanError):
            self.scanner.start({})
        with patch.object(self.scanner, 'online', return_value=True), patch.object(scan.shutil, 'disk_usage') as usage:
            usage.return_value.free = 100
            with self.assertRaises(scan.ScanError) as caught:
                self.scanner.start({})
            self.assertEqual(caught.exception.code, 507)
        job = scan.Job(self.path, scan.validate({}), False)
        job.updated -= 901
        self.scanner.history[job.key] = job
        self.scanner.maintain()
        self.assertTrue(job.folder.exists())
        job.done.set()
        self.scanner.maintain()
        self.assertFalse(job.folder.exists())

    def test_usb_node_selection(self):
        src = (ROOT/'files/usr/sbin/ty-mobile').read_text()
        code = src[src.index('scanner_node() {'):src.index('sync_scanner() {')]
        usb = self.path/'2-4'
        (usb/'2-4:1.0').mkdir(parents=True)
        (self.path/'lp1').mkdir()
        (self.path/'lp1/device').symlink_to(usb/'2-4:1.0')
        (self.path/'ty-printer1').symlink_to(self.path/'lp1')
        for name, value in [('idVendor','04f9'), ('idProduct','01e9'), ('busnum','2'), ('devnum','7'), ('dev','189:134')]:
            (usb/name).write_text(value)
        for ep in ('ep_04','ep_83'):
            (usb/'2-4:1.1'/ep).mkdir(parents=True, exist_ok=True)
        code = code.replace('/dev/ty-printer', './ty-printer').replace('/sys/class/usbmisc/', './')
        code += '\nb=1 brother_key=mock\ndetect_slot(){ return 0; }\nscanner_node\n'
        def run():
            return subprocess.run(['sh','-s'], input=code, cwd=self.path, text=True, capture_output=True)
        self.assertEqual(run().stdout.strip(), '002/007 134')
        (usb/'idProduct').write_text('01ea')
        self.assertNotEqual(run().returncode, 0)
        (usb/'idProduct').write_text('01e9')
        (usb/'2-4:1.1/ep_83').rmdir()
        self.assertNotEqual(run().returncode, 0)

    def test_full_http_flow(self):
        def capture(job, device):
            (job.folder/'scan.pdf').write_bytes(b'%PDF-synthetic')
            (job.folder/'page-001.jpg').write_bytes(b'jpeg-test')
            job.count = 1
            job.state = 'ready'
            job.done.set()
        with app.BoundedThreadingHTTPServer(('127.0.0.1', 0), app.Handler) as server:
            server.hosts = {'127.0.0.1:8632'}
            server.scanner = self.scanner
            thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            def call(method, url, body=None, **overrides):
                conn = http.client.HTTPConnection(*server.server_address, timeout=3)
                headers = {'Host': '127.0.0.1:8632', 'Content-Type':'application/json', 'X-Print-Request':'local'}
                try:
                    conn.request(method, url, body, {**headers, **overrides})
                    response = conn.getresponse()
                    return response.status, response.read(), response.getheader('Location')
                finally:
                    conn.close()
            try:
                self.assertFalse(json.loads(call('GET', '/api/scan')[1])['online'])
                self.assertEqual(call('POST','/api/scan',b'{}')[0], 503)
                self.assertEqual(call('POST','/api/scan',b'{}',Origin='http://example.com')[0], 403)
                with patch.object(self.scanner, 'online', return_value=True), patch.object(scan.Job, 'acquire', capture):
                    code, body, _ = call('POST', '/api/scan', b'{}')
                    self.assertEqual(code, 202)
                    self.assertTrue(self.scanner.active.done.wait(1))
                    path = '/api/scan/' + json.loads(body)['id']
                    self.assertEqual(call('GET', path + '/scan.pdf')[1], b'%PDF-synthetic')
                    self.assertEqual(call('GET', path + '/../page.js')[0], 404)
                    self.assertEqual(call('POST', path + '/save', b'{}')[0], 200)
                    self.assertEqual(next(self.path.glob('scan-*.pdf')).read_bytes(), b'%PDF-synthetic')
                    self.assertEqual(call('POST',path+'/delete',b'{}')[0], 200)
                    self.assertEqual(call('GET', path)[0], 404)
                    ET.fromstring(call('GET','/eSCL/ScannerCapabilities')[1])
                    code, _, location = call('POST', '/eSCL/ScanJobs', XML, **{'Content-Type': 'text/xml'})
                    self.assertEqual(code, 201)
                    url = scan.urlsplit(location).path
                    self.assertEqual(call('GET',url+'/NextDocument')[1], b'jpeg-test')
                    self.assertEqual(call('GET',url+'/NextDocument')[0], 404)
                    self.assertEqual(call('DELETE',url)[0], 200)
            finally:
                server.shutdown()
                thread.join(2)


def local(tag):
    return tag.split('}')[-1]


def job_info(body):
    node = next(x for x in ET.fromstring(body).iter() if local(x.tag) == 'JobInfo')
    info = {}
    for item in node.iter():
        if item is not node:
            info[local(item.tag)] = (item.text or '').strip()
    return info


def escl_xml(fmt, source='Feeder'):
    return ('<scan:ScanSettings xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03" '
            'xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm"><pwg:InputSource>' + source + '</pwg:InputSource>'
            '<scan:ColorMode>Grayscale8</scan:ColorMode><pwg:DocumentFormat>' + fmt + '</pwg:DocumentFormat>'
            '</scan:ScanSettings>').encode()


class ScannerProtocolTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve()
        self.scanner = scan.Scanner(self.path, '127.0.0.1', True, saved=self.path)
        self.addCleanup(self.scanner.close)
        online = patch.object(self.scanner, 'online', return_value=True)
        online.start()
        self.addCleanup(online.stop)

    def serve(self):
        server = app.BoundedThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
        server.hosts = {'127.0.0.1:8632'}
        server.scanner = self.scanner
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        def stop():
            server.shutdown()
            thread.join(2)
            server.server_close()
        self.addCleanup(stop)

        def call(method, url, body=None, **overrides):
            conn = http.client.HTTPConnection(*server.server_address, timeout=3)
            headers = {'Host': '127.0.0.1:8632', 'Content-Type': 'application/json', 'X-Print-Request': 'local'}
            try:
                conn.request(method, url, body, {**headers, **overrides})
                response = conn.getresponse()
                return response.status, response.read(), response
            finally:
                conn.close()
        return call

    def escl_job(self, call, fmt, source='Feeder'):
        code, _, response = call('POST', '/eSCL/ScanJobs', escl_xml(fmt, source), **{'Content-Type': 'text/xml'})
        self.assertEqual(code, 201)
        return scan.urlsplit(response.getheader('Location')).path

    def test_identity_is_consistent(self):
        service = (ROOT / 'files/usr/share/ty-mobile/scanner.service').read_text()
        self.assertEqual(scan.SCANNER_UUID, '9a7c4e20-7040-4d3b-8f1a-04f901e90001')
        self.assertIn('<txt-record>uuid=SCANNER_UUID</txt-record>', service)
        self.assertIn('<txt-record>note=TYFZA1</txt-record>', service)
        self.assertIn('<txt-record>adminurl=http://LAN_ADDRESS:8632/scan.html</txt-record>', service)
        self.assertNotIn('%h.local', service)
        root = ET.fromstring(scan.capabilities())
        self.assertEqual([x.text for x in root.iter() if local(x.tag) == 'UUID'], [scan.SCANNER_UUID])
        self.assertIn('<scan:UUID>' + scan.SCANNER_UUID + '</scan:UUID>', scan.capabilities().decode())
        text = scan.capabilities('192.168.8.1').decode()
        for part in ['<pwg:MakeAndModel>Brother DCP-7040</pwg:MakeAndModel>',
                     '<pwg:SerialNumber>TYFZA1-DCP7040</pwg:SerialNumber>',
                     '<scan:Manufacturer>Brother</scan:Manufacturer>',
                     '<scan:AdminURI>http://192.168.8.1:8632/scan.html</scan:AdminURI>']:
            self.assertIn(part, text)
        self.assertNotIn('AdminURI', scan.capabilities().decode())
        intents = [x.text for x in ET.fromstring(text).iter() if local(x.tag) == 'Intent']
        self.assertEqual(intents[:4], ['Document', 'TextAndGraphic', 'Photo', 'Preview'])
        for bad in ('txt', 'zip'):
            with self.assertRaises(ValueError):
                scan.validate(dict(format=bad))

    def test_preview_intent(self):
        def parse(intent, dpi=None, source='Platen'):
            res = '' if dpi is None else f'<XResolution>{dpi}</XResolution><YResolution>{dpi}</YResolution>'
            return scan.parse_escl(
                f'<ScanSettings><InputSource>{source}</InputSource><Intent>{intent}</Intent>{res}</ScanSettings>'.encode()
            )
        self.assertEqual(parse('Preview')['dpi'], 150)
        self.assertEqual(parse('Preview', 100)['dpi'], 100)
        self.assertEqual(parse('Preview', 150, 'Feeder')['pages'], 1)
        for too_high in (200, 300, 600):
            with self.subTest(too_high=too_high), self.assertRaises(ValueError):
                parse('Preview', too_high)
        self.assertEqual(parse('Document')['dpi'], 300)
        self.assertEqual(parse('Photo', 600)['dpi'], 600)
        self.assertEqual(parse('TextAndGraphic', 200)['dpi'], 200)
        for bad in ('Bogus', 'preview', 'Object'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse(bad)

    def test_pdf_waits_then_single_document(self):
        gate = threading.Event()
        def capture(job, device):
            job.state = 'processing'
            gate.wait(3)
            (job.folder / 'scan.pdf').write_bytes(b'%PDF-atomic')
            job.count = 1
            with job.cond:
                job.ready_pages = 1
                job.pdf_ready = True
                job.state = 'ready'
                job.done.set()
                job.cond.notify_all()
        call = self.serve()
        with patch.object(scan.Job, 'acquire', capture):
            url = self.escl_job(call, 'application/pdf', 'Platen')
            job = self.scanner.active
            job.wait_timeout = 0.05
            code, body, response = call('GET', url + '/NextDocument')
            self.assertEqual((code, response.getheader('Retry-After')), (503, '1'))
            info = job_info(call('GET', '/eSCL/ScannerStatus')[1])
            # P2-05: PDF 未就绪时 ImagesToTransfer 必须为 0，不能虚报可取
            self.assertEqual((info['ImagesCompleted'], info['ImagesToTransfer']), ('0', '0'))
            self.assertEqual(info['JobStateReason'], 'JobScanning')
            self.assertEqual(info['JobUuid'], job.key)
            gate.set()
            self.assertTrue(job.done.wait(2))
            info = job_info(call('GET', '/eSCL/ScannerStatus')[1])
            self.assertEqual((info['ImagesCompleted'], info['ImagesToTransfer']), ('0', '1'))
            code, body, response = call('GET', url + '/NextDocument')
            self.assertEqual((code, body, response.getheader('Content-Type')), (200, b'%PDF-atomic', 'application/pdf'))
            self.assertEqual(call('GET', url + '/NextDocument')[0], 404)
            info = job_info(call('GET', '/eSCL/ScannerStatus')[1])
            self.assertEqual((info['ImagesCompleted'], info['ImagesToTransfer'], info['JobState']), ('1', '0', 'Completed'))
            self.assertEqual(info['JobStateReason'], 'JobCompletedSuccessfully')

    def test_image_progressive_delivery(self):
        for fmt, ext in [('image/jpeg', 'jpg'), ('image/png', 'png')]:
            with self.subTest(fmt=fmt):
                first, gate = threading.Event(), threading.Event()
                def capture(job, device):
                    job.state, job.count = 'processing', 2
                    (job.folder / f'page-001.{ext}').write_bytes(b'page-one')
                    with job.cond:
                        job.ready_pages = 1
                        job.cond.notify_all()
                    first.set()
                    gate.wait(3)
                    (job.folder / f'page-002.{ext}').write_bytes(b'page-two')
                    (job.folder / 'scan.pdf').write_bytes(b'%PDF')
                    with job.cond:
                        job.ready_pages = 2
                        job.pdf_ready = True
                        job.state = 'ready'
                        job.done.set()
                        job.cond.notify_all()
                call = self.serve()
                with patch.object(scan.Job, 'acquire', capture):
                    url = self.escl_job(call, fmt)
                    job = self.scanner.active
                    job.wait_timeout = 0.05
                    self.assertTrue(first.wait(2))
                    info = job_info(call('GET', '/eSCL/ScannerStatus')[1])
                    # P2-05: 仅第 1 页就绪时 ImagesToTransfer=1，不提前暴露未就绪的第 2 页
                    self.assertEqual((info['ImagesCompleted'], info['ImagesToTransfer']), ('0', '1'))
                    self.assertEqual(info['JobStateReason'], 'JobScanning')
                    code, body, _ = call('GET', url + '/NextDocument')
                    self.assertEqual((code, body), (200, b'page-one'))
                    self.assertFalse(job.done.is_set())
                    code, _, response = call('GET', url + '/NextDocument')
                    self.assertEqual((code, response.getheader('Retry-After')), (503, '1'))
                    info = job_info(call('GET', '/eSCL/ScannerStatus')[1])
                    self.assertEqual((info['ImagesCompleted'], info['ImagesToTransfer']), ('1', '0'))
                    gate.set()
                    self.assertTrue(job.done.wait(2))
                    code, body, response = call('GET', url + '/NextDocument')
                    self.assertEqual((code, body, response.getheader('Content-Type')), (200, b'page-two', fmt))
                    self.assertEqual(call('GET', url + '/NextDocument')[0], 404)
                    info = job_info(call('GET', '/eSCL/ScannerStatus')[1])
                    self.assertEqual((info['ImagesCompleted'], info['ImagesToTransfer']), ('2', '0'))
                    self.assertEqual(info['JobStateReason'], 'JobCompletedSuccessfully')
                    self.assertEqual(call('DELETE', url)[0], 200)

    def test_adf_errors(self):
        self.scanner.device = 'brother:bus1;dev1'
        for code, reason in [(7, 'AdfEmpty'), (6, 'AdfJam'), (9, 'JobAborted')]:
            for fmt in ('application/pdf', 'image/jpeg'):
                with self.subTest(code=code, fmt=fmt), patch.object(scan, 'command', return_value=['sh', '-c', f'exit {code}']), \
                        patch.object(scan.sys, 'stderr'):
                    call = self.serve()
                    url = self.escl_job(call, fmt)
                    job = self.scanner.active
                    self.assertTrue(job.done.wait(5))
                    self.assertEqual((job.state, job.error_reason), ('failed', reason))
                    info = job_info(call('GET', '/eSCL/ScannerStatus')[1])
                    self.assertEqual((info['JobState'], info['JobStateReason'], info['ImagesToTransfer']), ('Aborted', reason, '0'))
                    status, body, _ = call('GET', url + '/NextDocument')
                    self.assertEqual(status, 409)
                    self.assertEqual(json.loads(body)['error'], scan.ERRORS.get(code, '扫描失败，请检查原稿和驱动'))
                    self.assertEqual(call('DELETE', url)[0], 200)

    def test_cancel_reason(self):
        def wait_cancel(job, device):
            try:
                while True:
                    job.check()
                    time.sleep(0.01)
            except scan.ScanError as exc:
                job.state, job.error_reason = 'canceled', 'JobCanceledByUser'
                job.message = str(exc)
            finally:
                job.done.set()
        call = self.serve()
        with patch.object(scan.Job, 'acquire', wait_cancel):
            url = self.escl_job(call, 'image/jpeg')
            job = self.scanner.active
            self.assertEqual(call('DELETE', url)[0], 200)
            self.assertTrue(job.done.wait(2))
            info = job_info(call('GET', '/eSCL/ScannerStatus')[1])
            self.assertEqual((info['JobState'], info['JobStateReason']), ('Canceled', 'JobCanceledByUser'))
            self.assertEqual(call('GET', url + '/NextDocument')[0], 409)

    def ready_job(self, call, **opts):
        def capture(job, device):
            for i in range(1, job.count_hint + 1):
                (job.folder / f'page-{i:03d}.{job.ext}').write_bytes(b'img%d' % i)
            (job.folder / 'scan.pdf').write_bytes(b'%PDF-synthetic')
            if job.ocr:
                (job.folder / 'scan.txt').write_bytes('识别文字\n'.encode())
            job.count = job.ready_pages = job.count_hint
            job.pdf_ready = True
            job.state = 'ready'
            job.done.set()
        with patch.object(scan.Job, 'acquire', capture):
            code, body, _ = call('POST', '/api/scan', json.dumps(opts).encode())
            self.assertEqual(code, 202)
        job = self.scanner.active
        return job, '/api/scan/' + json.loads(body)['id']

    def prepare(self, pages, ocr, **opts):
        original = scan.Job.__init__
        def init(job, *args):
            original(job, *args)
            job.count_hint, job.ext, job.ocr = pages, 'jpg' if job.opts['format'] == 'jpg' else 'png', ocr
        return patch.object(scan.Job, '__init__', init)

    def test_copy_count(self):
        call = self.serve()
        with self.prepare(1, False):
            job, path = self.ready_job(call)
            self.assertTrue(job.done.wait(2))
        done = subprocess.CompletedProcess([], 0, stdout='request id is brother-1', stderr='')
        with patch.object(scan.subprocess, 'run', return_value=done) as run:
            for body, expected in [(b'{"copies": 3}', '3'), (b'{}', '1'), (b'', '1'), (b'{"copies": 99}', '99')]:
                with self.subTest(body=body):
                    code, _, _ = call('POST', path + '/copy', body)
                    self.assertEqual(code, 202)
                    args = run.call_args[0][0]
                    self.assertEqual(args[:7], ['lp', '-h', '127.0.0.1:8631', '-d', 'brother', '-n', expected])
                    self.assertEqual(args[7], str(job.folder / 'scan.pdf'))
            run.reset_mock()
            for bad in [b'{"copies": 0}', b'{"copies": 100}', b'{"copies": true}', b'{"copies": "2"}',
                        b'{"copies": 2.0}', b'{"copies": 1, "x": 1}', b'{"x": 1}', b'[]', b'not json']:
                with self.subTest(bad=bad):
                    self.assertEqual(call('POST', path + '/copy', bad)[0], 400)
            run.assert_not_called()

    def test_zip_export(self):
        call = self.serve()
        for pages, fmt, ocr, ext in [(1, 'pdf', False, 'png'), (3, 'jpg', True, 'jpg'), (2, 'png', True, 'png')]:
            with self.subTest(pages=pages, fmt=fmt), self.prepare(pages, ocr):
                source = dict(source='Feeder', pages=pages) if pages > 1 else {}
                job, path = self.ready_job(call, format=fmt, **source)
                self.assertTrue(job.done.wait(2))
                code, body, response = call('GET', path + '/scan.zip')
                self.assertEqual(code, 200)
                self.assertEqual(response.getheader('Content-Type'), 'application/zip')
                self.assertIn('scan.zip', response.getheader('Content-Disposition'))
                with zipfile.ZipFile(io.BytesIO(body)) as archive:
                    expected = [f'page-{i:03d}.{ext}' for i in range(1, pages + 1)] + (['scan.txt'] if ocr else [])
                    self.assertEqual(archive.namelist(), expected)
                    self.assertEqual(archive.read(f'page-001.{ext}'), b'img1')
                    self.assertEqual({x.compress_type for x in archive.infolist()}, {zipfile.ZIP_STORED})
                    if ocr:
                        self.assertEqual(archive.read('scan.txt').decode(), '识别文字\n')
                self.assertEqual(call('GET', path + '/scan.zip')[1], body)
                self.assertFalse(list(job.folder.glob('.*.part')))
                self.assertEqual(call('POST', path + '/delete', b'{}')[0], 200)

    def test_render_is_atomic(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest('Pillow is unavailable')
        page = self.path / 'page-001.png'
        Image.new('RGB', (64, 80), 'white').save(page)
        scan.render(page, 150, True)
        for suffix in ('.pdf', '.jpg', '.preview.jpg'):
            self.assertTrue(page.with_suffix(suffix).stat().st_size)
        self.assertEqual(sorted(x.name for x in self.path.glob('.*.part')), [])
        self.assertTrue(page.with_suffix('.pdf').read_bytes().startswith(b'%PDF'))
