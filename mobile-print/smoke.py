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
    print('网页提交', reply.status, reply.read(), flush=True)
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


if __name__ == '__main__':
    ps = b'%!PS\n/Helvetica findfont 18 scalefont setfont 72 720 moveto (TYFZA1 Print Test) show showpage\n'
    for device, ext in [('pdfwrite', 'pdf'), ('jpeg', 'jpg'), ('png16m', 'png')]:
        subprocess.run(['gs', '-q', '-dBATCH', '-dSAFER', '-dNOPAUSE', '-sPAPERSIZE=a4', '-r72',
                        '-sDEVICE=' + device, '-sOutputFile=/tmp/test.' + ext, '-'], input=ps, check=True)
    raster(3)
    raster(4)
    assert submit('brother', 'image/jpeg', b'invalid') == 415
    assert submit('other', 'application/pdf', b'%PDF-') == 404
    for name in ('brother', 'epson'):
        subprocess.run(['ipptool', '-t', 'ipp://127.0.0.1:8631/printers/' + name,
                        '/usr/share/cups/ipptool/get-printer-attributes.test'], check=True)
        for ext, mime in [('pdf', 'application/pdf'), ('jpg', 'image/jpeg'), ('png', 'image/png'),
                          ('pwg', 'image/pwg-raster'), ('urf', 'image/urf')]:
            capture(name, mime, base / ('test.' + ext))
