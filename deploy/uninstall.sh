#!/usr/bin/env bash
# 一键无痕撤退卸载脚本（在服务器上以有 sudo 权限的账号执行）
# 用法: ssh union-cvm "bash -s" < deploy/uninstall.sh
set -euo pipefail

echo "[1/4] 停止并移除 systemd 服务..."
sudo systemctl stop fuckwx-relay.service 2>/dev/null || true
sudo systemctl disable fuckwx-relay.service 2>/dev/null || true
sudo rm -f /etc/systemd/system/fuckwx-relay.service
sudo systemctl daemon-reload

echo "[2/4] 移除 Nginx 路由片段并平滑重载..."
for site in /etc/nginx/sites-enabled/*; do
    if [ -f "$site" ] && sudo grep -q "fuckwx-im-bridge.conf" "$site"; then
        sudo sed -i '/fuckwx-im-bridge\.conf/d' "$site"
    fi
done
sudo rm -f /etc/nginx/snippets/fuckwx-im-bridge.conf
sudo nginx -t && sudo systemctl reload nginx

echo "[3/4] 彻底粉碎 /opt/fuckwx 代码、配置与加密数据目录..."
sudo rm -rf /opt/fuckwx

echo "[4/4] 清理专用隔离系统账户 fuckwx..."
sudo userdel fuckwx 2>/dev/null || true

echo "✅ 撤退完成：服务器上所有服务、Nginx 路由、数据目录与系统用户已 100% 清除无痕。"
