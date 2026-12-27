#!/bin/bash
#
# 基于 P3TERX/Actions-OpenWrt 模板改造
# File name: diy-part2.sh
# Description: RTL9617C OpenWrt DIY script part 2（在 .config 加载之后运行，cwd = openwrt 根目录）
#
#   1) 时区 Asia/Shanghai (CST-8)
#   2) 校验 files/www/iptv.m3u8 是否被带入（只校验，不生成）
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

if [ -f "$CFG" ]; then
  sed -i "s/option timezone.*/option timezone 'CST-8'/" "$CFG"
  sed -i "s/option zonename.*/option zonename 'Asia\/Shanghai'/" "$CFG"
  echo "✅ config_generate 默认时区 -> CST-8 / Asia/Shanghai"
else
  echo "::warning::未找到 $CFG，跳过默认值修改"
fi

# ---------------------------------------------------------
# 2. 校验 IPTV 列表已随 files/ 带入
#    workflow 在上一步已执行 `mv files openwrt/files`，OpenWrt 构建系统会把
#    files/ 的内容原样覆盖进 rootfs。这里只做存在性与内容校验，出问题早报错。
#    → 最终固件里的路径：/www/iptv.m3u8
#    → 访问地址：http://192.168.1.1/iptv.m3u8
# ---------------------------------------------------------
IPTV="files/www/iptv.m3u8"

if [ -f "$IPTV" ]; then
  if head -n 1 "$IPTV" | grep -q '^#EXTM3U'; then
    echo "✅ IPTV 列表已带入: /www/iptv.m3u8 ($(grep -c '^#EXTINF' "$IPTV") 个频道, $(wc -c < "$IPTV") 字节)"
  else
    echo "::error::$IPTV 首行不是 #EXTM3U，文件可能损坏"
    exit 1
  fi
else
  echo "::warning::files/www/iptv.m3u8 不存在，固件将不含 IPTV 列表"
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
    "etc/init.d/ty-logs",
    "etc/init.d/ty-printers",
    "etc/uci-defaults/99-ty-usb",
    "etc/hotplug.d/block/95-ty-storage",
    "etc/hotplug.d/usbmisc/20-p910nd",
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
with dst.open("x") as out:
    out.writelines(lines)
check_script(dst)
written = dst.read_text()
if written.count(guard) != 1 or written.splitlines()[anchor].strip() != lines[anchor].strip():
    fail(f"未能验证写入的下载保护：{dst}")
print(f"已验证 {dst}：保护位于第 {anchor + 1} 行，首次创建目录位于第 {mkdir + 2} 行")
PY
echo "diy-part2.sh 完成"
echo "=========================================="
