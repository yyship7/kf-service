#!/bin/bash
# deploy.sh — 一键部署：提交 → 推送 → 数据库备份 → 服务器同步 → 安装依赖 → 重启验证
# 用法: ./scripts/deploy.sh [commit message]

set -euo pipefail

PROJECT_DIR="/Users/shipingyang/智能客服"
REMOTE="deploy"
SERVER="ubuntu@62.234.193.117"
SERVER_DIR="/home/ubuntu/kf-service"
BACKUP_DIR="/home/ubuntu/kf-service-backups"
SERVICE="kf-webhook"

cd "$PROJECT_DIR"

if [ -n "$(git status --short)" ]; then
    MSG="${1:-auto deploy: $(date '+%Y-%m-%d %H:%M:%S')}"
    git add -A
    git commit -m "$MSG"
    echo "已提交: $MSG"
else
    echo "无改动需要提交"
fi

echo "推送代码到服务器..."
git push "$REMOTE" master

echo "在线备份生产消息数据库..."
ssh "$SERVER" "mkdir -p '$BACKUP_DIR' && cd '$SERVER_DIR' && if [ -f .message_queue.db ]; then .venv/bin/python -c \"import pathlib,sqlite3,time; path=pathlib.Path('$BACKUP_DIR') / ('message_queue-' + time.strftime('%Y%m%d-%H%M%S') + '.db'); src=sqlite3.connect('.message_queue.db'); dst=sqlite3.connect(path); src.backup(dst); dst.close(); src.close(); print(f'数据库已备份到 {path}')\"; else echo '数据库尚不存在，跳过备份'; fi"

echo "服务器同步代码..."
ssh "$SERVER" "cd '$SERVER_DIR' && git fetch origin && git reset --hard origin/master"

echo "服务器安装或更新项目依赖..."
ssh "$SERVER" "cd '$SERVER_DIR' && .venv/bin/pip install --disable-pip-version-check -r requirements.txt"

echo "重启服务..."
ssh "$SERVER" "sudo systemctl restart '$SERVICE'"
sleep 3

STATUS=$(ssh "$SERVER" "sudo systemctl is-active '$SERVICE'")
if [ "$STATUS" = "active" ]; then
    HEALTH=$(ssh "$SERVER" "curl -s -m 10 http://localhost:7860/health")
    echo "部署成功，服务状态: $STATUS"
    echo "健康检查: $HEALTH"
else
    echo "部署失败，服务状态: $STATUS"
    echo "查看日志: ssh $SERVER sudo journalctl -u $SERVICE -n 50"
    exit 1
fi