# TYFZA1 2.5G 局域网外设使用与验收

仅适用天邑 TYFZA1 2.5G FPGA 版。默认局域网桥为 `br-lan`，访客、隧道和外网不开放共享、打印和下载管理端口。使用单独供电的 USB 3.0 集线器，机械硬盘按厂商要求独立供电。磁盘须事先分区并有文件系统，固件不会格式化。只接入可信设备。

## 绑定存储

管理员在路由器本地终端执行 `block info`，根据容量、卷标确认 UUID，以下占位符需要替换。初次开机自动探测出的禁用记录可保留。若已有启用的挂载配置，先核对“系统 → 挂载点”，确保目标盘无写入并安全卸载，避免重复绑定。支持 ext4、exFAT、NTFS、FAT32。推荐 ext4，FAT32 不适合单个 4 GiB 及以上文件。

```sh
/usr/libexec/ty-storage disk data 硬盘UUID
/usr/libexec/ty-storage disk logs 日志U盘UUID
/usr/libexec/ty-storage ready data
/usr/libexec/ty-storage ready logs
```

角色分别对应 /tmp/run/ty-usb/data 和 /tmp/run/ty-usb/logs 下的真实挂载。ready 返回 0 表示 UUID 与可写挂载匹配。日志写入日志盘 .ty-log/system.log，约 4 MiB 轮转。未挂载时使用系统原有内存日志。新安装默认时区为上海，保留配置升级沿用原设置。管理页面提供硬盘休眠，默认关闭。SMART 查询可用 smartctl，部分 USB 桥不支持透传。

## 局域网共享

```sh
ksmbd.adduser -a usbshare
/usr/libexec/ty-storage share
```

按提示在设备上设置独立 SMB 密码。通过访达“连接服务器”或手机 SMB 客户端连接 `smb://路由器局域网地址/Shared`，用户名 usbshare。仅共享数据盘的 Shared 目录和只读 Downloads 目录，不共享日志盘或 BT 状态目录。已有 Shared 目录不会被接管，需确认 usbshare 的访问权限。Downloads 仅映射硬盘，首次在硬盘下载后创建。BT 选择日志 U 盘时，该盘的下载目录不会出现在 SMB 中。数据盘未挂载时，托管共享不发布。

## BT 下载

使用 `/usr/libexec/ty-storage bt data` 选择硬盘，或 `/usr/libexec/ty-storage bt logs` 选择 U 盘。切换会停用下载，不搬动原有任务。两块盘各自保存任务与进度。进入 LuCI 的 Transmission 配置，填写独立的 RPC 用户和密码，保持认证开启、端口 9091、自动端口映射关闭，启用服务。仅在可信内网访问 `http://路由器局域网地址:9091/transmission/web/`。下载位置为所选卷的 Downloads，仅用该目录，不在网页中指定其他位置。初始限制为同时下载 2 个任务、全局 48 个连接、下行 4096 KiB/s、上行 256 KiB/s。掉盘停写不能代替安全卸载，拔盘前先停下载、日志和共享并卸载。

## 爱普生 L1218 和兄弟 7040

兄弟按 DCP-7040 处理。两款都使用 USB 驱动打印。先在电脑上用与操作系统匹配的驱动直连打印测试页，再测试下列网络直通路径。部分驱动仅支持本地 USB，不一定能用于网络队列。

| 机型 | 建议槽位 | 电脑队列 |
|---|---|---|
| [爱普生 L1218](https://www.epson.com.cn/products/l-all-in-ones/l1218/) | 0 | 路由器 LAN 地址，TCP 9100，使用对应的 ESC/P-R 或 ESC/P Raster 驱动 |
| [兄弟 DCP-7040](https://support.brother.com/g/b/spec.aspx?c=us&lang=en&prod=dcp7040_us_as) | 1 | 路由器 LAN 地址，TCP 9101，使用支持该型号的打印驱动 |

本版不包含把手机文档转换为这两台打印机语言的驱动。识别到 L1218、L1210 Series 或 DCP-7040 时，脚本会拒绝新增 PDF 和 AirPrint 队列。设备名称不匹配时也不要强行选择这两种模式。手机直接打印需要另有支持相应驱动和手机协议的局域网打印主机。兄弟设备的扫描功能不在此版共享范围内。

先用 `ty-print list` 查看设备。下列命令假设 lp0 和 lp1 是两台不同的 USB 打印机。槽位 0、1、2 对应 TCP 9100、9101、9102。先核对型号，在 Mac 上选择对应驱动和 HP Jetdirect/Socket 协议。不要再在 p910nd 页面为同一端口创建其他实例。

```sh
ty-print bind 0 lp0 raw
ty-print bind 1 lp1 raw
```

优先按序列号匹配，无序列号时固定到同一集线器端口。重复身份拒绝分配。解绑示例为 `ty-print unbind 1`。换机前清空队列，确认旧任务已结束。若 CUPS 无法删除队列，解绑仍撤回广播并解除设备映射，返回失败时需先检查残留队列再复用槽位。自建队列不会被自动覆盖。保留配置升级可能带回修改过的旧队列和配置，通电接打印机前检查是否仍有指向 lp0 的旧队列。

### 其他具备直接打印能力的设备

- 支持原生 AirPrint 或 Mopria 的网络机型优先直接连接同一局域网，使用厂家提供的打印能力。
- 仅在打印机 USB 接口支持直接接收 PDF 时使用 `ty-print bind 0 lp0 pdf`。局域网 IPP 地址为 `ipp://路由器局域网地址:631/printers/USB0`。安卓和鸿蒙可尝试系统打印或厂商插件。
- 仅在 USB 接口同时支持 PDF 和 Apple Raster 时使用 `ty-print bind 0 lp0 air 设备实际URF能力列表`。从设备资料核实能力，不能只根据品牌或 Wi-Fi 支持情况推测。iOS 和 macOS 可通过同一局域网的 Bonjour 查找。仅发布已配置的队列，不做专有格式转换。驱动型 USB 机型可能只能从装有对应驱动的电脑打印。
- IPP 单次请求上限 16 MiB，调度器最多 3 个任务。局域网打印服务为可信网络设计，不向公网转发。打印机离线时手动队列仍可能显示，重新接入后核对任务。

## 验收与回退

请使用可恢复的备用设备。先备份配置和上一版镜像，确认机型与 SHA-256，保留原升级兼容性检查。分别验证开机、交换插拔顺序、错盘拒绝、日志轮转、匿名共享拒绝、BT 断盘与恢复、三队列互不串单及各系统打印测试页。未通过时停用相应服务。配置备份中含本机私有信息，只保留在受控位置。需要回退时使用同机型的上一版已验证镜像及其配套配置，不强刷、不跨机型恢复。
