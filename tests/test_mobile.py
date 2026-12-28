"""仅做离线检查，不访问宿主打印机和真实磁盘。"""
import importlib.util
import subprocess
import unittest
from pathlib import Path
from xml.etree import ElementTree
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "mobile-print/runtime"
FILES = ROOT / "files"
SPEC = importlib.util.spec_from_file_location("mobile", APP / "main.py")
mobile = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mobile)


class MobileTest(unittest.TestCase):
    def test_slots(self):
        text = (FILES / 'usr/sbin/ty-mobile').read_text().split('detect() {')[0]
        for args, ok in [(('data','0','1'),True),(('logs','-','1'),True),
                         (('data','-','-'),False),(('data','1','1'),False),
                         (('data','3','1'),False),(('root','0','1'),False)]:
            result = subprocess.run(['sh','-s','--',*args], input=text+'settings "$@"\n',
                                    capture_output=True, text=True, timeout=3)
            self.assertEqual(result.returncode == 0, ok)

    def test_queues(self):
        with TemporaryDirectory() as tmp:
            mobile.JOBS = Path(tmp)
            for key, slot in [('brother','1'),('epson','0')]:
                (mobile.JOBS / (key+'.ppd')).write_text('test')
            old = mobile.ROOT
            try:
                mobile.ROOT = mobile.JOBS
                for name in ('cups-files.conf','cupsd.conf'):
                    (mobile.ROOT / name).write_bytes((APP / name).read_bytes())
                mobile.prepare('192.168.33.1',{'brother':'1','epson':'0'})
                cfg = (mobile.JOBS / 'etc/printers.conf').read_text()
                for key, port in [('brother',9101),('epson',9100)]:
                    queue = cfg.split('<Printer '+key+'>')[1].split('</Printer>')[0]
                    self.assertIn('socket://127.0.0.1:'+str(port)+'/',queue)
                with self.assertRaises(ValueError):
                    mobile.prepare('192.168.33.1',{'untrusted':'2'})
            finally:
                mobile.ROOT = old

    def test_advertisement(self):
        for model in mobile.MODELS:
            tree = ElementTree.parse(FILES / ('usr/share/ty-mobile/'+model+'.service'))
            self.assertEqual(tree.findtext('.//port'),'8631')
            self.assertIn('rp=printers/'+model,[e.text for e in tree.findall('.//txt-record')])
            self.assertEqual({e.text for e in tree.findall('.//subtype')},
                             {'_print._sub._ipp._tcp','_universal._sub._ipp._tcp'})
        self.assertIn('8631, 8632',(FILES/'etc/nftables.d/35-ty-usb.nft').read_text())

    def test_web_origin(self):
        class Server:
            hosts = {'192.168.1.1:8632'}
        handler = mobile.Handler.__new__(mobile.Handler)
        handler.server = Server()
        handler.headers = {'Host':'192.168.1.1:8632','Origin':'http://192.168.1.1:8632'}
        self.assertTrue(handler.allowed())
        handler.headers['Origin'] = 'http://outside.invalid'
        self.assertFalse(handler.allowed())
        handler.headers = {'Host':'outside.invalid'}
        self.assertFalse(handler.allowed())


if __name__ == '__main__':
    unittest.main()
