# 外置 ARM64 打印服务

运行要求和用户操作见仓库根目录 USB-LAN.md。运行包使用固定摘要的 Debian trixie-slim 基础镜像，含 CUPS 2、cups-filters、Ghostscript、brlaser 和 ESC/P-R。软件包版本在运行包 /opt/print/versions.txt，许可声明在 /usr/share/doc/。重建时 Debian 更新可能改变版本和文件摘要。请保留原始包及其配套固件，不要混用。客户分发前需要核对各组件授权和对应源码交付要求。

## 构建与校验

在 ARM64 Docker 主机上安装支持 sqfstar 的 squashfs-tools 和 shasum。进入 mobile-print 目录，用 bash pack.sh /绝对路径/ty-mobile.sqfs 生成只读包，输出路径必须尚不存在。将更新后的 files/etc/ty-mobile.sha256 与固件一起发布。程序不会在路由器下载或安装依赖。运行时使用外置盘暂存作业，关闭客户端文档名访问日志。只适用于可信内网。

## 独立测试

在无网络容器中执行，接收器仅绑定回环地址，禁止用真实客户文档测试。smoke 需要同时覆盖回环与真实非回环 LAN：在 `--network none` 容器的独立网络命名空间中创建临时 `br-lan` 文档网段地址（如 `192.168.250.1/24`，不对外发布），在该地址上启动 main.py，再以 `TY_TEST_LAN` 指定同一地址运行 smoke.py；不要把 `127.0.0.2` 当作 LAN（CUPS `valid_host` 对回环来源只接受 `localhost`/`127.0.0.1`/`[::1]`）。

```sh
docker run -d --network none --read-only --tmpfs /jobs:uid=7,gid=7,mode=700 --tmpfs /tmp \
  --name ty-check --entrypoint /usr/bin/sleep ty-mobile:local infinity
pid=$(docker inspect -f '{{.State.Pid}}' ty-check)
sudo nsenter -t "$pid" -n ip link set lo up
sudo nsenter -t "$pid" -n ip link add br-lan type dummy || \
  sudo nsenter -t "$pid" -n ip link add br-lan type veth peer name ty-lan-peer
sudo nsenter -t "$pid" -n ip addr add 192.168.250.1/24 dev br-lan
sudo nsenter -t "$pid" -n ip link set br-lan up
docker exec -d ty-check /usr/bin/python3 -IB /opt/print/main.py 192.168.250.1 brother=1 epson=0
# 目标打印端口 (9100/9101) 未监听时，/api/health 返回 503 并带 link=port_down；监听就绪后返回 200
docker exec -i -e HOME=/tmp -e TY_TEST_LAN=192.168.250.1 ty-check python3 - < smoke.py
docker rm -f ty-check
```

smoke.py 检查未嵌字 PDF 的中文笔画、可信局域网下的多阶段作业（`Create-Job` 用 `0x02` job-template 分组传递 `job-hold-until=indefinite`，`Send-Document` 传 `last-document=false` 后再 `Close-Job`）与任意用户取消、批量取消（`Cancel-Jobs` `0x0038` 与 `Cancel-My-Jobs` `0x0039`）、IPP 属性与非法 Host 拒绝、离线/端口断开时直接 IPP 返回明确的 `0x0506`（`server-error-not-accepting-jobs`）与端口恢复后自动可提交（P1-01 门控）、拒绝非法提交以及两种驱动输出。CI 在 `--network none` 容器的独立网络命名空间内创建临时非回环 `br-lan` 文档网段地址（默认 `192.168.250.1`，可用 `TY_TEST_LAN` 覆盖），不把 `127.0.0.2` 当 LAN：CUPS `valid_host` 对回环来源只接受 `localhost`/`127.0.0.1`/`[::1]`；同时保留回环与真实非回环两类正向取消测试（含 `ImmortalWrt.local` Host 正向与非法 Host 400）。`wait_ready()` 只在响应字段完整、`service_error` 为空且目标队列状态明确（在线：`ready`/`accepting`/`link=ok`；离线：`link=port_down`、`accepting=false`、`ready=false`）时才返回。所有 IPP 断言都严格校验 HTTP 状态码、`Content-Type: application/ipp` 与真实 IPP 状态码，不把 HTML 或文本正文当 IPP 状态码。PDF、PWG Raster 和 Apple Raster 经 IPP 提交，JPEG、PNG 经网页接口提交。验收依据是对应 TCP 端口收到有正确指令头的输出，不能替代三端手机与两台真实打印机的出纸验收。

