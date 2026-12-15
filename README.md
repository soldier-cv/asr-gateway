# asr-gateway

调用方对接见 [docs/INTEGRATION.md](docs/INTEGRATION.md)。

独立的多厂商 ASR 网关。调用方只认一个地址、一个 `X-API-Key`。用哪家厂商、哪个账号，由管理控制台「提供商账号」页配置并落库，保存即热生效；全新安装的账号池为空，需要用户自己添加账号并填写密钥。

默认监听 `0.0.0.0:8720`。账号池支持腾讯云、百度智能云和本地自建 ASR（`127.0.0.1:8710`，SenseVoice）兜底；同一类型可配多个账号。百度目前提供 `short` / `stream` 两个能力（长音频 `file` 暂不声明，见「已知限制」）。

## 设计说明

网关要存在，是因为调用方不该绑在某一家的 SDK、签名和计费口径上。它只做三件事：

1. **厂商无关契约**：对外只有 `short` / `file` / `stream` 三种能力。厂商差异留在适配器里。
2. **额度护栏**：免费额度用尽就拒绝或切换池内下一家，绝不静默变成付费调用。
3. **协议转换**：把腾讯的一句话识别、录音文件任务轮询、实时 WebSocket，以及本地 8710 的 HTTP/WS，收成上面这一套契约。

### 为什么额度护栏默认拒绝

免费额度是硬上限，不是建议值。判断必须发生在请求发出去之前：请求一旦到达厂商，费用和额度都已经发生，网关再报错也追不回来。

所以默认策略是 **先预占、再调用、失败释放**。没有配额度的能力直接视为不可用（配置阶段就拒绝「隐式无限量」）。账号池全部用尽时返回 `QUOTA_EXCEEDED`，正文写明已用、总额度、重置日期和建议。只有配置里把某个业务改成 `strict` 时，才是「首选账号用尽即报错、不自动切换」。默认是 `failover`（用户定案的方案 A）。

本地自建 ASR 是唯一的无限量成员，而且必须在配置里写 `unlimited: true`，priority 放在最后。它不是「云额度用尽后偷偷打开的付费通道」。

### 为什么本地计量为主、远端对账为辅

厂商的用量接口有分钟到小时级延迟。拿它做实时准入，额度一定会超。网关自己把每次调用记进 sqlite（账号 × 业务 × 自然月），调用前用这笔账做准入。

每天最多一次 `GetUsageByDate`（`BizNameList = [asr_rt, asr_rec]`）只用来校准（目前仅腾讯云账号支持；百度与本地自建以本地流水为准）。校准取 `max(本地, 远端)`：远端更大就补上漏记（进程崩溃、有人绕过网关直连），远端更小也不把已经记上的用量减回去。一句话识别没有对应的腾讯统计项，只走本地计量。

### 为什么按能力抽象，不按厂商抽象

调用方要的是「60 秒内的同步识别」或「一条实时流」，不是「腾讯的某个 Action」。厂商缺哪种能力，路由就跳过它，不拿另一种能力硬凑。因此新增一家厂商只是新增一个适配器，不用改调用方，也不用改路由器。

`TTSProvider` 本期只定义接口，`synthesize` / `synthesize_stream` / `list_voices` 都是 `NotImplementedError`。TTS 和 ASR 是同一套「契约 + 额度」模式，接口先钉住，避免以后为了接 TTS 去改 ASR 的调用方。

## 架构

```
调用方 (HTTP / WS / MCP)
        │  X-API-Key（库内只存 sha256，比对用 hmac.compare_digest）
        ▼
   ASRService          时长护栏、WS 会话、统一错误体
        │
   Router              能力过滤 → 额度过滤 → priority / weight → failover
        │
   QuotaManager        预占 / 提交 / 释放，sqlite 流水，自然月
        │
   Provider            tencent（官方 SDK + 文档中的 WS 签名）
                       baidu（REST access_token + WS）
                        local（8710 的 HTTP 与 WS）
```

