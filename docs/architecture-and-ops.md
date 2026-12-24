# 架构、协议与运维说明

本文档收录 `asr-gateway` 的设计取舍、内部架构、令牌计价口径、WebSocket / MCP 协议细节以及数据库迁移运维记录。调用方日常接入请优先查阅 [INTEGRATION.md](INTEGRATION.md)。

---

## 设计说明

网关要存在，是因为调用方不该绑在某一家的 SDK、签名和计费口径上。它只做三件事：

1. **厂商无关契约**：对外只有 `short` / `file` / `stream` 三种能力，厂商差异留在适配器里。
2. **额度护栏**：免费额度用尽就拒绝或切换池内下一家，绝不静默变成付费调用。
3. **协议转换**：把腾讯云的一句话识别、录音文件任务轮询、实时 WebSocket，百度 REST/WS，以及本地 ASR（默认 `127.0.0.1:8710`）的 HTTP/WS 收敛成同一套契约。

### 为什么额度护栏默认拒绝

免费额度是硬上限，不是建议值。判断必须发生在请求发出去之前：请求一旦到达厂商，费用和额度都已经发生，网关再报错也追不回来。

因此默认策略是 **先预占、再调用、失败释放**。没有配额度的能力直接视为不可用（配置阶段拒绝「隐式无限量」）。账号池全部用尽时返回 `QUOTA_EXCEEDED`，正文写明已用、总额度、重置日期和建议。仅当某业务配置为 `strict` 时才在首选账号用尽时直接报错，默认策略为 `failover`。

本地自建 ASR 是唯一的无限量成员，必须在配置里显式声明 `unlimited: true`，并将 `priority` 放在最后。

### 为什么本地计量为主、远端对账为辅

厂商用量接口存在分钟到小时级延迟，直接用于实时准入会超额。网关把每次调用记入本地数据库（账号 × 业务 × 自然月），调用前用本地账本做准入。

每日最多一次 `GetUsageByDate`（`BizNameList = [asr_rt, asr_rec]`）仅用于校准（目前仅腾讯云支持；百度与本地自建以本地流水为准）。校准取 `max(本地, 远端)`：只升不降，防止进程异常或绕过网关导致漏记。腾讯云一句话识别无对应统计项，仅走本地计量。

### 为什么按能力抽象，不按厂商抽象

调用方关心的是「60 秒内的同步识别」或「一条实时流」，而不是某厂商的具体 Action。厂商缺哪种能力，路由就跳过它，不拿另一种能力硬凑；新增厂商只需新增一个适配器。

`TTSProvider` 当前仅保留接口定义，`synthesize` / `synthesize_stream` / `list_voices` 均为 `NotImplementedError`，待后续接入 TTS 厂商时复用同一套「契约 + 额度」框架。

---

## 架构

```text
调用方 (HTTP / WS / MCP)
        │  X-API-Key（库内只存 sha256，比对用 hmac.compare_digest）
        ▼
   ASRService          时长护栏、WS 会话、统一错误体
        │
   Router              能力过滤 → 额度过滤 → priority / weight → failover
        │
   QuotaManager        预占 / 提交 / 释放，SQLAlchemy 流水，自然月
        │
   Provider            tencent（官方 SDK + WS HMAC-SHA1 签名）
                       baidu（REST access_token + WS）
                       local（本地 HTTP 与 WS）
```

---

## 令牌、点数与管理面

调用方令牌是额度的记账主体，三项能力分开校验：

1. `scopes`：决定能调用 `short` / `file` / `stream` 中哪些能力，不足返回 `SCOPE_DENIED`。
2. `business`：业务归类与报表展示维度；同名业务下多枚令牌各自独立记账。
3. `monthly_limit`：当月点数上限（空值表示不限），用尽返回 `QUOTA_EXCEEDED`（发生在选厂商之前，不触发账号池 failover）。`max_concurrent_stream` 限制实时并发数，超出返回 `CONCURRENT_LIMIT`。

