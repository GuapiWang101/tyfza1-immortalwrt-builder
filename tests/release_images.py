"""检查 Taurus FIT 和发布清单，只将经验证的附件复制到全新的发布目录。"""
import gzip
import hashlib
import io
import json
import re
import shutil
import struct
import sys
import zlib
from pathlib import Path

BOARD = 'tianyi_tyfza1_2p5g'
TARGET = 'taurus/generic'


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def parse_fdt(data):
    magic, size, pos, names, _, _, _, _, sn, n = struct.unpack_from('>10I', data)
    end = pos + n
    check(magic == 0xd00dfeed and max(end, names + sn) <= size <= len(data), '设备树边界无效')
    nodes, stack = {}, []
    while pos < end:
        code, = struct.unpack_from('>I', data, pos)
        pos += 4
        if code == 1:
            stop = data.index(0, pos, end)
            stack.append(data[pos:stop].decode())
            pos = (stop + 4) & ~3
            path = '/'.join(stack)
            check(path not in nodes, '重复节点')
            nodes[path] = {}
        elif code == 2:
            check(stack, '多余结束节点')
            stack.pop()
        elif code == 3:
            length, off = struct.unpack_from('>II', data, pos)
            pos += 8
            check(stack and pos + length <= end and off < sn, '属性越界')
            start = names + off
            key = data[start:data.index(0, start, names + sn)].decode()
            node = nodes['/'.join(stack)]
            check(key not in node, '重复属性')
            node[key] = data[pos:pos+length]
            pos = (pos + length + 3) & ~3
        elif code == 9:
            check(not stack and '' in nodes, '未闭合的设备树')
            return nodes
        elif code != 4:
            raise ValueError('未知设备树标记')
    raise ValueError('缺少设备树结尾')


def payload(data, nodes, path):
    node = nodes[path]
    if 'data' in node:
        block = node['data']
    else:
        length = int.from_bytes(node['data-size'], 'big')
        if 'data-position' in node:
            start = int.from_bytes(node['data-position'], 'big')
        else:
            aligned_total = (int.from_bytes(data[4:8], 'big') + 3) & ~3
            start = aligned_total + int.from_bytes(node['data-offset'], 'big')
        check(start >= int.from_bytes(data[4:8], 'big') and start + length <= len(data), 'FIT 分区越界')
        block = data[start:start+length]
    hashes = set()
    for key, item in nodes.items():
        if not key.startswith(path + '/hash'):
            continue
        alg = item['algo'].rstrip(b'\0').decode()
        check(alg in ('crc32', 'sha1', 'sha256', 'sha512'), '未知 FIT 校验算法')
        actual = struct.pack('>I', zlib.crc32(block)) if alg == 'crc32' else hashlib.new(alg, block).digest()
        check(actual == item['value'], path + ' 校验失败 ' + alg)
        hashes.add(alg)
    check(block and hashes - {'crc32'}, path + ' 缺少载荷或摘要')
    return block


def kernel_bytes(compressed, compression=b'gzip'):
    if compression == b'gzip':
        with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:
            raw = stream.read(256 * 1024 * 1024 + 1)
    elif compression == b'none':
        raw = compressed
    else:
        raise ValueError('未知内核压缩格式 ' + compression.decode(errors='replace'))
    check(1024 * 1024 <= len(raw) <= 256 * 1024 * 1024 and raw[56:60] == b'ARMd'
          and b'Linux version ' in raw[4096:], '无有效 ARM64 Linux 内核')
    return raw


def verify_fit(data, devices, recovery, board=BOARD, target=TARGET):
    check(isinstance(devices, list) and devices and all(isinstance(d, str) and d for d in devices),
          '目标机型 supported_devices 类型无效')
    nodes = parse_fdt(data)
    config = nodes['/configurations/' + nodes['/configurations']['default'].rstrip(b'\0').decode()]

    def part(key, kind):
        path = '/images/' + config[key].split(b'\0')[0].decode()
        check(nodes[path]['type'].rstrip(b'\0') == kind, 'FIT 分区类型不符')
        return payload(data, nodes, path)

    kernel_path = '/images/' + config['kernel'].split(b'\0')[0].decode()
    kernel_comp = nodes[kernel_path].get('compression', b'none\0').rstrip(b'\0')
    kernel_bytes(part('kernel', b'kernel'), kernel_comp)
    dt = parse_fdt(part('fdt', b'flat_dt'))
    compatible = dt['']['compatible'].rstrip(b'\0').decode().split('\0')
    check(compatible[0] in devices, '设备树与目标机型不符')
    if recovery:
        # 没有可独立验证的 ramdisk 时隔离，不凭文件名认定可救援。
        check('ramdisk' in config, '无独立 ramdisk')
        rd = part('ramdisk', b'ramdisk')
        if rd.startswith(b'\x1f\x8b'):
            with gzip.GzipFile(fileobj=io.BytesIO(rd)) as stream:
                rd = stream.read(256 * 1024 * 1024 + 1)
        check(len(rd) <= 256 * 1024 * 1024 and rd.startswith((b'070701', b'070702'))
              and b'TRAILER!!!' in rd, '恢复文件系统不完整')
    else:
        fs = part('loadables', b'filesystem')
        check(fs.startswith(b'hsqs') and 96 < struct.unpack_from('<Q', fs, 40)[0] <= len(fs),
              'SquashFS 长度无效')
        verify_fw_trailer(data, compatible[0], board=board, target=target, profile_devices=devices)


