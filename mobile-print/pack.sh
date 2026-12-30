#!/bin/bash
# 仅在 ARM64 Docker 环境构建，镜像校验值与固件一起提交。
set -euo pipefail
cd "$(dirname "$0")"
output=${1:?请提供新的 .sqfs 绝对路径}
[[ "$output" = /* && ! -e "$output" ]] || { echo "输出须为不存在的绝对路径" >&2; exit 1; }
docker build --platform linux/arm64 --network host -t ty-mobile:local .
id=$(docker create --network none ty-mobile:local)
trap 'docker container rm "$id" >/dev/null' EXIT
docker export "$id" | sqfstar -root-uid 0 -root-gid 0 -root-mode 0755 \
  -p 'etc/hosts f 0644 0 0 printf "127.0.0.1 localhost\n"' \
  -comp xz -b 128K -processors 2 -no-progress -no-xattrs "$output" \
  .dockerenv etc/hosts etc/hostname etc/resolv.conf etc/shadow etc/gshadow etc/shadow- etc/gshadow- etc/ssl/private var/lib/apt/lists
shasum -a 256 "$output" | cut -d ' ' -f1 > ../files/etc/ty-mobile.sha256
echo "外置打印包已生成。重新构建后须同步固件内校验值。"
