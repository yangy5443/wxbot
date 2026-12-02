#!/bin/bash
# wxbot 一键更新: 从 GitHub 拉最新版, 覆盖 /opt/wxbot 里的程序并重启. 不动 /etc/wxbot.env.
set -e
[ "$(id -u)" = 0 ] || { echo "请用 root 运行"; exit 1; }
REPO=yangy5443/wxbot
URL="https://github.com/$REPO/archive/refs/heads/main.tar.gz"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
echo "正在下载最新版..."
curl -fsSL --retry 3 --connect-timeout 15 -o "$TMP/wxbot.tgz" "$URL" \
  || { echo "下载失败: 服务器连不上 GitHub, 或仓库不是公开的. 程序没有改动."; exit 1; }
mkdir "$TMP/src"
tar xzf "$TMP/wxbot.tgz" --strip-components=1 -C "$TMP/src"
python3 -m py_compile "$TMP/src/wxbot.py" \
  || { echo "新版本程序有语法错误, 已放弃更新. 程序没有改动."; exit 1; }
mkdir -p /opt/wxbot
cp "$TMP/src/"*.py "$TMP/src/"*.sh "$TMP/src/wxbot.service" "$TMP/src/wxbot.env.example" /opt/wxbot/
chmod +x /opt/wxbot/*.sh /opt/wxbot/*.py
bash /opt/wxbot/install.sh
