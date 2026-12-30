"""只在可信局域网内受理打印。由固件在只读 ARM64 文件系统内启动。"""
import ipaddress
import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
JOBS = Path('/jobs')
CUPS = '127.0.0.1:8631'
MODELS = {'brother': 'Brother DCP-7040', 'epson': 'Epson L1218 (ESC-P-R test)'}
FORMATS = {'application/pdf': b'%PDF-', 'image/jpeg': b'\xff\xd8\xff',
           'image/png': b'\x89PNG\r\n\x1a\n'}
LIMIT = 16 * 1024 * 1024


def document_type(declared, header):
    # 允许手机文件选择器遗漏 MIME，拒绝声明类型与文件头冲突。
    declared = {'image/jpg': 'image/jpeg'}.get(declared, declared)
    for kind, signature in FORMATS.items():
        if header.startswith(signature) and declared in (None, '', 'application/octet-stream', kind):
            return kind
    return None


def prepare(address, queues):
    for name in ('etc/ppd', 'spool/tmp', 'state', 'cache'):
        (JOBS / name).mkdir(parents=True, exist_ok=True)
    entries = []
    for key, slot in queues.items():
        if key not in MODELS or slot not in ('0', '1', '2'):
            raise ValueError('未识别的打印槽位')
        shutil.copyfile(ROOT / (key + '.ppd'), JOBS / 'etc/ppd' / (key + '.ppd'))
        entries.append(f"""<Printer {key}>
Info {MODELS[key]}
Type {12 if key == "epson" else 4}
DeviceURI socket://127.0.0.1:910{slot}/?waiteof=false
State Idle
Accepting Yes
Shared Yes
ErrorPolicy abort-job
JobSheets none none
</Printer>
""")
    (JOBS / 'etc/printers.conf').write_text(''.join(entries))
    (JOBS / 'etc/cupsd.conf').write_text((ROOT / 'cupsd.conf').read_text().replace('LAN_ADDRESS', address))
    shutil.copyfile(ROOT / 'cups-files.conf', JOBS / 'etc/cups-files.conf')


