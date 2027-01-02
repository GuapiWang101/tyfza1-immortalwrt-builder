"""发布前只读检查 TYFZA1 2.5G FPGA 成品，禁止把未通过检查的镜像发布到 Release。"""
from pathlib import Path
import re
import struct
import subprocess
import sys


def require(condition, message):
    if not condition:
        raise SystemExit("::error::" + message)


def verify_root(read, listing):
    scripts = ("usr/sbin/ty-mobile", "etc/init.d/ty-mobile",
               "usr/libexec/ty-storage", "usr/sbin/ty-print", "etc/init.d/ty-printers",
               "etc/init.d/ty-logs", "etc/init.d/ksmbd", "etc/init.d/transmission",
               "etc/init.d/wsdd2", "etc/uci-defaults/99-ty-usb",
               "etc/hotplug.d/block/95-ty-storage", "etc/hotplug.d/usbmisc/20-p910nd",
               "etc/init.d/p910nd", "etc/init.d/cupsd")
    for path in scripts:
        require(re.search(r"(?m)^-..x.*squashfs-root/" + re.escape(path) + "$", listing),
                f"脚本缺失或不可执行 {path}")
        subprocess.run(["sh", "-n"], input=read(path), check=True)
    require("squashfs-root/files/files/" not in listing and "squashfs-root/files/usr/" not in listing,
            "覆盖目录嵌套")
    require(not re.search(rb"(?im)^<(Default)?Printer\s", read("etc/cups/printers.conf")),
            "检测到预置打印队列")
    require(b"DefaultShared No" in read("etc/cups/cupsd.conf") and
            b"ErrorLog syslog" in read("etc/cups/cups-files.conf"), "CUPS 默认策略不符")
    require(b"allow-interfaces=br-lan" in read("etc/avahi/avahi-daemon.conf"), "发现范围不符")
    require(b"driver_only" in read("usr/sbin/ty-print"), "缺少打印机能力保护")
    ty_mobile = read("usr/sbin/ty-mobile")
    require(b"flock -w" not in ty_mobile and b"flock -n 8" in ty_mobile,
            "ty-mobile 使用了 BusyBox 不支持的 flock -w 或缺少 flock -n 锁循环")
    require(b"ports.json" in ty_mobile, "ty-mobile 缺少宿主机 ports.json 状态同步逻辑")
    require(b"sync_avahi" in ty_mobile and b"parse_ready_queues" in ty_mobile,
            "ty-mobile 缺少动态 AirPrint 广播同步逻辑")
    require(b'procd_open_instance "$section"' in read("etc/init.d/p910nd"),
            "p910nd 缺少稳定唯一 procd 实例名")
    cupsd_init = read("etc/init.d/cupsd")
    require(b"USE_PROCD=1" in cupsd_init and b"host-cupsd" in cupsd_init,
            "宿主 cupsd 未使用独立 procd 实例")
    require(b"reload_service()" in cupsd_init and b"procd_send_signal cupsd host-cupsd HUP" in cupsd_init,
            "宿主 cupsd 缺少 procd 重载实现")
    require(b"/var/run/cups" in cupsd_init, "宿主 cupsd 缺少 /var/run/cups 目录创建")
    require(re.search(r"(?m)^l.*squashfs-root/usr/bin/flock -> (\.\./\.\./bin/busybox|/bin/busybox|busybox)$", listing),
            "usr/bin/flock 未指向 busybox")
    require(b"[-sxun]" in read("bin/busybox"), "BusyBox 未启用兼容的 flock -n 支持")
    require(b"procd_set_param respawn" in read("etc/init.d/ty-logs"), "缺少日志恢复")
    require(b"ty-storage ready data" in read("etc/init.d/ksmbd"), "共享缺少挂载校验")
    require(b"ty_refresh()" in read("etc/init.d/ksmbd") and
            b"ksmbd.control -r" in read("etc/init.d/ksmbd"), "缺少托管共享热更新")
    require(b"ty-mobile supervise" in read("etc/init.d/ty-mobile") and
            b"binding_key" in ty_mobile, "缺少打印异常恢复或槽位身份保护")
    require(b"br-lan" in read("etc/init.d/wsdd2"), "发现服务缺少接口限制")
    require(b"Asia/Shanghai" in read("bin/config_generate"), "时区未生效")
    expected = (Path(__file__).resolve().parents[1] / "files/etc/ty-mobile.sha256").read_bytes()
    require(re.fullmatch(rb"[0-9a-f]{64}", expected.strip()) and
            read("etc/ty-mobile.sha256") == expected, "手机打印包校验标识不匹配")
    for name in ("brother", "epson"):
        service = read(f"usr/share/ty-mobile/{name}.service")
        require(b"_universal._sub._ipp._tcp" in service and b"image/urf" in service
                and b"image/pwg-raster" in service, f"{name} 打印广播不完整")
    require(b"8631, 8632" in read("etc/nftables.d/35-ty-usb.nft"), "打印端口缺少局域网保护")
    scanner = read("usr/share/ty-mobile/scanner.service")
    require(b'_uscan._tcp' in scanner and b'rs=eSCL' in scanner and b'<port>8632</port>' in scanner
            and b'uuid=9a7c4e20-7040-4d3b-8f1a-04f901e90001' in scanner and b'note=TYFZA1' in scanner,
            "扫描服务发现记录不完整")
    require("etc/avahi/services/ty-scanner.service -> /var/run/ty-scanner.service" in listing and
            b'ep_83' in ty_mobile and b'ep_04' in ty_mobile and b'01e9' in ty_mobile,
            "缺少 DCP-7040 扫描接口核验或动态广播")
    tr = read("etc/init.d/transmission")
    guard = b'ty-storage guard "$cfg"'
    require(tr.count(guard) == 1 and tr.find(guard) < tr.find(b"mkdir -p") and
            b"reload_service()" not in tr and b'procd_set_param file "$config_file"' in tr,
            "Transmission 启动或重载校验失败")
    require(not re.search(r"squashfs-root/etc/nikki/(subscriptions|profiles)/.", listing),
            "镜像包含预置订阅或配置文件")
    require("squashfs-root/www/iptv.m3u8" not in listing,
            "镜像包含预置 IPTV 频道列表")
    pkgs = set(re.findall(rb"(?m)^P:([^\n]+)", read("lib/apk/db/installed")))
    needed = b"""kmod-loop losetup kmod-usb-storage kmod-usb-storage-uas block-mount kmod-fs-ntfs3 kmod-fs-ext4
        kmod-fs-exfat kmod-fs-vfat p910nd luci-app-p910nd printer-support kmod-usb-printer
        cups cups-client cups-filters avahi-nodbus-daemon ksmbd-server luci-app-ksmbd
        transmission-daemon transmission-web-control luci-app-transmission nikki mihomo-meta
        luci-app-nikki openwrt-fttr luci-app-fttr kmod-tyfza1-cane-fpga kmod-rtl9617c-wfo""".split()
    require(not set(needed) - pkgs, f"缺包 {sorted(set(needed) - pkgs)}")
    print("镜像检查通过，已验证扩展服务、机型专用包和打印默认值")


def main():
    images = list(Path(sys.argv[1]).glob("*/*/*-tianyi_tyfza1_2p5g-squashfs-sysupgrade.itb"))
    require(len(images) == 1, "预期唯一的天邑 2.5G FPGA 升级镜像")
    image = images[0]
    data = image.read_bytes()
    require(data.startswith(bytes.fromhex("d00dfeed")) and b'tianyi,tyfza1-2p5g' in data[-4096:],
            "固件机型或 FIT 头不符")
    offsets = [m.start() for m in re.finditer(b"hsqs", data)
               if m.start() + 96 <= len(data) and
               struct.unpack_from("<HH", data, m.start() + 28) == (4, 0) and
               96 < struct.unpack_from("<Q", data, m.start() + 40)[0] <= len(data) - m.start()]
    require(len(offsets) == 1, "未定位到唯一 SquashFS 文件系统")

    def squash(mode, *paths):
        return subprocess.check_output(["unsquashfs", "-o", str(offsets[0]), mode, str(image), *paths])

    verify_root(lambda name: squash("-cat", name), squash("-ll").decode(errors="replace"))


if __name__ == "__main__":
    main()
