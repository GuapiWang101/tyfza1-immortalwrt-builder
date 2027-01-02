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
- 服务配置由宿主 UCI 和固件模板生成。运行中直接操作移动 CUPS 所产生的队列状态、作业、回执及诊断缓存属于临时状态，服务重启后不保证保留。管理员持久化配置与旧版迁移范围见 USB-LAN.md。
- 运行期服务意外退出时，宿主在 2、5、15 秒后分别尝试恢复，每次重新检查挂载和摘要。挂载、身份或校验失败时不会持续重试，退出清理发现挂载点或回环设备仍被占用时停止自动恢复。
- 各型号独立并行查询，健康检查总等待预算为 1.7 秒，宿主请求上限为 4 秒。每次探测后间隔 2 秒，只为 HTTP 200 且出现在就绪列表中的队列保留广播。单个队列超时不会撤销另一台已确认就绪的打印机。
- `init.d/ty-mobile` 使用已校验的 UCI 槽位参数保持 procd 实例命令行稳定，单台打印机热插拔仅影响对应槽位的 `ports.json` 与广播状态，不会重启共享 `cupsd` 中断另一台打印机的在途任务。
- 固件覆盖的 `etc/init.d/p910nd` 以 UCI section 作为固定 procd 实例名（`procd_open_instance "$section"`），拔出其他槽位不会导致本槽位实例重编号或重启；`etc/init.d/cupsd` 改为 `USE_PROCD=1` 的宿主专属实例 `host-cupsd`（`/usr/sbin/cupsd -f`），启停不会误判或误杀 chroot 内 CUPS。

## RC8 扫描后端

采用 [dmikushin/brscan](https://github.com/dmikushin/brscan/tree/8e0cd8f003f70e4437ca74d387fe358492157ae4) 固定版本的 C 源码。构建时核对源码包摘要，执行 `adapt-scanner.py` 写入 DCP-7040 机型记录并移除解绑打印接口和重置整个 USB 配置的逻辑。库由 ARM64 构建阶段重新编译，修改后的构建源和许可文本随外置包保存在 `/usr/share/doc/ty-brscan/`，对应组件按原许可提供。设备参数参考 [DCP-7040 规格](https://support.brother.com/g/b/spec.aspx?c=us&lang=en&prod=dcp7040_us_as) 和 [brscan3 型号表记录](https://forum.ubuntuusers.de/topic/brother-geraet-scannt-nicht-mehr/)。这项适配仍需 USB 硬件验证。

宿主仅在卷、绑定摘要、USB 型号、接口端点和设备号相符时在 chroot 的私有 /dev 中生成该设备节点，并刷新就绪时间。服务按低权限用户运行。网页和 eSCL 共享一个设备任务，每批最多 35 张，临时任务限 16 个。设备查询、取消和下载经原局域网 HTTP 端口，只有 SANE 枚举成功后才启用扫描发现。任务失败或退出时保留的临时文件按既有作业目录回收。压缩 PDF 与 OCR 的实际容量受外置卷和单文件 96 MiB 限制。

### RC8 扫描与 eSCL 能力

- 网页与 eSCL 共用同一设备任务通道。平板单页，进稿器单面最多 35 张，分辨率为 100、150、200、300、400、600 dpi 等比例档位，不提供双面，传真功能排除。
- eSCL 由 `_uscan._tcp`（端口 8632）广播，`scan:UUID` 固定为 `9a7c4e20-7040-4d3b-8f1a-04f901e90001`（与 Bonjour TXT 记录、`ScannerCapabilities` 一致），能力描述含 `SupportedIntents`（Document、TextAndGraphic、Photo、Preview）。`Intent=Preview` 的分辨率上限压到 150 dpi。`ScannerStatus` 提供 `JobUuid`、`JobStateReasons`、`ImagesCompleted` 和 `ImagesToTransfer`。请求须通过路由器局域网 IP 或 `<主机名>.local` 访问 8632 端口，带 `Origin` 的跨站浏览器请求会被拒绝。
- 渐进交付：JPEG、PNG 每页处理完即可通过 `NextDocument` 逐页取走，未就绪时返回 503 并带 `Retry-After: 1`；PDF 须全部页面处理完成后整份交付一次，取走后再请求返回 404。`DELETE /eSCL/ScanJobs/<id>` 取消任务。
- 网页扫描页 `scan.html`：手机单列，电脑（宽度不小于 900 px）左侧设置、右侧预览与缩略图条。导出项有整份 PDF、单页图片、ZIP 图片包（`GET /api/scan/<id>/scan.zip`，含 `page-NNN.jpg|png`，启用 OCR 时另含 `scan.txt`）和 OCR 文本。保存到外置盘 `Scans/` 仅保存 `scan.pdf`。
- 复印：`POST /api/scan/<id>/copy` 请求体为 `{"copies": 1..99}`，交给兄弟打印队列的 `-n copies`；接收成功不代表已出纸。“扫描并复印”按钮在扫描 `ready` 后自动以当前份数提交一次，取消、失败、过期、手动删除或刷新页面均不会复印。
- 600 dpi 彩色占用路由器内存与时间较多，网页提示单次建议 1–3 页，仍允许提交；内存不足时降至 300 dpi 或灰度。

### 测试覆盖

`scan-smoke.py` 仅用于隔离容器（以 `-u 7:7` 运行，临时文件都在 `/tmp`）。它核对已编译的 DCP-7040 模型表，检查无设备时 `/api/scan` 离线响应，使用 SANE test 后端合成双页图像并在 OCR 关闭和开启两种情况下校验预览、PDF 页数、`job.available()` 的渐进状态，以及 `build_zip` 生成的 ZIP（`page-001.jpg`、`page-002.jpg`，OCR 时含 `scan.txt`）；同时核对固定 UUID 与 `capabilities()` XML 一致并含 `SupportedIntents`，以及 `parse_escl` 将 `Intent=Preview` 映射为 150 dpi。前端由 `tests/scan_frontend_harness.js` 在 Node vm 中加载真实 `scan.js`，覆盖离线禁用、轮询进度与缩略图、取消清理、刷新恢复、404 过期、扫描并复印、本地偏好与存储异常降级、600 dpi 彩色提示、507 与设备忙提示。合成测试不证明实体进稿、纸张检测或系统扫描客户端兼容，目前尚未连接实体 DCP-7040 验收。
