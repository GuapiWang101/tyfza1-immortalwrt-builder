"""仅在无外网的独立测试容器运行，使用回环端口接收打印数据。"""
from pathlib import Path
import ctypes as ct
import http.client
import json
import socket
import subprocess

base = Path('/tmp')
web = '127.0.0.2'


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
    ink = lambda x,y: pixels[y * 150 + x] < 200
    assert max(sum(ink(x,y) for y in range(32,75)) for x in range(37,46)) >= 30
    assert sum(sum(ink(x,y) for x in range(22,60)) >= 26 for y in range(30,75)) >= 2
    print('中文字体与实际字形通过')
    return page


def cancel_test(target='127.0.0.1'):
    import struct
    import re
    response = subprocess.check_output(['lp','-U','owner1','-h',target+':8631','-d','brother',
                                       '-H','hold',str(base/'chinese.pdf')], text=True)
    job = int(re.search(r'brother-(\d+)', response)[1])

    def attr(tag, key, value):
        return struct.pack('>BH',tag,len(key))+key+struct.pack('>H',len(value))+value

    def ipp(op, user, job_id=None, host_hdr=None):
        host = host_hdr or (target + ':8631')
        body = (struct.pack('>BBHIB',2,0,op,1,1) +
                attr(71,b'attributes-charset',b'utf-8')+attr(72,b'attributes-natural-language',b'en')+
                attr(69,b'printer-uri',f'ipp://{host}/printers/brother'.encode())+
                (attr(33,b'job-id',struct.pack('>I',job_id)) if job_id is not None else b'')+
                attr(66,b'requesting-user-name',user)+b'\x03')
        client = http.client.HTTPConnection(target,8631,timeout=4)
        headers = {'Content-Type':'application/ipp'}
        if host_hdr:
            headers['Host'] = host_hdr
        client.request('POST','/printers/brother',body,headers)
        reply = client.getresponse()
        result = reply.read()
        client.close()
        return reply.status, result[2:4].hex() if len(result) >= 4 else ''

    # 批量取消（Cancel-Jobs 0x0038 / Cancel-My-Jobs 0x0039）必须被策略显式拒绝且原作业仍存在；
    # 异名取消必须被拒绝，同名属主允许明文取消。
    for op_name, op_code in (('Cancel-Jobs', 0x0038), ('Cancel-My-Jobs', 0x0039)):
        for bulk_user in (b'owner1', b'root'):
            status_bulk, ipp_bulk = ipp(op_code, bulk_user)
            pending_bulk = subprocess.check_output(['lpstat', '-h', '127.0.0.1:8631', '-o'], text=True)
            print('批量取消测试', target, op_name, bulk_user, status_bulk, ipp_bulk, pending_bulk.strip()[:24], flush=True)
            assert (status_bulk != 200 or ipp_bulk != '0000') and ipp_bulk != '0400', (op_name, bulk_user, status_bulk, ipp_bulk)
            assert f'brother-{job} ' in pending_bulk, (op_name, bulk_user, pending_bulk)
    for name in (b'owner2', b'owner1'):
        code, ipp_code = ipp(0x0008, name, job)
        pending = subprocess.check_output(['lpstat','-h','127.0.0.1:8631','-o'], text=True)
        print('取消测试', target, name, code, ipp_code, pending.strip()[:24], flush=True)
        assert (f'brother-{job} ' in pending) == (name != b'owner1')
    if not target.startswith('127.'):
        assert ipp(0x000b, b'owner1', host_hdr='ImmortalWrt.local:8631') == (200, '0000')
    assert ipp(0x000b, b'owner1', host_hdr='evil.example:8631')[0] == 400


if __name__ == '__main__':
    ps = b'%!PS\n/Helvetica findfont 18 scalefont setfont 72 720 moveto (TYFZA1 Print Test) show showpage\n'
    for device, ext in [('pdfwrite', 'pdf'), ('jpeg', 'jpg'), ('png16m', 'png')]:
        subprocess.run(['gs', '-q', '-dBATCH', '-dSAFER', '-dNOPAUSE', '-sPAPERSIZE=a4', '-r72',
                        '-sDEVICE=' + device, '-sOutputFile=/tmp/test.' + ext, '-'], input=ps, check=True)
    chinese_pdf()
    cancel_test()
    raster(3)
    raster(4)
    assert submit('brother', 'application/pdf', b'') == 400
    assert submit('brother', 'image/jpeg', b'invalid') == 415
    assert submit('other', 'application/pdf', b'%PDF-') == 404
    for name in ('brother', 'epson'):
        subprocess.run(['ipptool', '-t', 'ipp://127.0.0.1:8631/printers/' + name,
                        '/usr/share/cups/ipptool/get-printer-attributes.test'], check=True)
        for ext, mime in [('pdf', 'application/pdf'), ('jpg', 'image/jpeg'), ('png', 'image/png'),
                          ('pwg', 'image/pwg-raster'), ('urf', 'image/urf')]:
            capture(name, mime, base / ('test.' + ext))
        capture(name, 'application/pdf', base / 'chinese.pdf')
