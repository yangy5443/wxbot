#!/bin/bash
# wxbot 安装/升级脚本 (Debian/Ubuntu, 需 root). 可重复运行: 只更新程序, 不动已有配置.
set -e
[ "$(id -u)" = 0 ] || { echo "请用 root 运行"; exit 1; }
cd /opt/wxbot
command -v python3 >/dev/null || { apt-get update -qq && apt-get install -y -qq python3; }
# 发图片要用的渲染工具 (约 800MB). 装不上也不影响文字功能, 程序会自动关掉发图.
RENDER_PKGS="chromium-headless-shell fonts-noto-cjk libjs-katex fonts-katex python3-markdown python3-pil"
if ! dpkg -s $RENDER_PKGS >/dev/null 2>&1; then
  echo "正在安装渲染工具 (只在第一次需要, 要几分钟)..."
  DEBIAN_FRONTEND=noninteractive apt-get update -qq || true
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends $RENDER_PKGS \
    || echo "渲染工具没装上, 机器人仍可用, 只是不能发图片。"
fi

if [ ! -f /etc/wxbot.env ]; then
  cp wxbot.env.example /etc/wxbot.env
  TOKEN=$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')
  sed -i "s/^WX_TOKEN=.*/WX_TOKEN=$TOKEN/" /etc/wxbot.env
  # 微信只认 80/443 端口. 80 空着就直接用; 被占了就先用 8080, 之后再配转发.
  if ss -ltn 2>/dev/null | awk '{print $4}' | grep -qE '[:.]80$'; then
    PORT80_BUSY=1
  else
    sed -i 's/^BIND=.*/BIND=0.0.0.0/; s/^PORT=.*/PORT=80/' /etc/wxbot.env
  fi
fi
# v2: 思考和正文共用 max_tokens, 旧的 1500 太小
sed -i 's/^MAX_TOKENS=1500$/MAX_TOKENS=8000/' /etc/wxbot.env
# v3: 默认改为 Fable + 思考 medium + 搜索开 (只在第一次升级到 v3 时执行一次)
if [ ! -f /opt/wxbot/.v3-defaults ]; then
  sed -i 's/^MODEL=.*/MODEL=claude-fable-5-2/' /etc/wxbot.env
  grep -q '^EFFORT=' /etc/wxbot.env || echo 'EFFORT=medium' >> /etc/wxbot.env
  grep -q '^SEARCH=' /etc/wxbot.env || echo 'SEARCH=on' >> /etc/wxbot.env
  rm -f /var/lib/wxbot/settings.json /var/lib/private/wxbot/settings.json
  touch /opt/wxbot/.v3-defaults
fi
# v12: 对话记忆改为按 token 算 (HISTORY_TOKENS), 旧的 20 轮上限只在第一次升级时去掉一次
if [ ! -f /opt/wxbot/.v12-history ]; then
  sed -i 's/^MAX_TURNS=20$/MAX_TURNS=0/' /etc/wxbot.env
  touch /opt/wxbot/.v12-history
fi
chmod 600 /etc/wxbot.env

cp wxbot.service /etc/systemd/system/wxbot.service
# 以后升级只需敲 wxbot-update
install -m 755 update.sh /usr/local/bin/wxbot-update
systemctl daemon-reload
systemctl enable -q wxbot
systemctl restart wxbot
sleep 4

echo "=============================================="
systemctl is-active -q wxbot && echo "服务状态: 运行中" || { echo "服务状态: 没起来, 日志如下"; journalctl -u wxbot -n 20 --no-pager; }
python3 selftest.py || true
PORT=$(grep '^PORT=' /etc/wxbot.env | cut -d= -f2)
IP=$(hostname -I | awk '{print $1}')
if [ "$PORT" = 80 ]; then
  echo "接口 URL : http://$IP/wx"
else
  echo "机器人监听在 $PORT 端口 (80 被其他程序占用时, 经 Cloudflare 域名转发过来)."
fi
echo "底部菜单: $(journalctl -u wxbot --since "-15s" --no-pager 2>/dev/null | grep -o "menu.*" | tail -1)"
echo "接口 Token: $(grep '^WX_TOKEN=' /etc/wxbot.env | cut -d= -f2)"
grep -q "^ANTHROPIC_API_KEY=sk-" /etc/wxbot.env || echo "提醒: API key 还没填对 (应以 sk-ant- 开头)."
echo "=============================================="
