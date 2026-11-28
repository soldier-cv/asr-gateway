> **历史文档，已作废**：本任务书是项目初期的派发单，其中「腾讯云单厂商、密钥从 env 读、不建 docker/不部署、工作目录 /opt/code、禁止提交/子代理」等约束均已由 v0.2.0–v0.6.0 的变更取代。现状以 `README.md`、`CHANGELOG.md`、`AGENTS.md` 为准，请勿据此开发。

# ASR 网关（asr-gateway）开发任务书 · v2 定稿

## 目标模式（最高优先级执行纪律）
- 本任务是**无人值守长任务**：全程自主完成，**禁止向用户提问、禁止等待确认、禁止中断等待**；遇到不确定的决策，按任务书既有约束自行选择保守方案并在最终报告里说明。
- 所有操作本会话内同步完成，**禁止使用后台任务/异步 Task/子代理**。
- 禁止任何生产操作：不得 kubectl / ArgoCD / Woodpecker / git tag，不得部署发版，不得重启任何在线服务。验收一律用本地临时实例/测试。

## 任务背景
公司要下线自建 GPU ASR 服务（127.0.0.1:8710，SenseVoice），改用云厂商免费额度（当前=腾讯云 ASR）。要求做一个**独立多厂商 ASR 网关**，类 CPA 的「账号池/服务池」模式：调用方只认网关统一 API 和一个 key，用哪家厂商、哪个账号全由服务端配置决定，改配置热生效，调用方无感。

### 需求定案（用户已拍板，不许改）
1. **额度用尽默认行为 = A（自动 failover）**：某厂商/账号额度用尽 → 路由自动切池内下一家有额度的账号/厂商；池里全部用尽才返回 `QUOTA_EXCEEDED`（带明确中文提示：已用/总额度/重置日期/建议购买资源包）。配置可按业务覆盖为 strict（首选用尽即报错），默认 A。
2. **多账号本期就支持**：同一厂商类型可以配多个账号实例（如 tencent-acc1/tencent-acc2），额度按**账号×业务**维度计量。腾讯免费额度计量口径：一句话识别=次/月，实时语音识别、录音文件识别=小时/月，每月 1 日重置。
3. **自建 ASR 保留为池成员**：定义 `local` 适配器类型（HTTP 调 127.0.0.1:8710 的 /v1/audio/transcriptions 与 WS /asr/stream），零额度无限量，priority 放最后，配置 enabled 可随时开关。本期实现该适配器（short/stream 两个能力，file 不支持），但不依赖它做验收（8710 可能不在线，mock 测试）。

## 目标
Python 3.11+ FastAPI 项目，端口 8720，监听 0.0.0.0。

### 1. Provider 抽象（按能力，不按厂商）
统一接口能力：`short`（≤60s 同步识别）、`file`（长音频异步任务，网关内部轮询封装成同步等待带超时）、`stream`（实时 WS 转发代理）。接口按能力定义，厂商缺某能力 → 路由时跳过（能力协商），不硬凑降级实现。预留 `TTSProvider` 抽象接口（本期只定义接口 + NotImplemented stub，不实现）。

### 2. 腾讯云适配器
- 用官方 SDK `tencentcloud-sdk-python`（禁止手写 TC3-HMAC-SHA256 签名）：SentenceRecognition（一句话）、CreateRecTask/DescribeTaskStatus（录音文件，网关轮询 DescribeTaskStatus 封装同步）。
- 实时语音识别 WS：用 websockets 库按官方协议（文档 cloud.tencent.com/document/api/1093/48982）实现，代码注明文档依据。
- **腾讯请求必须国内直连，严禁走代理**：本机全局有 HTTP(S)_PROXY，所有对腾讯的 httpx/websockets/SDK 客户端必须 `trust_env=False` 或等效手段绕过代理，集中一处实现并注释原因。

### 3. 路由器（账号池核心）
- 配置 providers.yaml：每条 = name/type/secrets 文件引用/capabilities/quota(按业务 monthly 数值+unit)/priority/weight/enabled。同一 type 可多条（多账号）。
- 路由顺序：能力过滤 → 额度过滤（该账号该业务当月剩余>0）→ priority（小的优先，同级按 weight 加权随机）→ failover（超时/5xx/429 自动切下一家，记录失败原因）。
- 配置热重载：SIGHUP 或文件 mtime 检测，改配置不重启生效。

