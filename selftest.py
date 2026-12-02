#!/usr/bin/env python3
"""本机自测: 模拟微信的接口验证请求, 看程序是否正确应答."""
import hashlib, sys, urllib.request

cfg = {}
for line in open("/etc/wxbot.env" if len(sys.argv) < 2 else sys.argv[1], encoding="utf-8"):
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        cfg[k.strip()] = v.strip()
port = cfg.get("PORT", "8080")
sig = hashlib.sha1("".join(sorted([cfg["WX_TOKEN"], "1", "2"])).encode()).hexdigest()
url = f"http://127.0.0.1:{port}/wx?signature={sig}&timestamp=1&nonce=2&echostr=selftest-ok"
try:
    body = urllib.request.urlopen(url, timeout=5).read().decode()
except Exception as e:
    print("自测失败:", e); sys.exit(1)
print("自测通过" if body == "selftest-ok" else f"自测失败: 返回了 {body!r}")
sys.exit(0 if body == "selftest-ok" else 1)
