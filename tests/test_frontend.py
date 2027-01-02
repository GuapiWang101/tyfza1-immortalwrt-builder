"""前端状态机与本地偏好持久化回归（Node vm 加载真实 page.js）。"""
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / 'tests/frontend_harness.js'
PAGE = ROOT / 'mobile-print/runtime/page.js'
SCAN_HARNESS = ROOT / 'tests/scan_frontend_harness.js'
SCAN = ROOT / 'mobile-print/runtime/scan.js'


class FrontendStateTest(unittest.TestCase):
    def test_page_syntax(self):
        if not shutil.which('node'):
            self.skipTest('本机未安装 node')
        proc = subprocess.run(['node', '--check', str(PAGE)], capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_state_machine_and_prefs(self):
        if not shutil.which('node'):
            self.skipTest('本机未安装 node')
        proc = subprocess.run(['node', str(HARNESS)], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for name in (
            'scenarioCancelDropsLatePoll403',
            'scenarioCancelFailureResumesPolling',
            'scenarioRefreshOverlapDoesNotLeaveButtonsDisabled',
            'scenarioNewSubmitFailureNotOverwrittenByOldCompletion',
            'scenarioLocalStoragePrefs',
        ):
            self.assertIn('ok - ' + name, proc.stdout)

    def test_page_uses_single_state_function_and_local_storage(self):
        js = PAGE.read_text(encoding='utf-8')
        self.assertIn('localStorage', js)
        self.assertIn('ty-print-prefs-v1', js)
        self.assertIn('function update()', js)
        for banned in ('innerHTML', 'outerHTML', 'document.write'):
            self.assertNotIn(banned, js)

    def test_scan_syntax(self):
        if not shutil.which('node'):
            self.skipTest('本机未安装 node')
        proc = subprocess.run(['node', '--check', str(SCAN)], capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_scan_state_machine_and_prefs(self):
        if not shutil.which('node'):
            self.skipTest('本机未安装 node')
        proc = subprocess.run(['node', str(SCAN_HARNESS)], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for name in (
            'scenarioScanOfflineDisablesActions',
            'scenarioScanPollProgressAndReady',
            'scenarioScanCancelClearsJob',
            'scenarioScanRefreshRecovery',
            'scenarioScanExpired404Cleanup',
            'scenarioScanAndCopyAutoSubmits',
            'scenarioScanLocalStoragePrefsAndFallback',
            'scenarioScan600DpiColorHint',
        ):
            self.assertIn('ok - ' + name, proc.stdout)

    def test_scan_no_unsafe_dom(self):
        js = SCAN.read_text(encoding='utf-8')
        self.assertIn('localStorage', js)
        self.assertIn('ty-scan-options', js)
        self.assertIn('function update()', js)
        for banned in ('innerHTML', 'outerHTML', 'document.write'):
            self.assertNotIn(banned, js)


if __name__ == '__main__':
    unittest.main()
