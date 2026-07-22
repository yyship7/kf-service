# AI Agent 项目协作指南

本文件是本仓库的项目级 AI 协作说明，适用于仓库根目录及所有子目录。新电脑克隆仓库后，AI Agent 应先阅读本文件，再开始分析、修改、测试、提交或部署。

## 1. 项目目标

这是一个服务端微信智能客服系统，统一接入企业微信客服、公众号客服和微信小店客服，负责可靠收取消息、生成客服回复、回发原渠道、维护上下文、客户画像、交接工单、知识库和运营指标。

核心链路：

```text
渠道回调
  → Adapter 标准化消息
  → SQLite 可靠消息队列
  → 同会话消息收拢
  → Agent 生成首答
  → 原渠道可靠投递
  → 原子完成队列并写入上下文
  → 异步生成画像、运营记录和交接工单
```

产品首要目标是：客户感觉自己在与真人店铺客服沟通，而不是在与 AI、机器人或系统对话。

## 2. 客户话术红线

所有面向客户的回复必须遵守以下规则：

- 使用自然、简洁、可信的真人店铺客服口吻。
- 不得提及 AI、机器人、模型、系统提示词、生成、重试、模型切换、内部字段或技术异常。
- 不得把空回复、生成失败、发送重试等内部过程暴露给客户。
- 需要同事继续处理时，使用“我帮您转给售后同事/相关同事/负责人接着处理”等自然表达。
- 不使用“转人工”“升级人工”“人工客服”等会暴露当前身份的表达。
- 不使用“抱歉，刚才的回复不完整”之类机械评价上一版回复的开场，直接承接问题作答。

修改 `prompts/`、`agent/`、后台回复、营销话术或兜底回复时，必须检查这些红线。

## 3. 当前生产约定

- 实际主通道是企业微信客服 `wecom_kf`。
- 公众号客服 `official_kf` 和微信小店客服 `wx_shop_kf` 未配置时属于预期状态，不得当作故障告警。
- 逐渠道健康状态必须区分 `ok`、`unconfigured`、`degraded/error`，不能把未接入渠道伪装成事故。
- 公网健康地址是 `https://kf.longtouguoqi.chat/health`。
- 生产服务名是 `kf-webhook`，服务器工作目录是 `/home/ubuntu/kf-service`。

## 4. 关键数据约定

- 跨渠道客户标识：`customer_key = "{adapter_name}:{user_id}"`。
- 消息幂等键：`(adapter_name, msg_id)`。
- 会话隔离键：`(adapter_name, session_id)`。
- 历史裸 `user_id` 默认按 `official_kf` 兼容，不要随意移除兼容逻辑。
- 后台回复、营销、工单、未读状态和画像必须保留渠道信息，并回到原渠道。
- SQLite `.message_queue.db` 同时保存消息队列、投递进度、会话历史、可信运营指标和工单，是生产关键数据。

## 5. 消息可靠性不变量

修改 `core/message_service.py` 或相关队列、投递、历史逻辑时，必须保持以下行为：

- 同一会话串行处理，不同会话可以并发。
- 默认先等待短窗口收拢客户连续消息，再生成一次连贯回复。
- 生成期间若收到补充消息，应合并后重新生成；达到上限后，新消息留到下一轮，不得吞消息。
- 回复可以整段发送，也可以按自然段分条发送。
- 分条发送进度持久化在 `reply_deliveries`，失败或重启后从未成功的段落继续。
- 已确认发送成功的段落不得因普通重试而整段重复。
- 只有完整回复成功投递后，才完成 inbox 消息并把用户消息和完整回复写入会话历史。
- 合并批次失败时，相关消息必须统一恢复为可重试或明确失败，不能永久停在 `processing`。
- 旧回复处于退避期时，同会话新消息不能绕过旧回复触发重试风暴。
- 画像、运营指标、工单等后处理失败，不得导致已经发给客户的回复再次发送。
- 数据库结构变更必须兼容现有 SQLite 文件，并优先使用可重复执行的自动迁移。

平台发送接口没有统一幂等键。极端情况下，如果平台已发送成功但进程在本地记录进度前立即崩溃，最后一条仍可能重复。不要声称系统具备平台级 exactly-once；目标是应用层可靠、可恢复并尽量避免重复。

## 6. 代码结构

```text
core/                 平台无关模型、可靠消息服务、运营账本
adapters/platform/    企业微信、公众号、微信小店平台适配器
adapters/storage/     飞书多维表格存储
agent/                LLM 首答、知识检索、上下文与异步画像
admin/                管理 API、管理页面、配置、知识库和营销调度
knowledge/            可提交的知识源文件
prompts/              客服系统提示词
tests/                核心、可靠性、产品闭环测试
scripts/               部署、健康监控和初始化脚本
webhook_kf.py         FastAPI 服务入口
app_factory.py         应用装配
```

进一步资料：

- 项目概览：`README.md`
- 部署、回滚和排障：`docs/版本管理与运维文档.md`
- 客户画像：`docs/客户画像分析系统设计文档.md`
- 交接主动触达：`docs/转人工主动触达设计文档.md`

## 7. 新电脑初始化

需要具备服务器 SSH 权限后，执行：

```bash
git clone ssh://ubuntu@62.234.193.117/home/ubuntu/kf-service.git 智能客服
cd 智能客服
git remote rename origin deploy
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
```