def status():
    response = subprocess.run(['lpstat', '-h', CUPS, '-a'], capture_output=True,
                              text=True, timeout=4, check=True)
    return {line.split()[0] for line in response.stdout.splitlines() if ' accepting requests' in line
            and ' not accepting' not in line}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        # 不记录文件名、地址和用户请求内容。
        return

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def reply(self, code, payload, mime='application/json'):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(code)
        for name, value in [('Content-Type', mime), ('Content-Length', str(len(body))),
                            ('Cache-Control', 'no-store'), ('X-Content-Type-Options', 'nosniff'),
                            ('Content-Security-Policy', "default-src 'self'; img-src 'self' data:; "
                             "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")]:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        host = self.headers.get('Host', '')
        return host in self.server.hosts and self.headers.get('Origin', 'http://' + host) == 'http://' + host

    def do_GET(self):
        if not self.allowed():
            return self.reply(403, {})
        if self.path == '/api/health':
            try:
                online = status()
            except (subprocess.SubprocessError, OSError):
                return self.reply(503, {})
            queues = [q for q in self.server.queues if q in online]
            return self.reply(200 if queues else 503, {'queues': queues})
        mime = {'/': 'text/html; charset=utf-8', '/page.js': 'text/javascript; charset=utf-8',
                '/style.css': 'text/css', '/tokens.css': 'text/css'}.get(self.path)
        if not mime:
            return self.reply(404, {})
        return self.reply(200, (ROOT / (self.path[1:] or 'index.html')).read_bytes(), mime)

    def cancel(self):
        # 仅接受当前浏览器持有的随机凭据。任务编号及 CUPS 身份均取自服务端。
        ticket = self.headers.get('X-Print-Receipt', '')
        record = self.server.receipts.get(ticket)
        if not record:
            return self.reply(403, {})
        if record[0] < time.monotonic():
            self.server.receipts.pop(ticket, None)
            return self.reply(403, {})
        _, owner, job = record
        try:
            subprocess.run(['cancel', '-h', CUPS, '-U', owner, job], check=True,
                           timeout=5, capture_output=True, stdin=subprocess.DEVNULL)
        except subprocess.CalledProcessError:
            self.server.receipts.pop(ticket, None)
            return self.reply(409, {})
        except (OSError, subprocess.TimeoutExpired):
            return self.reply(503, {})
        self.server.receipts.pop(ticket, None)
        return self.reply(200, {'job': job})

    def do_POST(self):
        if not self.allowed() or self.headers.get('X-Print-Request') != 'local':
            return self.reply(403, {})
        if self.path == '/api/cancel':
            return self.cancel()
        match = re.fullmatch(r'/api/print/(brother|epson)/([1-3])', self.path)
        if not match or match[1] not in self.server.queues:
            return self.reply(404, {})
        if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1:
            return self.reply(400, {})
        length = self.headers['Content-Length'].strip()
        if not re.fullmatch(r'[0-9]+', length):
            return self.reply(400, {})
        size = int(length)
        if size == 0:
            return self.reply(400, {})
        if size > LIMIT:
            return self.reply(413, {})
        declared = self.headers.get_content_type() if self.headers.get('Content-Type') else None
        if len(self.headers.get_all('Content-Type', [])) > 1:
            return self.reply(400, {})
        deadline = time.monotonic() + 30
        prefix = self.rfile.read(min(8, size))
        mime = document_type(declared, prefix)
        if not mime:
            return self.reply(415, {})
        try:
            if shutil.disk_usage(JOBS).free < 256 * 1024 * 1024:
                return self.reply(507, {})
            if match[1] not in status():
                return self.reply(503, {})
            with tempfile.NamedTemporaryFile(dir=JOBS) as spool:
                spool.write(prefix)
                remaining = size - len(prefix)
                while remaining:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        return self.reply(408, {})
                    self.connection.settimeout(min(15.0, left))
                    part = self.rfile.read(min(65536, remaining))
                    if not part:
                        return self.reply(400, {})
                    spool.write(part)
                    remaining -= len(part)
                spool.flush()
                # 网页任务不能共用系统账户 lp 作为取消身份。
                owner = 'web-' + uuid.uuid4().hex
                job = subprocess.run(['lp', '-h', CUPS, '-U', owner, '-d', match[1], '-n', match[2],
                                      '-t', 'Mobile', '-o', 'media=A4', '-o', 'fit-to-page',
                                      '-o', 'document-format=' + mime, spool.name],
                                     timeout=30, check=True, capture_output=True, text=True)
                ident = re.search(r'\b(?:brother|epson)-[0-9]+\b', job.stdout)
                if not ident:
                    return self.reply(202, {'job': ''})
                tickets = self.server.receipts
                now = time.monotonic()
                for key in list(tickets):
                    if tickets[key][0] < now:
                        del tickets[key]
                if len(tickets) >= 32:
                    del tickets[next(iter(tickets))]
                ticket = uuid.uuid4().hex
                tickets[ticket] = (now + 300, owner, ident[0])
                return self.reply(202, {'job': ident[0], 'receipt': ticket})
        except TimeoutError:
            return self.reply(408, {})
        except (subprocess.SubprocessError, OSError) as error:
            print('打印提交异常', type(error).__name__, file=sys.stderr)
            return self.reply(503, {})


def main():
    address = str(ipaddress.IPv4Address(sys.argv[1]))
    queues = dict(arg.split('=', 1) for arg in sys.argv[2:])
    if not queues or len(set(queues.values())) != len(queues):
        raise ValueError('槽位缺失或重复')
    os.umask(0o077)
    os.chdir(JOBS)
    if os.getuid() == 0:
        os.setgroups([])
        os.setgid(7)
        os.setuid(7)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_AS, (224 << 20, 224 << 20))
    resource.setrlimit(resource.RLIMIT_FSIZE, (96 << 20, 96 << 20))
    os.environ.clear()
    os.environ.update(PATH='/usr/sbin:/usr/bin:/sbin:/bin', HOME='/jobs', LANG='C', MALLOC_ARENA_MAX='2', TMPDIR='/jobs/spool/tmp')
    prepare(address, queues)
    args = ['/usr/sbin/cupsd', '-s', '/jobs/etc/cups-files.conf', '-c', '/jobs/etc/cupsd.conf']
    subprocess.run(args + ['-t'], check=True)
    def terminate(*_):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, terminate)
    cups = subprocess.Popen(args + ['-f'], start_new_session=True)
    try:
        with HTTPServer((address, 8632), Handler) as web:
            web.receipts = {}
            web.queues = queues
            web.hosts = {address + ':8632'}
            web.timeout = 1
            while cups.poll() is None:
                web.handle_request()
        raise RuntimeError('CUPS 意外退出')
    finally:
        if cups.poll() is None:
            os.killpg(cups.pid, signal.SIGTERM)
            try:
                cups.wait(timeout=6)
            except subprocess.TimeoutExpired:
                os.killpg(cups.pid, signal.SIGKILL)
                cups.wait()


if __name__ == '__main__':
    main()
