"""RC8 盲审回归，使用本地套接字和模拟的硬件边界。"""
import importlib.util
import hashlib
import io
import socket
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('rc8_mobile', ROOT / 'mobile-print/runtime/main.py')
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)


class HttpTest(unittest.TestCase):
    def test_complete_response_and_close(self):
        host = '192.0.2.1:8632'
        server = SimpleNamespace(hosts={host}, queues={})
        for route, code in [('/', 200), ('/page.js', 200), ('/missing', 404), ('/api/health', 503)]:
            tx, rx = socket.socketpair()
            with self.subTest(route=route), ThreadPoolExecutor(1) as workers, tx, rx:
                tx.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
                rx.settimeout(4)
                rx.sendall(f'GET {route} HTTP/1.0\r\nHost: {host}\r\n\r\n'.encode())
                rx.shutdown(socket.SHUT_WR)
                def serve():
                    try:
                        return app.Handler(tx, ('127.0.0.1', 1), server)
                    finally:
                        tx.shutdown(socket.SHUT_WR)
                result = workers.submit(serve)
                response = b''.join(iter(lambda: rx.recv(257), b''))
                handler = result.result(timeout=4)
                self.assertTrue(handler.rfile.closed and handler.wfile.closed)
                header, body = response.split(b'\r\n\r\n', 1)
                self.assertEqual(int(header.split()[1]), code)
                self.assertIn(f'Content-Length: {len(body)}\r\n'.encode(), header)
                if code == 200:
                    self.assertEqual(body, (app.ROOT / (route[1:] or 'index.html')).read_bytes())

    def test_job_owner_beats_filename(self):
        watch = app.CupsLogWatch()
        watch.register_job(42, 'brother')
        watch.ingest_line('E [t] [Job 42] error writing Epson-January.pdf')
        self.assertIn('Epson-January.pdf', watch.recent_for_queue('brother')['detail'])
        watch.ingest_line('E [t] [Job 43] error writing Epson-January.pdf')
        self.assertIsNone(watch.recent_for_queue('epson'))
        watch.ingest_line('E [t] [Job 42] Filter failed on printer epson')
        self.assertIsNone(watch.recent_for_queue('epson'))


class QueueTest(unittest.TestCase):
    def test_slow_device_does_not_block_peer(self):
        release = threading.Event()
        def probe(queue):
            if queue == 'epson':
                release.wait(3)
            return {'printer-state': [3], 'printer-is-accepting-jobs': [True]}
        try:
            with patch.object(app, 'printer_attributes', side_effect=probe), \
                 patch.object(app, 'port_listening', return_value=True), \
                 patch.object(app, 'HEALTH_BUDGET', 0.3):
                ready, info, error = app.collect_health({'epson': '0', 'brother': '1'})
            self.assertEqual(ready, ['brother'])
            self.assertIsNone(error)
            self.assertEqual(info['epson']['state'], 'unknown')
        finally:
            release.set()

    def test_external_open_offline_and_manual_pause(self):
        calls = []
        gate = app.QueueGate({'epson': '0'}, runner=lambda cmd, **kw: calls.append(Path(cmd[0]).name),
                             sink=io.StringIO())
        attrs = {'printer-state': [3], 'printer-is-accepting-jobs': [True]}
        with patch.object(app, 'printer_attributes', return_value=attrs), \
             patch.object(app, 'queue_gate_ready', return_value=False) as online:
            gate.apply_once(reconcile=True)
            self.assertEqual(calls, ['cupsreject', 'cupsdisable'])
            online.return_value = True
            gate.apply_once(reconcile=True)
            attrs['printer-state'] = [5]
            calls.clear()
            gate.apply_once(reconcile=True)
            self.assertEqual(calls, [])
            online.return_value = False
            gate.apply_once(reconcile=True)
            online.return_value = True
            gate.apply_once(reconcile=True)
            self.assertEqual(calls, ['cupsreject', 'cupsdisable', 'cupsaccept'])

    def test_job_check_before_and_after_rejection(self):
        script = (ROOT / 'files/usr/sbin/ty-print').read_text()
        fn = script[script.index('queue_empty()'):script.index('guard_unbind()')]
        fn += """
timeout() {
    case "$2" in
        lpstat)
            case "$state" in
                busy) echo 'brother-9';;
                error) return 1;;
            esac;;
        /usr/sbin/cupsreject) echo rejected; state=$after;;
        *) return 1;;
    esac
}
state=$1 after=$2
freeze_queue 127.0.0.1:8631 brother
"""
        for before, after in [('idle', 'idle'), ('busy', 'idle'), ('error', 'idle'),
                              ('idle', 'busy'), ('idle', 'error')]:
            res = subprocess.run(['sh', '-s', '--', before, after], text=True, input=fn, capture_output=True)
            self.assertEqual(res.returncode == 0, before == after == 'idle', res.stderr)
            self.assertEqual('rejected' in res.stdout, before == 'idle')

    def test_same_model_swap(self):
        script = (ROOT / 'files/usr/sbin/ty-mobile').read_text().split('detect() {')[0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / 'usb/if0').mkdir(parents=True)
            (root / 'null').mkdir()
            (root / 'null/device').symlink_to(root / 'usb/if0')
            for field, value in {'idVendor':'04f9', 'idProduct':'01e9', 'product':'DCP-7040'}.items():
                (root / 'usb' / field).write_text(value)
            script = script.replace('/sys/class/usbmisc/', str(root) + '/')
            script += """
configured=$1
uci() {
    case "$3" in
        *.enabled|*.port) echo 1;;
        *.device) echo /dev/ty-printer1;;
        *.identity) echo "$configured";;
        *) return 1;;
    esac
}
readlink() {
    if [ "$2" = /dev/ty-printer1 ]; then echo /dev/null; else command readlink "$@"; fi
}
detect_slot brother 1 "$2"
"""
            for serial, configured, expected in [('A','A','A'), ('B','A','A'), ('B','B','A'),
                                                 ('B','B','B'), ('','',''), ('','A','A')]:
                (root / 'usb/serial').write_text(serial)
                def key(value):
                    return hashlib.sha256(('04f9:01e9:' + (value or str(root/'usb'))).encode()).hexdigest()
                res = subprocess.run(['sh', '-s', '--', key(configured), key(expected)],
                                     input=script, text=True, capture_output=True)
                self.assertEqual(res.returncode == 0, serial == configured == expected, res.stderr)

    def test_bounded_recovery(self):
        script = (ROOT / 'files/usr/sbin/ty-mobile').read_text()
        fn = script[script.index('supervise() {'):script.index('\ncase "${1:-}" in')]
        fn = fn.replace('/usr/sbin/ty-mobile run', 'simulate')
        fn += """
logger() { echo "$*" >&2; }
simulate() { echo run; return "$1"; }
sleep() { echo "delay $1"; }
supervise "$1"
"""
        for rc, attempts in [(0, 1), (1, 1), (75, 4)]:
            res = subprocess.run(['sh', '-es', '--', str(rc)], text=True, input=fn,
                                 capture_output=True, timeout=3)
            self.assertEqual(res.returncode, rc, res.stderr)
            self.assertEqual(res.stdout.splitlines().count('run'), attempts)
            if rc == 75:
                self.assertEqual(res.stdout.splitlines()[1::2], ['delay 2','delay 5','delay 15'])

    def test_unrelated_share_preserved(self):
        hotplug = (ROOT/'files/etc/hotplug.d/block/95-ty-storage').read_text()
        with tempfile.TemporaryDirectory() as tmp:
            script = hotplug.replace('/var/lock', tmp).replace('/etc/init.d/', 'mock_service ')
            script = script.replace('/etc/ksmbd/ksmbd.conf', 'cfg').replace('/usr/libexec/ty-storage ready', 'disk_ready')
            script = """
ACTION=add DEVNAME=sdc1
flock() { return 0; }
disk_ready() { return 1; }
uci() { [ "$3" = ksmbd.ty_share.path ] && echo /tmp/run/ty-usb/data/Shared; }
mock_service() { echo "$*"; }
""" + script
            (Path(tmp) / 'cfg').touch()
            res = subprocess.run(['sh', '-s'], cwd=tmp, input=script, text=True, capture_output=True, check=True)
            self.assertIn('ksmbd ty_refresh', res.stdout)
            self.assertNotIn('ksmbd stop', res.stdout)
            self.assertNotIn('wsdd2 stop', res.stdout)


