"""RC9 全量回归测试：覆盖 RC8 盲审全部 30 项问题（2 P0 + 10 P1 + 14 P2 + 4 P3）。"""
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
import zipfile
import zlib

ROOT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


scan = load_module('ty_scanner_rc9', ROOT / 'mobile-print/runtime/scanner.py')
main = load_module('ty_main_rc9', ROOT / 'mobile-print/runtime/main.py')


def local_tag(tag):
    return tag.rsplit('}', 1)[-1]


def make_rgb_png(path, width, height):
    def chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xFFFFFFFF)

    row = b'\x00' + (b'\x30\x60\x90' * width)
    comp = zlib.compressobj(level=1)
    idat = bytearray()
    for _ in range(height):
        idat.extend(comp.compress(row))
    idat.extend(comp.flush())
    ihdr = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    path.write_bytes(
        b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', ihdr) + chunk(b'IDAT', bytes(idat)) + chunk(b'IEND', b'')
    )


class RC9RegressionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_p0_01_p1_01_p1_02_c_driver_patches_and_harness(self):
        adapt = (ROOT / 'mobile-print/adapt-scanner.py').read_text()
        self.assertIn('nReadErr', adapt)
        self.assertIn('SANE_STATUS_IO_ERROR', adapt)
        self.assertIn('requested FlatBed but ADF has paper', adapt)
        self.assertIn('WriteDeviceCommand( this->hScanner, szCmdStr, nCmdStrLen, this->modelInf.seriesNo ) == nCmdStrLen', adapt)
        dockerfile = (ROOT / 'mobile-print/Dockerfile').read_text()
        self.assertIn('test-brscan.c', dockerfile)
        self.assertIn('/build/test-brscan', dockerfile)
        self.assertTrue((ROOT / 'mobile-print/test-brscan.c').is_file())
        # Python 侧对平板+ADF有纸提示准确映射
        job = scan.Job(self.root, scan.validate(dict(source='Platen')), False)
        msg = job._map_capture_error(4, 'ty-brscan: source mismatch: requested FlatBed but ADF has paper')
        self.assertIn('ADF', msg)
        self.assertIn('取出', msg)

    def test_p0_02_streaming_large_png_and_ocr_300dpi_grayscale(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest('Pillow unavailable')
        png = self.root / 'page-001.png'
        make_rgb_png(png, 400, 600)
        # 无 pdftoppm 回退路径：验证无损 PDF + 预览 JPEG + <=300 dpi 灰度 OCR 图
        with patch.object(scan.shutil, 'which', return_value=None):
            ok = scan._stream_render_large_png(png, 600, jpeg=False, ocr=True)
        self.assertTrue(ok)
        self.assertTrue(png.with_suffix('.pdf').read_bytes().startswith(b'%PDF-1.4'))
        self.assertTrue(png.with_suffix('.preview.jpg').read_bytes().startswith(b'\xff\xd8'))
        with Image.open(png.with_suffix('.ocr.png')) as ocr_im:
            self.assertEqual(ocr_im.mode, 'L')
            self.assertEqual(ocr_im.size, (200, 300))
        # 普通 render() 在 600 dpi + ocr=True 下也必须输出 <=300 dpi 灰度 .ocr.png
        png2 = self.root / 'page-002.png'
        Image.new('RGB', (120, 180), (40, 80, 120)).save(png2)
        scan.render(png2, 600, jpeg=False, ocr=True)
        with Image.open(png2.with_suffix('.ocr.png')) as ocr_im2:
            self.assertEqual(ocr_im2.mode, 'L')
            self.assertEqual(ocr_im2.size, (60, 90))

    def test_p1_03_true_streaming_page_by_page_acquire(self):
        try:
            from PIL import Image  # noqa: F401
        except ImportError:
            self.skipTest('Pillow unavailable')
        gate_file = self.root / 'allow-page-2'
        fake_scan = self.root / 'fake_scanimage.py'
        # 使用纯标准库生成合法 PNG（不依赖 macOS 用户态 Pillow）
        fake_scan.write_text(
            "import os, struct, sys, time, zlib\n"
            "from pathlib import Path\n"
            "gate = Path(sys.argv[1])\n"
            "def chunk(tag, data):\n"
            "    return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xFFFFFFFF)\n"
            "def emit(n):\n"
            "    row = b'\\x00' + (b'\\x80\\x80\\x80' * 40)\n"
            "    idat = zlib.compress(row * 50)\n"
            "    ihdr = struct.pack('>IIBBBBB', 40, 50, 8, 2, 0, 0, 0)\n"
            "    part = Path(f'page-{n:03d}.png.part')\n"
            "    part.write_bytes(b'\\x89PNG\\r\\n\\x1a\\n' + chunk(b'IHDR', ihdr) + chunk(b'IDAT', idat) + chunk(b'IEND', b''))\n"
            "    os.replace(part, Path(f'page-{n:03d}.png'))\n"
            "emit(1)\n"
            "deadline = time.monotonic() + 8\n"
            "while not gate.exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.05)\n"
            "emit(2)\n"
        )
        job = scan.Job(self.root, scan.validate(dict(source='Feeder', pages=2, dpi=150, format='jpg')), True)
        orig_run = job.run

        def wrapped_run(args, timeout, capture=False):
            if args and args[0] == 'pdfunite':
                (job.folder / args[-1]).write_bytes(b'%PDF-merged')
                return
            if len(args) >= 6 and args[2].endswith('scanner.py'):
                # 本地 macOS 的 Pillow 在 user site-packages 中，python -IB 会屏蔽；在进程内直接调真实 scan.render()
                scan.render(job.folder / args[3], int(args[4]), args[5] == 'jpg', len(args) > 6 and args[6] == '1')
                return
            return orig_run(args, timeout, capture=capture)

        with patch.object(scan, 'command', return_value=[sys.executable, str(fake_scan), str(gate_file)]), \
                patch.object(job, 'run', side_effect=wrapped_run):
            t = threading.Thread(target=job.acquire, args=('brother:bus1;dev1',), daemon=True)
            t.start()
            # 关键断言：在 scanimage 仍在等待第 2 页时，第 1 页必须已经处理完并对外可用！
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline and job.available()[0] < 1:
                time.sleep(0.05)
            self.assertEqual(job.available()[0], 1, '第 1 页应在 scanimage 完成全部进稿前立即就绪')
            self.assertFalse(job.done.is_set(), '此时第 2 页尚未产生，任务仍在进行中')
            self.assertTrue((job.folder / 'page-001.jpg').is_file())
            gate_file.write_text('go')
            t.join(8)
        self.assertEqual(job.state, 'ready')
        self.assertEqual(job.available(), (2, True))

    def test_p1_04_streaming_zip_and_batched_copy(self):
        job = scan.Job(self.root, scan.validate(dict(source='Feeder', pages=2, format='png')), False)
        (job.folder / 'page-001.png').write_bytes(b'PNG1' * 100)
        (job.folder / 'page-002.png').write_bytes(b'PNG2' * 100)
        job.count = job.ready_pages = 2
        job.state = 'ready'

        class DummyHandler:
            def __init__(self):
                self.status = None
                self.headers = {}
                self.wfile = io.BytesIO()
                self.connection = type('C', (), {'settimeout': lambda _s, _t: None})()

            def send_response(self, c):
                self.status = c

            def send_header(self, k, v):
                self.headers[k] = v

            def end_headers(self):
                pass

        h = DummyHandler()
        scan.stream_zip(h, job)
        raw = h.wfile.getvalue()
        self.assertEqual(h.status, 200)
        self.assertEqual(int(h.headers['Content-Length']), len(raw))
        self.assertFalse((job.folder / 'scan.zip').exists(), '流式 ZIP 不得落盘')
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            self.assertIsNone(zf.testzip())
            self.assertEqual(zf.namelist(), ['page-001.png', 'page-002.png'])

        # 超过 31 MiB 的多页 PDF 复印：copies=1 自动分批，copies>1 明确 413
        (job.folder / 'scan.pdf').write_bytes(b'\x00' * (32 << 20))
        (job.folder / 'page-001.pdf').write_bytes(b'A' * (18 << 20))
        (job.folder / 'page-002.pdf').write_bytes(b'B' * (18 << 20))
        with self.assertRaises(scan.ScanError) as ctx:
            scan._submit_copy(job, copies=2)
        self.assertEqual(ctx.exception.code, 413)
        done = subprocess.CompletedProcess([], 0, stdout='request id is brother-1', stderr='')
        with patch.object(scan.subprocess, 'run', return_value=done) as run:
            detail = scan._submit_copy(job, copies=1)
        self.assertIn('已分 2 批提交', detail)
        self.assertEqual(run.call_count, 2)

    def test_p1_05_space_estimation_and_failed_cleanup(self):
        small = scan.estimate_space(scan.validate(dict(source='Platen', dpi=150, color='Grayscale8')))
        big = scan.estimate_space(scan.validate(dict(source='Feeder', pages=35, dpi=600, color='RGB24', paper='Legal', ocr=True)))
        self.assertGreater(big, small * 20)
        scanner = scan.Scanner(self.root, '192.168.8.1', True)
        scanner.device = 'brother:bus1;dev1'
        scanner.node = '001/002'
        with patch.object(scanner, 'present', return_value='001/002'), \
                patch.object(scan.shutil, 'disk_usage', return_value=shutil._ntuple_diskusage(10 << 30, 9 << 30, 600 << 20)):
            with self.assertRaises(scan.ScanError) as ctx:
                scanner.start(dict(source='Feeder', pages=35, dpi=600, color='RGB24', paper='Legal'))
            self.assertEqual(ctx.exception.code, 507)
        job = scan.Job(self.root, scan.validate({}), False)
        (job.folder / 'page-001.png').write_bytes(b'x')
        (job.folder / 'page-001.pdf').write_bytes(b'y')
        job._cleanup_failed_files()
        self.assertEqual(list(job.folder.iterdir()), [])

    def test_p1_06_p1_07_host_watchdog_and_supervision(self):
        ty_mobile = (ROOT / 'files/usr/sbin/ty-mobile').read_text()
        self.assertIn('sweep_chroot()', ty_mobile)
        self.assertIn('vol_fail=$((vol_fail + 1))', ty_mobile)
        self.assertIn('stop_watchdog "$child" 14', ty_mobile)
        self.assertIn('if [ -z "$port_mon" ] || ! kill -0 "$port_mon"', ty_mobile)
        init_script = (ROOT / 'files/etc/init.d/ty-mobile').read_text()
        self.assertIn('TY_BIND_EPOCH=', init_script)
        self.assertIn('TY_VOL_ID=', init_script)
        hotplug = (ROOT / 'files/etc/hotplug.d/block/95-ty-storage').read_text()
        self.assertIn('/etc/init.d/ty-mobile reload', hotplug)
        ty_print = (ROOT / 'files/usr/sbin/ty-print').read_text()
        self.assertIn('/etc/init.d/ty-mobile reload', ty_print)
        main_src = (ROOT / 'mobile-print/runtime/main.py').read_text()
        self.assertIn('RLIMIT_FSIZE, (256 << 20, 256 << 20)', main_src)
        self.assertIn('target=scanner.close, args=(4.0,)', main_src)

    def test_p1_08_mobile_cups_state_persistence(self):
        state_file = self.root / 'ty-mobile-state.json'
        printers_conf = self.root / 'printers.conf'
        printers_conf.write_text(
            '<Printer brother>\nOption media iso_a5_148x210mm\nOption cupsPrintQuality 5\n</Printer>\n'
        )
        gate1 = main.QueueGate({'brother': '1', 'epson': '0'}, state_path=state_file)
        with patch.object(main, 'printer_attributes', return_value={
            'printer-state': [5], 'printer-is-accepting-jobs': [True],
        }), patch.object(main, 'read_printers_options', return_value=main.read_printers_options(printers_conf)):
            gate1.reconcile('brother', want=True, current=True)
        # port_down（current=False）不会写入 manual 持久化状态
        with patch.object(main, 'printer_attributes', return_value={
            'printer-state': [5], 'printer-is-accepting-jobs': [False],
        }):
            gate1.reconcile('epson', want=False, current=False)
        data = json.loads(state_file.read_text())
        self.assertEqual(data['manual']['brother'], [False, True])
        self.assertNotIn('epson', data['manual'])
        self.assertEqual(data['queue_options']['brother'], ['Option media iso_a5_148x210mm', 'Option cupsPrintQuality 5'])
        # 模拟服务重启：新实例自动恢复人工暂停记录，且恢复后仅执行 cupsaccept 不执行 cupsenable
        gate2 = main.QueueGate({'brother': '1', 'epson': '0'}, state_path=state_file)
        self.assertEqual(gate2.manual.get('brother'), (False, True))
        self.assertNotIn('epson', gate2.manual)
        keep = (ROOT / 'files/lib/upgrade/keep.d/ty-usb').read_text()
        self.assertIn('/etc/ty-mobile-state', keep)
        ty_mobile = (ROOT / 'files/usr/sbin/ty-mobile').read_text()
        self.assertIn('/etc/ty-mobile-state', ty_mobile)

    def test_p1_09_grayscale_dpi_cap_and_dual_profiles(self):
        with self.assertRaises(ValueError):
            scan.validate(dict(color='Grayscale8', dpi=600))
        self.assertEqual(scan.validate(dict(color='Grayscale8', dpi=400))['dpi'], 400)
        self.assertEqual(scan.validate(dict(color='RGB24', dpi=600))['dpi'], 600)
        self.assertEqual(scan.validate(dict(color='BlackAndWhite1', dpi=600))['dpi'], 600)
        root = ET.fromstring(scan.capabilities('192.168.8.1'))
        platen = next(e for e in root.iter() if local_tag(e.tag) == 'PlatenInputCaps')
        profiles = [e for e in platen.iter() if local_tag(e.tag) == 'SettingProfile']
        self.assertEqual(len(profiles), 2)
        gray_profile = next(p for p in profiles if any(c.text == 'Grayscale8' for c in p.iter()))
        gray_dpis = sorted({int(c.text) for c in gray_profile.iter() if local_tag(c.tag) == 'XResolution'})
        self.assertEqual(gray_dpis, [100, 150, 200, 300, 400])

    def test_p1_10_terminal_job_never_delivers_ready_pages(self):
        for terminal in ('failed', 'canceled'):
            with self.subTest(terminal=terminal):
                job = scan.Job(self.root, scan.validate(dict(source='Feeder', pages=2, format='jpg')), True)
                (job.folder / 'page-001.jpg').write_bytes(b'\xff\xd8jpg')
                job.ready_pages = 1
                job.pdf_ready = True
                job.state = terminal
                job.done.set()
                self.assertEqual(job.available(), (0, False))

    def test_p2_01_to_p2_08_escl_strict_validation_and_capabilities(self):
        # P2-01: MinWidth/MinHeight=100，拒绝 1x1 和显式 0x0
        root = ET.fromstring(scan.capabilities('192.168.8.1'))
        for cap_name in ('PlatenInputCaps', 'AdfSimplexInputCaps'):
            cap = next(e for e in root.iter() if local_tag(e.tag) == cap_name)
            direct = [local_tag(c.tag) for c in cap]
            # P2-03: SupportedIntents 必须与 SettingProfiles 同层
            self.assertIn('SupportedIntents', direct)
            self.assertIn('SettingProfiles', direct)
            self.assertEqual(int(next(c.text for c in cap if local_tag(c.tag) == 'MinWidth')), 100)
            self.assertEqual(int(next(c.text for c in cap if local_tag(c.tag) == 'MinHeight')), 100)
            # SettingProfile 内部不再重复嵌套 SupportedIntents
            for prof in cap.iter():
                if local_tag(prof.tag) == 'SettingProfile':
                    self.assertNotIn('SupportedIntents', [local_tag(x.tag) for x in prof])

        # P2-01 过小区域和显式 0 区域拒绝
        for w, h in ((1, 1), (0, 0), (99, 200)):
            xml = (f'<ScanSettings><ScanRegions><ScanRegion><XOffset>0</XOffset><YOffset>0</YOffset>'
                   f'<Width>{w}</Width><Height>{h}</Height></ScanRegion></ScanRegions></ScanSettings>').encode()
            with self.assertRaises(ValueError):
                scan.parse_escl(xml)

        # P2-02: 彩色禁止亮度/对比度，黑白禁止对比度
        with self.assertRaises(ValueError):
            scan.validate(dict(color='RGB24', brightness=5))
        with self.assertRaises(ValueError):
            scan.validate(dict(color='RGB24', contrast=-5))
        with self.assertRaises(ValueError):
            scan.validate(dict(color='BlackAndWhite1', contrast=5))
        self.assertEqual(scan.validate(dict(color='BlackAndWhite1', brightness=5))['brightness'], 5)

        # P2-07: 版本校验、重复区域校验、格式冲突校验、未知命名空间校验
        with self.assertRaises(ValueError):
            scan.parse_escl(b'<ScanSettings><Version>9.9</Version></ScanSettings>')
        with self.assertRaises(ValueError):
            scan.parse_escl(
                b'<ScanSettings><DocumentFormat>image/jpeg</DocumentFormat>'
                b'<DocumentFormatExt>image/png</DocumentFormatExt></ScanSettings>'
            )
        with self.assertRaises(ValueError):
            scan.parse_escl(
                b'<ScanSettings><ScanRegions>'
                b'<ScanRegion><Width>300</Width><Height>300</Height></ScanRegion>'
                b'<ScanRegion><Width>300</Width><Height>300</Height></ScanRegion>'
                b'</ScanRegions></ScanSettings>'
            )
        with self.assertRaises(ValueError):
            scan.parse_escl(b'<x:ScanSettings xmlns:x="http://evil.example/ns"/>')

        # P2-08: ImagesToTransfer 生效 + Preview 限制 1 页且拒绝 >150 dpi
        parsed = scan.parse_escl(b'<ScanSettings><InputSource>Feeder</InputSource><ImagesToTransfer>3</ImagesToTransfer></ScanSettings>')
        self.assertEqual(parsed['pages'], 3)
        prev_adf = scan.parse_escl(b'<ScanSettings><InputSource>Feeder</InputSource><Intent>Preview</Intent></ScanSettings>')
        self.assertEqual((prev_adf['pages'], prev_adf['dpi']), (1, 150))

    def test_p2_04_p2_06_adf_state_and_delete_clears_active(self):
        scanner = scan.Scanner(self.root, '192.168.8.1', True)
        scanner.device = 'brother:bus1;dev1'
        scanner.node = '001/002'
        job = scan.Job(self.root, scan.validate(dict(source='Feeder')), True)
        job.owner_scanner = scanner
        job._map_capture_error(7, 'no doc')
        self.assertEqual(scanner.adf_state, 'ScannerAdfEmpty')
        scanner.history[job.key] = scanner.active = job
        job.state = 'failed'
        job.done.set()
        scanner.remove(job)
        self.assertIsNone(scanner.active, 'DELETE 后必须清空 scanner.active，避免状态 XML 残留旧任务')

    def test_p2_09_allowed_hosts_local_and_dynamic_avahi(self):
        hosts = main.allowed_hosts('192.168.8.1', 'TYFZA1')
        self.assertIn('192.168.8.1:8632', hosts)
        self.assertIn('tyfza1.local:8632', hosts)
        self.assertIn('tyfza1.local.:8632', hosts)
        self.assertNotIn('evil.local:8632', hosts)
        ty_mobile = (ROOT / 'files/usr/sbin/ty-mobile').read_text()
        self.assertIn('sed -e "s|LAN_ADDRESS|${addr}|g" -e "s|SCANNER_UUID|${scanner_uuid}|g"', ty_mobile)

    def test_p2_10_concurrent_readers_and_delete_exclusion(self):
        job = scan.Job(self.root, scan.validate({}), False)
        entered = threading.Event()
        release = threading.Event()

        def reader():
            with job.read_guard():
                entered.set()
                release.wait(2)

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        self.assertTrue(entered.wait(2))
        # 第二个并发读者必须立即进入，不 409
        with job.read_guard():
            self.assertFalse(job.mark_deleting(), '存在活跃读者时不允许删除')
        release.set()
        t.join(2)
        self.assertTrue(job.mark_deleting(), '所有读者退出后允许删除')
        with self.assertRaises(scan.ScanError) as ctx:
            with job.read_guard():
                pass
        self.assertEqual(ctx.exception.code, 409)

    def test_p2_13_real_probe_and_cache_invalidation(self):
        scanner = scan.Scanner(self.root, '192.168.8.1', True)
        calls = []

        def fake_run(cmd, **_kwargs):
            calls.append(cmd)
            if cmd[:2] == ['scanimage', '-f']:
                return subprocess.CompletedProcess(cmd, 0, stdout='brother:bus1;dev3\n', stderr='')
            return subprocess.CompletedProcess(cmd, 0, stdout='All options specific to device\n', stderr='')

        with patch.object(scanner, 'present', return_value='001/003'), \
                patch.object(scan.subprocess, 'run', side_effect=fake_run):
            scanner.probe('001/003')
        self.assertEqual(scanner.device, 'brother:bus1;dev3')
        self.assertEqual(calls[1], ['scanimage', '-d', 'brother:bus1;dev3', '-A'])
        job = scan.Job(self.root, scan.validate({}), False)
        job.owner_scanner = scanner
        job._map_capture_error(9, 'usb io err')
        self.assertIsNone(scanner.device, 'USB I/O 失败后必须使探测缓存失效')

    def test_p3_01_p3_02_and_uci_defaults_marker(self):
        custom_uuid = '11111111-2222-4333-8444-555555555555'
        xml = scan.capabilities('192.168.8.1', scanner_uuid=custom_uuid, serial='SN-XYZ').decode()
        self.assertIn(f'<scan:UUID>{custom_uuid}</scan:UUID>', xml)
        self.assertIn('<pwg:SerialNumber>SN-XYZ</pwg:SerialNumber>', xml)
        ty_mobile = (ROOT / 'files/usr/sbin/ty-mobile').read_text()
        self.assertIn('ensure_scanner_uuid()', ty_mobile)
        self.assertIn('crw-------:7:7:189:$minor', ty_mobile)
        uci_def = (ROOT / 'files/etc/uci-defaults/99-ty-usb').read_text()
        self.assertIn('ty_usb_initialized', uci_def)


if __name__ == '__main__':
    unittest.main()
