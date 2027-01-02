"""复审回归。只使用合成数据和临时目录。"""
import gzip
import hashlib
import io
import threading
import time
import importlib.util
import json
import os
import re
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

            def inspect_image(data, devices, recovery, **kwargs):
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

    def test_rc6_avahi_sync_and_stable_instance(self):
        script = (ROOT / 'files/usr/sbin/ty-mobile').read_text()
        funcs = script[script.index('parse_ready_queues() {'):script.index('volume_id() {')]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / 'run').mkdir()
            (root / 'share').mkdir()
            (root / 'share/epson.service').write_text('e')
            (root / 'share/brother.service').write_text('b')
            patched = (
                funcs
                .replace('/var/run/', str(root / 'run') + '/')
                .replace('/usr/share/ty-mobile/', str(root / 'share') + '/')
                .replace('notify_avahi', 'echo RELOAD')
            )
            cmd = patched + '''
sync_avahi '{"queues":["epson"]}' 200 "epson brother"
echo "E=$( [ -L ''' + str(root / 'run/ty-epson.service') + ''' ] && echo 1 || echo 0 ) B=$( [ -L ''' + str(root / 'run/ty-brother.service') + ''' ] && echo 1 || echo 0 )"
sync_avahi '{"queues":["epson"]}' 200 "epson brother"
echo "SECOND_DONE"
sync_avahi '{"queues":["epson","brother"]}' 503 "epson brother"
echo "AFTER503_E=$( [ -L ''' + str(root / 'run/ty-epson.service') + ''' ] && echo 1 || echo 0 )"
sync_avahi '{"queues":["brother","epson"]}' 200 "brother"
echo "FILTER_E=$( [ -L ''' + str(root / 'run/ty-epson.service') + ''' ] && echo 1 || echo 0 ) B=$( [ -L ''' + str(root / 'run/ty-brother.service') + ''' ] && echo 1 || echo 0 )"
'''
            proc = subprocess.run(['sh', '-s'], input=cmd, text=True, check=True, capture_output=True)
            lines = proc.stdout.strip().splitlines()
            self.assertEqual(lines, ['RELOAD', 'E=1 B=0', 'SECOND_DONE', 'RELOAD', 'AFTER503_E=0', 'RELOAD', 'FILTER_E=0 B=1'])

        init_s = (ROOT / 'files/etc/init.d/ty-mobile').read_text()
        self.assertNotIn('ty-mobile detect', init_s)
        self.assertIn('uci -q get ty_mobile.main.epson', init_s)
        self.assertIn('uci -q get ty_mobile.main.brother', init_s)

        ty_print = (ROOT / 'files/usr/sbin/ty-print').read_text()
        self.assertIn('/etc/init.d/ty-mobile running', ty_print)
        self.assertIn('host_cups_running()', ty_print)
        self.assertIn('/jobs/etc/cupsd.conf', ty_print)
        self.assertNotIn('pidof cupsd >/dev/null', ty_print)

        # 行为级验证 host_cups_running() 忽略 chroot cupsd、命中宿主机 cupsd
        hcr_func = ty_print[ty_print.index('host_cups_running() {'):ty_print.index('cups_ready() {')]
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = Path(tmp).resolve()
            for pid, target, cmdline in [
                ('101', '/tmp/run/ty-root.abc', b'/usr/sbin/cupsd\x00-c\x00/jobs/etc/cupsd.conf\x00'),
                ('102', '/', b'/usr/sbin/cupsd\x00-c\x00/jobs/etc/cupsd.conf\x00'),
                ('103', '/', b'/usr/sbin/cupsd\x00-c\x00/etc/cups/cupsd.conf\x00'),
            ]:
                pdir = proc_root / pid
                pdir.mkdir()
                (pdir / 'root').symlink_to(target)
                (pdir / 'cmdline').write_bytes(cmdline)
            patched_hcr = hcr_func.replace('/proc/', str(proc_root) + '/')
            for pids, expect_rc in [('101', 1), ('102', 1), ('101 102', 1), ('101 103', 0)]:
                res = subprocess.run(
                    ['sh', '-s'],
                    input=f'pidof() {{ echo "{pids}"; }}\n{patched_hcr}\nhost_cups_running\n',
                    text=True, capture_output=True,
                )
                self.assertEqual(res.returncode, expect_rc, f'pids={pids}')

    def test_rc6_ty_storage_lock_and_rollback(self):
        storage = (ROOT / 'files/usr/libexec/ty-storage').read_text()
        self.assertIn('/var/lock/ty-usb/ty-disks.lock', storage)
        self.assertIn('flock -x 8', storage)
        self.assertIn('rollback_bind', storage)
        self.assertIn('exec 8>&-', storage)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / 'cfg').mkdir()
            (root / 'cfg/fstab').write_text('')
            (root / 'lock').mkdir()
            (root / 'mounts').write_text('')
            patched = (
                storage
                .replace('/tmp/run/ty-usb', str(root / 'usb'))
                .replace('/var/lock', str(root / 'lock'))
                .replace('/etc/config/fstab', str(root / 'cfg/fstab'))
                .replace('/usr/bin/umount', 'echo UMOUNT')
                .replace('/etc/init.d/ty-logs restart', 'echo LOGS_RESTART')
                .replace('is_block() { [ -b "$1" ]; }', 'is_block() { [ -n "$1" ]; }')
                .replace('mounts() { cat /proc/mounts; }', f'mounts() {{ cat "{root}/mounts"; }}')
            )
            preamble = f'''
flock() {{ return 0; }}
block() {{
    if [ "$1" = info ]; then
        echo '/dev/sda1: UUID="1234-5678" TYPE="ext4"'
    elif [ "$1" = mount ]; then
        echo '/dev/sda1 {root}/usb/data ext4 ro 0 0' > "{root}/mounts"
        return 0
    fi
}}
uci() {{ echo "UCI:$*"; if [ "$1" = "-q" ] && [ "$2" = get ]; then return 1; fi; }}
'''
            proc = subprocess.run(
                ['sh', '-s', 'disk', 'data', '1234-5678'],
                input=preamble + patched,
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn(f'UMOUNT {root}/usb/data', proc.stdout)
            self.assertIn('UCI:-q delete fstab.ty_data', proc.stdout)
            self.assertIn('UCI:commit fstab', proc.stdout)
            self.assertNotIn('LOGS_RESTART', proc.stdout)

    def test_rc6_fw_trailer_validation(self):
        def build(meta_obj, typ=1, pad=b'\x00\x00\x00'):
            meta = json.dumps(meta_obj).encode('utf-8')
            hdr = b'\x00' * 8 + meta
            body = b'FITDATA' * 10 + hdr
            crc = (zlib.crc32(body) ^ 0xffffffff) & 0xffffffff
            trailer = struct.pack('>4sIB3sI', b'FWx0', crc, typ, pad, len(hdr) + 16)
            return body + trailer

        version = {
            'dist': 'ImmortalWrt', 'version': 'SNAPSHOT', 'revision': 'r0-0d78d9f6',
            'target': 'taurus/generic', 'board': 'tianyi_tyfza1_2p5g',
        }
        meta = {'metadata_version': '1.1', 'compat_version': '1.0',
                'supported_devices': ['tianyi,tyfza1-2p5g'], 'version': version}
        good = build(meta)
        release.verify_fw_trailer(good, 'tianyi,tyfza1-2p5g')
        with self.assertRaises(ValueError):
            release.verify_fw_trailer(good, 'other,board')

        # P2-10: supported_devices 必须是字符串数组，拒绝字符串子串与字典
        bad_meta = [
            dict(meta, supported_devices='tianyi,tyfza1-2p5g-asic'),
            dict(meta, supported_devices={'tianyi,tyfza1-2p5g': False}),
            dict(meta, supported_devices=[]),
            dict(meta, supported_devices=['tianyi,tyfza1-2p5g', 1]),
            dict(meta, supported_devices=['tianyi,tyfza1-2p5g-asic']),
            dict(meta, supported_devices=['tianyi,tyfza1-2p5g', 'tianyi,tyfza1-2p5g-asic']),
            {k: v for k, v in meta.items() if k != 'supported_devices'},
        ]
        for bad in bad_meta:
            with self.subTest(meta=bad):
                with self.assertRaises(ValueError):
                    release.verify_fw_trailer(build(bad), 'tianyi,tyfza1-2p5g')
        # 关键字段类型与取值校验
        for key, value in [('target', 'other/target'), ('board', 'other_board'), ('dist', 1),
                           ('version', None), ('revision', ''), ('target', '')]:
            with self.subTest(field=key, value=value):
                broken = dict(version)
                broken[key] = value
                with self.assertRaises(ValueError):
                    release.verify_fw_trailer(build(dict(meta, version=broken)), 'tianyi,tyfza1-2p5g')
        with self.assertRaises(ValueError):
            release.verify_fw_trailer(build(dict(meta, version='1.1')), 'tianyi,tyfza1-2p5g')
        with self.assertRaises(ValueError):
            release.verify_fw_trailer(build(dict(meta, metadata_version='')), 'tianyi,tyfza1-2p5g')

        meta_bytes = json.dumps(meta).encode('utf-8')
        hdr = b'\x00' * 8 + meta_bytes
        body = b'FITDATA' * 10 + hdr
        bad_crc = body + struct.pack('>4sIB3sI', b'FWx0', 0x12345678, 1, b'\x00\x00\x00', len(hdr) + 16)
        with self.assertRaisesRegex(ValueError, 'CRC32'):
            release.verify_fw_trailer(bad_crc, 'tianyi,tyfza1-2p5g')
        wrong_pad = build(meta, pad=b'\x01\x00\x00')
        with self.assertRaises(ValueError):
            release.verify_fw_trailer(wrong_pad, 'tianyi,tyfza1-2p5g')


    def test_p1_01_prepare_and_queue_gate(self):
        # prepare() 初始即停用并拒收，避免门控生效前被直接 IPP 提交
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp)
            for key in ('brother', 'epson'):
                (jobs / (key + '.ppd')).write_text('test')
            old_root, old_jobs = app.ROOT, app.JOBS
            try:
                app.ROOT = jobs
                app.JOBS = jobs
                for name in ('cups-files.conf', 'cupsd.conf'):
                    (app.ROOT / name).write_bytes((ROOT / 'mobile-print/runtime' / name).read_bytes())
                app.prepare('192.168.33.1', {'brother': '1', 'epson': '0'})
                cfg = (app.JOBS / 'etc/printers.conf').read_text()
                for key in ('brother', 'epson'):
                    block = cfg.split('<Printer ' + key + '>')[1].split('</Printer>')[0]
                    self.assertIn('State Stopped', block)
                    self.assertIn('Accepting No', block)
            finally:
                app.ROOT, app.JOBS = old_root, old_jobs

        # 门控只切换目标队列：开放/停用单个队列，绝不重启共享 cupsd 或影响另一槽位
        with tempfile.TemporaryDirectory() as tmp:
            pjson = Path(tmp) / 'ports.json'
            calls = []

            def runner(cmd, **kwargs):
                calls.append(cmd)
                return None

            gate = app.QueueGate({'epson': '0', 'brother': '1'}, tcp_path=Path(tmp) / 'no-tcp',
                                  ports_path=pjson, runner=runner, sink=io.StringIO())
            pjson.write_text(json.dumps({'9100': True, '9101': False}))
            gate.apply_once()
            self.assertEqual(calls, [
                ['/usr/sbin/cupsenable', '-h', app.CUPS, 'epson'],
                ['/usr/sbin/cupsaccept', '-h', app.CUPS, 'epson'],
            ])
            self.assertTrue(gate.open['epson'])
            self.assertFalse(gate.open['brother'])
            self.assertFalse(any('cupsd' in ' '.join(cmd) for cmd in calls))

            calls.clear()
            pjson.write_text(json.dumps({'9100': False, '9101': True}))
            gate.apply_once()
            self.assertEqual(calls, [
                ['/usr/sbin/cupsreject', '-h', app.CUPS, 'epson'],
                ['/usr/sbin/cupsdisable', '-h', app.CUPS, 'epson'],
                ['/usr/sbin/cupsenable', '-h', app.CUPS, 'brother'],
                ['/usr/sbin/cupsaccept', '-h', app.CUPS, 'brother'],
            ])
            self.assertFalse(gate.open['epson'])
            self.assertTrue(gate.open['brother'])

            # 监控数据过期（>15s）时视为离线并停用
            calls.clear()
            stale = time.time() - 60
            os.utime(pjson, (stale, stale))
            gate.apply_once()
            self.assertEqual(calls, [
                ['/usr/sbin/cupsreject', '-h', app.CUPS, 'brother'],
                ['/usr/sbin/cupsdisable', '-h', app.CUPS, 'brother'],
            ])
            self.assertFalse(gate.open['brother'])

            # 切换失败时保持关闭状态并在下次重试
            pjson.write_text(json.dumps({'9100': True}))
            calls.clear()

            def failing(cmd, **kwargs):
                calls.append(cmd)
                raise subprocess.CalledProcessError(1, cmd, stderr=b'not authorized')

            gate.runner = failing
            gate.apply_once()
            self.assertEqual(len(calls), 1)
            # 切换未完成：状态标记为未知（None），下次必须重试
            self.assertIsNone(gate.open['epson'])
            gate.runner = runner
            calls.clear()
            gate.apply_once()
            self.assertTrue(gate.open['epson'])
            self.assertEqual(calls, [
                ['/usr/sbin/cupsenable', '-h', app.CUPS, 'epson'],
                ['/usr/sbin/cupsaccept', '-h', app.CUPS, 'epson'],
            ])
            # 稳定状态不重复发送命令
            calls.clear()
            gate.apply_once()
            self.assertEqual(calls, [])

    def test_p1_02_p910nd_stable_instance_names(self):
        script = (ROOT / 'files/etc/init.d/p910nd').read_text()
        self.assertIn('procd_open_instance "$section"', script)
        self.assertIsNone(re.search(r'procd_open_instance[ \t]*$', script, re.M))
        self.assertTrue((ROOT / 'files/etc/init.d/p910nd').stat().st_mode & 0o111)
        funcs = script[script.index('start_p910nd() {'):script.index('service_triggers()')]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dev0, dev1 = root / 'lp0', root / 'lp1'
            dev0.write_text('')
            dev1.write_text('')
            preamble = f"""
args=''
procd_open_instance() {{ echo "OPEN:$1"; }}
procd_set_param() {{ :; }}
procd_close_instance() {{ echo "CLOSE:$1"; }}
config_get() {{
	local var="$1" section="$2" opt="$3" def="${{4:-}}"
	case "$section.$opt" in
		ty0.device) eval "$var=\"{dev0}\"";;
		ty1.device) eval "$var=\"{dev1}\"";;
		*.port) eval "$var=${{section#ty}}";;
		*) eval "$var=\"$def\"";;
	esac
}}
config_get_bool() {{
	local var="$1" section="$2" opt="$3" def="${{4:-0}}"
	case "$opt" in
		enabled) eval "$var=1";;
		*) eval "$var=${{def:-0}}";;
	esac
}}
"""
            def opened():
                proc = subprocess.run(['sh', '-s'], input=preamble + funcs + '\nstart_p910nd ty0\nstart_p910nd ty1\n',
                                      text=True, capture_output=True, check=True)
                return [line.split(':', 1)[1] for line in proc.stdout.splitlines() if line.startswith('OPEN:')]
            # 两台在线：实例名固定为 UCI section
            self.assertEqual(opened(), ['ty0', 'ty1'])
            # 拔出槽位 0：槽位 1 的实例名仍是 ty1，不重编号为 instance1
            dev0.unlink()
            self.assertEqual(opened(), ['ty1'])
            # 重新插入槽位 0
            dev0.write_text('')
            dev1.unlink()
            self.assertEqual(opened(), ['ty0'])

    def test_p1_03_parse_ready_queues_all_inputs(self):
        script = (ROOT / 'files/usr/sbin/ty-mobile').read_text()
        funcs = script[script.index('parse_ready_queues() {'):script.index('sync_avahi() {')]
        cases = [
            ('{"queues":["epson"],"printers":{}}', 'epson\n'),
            ('{"queues":["brother"],"printers":{}}', 'brother\n'),
            ('{"queues":["epson","brother"],"printers":{}}', 'epson\nbrother\n'),
            ('{"queues":[],"printers":{}}', ''),
            ('{\n  "queues" : [\n    "brother",\n    "epson"\n  ]\n}', 'epson\nbrother\n'),
        ]
        # 回退路径：无 jsonfilter 时使用 POSIX 括号表达式 [^]]
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp))  # 空目录，不含 jsonfilter
            for body, expected in cases:
                proc = subprocess.run(['sh', '-s', '--', body], input=funcs + '\nparse_ready_queues "$1"\n',
                                      text=True, capture_output=True, check=True,
                                      env={'PATH': path + ':/usr/bin:/bin'})
                self.assertEqual(proc.stdout, expected, body)
        # 优先路径：存在 jsonfilter 时直接解析 @.queues[*]，空结果不再回退 awk
        with tempfile.TemporaryDirectory() as tmp:
            shim = Path(tmp) / 'jsonfilter'
            shim.write_text('#!/bin/sh\npython3 -c \'import json,sys; d=json.load(sys.stdin); [print(x) for x in d.get("queues", [])]\'\n')
            shim.chmod(0o755)
            for body, expected in cases:
                proc = subprocess.run(['sh', '-s', '--', body], input=funcs + '\nparse_ready_queues "$1"\n',
                                      text=True, capture_output=True, check=True,
                                      env={'PATH': tmp + ':/usr/bin:/bin'})
                self.assertEqual(proc.stdout, expected, body)
            # 顶层 queues 为空时不得因嵌套字段中的 "queues" 误命中
            nested = '{"queues": [], "other": {"queues": ["epson"]}}'
            proc = subprocess.run(['sh', '-s', '--', nested], input=funcs + '\nparse_ready_queues "$1"\n',
                                  text=True, capture_output=True, check=True,
                                  env={'PATH': tmp + ':/usr/bin:/bin'})
            self.assertEqual(proc.stdout, '', nested)
        # 语法层：禁用 [^\]] 歧义转义，改用 [^]]
        match_line = [line for line in script.splitlines() if 'match(buf,' in line][0]
        self.assertIn('[^]]', match_line)
        self.assertNotIn(r'[^\]', match_line)
        # POSIX grep -E 兼容性
        for body, _expected in cases[:4]:
            proc = subprocess.run(['grep', '-E', r'"queues"[[:space:]]*:[[:space:]]*\[[^]]*\]'],
                                  input=body, text=True, capture_output=True)
            self.assertEqual(proc.returncode, 0, body)

    def test_p2_01_host_cupsd_procd_instance(self):
        path = ROOT / 'files/etc/init.d/cupsd'
        script = path.read_text()
        self.assertTrue(path.stat().st_mode & 0o111)
        self.assertIn('USE_PROCD=1', script)
        self.assertIn('procd_open_instance host-cupsd', script)
        self.assertIn('procd_set_param command /usr/sbin/cupsd -f', script)
        self.assertNotIn('service_start', script)
        self.assertNotIn('service_stop', script)
        for mkdir_line in ('/var/run/cups', '/var/cache/cups', '/var/cups', '/var/spool/cups/tmp'):
            self.assertIn(mkdir_line, script)
        self.assertIn('procd_set_param file /etc/cups/cupsd.conf /etc/cups/cups-files.conf', script)
        self.assertIn('reload_service()', script)
        self.assertIn('procd_send_signal cupsd host-cupsd HUP', script)
        # ty-print 仍通过 init 脚本管理宿主 CUPS
        ty_print = (ROOT / 'files/usr/sbin/ty-print').read_text()
        self.assertIn('/etc/init.d/cupsd start', ty_print)
        self.assertIn('/etc/init.d/cupsd stop', ty_print)
        self.assertIn('/etc/init.d/cupsd enable', ty_print)
        self.assertIn('/etc/init.d/cupsd disable', ty_print)

    def test_p2_02_cleanup_monitor_stopped_before_avahi_revoke(self):
        script = (ROOT / 'files/usr/sbin/ty-mobile').read_text()
        cleanup = script.split('cleanup() {')[1].split('\n}\n')[0]
        monitor_wait = cleanup.index('wait "$port_mon"')
        link_rm = cleanup.index('rm -f "/var/run/ty-$q.service"')
        self.assertLess(monitor_wait, link_rm)
        self.assertLess(cleanup.index('notify_avahi'), cleanup.index('kill -TERM "$child"'))

    def test_p2_04_concurrent_cancel_single_execution_and_lock_free_reply(self):
        class TrackedLock:
            def __init__(self):
                self._lock = threading.Lock()
                self.held = False
            def __enter__(self):
                self._lock.acquire()
                self.held = True
                return self
            def __exit__(self, *_):
                self.held = False
                self._lock.release()

        lock = TrackedLock()
        receipts = {'tok': {'expires': app.time.monotonic() + 300, 'owner': 'web-abc', 'job': 'brother-1',
                            'queue': 'brother', 'job_id': 1, 'terminal': None}}
        server = type('S', (), {'receipts': receipts, 'receipts_lock': lock, 'queues': {'brother': '1'},
                                'logwatch': None})()
        replies = []
        reply_guard = threading.Lock()
        entered = threading.Event()
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            entered.set()
            time.sleep(0.3)
            return None

        def make_handler(ticket='tok'):
            handler = app.Handler.__new__(app.Handler)
            handler.server = server
            handler.headers = {'X-Print-Receipt': ticket}

            def reply(code, payload, mime='application/json'):
                with reply_guard:
                    replies.append((code, lock.held))
                return code
            handler.reply = reply
            return handler

        handlers = [make_handler(), make_handler()]
        threads = [threading.Thread(target=h.cancel) for h in handlers]
        with patch.object(app.subprocess, 'run', side_effect=fake_run):
            threads[0].start()
            self.assertTrue(entered.wait(3))
            threads[1].start()
            for thread in threads:
                thread.join(5)
        self.assertEqual(len(calls), 1)
        self.assertEqual(sorted(code for code, _ in replies), [200, 409])
        # 所有 HTTP 响应（含 403/409）均在释放 receipts_lock 后发送
        self.assertTrue(all(not held for _, held in replies))
        self.assertNotIn('tok', receipts)

        # 无效凭据 403 也不在持锁期间发送
        replies.clear()
        make_handler('missing').cancel()
        self.assertEqual(replies, [(403, False)])

        # 取消失败且任务未终态时恢复可重试状态
        receipts['retry'] = {'expires': app.time.monotonic() + 300, 'owner': 'web-abc', 'job': 'brother-2',
                             'queue': 'brother', 'job_id': 2, 'terminal': None}
        replies.clear()
        handler = make_handler('retry')
        with patch.object(app.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, ['cancel'])), \
             patch.object(app, 'query_job_status', return_value=(200, {'state': 'processing', 'done': False, 'message': '打印中'})):
            handler.cancel()
        self.assertEqual(replies[-1][0], 409)
        self.assertIn('retry', receipts)
        self.assertNotIn('canceling', receipts['retry'])

    def _storage_env(self, root, **flags):
        storage = (ROOT / 'files/usr/libexec/ty-storage').read_text()
        patched = (
            storage
            .replace('/tmp/run/ty-usb', str(root / 'usb'))
            .replace('/var/lock', str(root / 'lock'))
            .replace('/etc/config/fstab', str(root / 'cfg/fstab'))
            .replace('/usr/bin/umount', 'mock_umount')
            .replace('/etc/init.d/ty-logs restart', 'echo LOGS_RESTART')
            .replace('is_block() { [ -b "$1" ]; }', 'is_block() { [ -n "$1" ]; }')
            .replace('mounts() { cat /proc/mounts; }', f'mounts() {{ cat "{root}/mounts"; }}')
        )
        state = f'"{root}/state"'
        mounts = f'"{root}/mounts"'
        preamble = f"""
STATE={state}
MOUNTS={mounts}
COUNTER="{root}/commit-count"
DELETE_FAIL={flags.get('delete_fail', 0)}
COMMIT_FAIL_AFTER={flags.get('commit_fail_after', 99)}
UMOUNT_FAIL={flags.get('umount_fail', 0)}
MOUNT_FAIL={flags.get('mount_fail', 0)}
SET_FAIL={flags.get('set_fail', 0)}
flock() {{ return 0; }}
mock_umount() {{
	echo "UMOUNT $*"
	[ "$UMOUNT_FAIL" = 1 ] && return 1
	grep -v " {root}/usb/data " "$MOUNTS" > "$MOUNTS.tmp" 2>/dev/null
	mv "$MOUNTS.tmp" "$MOUNTS" 2>/dev/null
	return 0
}}
block() {{
	if [ "$1" = info ]; then
		echo '/dev/sda1: UUID="1234-5678" TYPE="ext4"'
	elif [ "$1" = mount ]; then
		[ "$MOUNT_FAIL" = 1 ] && return 1
		echo "/dev/sda1 {root}/usb/data ext4 ro 0 0" >> "$MOUNTS"
		return 0
	fi
}}
uci() {{
	echo "UCI:$*"
	case "$*" in
		*"get fstab.ty_data"*) [ -f "$STATE" ] && {{ echo 1; return 0; }}; return 1;;
		*"set fstab.ty_data=mount"*) [ "$SET_FAIL" = 1 ] && return 1; touch "$STATE"; return 0;;
		*"delete fstab.ty_data"*) [ "$DELETE_FAIL" = 1 ] && return 1; rm -f "$STATE"; return 0;;
		*"commit fstab"*)
			n=0
			[ -f "$COUNTER" ] && n=$(cat "$COUNTER")
			n=$((n + 1))
			echo "$n" > "$COUNTER"
			[ "$n" -gt "$COMMIT_FAIL_AFTER" ] && return 1
			return 0;;
	esac
	return 0
}}
"""
        return preamble + patched

    def test_p2_07_storage_rollback_partial_and_full(self):
        # 全败：回滚逐项记录残留，明确区分未完整回滚
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / 'cfg').mkdir()
            (root / 'cfg/fstab').write_text('')
            (root / 'lock').mkdir()
            (root / 'mounts').write_text('')
            code = self._storage_env(root, delete_fail=1, commit_fail_after=1, umount_fail=1)
            proc = subprocess.run(['sh', '-s', 'disk', 'data', '1234-5678'], input=code,
                                  text=True, capture_output=True)
            self.assertEqual(proc.returncode, 1)
            self.assertIn('UMOUNT', proc.stdout)
            self.assertIn('回滚存在残留', proc.stderr)
            self.assertIn('卸载失败', proc.stderr)
            self.assertIn('UCI 提交失败', proc.stderr)
            self.assertIn('挂载点仍占用', proc.stderr)
            self.assertIn('UCI 条目仍存在', proc.stderr)
            self.assertIn('回滚存在残留', proc.stderr)
            self.assertNotIn('LOGS_RESTART', proc.stdout)

        # 完整回滚：卸载成功、UCI 条目清除，提示已完整回滚
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / 'cfg').mkdir()
            (root / 'cfg/fstab').write_text('')
            (root / 'lock').mkdir()
            (root / 'mounts').write_text('')
            code = self._storage_env(root)
            proc = subprocess.run(['sh', '-s', 'disk', 'data', '1234-5678'], input=code,
                                  text=True, capture_output=True)
            self.assertEqual(proc.returncode, 1)
            self.assertIn('已完整回滚本次绑定配置', proc.stderr)
            self.assertNotIn('回滚存在残留', proc.stderr)
            self.assertFalse((root / 'state').exists())
            self.assertNotIn('/tmp/run/ty-usb/data', (root / 'mounts').read_text())

        # 写入 UCI 失败也进入统一回滚保护
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / 'cfg').mkdir()
            (root / 'cfg/fstab').write_text('')
            (root / 'lock').mkdir()
            (root / 'mounts').write_text('')
            code = self._storage_env(root, set_fail=1)
            proc = subprocess.run(['sh', '-s', 'disk', 'data', '1234-5678'], input=code,
                                  text=True, capture_output=True)
            self.assertEqual(proc.returncode, 1)
            self.assertIn('写入绑定配置失败', proc.stderr)
            self.assertIn('已完整回滚本次绑定配置', proc.stderr)

    def test_p2_08_lock_dir_root_only(self):
        for name in ('files/usr/sbin/ty-mobile', 'files/usr/sbin/ty-print',
                     'files/usr/libexec/ty-storage', 'files/etc/hotplug.d/block/95-ty-storage'):
            text = (ROOT / name).read_text()
            self.assertIn('/var/lock/ty-usb', text, name)
            self.assertNotIn('/var/lock/ty-mobile.lock', text)
            self.assertNotIn('/var/lock/ty-print.lock', text)
            self.assertNotIn('/var/lock/ty-disks.lock', text)
            self.assertIn('mkdir -m 0700 "$d"', text, name)
        storage = (ROOT / 'files/usr/libexec/ty-storage').read_text()
        func = storage[storage.index('lock_dir() {'):storage.index('write_bind_config() {')]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            code = func.replace('/var/lock', str(root)) + '\nlock_dir && echo OK\n'
            proc = subprocess.run(['sh', '-s'], input=code, text=True, capture_output=True)
            self.assertEqual(proc.stdout.strip(), 'OK')
            d = root / 'ty-usb'
            self.assertTrue(d.is_dir())
            self.assertEqual(oct(d.stat().st_mode & 0o777), '0o700')
            d.chmod(0o755)
            proc = subprocess.run(['sh', '-s'], input=code, text=True, capture_output=True)
            self.assertNotEqual(proc.returncode, 0)
            d.rmdir()
            d.symlink_to(root)
            proc = subprocess.run(['sh', '-s'], input=code, text=True, capture_output=True)
            self.assertNotEqual(proc.returncode, 0)

        # 并发首次创建：多个进程同时 mkdir 时后到者不得因 EEXIST 失败
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            code = func.replace('/var/lock', str(root)) + '\nlock_dir || exit 9\n'
            procs = [subprocess.Popen(['sh', '-s'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True) for _ in range(8)]
            for proc in procs:
                proc.stdin.write(code)
                proc.stdin.close()
            codes = [proc.wait(timeout=10) for proc in procs]
            for proc in procs:
                proc.stdout.close()
                proc.stderr.close()
            self.assertEqual(codes, [0] * 8)
            self.assertEqual(oct((root / 'ty-usb').stat().st_mode & 0o777), '0o700')

    def test_policy_persistence_keep_and_uci_commit(self):
        keep = (ROOT / 'files/lib/upgrade/keep.d/ty-usb').read_text().split()
        required = [
            '/etc/config/ty_mobile', '/etc/config/p910nd', '/etc/config/fstab',
            '/etc/config/samba4', '/etc/config/transmission',
            '/etc/cups/printers.conf', '/etc/cups/classes.conf', '/etc/cups/ppd',
            '/etc/cups/cupsd.conf', '/etc/cups/cups-files.conf',
            '/etc/avahi/services/ty-ipp0.service', '/etc/avahi/services/ty-ipp1.service',
            '/etc/avahi/services/ty-ipp2.service',
        ]
        for path in required:
            self.assertIn(path, keep)
        for path in keep:
            self.assertTrue(path.startswith('/etc/'), path)
            self.assertNotIn('/tmp/', path)
            self.assertNotIn('/var/', path)
        # ty-smb.service 是指向 /var/run 的内存易失符号链接，由 ksmbd 动态管理，不得固化
        self.assertNotIn('/etc/avahi/services/ty-smb.service', keep)
        # 所有配置变更必须落盘：含 uci set 的脚本必须存在对应 commit
        for name in ('files/usr/sbin/ty-print', 'files/usr/sbin/ty-mobile',
                     'files/usr/libexec/ty-storage', 'files/etc/uci-defaults/99-ty-usb'):
            text = (ROOT / name).read_text()
            self.assertIn('uci commit', text, name)
        self.assertIn('uci commit p910nd', (ROOT / 'files/usr/sbin/ty-print').read_text())
        self.assertIn('uci commit ty_mobile', (ROOT / 'files/usr/sbin/ty-mobile').read_text())
        storage = (ROOT / 'files/usr/libexec/ty-storage').read_text()
        for commit in ('uci commit fstab', 'uci commit transmission', 'uci commit ksmbd'):
            self.assertIn(commit, storage)
        # 首次升级迁移逻辑保持只替换出厂空白 printers.conf
        uci_defaults = (ROOT / 'files/etc/uci-defaults/99-ty-usb').read_text()
        self.assertIn('34039cc9c1304648483a66b38afb38d59d2c24510b6d38ab27e0e692510bc867', uci_defaults)
        self.assertIn('uci commit transmission', uci_defaults)

    def test_policy_trusted_lan_no_auth_restrictions(self):
        mobile = (ROOT / 'mobile-print/runtime/cupsd.conf').read_text()
        host = (ROOT / 'files/etc/cups/cupsd.conf').read_text()
        for cfg in (mobile, host):
            self.assertNotIn('AuthType', cfg)
            self.assertNotIn('Require user', cfg)
            self.assertNotIn('Deny from all', cfg)
            self.assertIn('Allow from localhost', cfg)
            self.assertIn('Allow from @IF(br-lan)', cfg)
        self.assertIn('Listen 127.0.0.1:8631', mobile)
        self.assertIn('<Location /admin>', mobile)
        self.assertIn('DefaultShared No', host)
        self.assertIn('ErrorLog syslog', (ROOT / 'files/etc/cups/cups-files.conf').read_text())
        # 保留 WAN 外网隔离
        nft = (ROOT / 'files/etc/nftables.d/35-ty-usb.nft').read_text()
        self.assertIn('8631, 8632', nft)
        self.assertIn('iifname != { "lo", "br-lan" }', nft)
        smoke = (ROOT / 'mobile-print/smoke.py').read_text()
        self.assertIn('application/ipp', smoke)
        self.assertIn('IPP_STATUS_NOT_ACCEPTING_JOBS = 0x0506', smoke)
        self.assertIn('assert code == IPP_STATUS_NOT_ACCEPTING_JOBS', smoke)


    def test_queue_gate_partial_failure_timeout_and_flip(self):
        """QueueGate：单条命令失败/超时后标记未知；即使目标反转也重新同步，稳定时不重复发送。"""
        with tempfile.TemporaryDirectory() as tmp:
            pjson = Path(tmp) / 'ports.json'
            pjson.write_text(json.dumps({'9100': False, '9101': True}))
            log = io.StringIO()
            calls = []

            def runner(cmd, **kwargs):
                calls.append(cmd)
                return None

            gate = app.QueueGate({'epson': '0', 'brother': '1'}, tcp_path=Path(tmp) / 'no-tcp',
                                  ports_path=pjson, runner=runner, sink=log)
            gate.apply_once()
            # 仅变化的 brother 收到命令，epson 保持停用且不受影响
            self.assertEqual(calls, [
                ['/usr/sbin/cupsenable', '-h', app.CUPS, 'brother'],
                ['/usr/sbin/cupsaccept', '-h', app.CUPS, 'brother'],
            ])
            self.assertTrue(gate.open['brother'])
            self.assertFalse(gate.open['epson'])
            calls.clear()
            gate.apply_once()
            self.assertEqual(calls, [])

            # 设备下线：cupsreject 成功、cupsdisable 失败（模拟部分成功后超时）
            pjson.write_text(json.dumps({'9100': False, '9101': False}))
            step = {'n': 0}

            def partial(cmd, **kwargs):
                calls.append(cmd)
                step['n'] += 1
                if step['n'] == 2:
                    raise subprocess.TimeoutExpired(cmd, 5, stderr=b'cupsd busy')
                return None

            gate.runner = partial
            calls.clear()
            gate.apply_once()
            self.assertEqual(calls, [
                ['/usr/sbin/cupsreject', '-h', app.CUPS, 'brother'],
                ['/usr/sbin/cupsdisable', '-h', app.CUPS, 'brother'],
            ])
            # 实际可能是“拒收但仍处于启用”，不能当作已完整停用
            self.assertIsNone(gate.open['brother'])
            self.assertIn('门控切换失败', log.getvalue())
            self.assertIn('TimeoutExpired', log.getvalue())
            self.assertIn('brother', log.getvalue())

            # 下一周期目标反转（设备立即恢复在线）：即使上一轮目标为 False，也必须重发开启命令
            pjson.write_text(json.dumps({'9100': False, '9101': True}))
            gate.runner = runner
            calls.clear()
            gate.apply_once()
            self.assertEqual(calls, [
                ['/usr/sbin/cupsenable', '-h', app.CUPS, 'brother'],
                ['/usr/sbin/cupsaccept', '-h', app.CUPS, 'brother'],
            ])
            self.assertTrue(gate.open['brother'])

            # 同一周期内若首个命令就失败，同样标记未知并在下周期重试
            pjson.write_text(json.dumps({'9100': False, '9101': False}))
            calls.clear()

            def first_fail(cmd, **kwargs):
                calls.append(cmd)
                raise subprocess.CalledProcessError(1, cmd, stderr=b'reject failed')

            gate.runner = first_fail
            gate.apply_once()
            self.assertEqual(calls, [['/usr/sbin/cupsreject', '-h', app.CUPS, 'brother']])
            self.assertIsNone(gate.open['brother'])
            gate.runner = runner
            calls.clear()
            gate.apply_once()
            self.assertEqual(calls, [
                ['/usr/sbin/cupsreject', '-h', app.CUPS, 'brother'],
                ['/usr/sbin/cupsdisable', '-h', app.CUPS, 'brother'],
            ])
            self.assertFalse(gate.open['brother'])
            calls.clear()
            gate.apply_once()
            self.assertEqual(calls, [])

    def test_split_probe_keeps_pure_json_for_parser(self):
        """ty-mobile 探活：curl -w '\n%{http_code}' 必须拆分状态行，仅纯 JSON 进入解析器。"""
        script = (ROOT / 'files/usr/sbin/ty-mobile').read_text()
        split_fn = script[script.index('split_probe() {'):script.index('parse_ready_queues() {')]
        parse_fn = script[script.index('parse_ready_queues() {'):script.index('volume_id() {')]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / 'run').mkdir()
            (root / 'share').mkdir()
            (root / 'share/epson.service').write_text('e')
            (root / 'share/brother.service').write_text('b')
            shim = root / 'jsonfilter'
            # 严格解析：带任何尾随垃圾（例如附加的 200 状态行）都会失败
            shim.write_text('#!/bin/sh\npython3 -c \'import json,sys; d=json.load(sys.stdin); [print(x) for x in d.get("queues", [])]\'\n')
            shim.chmod(0o755)
            patched = (
                split_fn + parse_fn
                .replace('/var/run/', str(root / 'run') + '/')
                .replace('/usr/share/ty-mobile/', str(root / 'share') + '/')
                .replace('notify_avahi', 'echo RELOAD')
            )
            env = {'PATH': str(root) + ':/usr/bin:/bin'}
            cases = [
                # 真实拼接格式：JSON + '\n' + 状态码
                ('{"queues":["brother"],"printers":{}}\n200', '200', 'brother\n', 'E=0 B=1'),
                ('{"queues":[],"printers":{}}\n503', '503', '', 'E=0 B=0'),
                # 异常状态码不得发布广播（即使正文声称有队列）
                ('{"queues":["brother"],"printers":{}}\n500', '500', 'brother\n', 'E=0 B=0'),
                ('{\n  "queues": ["epson", "brother"],\n  "printers": {}\n}\n200', '200',
                 'epson\nbrother\n', 'E=1 B=1'),
                ('', '', '', 'E=0 B=0'),
            ]
            for raw, code, parsed, links in cases:
                with self.subTest(raw=raw[:40]):
                    cmd = (
                        "probe_body='' probe_code=''\n"
                        'split_probe "$1"\n'
                        'echo "CODE=$probe_code"\n'
                        'parse_ready_queues "$probe_body"\n'
                        'sync_avahi "$probe_body" "$probe_code" "epson brother"\n'
                        "echo \"E=$( [ -L '" + str(root / 'run/ty-epson.service') + "' ] && echo 1 || echo 0 ) "
                        "B=$( [ -L '" + str(root / 'run/ty-brother.service') + "' ] && echo 1 || echo 0 )\"\n"
                    )
                    proc = subprocess.run(['sh', '-s', '--', raw], input=patched + cmd, text=True,
                                          capture_output=True, env=env)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    lines = proc.stdout.splitlines()
                    self.assertEqual(lines[0], 'CODE=' + code, proc.stdout)
                    end = next(i for i, line in enumerate(lines) if line.startswith('E='))
                    body_lines = [line for line in lines[1:end] if line != 'RELOAD']
                    self.assertEqual('\n'.join(body_lines) + ('\n' if body_lines else ''), parsed, proc.stdout)
                    self.assertEqual(lines[end], links, proc.stdout)
            # 探活主循环与首轮调用不得再把原始 $probe/$mp 传给 sync_avahi
            self.assertIn('split_probe "$probe"', script)
            self.assertIn('split_probe "$mp"', script)
            self.assertIn('sync_avahi "$probe_body" "$code" "$enabled_q"', script)
            self.assertIn('sync_avahi "$probe_body" "$probe_code" "$enabled_q"', script)
            self.assertNotIn('sync_avahi "$probe"', script)
            self.assertNotIn('sync_avahi "$mp"', script)

    def test_smoke_wait_ready_strictness_and_static_contract(self):
        """smoke.py：严格健康等待、非回环 LAN 地址与明确拒绝码断言。"""
        spec_smoke = importlib.util.spec_from_file_location('smoke_checks', ROOT / 'mobile-print/smoke.py')
        smoke = importlib.util.module_from_spec(spec_smoke)
        spec_smoke.loader.exec_module(smoke)

        online = (200, {
            'queues': ['brother'], 'service_error': None,
            'printers': {'brother': {'state': 'idle', 'ready': True, 'accepting': True, 'link': 'ok'}},
        })
        offline = (503, {
            'queues': [], 'service_error': None,
            'printers': {'brother': {'state': 'offline', 'ready': False, 'accepting': False, 'link': 'port_down'}},
        })

        class FakeTime:
            def __init__(self):
                self.now = 0.0
            def time(self):
                return self.now
            def sleep(self, seconds):
                self.now += seconds

        def run_wait(responses, expect, timeout=3):
            clock = FakeTime()
            queue = list(responses)

            def fake_health():
                value = queue.pop(0) if len(queue) > 1 else queue[0]
                if isinstance(value, Exception):
                    raise value
                return value

            with patch.object(smoke, 'time', clock), patch.object(smoke, 'health', side_effect=fake_health):
                try:
                    return smoke.wait_ready('brother', expect, timeout=timeout)
                except AssertionError as err:
                    return err

        # 复现监工场景：queues=[]、link=port_down 但 accepting=True → 不得提前成功
        premature = (503, {
            'queues': [], 'service_error': None,
            'printers': {'brother': {'state': 'offline', 'ready': False, 'accepting': True, 'link': 'port_down'}},
        })
        failed = run_wait([premature], False)
        self.assertIsInstance(failed, AssertionError)
        self.assertIn('port_down', str(failed))
        self.assertIn('最后观测', str(failed))
        # 缺字段、链路未知、调度器异常均不算已同步
        for bad in [
            (503, {'queues': [], 'printers': {'brother': {'link': 'port_down'}}}),
            (503, {'queues': [], 'service_error': None,
                   'printers': {'brother': {'state': 'unknown', 'ready': False, 'accepting': False, 'link': 'unknown'}}}),
            (503, {'queues': [], 'service_error': '打印调度服务暂未响应',
                   'printers': {'brother': {'state': 'offline', 'ready': False, 'accepting': False, 'link': 'port_down'}}}),
            ('not-json',),
            OSError('connection refused'),
        ]:
            result = run_wait([bad if not isinstance(bad, Exception) else bad], False)
            self.assertIsInstance(result, AssertionError, bad)
        # 合法离线/在线响应
        self.assertEqual(run_wait([premature, offline], False), offline[1])
        self.assertEqual(run_wait([online], True), online[1])
        # 正向必须完整：ready/accepting/link/state/queues 与 HTTP 200 缺一不可
        for bad_online in [
            (503, online[1]),
            (200, {'queues': [], 'service_error': None, 'printers': online[1]['printers']}),
            (200, {'queues': ['brother'], 'service_error': None,
                   'printers': {'brother': {'state': 'idle', 'ready': True, 'accepting': True, 'link': 'port_down'}}}),
            (200, {'queues': ['brother'], 'service_error': None,
                   'printers': {'brother': {'ready': True, 'accepting': True, 'link': 'ok'}}}),
        ]:
            self.assertIsInstance(run_wait([bad_online], True, timeout=1), AssertionError, bad_online)

        source = (ROOT / 'mobile-print/smoke.py').read_text()
        self.assertNotIn("web = '127.0.0.2'", source)
        self.assertNotEqual(smoke.LAN, '127.0.0.2')
        self.assertFalse(smoke.LAN.startswith('127.'))
        self.assertIn('IPP_STATUS_NOT_ACCEPTING_JOBS = 0x0506', source)
        self.assertIn('last-document', source)
        self.assertIn("b'\\x00'", source)
        self.assertIn('job_attrs', source)
        self.assertIn("body += b'\\x02'", source)
        self.assertIn("cancel_test('127.0.0.1')", source)
        self.assertIn('cancel_test(web)', source)
        self.assertIn('OP_CANCEL_JOBS', source)
        self.assertIn('OP_CANCEL_MY_JOBS', source)
        workflow = (ROOT / '.github/workflows/mobile-print-builder.yml').read_text()
        self.assertIn('nsenter', workflow)
        self.assertIn('br-lan', workflow)
        self.assertNotIn('ty-mobile:local 127.0.0.2', workflow)

    def test_release_images_multi_profile_board_validation(self):
        """release_images：按 stage 当前 board 校验元数据，多 profile/all 不再硬编码 TYFZA1。"""
        version = {
            'dist': 'ImmortalWrt', 'version': 'SNAPSHOT', 'revision': 'r0-0d78d9f6',
            'target': 'taurus/generic', 'board': 'tianyi_tyfza1_2p5g',
        }

        def build(meta_obj):
            meta = json.dumps(meta_obj).encode('utf-8')
            hdr = b'\x00' * 8 + meta
            body = b'FITDATA' * 10 + hdr
            crc = (zlib.crc32(body) ^ 0xffffffff) & 0xffffffff
            return body + struct.pack('>4sIB3sI', b'FWx0', crc, 1, b'\x00\x00\x00', len(hdr) + 16)

        ty = {'metadata_version': '1.1', 'compat_version': '1.0',
              'supported_devices': ['tianyi,tyfza1-2p5g'], 'version': version}
        other_board = 'youhua_pt1500_h10_2p5g'
        other_version = dict(version, board=other_board)
        other = {'metadata_version': '1.1', 'compat_version': '1.0',
                 'supported_devices': ['youhua,pt1500-h10-2p5g'], 'version': other_version}
        # TYFZA1 保持默认精确校验
        release.verify_fw_trailer(build(ty), 'tianyi,tyfza1-2p5g')
        mixed = ['tianyi,tyfza1-2p5g', 'tianyi,tyfza1-2p5g-asic']
        with self.assertRaisesRegex(ValueError, 'supported_devices'):
            release.verify_fw_trailer(build(dict(ty, supported_devices=mixed)), mixed[0], profile_devices=mixed)
        with self.assertRaisesRegex(ValueError, 'supported_devices'):
            release.verify_fw_trailer(build(ty), mixed[0], profile_devices=mixed)
        with self.assertRaisesRegex(ValueError, 'board'):
            release.verify_fw_trailer(build(other), 'youhua,pt1500-h10-2p5g')
        # 其他机型按自身 board/compatible 校验
        release.verify_fw_trailer(build(other), 'youhua,pt1500-h10-2p5g', board=other_board)
        with self.assertRaisesRegex(ValueError, 'board'):
            release.verify_fw_trailer(build(ty), 'tianyi,tyfza1-2p5g', board=other_board)
        with self.assertRaisesRegex(ValueError, 'supported_devices'):
            release.verify_fw_trailer(build(other), 'tianyi,tyfza1-2p5g', board=other_board)

        # stage 多 profile（all）：按各自 board 与 supported_devices 调用 verify_fit
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            entries = {}
            for label, fname in [('ty', 'a-sysupgrade.itb'), ('other', 'b-sysupgrade.itb')]:
                data = fname.encode()
                (base / fname).write_bytes(data)
                entries[label] = dict(type='sysupgrade', name=fname, size=len(data),
                                      sha256=hashlib.sha256(data).hexdigest())
            meta = {'profiles': {
                'tianyi_tyfza1_2p5g': {'supported_devices': ['tianyi,tyfza1-2p5g'], 'images': [entries['ty']]},
                other_board: {'supported_devices': ['youhua,pt1500-h10-2p5g'], 'images': [entries['other']]},
            }}
            (base / 'profiles.json').write_text(json.dumps(meta))
            (base / 'sha256sums').write_text(''.join(
                hashlib.sha256(f.read_bytes()).hexdigest() + ' *' + f.name + '\n' for f in base.iterdir()))
            seen = []

            def fake_verify(data, devices, recovery, board=None, target=None):
                seen.append((board, tuple(devices), recovery, target))

            out = base / 'out'
            with patch.object(release, 'verify_fit', side_effect=fake_verify):
                release.stage(base, out, 'all')
            self.assertEqual(seen, [
                ('tianyi_tyfza1_2p5g', ('tianyi,tyfza1-2p5g',), False, release.TARGET),
                (other_board, ('youhua,pt1500-h10-2p5g',), False, release.TARGET),
            ])
            # 仅含非 TYFZA1 机型的 all 打包不再因硬编码 TYFZA1 失败
            only_other = {'profiles': {other_board: meta['profiles'][other_board]}}
            (base / 'profiles.json').write_text(json.dumps(only_other))
            (base / 'sha256sums').write_text(''.join(
                hashlib.sha256(f.read_bytes()).hexdigest() + ' *' + f.name + '\n'
                for f in base.iterdir() if f.name != 'out'))
            out2 = base / 'out2'
            seen.clear()
            with patch.object(release, 'verify_fit', side_effect=fake_verify):
                release.stage(base, out2, 'all')
            self.assertEqual(seen, [(other_board, ('youhua,pt1500-h10-2p5g',), False, release.TARGET)])
            # 指定单个非 TYFZA1 profile 也可正确筛选
            out3 = base / 'out3'
            seen.clear()
            with patch.object(release, 'verify_fit', side_effect=fake_verify):
                release.stage(base, out3, other_board)
            self.assertEqual(list(json.loads((out3 / 'profiles.json').read_text())['profiles']), [other_board])
            self.assertEqual(seen, [(other_board, ('youhua,pt1500-h10-2p5g',), False, release.TARGET)])


if __name__ == '__main__':
    unittest.main()