**多实例支持**：令牌点数预占、厂商额度预占、实时并发计数与登录失败锁定都落在数据库的 `reservations` 表，以事务化原子写入共享护栏。只要副本连接同一个 `DATABASE_URL`，多 worker / 多实例的额度与并发约束都成立，不需要额外的 Redis。

对外网络客户端只从 `asr_gateway/net.py` 创建。本机有全局 `HTTP(S)_PROXY`，腾讯请求走代理会被错误码 6001 拒绝，音频和密钥也会经过第三方出口。所以 httpx 使用 `trust_env=False`，websockets 显式 `proxy=None`，腾讯 SDK 在一处打补丁：`_get_proxy_from_env` 恒为 `None`，`requests` session `trust_env=False`。连 `127.0.0.1` 也走这套直连，避免回环被代理拐走。

## 快速开始

```bash
cd /opt/code/asr-gateway
python -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
chmod 600 .env
# 编辑 .env，填入网关 API Key；腾讯云密钥在启动后到控制台「提供商」页填

.venv/bin/uvicorn asr_gateway.app:app --host 0.0.0.0 --port 8720
```

已启用的账号缺密钥、或配置不合法时，进程在启动阶段失败，不会带着半截配置对外服务。全新安装账号池为空，无需在 env 里填任何云厂商密钥即可启动。

```bash
curl -s http://127.0.0.1:8720/health
curl -s -H "X-API-Key: $ASR_GATEWAY_API_KEY" http://127.0.0.1:8720/usage
```

## 环境变量

配置真相源是**控制台页面**：云厂商密钥、供应商账号、额度与超时等都在页面设置并落库。env 只保留少数无法在页面配置的值，不进 git。`.env.example` 列出必填项，其余按需变量见下表（env 中不放任何云厂商密钥）。

| 变量 | 作用 | 必要性 |
| --- | --- | --- |
| `ASR_GATEWAY_API_KEY` | 首启引导一枚全能力令牌（库内只存 sha256）。之后更推荐在控制台发放 | 必填 |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | 设了则启动即建管理员、跳过 `/setup` 向导；不设则由向导创建 | 按需 |
| `ASR_SETUP_TOKEN` | 首启向导的一次性设置令牌；不设则自动生成 `secrets/setup_token`（权限 600），需从该文件读取后填入向导 | 按需 |
| `ASR_GATEWAY_MCP_API_KEY` | MCP 工具的数据面令牌；不设则回退 `ASR_GATEWAY_API_KEY`。MCP 调用与 HTTP 一样校验 scope 并计入点数 | 按使用 MCP |
| `DATABASE_URL` | 默认 sqlite；切 PostgreSQL/MySQL 才需要（需装对应驱动） | 按需 |
| `ASR_GATEWAY_TOKEN_ENV` | 新发令牌的环境段，live 或 test，默认 live | 按需 |
| `ASR_GATEWAY_CONFIG` | providers.yaml 种子路径，镜像已内置 `/app/providers.yaml`，通常不用设 | 按需 |
| `ASR_TRUSTED_PROXY_COUNT` | 部署在 N 层可信反向代理后时设为 N，登录锁定/审计才按 `X-Forwarded-For` 取真实客户端 IP；默认 0（直连） | 按需 |
| `ASR_COOKIE_SECURE` | 设为 1/true 时给会话 Cookie 加 `Secure`（仅 HTTPS 部署开启） | 按需 |

云厂商密钥在控制台「提供商账号」页新增/编辑账号时直接填写，落库到 `data/`，注意保护目录权限。腾讯账号只需 SecretId / SecretKey；AppId 仅勾选实时流（stream）时才需要（在腾讯云「账号中心 → 账号信息」查看，它是 WS 协议 URL 的一部分，不是鉴权密钥）。Region 由 SDK 使用固定默认值 `ap-guangzhou`，不需要也不允许在页面配置。

网关自己的 Key：

```bash
.venv/bin/python -m asr_gateway.apikeys create --name internal
.venv/bin/python -m asr_gateway.apikeys list
.venv/bin/python -m asr_gateway.apikeys disable --name internal
```

