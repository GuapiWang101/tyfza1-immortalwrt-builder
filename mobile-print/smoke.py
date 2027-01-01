"""仅在无外网的独立测试容器运行，使用回环端口接收打印数据。

本版本按用户策略把局域网视为完全可信网络：不做属主隔离、不做管理认证，
因此此处断言所有 LAN 客户端都可打印、多阶段作业、取消任务与管理队列，
同时严格校验 HTTP 状态码、Content-Type 与真实 IPP 状态码（不把 HTML/文本正文当 IPP）。
"""
from pathlib import Path
import ctypes as ct
import http.client
import json
import os
import re
import socket
import struct
import subprocess
import time

base = Path('/tmp')
# 真实非回环 LAN 文档地址（容器独立网络命名空间内的临时 br-lan 地址），
# 不使用 127.0.0.2 冒充 LAN：CUPS valid_host 对回环来源只接受 localhost/127.0.0.1/[::1]。
LAN = os.environ.get('TY_TEST_LAN', '192.168.250.1')
web = LAN
CUPS = '127.0.0.1'
CUPS_PORT = 8631

OP_PRINT_JOB = 0x0002
OP_CREATE_JOB = 0x0005
OP_SEND_DOCUMENT = 0x0006
OP_CANCEL_JOB = 0x0008
OP_GET_PRINTER_ATTRIBUTES = 0x000B
OP_CANCEL_JOBS = 0x0038
OP_CANCEL_MY_JOBS = 0x0039
OP_CLOSE_JOB = 0x003B

IPP_STATUS_OK = 0x0000
IPP_STATUS_NOT_ACCEPTING_JOBS = 0x0506


def ipp_attr(tag, name, value):
    return struct.pack('>BH', tag, len(name)) + name + struct.pack('>H', len(value)) + value


def ipp_call(op, user, printer='brother', job_id=None, extra=(), job_attrs=(), host=None,
             target=CUPS, document=None, doc_format=None):
    uri_host = host or f'{target}:{CUPS_PORT}'
    body = (struct.pack('>BBHIB', 2, 0, op, 1, 1)
            + ipp_attr(0x47, b'attributes-charset', b'utf-8')
            + ipp_attr(0x48, b'attributes-natural-language', b'en')
            + ipp_attr(0x45, b'printer-uri', f'ipp://{uri_host}/printers/{printer}'.encode()))
    if job_id is not None:
        body += ipp_attr(0x21, b'job-id', struct.pack('>i', job_id))
    for tag, name, value in extra:
        body += ipp_attr(tag, name, value)
    body += ipp_attr(0x42, b'requesting-user-name', user)
    if doc_format is not None:
        body += ipp_attr(0x49, b'document-format', doc_format)
    if job_attrs:
        # job-template 属性必须位于独立的 0x02 分组，否则 CUPS 会忽略
        body += b'\x02'
        for tag, name, value in job_attrs:
            body += ipp_attr(tag, name, value)
    body += b'\x03' + (document or b'')
    client = http.client.HTTPConnection(target, CUPS_PORT, timeout=8)
    headers = {'Content-Type': 'application/ipp'}
    if host:
        headers['Host'] = host
    client.request('POST', f'/printers/{printer}', body, headers)
    reply = client.getresponse()
    result = reply.read()
    content_type = reply.getheader('Content-Type') or ''
    client.close()
    return reply.status, content_type, result


def ipp_status(body):
    assert len(body) >= 8, f'IPP 响应过短: {body[:32]!r}'
    assert body[0] in (1, 2), f'IPP 版本异常: {body[:8]!r}'
    assert body[-1] == 0x03, 'IPP 响应缺少 end-of-attributes 标记'
    return struct.unpack_from('>H', body, 2)[0]


def parse_ipp_result(result, label):
    status, content_type, body = result
    assert status == 200, f'{label} HTTP {status}'
    mime = content_type.split(';')[0].strip()
    assert mime == 'application/ipp', f'{label} Content-Type 异常: {content_type!r}'
    return ipp_status(body)


