# 外置 ARM64 打印服务

运行要求和用户操作见仓库根目录 USB-LAN.md。运行包使用固定摘要的 Debian trixie-slim 基础镜像，含 CUPS 2、cups-filters、Ghostscript、brlaser 和 ESC/P-R。软件包版本在运行包 /opt/print/versions.txt，许可声明在 /usr/share/doc/。重建时 Debian 更新可能改变版本和文件摘要。请保留原始包及其配套固件，不要混用。客户分发前需要核对各组件授权和对应源码交付要求。

## 构建与校验

在 ARM64 Docker 主机上安装支持 sqfstar 的 squashfs-tools 和 shasum。进入 mobile-print 目录，用 bash pack.sh /绝对路径/ty-mobile.sqfs 生成只读包，输出路径必须尚不存在。将更新后的 files/etc/ty-mobile.sha256 与固件一起发布。程序不会在路由器下载或安装依赖。运行时使用外置盘暂存作业，关闭客户端文档名访问日志。只适用于可信内网。

## 独立测试

在无网络容器中执行，接收器仅绑定回环地址，禁止用真实客户文档测试。启动时等待本地健康接口可用后再运行 smoke.py。

```sh
docker run -d --network none --read-only --tmpfs /jobs:uid=7,gid=7,mode=700 --tmpfs /tmp --name ty-check ty-mobile:local 127.0.0.2 brother=1 epson=0
# 目标打印端口 (9100/9101) 未监听时，/api/health 返回 503 并带 link=port_down；监听就绪后返回 200
docker exec ty-check python3 -c 'import http.client as h, json; c=h.HTTPConnection("127.0.0.2",8632); c.request("GET","/api/health"); r=c.getresponse(); d=json.loads(r.read()); assert r.status in (200, 503) and "printers" in d'
docker exec -i -e HOME=/tmp ty-check python3 - < smoke.py
docker stop ty-check
```

smoke.py 检查未嵌字 PDF 的中文笔画、IPP 同名与异名任务取消、批量取消策略拒绝（`Cancel-Jobs` `0x0038` 与 `Cancel-My-Jobs` `0x0039`）、IPP 属性、拒绝非法提交以及两种驱动输出。PDF、PWG Raster 和 Apple Raster 经 IPP 提交，JPEG、PNG 经网页接口提交。验收依据是对应 TCP 端口收到有正确指令头的输出，不能替代三端手机与两台真实打印机的出纸验收。

## 发现广播与实例稳定性

- `cupsd.conf` 保持 `<Location /admin>` 为 `Deny from all`，不向局域网开放管理接口。
- 宿主机 `ty-mobile` 启动探活及监控循环每 2 秒读取 `http://<LAN>:8632/api/health`，仅在 HTTP `200` 且对应队列位于 `"queues"` 列表时挂载 `/var/run/ty-<queue>.service`；端口失联、设备拔出、状态未知或 HTTP `503` 时自动撤销对应 AirPrint 广播，仅在符号链接集合变化时重载 `avahi-daemon`。
- `init.d/ty-mobile` 使用已校验的 UCI 槽位参数保持 procd 实例命令行稳定，单台打印机热插拔仅影响对应槽位的 `ports.json` 与广播状态，不会重启共享 `cupsd` 中断另一台打印机的在途任务。