class UpgradeTest(unittest.TestCase):
    def test_migrate_factory_only(self):
        script = (ROOT / 'files/etc/uci-defaults/99-ty-usb').read_text()
        fn = script[script.index('migrate_cups_policy()'):script.index('migrate_cups_policy /etc/')]
        digest = 'b24e5368e9736d9365e4a7e6fe955a70d16b8070d8f58173abb30c9d45472e2b'
        self.assertIn(digest, fn)
        old = b'old factory policy\n'
        fn = fn.replace(digest, hashlib.sha256(old).hexdigest())
        fn += '\nlogger() { echo "$*"; }\nmigrate_cups_policy live factory\n'
        with tempfile.TemporaryDirectory() as tmp:
            live = Path(tmp) / 'live'
            factory = Path(tmp) / 'factory'
            factory.write_bytes((ROOT / 'files/etc/cups/cupsd.conf').read_bytes())
            for original in (old, old + b'# local\n', factory.read_bytes()):
                live.write_bytes(original)
                result = subprocess.run(['sh', '-es'], input=fn, text=True, cwd=tmp,
                                        capture_output=True, check=True)
                self.assertEqual(live.read_bytes(), factory.read_bytes() if original == old else original)
                if original.startswith(old) and original != old:
                    self.assertIn('自定义', result.stdout)

    def test_unverifiable_rollback(self):
        script = (ROOT / 'files/usr/libexec/ty-storage').read_text()
        fn = script[script.index('rollback_bind()'):script.index('bind_disk()')]
        fn += """
role=data dev=/dev/sda1 base=/test
mount_status=$1 uci_status=$2
mounts() { return "$mount_status"; }
uci() {
    case "$*" in
        'commit fstab') return 0;;
        '-q show fstab') return "$uci_status";;
        *) return 1;;
    esac
}
rollback_bind
"""
        for mount, uci in [(1, 0), (0, 1), (1, 1)]:
            result = subprocess.run(['sh', '-s', '--', str(mount), str(uci)],
                                    text=True, capture_output=True, input=fn)
            self.assertEqual(result.returncode, 2)
            self.assertIn('无法核验', result.stderr)
            self.assertNotIn('已完整回滚', result.stderr)
