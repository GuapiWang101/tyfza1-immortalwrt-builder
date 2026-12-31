"""打印设置白名单校验、真实 PPD 一致性与前端静态检查（离线）。"""
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / 'mobile-print/runtime'
SPEC = importlib.util.spec_from_file_location('mobile_opts', APP / 'main.py')
mobile = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mobile)

CANDIDATE_SQFS = [
    *( [Path(os.environ['TY_MOBILE_SQFS'])] if os.environ.get('TY_MOBILE_SQFS') else [] ),
    Path('/Users/guapiwang/Downloads/tyfza1-new/20261231-Mobile-RC4/ty-mobile.sqfs'),
    Path('/Users/guapiwang/Downloads/tyfza1-new/20261230-Mobile-RC3/ty-mobile.sqfs'),
]
ACTIVE_SQFS = next((p for p in CANDIDATE_SQFS if p.is_file()), None)


def _read_ppd(inner_path):
    res = subprocess.run(
        ['unsquashfs', '-cat', str(ACTIVE_SQFS), inner_path],
        capture_output=True, text=True, timeout=10,
    )
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or 'unsquashfs failed')
    return res.stdout


def _ppd_choices(text, key):
    pat = re.compile(rf'^\*{re.escape(key)}\s+([^/\s:]+)(?:/[^:]+)?:', re.MULTILINE)
    return {m.group(1) for m in pat.finditer(text)}


def _ppd_labels(text, key):
    pat = re.compile(rf'^\*{re.escape(key)}\s+([^/\s:]+)/([^:]+):', re.MULTILINE)
    return {m.group(1): m.group(2).strip() for m in pat.finditer(text)}


def _ppd_uiconstraints(text):
    pat = re.compile(r'^\*UIConstraints:\s*\*(\S+)\s+(\S+)\s+\*(\S+)\s+(\S+)\s*$', re.MULTILINE)
    return [(m.group(1), m.group(2), m.group(3), m.group(4)) for m in pat.finditer(text)]