明文只在 `create` 时打印一次。生成用 `secrets.token_urlsafe`，存储用 `hashlib.sha256`，比对用 `hmac.compare_digest`。

## 令牌与管理面

调用方令牌是额度的记账主体，三件事分开校验：

1. `scopes` 决定能用 `short` / `file` / `stream` 里的哪些能力。不够就 `SCOPE_DENIED`。
2. `business` 是业务名称，用来归类和展示。同名业务下的两枚令牌各记各的账。
3. `monthly_limit` 是这枚令牌本月的**点数**额度，空值表示不限。每次调用按能力和真实用量换算成点数扣减（规则见下），用尽返回 `QUOTA_EXCEEDED`，正文带已用、剩余和重置日。这个拒绝发生在选厂商之前，不会触发账号池 failover。`max_concurrent_stream` 是实时并发上限，超出返回 `CONCURRENT_LIMIT`，不排队。

**令牌点数与计价规则**：调用方只认一个统一数字（点数），厂商的「次 / 小时」口径由网关换算，调用方无感。计价规则在控制台「配置面板」的「令牌计价规则」里设置，按能力全局生效：

| 能力 | 扣点口径 | 默认规则 |
| --- | --- | --- |
| `short` | 每次成功调用 | 1 点/次 |
| `stream` | 会话真实时长 | 1 点/分钟（不足一分钟按比例） |
| `file` | 音频真实时长 | 1 点/分钟（不足一分钟按比例） |

点数在调用成功后按真实用量入账（`token_usage.amount` 存点数），失败不扣。厂商额度仍按各自原生单位独立计量，两套口径互不干扰。

停用中的令牌返回 `TOKEN_DISABLED`。吊销会删掉记录，已持有的明文不能再开新连接。

格式：`asr_<live|test>_<secrets.token_urlsafe(32)>`。环境段看 `ASR_GATEWAY_TOKEN_ENV`，默认 `live`。库里只存 sha256 和明文的前 8 位。比对先做 sha256，再用 `hmac.compare_digest`。把哈希本身当作 Key 提交不会通过。

`ASR_GATEWAY_API_KEY` 仍可作为引导值。启动时把它同步成名为 `env-bootstrap` 的全能力、不限额令牌，数据面只认 `tokens` 表。

管理面只认登录会话 Cookie，不支持任何静态 Bearer 管理令牌。先登录拿 Cookie，再调用管理接口；数据面令牌出现在任何 `/admin/api/*` 请求上一律 403，未登录 401。

```bash
curl -s -c cookies.txt -X POST http://127.0.0.1:8720/admin/api/login \
  -H "Content-Type: application/json" \
  -d '{"username":"admin","password":"<你的口令>"}'

curl -s -b cookies.txt -X POST http://127.0.0.1:8720/admin/api/tokens \
  -H "Content-Type: application/json" \
  -d '{"name":"box","business":"采数盒语音","scopes":["short"],"monthly_limit":100,"max_concurrent_stream":1}'

curl -s -b cookies.txt http://127.0.0.1:8720/admin/api/tokens
```

发放响应里的 `token` 字段只出现这一次。列表只回 `key_prefix`。

`PATCH /admin/api/tokens/<id>` 改 `scopes`、`monthly_limit`、`max_concurrent_stream`、`enabled`。`DELETE` 吊销。

控制台：浏览器打开 `http://127.0.0.1:8720/`。前端是 Vue 3 + Vite 的 SPA，构建产物由网关同进程托管，支持 history 路由：`/dashboard`、`/tokens`、`/usage-report`、`/providers`、`/config`、`/audit`、`/login`、`/setup` 都是真实 URL，可刷新、分享、前进后退。注意 `/usage` 是数据面 JSON 接口，浏览器直接打开会返回 401/JSON，控制台用量报表路径是 `/usage-report`。源码在 `web/`，`npm run build` 产出 `web/dist/`；生产镜像由多阶段 Dockerfile 注入该目录，CI 无需额外步骤。八个模块：仪表、用量、令牌、提供商、配置面板、日志审计、登录、首启向导。配置面板可改供应商与全局设置并立即生效；提供商列表提供一键测活（只校验配置与密钥，不发起计费识别）。

