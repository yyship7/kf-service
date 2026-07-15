#!/bin/bash
# kf-service 健康监控脚本
# 每分钟检查服务状态，异常时自动重启 + 微信通知

HEALTH_URL="http://localhost:7860/health"
SERVICE_NAME="kf-webhook"
LOG_FILE="/home/ubuntu/kf-service/logs/monitor.log"
# 通知webhook（如有），可通过环境变量 KF_NOTIFY_WEBHOOK 配置
NOTIFY_WEBHOOK="${KF_NOTIFY_WEBHOOK:-}"
MAX_RESTART=3  # 一小时内最多重启3次，超过则只告警不重启
RESTART_COUNTER_FILE="/tmp/kf_restart_counter"
RESTART_WINDOW=3600  # 1小时窗口

mkdir -p /home/ubuntu/kf-service/logs

log() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') [$1] $2" >> "$LOG_FILE"
}

send_notify() {
    local msg="$1"
    log "WARN" "$msg"
    if [ -n "$NOTIFY_WEBHOOK" ]; then
        curl -s -X POST "$NOTIFY_WEBHOOK" \
            -H 'Content-Type: application/json' \
            -d "{\"msgtype\":\"text\",\"text\":{\"content\":\"[kf-service告警] $msg\"}}" > /dev/null 2>&1
    fi
}

# 检查重启频率
check_restart_limit() {
    local now=$(date +%s)
    local count=0

    if [ -f "$RESTART_COUNTER_FILE" ]; then
        # 清理过期记录（超过1小时的）
        local valid_lines=""
        while IFS= read -r line; do
            local ts=$(echo "$line" | cut -d'|' -f1)
            if [ $((now - ts)) -lt $RESTART_WINDOW ]; then
                valid_lines="$valid_lines$line\n"
                count=$((count + 1))
            fi
        done < "$RESTART_COUNTER_FILE"
        printf "%b" "$valid_lines" > "$RESTART_COUNTER_FILE"
    fi

    if [ $count -ge $MAX_RESTART ]; then
        return 1
    fi
    return 0
}

record_restart() {
    echo "$(date +%s)|restart" >> "$RESTART_COUNTER_FILE"
}

# 1. 检查 systemd 服务状态
if ! systemctl is-active --quiet "$SERVICE_NAME"; then
    send_notify "服务 $SERVICE_NAME 已停止运行！尝试重启中..."
    systemctl restart "$SERVICE_NAME"
    sleep 3
    if systemctl is-active --quiet "$SERVICE_NAME"; then
        log "INFO" "服务已自动重启成功"
    else
        send_notify "服务 $SERVICE_NAME 重启失败！需要人工介入！"
        exit 1
    fi
    exit 0
fi

# 2. 检查 HTTP 健康端点
RESP=$(curl -s -m 10 -w '\n%{http_code}' "$HEALTH_URL" 2>/dev/null)
HTTP_CODE=$(echo "$RESP" | tail -1)
BODY=$(echo "$RESP" | head -n -1)

if [ "$HTTP_CODE" != "200" ]; then
    send_notify "健康检查HTTP异常: code=$HTTP_CODE, 服务可能卡死。尝试重启中..."
    if check_restart_limit; then
        systemctl restart "$SERVICE_NAME"
        record_restart
        sleep 3
        log "INFO" "因HTTP异常已重启服务"
    else
        send_notify "服务在1小时内已重启超过${MAX_RESTART}次，停止自动重启，需要人工介入！"
    fi
    exit 0
fi

# 3. 检查健康端点返回的各依赖状态
if echo "$BODY" | grep -q '"degraded"'; then
    # 检查具体哪个组件挂了
    FAILED=""
    echo "$BODY" | grep -o '"[a-z_]*":"[^"]*"' | while IFS=: read -r k v; do
        val=$(echo "$v" | tr -d '" }\')
        if [ "$val" = "error" ] || [ "$val" = "missing_key" ]; then
            key=$(echo "$k" | tr -d '"')
            send_notify "依赖异常: $key=$val"
        fi
    done
    log "WARN" "健康检查返回degraded: $BODY"
fi

# 4. 检查最近5分钟是否有日志输出（服务是否假死）
LAST_LOG_TIME=$(sudo journalctl -u "$SERVICE_NAME" --no-pager -n 1 --output json 2>/dev/null | python3 -c "import sys,json; print(json.load(sys.stdin)['__REALTIME_TIMESTAMP'][:10])" 2>/dev/null)
if [ -n "$LAST_LOG_TIME" ]; then
    NOW=$(date +%s)
    DIFF=$((NOW - LAST_LOG_TIME))
    if [ $DIFF -gt 300 ]; then
        send_notify "服务可能假死: 最近日志在${DIFF}秒前，超过5分钟无活动"
    fi
fi

log "INFO" "健康检查通过: $BODY"