class PrintOptionsTest(unittest.TestCase):
    def test_matches_real_ppds_and_uiconstraints(self):
        if not ACTIVE_SQFS or not shutil.which('unsquashfs'):
            if os.environ.get('TY_MOBILE_SQFS'):
                self.fail(f"TY_MOBILE_SQFS 不可用或缺少 unsquashfs: {os.environ['TY_MOBILE_SQFS']}")
            self.skipTest('本地无 ty-mobile.sqfs 或 unsquashfs，跳过真实 PPD 比对')

        bro_ppd = _read_ppd('opt/print/brother.ppd')
        bro_sizes = _ppd_choices(bro_ppd, 'PageSize')
        bro_types = _ppd_choices(bro_ppd, 'MediaType')
        bro_res = _ppd_choices(bro_ppd, 'Resolution')
        self.assertTrue({v for v, _ in mobile.BROTHER_PAGE_SIZES}.issubset(bro_sizes))
        self.assertTrue({v for v, _ in mobile.BROTHER_PAPER_TYPES}.issubset(bro_types))
        self.assertTrue({v for v, _ in mobile.BROTHER_QUALITIES}.issubset(bro_res))
        self.assertIn('*brlaserEconomode', bro_ppd)
        self.assertNotIn('*ColorModel', bro_ppd)
        self.assertNotIn('*Ink', bro_ppd)
        bro_constraints = _ppd_uiconstraints(bro_ppd)
        self.assertEqual(bro_constraints, [])

        eps_ppd = _read_ppd('opt/print/epson.ppd')
        eps_sizes = _ppd_choices(eps_ppd, 'PageSize')
        eps_ink = _ppd_choices(eps_ppd, 'Ink')
        eps_media = _ppd_choices(eps_ppd, 'MediaType')
        eps_media_labels = _ppd_labels(eps_ppd, 'MediaType')
        eps_constraints = _ppd_uiconstraints(eps_ppd)
        self.assertTrue({v for v, _ in mobile.EPSON_PAGE_SIZES}.issubset(eps_sizes))
        self.assertEqual(eps_ink, {'COLOR', 'MONO'})
        self.assertGreater(len(eps_constraints), 0)

        # 核对真实 PPD MediaType 英文标签与前端 quality_labels 映射一致
        zh_to_en = {'标准': 'Standard', '高': 'High', '照片 RPM': 'Photo RPM'}
        for ptype, _, quals, qlabels, ex_sizes in mobile.EPSON_PAPER_TYPES:
            for q in quals:
                key = f'{ptype}_{q}'
                self.assertIn(key, eps_media, f'缺失 {key}')
                ppd_lbl = eps_media_labels.get(key, '')
                expected_en = zh_to_en[qlabels[q]]
                self.assertTrue(
                    ppd_lbl.endswith(expected_en),
                    f'{key} 标签不匹配: PPD={ppd_lbl!r} vs UI={qlabels[q]!r} ({expected_en!r})',
                )
            for absent in {'DRAFT', 'NORMAL', 'HIGH'} - set(quals):
                self.assertNotIn(f'{ptype}_{absent}', eps_media, f'不应出现 {ptype}_{absent}')
            # 穷举所有允许的 (paper_size, paper_type, quality) 组合，确保 0 条命中 *UIConstraints
            for psize, _ in mobile.EPSON_PAGE_SIZES:
                for q in quals:
                    selected = {'PageSize': psize, 'MediaType': f'{ptype}_{q}'}
                    if psize in ex_sizes:
                        with self.assertRaises(ValueError, msg=f'应拒绝 {ptype}+{psize}'):
                            mobile.resolve_print_options('epson', f'paper_type={ptype}&paper_size={psize}&quality={q}')
                        continue
                    mobile.resolve_print_options('epson', f'paper_type={ptype}&paper_size={psize}&quality={q}')
                    for k1, v1, k2, v2 in eps_constraints:
                        self.assertFalse(
                            selected.get(k1) == v1 and selected.get(k2) == v2,
                            f'命中 Epson PPD *UIConstraints: {k1}={v1} 与 {k2}={v2} ({selected})',
                        )
        # 确认所有真实 *UIConstraints 中涉及已开放纸张/介质的规则均已被 exclude_sizes 覆盖
        open_sizes = {v for v, _ in mobile.EPSON_PAGE_SIZES}
        for k1, v1, k2, v2 in eps_constraints:
            if k1 == 'PageSize' and k2 == 'MediaType' and v1 in open_sizes:
                ptype, _, _, _, ex_sizes = next(t for t in mobile.EPSON_PAPER_TYPES if v2.startswith(t[0] + '_'))
                self.assertIn(v1, ex_sizes, f'未拦截约束: {ptype} + {v1}')

    def test_defaults_when_query_empty(self):
        b_opts, b_sum = mobile.resolve_print_options('brother', '')
        self.assertEqual(
            b_opts,
            ['-o', 'PageSize=A4', '-o', 'Resolution=600dpi', '-o', 'MediaType=PLAIN',
             '-o', 'brlaserEconomode=False', '-o', 'fit-to-page'],
        )
        self.assertIn('A4', b_sum)
        self.assertIn('黑白', b_sum)

        e_opts, e_sum = mobile.resolve_print_options('epson', '')
        self.assertEqual(
            e_opts,
            ['-o', 'PageSize=A4', '-o', 'Ink=COLOR', '-o', 'MediaType=PLAIN_NORMAL',
             '-o', 'fit-to-page'],
        )
        self.assertIn('彩色', e_sum)
        self.assertIn('标准', e_sum)

    def test_valid_custom_options(self):
        b_opts, b_sum = mobile.resolve_print_options(
            'brother',
            'paper_size=A5&color=mono&quality=1200dpi&paper_type=THICK&economode=1&fit=0',
        )
        self.assertEqual(
            b_opts,
            ['-o', 'PageSize=A5', '-o', 'Resolution=1200dpi', '-o', 'MediaType=THICK',
             '-o', 'brlaserEconomode=True'],
        )
        self.assertIn('省粉', b_sum)
        self.assertIn('原尺寸', b_sum)

        e_opts, e_sum = mobile.resolve_print_options(
            'epson',
            'paper_size=4X6FULL&color=mono&quality=DRAFT&paper_type=PMPHOTO&fit=true',
        )
        self.assertEqual(
            e_opts,
            ['-o', 'PageSize=4X6FULL', '-o', 'Ink=MONO', '-o', 'MediaType=PMPHOTO_DRAFT',
             '-o', 'fit-to-page'],
        )
        self.assertIn('黑白', e_sum)
        self.assertIn('标准', e_sum)

        _, p_rpm = mobile.resolve_print_options(
            'epson',
            'paper_size=A4&color=color&quality=HIGH&paper_type=PLATINA',
        )
        self.assertIn('照片 RPM', p_rpm)

    def test_rejects_invalid_and_injection_queries(self):
        bad_cases = [
            ('brother', 'color=color'),
            ('brother', 'paper_size=A4%3Brm'),
            ('brother', 'quality=2400dpi'),
            ('brother', 'paper_type=PMPHOTO'),
            ('brother', 'extra=1'),
            ('brother', 'paper_size=A4&paper_size=A5'),
            ('brother', 'fit=maybe'),
            ('brother', 'economode=2'),
            ('epson', 'economode=1'),
            ('epson', 'economode=0'),
            ('epson', 'paper_type=PLAIN&quality=DRAFT'),
            ('epson', 'paper_type=ENV&quality=DRAFT'),
            ('epson', 'paper_type=ENV&paper_size=T4X6FULL&quality=NORMAL'),
            ('epson', 'paper_type=ENV&paper_size=TL&quality=HIGH'),
            ('epson', 'paper_type=ENV&paper_size=T4X7&quality=NORMAL'),
            ('epson', 'paper_type=ENV&paper_size=TPostcard&quality=HIGH'),
            ('epson', 'color=cmyk'),
            ('epson', 'paper_size=A3'),
            ('epson', 'paper_size=A4%0Afoo'),
            ('unknown', ''),
        ]
        for model, qs in bad_cases:
            with self.assertRaises(ValueError, msg=f'应拒绝 {model} ?{qs}'):
                mobile.resolve_print_options(model, qs)

    def test_printer_health_exposes_options(self):
        _, info = mobile._build_printer_health(
            'epson', '0',
            {'printer-state': [3], 'printer-is-accepting-jobs': [True], 'printer-state-reasons': ['none']},
            tcp_path='/nonexistent-proc-tcp',
            ports_path='/nonexistent-ports.json',
        )
        self.assertEqual(info['options']['color']['default'], 'color')
        self.assertFalse(info['options']['color']['locked'])

        with mock.patch.object(mobile, 'ipp_call', side_effect=OSError('down')):
            _, printers, _ = mobile.collect_health(
                {'brother': '1'}, tcp_path='/nonexistent-proc-tcp', ports_path='/nonexistent-ports.json'
            )
        self.assertTrue(printers['brother']['options']['color']['locked'])
        self.assertIsNotNone(printers['brother']['options']['economode'])

    def _invoke_post(self, path, body=b'%PDF-1.4\n%test\n'):
        replies = []
        handler = mobile.Handler.__new__(mobile.Handler)
        handler.path = path
        headers = Message()
        headers['Host'] = '192.168.1.1:8632'
        headers['Origin'] = 'http://192.168.1.1:8632'
        headers['X-Print-Request'] = 'local'
        headers['Content-Type'] = 'application/pdf'
        headers['Content-Length'] = str(len(body))
        handler.headers = headers
        handler.rfile = io.BytesIO(body)
        handler.connection = mock.Mock()

        class Server:
            hosts = {'192.168.1.1:8632'}
            queues = {'brother': '1', 'epson': '0'}
            receipts = {}
            logwatch = None

        handler.server = Server()
        handler.reply = lambda code, payload, mime='application/json': replies.append((code, payload))
        handler.do_POST()
        return replies[-1]

    def test_do_post_validates_and_forwards_lp_options(self):
        with mock.patch.object(mobile.subprocess, 'run') as run_mock:
            code, payload = self._invoke_post('/api/print/brother/1?color=color')
            self.assertEqual(code, 400)
            self.assertIn('黑白', payload['error'])
            run_mock.assert_not_called()

        with tempfile.TemporaryDirectory() as tmp:
            old_jobs = mobile.JOBS
            mobile.JOBS = Path(tmp)
            try:
                fake_disk = mock.Mock(free=1024 * 1024 * 1024)
                fake_run = mock.Mock(stdout='request id is epson-42 (1 file(s))\n')
                with mock.patch.object(mobile.shutil, 'disk_usage', return_value=fake_disk), \
                     mock.patch.object(mobile, 'collect_health', return_value=(['epson'], {'epson': {}}, None)), \
                     mock.patch.object(mobile.subprocess, 'run', return_value=fake_run) as run_mock:
                    code, payload = self._invoke_post(
                        '/api/print/epson/2?paper_size=A5&color=mono&quality=HIGH&paper_type=SFINE&fit=0',
                    )
                    self.assertEqual(code, 202)
                    self.assertEqual(payload['job'], 'epson-42')
                    self.assertIn('A5', payload['summary'])
                    self.assertIn('黑白', payload['summary'])
                    cmd = run_mock.call_args.args[0]
                    self.assertIn('PageSize=A5', cmd)
                    self.assertIn('Ink=MONO', cmd)
                    self.assertIn('MediaType=SFINE_HIGH', cmd)
                    self.assertNotIn('fit-to-page', cmd)
            finally:
                mobile.JOBS = old_jobs

    def test_frontend_elements_and_safety(self):
        html = (APP / 'index.html').read_text(encoding='utf-8')
        for elem_id in ('paper-size', 'copies', 'color', 'quality', 'paper-type', 'fit', 'economode', 'economode-wrap', 'quality-warn', 'opt-note'):
            self.assertIn(f'id="{elem_id}"', html)
        css = (APP / 'style.css').read_text(encoding='utf-8')
        self.assertIn('[hidden]{display:none!important}', css)
        js = (APP / 'page.js').read_text(encoding='utf-8')
        for banned in ('innerHTML', 'outerHTML', 'document.write'):
            self.assertNotIn(banned, js)
        for required in ('URLSearchParams', 'exclude_sizes', 'quality_labels', 'AbortController', 'jobGen'):
            self.assertIn(required, js)
        if shutil.which('node'):
            res = subprocess.run(['node', '--check', str(APP / 'page.js')], capture_output=True, text=True, timeout=5)
            self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == '__main__':
    unittest.main()