`last_used_at` 在鉴权成功后由后台线程批量写入，不放在音频转发循环里。

数据面 `GET /usage` 只列本令牌的 `tokens` 明细；`businesses` 保留所属业务下所有令牌的合计，不列其他令牌的名称、前缀或逐枚额度。业务汇总不是共享余额，准入仍按本令牌单独判断。厂商额度池为只读摘要，完整明细与管理操作只在管理面。

### 两套权限，完全分开

- **数据面（对外 API）**：极简模式，地址 + 一个 API Key 即可调用。Key 放 `Authorization: Bearer <key>`（推荐，兼容 OpenAI SDK 习惯）或 `X-API-Key: <key>`，服务端只查 `tokens` 表，与管理员凭证毫无关系。令牌的 scopes / business / 月度额度决定它能做什么、烧多快。
- **管理面（控制台与管理接口）**：用户名 + 口令登录，成功后服务端下发会话 Cookie（`asr_admin_session`，HttpOnly）。首次启动若库里没有管理员，且未配置 `ADMIN_USERNAME` / `ADMIN_PASSWORD`，页面会重定向到 `/setup` 向导，由用户自己填用户名与口令（≥8 字符）及一次性设置令牌，提交后直接进入仪表盘。设置令牌来自 `ASR_SETUP_TOKEN`，未配置时自动写入 `secrets/setup_token`（权限 600），需从部署目录读取；它防止内网可达者抢先注册管理员，并在成功后自动清除。脚本化部署仍可用 `ADMIN_USERNAME` / `ADMIN_PASSWORD` 让启动时创建管理员，跳过向导。`/health` 的 `needs_setup`（只回布尔）供前端判断首启状态。所有 `/admin/api/*` 走会话鉴权；把数据面令牌当管理凭证会被 403 拒绝。

静态管理令牌 `ADMIN_TOKEN` 已**彻底移除**：它不能改密、不会过期，也无法归责到人。管理面只有一种凭证，即登录会话 Cookie。CI/测试若需调用管理接口，自建测试管理员并登录（见 `tests/support.py` 的 `configure_test_admin` / `admin_cookies`）。

登录防护：同一来源与用户名连续输错 5 次口令后锁定 15 分钟；反向代理部署需设置 `ASR_TRUSTED_PROXY_COUNT`，否则所有请求会被当成同一来源，攻击者可借代理 IP 锁死任意管理员。会话 token 在库中只存 sha256 哈希。会话 Cookie 使用 HttpOnly + SameSite=Lax；因内网为 HTTP 部署，未设置 `secure`（设置后浏览器在 HTTP 下不会发送 Cookie，会导致无法登录）。

### 日志与清理

- 访问日志：每个 HTTP 请求以 `method/path/status/ms/ip` 打到 stdout。
- 审计日志：登录（含失败）、令牌增删改、配置保存、测活、改密、日志清理写入 `audit_log` 表，控制台「日志审计」页可查。
- 保留策略：`settings.audit_retention_days`（默认 30，<=0 不清理）在启动时清理过期审计日志；也可在审计页手动清理。
- 调用流水保留策略：`settings.usage_retention_days`（默认 90，<=0 不清理）在启动与配置热重载时回收过期 `token_usage`；当前计费月的流水永不删除（令牌月度额度以此为准），也可在「用量报表」页手动清理。
- 安全响应头：所有响应带 `X-Content-Type-Options`、`X-Frame-Options`、`Referrer-Policy`、`Content-Security-Policy`。

### 存储与 schema

