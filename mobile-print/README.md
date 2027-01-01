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
- 队列门控：`prepare()` 初始把队列写为 `State Stopped` + `Accepting No`，运行期由 `QueueGate` 每秒按端口监听与监控数据新鲜度（含设备在线、型号身份与存储卷状态）单独切换目标队列，不重启共享 `cupsd`、不影响另一槽位；单条命令失败或超时会把该队列状态标记为未知，下一周期无论目标是否反转都重新同步，稳定时不再重复发送命令。
- 不做日志脱敏：`/api/health`、`CupsLogWatch`、错误响应与 stderr 完整保留原始可读诊断信息（文档名、用户名、路径、主机名），仅清理换行与不可打印控制字符。
- 宿主机 `ty-mobile` 启动探活及监控循环每 2 秒读取 `http://<LAN>:8632/api/health`，仅在 HTTP `200` 且对应队列位于 `"queues"` 列表时挂载 `/var/run/ty-<queue>.service`；端口失联、设备拔出、状态未知或 HTTP `503` 时自动撤销对应 AirPrint 广播，仅在符号链接集合变化时重载 `avahi-daemon`。
- `init.d/ty-mobile` 使用已校验的 UCI 槽位参数保持 procd 实例命令行稳定，单台打印机热插拔仅影响对应槽位的 `ports.json` 与广播状态，不会重启共享 `cupsd` 中断另一台打印机的在途任务。
- 固件覆盖的 `etc/init.d/p910nd` 以 UCI section 作为固定 procd 实例名（`procd_open_instance "$section"`），拔出其他槽位不会导致本槽位实例重编号或重启；`etc/init.d/cupsd` 改为 `USE_PROCD=1` 的宿主专属实例 `host-cupsd`（`/usr/sbin/cupsd -f`），启停不会误判或误杀 chroot 内 CUPS。
