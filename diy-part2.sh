#!/bin/bash
#
# 基于 P3TERX/Actions-OpenWrt 模板改造
# File name: diy-part2.sh
# Description: RTL9617C OpenWrt DIY script part 2（在 .config 加载之后运行，cwd = openwrt 根目录）
#
#   1) 时区 Asia/Shanghai (CST-8)
#   2) 移除预置 files/www/iptv.m3u8（防止上游源码带入第三方频道列表）
#
#   3) 在创建任何下载目录前校验挂载、下载账户和访问范围。
#   - 不改默认 LAN 地址（上游 192.168.1.1）
#   - 不改主机名（上游 OpenWrt）
#   - 不改主题（ponwrt 用 ImmortalWrt 的 luci feeds，默认已是 argon）
#   - 不加固件版本后缀（保持上游 DISTRIB_DESCRIPTION 原样）
#
# 想改其中任何一项时，在对应位置显式加回改写逻辑即可。

set -euo pipefail

echo "=========================================="
echo "默认值定制：时区 (diy-part2.sh)"
echo "=========================================="

# ---------------------------------------------------------
# 1. 修改 config_generate 的默认值（首次开机生成的 /etc/config/system）
#   只动时区，LAN / 主机名等保持上游。
# ---------------------------------------------------------
CFG="package/base-files/files/bin/config_generate"

python3 - "$CFG" <<'PYZONE'
import re
import sys
from pathlib import Path

cfg = Path(sys.argv[1])
source = cfg.read_text()
for key, value in (("timezone", "CST-8"), ("zonename", "Asia/Shanghai")):
    pattern = rf"(?m)^(\s*set system\.@system\[-1\]\.{key}=)'[^']*'$"
    source, count = re.subn(pattern, lambda m: m[1] + repr(value), source)
    if count != 1:
        raise SystemExit(f"::error::{cfg} 默认 {key} 命中 {count} 次")
cfg.write_text(source)
print("已设置首次启动默认时区 Asia/Shanghai")
PYZONE

# ---------------------------------------------------------
# 2. 移除预置 IPTV 列表（上游源码 crysister/rtl9617c-immortalwrt 自带
#    files/www/iptv.m3u8，workflow 合并 files/ 时会保留上游独有文件）
# ---------------------------------------------------------
IPTV="files/www/iptv.m3u8"

if [ -e "${IPTV}" ] || [ -L "${IPTV}" ]; then
  rm -f -- "${IPTV}"
  rmdir files/www 2>/dev/null || true
  echo "ℹ️ 已移除预置 ${IPTV}（固件不含预置 IPTV 频道列表）"
else
  echo "ℹ️ 未提供 ${IPTV}，固件不含预置 IPTV 频道列表"
fi
if [ -e "${IPTV}" ] || [ -L "${IPTV}" ]; then
  echo "::error::无法移除预置 ${IPTV}"
  exit 1
fi

echo "=========================================="
# 保留上游的 procd、资源限制及沙箱，防止 LuCI 直接启动时绕过挂载验证。
echo "开始检查 USB 扩展脚本与 Transmission 启动保护"
python3 - <<'PY'
import re
import subprocess
from pathlib import Path


def fail(message):
    raise SystemExit(f"::error::{message}")


def check_script(path):
    if path.is_symlink() or not path.is_file():
        fail(f"缺少常规脚本或路径为符号链接：{path}")
    path.chmod(0o755)
    if subprocess.run(["sh", "-n", str(path)]).returncode:
        fail(f"脚本语法检查失败：{path}")
    print(f"已设置 0755 并验证语法：{path}", flush=True)


# 只处理扩展版自有文件，不依赖检出时的权限和 Shell 通配符展开。
for name in (
    "usr/libexec/ty-storage",
    "usr/sbin/ty-print",
    "usr/sbin/ty-mobile",
    "etc/init.d/ty-mobile",
    "etc/init.d/ty-logs",
    "etc/init.d/ty-printers",
    "etc/uci-defaults/99-ty-usb",
    "etc/hotplug.d/block/95-ty-storage",
    "etc/hotplug.d/usbmisc/20-p910nd",
    "etc/init.d/p910nd",
    "etc/init.d/cupsd",
):
    check_script(Path("files") / name)

src = Path("feeds/packages/net/transmission/files/transmission.init")
dst = Path("files/etc/init.d/transmission")
if not src.is_file():
    fail(f"找不到 Transmission 启动模板：{src}")
if dst.exists() or dst.is_symlink():
    fail(f"已有启动脚本，拒绝覆盖：{dst}")

# 只在 transmission() 内定位，避免匹配后面的挂载事件函数。
lines = src.read_text().splitlines(keepends=True)


def unique(pattern, start, end, label):
    found = [i for i in range(start, end) if re.fullmatch(pattern, lines[i].strip())]
    if len(found) != 1:
        fail(f"{src} 中 {label} 匹配 {len(found)} 处，预期 1 处")
    return found[0]


begin = unique(r"transmission\s*\(\s*\)\s*\{", 0, len(lines), "transmission 函数")
end = next((i for i in range(begin + 1, len(lines)) if lines[i].rstrip() == "}"), None)
if end is None:
    fail(f"无法确定 transmission 函数的结束位置：{src}")
anchor = unique(r"local\s+config_dir", begin, end, "config_dir 声明")
enabled = unique(r'config_get_bool\s+enabled\s+"\$cfg"\s+enabled\s+0', begin, end, "启用检查")
mkdir = next((i for i in range(begin, end) if re.match(r"\s*mkdir\s", lines[i])), None)
if mkdir is None or not enabled < anchor < mkdir:
    fail(f"{src} 中启用检查、保护插入点和首次建目录的顺序异常")
