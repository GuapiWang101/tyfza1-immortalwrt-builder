"""在临时目录替换硬件边界，实际执行固件中的 shell 判断。"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
FILES = ROOT / "files"
STORAGE = (FILES / "usr/libexec/ty-storage").read_text()
PRINT = (FILES / "usr/sbin/ty-print").read_text().split("main() {")[0]


class UsbTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.mock = r"""
base=$PWD
mounts() { printf '%s %s/%s ext4 %s 0 0\n' "$devname" "$base" "$role" "$mode"; }
is_block() { [ "$1" = /dev/sda1 ]; }
block() { printf '/dev/sda1: UUID="%s" TYPE="ext4"\n' "$actual"; }
uci() {
    case "$3" in
        fstab.ty_*.target) echo "$base/$role";;
        fstab.ty_*.enabled|*.config_overwrite) echo 1;;
        fstab.ty_*.uuid) echo ABCD-1234;;
        *.download_dir) echo "$base/$role/$folder";;
        *.incomplete_dir) echo "$base/$role/.ty-incomplete";;
        *.config_dir) echo "$base/$role/.ty-bt";;
        *.user|*.group) echo transmission;;
        *.rpc_port) echo 9091;;
        *.rpc_username) echo local;;
        *.rpc_password) [ "$configured" = yes ] && echo configured;;
        *.rpc_authentication_required) echo "$auth";;
        *.watch_dir_enabled|*.port_forwarding_enabled) echo false;;
        *) return 1;;
    esac
}
"""

    def shell(self, script, *args, ok=True, **env):
        result = subprocess.run(
            ["sh", "-s", "--", *args], text=True, input=script, cwd=self.root,
            env=dict(os.environ, **env), capture_output=True, timeout=5)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result.stdout.strip()

    def guard(self, ok=True, **overrides):
        defaults = dict(role="data", mode="rw", actual="ABCD-1234", devname="/dev/sda1",
                        folder="Downloads", auth="true", configured="yes")
        defaults.update(overrides)
        entry = 'case "${1:-}" in'
        self.assertEqual(STORAGE.count(entry), 1)
        self.shell(STORAGE.replace(entry, self.mock + entry), "guard", "cfg01", ok=ok, **defaults)

    def test_valid_mounts(self):
        self.guard()
        self.guard(role="logs")

    def test_wrong_mounts(self):
        for key, val in [("actual", "EF00-7777"), ("mode", "ro"), ("devname", "overlay"),
                         ("role", "root"), ("folder", "../Downloads"), ("devname", "")]:
            with self.subTest(key=key, value=val):
                self.guard(False, **{key: val})

    def test_symlink(self):
        (self.root / "data").mkdir()
        (self.root / "data/Downloads").symlink_to(self.root)
        self.guard(False)

    def test_stacked_mounts(self):
        for name, mode in [('tmpfs', 'rw'), ('/dev/sdb1', 'ro'), ('/dev/sdb1', 'rw')]:
            with self.subTest(device=name, mode=mode):
                self.guard(False, devname='/dev/sda1 ' + str(self.root / 'data') + ' ext4 rw 0 0\n' + name,
                           mode=mode)

    def test_auth(self):
        self.guard(False, auth="false")
        self.guard(False, configured="no")

    def printer(self, name, serial):
        parent = self.root / name
        (parent / "interface").mkdir(parents=True)
        (parent / "device").symlink_to(parent / "interface")
        (parent / "idVendor").write_text("04b8")
        (parent / "idProduct").write_text("0010")
        if serial:
            (parent / "serial").write_text(serial)
        (self.root / "dev").mkdir(exist_ok=True)
        (self.root / "dev" / name).symlink_to("/dev/null")

    def test_multi_printer(self):
        self.printer("lp0", "A")
        self.printer("lp1", "B")
        self.printer("lp2", "")
        setup = """
sys=$PWD
usb=$PWD/dev
logger() { echo '重复设备' >&2; }
"""
        key = self.shell(PRINT + setup + "identity lp0")
        self.assertEqual(len(key), 64)
        self.assertNotEqual(key, self.shell(PRINT + setup + "identity lp2"))
        (self.root / "lp1/serial").write_text("A")
        self.shell(PRINT + setup + 'resolve "$1"', key, ok=False)
        (self.root / "lp0/serial").write_text("B")
        self.assertEqual(self.shell(PRINT + setup + 'resolve "$1"', key), str(self.root / "dev/lp1"))
        self.shell(PRINT + setup + "identity ../lp0", ok=False)
        self.shell(PRINT + setup + "slot_ok 3", ok=False)

    def test_ipp(self):
        script = PRINT.replace("/etc/avahi/services", str(self.root)).replace(
            "/etc/init.d/avahi-daemon restart 9>&-", ":")
        script += """
mkdir() { :; }
cupsd() { :; }
host_cups_running() { return 0; }
cups_ready() { return 0; }
lpadmin() { :; }
ipp "$1" "$2" "$3"
"""
        script = script.replace("/etc/init.d/cupsd enable", ":")
        self.shell(script, "1", "air", "<invalid>", ok=False)
        for mode in ("air", "pdf"):
            self.shell(script, "1", mode, "W8,RS300")
            xml = ElementTree.parse(self.root / "ty-ipp1.service")
            self.assertIn("rp=printers/USB1", [x.text for x in xml.findall(".//txt-record")])
            self.assertEqual(xml.find(".//subtype") is not None, mode == "air")

    def test_packages(self):
        cfg = (ROOT / "configs/rtl9617c.config").read_text().splitlines()
        required = (ROOT / ".github/required-packages.txt").read_text().splitlines()
        for pkg in ("printer-support", "kmod-usb-printer", "luci-app-ksmbd", "cups", "nikki",
                    "transmission-daemon", "block-mount", "avahi-nodbus-daemon", "kmod-fs-ntfs3"):
            self.assertIn(pkg, required)
            self.assertEqual(cfg.count("CONFIG_PACKAGE_" + pkg + "=y"), 1)


if __name__ == "__main__":
    unittest.main()
