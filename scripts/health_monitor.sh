#!/bin/bash
# kf-service 健康监控脚本
# 每分钟检查服务状态，异常时自动重启 + 微信通知
# 同时输出结构化 JSON 状态文件供驾驶舱读取

HEALTH_URL="http://localhost:7860/health"
SERVICE_NAME="kf-webhook"
LOG_FILE="/home/ubuntu/kf-service/logs/monitor.log"
STATUS_FILE="/home/ubuntu/kf-service/logs/monitor_status.json"
ALERTS_FILE="/home/ubuntu/kf-service/logs/monitor_alerts.jsonl"
# 通知webhook（如有），可通过环境变量 KF_NOTIFY_WEBHOOK 配置
NOTIFY_WEBHOOK="${KF_NOTIFY_WEBHOOK:-}"
MAX_RESTART=3  # 一小时内最多重启3次，超过则只告警不重启
RESTART_COUNTER_FILE="/tmp/kf_restart_counter"
RESTART_WINDOW=3600  # 1小时窗口
MAX_ALERTS=50  # JSONL 文件最大保留条数

mkdir -p /home/ubuntu/kf-service/logs

NOW_TS=$(date '+%Y-%m-%d %H:%M:%S')

log() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') [$1] $2" >> "$LOG_FILE"
}

# 写入结构化告警到 JSONL 文件（每行一条 JSON）
write_alert() {
    local level="$1"
    local message="$2"
    local extra="${3:-}"
    local ts=$(date '+%Y-%m-%dT%H:%M:%S')
    # 转义 message 中的双引号
    local esc_msg=$(echo "$message" | sed 's/"/\\"/g')
    if [ -n "$extra" ]; then
        local esc_extra=$(echo "$extra" | sed 's/"/\\"/g')
        echo "{\"time\":\"$ts\",\"level\":\"$level\",\"message\":\"$esc_msg\",\"detail\":\"$esc_extra\"}" >> "$ALERTS_FILE"
    else
        echo "{\"time\":\"$ts\",\"level\":\"$level\",\"message\":\"$esc_msg\"}" >> "$ALERTS_FILE"
    fi
    # 裁剪文件，保留最后 MAX_ALERTS 行
    if [ -f "$ALERTS_FILE" ]; then
        local lines=$(wc -l < "$ALERTS_FILE")
        if [ "$lines" -gt "$MAX_ALERTS" ]; then
            tail -n "$MAX_ALERTS" "$ALERTS_FILE" > "${ALERTS_FILE}.tmp" && mv "${ALERTS_FILE}.tmp" "$ALERTS_FILE"
        fi
    fi
}

send_notify() {
    local msg="$1"
    log "WARN" "$msg"
    write_alert "WARN" "$msg"
    if [ -n "$NOTIFY_WEBHOOK" ]; then
        curl -s -X POST "$NOTIFY_WEBHOOK" \
            -H 'Content-Type: application/json' \
            -d "{\"msgtype\":\"text\",\"text\":{\"content\":\"[kf-service告警] $msg\"}}" > /dev/null 2>&1
    fi
}

# 写入当前状态 JSON（每次执行都覆盖）
write_status() {
    local status="$1"
    local health_json="$2"
    local uptime="$3"
    local restarts="$4"
    local esc_health=$(echo "$health_json" | sed 's/"/\\"/g')
    cat > "$STATUS_FILE" << JSONEOF
{"last_check":"$NOW_TS","status":"$status","health":"$esc_health","uptime_since":"$uptime","restarts_today":$restarts}
JSONEOF
}

# 获取服务启动时间（用于计算 uptime）
get_uptime() {
    local start_ts=$(systemctl show "$SERVICE_NAME" --property=ActiveEnterTimestamp 2>/dev/null | cut -d= -f2)
    if [ -n "$start_ts" ]; then
        # 转换为 ISO 格式
        date -d "$start_ts" '+%Y-%m-%dT%H:%M:%S' 2>/dev/null || echo "$start_ts"
    else
        echo "unknown"
    fi
}

