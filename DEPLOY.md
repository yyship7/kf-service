# 智能客服 · 部署与运维文档

> 本文档记录整套系统"部署在哪、怎么起停、怎么改配置"，供维护和交接。
> 最后更新：2026-07-12

---

## 一、系统全貌

一句话：**用户扫微信客服二维码 → Cloudflare(扛HTTPS) → 云服务器 webhook → deepseek 智能体回复+打标 → 发回用户 + 写飞书表**。

```
用户手机微信
   │  扫 kfid 二维码发消息
   ▼
微信服务器 ──POST事件──► Cloudflare(免费CDN, 扛HTTPS)
                             │ HTTP回源:80
                             ▼
                   云服务器 62.234.193.117
                   ├─ Caddy(:80, 反代)  ──► webhook(127.0.0.1:7860)
                   │                            ├─ official_kf adapter (sync_msg/send_msg)
                   │                            ├─ agent (deepseek-v4-flash, 回复+打标)
                   │                            └─ bitable_cs (写飞书表)
                   └─ Docker(:8080, 你的 Obsidian, 与本系统无关)
```

- **智能体**：完全自建，Python 直连 deepseek API，数据自己掌控。
- **微信接入**：官方微信客服(kf.weixin.qq.com)，不需要真企业认证(未认证上限100客户)。
- **HTTPS 网关**：Cloudflare 免费代理(绕开国内服务器 443 被封)。**注意合规红线**：绝不在公司办公机跑内网穿透，webhook 必须在独立云服务器。

---

## 二、服务器上的位置

| 东西 | 路径 |
|---|---|
| 项目目录 | `~/kf-service/`（服务器 ubuntu 用户下）|
| Python 环境 | `~/kf-service/.venv/` |
| webhook 服务 | systemd 单元 `kf-webhook`（托管 uvicorn，端口 7860）|
| 反代 | Caddy，配置 `/etc/caddy/Caddyfile` |
| 环境变量/凭据 | `~/kf-service/.env`（**含密钥，不进 git**）|
| **知识库文件** | `~/kf-service/knowledge/*.md`（AI 全量读取）|
| Agent/人设/人工策略配置 | `~/kf-service/admin_config.json`（管理页写）|
| 基础人设 | `~/kf-service/prompts/system.txt` |
| cursor 状态 | `~/kf-service/.kf_cursor`（消息拉取游标，勿删）|

---

## 三、服务起停（SSH 登录服务器后）

```bash
# 看状态
systemctl is-active kf-webhook          # 应 active
systemctl is-active caddy               # 应 active

# 重启 webhook（改了代码后）
sudo systemctl restart kf-webhook

# 看 webhook 日志（含每条消息处理记录）
sudo journalctl -u kf-webhook -n 50 --no-pager

# 重载 Caddy（改了 Caddyfile 后，不断连）
sudo systemctl reload caddy

# 健康检查
curl -s http://127.0.0.1:7860/health    # {"status":"ok","kfid":"..."}
```

两个服务都设了开机自启 + 崩溃自动重启，正常无需手动干预。

---

## 四、管理后台（日常运营入口）

- **地址**：`https://kf.longtouguoqi.chat/admin`
- **默认口令**：`admin123`（⚠️ 生产前务必改，见下）
- **四个板块**：
  1. **Agent 配置**：改模型、回复温度、自定义人设/prompt。保存**即时生效**，无需重启。
  2. **知识库**：上传/编辑/删除知识文件（写进服务器 `knowledge/`）。AI 下次回复自动读取，**即时生效**。
  3. **转人工策略**：填电话/微信号 + 触发关键词。命中时 AI 引导客户联系人工。
  4. **交互记录**：展示客户↔AI 对话（实时从飞书表读）。

> 改口令：管理页暂无 UI 入口，可调 API：`PUT /admin/api/password {"new_password":"新口令"}`，或直接改 `admin_config.json` 的 `admin_password` 后重启。

---

## 五、常见运维操作

### 改知识库（最常用）
管理页 → 知识库 → 上传/编辑。或直接在服务器改 `knowledge/*.md` 文件（改完即时生效，无需重启）。

### 改 AI 人设/话术
管理页 → Agent 配置 → 自定义人设。

### 换 deepseek key / 飞书凭据 / 微信 Secret
改 `~/kf-service/.env` 对应项 → `sudo systemctl restart kf-webhook`。

### 上生产要改的值（.env）
- `LLM_API_KEY` / `LLM_MODEL`：换正式的 LLM key/模型
- `FEISHU_*`：换正式飞书表
- `WEIXIN_*`：换正式微信客服账号（注意 open_kfid 用 `wkf` 开头的真实 id，不是二维码短码）

---

## 六、关键坑位（踩过的，别再踩）

1. **Cloudflare SSL 模式必须 Flexible**：默认 Full 会用 HTTPS 回源 443(被封)，导致经 CF 空返回。改 Flexible → HTTP 回源 80。
2. **Caddy 新增路径要显式 handle**：加了新路由(如 /admin)必须在 Caddyfile 里加 `handle /admin* { reverse_proxy 127.0.0.1:7860 }`，否则走兜底返回 "kf service"。
3. **kfid 两种**：二维码链接里是短码(kf...)，API 用的 open_kfid 是 `wkf...` 开头，调 `kf/account/list` 获取。
4. **Token/AESKey 改动要同步 .env 并重启**，否则微信回调验证失败。
5. **微信客服 Secret** 要先把回调配置填好保存、API 开启成功后才下发（企业微信 App"企业微信团队"消息推给管理员）。
6. **未备案域名国内服务器 443 被封**：换端口(8443)也没用，是网络层拦 TLS，只能走 CF 网关或备案。

---

## 七、排障口诀

| 现象 | 查什么 |
|---|---|
| 用户发消息没回复 | `journalctl -u kf-webhook` 看有无 `[KF]` 处理日志；无=微信没推到，查回调配置 |
| 经 CF 访问空返回 | CF SSL 模式是否 Flexible |
| 经 CF 返回 "kf service" | Caddyfile 该路径是否 handle 了 |
| CF 报 522/523 | 服务器 80 是否起(caddy active)、安全组是否放行 |
| 管理页登录失败 | 口令对不对；`/admin*` 是否在 Caddyfile |
| 飞书写入失败 | 单选字段值是否越界(已做兜底映射)；应用是否有编辑记录权限 |
| AI 答"无法提供，转人工" | 知识库太空，补 `knowledge/` 内容 |