随后在本机单独配置 `.env`。真实密钥、生产数据库、游标、后台令牌和运行配置不在 Git 中，克隆后缺失是正常现象。

拉取最新代码：

```bash
git fetch deploy master
git pull --ff-only deploy master
```

不要使用 `git push --force`，不要覆盖远端未知提交。

## 8. 开发流程

每次任务按以下顺序执行：

1. 阅读用户需求、本文件、相关源码和现有测试。
2. 执行 `git status --short --branch`，确认是否存在用户未提交的改动。
3. 只修改需求涉及的文件，不顺手重构无关模块。
4. 保持现有接口、配置和数据库向后兼容；确需破坏性变更时先说明影响。
5. 运行与改动范围匹配的最小充分测试。
6. 执行 `git diff --check` 并审阅最终差异，确认没有密钥、运行时文件和无关改动。
7. 用户要求提交时必须创建清晰的 Git commit；用户要求推送时再推送远端。
8. 只有用户明确要求部署时才重启生产服务。单纯推送代码不等于部署。

如果工作区已有改动，不得擅自删除、回滚、覆盖或混入本次提交。先判断来源，必要时只提交本次负责的文件。

## 9. 最小测试策略

原则是“按风险运行最小充分测试”，不要每次都机械执行全量测试。

仅修改 Markdown、注释或说明文件：

```bash
git diff --check
```

修改可靠消息队列、上下文、合并或分条投递：

```bash
.venv/bin/python -m pytest tests/test_reliability.py -q
```

修改核心模型、平台适配器或基础接口：

```bash
.venv/bin/python -m pytest tests/test_core.py -q
```

修改工单、运营指标、后台回复、营销或知识库闭环：

```bash
.venv/bin/python -m pytest tests/test_product_closure.py -q
```

修改 `admin/index.html` 时，至少检查内嵌 JavaScript 语法：

```bash
python3 -c "import pathlib,re,subprocess,sys; s=pathlib.Path('admin/index.html').read_text(); blocks=re.findall(r'<script[^>]*>(.*?)</script>',s,re.S); sys.exit(subprocess.run(['node','--check','-'],input='\n'.join(blocks),text=True).returncode)"
```

跨多个核心模块、数据库迁移、发布前高风险改动才运行全量验证：

```bash
.venv/bin/python -m pytest -q
.venv/bin/python -m compileall -q adapters admin agent core webhook_kf.py
git diff --check
```

测试文件职责：

- `tests/test_core.py`：核心模型、接口和基础业务行为。
- `tests/test_reliability.py`：幂等、重试、并发、收拢、分条投递和故障恢复。
- `tests/test_product_closure.py`：知识库、运营指标、工单、后台回复、营销和跨渠道闭环。

新增或修复可靠性行为时，应优先补故障注入测试，而不是只覆盖正常路径。

## 10. Git 提交与推送

提交类型使用 `feat`、`fix`、`ops`、`refactor` 或 `docs`：

```bash
git add <本次文件>
git commit -m "docs: add project agent guide"
git fetch deploy master
git rev-list --left-right --count HEAD...deploy/master
git push deploy master
```

推送前确认远端没有需要先整合的新提交。禁止把 `.env`、令牌、数据库、游标、日志和本地工具状态加入提交。

只需让另一台电脑下载代码时，到 `git push deploy master` 即结束，不要运行部署脚本，不要重启生产服务。

## 11. 生产部署

只有用户明确要求“部署”“上线”或“重启生产”时才执行：

```bash
./scripts/deploy.sh "feat: 描述本次变更"
```

脚本执行提交、推送、SQLite 在线备份、服务器代码同步、依赖安装、服务重启和健康检查。

重要：`scripts/deploy.sh` 当前包含原开发机绝对路径 `PROJECT_DIR=/Users/shipingyang/智能客服`。在另一台电脑首次使用前，必须先检查该变量；本地路径不同时，应先做明确的可移植性修改或改用文档中的手动部署流程，不能盲目运行。

部署后至少确认：

```bash
ssh ubuntu@62.234.193.117 "cd /home/ubuntu/kf-service && git rev-parse --short HEAD && sudo systemctl is-active kf-webhook && curl -fsS http://localhost:7860/health"
curl -fsS https://kf.longtouguoqi.chat/health
```

出现异常时先查看：

```bash
ssh ubuntu@62.234.193.117 "sudo journalctl -u kf-webhook -n 80 --no-pager"
```

禁止绕过 Git 直接使用 `scp` 或 `rsync` 覆盖生产代码。回滚和数据库恢复按 `docs/版本管理与运维文档.md` 执行。

## 12. 不得提交的内容

以下内容必须保持在 Git 之外：

```text
.env
*.key
.admin_tokens
admin_config.json
.message_queue.db*
.kf_cursor*
.wecom_kf_cursor*
.campaign_tasks*
.campaign_scheduler.lock
knowledge/.extracted/
*.log
.venv/
__pycache__/
.agent/
```

提交前若发现疑似密钥、Secret、Token、Cookie、私钥或真实用户隐私，立即停止提交并清理。

## 13. 完成标准

任务完成至少满足：需求已实现；无无关改动；最小充分测试通过；`git diff --check` 通过；未提交敏感信息；用户要求提交或推送时已完成并报告提交号；用户要求部署时已验证生产提交号、服务状态和健康端点。