### 4. 免费额度追踪（核心）
- sqlite 存储：每次调用记录 账号/业务/用量(秒或次)/时间戳。
- 本地计量为主 + 每日一次 GetUsageByDate 对账校准（Action=GetUsageByDate, BizNameList=[asr_rt,asr_rec]，返回 Count/Duration）。
- 月度重置按自然月。`GET /usage` 返回各账号各业务 已用/额度/剩余/重置日。

### 5. 网关 API（自身鉴权 X-API-Key）
- `POST /v1/asr/transcribe`（multipart 短音频 ≤60s）
- `POST /v1/asr/file`（长音频，multipart 或 URL）
- `WS /v1/asr/stream`（实时；客户端协议为厂商无关的简单 JSON 控制帧+音频帧，格式自定义写进 README）
- `GET /usage`、`GET /health`
- 错误统一 `{"error":{"code","message"}}`；错误码至少含 QUOTA_EXCEEDED / PROVIDER_UNAVAILABLE / PROVIDER_TIMEOUT / AUDIO_TOO_LONG / UNAUTHORIZED
- MCP Server：FastMCP（官方 mcp 包），stdio，入口 `python -m asr_gateway.mcp`，工具：asr_transcribe(本地音频路径)/asr_transcribe_file/asr_get_usage

### 6. 安全纪律（强制）
- 密钥从 env 读：`TENCENT_SECRET_ID`/`TENCENT_SECRET_KEY`；多账号支持 `TENCENT_SECRET_ID_2` 等后缀或每账号独立 env 文件引用（设计进 README）。真实 .env 不进 git，提供中文注释 .env.example。
- 网关 API key：`secrets` 模块生成、落库只存 sha256 哈希、比对用 `hmac.compare_digest`；禁止手写哈希/随机数/常量时间比较。
- 依赖最少：fastapi/uvicorn/httpx/websockets/tencentcloud-sdk-python/mcp/pytest。

## 范围/约束
- 项目根 /opt/code/asr-gateway（当前空仓库，含本任务书）；不建 docker，不部署。
- 测试全用 mock，不打真实腾讯接口，不产生真实费用。
- 本地自建 8710 适配器的验收走 mock，不要求 8710 在线。
- 文档：README.md 含架构说明（第一性原理：网关的存在价值=厂商无关契约+额度护栏+协议转换；额度护栏默认拒绝而非默认放行的理由）、.env 说明、curl 示例、MCP 接入说明、账号池/路由/额度机制说明、WS 客户端协议定义。

## 第一性原理要求
先分析本质约束再设计，写进 README 设计说明节：为什么额度护栏必须默认拒绝、为什么本地计量为主远端对账为辅、为什么按能力而非按厂商抽象。

## 对抗性测试要求（pytest 实际跑通，3+ 场景）
1. 额度用尽 failover：acc1 额度耗尽 → 自动切 acc2/下一厂商；池全空 → QUOTA_EXCEEDED，绝不调用已用尽账号、绝不静默付费。
2. 代理污染：模拟 HTTP(S)_PROXY 环境变量存在，断言对腾讯请求不带代理（mock transport/事件钩子断言）。
3. 厂商超时/5xx/429 → failover 到下一家；全部失败 → PROVIDER_UNAVAILABLE。
4. 无效/缺失 API key → 401；缺密钥启动 fail-fast。
5. 短音频超 60s → AUDIO_TOO_LONG 拒绝。
6. 配置热重载：改 providers.yaml 后新路由生效。

## 验收标准
- `pytest` 全绿（输出留证）
- `uvicorn asr_gateway.app:app` 用假密钥可启动，/health 200，/usage 返回各业务 0 用量
- `python -m asr_gateway.mcp` 可启动
- README 完整；代码不含硬编码密钥；.gitignore 覆盖 .env、*.db

## 工作目录
/opt/code/asr-gateway

## 完成后报告
实现内容、pytest 全量输出证据、已知限制。不要 git commit，由派发方验收后统一提交。