- 调用方凭证唯一真相源是 `tokens` 表，库内只存 sha256 与明文前 8 位。
- 控制台「提供商账号」页填写的云厂商密钥存在 `provider_configs.secrets_ref`，用 `ASR_SECRETS_KEY`（必填，`v1:<base64 32 字节>`，放 env、务必备份）以 AES-256-GCM 加密入库，AAD 绑定提供商名称；没配主密钥拒绝启动并给出生成命令。页面默认掩码，点眼睛看全文、点复制一键复制（`GET /admin/api/providers/{name}/secrets`，仅登录管理员，审计 `provider.secret_reveal` 只记字段名）。只用一把主密钥：换了之后启动会指明哪个账号的密钥解不开，重新填写即可。
- `token_usage.token_id`、`admin_sessions.username` 有外键级联约束；schema 版本以 Alembic 的 `alembic_version` 为准，旧库里的 `schema_version` 表仅为兼容读取保留，不作为迁移依据。
- YAML 解析统一用 PyYAML（硬依赖），不再自带手写解析器。

#### 首次切换到按请求预占（Alembic `8ad5a9a20d45`）

预占点数、厂商额度和实时槽位改用 `reservation_leases`。正常结束即结算或释放，活跃请求每 30 秒续租，实例异常退出后未续租的占用自最后一次续租起 120 秒过期。不要通过清空整张表恢复槽位。

- 迁移只建新表和索引，不清理旧版聚合计数、登录计数或计费流水。旧进程在迁移窗口仍可使用原表，**但两版不能共享同一数据库同时接单**，彼此看不到对方的预占。
- 单副本 Compose 可沿用先迁移、再替换容器的顺序。切换前暂停新请求，等长录音和实时流结束；确认旧进程退出后再让新版接流量。
- 多副本或共库 MCP：统一排空并停止全部旧实例，迁移一次后再启动新版，不做新旧混跑的滚动升级。回退也先停新实例，核对旧版残留预占；两套计数不会自动互转。

#### 旧库升级到 Alembic 管理的正确姿势（v0.4.0 事故复盘）

v0.4.0 之前的应用用 `create_all` 建表，`alembic_version` 表可能存在但**没有版本记录**。此时直接升级到带 Alembic 的版本，启动兜底 `init_schema()` 会从 base revision 重跑 initial migration，`CREATE TABLE admin_users` 撞已存在的表，进程在打印 `Waiting for application startup.` 后**静默 exit 3**、容器无限重启且日志看不到 traceback。

- **新装库**：无需干预，`upgrade head` 正常建表。
- **存量库（有表无版本）**：`v0.4.1+` 的 `init_schema()` 会自动检测并先 `alembic stamp 06f73fe40181` 打基线，再 `upgrade head`；也可在部署前手工执行等价操作（容器镜像内带 alembic CLI）：
  ```bash
  docker run --rm --env-file /opt/deploy/asr-gateway/.env \
    -v /opt/deploy/asr-gateway/data:/app/data -v /opt/deploy/asr-gateway/secrets:/app/secrets \
    --entrypoint alembic 100.64.0.88:5000/asr-gateway:v0.4.1 stamp 06f73fe40181
  # 同上命令把 stamp 换成 upgrade head 完成余下迁移
  ```
- **禁止**用「删库重建」来绕过：`tokens` / `usage_records` 有真实数据，且清库会丢配置真相源。若确认数据可弃（全新机器），才用清 data 目录重建的方式。
- 迁移脚本必须进运行镜像（`Dockerfile` COPY `alembic.ini` + `migrations/`）；CI 测试里 `alembic upgrade head` 成功不代表生产挂载的旧库也兼容；升级前务必用旧库副本演练一次。

## 配置与存储

可变配置（供应商账号、云厂商密钥、额度、超时、额度策略、对账开关）全部在**控制台页面**管理并落库，保存后即时热生效。env 只保留无法在页面配置的值（引导 Key、DATABASE_URL、首启设置项），不放任何云厂商密钥。`providers.yaml` 退化为首次初始化的可选种子，其 `providers` 默认为空（只提供 settings 默认值；也可完全不提供，用内置默认）。页面保存过配置后，数据库是唯一真相源，该文件即使变化也不会覆盖页面配置。

