"""仅针对固定的 brscan 源码，生成 DCP-7040 单型号后端。"""
from pathlib import Path


def replace_once(data, before, after):
    if data.count(before) != 1:
        raise ValueError(f'扫描后端源码与预期不一致，无法定位 {before!r}')
    return data.replace(before, after)


def adapt(root):
    lib = root / 'libsane-brother'
    dev = lib / 'brother_devaccs.c'
    data = dev.read_bytes()
    start = data.index(b'  /* Detach the kernel usblp')
    end = data.index(b'  in_ep = this->hScanner->usb_r_ep;', start)
    # 不解绑打印接口 0，不向复合设备发 SET_CONFIGURATION。仅复位已独占的扫描端点。
    data = data[:start] + b'  errornum = 0;\n' + data[end:]
    data = replace_once(data, b'in_ep = 0x85;', b'in_ep = 0x83;')
    dev.write_bytes(data)
    for name in ('brother.c', 'brother_scanner.c'):
        path = lib / name
        data = path.read_bytes()
        call = b'usb_set_configuration_or_reset_toggle(this, 1);'
        data = replace_once(data, call, b'/* DCP-7040: claim scanner interface first. */')
        claim = data.index(b'if (usb_claim_interface(this->hScanner->usb, 1))')
        end = data.index(b';', claim) + 1
        data = data[:end] + b'\n\t' + call + data[end:]
        if name == 'brother_scanner.c':
            start = data.index(b'nEndPoint = 0x84;', data.index(b'int nEndPoint,i;'))
            end = data.index(b'if (gettimeofday', start)
            data = data[:start] + b'nEndPoint = this->hScanner->usb_r_ep;\n\t' + data[end:]
        path.write_bytes(data)
    ini = root / 'data/Brsane.ini'
    rest = ini.read_text().split('[ModelTypeName]', 1)[1]
    # brscan3 的机型记录：通用 RGB、DCP、批量读 0x83、写 0x04。
    ini.write_text('[Support Model]\n0x01e9,1,2,"DCP-7040",131,4\n\n[ModelTypeName]' + rest)


if __name__ == '__main__':
    adapt(Path.cwd())