### 令牌点数计价规则

调用方只需关注统一「点数」，厂商的「次 / 小时」口径由网关内部换算。可在控制台「配置面板 → 令牌计价规则」中按能力全局配置：

| 能力 | 扣点口径 | 默认规则 |
| --- | --- | --- |
| `short` | 每次成功调用 | 1 点/次 |
| `file` / `stream` | 按识别音频时长折算 | 可在控制台按分钟/小时配置 |

### CLI 管理引导 Key

```bash
.venv/bin/python -m asr_gateway.apikeys create --name internal
.venv/bin/python -m asr_gateway.apikeys list
.venv/bin/python -m asr_gateway.apikeys disable --name internal
```

明文仅在 `create` 时打印一次；生成用 `secrets.token_urlsafe`，存储用 `hashlib.sha256`，比对用 `hmac.compare_digest`。

### 登录防护与日志保留

- **登录防爆破**：同一来源 IP 与用户名连续输错 5 次口令锁定 15 分钟。反向代理后必须设置 `ASR_TRUSTED_PROXY_COUNT`。会话 Cookie 使用 `HttpOnly + SameSite=Lax`，HTTPS 环境设置 `ASR_COOKIE_SECURE=1`。
- **审计与流水保留**：`settings.audit_retention_days`（默认 30 天）控制 `audit_log` 清理；`settings.usage_retention_days`（默认 90 天）控制 `token_usage` 清理，当前计费月流水永不删除。
- **安全响应头**：自动附加 `X-Content-Type-Options`、`X-Frame-Options`、`Referrer-Policy`、`Content-Security-Policy`。

### 管理 API 摘要

- `GET/PUT /admin/api/config`：读取 / 保存配置（`settings` + `providers`）并热生效。
- `POST /admin/api/providers/<name>/probe`：账号一键测活（百度额外校验 `access_token` 获取，不计费）。
- `POST /admin/api/providers/<name>/recognition-test`：使用内置中文样音直连适配器跑真实识别（跳过路由与令牌扣点，但计入该账号 `short` 真实用量）。
- `GET /admin/api/usage/calls?days=30&dimension=token|business&token_id=`：按维度统计调用流水。
- `GET /admin/api/audit?since=<unix秒>&actor=&action=&limit=`：审计日志查询。

---

## 账号池、路由与额度口径

一个账号实例即一条配置，同一 `type` 可配置多个账号。字段包括 `name` / `type` / `enabled` / `priority`（越小越优先）/ `weight`（同优先级加权随机）/ `capabilities` / `quota` / `secrets` / `options`。

- **腾讯云**：需填 `SecretId` / `SecretKey`；仅勾选 `stream` 实时流时需要填写 `AppId`（WS URL 路径参数）。Region 使用 SDK 默认 `ap-guangzhou`。
- **百度智能云**：需填 `APP_ID` / `API_KEY` / `SECRET_KEY`；可选 `dev_pid_short`（默认 1537）、`dev_pid_stream`（默认 15372）、`cuid`（默认 `asr-gateway`）。实时流固定 16kHz / 16bit 单声道。注意百度 `monthly` 为网关自设预算闸门，无法阻断厂商侧后付费账单。
- **本地自建**：不支持 `file`，需显式设置 `unlimited: true`。

路由顺序：能力过滤 → 额度过滤 → `priority` 升序与 `weight` 加权随机 → 超时/5xx/429/额度耗尽自动切换下一账号 → 全部失败返回 `PROVIDER_UNAVAILABLE`，全部无额度返回 `QUOTA_EXCEEDED`。

| 业务 | 腾讯云对应产品 | 单位 | 重置周期 |
| --- | --- | --- | --- |
| `short` | 一句话识别 | 次/月 | 每月 1 日 |
| `stream` | 实时语音识别 | 小时/月 | 每月 1 日 |
| `file` | 录音文件识别 | 小时/月 | 每月 1 日 |

---

## HTTP、WebSocket 与 MCP 协议

