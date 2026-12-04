#!/usr/bin/env bash
# ============================================================
# deploy.sh — 多云端自动同步系统 一键部署脚本（Ubuntu）
# 目标机器：国内云主机（1核1G Ubuntu，磁盘 10-20GB）
#
# 用法：
#   sudo bash deploy.sh
#
# 可选环境变量：
#   RUN_USER        运行用户（默认 root，见下方说明）
#   WEBDAV_PORT     WebDAV 端口（默认 8080）
#   WEBDAV_USER     WebDAV 用户名（默认 inboxuser）
#   WEBDAV_PASS     WebDAV 密码（默认 CHANGE_ME_STRONG_PASSWORD，务必修改）
#   SKIP_WEBDAV=1   跳过 systemd WebDAV 服务安装
#
# 说明：本脚本只做“机械性”部署（装依赖、建目录、拷代码、装 WebDAV 服务）。
#       涉及密钥的步骤（config.yaml、rclone remote、Gitee/GitHub 令牌、cron）
#       无法自动化，脚本末尾会给出清单。
# ============================================================
set -euo pipefail

APP_DIR="/opt/cloud-sync"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_USER="${RUN_USER:-root}"
WEBDAV_PORT="${WEBDAV_PORT:-8080}"
WEBDAV_USER="${WEBDAV_USER:-inboxuser}"
WEBDAV_PASS="${WEBDAV_PASS:-CHANGE_ME_STRONG_PASSWORD}"

if [ "$(id -u)" -ne 0 ]; then
  echo "请用 root 运行：sudo bash deploy.sh" >&2
  exit 1
fi

echo "==> [1/6] 安装系统依赖 (python3, pip, git, rclone)"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y python3 python3-pip git rclone

echo "==> [2/6] 安装 Python 依赖 (PyYAML, requests)"
# Debian 13+ 有 PEP 668 限制，优先用 apt 包，失败再退回 --break-system-packages
if apt-get install -y python3-yaml python3-requests >/dev/null 2>&1 && \
   python3 -c "import yaml, requests" >/dev/null 2>&1; then
  echo "    python deps ok (apt)"
else
  python3 -m pip install --upgrade pip >/dev/null 2>&1 || true
  python3 -m pip install --break-system-packages PyYAML requests
fi
python3 -c "import yaml, requests; print('    deps ok')"

echo "==> [3/6] 创建目录结构"
install -d "$APP_DIR/inbox" "$APP_DIR/state" "$APP_DIR/tmp" "$APP_DIR/archive_local"

echo "==> [4/6] 拷贝代码文件"
cp -f \
  "$SRC_DIR/sync_engine.py" \
  "$SRC_DIR/adapters.py" \
  "$SRC_DIR/alerter.py" \
  "$SRC_DIR/manifest.py" \
  "$SRC_DIR/requirements.txt" \
  "$APP_DIR/"
# 已存在 config.yaml 则不覆盖，避免冲掉已填好的密钥
[ -f "$APP_DIR/config.yaml" ] || cp -f "$SRC_DIR/config.yaml" "$APP_DIR/config.yaml"

echo "==> [5/6] 设置权限"
if [ "$RUN_USER" = "root" ]; then
  chown -R root:root "$APP_DIR"
else
  id "$RUN_USER" >/dev/null 2>&1 || { echo "用户 $RUN_USER 不存在，请先创建" >&2; exit 1; }
  chown -R "$RUN_USER":"$RUN_USER" "$APP_DIR"
fi
chmod 600 "$APP_DIR/config.yaml"   # 配置文件含密钥

if [ "${SKIP_WEBDAV:-0}" = "1" ]; then
  echo "==> [6/6] 已按 SKIP_WEBDAV=1 跳过 WebDAV 服务安装"
else
  echo "==> [6/6] 安装收件箱 WebDAV systemd 服务"
  cat > /etc/systemd/system/inbox-webdav.service <<EOF
[Unit]
Description=Inbox WebDAV for cloud-sync
After=network.target

[Service]
Type=simple
User=$RUN_USER
ExecStart=/usr/bin/rclone serve webdav $APP_DIR/inbox --addr :$WEBDAV_PORT --user $WEBDAV_USER --pass '$WEBDAV_PASS'
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable --now inbox-webdav
  echo "    WebDAV 地址：http://<服务器公网IP>:$WEBDAV_PORT （用户 $WEBDAV_USER）"
fi

cat <<EOF

======================================================
 机械部署完成。以下是需要你手动完成的步骤：
======================================================
1) 填写密钥配置：
     vim $APP_DIR/config.yaml
   - Notion: token（Integration 页生成）、parent_page_id
   - Gitee/GitHub: remote_url、token（建私有仓库 + 私人令牌）

2) 配置百度网盘（经 Alist 的 WebDAV）：
     rclone config   # 新建 remote，name=baidu_alist，类型 webdav，url 填 Alist 的 /dav 地址
   验证：
     rclone lsd baidu_alist:

3) 配置 cron（每 5 分钟同步一次）：
     crontab -e
   */5 * * * * cd $APP_DIR && /usr/bin/python3 sync_engine.py --config $APP_DIR/config.yaml >> /var/log/cloud-sync.log 2>&1

4) 干跑验证 + 正式运行：
     cd $APP_DIR && python3 sync_engine.py --dry-run
     cd $APP_DIR && python3 sync_engine.py

5) 安全加固（务必执行）：
   - WebDAV 密码当前为占位符，立即修改：
       sudo systemctl edit --full inbox-webdav  # 改 --pass 的值
       sudo systemctl restart inbox-webdav
   - 云厂商安全组只放行你自己的 IP（或套 Nginx + HTTPS + Basic Auth），不要裸奔到公网
EOF
