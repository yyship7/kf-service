# 微信智能客服

面向公众号客服、企业微信客服和微信小店客服的服务端智能客服系统。系统通过统一消息契约接入多个渠道，可靠处理顾客消息，生成首答并维护客户画像、交接工单、知识库和运营驾驶舱。

详细部署与排障说明见 `docs/版本管理与运维文档.md`。

## 核心流程

```text
渠道回调
  → 平台 Adapter 标准化消息
  → SQLite 可靠消息队列
  → Agent 生成首答与最小元数据
  → 原渠道发送顾客回复
  → 记录可信运营指标与交接工单
  → 异步生成完整画像并回写飞书
```

首答模型只返回 `reply`、`need_human`、`intent`、`emotion_risk` 和 `confidence`。会话总结与完整客户画像在回复发送成功后异步生成，画像失败不会影响已发给顾客的回复。

## 多渠道身份

系统以 `customer_key = "{adapter_name}:{user_id}"` 作为跨渠道唯一客户标识，例如 `official_kf:xxx`、`wecom_kf:xxx` 和 `wx_shop_kf:xxx`。历史裸 `user_id` 默认按 `official_kf` 兼容。

消息幂等键为 `(adapter_name, msg_id)`，相同消息 ID 在不同渠道可分别处理。会话历史、未读状态、后台回复、即时营销、定时营销和工单都按 `customer_key` 隔离并路由回原渠道。

## 知识库

管理端支持上传并检索以下格式：

- 文本：Markdown、TXT
- 文档：PDF、DOCX、HTML
- 表格与数据：CSV、JSON、XLSX

上传流程为“先解析、后保存”。只有成功抽取到文本的文件才会落盘并标记为已索引；扫描版 PDF 无文字时会提示先做 OCR。二进制源文件的派生文本索引保存在 `knowledge/.extracted/`，该目录属于可重建运行时数据，不进入 Git。历史文件首次访问时会自动补建索引。

## 运营与工单

驾驶舱指标来自本地 `service_interactions` 账本，不再把飞书“已处理”状态等同于系统解决。当前口径为：

```text
无需同事处理占比 = 今日未触发交接的顾客提问 / 今日顾客提问
```

驾驶舱会显示可信统计开始时间。历史飞书记录不会自动回填到该指标，避免混用不同口径。

交接工单状态机为：

```text
pending（待接单） → assigned（处理中） → resolved（已关闭）
```

工单记录负责人、接单时间、关闭时间、处理结果、渠道转接状态和同事通知状态。后台接单会同步飞书负责人和接单时间；回复并关闭会通过原渠道发送消息，同时关闭本地工单及飞书待处理记录。

## 目录

```text
core/                 平台无关模型、可靠消息服务、运营账本
adapters/platform/    公众号客服、企业微信客服、微信小店客服适配器
adapters/storage/     飞书多维表格存储
agent/                LLM 首答、知识检索与异步画像
admin/                管理 API、驾驶舱、知识解析和营销调度
knowledge/            知识源文件
prompts/              系统提示词
tests/                回归与产品闭环测试
webhook_kf.py         FastAPI 服务入口
```

## 本地运行

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
.venv/bin/uvicorn webhook_kf:app --host 127.0.0.1 --port 7860
```

管理页地址为 `http://127.0.0.1:7860/admin`，健康检查地址为 `http://127.0.0.1:7860/health`。

## 验证

```bash
.venv/bin/pytest -q
.venv/bin/python -m compileall -q adapters admin agent core webhook_kf.py
node -e "const fs=require('fs');const h=fs.readFileSync('admin/index.html','utf8');[...h.matchAll(/<script>([\\s\\S]*?)<\\/script>/g)].forEach(x=>new Function(x[1]));console.log('JS syntax OK')"
git diff --check
```

专项测试覆盖多格式知识抽取、解析失败不落盘、可信指标、工单生命周期、跨渠道消息幂等、异步画像失败隔离、后台回复与营销原渠道路由，以及逐渠道健康检查。

## 部署

项目使用 Git 远端部署：

```bash
./scripts/deploy.sh "feat: 描述本次变更"
```

部署脚本会提交并推送代码、在线备份生产 `.message_queue.db`、同步服务器工作树、安装 `requirements.txt`、重启服务并检查健康端点。首次发布新版前仍应确认飞书应用具备创建运营字段的权限，并逐一验证三个渠道的真实凭据与回调。