存储层是 SQLAlchemy ORM，默认 sqlite（零运维）。设置 `DATABASE_URL` 即可切换到 PostgreSQL / MySQL（需装对应驱动，见 `requirements.txt`），业务代码不需要改动。管理接口：

- `GET/PUT /admin/api/config`：读取 / 保存配置（settings + providers）。
- `POST /admin/api/providers/<name>/probe`：账号一键测活。百度会额外真实验证 access_token 能否获取（非计费）。
- `POST /admin/api/providers/<name>/recognition-test`：**用内置中文样音跑一次真实识别**，直接调用该账号的适配器，不经过路由（避免 failover 掩盖故障）、不消耗调用方令牌点数。失败时返回厂商原始错误码和描述，便于定位「密钥填错 / 能力没开 / 采样率不对」这类配置问题。这是**真实计费调用**，会计入该账号的 short 额度账；额度用尽时拒绝执行。返回体含 `ok`、`text`（识别结果）、`expected_text`（样音原文，仅供对照）、`error`。
- `GET /admin/api/usage/calls?days=30&dimension=token|business&token_id=`：按时间区间与维度统计调用次数，返回逐日 `series`、按维度聚合的 `breakdown` 与按能力聚合的 `by_capability`。口径是 `token_usage` 成功调用流水，与 `GET /usage`（厂商额度快照）分开。
- `GET /admin/api/audit?since=<unix秒>&actor=&action=&limit=`：按时间/操作者/事件过滤审计日志。

`last_used_at` 同样入库，重启不丢。

## 账号池、路由、额度

一个账号实例就是一条配置，不是一种厂商；同一个 `type` 可以出现多次。字段：`name` / `type` / `enabled` / `priority`（小的优先）/ `weight`（同优先级加权随机）/ `capabilities` / `quota` / `secrets` / `options`。密钥只接受页面直填的密钥对象，`secrets: env` / `env:前缀` / 文件路径引用一律在配置阶段报错，不存在兼容模式。镜像自带的 `providers.yaml` 里 `providers: []`，只在首次初始化提供 settings 默认值，不预置账号。

百度账号（`type: baidu`）的 `secrets` 需要 `APP_ID` / `API_KEY` / `SECRET_KEY` 三项（页面「提供商」新增账号时直接填，落库）；`options` 可选 `dev_pid_short`（默认 1537）、`dev_pid_stream`（默认 15372）、`cuid`（默认 `asr-gateway`）。短识别走 REST + access_token（适配器内缓存并在过期前自动刷新，Secret Key 变更会触发换新）；实时识别走 `wss://vop.baidu.com/realtime_asr`，固定 16kHz/16bit 单声道，采样率不符会在建连阶段直接报错而不静默降级。百度的实测错误码（如 3302 鉴权失败、3305 日量超限、3301 音频质量差）会映射成网关统一错误码并带入原始 `err_no`。

注意百度的计价语义：短识别/文件转写是后付费按量阶梯计价 + 次数包/时长包，网关里该账号的 `monthly` 是**自设预算闸门**（到顶后网关不再转发），并不能阻止厂商侧已发生的费用。这与腾讯的「免费额度硬上限」不同，配置时请知悉。遥测对账目前仍只支持腾讯 `GetUsageByDate`（`settings.reconcile.biz_map` 是全局一份），百度账号的对账会返回 skipped，本地计量以其自身流水为准。

路由顺序：

1. 能力过滤。没有 `stream` 的账号不会被拿去接实时流。
2. 额度过滤。该账号该业务当月剩余必须大于 0。
3. `priority` 升序。相同优先级按 `weight` 加权随机。
4. 超时、5xx、429、厂商明确的额度用尽：记下原因，换下一家。
5. 有额度但全部失败 → `PROVIDER_UNAVAILABLE`。全部没有额度 → `QUOTA_EXCEEDED`。

额度口径（数字在配置里，不写死在代码里）：

| 业务 | 腾讯产品 | 单位 | 重置 |
| --- | --- | --- | --- |
| `short` | 一句话识别 | 次/月 | 每月 1 日 |
| `stream` | 实时语音识别 | 小时/月 | 每月 1 日 |
| `file` | 录音文件识别 | 小时/月 | 每月 1 日 |

