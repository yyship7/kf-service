#!/bin/bash
# deploy.sh — 一键部署：git push → 服务器 pull → 重启服务
# 用法: ./scripts/deploy.sh [commit message]
#
# 工作流:
#   1. 本地 git add + commit（如有改动）
#   2. git push 到服务器裸仓库
#   3. SSH 到服务器 git pull（到工作目录）
#   4. 重启 kf-webhook 服务
#   5. 验证健康检查

set -e

PROJECT_DIR="/Users/shipingyang/智能客服"
REMOTE="deploy"
SERVER="ubuntu@62.234.193.117"
SERVER_DIR="/home/ubuntu/kf-service"
SERVICE="kf-webhook"

cd "$PROJECT_DIR"

# 1. 检查是否有未提交的改动
if [ -n "$(git status --short)" ]; then
    MSG="${1:-auto deploy: $(date '+%Y-%m-%d %H:%M:%S')}"
    git add -A
    git commit -m "$MSG"
    echo "✅ 已提交: $MSG"
else
    echo "ℹ️  无改动需要提交"
fi

# 2. 推送到服务器
echo "📦 推送代码到服务器..."
git push "$REMOTE" master

# 3. 服务器拉取代码
echo "📥 服务器拉取代码..."
ssh "$SERVER" "cd $SERVER_DIR && git fetch origin && git reset --hard origin/master"

# 4. 重启服务
echo "🔄 重启服务..."
ssh "$SERVER" "sudo systemctl restart $SERVICE"
sleep 3

# 5. 验证
STATUS=$(ssh "$SERVER" "sudo systemctl is-active $SERVICE")
if [ "$STATUS" = "active" ]; then
    HEALTH=$(ssh "$SERVER" "curl -s -m 10 http://localhost:7860/health")
    echo "✅ 部署成功！服务状态: $STATUS"
    echo "   健康检查: $HEALTH"
else
    echo "❌ 部署失败！服务状态: $STATUS"
    echo "   查看日志: ssh $SERVER sudo journalctl -u $SERVICE -n 50"
    exit 1
fi