def verify_fw_trailer(data, expected_compat, board=BOARD, target=TARGET, profile_devices=None):
    """校验 OpenWrt fwtool FWx0 尾部元数据 CRC32 与关键字段类型/取值。

    board/target 必须对应当前打包的机型：stage() 按 profiles.json 的当前 board 传入，
    不再把 TYFZA1 写死为所有 profile 的唯一目标。
    """
    check(len(data) >= 32, '升级元数据过短')
    magic, crc, typ, pad, size = struct.unpack('>4sIB3sI', data[-16:])
    check(magic == b'FWx0' and typ == 1 and pad == b'\x00\x00\x00'
          and 24 < size <= 4096 and size <= len(data),
          'FWx0 元数据头部无效')
    actual_crc = (zlib.crc32(data[:-16]) ^ 0xffffffff) & 0xffffffff
    check(actual_crc == crc, f'FWx0 元数据 CRC32 校验失败: {actual_crc:08x} != {crc:08x}')
    payload_bytes = data[len(data) - size + 8:-16]
    meta = json.loads(payload_bytes.decode('utf-8'))
    check(isinstance(meta, dict), '升级元数据不是 JSON 对象')
    for key in ('metadata_version', 'compat_version'):
        check(isinstance(meta.get(key), str) and meta[key], f'升级元数据 {key} 无效')
    devices = meta.get('supported_devices')
    check(isinstance(devices, list) and devices and all(isinstance(d, str) and d for d in devices),
          '升级元数据 supported_devices 类型无效')
    check(expected_compat in devices, '升级元数据 supported_devices 不匹配')
    version = meta.get('version')
    check(isinstance(version, dict), '升级元数据 version 类型无效')
    for key in ('dist', 'version', 'revision', 'target', 'board'):
        check(isinstance(version.get(key), str) and version[key], f'升级元数据 version.{key} 无效')
    check(version['target'] == target, f'升级元数据 target 不匹配: {version["target"]!r} != {target!r}')
    check(version['board'] == board, f'升级元数据 board 不匹配: {version["board"]!r} != {board!r}')
    allowed = profile_devices if profile_devices is not None else [expected_compat]
    check(len(devices) == len(set(devices)) and set(devices) == set(allowed),
          '升级元数据 supported_devices 与机型清单不一致')
    if board == BOARD:
        check(devices == ['tianyi,tyfza1-2p5g'], 'FPGA 机型不能声明其他 supported_devices')


def stage(folder, output, profile):
    sums = {}
    for line in (folder / 'sha256sums').read_text().splitlines():
        match = re.fullmatch(r'([a-f0-9]{64}) [ *](?:\./)?([^/]+)', line)
        if match:
            check(match[2] not in sums, '重复摘要')
            sums[match[2]] = match[1]

    def checked(name):
        p = folder / name
        check(p.name == name and not p.is_symlink() and p.is_file(), '附件路径无效')
        data = p.read_bytes()
        check(hashlib.sha256(data).hexdigest() == sums.get(name), name + ' SHA256 不符')
        return data

    meta = json.loads(checked('profiles.json'))
    profiles = meta['profiles']
    check(profile == 'all' or profile in profiles, '缺少指定机型')
    if profile != 'all':
        profiles = {profile: profiles[profile]}
        meta['profiles'] = profiles
    if profile == 'all':
        check(profiles, 'profiles.json 未包含任何机型')
    accepted = set()
    for board, entry in profiles.items():
        keep = []
        for image in entry['images']:
            name = image['name']
            recovery = image.get('type') == 'kernel' or name.endswith('-initramfs-recovery.itb')
            check(recovery or (image.get('type') == 'sysupgrade' and name.endswith('.itb')),
                  '未支持的镜像类型 ' + name)
            try:
                data = checked(name)
                check(image['size'] == len(data) and image['sha256'] == sums[name], '镜像清单不一致')
                verify_fit(data, entry['supported_devices'], recovery, board=board, target=TARGET)
            except (ValueError, KeyError, struct.error, OSError, EOFError, zlib.error) as error:
                if not recovery:
                    raise
                print(f'::warning::{board} 拒绝发布恢复镜像 {name}，原因 {error}')
                continue
            keep.append(image)
            accepted.add(name)
        check(any(i['type'] == 'sysupgrade' for i in keep), board + ' 无可用升级镜像')
        entry['images'] = keep
    # 未列入 profiles 的文件即使扩展名为 itb，也绝不进入发布目录。
    for item in folder.iterdir():
        if item.suffix in ('.manifest', '.buildinfo'):
            checked(item.name)
            accepted.add(item.name)
    output.mkdir(parents=True, exist_ok=False)
    for name in sorted(accepted):
        shutil.copyfile(folder / name, output / name)
    (output / 'profiles.json').write_text(json.dumps(meta, ensure_ascii=False) + '\n')
    checks = []
    for f in sorted(output.iterdir()):
        actual = hashlib.sha256(f.read_bytes()).hexdigest()
        check(f.name == 'profiles.json' or actual == sums[f.name], '复制后校验失败')
        checks.append(f'{actual} *{f.name}\n')
    (output / 'sha256sums').write_text(''.join(checks))


if __name__ == '__main__':
    manifests = list(Path(sys.argv[1]).glob('*/*/profiles.json'))
    check(len(manifests) == 1, '预期唯一目标目录')
    stage(manifests[0].parent, Path(sys.argv[2]), sys.argv[3])