guard = '/usr/libexec/ty-storage guard "$cfg"'
if any("ty-storage guard" in line for line in lines):
    fail(f"启动模板已包含保护调用，拒绝重复插入：{src}")
lines.insert(anchor, '\t' + guard + ' || { logger -t transmission "未通过外置存储或访问检查，拒绝启动"; return 1; }\n')
# rc.common 自带的 reload 会重建 procd 实例，重新执行认证、目录校验和设置生成。
reload_fn = unique(r"reload_service\s*\(\s*\)\s*\{", 0, len(lines), "reload_service")
if [line.strip() for line in lines[reload_fn+1:reload_fn+3]] != ['procd_send_signal "$PROG"', '}']:
    fail("上游重载逻辑已变化，需重新核对")
del lines[reload_fn:reload_fn+3]
cmd = unique(r'procd_set_param command "\$PROG"', 0, len(lines), "Transmission 启动命令")
lines.insert(cmd + 1, '\tprocd_set_param file "$config_file"\n')
with dst.open("x") as out:
    out.writelines(lines)
check_script(dst)
written = dst.read_text()
if written.count(guard) != 1 or written.splitlines()[anchor].strip() != lines[anchor].strip():
    fail(f"未能验证写入的下载保护：{dst}")
print(f"已验证 {dst}：保护位于第 {anchor + 1} 行，首次创建目录位于第 {mkdir + 2} 行")
# 复用上游配置生成和用户鉴权，只在有效共享存在时启动服务和发布发现记录。
def patch_service(name, template, edits):
    source = Path("feeds/packages/net") / template
    content = source.read_text()
    for old, new in edits:
        if content.count(old) != 1:
            fail(f"{source} 中的 {name} 服务插入点 {old!r} 命中 {content.count(old)} 处")
        content = content.replace(old, new)
    target = Path("files/etc/init.d") / name
    with target.open("x") as out:
        out.write(content)
    check_script(target)


patch_service("ksmbd", "ksmbd-tools/files/ksmbd.init", [
    ('service_triggers()\n{', r'''extra_command "ty_refresh" "更新托管磁盘共享"
ty_refresh() {
	local cfg=/etc/ksmbd/ksmbd.conf before after
	# 管理员自建静态配置由其自行管理，不能用自动生成的 UCI 配置覆盖。
	[ -L "$cfg" ] || return 0
	[ "$(readlink -f "$cfg")" = "$(readlink -f /var/etc/ksmbd/ksmbd.conf)" ] || return 0
	before=$(sha256sum "$cfg") || return 1
	init_config || return 1
	after=$(sha256sum "$cfg") || return 1
	awk '/^\[[^]]+\]/ && tolower($0) !~ /^\[global\]/ {seen=1} END {if (!seen) exit 3}' "$cfg" || return $?
	if [ "$before" != "$after" ] || [ -e /var/run/ty-smb-reload.pending ]; then
		touch /var/run/ty-smb-reload.pending || return 1
		/usr/sbin/ksmbd.control -r || return 1
		rm /var/run/ty-smb-reload.pending || return 1
	fi
}

service_triggers()
{'''),
    ('config_get_sane name "$1" name', '''case "$1" in
		ty_share|ty_downloads)
			/usr/libexec/ty-storage ready data || return 0
			[ ! -L /tmp/run/ty-usb/data/Shared ] && [ ! -L /tmp/run/ty-usb/data/Downloads ] || return 0
			;;
	esac
	config_get_sane name "$1" name'''),
    ('\n	init_config\n', '''
	init_config
	if ! awk '/^\\[[^]]+\\]/ && tolower($0) !~ /^\\[global\\]/ {seen=1} END {exit !seen}' /etc/ksmbd/ksmbd.conf; then
		stop_service
		return 0
	fi
'''),
    ('[ -e /sys/module/ksmbd ] && stop_service', '[ -e /sys/module/ksmbd ] && stop_service reload'),
    ('	procd_close_instance', '''	procd_close_instance
	if ! cmp -s /usr/share/ty-smb.service /var/run/ty-smb.service; then
		cp /usr/share/ty-smb.service /var/run/ty-smb.service || { logger -t ksmbd "无法发布共享"; return 1; }
		/etc/init.d/avahi-daemon reload || logger -t ksmbd "无法更新局域网发现"
	fi'''),
    ('stop_service()\n{', '''stop_service()
{
	if [ "${1:-}" != reload ] && [ -f /var/run/ty-smb.service ]; then
		rm /var/run/ty-smb.service || return 1
		/etc/init.d/avahi-daemon reload || logger -t ksmbd "无法撤回共享发现"
	fi'''),
])
patch_service("wsdd2", "wsdd2/files/wsdd2.init", [
    ('network_get_device ifname lan', '''network_get_device ifname lan || return 0
	[ "$ifname" = br-lan ] || return 0'''),
    ('service_triggers() {', 'service_triggers() {\n	procd_add_reload_interface_trigger lan'),
])
# 服务描述按需写入内存，不在每次插拔时改写闪存。
advert = Path("files/etc/avahi/services/ty-smb.service")
static = Path("files/usr/share/ty-smb.service")
static.parent.mkdir(parents=True, exist_ok=True)
advert.rename(static)
advert.symlink_to("/var/run/ty-smb.service")
for model in ("brother", "epson", "scanner"):
    (advert.parent / f"ty-{model}.service").symlink_to(f"/var/run/ty-{model}.service")
PY
echo "diy-part2.sh 完成"
echo "=========================================="
