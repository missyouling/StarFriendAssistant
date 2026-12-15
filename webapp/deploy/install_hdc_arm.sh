#!/bin/bash
# 在 ARM64 (aarch64) 的 Ubuntu 上安装鸿蒙 hdc 客户端
# 原理：官方 SDK 只提供 x86_64 版 hdc，用 binfmt + qemu-user 直接跑（非容器，避免 qemu 内 dpkg 崩溃）
set -euo pipefail

SDK_URL=https://repo.huaweicloud.com/harmonyos/os/5.0.1-Release/ohos-sdk-windows_linux-public.tar.gz
WORK=/tmp/sfa-hdc-install
ZIP=linux/toolchains-linux-x64-5.0.1.111-Release.zip

echo "==> 1/5 下载官方 SDK（2.5G，只取 toolchains 那一份 zip）"
mkdir -p "$WORK" && cd "$WORK"
[ -f sdk.tar.gz ] || curl -L --retry 3 -C - -o sdk.tar.gz "$SDK_URL"
tar -xzf sdk.tar.gz "$ZIP"
cd linux && unzip -q -o "$(basename "$ZIP")"

echo "==> 2/5 安装到 /opt/sfa"
sudo mkdir -p /opt/sfa
sudo rm -rf /opt/sfa/toolchains
sudo cp -r toolchains /opt/sfa/toolchains
sudo mkdir -p /opt/sfa/bin
sudo ln -sf /opt/sfa/toolchains/hdc /opt/sfa/bin/hdc

echo "==> 3/5 安装 qemu-user + binfmt"
sudo DEBIAN_FRONTEND=noninteractive apt-get -qq update
sudo DEBIAN_FRONTEND=noninteractive apt-get -qq install -y qemu-user-static binfmt-support

echo "==> 4/5 补 x86_64 运行库（ports 源没有 amd64，必须加 archive 源）"
if ! dpkg --print-foreign-architectures | grep -q amd64; then
  sudo dpkg --add-architecture amd64
fi
if [ ! -f /etc/apt/sources.list.d/amd64.list ]; then
  printf 'deb [arch=amd64] http://archive.ubuntu.com/ubuntu noble main universe\ndeb [arch=amd64] http://archive.ubuntu.com/ubuntu noble-updates main universe\ndeb [arch=amd64] http://archive.ubuntu.com/ubuntu noble-security main universe\n' \
    | sudo tee /etc/apt/sources.list.d/amd64.list >/dev/null
fi
sudo apt-get -qq update || true
sudo DEBIAN_FRONTEND=noninteractive apt-get -qq install -y \
  libc6:amd64 libstdc++6:amd64 libatomic1:amd64 libgcc-s1:amd64 libusb-1.0-0:amd64

echo "==> 5/5 验证"
/opt/sfa/bin/hdc -v
/opt/sfa/bin/hdc start >/dev/null 2>&1 || true
/opt/sfa/bin/hdc list targets || true