### HTTP 上传预算

HTTP 和 MCP 文件读取上限取 `settings.max_upload_mb`（默认 100 MiB），同一进程在途上传按字节共享预算，单次超限返回 `BAD_REQUEST`，并发预算不足返回 `CONCURRENT_LIMIT`。

### 实时识别（WS）客户端协议

端点：`WS /v1/asr/stream`，鉴权支持请求头 `X-API-Key` 或查询参数 `api_key`。

1. 客户端首帧必须发送 JSON 文本：`{"type":"start","format":"pcm","sample_rate":16000,"channels":1,"bits":16,"language":"zh"}`。
2. 后续发送原始 PCM 二进制帧（16-bit little-endian）。
3. 结束发送 `{"type":"end"}`，中止发送 `{"type":"cancel"}`。

服务端下行帧类型：`ready`（含 `provider`、`provider_type`）、`partial`、`segment`、`final`（含 `text`、`provider`、`duration_seconds`）、`error`（含 `error.code` 与 `error.message`）。

### MCP Stdio 接入

与 HTTP 共用同一个 `Engine`、令牌校验与点数账本，暴露工具：

- `asr_transcribe_short` / `asr_transcribe_file(path?, url?, language?)`
- `asr_get_usage()`

客户端配置示例（按实际路径替换）：

```json
{
  "mcpServers": {
    "asr-gateway": {
      "command": "/path/to/asr-gateway/.venv/bin/python",
      "args": ["-m", "asr_gateway.mcp"],
      "cwd": "/path/to/asr-gateway"
    }
  }
}
```

---

## 存储、Schema 与升级迁移

- **加密存储**：`provider_configs.secrets_ref` 使用 `ASR_SECRETS_KEY`（AES-256-GCM，AAD 绑定提供商名）加密。更换主密钥后，启动日志会提示无法解密的账号名，在页面重新填写保存即可。
- **按请求预占迁移（Alembic `8ad5a9a20d45`）**：预占改用 `reservation_leases`，活跃请求每 30 秒续租，异常退出 120 秒后自动过期。迁移窗口内**禁止新旧版本共享同一数据库同时接流量**；多副本或共库 MCP 需先排空并停止全部旧实例，迁移完成后统一启动新版。

### 存量旧库升级到 Alembic 管理（v0.4.0 复盘）

v0.4.0 之前使用 `create_all` 建表，存量库的 `alembic_version` 表可能存在但无版本记录。直接执行初始迁移会因表已存在而启动失败。

- **新装库**：直接启动，`upgrade head` 自动建表。
- **存量旧库**：`v0.4.1+` 启动时的 `init_schema()` 会自动检测并先执行 `alembic stamp 06f73fe40181` 打基线再 `upgrade head`。也可在升级前手工演练执行：

```bash
docker run --rm --env-file .env \
  -v "$(pwd)/data:/app/data" -v "$(pwd)/secrets:/app/secrets" \
  --entrypoint alembic asr-gateway:local stamp 06f73fe40181

docker run --rm --env-file .env \
  -v "$(pwd)/data:/app/data" -v "$(pwd)/secrets:/app/secrets" \
  --entrypoint alembic asr-gateway:local upgrade head
```

- 请勿通过删除 `data/` 绕过迁移，否则会丢失已有 `tokens`、`usage_records` 与账号配置。升级前建议先备份数据库副本验证。

---

## 依赖与测试

- 硬依赖：`fastapi`、`uvicorn`、`httpx`、`websockets`、`tencentcloud-sdk-python`、`mcp`、`sqlalchemy`、`pyyaml`、`cryptography`、`alembic`、`pytest`。
- 腾讯云 HTTP API 统一走官方 SDK；实时 WS 的 HMAC-SHA1 签名按腾讯云官方文档 [1093/48982](https://cloud.tencent.com/document/api/1093/48982) 实现。
- 测试命令：`.venv/bin/python -m pytest`（全量 mock 适配器，不产生真实费用）。
