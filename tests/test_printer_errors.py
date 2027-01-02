"""上位机打印机报错承接与任务状态查询回归测试（纯离线合成数据）。"""
from email.message import Message
import http.client
import importlib.util
import io
import json
import os
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / 'mobile-print/runtime'
SPEC = importlib.util.spec_from_file_location('rc4_mobile', APP / 'main.py')
app = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(app)


def build_ipp_response(status_code, attrs):
    body = bytearray(struct.pack('>BBHIB', 2, 0, status_code, 1, 0x04))
    for tag, name, value in attrs:
        if tag in (0x21, 0x23):
            raw_val = struct.pack('>i', value)
        elif tag == 0x22:
            raw_val = b'\x01' if value else b'\x00'
        else:
            raw_val = value.encode('utf-8') if isinstance(value, str) else value
        body += app.ipp_attr(tag, name, raw_val)
    body += b'\x03'
    return bytes(body)


class PrinterErrorReportingTest(unittest.TestCase):
    def test_cupsd_preserves_job_history_metadata_only(self):
        cfg = (APP / 'cupsd.conf').read_text(encoding='utf-8')
        self.assertIn('PreserveJobHistory 120', cfg)
        self.assertIn('PreserveJobFiles No', cfg)
        # 局域网视为完全可信网络：移动 CUPS 不设认证、属主拦截或管理限制
        self.assertNotIn('AuthType', cfg)
        self.assertNotIn('Require user', cfg)
        self.assertNotIn('Deny from all', cfg)
        for header in ('<Location />', '<Location /admin>'):
            self.assertIn(header, cfg)
            block = cfg.split(header, 1)[1].split('</', 1)[0]
            self.assertIn('Allow from localhost', block)
            self.assertIn('Allow from @IF(br-lan)', block)
        policy = cfg.split('<Policy default>', 1)[1]
        self.assertIn('<Limit All>', policy)
        self.assertIn('Order deny,allow', policy)

    def test_ipp_parse_multivalue_and_bounds(self):
        raw = build_ipp_response(0x0000, [
            (0x23, 'printer-state', 5),
            (0x22, 'printer-is-accepting-jobs', True),
            (0x44, 'printer-state-reasons', 'media-empty-error'),
            (0x44, '', 'cover-open-error'),
            (0x41, 'printer-state-message', 'Out of paper'),
        ])
        st, attrs = app.parse_ipp(raw)
        self.assertEqual(st, 0)
        self.assertEqual(attrs['printer-state'], [5])
        self.assertEqual(attrs['printer-is-accepting-jobs'], [True])
        self.assertEqual(attrs['printer-state-reasons'], ['media-empty-error', 'cover-open-error'])
        self.assertEqual(attrs['printer-state-message'], ['Out of paper'])
        with self.assertRaises(ValueError):
            app.parse_ipp(b'\x02\x00')
        with self.assertRaises(ValueError):
            app.parse_ipp(b'\x02\x00\x00\x00\x00\x00\x00\x01\x44\x00\x99')
        # 缺少 0x03 结束标记
        with self.assertRaises(ValueError):
            app.parse_ipp(b'\x02\x00\x00\x00\x00\x00\x00\x01')
        # 非法版本或 request-id 不匹配
        with self.assertRaises(ValueError):
            app.parse_ipp(b'\x09\x00\x00\x00\x00\x00\x00\x01\x03')
        with self.assertRaises(ValueError):
            app.parse_ipp(raw, expected_req_id=99)

    def test_reason_info_and_log_sanitization(self):
        self.assertIsNone(app.reason_info('none'))
        self.assertEqual(app.reason_info('media-empty-error')[0:2], ('media-empty', '缺纸'))
        self.assertEqual(app.reason_info('media-empty-error')[3], 'error')
        self.assertEqual(app.reason_info('media-jam')[1], '卡纸')
        self.assertEqual(app.reason_info('cover-open-warning')[3], 'error')
        self.assertEqual(app.reason_info('toner-low-warning')[3], 'warn')
        self.assertEqual(app.reason_info('cups-filter-crashed-error')[1], '渲染崩溃')
        self.assertEqual(app.reason_info('document-format-error')[0:2], ('document-format-error', '格式错误'))
        self.assertEqual(app.reason_info('custom-hw-error')[3], 'error')
        self.assertIsNone(app.reason_info('unknown-info-flag'))

        raw_msg = (
            'user web-0123456789abcdef failed user=alice for user bob '
            'on /jobs/spool/secret.pdf and /opt/print/private.conf '
            'from 192.168.1.9:8631 and [fe80::1]:8631 title="合同.pdf"'
        )
        # 本版本按用户策略不做日志脱敏：完整保留原始可读诊断信息，仅清理控制字符
        clean = app.clean_detail(raw_msg, 400)
        for kept in ('secret.pdf', 'private.conf', '192.168.1.9', 'fe80::1',
                     'web-0123456789abcdef', 'alice', 'bob', '合同.pdf'):
            self.assertIn(kept, clean)
        self.assertNotIn('[user]', clean)
        self.assertNotIn('[path]', clean)
        self.assertNotIn('[ip]', clean)
        self.assertNotIn('[doc]', clean)
        self.assertEqual(app.clean_detail('line1\n\tline2\x07'), 'line1 line2')

    def test_port_listening_proc_net_tcp(self):
        with tempfile.TemporaryDirectory() as tmp:
            tcp = Path(tmp) / 'tcp'
            tcp.write_text(
                '  sl  local_address rem_address   st\n'
                '   0: 0100007F:238C 00000000:0000 0A\n'  # 9100 LISTEN on 127.0.0.1
                '   1: 00000000:238D 00000000:0000 01\n'  # 9101 ESTABLISHED (not LISTEN)
            )
            self.assertTrue(app.port_listening(9100, tcp_path=tcp))
            self.assertFalse(app.port_listening(9101, tcp_path=tcp))
            self.assertFalse(app.port_listening(9102, tcp_path=tcp))
            self.assertIsNone(app.port_listening(9100, tcp_path=Path(tmp) / 'missing', ports_path=Path(tmp) / 'missing.json'))

            # /proc/net/tcp 缺失时回退到宿主机原子写入的 ports.json，且过期时返回 None
            pjson = Path(tmp) / 'ports.json'
            pjson.write_text(json.dumps({'9100': True, '9101': False}))
            self.assertTrue(app.port_listening(9100, tcp_path=Path(tmp) / 'missing', ports_path=pjson))
            self.assertFalse(app.port_listening(9101, tcp_path=Path(tmp) / 'missing', ports_path=pjson))
            old_ts = app.time.time() - 60
            os.utime(pjson, (old_ts, old_ts))
            self.assertIsNone(app.port_listening(9100, tcp_path=Path(tmp) / 'missing', ports_path=pjson))

    def test_cups_log_watch_tracks_job_and_keeps_full_diagnostics(self):
        watch = app.CupsLogWatch(max_entries=4, ttl=120)
        watch.register_job(12, 'brother')
        sink = io.StringIO()
        stream = io.BytesIO(
            b'I [31/Dec/2026:07:30:00 +0800] Scheduler is running.\n'
            b'E [31/Dec/2026:07:30:01 +0800] [Job 12] Filter failed on /jobs/tmp/abc.pdf for user alice\n'
            b'E [31/Dec/2026:07:30:02 +0800] Unable to connect to printer epson\n'
        )
        watch.pump(stream, sink=sink)
        out = sink.getvalue()
        self.assertIn('Scheduler is running.', out)
        # 不做日志脱敏：stderr 与查询详情完整保留文档名、用户名与路径
        self.assertIn('abc.pdf', out)
        self.assertIn('alice', out)
        self.assertEqual(len(watch.entries), 2)
        jerr = watch.recent_for_job(12)
        self.assertIn('渲染失败', jerr['zh'])
        self.assertIn('abc.pdf', jerr['detail'])
        self.assertIn('alice', jerr['detail'])
        qerr = watch.recent_for_queue('brother')
        self.assertIn('渲染失败', qerr['zh'])
        eerr = watch.recent_for_queue('epson')
        self.assertIn('打印端口', eerr['zh'])

    def test_ready_gating_on_error_and_unknown_state(self):
        ok, info = app._build_printer_health(
            'brother', '1',
            {'printer-state': [3], 'printer-is-accepting-jobs': [True], 'printer-state-reasons': ['media-jam-error']},
            tcp_path='/missing', ports_path='/missing',
        )
        self.assertFalse(ok)
        self.assertFalse(info['ready'])
        self.assertEqual(info['severity'], 'error')

        ok2, info2 = app._build_printer_health(
            'brother', '1',
            {'printer-is-accepting-jobs': [True], 'printer-state-reasons': ['none']},
            tcp_path='/missing', ports_path='/missing',
        )
        self.assertFalse(ok2)
        self.assertEqual(info2['state'], 'unknown')
        self.assertFalse(info2['ready'])

        watch = app.CupsLogWatch()
        watch.ingest_line('E [31/Dec/2026:07:30:01 +0800] Filter failed on brother')
        ok3, info3 = app._build_printer_health(
            'brother', '1',
            {'printer-state': [3], 'printer-is-accepting-jobs': [True], 'printer-state-reasons': ['none']},
            logwatch=watch, tcp_path='/missing', ports_path='/missing',
        )
        # P1-01: 端口状态缺失/过期（link=unknown）时不得报告 ready
        self.assertFalse(ok3)
        self.assertEqual(info3['link'], 'unknown')
        self.assertEqual(info3['severity'], 'error')
        self.assertIn('链路状态未知', info3['summary'])

        with tempfile.TemporaryDirectory() as tmp:
            pjson = Path(tmp) / 'ports.json'
            pjson.write_text(json.dumps({'9101': True}))
            ok4, info4 = app._build_printer_health(
                'brother', '1',
                {'printer-state': [3], 'printer-is-accepting-jobs': [True], 'printer-state-reasons': ['none']},
                logwatch=watch, tcp_path='/missing', ports_path=pjson,
            )
            self.assertTrue(ok4)
            self.assertIn('近期报错', info4['message'])
            self.assertEqual(info4['severity'], 'warn')

            # 拒绝符号链接和未来时间戳（>5s）
            link_path = Path(tmp) / 'ports-link.json'
            link_path.symlink_to(pjson)
            self.assertIsNone(app.port_listening(9101, tcp_path='/missing', ports_path=link_path))
            fut_ts = app.time.time() + 60
            os.utime(pjson, (fut_ts, fut_ts))
            self.assertIsNone(app.port_listening(9101, tcp_path='/missing', ports_path=pjson))

    def test_rc6_strict_ipp_validation_and_sanitization_and_limits(self):
        # P2-05: 严格 bool / int 长度与值域校验
        bad_bool_val = b'\x02\x00\x00\x00\x00\x00\x00\x01\x04' + app.ipp_attr(0x22, 'printer-is-accepting-jobs', b'\x02') + b'\x03'
        bad_bool_len = b'\x02\x00\x00\x00\x00\x00\x00\x01\x04' + app.ipp_attr(0x22, 'printer-is-accepting-jobs', b'\x01\x00') + b'\x03'
        bad_int_len = b'\x02\x00\x00\x00\x00\x00\x00\x01\x04' + app.ipp_attr(0x23, 'printer-state', b'\x00\x03') + b'\x03'
        for bad in (bad_bool_val, bad_bool_len, bad_int_len):
            with self.assertRaises(ValueError):
                app.parse_ipp(bad)

        with tempfile.TemporaryDirectory() as tmp:
            pjson = Path(tmp) / 'ports.json'
            pjson.write_text(json.dumps({'9101': True}))
            for fake_acc in ('false', 1, None):
                ok, info = app._build_printer_health(
                    'brother', '1',
                    {'printer-state': [3], 'printer-is-accepting-jobs': [fake_acc], 'printer-state-reasons': ['none']},
                    tcp_path='/missing', ports_path=pjson,
                )
                self.assertFalse(ok)
                self.assertFalse(info['accepting'])

            # IPP 0x0300 不得视为成功
            with patch.object(app, 'ipp_call', return_value=(0x0300, {'printer-state': [3], 'printer-is-accepting-jobs': [True]})):
                ready, printers, _ = app.collect_health({'brother': '1'}, tcp_path='/missing', ports_path=pjson)
                self.assertEqual(ready, [])
                self.assertFalse(printers['brother']['ready'])

        rec = {'expires': app.time.monotonic() + 300, 'owner': 'u', 'job': 'brother-1', 'queue': 'brother', 'job_id': 1, 'terminal': None}
        with patch.object(app, 'ipp_call', return_value=(0x0300, {})):
            code, payload = app.query_job_status(rec, {'brother': '1'})
            self.assertEqual(code, 503)
            self.assertFalse(payload['done'])
        jinfo = app._build_job_status(rec, {'job-state': [True], 'job-impressions-completed': [True]})
        self.assertEqual(jinfo['state'], 'unknown')
        self.assertIsNone(jinfo['pages_done'])
        jinfo_neg = app._build_job_status(rec, {'job-state': [9], 'job-impressions-completed': [-1]})
        self.assertIsNone(jinfo_neg['pages_done'])

        # P2-06（按用户策略取消脱敏）：OOM 误报收紧、诊断原文保留、超长 Job ID 不抛异常
        self.assertEqual(app.translate_log_line('zoom factor changed'), '')
        self.assertEqual(app.translate_log_line('process killed by signal'), '')
        self.assertIn('内存不足', app.translate_log_line('oom-killer invoked'))
        self.assertIn('内存不足', app.translate_log_line('Cannot allocate memory'))
        raw = (
            'username alice job owned by "bob smith" from ::ffff:192.168.1.9%eth0 '
            'failed on "/jobs/my folder/a.pdf" and /tmp/dir with space/b.pdf for 2026.pdf'
        )
        clean = app.clean_detail(raw, 400)
        for kept in ('alice', 'bob smith', '192.168.1.9', 'my folder', 'a.pdf', 'dir with space', 'b.pdf', '2026.pdf'):
            self.assertIn(kept, clean)
        self.assertNotIn('[doc]', clean)
        watch = app.CupsLogWatch()
        watch.ingest_line('E [31/Dec/2026:07:30:01 +0800] [Job ' + '9' * 30 + '] filter failed')
        self.assertEqual(len(watch.entries), 1)
        self.assertIsNone(watch.entries[0]['job_id'])

        # P2-06 + P2-04: 超长 Content-Length 返回 413/400 不抛 ValueError；读后超截止时间返回 408 不调 lp
        def make_handler(length_val, body=b'%PDF-1.4\n', rfile=None):
            h = app.Handler.__new__(app.Handler)
            out = []
            h.reply = lambda code, payload, mime='application/json': out.append((code, payload))
            h.path = '/api/print/brother/1'
            msg = Message()
            msg['Host'] = '192.168.1.1:8632'
            msg['Origin'] = 'http://192.168.1.1:8632'
            msg['X-Print-Request'] = 'local'
            msg['Content-Type'] = 'application/pdf'
            msg['Content-Length'] = length_val
            h.headers = msg
            h.rfile = io.BytesIO(body) if rfile is None else rfile
            h.connection = type('C', (), {'settimeout': lambda self, _: None})()
            h.server = type('S', (), {'hosts': {'192.168.1.1:8632'}, 'queues': {'brother': '1'}, 'receipts': {}, 'logwatch': None})()
            return h, out

        h1, o1 = make_handler('9' * 25)
        h1.do_POST()
        self.assertEqual(o1[-1][0], 413)
        h2, o2 = make_handler('0' * 25)
        h2.do_POST()
        self.assertEqual(o2[-1][0], 400)

        # P2-03: 绝对截止时间——慢速逐字节读取在虚拟第 30 秒立即返回 408，绝不漂移
        clock = {'now': 0.0}

        class SlowReader:
            def __init__(self, data, step):
                self.data = data
                self.step = step
            def read1(self, _n):
                if not self.data:
                    return b''
                clock['now'] += self.step
                head, self.data = self.data[:1], self.data[1:]
                return head

        h3, o3 = make_handler('8', rfile=SlowReader(b'%PDF-1.4', 5.0))
        with patch.object(app.time, 'monotonic', side_effect=lambda: clock['now']), \
             patch.object(app.subprocess, 'run') as run_mock:
            h3.do_POST()
            run_mock.assert_not_called()
        self.assertEqual(o3[-1][0], 408)
        self.assertEqual(clock['now'], 30.0)

        # P2-03: 请求行/请求头绝对截止时间：每次底层 recv 前按剩余时间收缩超时
        class SlowSock:
            def __init__(self):
                self.timeouts = []
            def settimeout(self, value):
                self.timeouts.append(value)
            def recv_into(self, buf):
                clock['now'] += 4.0
                buf[0:1] = b'A'
                return 1

        clock['now'] = 0.0
        sock = SlowSock()
        reader = app.DeadlineReader(sock, 10.0)
        buf = io.BufferedReader(reader, 64)
        with patch.object(app.time, 'monotonic', side_effect=lambda: clock['now']):
            with self.assertRaises(app.socket.timeout):
                for _ in range(10):
                    buf.read1(64)
        self.assertEqual(sock.timeouts, [10.0, 6.0, 2.0])
        self.assertEqual(clock['now'], 12.0)
        buf.close()
        self.assertTrue(reader.closed)

        # P3-01: RFC 8010 有符号 32 位 IPP 整数：-1 不得显示为 4294967295
        signed = build_ipp_response(0x0000, [
            (0x21, 'job-impressions-completed', -1),
            (0x23, 'job-state', 9),
        ])
        status, attrs = app.parse_ipp(signed)
        self.assertEqual(status, 0)
        self.assertEqual(attrs['job-impressions-completed'], [-1])
        rec2 = {'expires': app.time.monotonic() + 300, 'owner': 'u', 'job': 'brother-1', 'queue': 'brother', 'job_id': 1, 'terminal': None}
        jinfo_signed = app._build_job_status(rec2, attrs)
        self.assertIsNone(jinfo_signed['pages_done'])
        self.assertEqual(jinfo_signed['state'], 'completed')
        self.assertNotIn('4294967295', jinfo_signed['message'])

        # P2-04: BoundedThreadingHTTPServer handle_error 不泄露客户端 IP
        srv = app.BoundedThreadingHTTPServer.__new__(app.BoundedThreadingHTTPServer)
        err_buf = io.StringIO()
        try:
            raise RuntimeError('boom')
        except RuntimeError:
            with patch.object(app.sys, 'stderr', err_buf):
                srv.handle_error(None, ('192.168.1.99', 54321))
        self.assertIn('RuntimeError', err_buf.getvalue())
        self.assertNotIn('192.168.1.99', err_buf.getvalue())

    def test_collect_health_and_port_down(self):
        watch = app.CupsLogWatch()
        with tempfile.TemporaryDirectory() as tmp:
            tcp = Path(tmp) / 'tcp'
            tcp.write_text(
                '  sl  local_address rem_address   st\n'
                '   0: 00000000:238D 00000000:0000 0A\n'  # 9101 (brother) LISTEN, 9100 (epson) DOWN
            )

            def fake_ipp(op_id, printer_name, **kwargs):
                if printer_name == 'brother':
                    return 0, {
                        'printer-state': [3],
                        'printer-is-accepting-jobs': [True],
                        'printer-state-reasons': ['toner-low-warning'],
                        'printer-state-message': [''],
                    }
                return 0, {
                    'printer-state': [5],
                    'printer-is-accepting-jobs': [True],
                    'printer-state-reasons': ['media-empty-error'],
                    'printer-state-message': ['Paper tray empty'],
                }

            with patch.object(app, 'ipp_call', side_effect=fake_ipp):
                ready, printers, srv_err = app.collect_health({'brother': '1', 'epson': '0'}, logwatch=watch, tcp_path=tcp)
                self.assertEqual(ready, ['brother'])
                self.assertIsNone(srv_err)
                self.assertEqual(printers['brother']['severity'], 'warn')
                self.assertEqual(printers['brother']['summary'], '碳粉偏低')
                self.assertEqual(printers['epson']['state'], 'offline')
                self.assertEqual(printers['epson']['link'], 'port_down')
                self.assertIn('9100', printers['epson']['message'])
                self.assertIn('media-empty-error', printers['epson']['reasons'])

    def test_transient_ipp_error_and_cancel_receipt_retention(self):
        rec = {
            'expires': app.time.monotonic() + 300,
            'owner': 'web-abc',
            'job': 'brother-9',
            'queue': 'brother',
            'job_id': 9,
            'terminal': None,
        }

        def fake_500(op_id, printer_name, **kwargs):
            if op_id == 0x000b:
                return 0, {'printer-state': [3], 'printer-is-accepting-jobs': [True], 'printer-state-reasons': ['none']}
            return 0x0500, {}

        with patch.object(app, 'ipp_call', side_effect=fake_500):
            code, payload = app.query_job_status(rec, {'brother': '1'})
            self.assertEqual(code, 503)
            self.assertFalse(payload['done'])

        # cancel 失败但任务仍在 processing 时，必须保留凭据
        handler = app.Handler.__new__(app.Handler)
        captured = []
        handler.reply = lambda code, payload, mime='application/json': captured.append((code, payload))
        handler.headers = {'Host': '192.168.1.1:8632', 'X-Print-Receipt': 'tok-active'}
        handler.server = type('S', (), {
            'hosts': {'192.168.1.1:8632'},
            'queues': {'brother': '1'},
            'receipts': {'tok-active': rec},
            'logwatch': app.CupsLogWatch(),
        })()
        with patch.object(app.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, ['cancel'])), \
             patch.object(app, 'query_job_status', return_value=(200, {'state': 'processing', 'done': False, 'message': '打印中'})):
            handler.cancel()
        code, body = captured[-1]
        self.assertEqual(code, 409)
        self.assertFalse(body['done'])
        self.assertIn('tok-active', handler.server.receipts)

        # query_job_status 返回 503 时，cancel 返回 503 且保留凭据
        with patch.object(app.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, ['cancel'])), \
             patch.object(app, 'query_job_status', return_value=(503, {'state': 'unknown', 'done': False, 'message': '暂时异常'})):
            handler.cancel()
        self.assertEqual(captured[-1][0], 503)
        self.assertIn('tok-active', handler.server.receipts)

    def test_api_health_503_and_job_status_terminal_cache(self):
        state = {'job_present': True, 'job_state': 8, 'printer_state': 5, 'printer_reasons': ['media-jam-error']}

        class MockIPP(BaseHTTPRequestHandler):
            def log_message(self, *_):
                return

            def do_POST(self):
                length = int(self.headers['Content-Length'])
                req = self.rfile.read(length)
                op_id = struct.unpack_from('>H', req, 2)[0]
                if op_id == 0x000b:
                    body = build_ipp_response(0x0000, [
                        (0x23, 'printer-state', state['printer_state']),
                        (0x22, 'printer-is-accepting-jobs', True),
                        (0x44, 'printer-state-reasons', state['printer_reasons'][0]),
                        (0x41, 'printer-state-message', 'Jam inside'),
                    ])
                elif op_id == 0x0009:
                    if not state['job_present']:
                        body = build_ipp_response(0x0406, [])  # client-error-not-found
                    else:
                        body = build_ipp_response(0x0000, [
                            (0x23, 'job-state', state['job_state']),
                            (0x44, 'job-state-reasons', 'aborted-by-system'),
                            (0x41, 'job-state-message', 'Filter failed'),
                            (0x21, 'job-impressions-completed', 0),
                        ])
                else:
                    body = build_ipp_response(0x0501, [])
                self.send_response(200)
                self.send_header('Content-Type', 'application/ipp')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = HTTPServer(('127.0.0.1', 0), MockIPP)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.object(app, 'CUPS_PORT', port), patch.object(app, 'port_listening', return_value=True):
                handler = app.Handler.__new__(app.Handler)
                captured = []
                handler.reply = lambda code, payload, mime='application/json': captured.append((code, payload))
                rec = {
                    'expires': app.time.monotonic() + 300,
                    'owner': 'web-abc',
                    'job': 'brother-7',
                    'queue': 'brother',
                    'job_id': 7,
                    'terminal': None,
                }
                handler.server = type('S', (), {
                    'hosts': {'192.168.1.1:8632'},
                    'queues': {'brother': '1'},
                    'receipts': {'tok1': rec},
                    'logwatch': app.CupsLogWatch(),
                })()
                handler.headers = {'Host': '192.168.1.1:8632'}
                handler.path = '/api/health'
                handler.do_GET()
                code, body = captured[-1]
                self.assertEqual(code, 503)
                self.assertEqual(body['queues'], [])
                self.assertEqual(body['printers']['brother']['summary'], '卡纸')

                # 无凭据拒绝查询任务状态
                handler.path = '/api/job'
                handler.headers = {'Host': '192.168.1.1:8632'}
                handler.do_GET()
                self.assertEqual(captured[-1][0], 403)

                # 持有凭据可查到中止原因并缓存终态
                handler.headers = {'Host': '192.168.1.1:8632', 'X-Print-Receipt': 'tok1'}
                handler.do_GET()
                code, jbody = captured[-1]
                self.assertEqual(code, 200)
                self.assertTrue(jbody['done'])
                self.assertEqual(jbody['state'], 'aborted')
                self.assertIn('卡纸', jbody['message'])

                # 即使 CUPS 清理任务，依然返回缓存的终态报错
                state['job_present'] = False
                handler.do_GET()
                code, jbody2 = captured[-1]
                self.assertEqual(code, 200)
                self.assertEqual(jbody2['state'], 'aborted')
                self.assertIn('卡纸', jbody2['message'])

                # cancel 409 时返回具体中止原因
                with patch.object(app.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, ['cancel'])):
                    handler.cancel()
                code, cbody = captured[-1]
                self.assertEqual(code, 409)
                self.assertEqual(cbody['state'], 'aborted')
                self.assertTrue(cbody['done'])
                self.assertIn('卡纸', cbody['message'])
                self.assertNotIn('tok1', handler.server.receipts)
        finally:
            server.shutdown()
            server.server_close()

    def test_post_print_returns_reason_when_printer_error(self):
        handler = app.Handler.__new__(app.Handler)
        captured = []
        handler.reply = lambda code, payload, mime='application/json': captured.append((code, payload))
        handler.path = '/api/print/brother/1'
        handler.server = type('S', (), {
            'hosts': {'192.168.1.1:8632'},
            'queues': {'brother': '1'},
            'receipts': {},
            'logwatch': app.CupsLogWatch(),
        })()
        msg = Message()
        msg['Host'] = '192.168.1.1:8632'
        msg['Origin'] = 'http://192.168.1.1:8632'
        msg['X-Print-Request'] = 'local'
        msg['Content-Type'] = 'application/pdf'
        msg['Content-Length'] = '8'
        handler.headers = msg
        handler.rfile = io.BytesIO(b'%PDF-1.4')
        handler.connection = type('C', (), {'settimeout': lambda self, _: None})()
        mock_health = ([], {'brother': {'state': 'stopped', 'reasons': ['media-empty-error'], 'message': '缺纸，请补充对应尺寸纸张后重试'}}, None)
        with patch.object(app.shutil, 'disk_usage', return_value=type('D', (), {'free': 1 << 30})()), \
             patch.object(app, 'collect_health', return_value=mock_health):
            handler.do_POST()
        code, body = captured[-1]
        self.assertEqual(code, 503)
        self.assertIn('缺纸', body['error'])
        self.assertEqual(body['reasons'], ['media-empty-error'])

    def test_page_js_syntax_and_no_innerhtml(self):
        js_path = APP / 'page.js'
        js = js_path.read_text(encoding='utf-8')
        self.assertNotIn('innerHTML', js)
        self.assertNotIn('outerHTML', js)
        self.assertIn('/api/job', js)
        self.assertIn('AbortController', js)
        proc = subprocess.run(['node', '--check', str(js_path)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)


    def test_local_health_slots_reserved_from_slow_uploads(self):
        """P2-03：慢上传占满普通请求槽位时，本机健康检查仍能立即获得独立槽位。"""
        release = threading.Event()
        handled = []
        handled_lock = threading.Lock()

        class SlowHandler:
            def __init__(self, request, client_address, server):
                with handled_lock:
                    handled.append(client_address[0])
                release.wait(5)

        class FakeRequest:
            def __init__(self):
                self.sent = b''
            def settimeout(self, _):
                pass
            def sendall(self, data):
                self.sent += data
            def shutdown(self, how=None):
                pass
            def close(self):
                pass

        srv = app.BoundedThreadingHTTPServer(('127.0.0.1', 0), SlowHandler,
                                             max_requests=1, max_uploads=1, max_local=1)
        self.addCleanup(srv.server_close)

        def wait_for(host):
            deadline = time.time() + 3
            while time.time() < deadline:
                with handled_lock:
                    if host in handled:
                        return True
                time.sleep(0.01)
            return False

        try:
            remote = FakeRequest()
            srv.process_request(remote, ('192.168.1.50', 40001))
            self.assertTrue(wait_for('192.168.1.50'))
            # 普通槽位已被慢上传占用，本机请求仍被接纳（独立槽位，不返回 503）
            local = FakeRequest()
            srv.process_request(local, ('127.0.0.1', 40002))
            self.assertTrue(wait_for('127.0.0.1'))
            self.assertEqual(local.sent, b'')
            # 第二个远程连接在普通槽位耗尽时收到 503
            remote2 = FakeRequest()
            srv.process_request(remote2, ('192.168.1.51', 40003))
            self.assertIn(b'503', remote2.sent)
        finally:
            release.set()


if __name__ == '__main__':
    unittest.main()