# 获取今日重启次数
get_restart_count() {
    local count=0
    if [ -f "$RESTART_COUNTER_FILE" ]; then
        local now=$(date +%s)
        while IFS= read -r line; do
            local ts=$(echo "$line" | cut -d'|' -f1)
            if [ $((now - ts)) -lt $RESTART_WINDOW ]; then
                count=$((count + 1))
            fi
        done < "$RESTART_COUNTER_FILE"
    fi
    echo "$count"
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

UPTIME=$(get_uptime)
RESTARTS=$(get_restart_count)

# 1. 检查 systemd 服务状态
if ! systemctl is-active --quiet "$SERVICE_NAME"; then
    send_notify "服务 $SERVICE_NAME 已停止运行！尝试重启中..."
    write_status "down" '{"status":"down","llm":"unknown","feishu":"unknown","wechat":"unknown"}' "$UPTIME" "$RESTARTS"
    systemctl restart "$SERVICE_NAME"
    sleep 3
    if systemctl is-active --quiet "$SERVICE_NAME"; then
        log "INFO" "服务已自动重启成功"
        write_alert "INFO" "服务已自动重启成功"
        UPTIME=$(get_uptime)
        RESTARTS=$(get_restart_count)
        write_status "recovered" '{"status":"ok"}' "$UPTIME" "$RESTARTS"
    else
        send_notify "服务 $SERVICE_NAME 重启失败！需要人工介入！"
        write_status "down" '{"status":"down"}' "$UPTIME" "$RESTARTS"
    fi
    exit 0
fi

# 2. 检查 HTTP 健康端点
RESP=$(curl -s -m 10 -w '\n%{http_code}' "$HEALTH_URL" 2>/dev/null)
HTTP_CODE=$(echo "$RESP" | tail -1)
BODY=$(echo "$RESP" | head -n -1)

if [ "$HTTP_CODE" != "200" ]; then
    send_notify "健康检查HTTP异常: code=$HTTP_CODE, 服务可能卡死。尝试重启中..." "HTTP响应码: $HTTP_CODE"
    if check_restart_limit; then
        systemctl restart "$SERVICE_NAME"
        record_restart
        sleep 3
        log "INFO" "因HTTP异常已重启服务"
        write_alert "INFO" "因HTTP异常已重启服务"
        UPTIME=$(get_uptime)
        RESTARTS=$(get_restart_count)
        write_status "recovered" '{"status":"ok"}' "$UPTIME" "$RESTARTS"
    else
        send_notify "服务在1小时内已重启超过${MAX_RESTART}次，停止自动重启，需要人工介入！" "重启次数: $MAX_RESTART/$MAX_RESTART"
        write_status "critical" "{\"status\":\"critical\",\"http_code\":\"$HTTP_CODE\"}" "$UPTIME" "$RESTARTS"
    fi
    exit 0
fi

# 3. 检查健康端点返回的各依赖状态
DEGRADED=0
if echo "$BODY" | grep -q '"degraded"'; then
    DEGRADED=1
    # 检查具体哪个组件挂了
    echo "$BODY" | grep -o '"[a-z_]*":"[^"]*"' | while IFS=: read -r k v; do
        val=$(echo "$v" | tr -d '" }')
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
    NOW_S=$(date +%s)
    DIFF=$((NOW_S - LAST_LOG_TIME))
    if [ $DIFF -gt 300 ]; then
        send_notify "服务可能假死: 最近日志在${DIFF}秒前，超过5分钟无活动" "日志静默: ${DIFF}秒"
    fi
fi

# 写入正常状态
if [ "$DEGRADED" -eq 1 ]; then
    write_status "degraded" "$BODY" "$UPTIME" "$RESTARTS"
else
    write_status "ok" "$BODY" "$UPTIME" "$RESTARTS"
fi

log "INFO" "健康检查通过: $BODY"
