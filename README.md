# 智能客服 demo

自建 Python 智能客服。设计与决策文档见 Obsidian vault：`20-projects/智能客服/`
（`README.md` = 决策驾驶舱，`AGENT_SPEC.md` = 执行规格）。

## 主干（四步）

```
微信消息 → 调 LLM(prompt含知识+要求输出标签) → 拿回复和meta标签 → 写飞书多维表格
[platform adapter]      [agent/impl]                              [storage/bitable]
```

## 架构铁律（来自 AGENT_SPEC）

- `agent/` 和 `adapters/storage/` **禁止 import 任何平台 SDK**（微信相关只能在 `adapters/platform/`）。
- 三层只通过 `core/` 的接口通信；换平台 = 换 1 个 adapter 文件，上游 0 改动。

## 目录

```
core/       # 接口契约与数据模型（M0 冻结）
adapters/
  platform/ # 平台适配器：mock（本地测试）/ personal_wechat
  storage/  # 存储适配器：bitable（飞书多维表格）
agent/      # 自建智能体实现（唯一碰 LLM SDK 的地方）
admin/      # 管理系统（换模型/转人工配置，P1）
prompts/    # system prompt（本地持有）
knowledge/  # 知识库文件（demo 阶段全量塞 prompt）
tests/      # 回归测试集
main.py     # 主干装配入口
```

## 快速跑通（mock 模式，无需微信/飞书凭据）

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env         # mock 模式下无需填真实凭据
python main.py               # 用假消息端到端走通主干
```

## 里程碑

当前：**M0 地基**（接口冻结 + mock 主干跑通）。后续 M1 接真实 LLM+飞书，M2 自测达标，M3 换官方客服，M4 交付。详见 vault WBS。