## 发现广播与实例稳定性

- 局域网视为完全可信网络（保留 WAN 外网隔离）：`cupsd.conf` 不设认证、属主拦截或管理限制，`<Location /admin>` 与全部 IPP 操作对本机 `127.0.0.1`、Unix socket 及 `br-lan` 开放，便于容器内以 `lp` 身份执行 `cupsaccept`/`cupsreject`/`cupsenable`/`cupsdisable` 同步队列门控。
- 移动队列启动时拒收并暂停。宿主按槽位核对 USB 身份、型号、端口和外置卷，换绑后旧实例不会放行新身份。队列控制线程会核对 CUPS 实际状态，离线时纠正外部误开，在线时保留观察到的人工暂停与拒收。控制命令部分失败时按未知状态重试。
- 诊断日志不脱敏。常规详情限制在 160 字符内，标准错误限制在每行 512 字符内，近期缓存默认保留 180 秒。先按已登记作业号关联队列，再解析明确的队列字段。
- 服务配置由宿主 UCI 和固件模板生成；管理员对移动 CUPS 队列的人工暂停/拒收及自定义 `Option` 选项会持久化到 `/etc/ty-mobile-state/ty-mobile-state.json`（随保留配置升级一并备份，重启后自动恢复，且不包含因 USB 断线产生的临时暂停状态）。原始打印作业、回执与诊断缓存仍属于临时状态。
- 运行期服务意外退出时，宿主在 2、5、15 秒后分别尝试恢复，每次重新检查挂载和摘要。挂载、身份或校验失败时不会持续重试，退出清理发现挂载点或回环设备仍被占用时停止自动恢复；监控进程异常退出时主脚本自动拉起，卷身份连续丢失时主动结束旧实例并清扫残留 chroot 进程。
- 各型号独立并行查询，健康检查总等待预算为 1.7 秒，宿主请求上限为 4 秒。每次探测后间隔 2 秒，只为 HTTP 200 且出现在就绪列表中的队列保留广播。单个队列超时不会撤销另一台已确认就绪的打印机。
- `init.d/ty-mobile` 将校验后的绑定摘要与卷挂载 ID 写入 procd 环境参数：单台打印机热插拔仅影响对应槽位的 `ports.json` 与广播状态，不重启共享 `cupsd`；换绑或重挂磁盘时触发受控重载。
- 固件覆盖的 `etc/init.d/p910nd` 以 UCI section 作为固定 procd 实例名（`procd_open_instance "$section"`），拔出其他槽位不会导致本槽位实例重编号或重启；`etc/init.d/cupsd` 改为 `USE_PROCD=1` 的宿主专属实例 `host-cupsd`（`/usr/sbin/cupsd -f`），启停不会误判或误杀 chroot 内 CUPS。

## RC9 扫描后端与稳定性强化