def health():
    client = http.client.HTTPConnection(web, 8632, timeout=5)
    client.request('GET', '/api/health')
    reply = client.getresponse()
    body = reply.read()
    client.close()
    return reply.status, json.loads(body)


def wait_ready(queue, expect=True, timeout=25):
    """等待门控把设备/端口状态同步到移动 CUPS 队列接单状态。

    只接受字段完整且无调度器异常的健康响应：离线必须明确观察到 link=port_down、
    accepting is False 且 ready is False，避免把缺少字段、状态未知或异常响应当作已同步。
    """
    end = time.time() + timeout
    last = '无有效健康响应'
    while time.time() < end:
        try:
            status, data = health()
        except (OSError, http.client.HTTPException, ValueError) as err:
            last = f'{type(err).__name__}: {err}'
            time.sleep(0.5)
            continue
        last = f'HTTP {status} {json.dumps(data, ensure_ascii=False)[:500]}'
        printers = data.get('printers') if isinstance(data, dict) else None
        queues = data.get('queues') if isinstance(data, dict) else None
        info = printers.get(queue) if isinstance(printers, dict) else None
        if (isinstance(data, dict) and data.get('service_error') in (None, '')
                and isinstance(queues, list) and isinstance(info, dict)
                and all(key in info for key in ('ready', 'accepting', 'link', 'state'))):
            if expect:
                if (status == 200 and queue in queues and info['ready'] is True
                        and info['accepting'] is True and info['link'] == 'ok'
                        and info['state'] in ('idle', 'printing')):
                    return data
            elif (status in (200, 503) and queue not in queues
                  and info['ready'] is False and info['accepting'] is False
                  and info['link'] == 'port_down' and info['state'] == 'offline'):
                return data
        time.sleep(0.5)
    raise AssertionError(f'队列 {queue} 门控未在 {timeout} 秒内达到 ready={expect}；最后观测: {last}')


def pending_jobs():
    return subprocess.check_output(['lpstat', '-h', f'{CUPS}:{CUPS_PORT}', '-o'], text=True)


def submit(name, mime, data):
    client = http.client.HTTPConnection(web, 8632, timeout=35)
    client.request('POST', '/api/print/' + name + '/1', data,
                   {'Content-Type': mime, 'X-Print-Request': 'local'})
    reply = client.getresponse()
    reply.read()
    print('网页提交', reply.status, flush=True)
    return reply.status


def raster(mode):
    lib = ct.CDLL('libcups.so.2')
    lib.pwgMediaForPWG.restype = lib.cupsRasterOpen.restype = ct.c_void_p
    media = ct.c_void_p(lib.pwgMediaForPWG(b'iso_a4_210x297mm'))
    header = ct.create_string_buffer(4096)
    assert media and lib.cupsRasterInitPWGHeader(header, media, b'sgray_8', 300, 300, b'one-sided', None)
    # cups_page_header2_t 的 cupsHeight 和 cupsBytesPerLine
    h, stride = [ct.c_uint.from_buffer(header, offset).value for offset in (376, 392)]
    assert 3400 < h < 3600 and 2400 < stride < 2600, (h, stride)
    with (base / ('test.urf' if mode == 4 else 'test.pwg')).open('wb') as f:
        stream = ct.c_void_p(lib.cupsRasterOpen(f.fileno(), mode))
        assert stream and lib.cupsRasterWriteHeader2(stream, header)
        for y in range(h):
            row = b'\x00' * stride if 100 < y < 125 else b'\xff' * stride
            assert lib.cupsRasterWritePixels(stream, row, stride) == stride
        lib.cupsRasterClose(stream)


