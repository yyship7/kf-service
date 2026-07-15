#!/bin/bash
# run_kf.sh — 一键在 Mac 本地起微信客服接入（webhook + cloudflared 隧道）
#
# ⚠️ 仅本地开发调试用！cloudflared --url 临时隧道不保证稳定性与固定域名。
#    生产环境请用固定域名 + Cloudflare CDN 或 Nginx 反代 + HTTPS 证书。
#
# 前置：
#   1) .env 填好 WEIXIN_KF_SECRET / WEIXIN_CALLBACK_TOKEN / WEIXIN_CALLBACK_AESKEY
#   2) 装 cloudflared： brew install cloudflared
#
# 用法： bash run_kf.sh
# 起来后终端会打印一个 https://xxxx.trycloudflare.com 地址，
# 把它 + /wechat-kf 填进微信客服后台「回调配置」的 URL。

set -e
cd "$(dirname "$0")"
PORT=7860

echo "=== 启动 webhook 服务 (端口 $PORT) ==="
.venv/bin/uvicorn webhook_kf:app --host 0.0.0.0 --port $PORT &
UVICORN_PID=$!
sleep 2

echo ""
echo "=== 启动 cloudflared 隧道 ==="
echo "把打印出的 https://xxxx.trycloudflare.com 加上 /wechat-kf 填进微信客服回调配置"
echo "（Ctrl+C 停止全部）"
echo ""

trap "kill $UVICORN_PID 2>/dev/null" EXIT
cloudflared tunnel --url http://localhost:$PORT