采用 [dmikushin/brscan](https://github.com/dmikushin/brscan/tree/8e0cd8f003f70e4437ca74d387fe358492157ae4) 固定版本的 C 源代码。构建时核对源码包摘要，执行 `adapt-scanner.py` 写入 DCP-7040 机型记录、移除解绑打印接口与重置整机 USB 配置的逻辑，并修补 USB 读错/超时不得伪装成正常页尾补白、USB 写入短写与负值必须判错、以及进稿前校验平板/ADF 来源一致性等底层缺陷。ARM64 构建阶段同步编译并执行 `test-brscan.c` 真实 C 状态机单元测试，修改后的构建源、测试代码与许可文本随外置包保存在 `/usr/share/doc/ty-brscan/`，对应组件按原许可提供。设备参数参考 [DCP-7040 规格](https://support.brother.com/g/b/spec.aspx?c=us&lang=en&prod=dcp7040_us_as) 和 [brscan3 型号表记录](https://forum.ubuntuusers.de/topic/brother-geraet-scannt-nicht-mehr/)。这项适配仍需 USB 硬件验证。

宿主仅在卷、绑定摘要、USB 型号、接口端点和设备号相符时在 chroot 的私有 /dev 中生成该设备节点（每次同步均重新核对设备号、7:7 属主与 0600 权限），并刷新就绪时间。服务按低权限用户运行，进程地址空间硬上限 `224 MiB`，单文件上限 `256 MiB`。网页和 eSCL 共享一个设备任务，每批最多 35 张，临时任务限 16 个；接单前按分辨率、颜色、页数与输出组合保守估算外置盘空间，任务失败或取消后立即回收页面文件。600 dpi 大尺寸彩色页采用无损直封 PDF + 原生 `pdftoppm` 流式生成预览与 `<=300 dpi` 灰度 OCR 输入（保留 600 dpi 原图，同时保证 Tesseract 远低于 224 MiB 内存上限）。

### RC9 扫描与 eSCL 能力

- 网页与 eSCL 共用同一设备任务通道。平板单页，进稿器单面最多 35 张；按驱动真实能力宣告分辨率档位（彩色/黑白 100–600 dpi，灰度 100–400 dpi）及亮度/对比度可用性（灰度支持两者，黑白仅支持亮度，彩色禁用），不提供双面，传真功能排除。
- eSCL 由 `_uscan._tcp`（端口 8632）广播，宿主动态生成带真实 LAN IPv4 `adminurl` 与持久化设备 UUID（`/etc/ty-mobile-state/scanner.uuid`）的服务记录。`ScannerCapabilities` 将 `SupportedIntents` 置于输入能力顶层，声明最小扫描区域 100（约 8.5 mm）并按颜色分设 `SettingProfile`。`Intent=Preview` 默认 150 dpi 且固定 1 页，请求 >150 dpi 显式拒绝。`ScannerStatus` 提供 `AdfState`、`JobUuid`、`JobStateReasons`、`ImagesCompleted` 和实时就绪的 `ImagesToTransfer`。网页与 eSCL 均支持 LAN IP 与 `<主机名>.local:8632` 访问，跨站带 `Origin` 请求拒绝。
- 真流式渐进交付：采集线程运行 `scanimage` 的同时，处理线程按 `.part` 落盘顺序逐页渲染并即时开放 `NextDocument`，未就绪时返回 503 并带 `Retry-After: 1`；PDF 须全部页面处理完成后整份交付一次，取走后再请求返回 404；失败或取消后绝不交付已处理页面。`DELETE /eSCL/ScanJobs/<id>` 取消并清理活动任务引用。
- 网页扫描页 `scan.html`：手机单列，电脑（宽度不小于 900 px）左侧设置、右侧预览与缩略图条；预览/下载采用并发读写锁避免多图抢锁 409，取消操作保留“取消中”等待状态直至设备空闲，轮询带单调序号禁止终态回退。导出项有整份 PDF、单页图片、零落盘流式 ZIP 图片包（`GET /api/scan/<id>/scan.zip`，不受单文件上限限制）和 OCR 文本。保存到外置盘 `Scans/` 仅保存 `scan.pdf`。
- 复印：`POST /api/scan/<id>/copy` 请求体为 `{"copies": 1..99}`，交给兄弟打印队列；单份合并 PDF 超过 31 MiB 时自动按 <=28 MiB 分批提交。“扫描并复印”按钮在扫描 `ready` 后自动提交一次，取消、失败、过期、手动删除或刷新页面均不会复印。网页打印页 `page.js` 在当前浏览器会话（`sessionStorage`）中限时保存打印回执，刷新后可继续查询或取消。

### 测试覆盖

ARM64 构建期同时运行 `test-brscan` C 驱动单元测试（覆盖 USB 读错/超时/短页、短写/负写、平板/ADF 来源冲突）、`smoke.py`（打印链路）和 `scan-smoke.py`（以 `-u 7:7` 运行：校验 DCP-7040 模型表、`/api/scan` 能力矩阵、eSCL `SupportedIntents` 层级与最小区域、流式 ZIP，以及在真实 `224 MiB RLIMIT_AS` + `256 MiB RLIMIT_FSIZE` 硬限额子进程下对 600 dpi 全页彩色 A4 `4960×7016` 与 Legal `5100×8400` 执行完整渲染 + JPEG + Tesseract OCR）。本地回归测试含 `tests/test_rc9.py`、`tests/scan_frontend_harness.js` 和 `tests/frontend_harness.js`。合成与离线测试不代替实体 TYFZA1 + DCP-7040 + L1218 真机验收。