def capture(name, fmt, data):
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(('127.0.0.1', 9101 if name == 'brother' else 9100))
        s.listen(1)
        s.settimeout(24)
        # 端口开始监听后，门控线程会单独开放对应队列；提交前等待就绪。
        wait_ready(name, True)
        if fmt in ('image/urf', 'image/pwg-raster', 'application/pdf'):
            subprocess.run(['ipptool', '-t', '-f', str(data), 'ipp://127.0.0.1:8631/printers/' + name,
                            '/usr/share/cups/ipptool/print-job.test'], check=True, timeout=20)
        else:
            assert submit(name, fmt, data.read_bytes()) == 202
        conn, _ = s.accept()
        with conn:
            conn.settimeout(20)
            output = bytearray()
            while True:
                part = conn.recv(65536)
                if not part:
                    break
                output.extend(part)
                assert len(output) < 64 << 20
        print(name, fmt, len(output), flush=True)
        assert len(output) > 300 and (b'@PJL' if name == 'brother' else b'@EJL') in output
    # 端口关闭后队列必须自动停用，恢复前不再接收新任务。
    wait_ready(name, False)


def chinese_pdf():
    """未嵌字的 Adobe-GB1 测试页，内容为“中文”两字。"""
    stream = b'BT /F1 42 Tf 20 30 Td <4e2d6587> Tj ET\n'
    parts = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 150 100] /Resources << /Font << /F1 4 0 R >> >> /Contents 6 0 R >>',
        b'<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light /Encoding /UniGB-UCS2-H /DescendantFonts [5 0 R] >>',
        b'<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light /CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 4 >> /FontDescriptor 7 0 R >>',
        b'<< /Length %d >>\nstream\n' % len(stream) + stream + b'endstream',
        b'<< /Type /FontDescriptor /FontName /STSong-Light /Flags 6 /FontBBox [-250 -143 1000 857] /ItalicAngle 0 /Ascent 857 /Descent -143 /CapHeight 700 /StemV 80 >>']
    data, offsets = b'%PDF-1.4\n', []
    for index, obj in enumerate(parts, 1):
        offsets.append(len(data))
        data += b'%d 0 obj\n' % index + obj + b'\nendobj\n'
    data += (b'xref\n0 8\n0000000000 65535 f \n' +
             b''.join(b'%010d 00000 n \n' % n for n in offsets) +
             b'trailer\n<< /Size 8 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % len(data))
    page = base / 'chinese.pdf'
    page.write_bytes(data)
    result = subprocess.run(['gs', '-dSAFER', '-dBATCH', '-dNOPAUSE', '-sDEVICE=pgmraw', '-r72',
                             '-sOutputFile=/tmp/cn.pgm', str(page)], capture_output=True, check=True)
    pixels = (base / 'cn.pgm').read_bytes()[-15000:]
    assert b'uming.ttc' in result.stdout + result.stderr
    assert b'error reading a stream' not in (result.stdout + result.stderr).lower()
    # 检查“中”的竖笔和外框横笔，防止进程成功退出但实际使用西文字体。
    ink = lambda x, y: pixels[y * 150 + x] < 200
    assert max(sum(ink(x, y) for y in range(32, 75)) for x in range(37, 46)) >= 30
    assert sum(sum(ink(x, y) for x in range(22, 60)) >= 26 for y in range(30, 75)) >= 2
    print('中文字体与实际字形通过', flush=True)
    return page


def job_ids(text):
    return {int(m) for m in re.findall(r'\bbrother-(\d+)\b', text)}


def wait_new_job(before, timeout=5):
    """Create-Job 由 CUPS 异步分配编号，等待出现唯一新任务号。"""
    end = time.time() + timeout
    while time.time() < end:
        fresh = job_ids(pending_jobs()) - before
        if len(fresh) == 1:
            return fresh.pop()
        time.sleep(0.2)
    raise AssertionError(f'未找到唯一新任务: before={before} now={job_ids(pending_jobs())}')


def cancel_test(target='127.0.0.1'):
    """可信 LAN 策略：不限制属主与批量操作，所有 IPP 响应都必须为合法 application/ipp。"""

    def call(op, user, **kwargs):
        return ipp_call(op, user, target=target, **kwargs)

    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(('127.0.0.1', 9101))
        listener.listen(4)
        wait_ready('brother', True)

        def hold_job():
            before = job_ids(pending_jobs())
            subprocess.run(['lp', '-U', 'owner1', '-h', f'{target}:{CUPS_PORT}',
                            '-d', 'brother', '-H', 'hold', str(base / 'chinese.pdf')], check=True)
            return wait_new_job(before)

        job = hold_job()

        # 查询属性：本机名与非法 Host 校验保持
        assert parse_ipp_result(call(OP_GET_PRINTER_ATTRIBUTES, b'owner1'), 'Get-Printer-Attributes') == IPP_STATUS_OK
        if target != '127.0.0.1':
            assert parse_ipp_result(
                call(OP_GET_PRINTER_ATTRIBUTES, b'owner1', host='ImmortalWrt.local:8631'),
                '本机名 Host') == IPP_STATUS_OK
        status, content_type, _ = call(OP_GET_PRINTER_ATTRIBUTES, b'owner1', host='evil.example:8631')
        assert status == 400, f'非法 Host 应被拒绝: HTTP {status} {content_type}'

        # 多阶段作业：owner1 创建（job-template 挂起），owner2 追加非最后一份文档并显式 Close-Job
        before = job_ids(pending_jobs())
        created = call(OP_CREATE_JOB, b'owner1',
                       job_attrs=((0x44, b'job-hold-until', b'indefinite'),))
        assert parse_ipp_result(created, 'Create-Job') == IPP_STATUS_OK
        multi = wait_new_job(before)
        assert multi != job, 'Create-Job 未生成新任务'
        doc = b'%PDF-1.4\n%%EOF\n'
        sent = call(OP_SEND_DOCUMENT, b'owner2', job_id=multi,
                    extra=((0x22, b'last-document', b'\x00'),),
                    document=doc, doc_format=b'application/pdf')
        assert parse_ipp_result(sent, 'Send-Document') == IPP_STATUS_OK
        closed = call(OP_CLOSE_JOB, b'owner2', job_id=multi)
        assert parse_ipp_result(closed, 'Close-Job') == IPP_STATUS_OK

        # 异名用户取消任意任务：LAN 可信，允许成功且原任务消失
        assert parse_ipp_result(call(OP_CANCEL_JOB, b'owner2', job_id=job), 'Cancel-Job owner2') == IPP_STATUS_OK
        assert f'brother-{job} ' not in pending_jobs(), pending_jobs()
        second = hold_job()
        assert parse_ipp_result(call(OP_CANCEL_JOB, b'owner1', job_id=second), 'Cancel-Job owner1') == IPP_STATUS_OK
        assert f'brother-{second} ' not in pending_jobs(), pending_jobs()
        # 清理多阶段任务
        assert parse_ipp_result(call(OP_CANCEL_JOB, b'owner2', job_id=multi), 'Cancel-Job multi') == IPP_STATUS_OK
        assert f'brother-{multi} ' not in pending_jobs(), pending_jobs()

        # 批量取消：可信 LAN 下允许，分别创建挂起作业验证成功且被清除
        for op_name, op_code in (('Cancel-Jobs', OP_CANCEL_JOBS), ('Cancel-My-Jobs', OP_CANCEL_MY_JOBS)):
            bulk_job = hold_job()
            code = parse_ipp_result(call(op_code, b'owner1'), op_name)
            assert code == IPP_STATUS_OK, (op_name, hex(code))
            assert f'brother-{bulk_job} ' not in pending_jobs(), (op_name, pending_jobs())
            print('批量取消测试', target, op_name, hex(code), flush=True)
        assert not job_ids(pending_jobs()), pending_jobs()
    wait_ready('brother', False)
    assert not job_ids(pending_jobs()), pending_jobs()


def gate_test():
    """P1-01：设备/端口离线时直接 IPP 必须被 CUPS 拒绝，端口恢复后自动开放并可提交。"""
    # 初始无监听：两个队列都必须被门控停用
    wait_ready('brother', False)
    wait_ready('epson', False)
    pdf = (base / 'test.pdf').read_bytes()
    for name in ('brother', 'epson'):
        code = parse_ipp_result(
            ipp_call(OP_PRINT_JOB, b'owner1', printer=name, doc_format=b'application/pdf', document=pdf),
            f'{name} 离线直接 IPP')
        assert code == IPP_STATUS_NOT_ACCEPTING_JOBS, f'{name} 离线拒绝码异常: 0x{code:04x}'
        assert f'{name}-' not in pending_jobs(), f'{name} 离线仍生成任务'
    print('离线直接 IPP 已被拒绝', flush=True)

    # 端口恢复：仅 brother 槽位（9101）监听，epson 仍应保持拒绝
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(('127.0.0.1', 9101))
        s.listen(1)
        s.settimeout(24)
        wait_ready('brother', True)
        wait_ready('epson', False)
        code = parse_ipp_result(
            ipp_call(OP_PRINT_JOB, b'owner1', printer='brother',
                     doc_format=b'application/pdf', document=pdf),
            'brother 恢复后直接 IPP')
        assert code == IPP_STATUS_OK, f'恢复后仍被拒绝: 0x{code:04x}'
        conn, _ = s.accept()
        with conn:
            conn.settimeout(20)
            output = bytearray()
            while True:
                part = conn.recv(65536)
                if not part:
                    break
                output.extend(part)
                assert len(output) < 64 << 20
        assert len(output) > 300 and b'@PJL' in output, len(output)
        # 另一槽位仍被拒绝
        code = parse_ipp_result(
            ipp_call(OP_PRINT_JOB, b'owner1', printer='epson',
                     doc_format=b'application/pdf', document=pdf),
            'epson 仍离线直接 IPP')
        assert code == IPP_STATUS_NOT_ACCEPTING_JOBS, f'epson 离线拒绝码异常: 0x{code:04x}'
    # 端口断开后再次停用
    wait_ready('brother', False)
    code = parse_ipp_result(
        ipp_call(OP_PRINT_JOB, b'owner1', printer='brother',
                 doc_format=b'application/pdf', document=pdf),
        'brother 断开后直接 IPP')
    assert code == IPP_STATUS_NOT_ACCEPTING_JOBS, f'brother 断开拒绝码异常: 0x{code:04x}'
    assert not job_ids(pending_jobs()), pending_jobs()
    print('端口恢复与断开门控通过', flush=True)


if __name__ == '__main__':
    # 等待服务与门控就绪
    end = time.time() + 30
    while time.time() < end:
        try:
            _, data = health()
            if 'printers' in data:
                break
        except (OSError, http.client.HTTPException, ValueError):
            time.sleep(0.5)
    else:
        raise AssertionError('打印诊断服务未就绪')

    ps = b'%!PS\n/Helvetica findfont 18 scalefont setfont 72 720 moveto (TYFZA1 Print Test) show showpage\n'
    for device, ext in [('pdfwrite', 'pdf'), ('jpeg', 'jpg'), ('png16m', 'png')]:
        subprocess.run(['gs', '-q', '-dBATCH', '-dSAFER', '-dNOPAUSE', '-sPAPERSIZE=a4', '-r72',
                        '-sDEVICE=' + device, '-sOutputFile=/tmp/test.' + ext, '-'], input=ps, check=True)
    chinese_pdf()
    gate_test()
    cancel_test('127.0.0.1')
    cancel_test(web)
    raster(3)
    raster(4)
    assert submit('brother', 'application/pdf', b'') == 400
    assert submit('brother', 'image/jpeg', b'invalid') == 415
    assert submit('other', 'application/pdf', b'%PDF-') == 404
    for name in ('brother', 'epson'):
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(('127.0.0.1', 9101 if name == 'brother' else 9100))
            s.listen(1)
            s.settimeout(24)
            wait_ready(name, True)
            subprocess.run(['ipptool', '-t', 'ipp://127.0.0.1:8631/printers/' + name,
                            '/usr/share/cups/ipptool/get-printer-attributes.test'], check=True)
            s.close()
        wait_ready(name, False)
        for ext, mime in [('pdf', 'application/pdf'), ('jpg', 'image/jpeg'), ('png', 'image/png'),
                          ('pwg', 'image/pwg-raster'), ('urf', 'image/urf')]:
            capture(name, mime, base / ('test.' + ext))
        capture(name, 'application/pdf', base / 'chinese.pdf')