`local` 不支持 `file`。`enabled: false` 可以把某个账号临时移出池子，不必删配置。

热重载：每个请求入口 `stat` 一次配置文件，`(mtime, size)` 变了就重载。`SIGHUP`（`kill -HUP <pid>`）强制重读，即使 mtime 没变。坏配置不会打挂进程：保留上一份可用配置，并把错误记到 `/health` 的 `config.last_error`。

## HTTP API

除 `/health` 外都要 `X-API-Key`。错误体统一为：

```json
{"error": {"code": "QUOTA_EXCEEDED", "message": "……", "details": {}}}
```

`code` 至少包括 `QUOTA_EXCEEDED`、`PROVIDER_UNAVAILABLE`、`PROVIDER_TIMEOUT`、`AUDIO_TOO_LONG`、`UNAUTHORIZED`、`SCOPE_DENIED`、`TOKEN_DISABLED`、`CONCURRENT_LIMIT`。

短音频（超过 60 秒直接 `AUDIO_TOO_LONG`，不会把文件发给厂商）：

```bash
curl -s -H "X-API-Key: $ASR_GATEWAY_API_KEY" \
  -F "file=@sample.wav" \
  -F "language=zh" \
  http://127.0.0.1:8720/v1/asr/transcribe
```

HTTP 和 MCP 的文件读取上限取 `settings.max_upload_mb`（默认 100 MiB，非正数回退到该值）。同一进程的在途上传按字节共用这份预算，另留 64 KiB 表单开销；HTTP 非 multipart 请求体限 64 KiB。单次超限返回 `BAD_REQUEST`，并发预算不足返回 `CONCURRENT_LIMIT`，不要立即循环重试。同步 SDK 工作线程未退出前会继续保留占位。预算不是容器 RSS 上限，多进程各自计数；还需预留编码、运行时和临时文件空间。

长音频，multipart 或 JSON URL：

```bash
curl -s -H "X-API-Key: $ASR_GATEWAY_API_KEY" \
  -F "file=@long.wav" \
  http://127.0.0.1:8720/v1/asr/file

curl -s -H "X-API-Key: $ASR_GATEWAY_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"url":"https://example.com/a.wav","language":"zh"}' \
  http://127.0.0.1:8720/v1/asr/file
```

成功体包含 `text`、`provider`、`provider_type`、`duration_seconds`、`request_id`、`attempts`。`attempts` 里能看到被跳过的账号和原因。

### GET /usage

```bash
curl -s -H "X-API-Key: $ASR_GATEWAY_API_KEY" http://127.0.0.1:8720/usage
```

```json
{
  "billing_month": "2026-11",
  "reset_date": "2026-12-01",
  "generated_at": 0,
  "usage_policy": "failover",
  "usage_policy_by_biz": {"short": "failover"},
  "providers": [
    {
      "name": "tencent-acc1",
      "type": "tencent",
      "enabled": true,
      "priority": 10,
      "weight": 1,
      "capabilities": ["file", "short", "stream"],
      "quotas": {
        "short": {
          "unit": "count",
          "unlimited": false,
          "limit": 5000,
          "used": 0,
          "remaining": 5000,
          "inflight": 0,
          "reset_date": "2026-12-01"
        }
      }
    }
  ],
  "config": {"source": "providers.yaml", "revision": 1, "loaded_at": 0, "provider_count": 1},
  "reconciled_at": 0
}
```

`stream` / `file` 的 `unit` 是 `hour`，`limit` / `used` / `remaining` 已从内部的秒折算成小时。`unlimited: true` 时 `limit` 和 `remaining` 为 `null`。未发生过调用时各业务 `used` 为 0。

## 实时识别（WS）客户端协议

地址：`WS /v1/asr/stream`。鉴权用请求头 `X-API-Key`，或查询参数 `api_key`。协议与厂商无关，网关负责转成腾讯实时识别或本地 `/asr/stream`。

