"""在隔离目录执行真实工作流的配置加载步骤，模拟上游源码和目录布局。"""
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/openwrt-builder.yml"


def load_step():
    section = WORKFLOW.read_text().split("    - name: Load custom configuration\n", 1)[1]
    body = section.split("      run: |\n", 1)[1].split("\n    - name: ", 1)[0]
    return textwrap.dedent(body)


class OverlayTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name).resolve() / "workspace"
        self.workspace.mkdir()
        source = self.workspace.parent / "source"
        source.mkdir()
        (self.workspace / "openwrt").symlink_to(source, target_is_directory=True)
        self.dest = source / "files"
        self.local = self.workspace / "files"
        (self.workspace / "configs").mkdir()
        (self.workspace / "configs/rtl9617c.config").write_text("CONFIG_TEST=y\n")
        # 用最小文件集检查复制效果，不运行真实设备的服务。
        for name in ("usr/libexec/ty-storage", "usr/sbin/ty-print", "www/iptv.m3u8", ".hidden"):
            path = self.local / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("custom\n")
        (self.local / "usr/libexec/ty-storage").chmod(0o755)
        (self.workspace / "verify.sh").write_text(
            "#!/bin/bash\nset -eu\ntest -x files/usr/libexec/ty-storage\n"
            "test -f files/usr/sbin/ty-print\ntest ! -e files/files\n"
        )

    def run_step(self, error=None):
        env = dict(PATH=os.environ["PATH"], GITHUB_WORKSPACE=str(self.workspace),
                   CONFIG_NAME="auto", SOC="rtl9617c", PROFILE="tianyi_tyfza1_2p5g",
                   CONFIG_FILE=".config", DIY_P2_SH="verify.sh", LC_ALL="C")
        result = subprocess.run(["bash", "-eo", "pipefail", "-s"], input=load_step(),
                                cwd=self.workspace, env=env, text=True,
                                capture_output=True, timeout=15)
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stdout)
        else:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse((self.dest / "files").exists())
            for name in ("usr/libexec/ty-storage", "usr/sbin/ty-print", "www/iptv.m3u8", ".hidden"):
                self.assertEqual((self.dest / name).read_text(), "custom\n")

    def test_existing_directory(self):
        (self.dest / "www").mkdir(parents=True)
        keep = self.dest / "www/upstream"
        keep.write_text("keep")
        existing = self.dest / "www/iptv.m3u8"
        existing.write_text("source\n")
        shutil.copystat(self.local / "www/iptv.m3u8", existing)
        self.run_step()
        self.assertEqual(keep.read_text(), "keep")
        self.run_step()

    def test_absent_directory(self):
        self.run_step()

    def test_nested_directory(self):
        (self.dest / "files").mkdir(parents=True)
        self.run_step("嵌套目录")

    def test_missing_script(self):
        (self.local / "usr/sbin/ty-print").rename(self.local / "other")
        self.run_step("usr/sbin/ty-print")

    def test_linked_destination(self):
        outside = self.workspace.parent / "outside"
        outside.mkdir()
        self.dest.symlink_to(outside, target_is_directory=True)
        self.run_step("符号链接")
        self.assertFalse(list(outside.iterdir()))


if __name__ == "__main__":
    unittest.main()
