"""使用临时目录与模拟服务，验证固件启动、热插拔和打印失败路径。"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = ROOT / 'files'
PRINTER = (FILES / 'usr/sbin/ty-print').read_text().split('main() {')[0]
STORAGE = (FILES / 'usr/libexec/ty-storage').read_text().split('case "${1:-}" in')[0]


class ServiceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def shell(self, body, *args, success=True):
        result = subprocess.run(['sh', '-s', '--', *args], input=body, cwd=self.root,
                                env={'PATH': os.environ['PATH'], 'LC_ALL': 'C'},
                                text=True, capture_output=True, timeout=8)
        self.assertEqual(result.returncode == 0, success, result.stderr)
        return result.stdout.strip()

    def test_fstab_conflicts(self):
        mock = """
uci() {
    case "$2" in
        show) printf '%s\\n' 'fstab.@mount[0]=mount' 'fstab.external=mount';;
        get) case "$3" in
          *external.enabled) echo 0;;
          *.enabled) echo "$mock_state";;
          *.uuid) echo "$uuid";;
          *.target) echo "$dest";;
          *) return 1;;
        esac;;
    esac
}
mock_state=$1
uuid=$2
dest=$3
check_fstab abcd-1234 data /dev/sda1
"""
        code = STORAGE.replace('[ -f /etc/config/fstab ]', '[ -f "$PWD/fstab" ]') + mock
        (self.root / 'fstab').touch()
        self.shell(code, '0', 'ABCD-1234', '/mnt/other')
        self.shell(code, '1', 'ABCD-1234', '/mnt/other', success=False)
        self.shell(code, '1', '1111-2222', '/tmp/run/ty-usb/data', success=False)
        self.shell(code, '1', '1111-2222', '/mnt/other')

    def test_unmounted_logs(self):
        self.shell(STORAGE + '\nbase=$PWD\nvolume(){ return 1; }\nwrite_logs\n', success=False)
        self.assertFalse((self.root / 'logs').exists())

    def test_hotplug_removal(self):
        hotplug = (FILES / 'etc/hotplug.d/block/95-ty-storage').read_text()
        code = hotplug.replace('/var/lock', str(self.root)).replace('/etc/init.d/', 'mock_service ')
        code = code.replace('/usr/libexec/ty-storage ready', 'is_ready')
        out = self.shell("""
ACTION=remove
DEVNAME=sda1
flock() { return 0; }
is_ready() { return 1; }
uci() {
    case "$3" in
        *.ty_share.path) echo /tmp/run/ty-usb/data/Shared;;
        *.enabled) echo 1;;
        *.download_dir) echo /tmp/run/ty-usb/data/Downloads;;
    esac
}
mock_service() { echo "$1 $2"; }
""" + code)
        for service in ('ty-mobile', 'ty-logs', 'ksmbd', 'wsdd2', 'transmission'):
            self.assertIn(service + ' stop', out)
        self.assertNotIn(' start', out)

    def test_driver_models(self):
        port = self.root / 'lp0'
        (port / 'device').mkdir(parents=True)
        for product in ('EPSON L1218', 'L1210 Series', 'Brother DCP-7040'):
            (port / 'product').write_text(product)
            self.shell(PRINTER + '\nsys=$PWD\ndriver_only lp0\n')
        (port / 'product').write_text('Generic printer')
        self.shell(PRINTER + '\nsys=$PWD\ndriver_only lp0\n', success=False)

    def test_cups_readiness(self):
        setup = """
mkdir() { :; }
cupsd() { :; }
host_cups_running() { return 0; }
count=0
cups_ready() { [ "$count" -ge "$limit" ]; }
sleep() { count=$((count+1)); }
ensure_cups
echo "$count"
"""
        self.assertEqual(self.shell(PRINTER + '\nlimit=2\n' + setup), '2')
        self.shell(PRINTER + '\nlimit=10\n' + setup, success=False)

    def test_failed_queue_cleanup(self):
        xml = self.root / 'ty-ipp0.service'
        xml.touch()
        code = PRINTER.replace('/etc/avahi/services', str(self.root)).replace(
            '/etc/init.d/avahi-daemon restart 9>&-', 'echo refresh')
        code += """
ensure_cups() { return 1; }
queue_present() { return 0; }
logger() { echo warning; }
drop_ipp 0
"""
        self.assertIn('warning', self.shell(code, success=False))
        self.assertFalse(xml.exists())

    def test_queues_at_boot(self):
        text = (FILES / 'etc/uci-defaults/99-ty-usb').read_text()
        start = text.index('if [ -f /etc/cups/printers.conf ]')
        fragment = text[start:text.rindex(')')].replace('/etc/cups/printers.conf', 'printers.conf')
        fragment = fragment.replace('/etc/init.d/cupsd disable', 'echo disabled')
        fragment = fragment.replace('/etc/cups/classes.conf', 'classes.conf')
        (self.root / 'classes.conf').touch()
        conf = self.root / 'printers.conf'
        conf.write_bytes((FILES / 'etc/cups/printers.conf').read_bytes())
        self.assertEqual(self.shell(fragment), 'disabled')
        custom = '<Printer user>\\nDeviceURI socket://127.0.0.1:9101\\n</Printer>\\n'
        conf.write_text(custom)
        self.assertEqual(self.shell(fragment), '')
        self.assertEqual(conf.read_text(), custom)

    def test_missing_parameters(self):
        self.assertIn('ty-storage', self.shell((FILES / 'usr/libexec/ty-storage').read_text()
                      .replace(">&2", ">&1"), 'disk', success=False))


if __name__ == '__main__':
    unittest.main()