客户端 → 网关：

1. 第一帧必须是 JSON 文本：`{"type":"start","format":"pcm","sample_rate":16000,"channels":1,"bits":16,"language":"zh"}`。`format` 默认 `pcm`，`sample_rate` 默认 16000，`channels` 默认 1，`bits` 默认 16。
2. 之后是二进制帧，内容为原始 PCM（16 bit little-endian）。时长 = 字节数 / (sample_rate × channels × bits/8)。
3. 结束发 `{"type":"end"}`。`{"type":"cancel"}` 直接终止，不再给 `final`。

网关 → 客户端：

| type | 含义 |
| --- | --- |
| `ready` | 已选定账号。字段：`provider`、`provider_type` |
| `partial` | 非稳态文本。字段：`text`、`index` |
| `segment` | 稳态句子。字段：`text`、`index`，可能有 `start_ms`、`end_ms` |
| `final` | 会话结束。字段：`text`、`provider`、`duration_seconds` |
| `error` | `error.code` + `error.message`。缺 Key 是 `UNAUTHORIZED`，首帧不是 `start` 是 `BAD_REQUEST` |

没有 `stream` 能力或额度用尽时，连接会被 accept（否则客户端收不到正文），然后收到 `error` 并关闭。

## MCP

stdio 入口，和 HTTP 共用同一个 `Engine`（同一份额度账、同一套路由）。工具调用和 HTTP 数据面完全同口径：校验令牌启用、scope 与点数额度，并把用量计入 `token_usage`：

```bash
export ASR_GATEWAY_MCP_API_KEY='asr_live_...'   # 或不设，回退到 ASR_GATEWAY_API_KEY
.venv/bin/python -m asr_gateway.mcp
```

工具：

- `asr_transcribe(path, language?)`：本地短音频路径，≤60 秒
- `asr_transcribe_file(path?, url?, language?)`：长音频，本地路径或 URL 二选一
- `asr_get_usage()`：与 `GET /usage` 相同的报表，外加 `"ok": true`

客户端配置示例（命令里的路径按部署位置改）：

```json
{
  "mcpServers": {
    "asr-gateway": {
      "command": "/opt/code/asr-gateway/.venv/bin/python",
      "args": ["-m", "asr_gateway.mcp"],
      "cwd": "/opt/code/asr-gateway"
    }
  }
}
```

## 依赖与 YAML

硬依赖：`fastapi`、`uvicorn`、`httpx`、`websockets`、`tencentcloud-sdk-python`、`mcp`、`pytest`。腾讯 HTTP API 只用官方 SDK，不手写 TC3-HMAC-SHA256。实时 WS 的 HMAC-SHA1 签名按腾讯文档 [1093/48982](https://cloud.tencent.com/document/api/1093/48982) 实现，SDK 不覆盖这个通道。

`providers.yaml` 使用 PyYAML 解析，它是硬依赖（手写 mini 解析器已移除）。

## 测试

```bash
.venv/bin/python -m pytest
```

测试全部使用假适配器或临时进程里的假密钥，不调用真实腾讯云，也不连接现网 `127.0.0.1:8710`。

## 已知限制

- 真实腾讯云识别、真实 `GetUsageByDate` 网络调用、与现网 8710 的联调不在自动化测试里。它们需要真实账号、会产生费用或依赖在线服务。对账「只升不降」用假的远端用量测过，没有打到腾讯。
- TTS 只有接口，没有厂商实现。
- 热重载看的是 `(mtime, size)`。只改文件内容、mtime 和大小都没变时，要等 `SIGHUP` 才会重读。
- 百度适配器暂不支持长音频 `file`：其音频文件转写一般 12 小时内返回，与网关 file 通道 300 秒同步轮询契约冲突；如需接入要先单独定义异步任务策略。百度实时识别不支持断网补发（需客户端自行按 `end_time` 续传），网关目前按普通流透传。百度账号的远端用量对账未接入（见上文「账号池、路由、额度」）。
- 自然月按网关进程的本地时区计算，没有单独的时区配置项。
