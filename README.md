# wxbot

微信测试号 <-> Claude API 的桥接程序。单文件 Python，无第三方依赖，用 systemd 运行。

## 更新

在服务器上以 root 运行：

```bash
wxbot-update
```

它会从本仓库下载最新版、覆盖 `/opt/wxbot`、重启服务。配置文件 `/etc/wxbot.env`（含所有密钥）不在仓库里，更新也不会动它。

## 文件

- `wxbot.py` 主程序
- `install.sh` 安装/升级（可重复运行）
- `update.sh` 即 `wxbot-update`
- `wxbot.service` systemd 单元
- `wxbot.env.example` 配置模板
- `selftest.py` 本机自测
