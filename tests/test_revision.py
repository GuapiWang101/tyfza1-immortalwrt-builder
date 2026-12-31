"""复审回归。只使用合成数据和临时目录。"""
import gzip
import hashlib
import importlib.util
import json
import os
import struct
import sys
import subprocess
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
import release_images as release

spec = importlib.util.spec_from_file_location('rc_mobile', ROOT / 'mobile-print/runtime/main.py')
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)


class RevisionTest(unittest.TestCase):
    def test_mobile_types(self):
        for actual, signature in app.FORMATS.items():
            for supplied in ('', None, 'application/octet-stream', actual):
                self.assertEqual(app.document_type(supplied, signature), actual)
            self.assertIsNone(app.document_type(actual, b'not a document'))
        self.assertEqual(app.document_type('image/jpg', app.FORMATS['image/jpeg']), 'image/jpeg')
        self.assertIsNone(app.document_type('image/jpeg', b'%PDF-'))

    def test_cancel_once(self):
        handler = app.Handler.__new__(app.Handler)
        handler.server = type('TestServer', (), {'receipts': {'first': (42, 'user', 'brother-2')}})()
        handler.reply = lambda code, _: code
        with patch.object(app.time, 'monotonic', return_value=1), patch.object(app.subprocess, 'run') as call:
            handler.headers = {}
            self.assertEqual(handler.cancel(), 403)
            call.assert_not_called()
            handler.headers = {'X-Print-Receipt': 'first'}
            self.assertEqual(handler.cancel(), 200)
            self.assertEqual(handler.cancel(), 403)
            call.assert_called_once()
            self.assertEqual(call.call_args.args[0][-3:], ['-U', 'user', 'brother-2'])

    def test_expired_cancel(self):
        handler = app.Handler.__new__(app.Handler)
        handler.server = type('TestServer', (), {'receipts': {'old': (-1, 'old', 'epson-1')}})()
        handler.reply = lambda code, _: code
        handler.headers = {'X-Print-Receipt': 'old'}
        self.assertEqual(handler.cancel(), 403)

    def test_kernel_stub(self):
        empty = bytearray(4096)
        empty[56:60] = b'ARMd'
        with self.assertRaisesRegex(ValueError, 'ARM64'):
            release.kernel_bytes(gzip.compress(empty))
        with self.assertRaisesRegex(ValueError, 'ARM64'):
            release.kernel_bytes(gzip.compress(empty + bytes(1024*1024)))

    def test_fit_hash_mismatch(self):
        part = b'arm64 image'
        nodes = {'/images/kernel-1': {'data': part},
                 '/images/kernel-1/hash-1': {'algo': b'crc32\0', 'value': struct.pack('>I', zlib.crc32(part))},
                 '/images/kernel-1/hash-2': {'algo': b'sha1\0', 'value': hashlib.sha1(part).digest()}}
        self.assertEqual(release.payload(b'', nodes, '/images/kernel-1'), part)
        for name in ('hash-1', 'hash-2'):
            with self.subTest(name=name):
                with patch.dict(nodes['/images/kernel-1/' + name], value=b'bad'):
                    with self.assertRaisesRegex(ValueError, '校验失败'):
                        release.payload(b'', nodes, '/images/kernel-1')

    def test_release_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / 'orphan.itb').write_bytes(b'not for release')
            entries = []
            for label, filename in [('sysupgrade', 'example-sysupgrade.itb'),
                                    ('kernel', 'example-initramfs-recovery.itb')]:
                b = label.encode()
                (base / filename).write_bytes(b)
                entries.append(dict(type=label, name=filename, size=len(b), sha256=hashlib.sha256(b).hexdigest()))
            meta = {'profiles': {release.BOARD: {'supported_devices':['test'], 'images':entries}}}
            (base / 'profiles.json').write_text(json.dumps(meta))
            (base / 'sha256sums').write_text(''.join(
                hashlib.sha256(f.read_bytes()).hexdigest() + ' *' + f.name + '\n' for f in base.iterdir()))

            def inspect_image(data, devices, recovery):
                if recovery:
                    raise ValueError('无内核')

            output = base / 'out'
            with patch.object(release, 'verify_fit', side_effect=inspect_image):
                release.stage(base, output, 'all')
                self.assertEqual({f.name for f in output.iterdir()},
                                 {'profiles.json', 'example-sysupgrade.itb', 'sha256sums'})
                self.assertNotIn('recovery', (output/'profiles.json').read_text())
                self.assertNotIn('recovery', (output/'sha256sums').read_text())
                for line in (output/'sha256sums').read_text().splitlines():
                    digest, name = line.split(' *')
                    self.assertEqual(hashlib.sha256((output/name).read_bytes()).hexdigest(),digest)
                (base / 'example-sysupgrade.itb').write_bytes(b'corrupt')
                with self.assertRaisesRegex(ValueError, 'SHA256'):
                    release.stage(base, base/'invalid', release.BOARD)

    def test_hotplug_only_lost_device(self):
        hotplug = (ROOT / "files/etc/hotplug.d/block/95-ty-storage").read_text()
        section = hotplug[hotplug.index('if [ "$ACTION" = remove'):hotplug.index('exec 8>&-')]
        section = section.replace('/proc/mounts', 'mounts').replace('/usr/bin/umount', 'echo unmount')
        section = section.replace('[ ! -b "/dev/$DEVNAME" ]', '[ "$gone" = 1 ]')
        section = section.replace('[ ! -b "$mounted" ]', '[ "$gone" = 1 ]')
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'mounts').write_text('/dev/sda1 /tmp/run/ty-usb/data ext4 rw 0 0\n')
            command = '''
ACTION=remove
DEVNAME=$1
gone=$2
uci() { echo "/tmp/run/ty-usb/$role"; }
''' + section
            for name, gone, expected in [('sda1','1','unmount -l /tmp/run/ty-usb/data'),
                                         ('sdb1','1',''), ('sda1','0','')]:
                proc = subprocess.run(['sh','-s','--',name,gone], input=command, cwd=tmp,
                                      text=True, check=True, capture_output=True)
                self.assertEqual(proc.stdout.strip(),expected)

    def test_cleanup_requires_same_volume(self):
        script = (ROOT / 'files/usr/sbin/ty-mobile').read_text()
        funcs = script.split('cleanup() {')[0]
        for current, ready in [('8:1', '1'), ('8:2', '0')]:
            command = funcs + '''
volume=8:1
bound_role=data
volume_id() { echo "$current"; }
ready() { return "$disk_status"; }
mountpoint() { echo unexpected; }
root=/tmp/test
clear_jobs
'''
            command = command.replace('/usr/libexec/ty-storage ready', 'ready')
            proc = subprocess.run(['sh','-s'], text=True, input=command, capture_output=True,
                                  env={'current': current, 'disk_status': ready})
            self.assertEqual(proc.stdout, '')
            self.assertEqual(proc.returncode, 1, proc.stderr)

    def test_no_cross_workflow_cache(self):
        for name in ('toolchain-builder', 'openwrt-builder'):
            workflow = (ROOT / '.github/workflows' / (name + '.yml')).read_text()
            self.assertNotIn('toolchain-v3-', workflow)
            self.assertEqual(workflow.count('key: toolchain-v4-'), 2)

    def test_hotplug_custom_transmission_dir_does_not_skip_tail(self):
        hotplug = (ROOT / 'files/etc/hotplug.d/block/95-ty-storage').read_text()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / 'mounts').write_text('/dev/sda1 /tmp/run/ty-usb/data ext4 rw 0 0\n')
            code = (
                hotplug
                .replace('/var/lock', str(root))
                .replace('/etc/init.d/', 'mock_service ')
                .replace('/usr/libexec/ty-storage ready', 'is_ready')
                .replace('/proc/mounts', str(root / 'mounts'))
                .replace('/usr/bin/umount', 'echo unmount')
                .replace('[ ! -b "/dev/$DEVNAME" ]', '[ "$gone" = 1 ]')
                .replace('[ ! -b "$mounted" ]', '[ "$gone" = 1 ]')
            )
            preamble = """
flock() { return 0; }
logger() { echo "log:$*"; }
is_ready() { [ "$1" = data ] && [ "$data_ready" = 1 ]; }
uci() {
    case "$3" in
        ty_mobile.main.enabled) echo 0;;
        ksmbd.ty_share.path) echo /tmp/run/ty-usb/data/Shared;;
        'transmission.@transmission[0].enabled') echo 1;;
        'transmission.@transmission[0].download_dir') echo /mnt/other;;
        fstab.ty_data.target) echo /tmp/run/ty-usb/data;;
        fstab.ty_logs.target) echo /tmp/run/ty-usb/logs;;
        *) return 1;;
    esac
}
mock_service() {
    if [ "$2" = running ]; then return 1; fi
    echo "$1 $2"
}
"""
            add_proc = subprocess.run(
                ['sh', '-s'], input=preamble + code, cwd=root, text=True, check=True, capture_output=True,
                env={'PATH': os.environ['PATH'], 'ACTION': 'add', 'DEVNAME': 'sda1', 'gone': '0', 'data_ready': '1'},
            )
            self.assertIn('transmission stop', add_proc.stdout)
            self.assertIn('ksmbd start', add_proc.stdout)
            self.assertIn('wsdd2 start', add_proc.stdout)

            rem_proc = subprocess.run(
                ['sh', '-s'], input=preamble + code, cwd=root, text=True, check=True, capture_output=True,
                env={'PATH': os.environ['PATH'], 'ACTION': 'remove', 'DEVNAME': 'sda1', 'gone': '1', 'data_ready': '0'},
            )
            self.assertIn('transmission stop', rem_proc.stdout)
            self.assertIn('unmount -l /tmp/run/ty-usb/data', rem_proc.stdout)

    def test_force_rebuild_guards_cache(self):
        wf = (ROOT / '.github/workflows/toolchain-builder.yml').read_text()
        self.assertIn('actions: write', wf)
        restore_idx = wf.index('- name: 恢复工具链缓存')
        clean_idx = wf.index('- name: 清理同键旧缓存')
        save_idx = wf.index('- name: 保存工具链缓存')
        self.assertIn("if: env.FORCE_REBUILD != 'true'", wf[restore_idx:restore_idx + 200])
        self.assertLess(restore_idx, clean_idx)
        self.assertLess(clean_idx, save_idx)
        self.assertIn("env.FORCE_REBUILD == 'true'", wf[clean_idx:save_idx])

    def test_cancel_cleanup_on_expired_and_409_and_keep_on_503(self):
        handler = app.Handler.__new__(app.Handler)
        handler.reply = lambda code, _: code
        handler.server = type('TestServer', (), {
            'queues': {'brother': '1'},
            'receipts': {
                'exp': (1, 'u1', 'brother-1'),
                'gone': (99, 'u2', 'brother-2'),
                'tmp': (99, 'u3', 'brother-3'),
            }
        })()
        with patch.object(app.time, 'monotonic', return_value=10):
            handler.headers = {'X-Print-Receipt': 'exp'}
            self.assertEqual(handler.cancel(), 403)
            self.assertNotIn('exp', handler.server.receipts)

            handler.headers = {'X-Print-Receipt': 'gone'}
            with patch.object(app.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, ['cancel'])), \
                 patch.object(app, 'query_job_status', return_value=(404, {'done': True, 'message': '任务记录已过期'})):
                self.assertEqual(handler.cancel(), 409)
            self.assertNotIn('gone', handler.server.receipts)

            handler.headers = {'X-Print-Receipt': 'tmp'}
            with patch.object(app.subprocess, 'run', side_effect=subprocess.TimeoutExpired(['cancel'], 5)):
                self.assertEqual(handler.cancel(), 503)
            self.assertIn('tmp', handler.server.receipts)

    def test_zero_and_oversize_content_length(self):
        from email.message import Message

        def post(length_value):
            handler = app.Handler.__new__(app.Handler)
            handler.path = '/api/print/brother/1'
            handler.server = type('TestServer', (), {'queues': {'brother': '1'}, 'hosts': {'192.168.1.1:8632'}})()
            msg = Message()
            msg['Host'] = '192.168.1.1:8632'
            msg['Origin'] = 'http://192.168.1.1:8632'
            msg['X-Print-Request'] = 'local'
            msg['Content-Length'] = length_value
            handler.headers = msg
            handler.reply = lambda code, _: code
            return handler.do_POST()

        self.assertEqual(post('0'), 400)
        self.assertEqual(post('abc'), 400)
        self.assertEqual(post(str(app.LIMIT + 1)), 413)

    def test_release_profile_filter_and_compression_and_offset_align(self):
        with self.assertRaisesRegex(ValueError, '未知内核压缩格式'):
            release.kernel_bytes(b'raw', b'lzma')
        blob = b'\xd0\x0d\xfe\xed' + struct.pack('>I', 5) + b'ABCD'
        nodes = {
            '/images/k': {'data-offset': struct.pack('>I', 0), 'data-size': struct.pack('>I', 4)},
            '/images/k/hash-1': {'algo': b'sha1\0', 'value': hashlib.sha1(b'ABCD').digest()},
        }
        self.assertEqual(release.payload(blob, nodes, '/images/k'), b'ABCD')

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            entries_a, entries_b = [], []
            for label, fname, target in [
                ('sysupgrade', 'a-sysupgrade.itb', entries_a),
                ('sysupgrade', 'b-sysupgrade.itb', entries_b),
            ]:
                data = fname.encode()
                (base / fname).write_bytes(data)
                target.append(dict(type=label, name=fname, size=len(data), sha256=hashlib.sha256(data).hexdigest()))
            meta = {'profiles': {
                release.BOARD: {'supported_devices': ['a'], 'images': entries_a},
                'other_board': {'supported_devices': ['b'], 'images': entries_b},
            }}
            (base / 'profiles.json').write_text(json.dumps(meta))
            (base / 'sha256sums').write_text(''.join(
                hashlib.sha256(f.read_bytes()).hexdigest() + ' *' + f.name + '\n' for f in base.iterdir()))
            out = base / 'out'
            with patch.object(release, 'verify_fit', return_value=None):
                release.stage(base, out, release.BOARD)
            self.assertEqual(list(json.loads((out / 'profiles.json').read_text())['profiles']), [release.BOARD])
            self.assertEqual({f.name for f in out.iterdir()}, {'profiles.json', 'a-sysupgrade.itb', 'sha256sums'})

    def test_ty_mobile_cleanup_order_and_lock_and_no_iptv(self):
        script = (ROOT / 'files/usr/sbin/ty-mobile').read_text()
        cleanup_body = script.split('cleanup() {')[1].split('\n}\n')[0]
        self.assertLess(cleanup_body.index('umount -l "$root/tmp"'), cleanup_body.index('clear_jobs'))
        self.assertNotIn('flock -w', script)
        self.assertIn('until flock -n 8; do', script)
        self.assertIn('ports.json', script)
        self.assertFalse((ROOT / 'files/www/iptv.m3u8').exists())


if __name__ == '__main__':
    unittest.main()
