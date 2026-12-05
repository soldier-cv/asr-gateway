# Changelog

所有值得注意的变更都记录在此。格式遵循 Keep a Changelog，版本遵循 SemVer。

## Unreleased - 2026-12-05

### Security
- 提供商内联密钥落库加密：`ASR_SECRETS_KEY` 必填（AES-256-GCM，AAD 绑定提供商名称，新增依赖 `cryptography`），没配拒绝启动并给出生成命令。本地开发阶段不做兼容：不读明文行、不做启动迁移、不做双钥轮换 / 重加密命令；换主密钥后指明哪个账号需重新填写。

### Added
- 控制台「提供商账号」页密钥：默认掩码，点眼睛看全文、点复制一键复制。新增 `GET /admin/api/providers/{name}/secrets`（仅登录管理员，审计 `provider.secret_reveal` 只记字段名）。

### Fixed
- Alembic `env.py` 的 `fileConfig` 默认会停用已存在的 logger，导致启动跑完迁移后 `asr_gateway.*` 的日志全部静默；改为 `disable_existing_loggers=False`。

### Changed
- `.env.example` 补充 `ASR_SECRETS_KEY` 与 compose 用的 `PORT` / `IMAGE_TAG` 说明。

## v0.8.0 - 2026-12-01

### Added
- 调用流水（`token_usage`）保留策略：`settings.usage_retention_days`（默认 90 天，<=0 不自动清理），启动时与配置页保存后立即回收过期流水；「用量报表」页新增手动清理（两步确认）。当前计费月的流水始终保留——令牌月度额度以此为准，清理不会凭空恢复额度。
- 新增 `DELETE /admin/api/usage?retention_days=N`（仅管理员会话；数据面令牌 403、未认证 401）与审计事件 `usage.purge`。

### Fixed
- 对账高水位回归测试不再硬编码 2026-11-16：跨月后 `day` 与当前账期不一致会误报失败，改为按当前月动态取日。

## v0.7.3 - 2026-11-29

### Changed
- Woodpecker 部署在 `compose up --force-recreate` 之前，把本 tag 的 `docker-compose.yml` 同步到 `/opt/deploy/asr-gateway`（不覆盖 `.env` / data / secrets），使资源限制与日志滚动随发版自动生效。

## v0.7.2 - 2026-11-29

### Changed
- 生产与本地 Docker Compose 为 `asr-gateway` 补充 CPU / 内存限制与预留（上限 1 CPU / 768M），并启用 json-file 日志滚动（max-size=10m，max-file=3），避免容器日志无限占盘。

## v0.7.1 - 2026-11-29

### Fixed
- 腾讯云账号勾选 `stream` 但没填 AppId 时不再启动失败：降级为告警，实时流不可用但 `short` / `file` 正常服务。此前该校验会让存量配置（有 stream 能力、无 AppId）在启动阶段 fail-fast，导致生产容器反复重启、`/health` 永不就绪。
- 新增回归测试：缺 AppId 的 stream 账号须能正常完成 Engine 初始化。

## v0.7.0 - 2026-11-28

### Added
- 预占计数从进程内存迁到数据库 `reservations` 表（事务化原子写入）：令牌点数、厂商额度、实时并发与登录失败锁定在多 worker / 多实例间共享，护栏不再被副本数放大。新增 Alembic 迁移 `b8c4e1f3a2d7`。
- Provider CRUD（新增/编辑/启停/删除）全部支持 `expected_version` 乐观锁；版本校验与写入在同一数据库事务完成，不再有 TOCTOU。前端同步传递并更新版本号。
- 新增迁移 `c1d2e3f4a5b6` 删除 `audit_log.created_at` 的重复索引。

### Fixed
- httpx 客户端生命周期改为带引用计数的 `AsyncClientHolder`：热重载只在在途请求结束后关闭旧客户端，无运行循环时也能同步关闭，关闭任务统一等待，杜绝泄漏与误掐在途连接。腾讯 SDK 底层 `requests.Session` 在适配器退役时显式关闭。
- 配置读取与版本号在同一会话快照中读取，避免读到旧配置却记下新版本号。
- 腾讯实时识别最终帧用已收到的稳态文本回填 `FINAL.text`；MP3 探测补齐 MPEG2 Layer I 码率表并修正 MPEG2.5 采样率映射；对账间隔下限收紧到 24 小时，与文档一致。

- 全新安装的账号池不再预置 `tencent-acc1` / `tencent-acc2` / `local-sensevoice` 三个样例账号：仓库内置的 `providers.yaml` 与 `asr_gateway/defaults.py` 默认种子均改为空账号池，云厂商密钥不再要求从 env 读取。账号与密钥一律由用户在控制台「提供商账号」页填写并落库；env / 文件引用模式在本版本已彻底删除（见下方 Removed）。
- 双平面隔离补齐最后一个缺口：`/admin/api/login` 与 `/admin/api/logout` 也会拒绝携带数据面令牌的请求（此前只有挂 `require_admin` 的端点拦）。新增 `ASR_TRUSTED_PROXY_COUNT`：反向代理部署按 `X-Forwarded-For` 取真实客户端 IP 做登录锁定与审计，避免任一攻击者借共享代理 IP 锁死全部管理员。
- 密钥回显脱敏覆盖全部调用凭证：除 `SECRET_KEY` 外，腾讯 `SECRET_ID` 与百度 `API_KEY` 也不再明文回显；页面相应输入框改为密码框并支持「留空保留原值」。云厂商账号不再允许 `unlimited: true`，本地自建切换回云厂商时会复位额度。
- 额度记账：提交用量改为「先落库再清预占」，DB 写失败时归还预占而不是永久漏记；预占低于最小计量单位（1 次/1 秒）直接拒绝；对账高水位改为存储层原子抬高（`UPDATE ... WHERE amount < new`），跨月对账写入对应账期。
- 引导令牌轮换不再按名字删除/覆写用户创建的同名令牌；删除 `legacy_key_matches` / `all_key_hashes` 等旧 `api_keys` 双表死代码。
- 配置保存把「配置内容 + 版本号 + 来源标记」放进同一事务，避免两步之间进程退出导致页面配置被 yaml 重新覆盖；`mark_dirty()` 对 page 来源配置也能强制重载。审计日志保留天数改为页面保存后立即生效。
- 厂商适配：腾讯 WS 4003 不再误判为额度耗尽（实为服务未开通），`input_sample_rate` 仅对 PCM 生效；百度 WS 增加空闲超时；实时流 failover 尊重 `retryable` 并对厂商额度耗尽做本地校准；全部账号回报额度用尽时对外返回 `QUOTA_EXCEEDED` 而非 `PROVIDER_UNAVAILABLE`；短音频通道拒绝无法可靠判定长度的压缩格式（防止超长音频漏放）。
- CI：manual 指定 `sha-*` 回滚 tag 时正确检出对应提交；健康探活改为容器内 `docker compose exec`；新增独立 migrate 步骤显式执行 `alembic upgrade head`。残缺旧库 stamp 前会校验基线表完整性并给出明确报错。
- 文档与前端清理：README / INTEGRATION 中已删除的 `ADMIN_TOKEN` Bearer 示例改为登录 Cookie 流程；点数与「次数」口径统一；删除过期的 PyYAML / `/usage` 路由 / `schema_version` / 任务书描述；前端去掉重复保存入口与死代码，筛选切换加请求序号防止旧响应覆盖，精简实现说明类文案。前端包版本与后端对齐为 0.7.0。
- 修复腾讯云一句话识别 `InvalidParameter input sample rate not supported`：`InputSampleRate` 按官方文档只在 pcm 且采样率为 8000 时传，wav/其它格式不再把探测到的 16000 透传给厂商（内置样音与真实调用均已验证通过）。
- 新增回归测试：双平面隔离（login/logout）、密钥脱敏、云厂商 unlimited 拒绝、额度提交失败释放预占、腾讯短识别采样率参数，以及原有空种子回归。

### Removed（不再考虑兼容与历史包袱）
- 删除全部 env / 文件引用密钥模式：`resolve_secrets()` 只接受页面直填的密钥对象，配置中出现 `env` / `env:前缀` / 文件路径一律 `ConfigError`。前端删除「页面直填 / 环境变量文件」模式切换与引用表达式输入框。
- 腾讯配置去掉 Region 输入框（SDK 固定默认 `ap-guangzhou`）；AppId 只在勾选 stream 时显示与校验，short/file 账号不再要求。
- 删除旧 `api_keys` 时代的全部兼容代码：`add_api_key` / `list_api_keys` / `disable_api_key` / `enabled_key_hashes` / `touch_api_key` / `generate_api_key` / `verify_api_key` / `legacy_key_matches` / `all_key_hashes`，`Engine.authorize()` / `has_api_keys()`，`/health` 的 `api_keys_configured` 字段，以及对应测试。
- 删除 `admin_token_path` 兼容参数（改为明确命名的 `secrets_dir` 依赖注入）、旧库 `create_all` stamp 兼容、`schema_version` 表与 `set/get_schema_version`、若干无调用方的 Store 方法、`admin_auth` 的 `list_users` / `add_user` / `remove_user`、过期任务书 `TASK.md` 与 `secrets/*.env.example`。
- 删除死配置 `settings.database_path`（页面改了从不生效）；计量库路径由 `DATABASE_URL` 或显式 `db_path` 决定，CLI 默认固定为 `data/asr_gateway.db`。
- README / INTEGRATION 中所有关于上述兼容层的描述同步删除。

## v0.6.0 - 2026-11-27

### Changed
- **BREAKING｜数据面与管理面认证彻底不互通**：`GET /usage` 仅认数据面调用方令牌（`X-API-Key` / `Bearer`），不再接受管理员会话 Cookie；管理控制台全局用量迁至独立的 `GET /admin/api/usage`；`GET /admin/api/me` 与全部管理接口统一走 `require_admin`（数据面令牌一律 403）；MCP `asr_get_usage` 按调用令牌收敛自身明细。
- **Web 控制台按 Google Material Design 3 / Cloud Console 规范全面重构**：全宽固定顶栏 + 可折叠分组图标侧栏 + `#F8F9FA` 画布层级 + 14px 桌面控制台排版 + 统一按钮体系；重构全部 8 个页面（仪表盘、调用令牌、用量报表、提供商账号、全局配置、日志审计、登录与首启向导），引入原生 `<dialog>` 模态框/右侧抽屉、`<Teleport>` 浮层下拉、SVG 趋势图与 Snackbar 通知栈。
- **密钥回显安全加固**：`GET /admin/api/config` 对内联 `SECRET_KEY` 脱敏不再明文回传，编辑留空自动保留原密钥，并支持在页面切换「页面直填」与「环境变量/文件引用」。
- **CSP 与会话安全收紧**：收紧 `script-src 'self'`（移除 `'unsafe-inline'`）；支持 `ASR_COOKIE_SECURE` 环境变量；`/auth-status` 持久化返回 `must_change` 防止刷新绕过强制改密；修改口令时自动注销同账号其它会话。

### Added
- 管理面细粒度配置与账号接口：`PATCH /admin/api/settings`（带 `expected_version` 409 乐观锁）、`POST/PUT/PATCH/DELETE /admin/api/providers`、`POST /admin/api/config/reload`；`GET /admin/api/audit` 支持 `offset` 与 `total` 服务端分页；`GET /admin/api/usage/calls` 同时返回消耗点数与实际调用次数。

### Fixed
- 修复 `BaiduProvider` / `LocalProvider` 热重载时调用 `AsyncClient.close()` 抛出 `AttributeError` 的崩溃问题。
- 修复 `LocalProvider.probe()` 走基类校验永远返回失败的问题，升级为真实 `/health` 连通性探测；补充腾讯云实时流 `APP_ID` 自检。
- 修复配置面板修改每日远端对账开关/周期不热生效的问题（新增 `Reconciler.resync` 动态启停与周期更新）。
- 修复 `resolve_secrets("env")` 硬编码 `TENCENT` 前缀导致百度无法用 `secrets: env` 读取 `BAIDU_*` 的问题；拦截 `baidu`/`local` 误配 `file` 能力，并将百度非数字 `APP_ID` 异常包装为 `CONFIG_ERROR`。
- 修复配额 `second` 单位错显示为「小时」及业务汇总截断小数点数的问题。

## v0.5.0 - 2026-11-23

### Added
- 百度智能云 ASR 适配器（`type: baidu`）：`short`（REST + access_token 缓存自动刷新，WAV 转裸 PCM）与 `stream`（实时 WS，MID_TEXT/FIN_TEXT/HEARTBEAT 映射为统一事件）。`err_no` 全量映射到网关统一错误码并保留原始码；配置 fail-fast 校验 AppID/API Key/Secret Key。长音频 `file` 暂不声明（文件转写最长 12h 返回，与网关 300s 同步轮询契约冲突）。
- 内置中文测试样音（16kHz/16bit/单声道，约 3.3s，原文「你好，今天天气怎么样」）+ 管理面 `POST /admin/api/providers/<name>/recognition-test`：用样音对指定账号跑**真实识别**，绕过路由避免 failover 掩盖故障，失败时回传厂商原始错误码；计入该账号 short 额度，失败释放预占。仅管理员会话可调用，数据面令牌 403、未认证 401。
- 控制台「提供商」页每个账号新增「识别测试」按钮与结果面板；新增账号弹窗支持百度平台类型与对应密钥/模型字段。审计新增 `provider.recognition_test`。

### Changed
- `net.py` 抽出禁代理 HTTP/WS 公共底座，新增 `baidu_http_client` / `baidu_ws_connect`；腾讯、本地客户端行为不变。
- 百度的「测活」升级为真实鉴权探测（能否换取 access_token，非计费），其余类型仍只校验密钥与启用状态。
- README 与 `providers.yaml` 补充百度接入说明、额度语义（后付费预算闸门）与已知限制。

## v0.4.2 - 2026-11-23

### Changed
- 控制台视觉与交互优化：主按钮改用品牌蓝；「提供商」新增账号弹窗改为宽屏双栏、固定头部与底部操作栏，内容区独立滚动；平台配置字段改三列排布；能力选择改为高亮 chip；空表格补充引导；顶栏用户头像。

### Fixed
- 回归测试的 README 禁用破折号断言：把上游新增文案中的 em dash 替换为分号，恢复 CI 全绿。

## v0.4.1 - 2026-11-22

### Fixed
- 旧版 `create_all` 建库但 `alembic_version` 为空的存量库启动时，initial migration 重复建表导致容器静默 exit 3（v0.4.0 线上无法启动）：`init_schema` 检测到此情况先 stamp 到 initial 基线再升级到 head；新增回归测试（含幂等复跑）。

## v0.4.0 - 2026-11-21

### Added
- 供应商密钥改为页面内联配置：在「提供商」页直接填写 SecretId / SecretKey / AppId，作为对象存入配置库，网关直接解析；旧的 `env` / `env:TENCENT_2` / `secrets/*.env` 文件引用继续兼容。
- 新增 Alembic 迁移 `7b1e2c3d4a5f`：`providers_config.secrets_ref` 从 `String(128)` 放宽为 `Text`，以容纳内联密钥 JSON。

### Changed
- 配置真相源统一到控制台：`.env.example` 移除 `TENCENT_SECRET_ID / SECRET_KEY / APP_ID`，云厂商密钥不再需要在 env 填写；README 环境变量表同步精简。

### Fixed
- 运行镜像补 COPY `alembic.ini` 与 `migrations/`，修复容器启动时 Alembic 找不到迁移脚本而崩溃的问题。注意：明文密钥现随配置落 `data/asr_gateway.db`，须控制该目录/文件权限。

## v0.3.0 - 2026-11-20

### Changed
- **BREAKING｜静态管理令牌彻底移除**：`ADMIN_TOKEN` 环境变量与 `secrets/admin_token` 文件不再被识别；管理面唯一凭证是登录会话 Cookie。迁移：删除部署环境变量中的 `ADMIN_TOKEN`，改用控制台管理员账号；CI/测试自建管理员并登录。
- **BREAKING｜首启向导需要一次性设置令牌**：`/setup` 必须带 `ASR_SETUP_TOKEN` 或 `secrets/setup_token`（权限 600）中的令牌；该令牌在设置成功后自动清除，防止内网抢注管理员。已有管理员的部署不受影响。
- **BREAKING｜MCP 工具需要数据面令牌**：`ASR_GATEWAY_MCP_API_KEY`（回退 `ASR_GATEWAY_API_KEY`）必须配置；MCP 调用现在校验 scope/启停与点数并计入 `token_usage`，与 HTTP 数据面同口径。
- **BREAKING｜令牌点数额度成为硬约束**：预占改为按计价规则估算点数，高倍率/并发下不再超额；`stream`/`file` 的预占时长由 `settings.stream_reserve_seconds` 控制（默认 60 秒，配置面板可调）。

### Fixed
- **配置真相源**：页面保存的配置（来源标记为 `page`）不再被镜像内的 `providers.yaml` 在每次进程重启时覆盖；file 来源仍支持文件热重载。
- **WS 额度泄漏**：实时流会话的任何异常（含非 `ProviderError` 的 WS 断连）都会归还厂商额度预占，不再需要重启进程恢复。
- **审计归责**：`/admin/api/*` 操作记录真实管理员用户名，不再全部记为 `system`。
- **远端对账**：`GetUsageByDate` 查询区间从「当天」改为「本月 1 日至今日」，与写入的月度校准口径一致，能补齐前几天漏记的用量。
- **热重载资源**：配置变更时关闭被替换/移除的 provider 实例（HTTP/SDK 连接），避免反复改配置累积泄漏。
- **Schema 纪律**：Alembic 迁移失败不再被静默吞掉后退回 `create_all`；script_location 改用绝对路径，任意工作目录启动都能找到迁移。
- **控制台闭环**：会话 401 自动跳转登录；补上「修改口令」入口并接通 `must_change` 强制改密；修正窄屏溢出、二次确认状态残留与实现细节文案。
- **会话凭证加固**：`admin_sessions` 只存 token 的 sha256 哈希；登录连续失败 5 次锁定 15 分钟（按 IP + 用户名）。沿用 HttpOnly + SameSite=Lax，内网 HTTP 不设 `secure`（设置后 HTTP 下无法登录）。

### Added
- `settings.stream_reserve_seconds`（实时流额度预占估算秒数，默认 60），配置面板可调。

## v0.2.0 - 2026-11-17

### Added
- Web 控制台重写为 Vue 3 + Vite SPA（`web/`）：真实 history 路由（`/dashboard` 等）、组件化页面、统一 API 客户端拦截 401；多阶段 Dockerfile 构建产物由 FastAPI 同进程托管，CI 无需改动。
- 首启向导 `/setup`：首次安装由用户自设管理员用户名/口令，提交即登录进仪表盘；`/health.needs_setup` 提供首启判定。
- 本地开发/验收用 `docker-compose.local.yml`：从本地 Dockerfile 构建、读项目根 `.env`，与生产 compose 隔离。
- 管理面：用户名 + 口令登录，服务端会话 Cookie（`admin_users` / `admin_sessions` 表），首次初始化管理员，改密入口。
- 审计日志：访问日志（stdout）+ 安全事件落库（`audit_log` 表），控制台「日志审计」页可查与按保留天数清理。
- 控制台新增模块：仪表、配置面板、提供商管理（含一键测活）、日志审计；登录框居中。
- Alembic 版本化迁移（`migrations/`），CI 与启动均执行 `alembic upgrade head`。
- favicon，安全响应头（CSP / X-Frame-Options / X-Content-Type-Options / Referrer-Policy）。
- 管理面 `GET /admin/api/usage/calls`：按时间区间（1..365 天）、维度（令牌/业务）、可选令牌过滤聚合调用流水，返回逐日序列与占比；`GET /admin/api/audit` 支持 `since` 时间过滤。
- 控制台「用量」页重构为两个标签：「调用用量」（区间 + 维度 + 令牌过滤、趋势图、明细占比）与「厂商额度」（月度配额快照）。
- 控制台统一枚举中文展示：`web/src/labels.js` 集中维护能力（短音频/长音频/实时流）、额度策略、审计事件与结果的人话标签，以及时间格式化。
- 令牌统一点数额度：调用方只认一个数字，按能力全局计价规则（short 点/次、stream/file 点/分钟）把真实用量换算成点数扣减，厂商 count/hour 口径由网关吸收；规则在配置面板可调，默认 1 点/次、1 点/分钟。敞口在 `token_usage.amount` 存点数，无需 DB 迁移。

### Changed
- **BREAKING** 令牌 `monthly_limit` 语义从「成功次数」改为「点数」，字段名保持不变；失败调用不扣点，stream 改为会话结束后按真实时长扣点。
- **BREAKING** Web 控制台不再是单文件 HTML；旧的 localStorage 令牌机制移除，改服务端会话 Cookie。
- **BREAKING** 配置从 `providers.yaml` / env 迁到数据库 + 页面配置面板，热生效；`providers.yaml` 退化为可选首次种子。
- **BREAKING** 存储层改为 SQLAlchemy ORM，默认 sqlite，`DATABASE_URL` 可切 PostgreSQL/MySQL（需装驱动）。
- **BREAKING** 权限拆两平面：数据面 `X-API-Key` 或 `Bearer <key>`（只认 tokens 表），管理面登录会话；静态 `ADMIN_TOKEN` 降级为兼容凭证。
- 移除 `api_keys` 双表双写，凭证唯一真相源为 `tokens` 表。
- 移除手写 `yamlmini`，PyYAML 设为硬依赖。
- `token_usage` / `admin_sessions` 加外键级联；`/health` 不暴露绝对路径；令牌列表分页。
- 控制台大屏自适应：shell 上限随屏宽从 1280 提升到 1600/1880px，侧栏、内边距与字号同步放大；配置表单/供应商卡片在宽屏扩为 3~4 列。
- 令牌页从 7 列表格改为卡片列表：范围显示中文标签，密钥前缀附说明，`last_used_at` 格式化为本地时间，月度上限/并发/范围/启用收进「编辑」面板，吊销改为两步确认。
- 日志审计页补时间范围/操作者/事件过滤，事件与结果显示中文标签，清理操作改为两步确认。
- 前端「用量」路由从 `/usage` 改为 `/usage-report`，避免与数据面 `GET /usage` 冲突导致直接访问返回 JSON。

### Fixed
- `.env.example` 管理员初始化说明改为首启 `/setup` 向导，并按「必填 / 按需」重排；README 环境变量表同步对齐。
- 控制台 CSP 放行内联样式/脚本：此前 `default-src 'self'` 拦截单文件页面的内联 `<style>`/`style=...`/`<script>`，导致页面无样式、图标异常放大、脚本不执行。
- `/usage` 数据面 `Bearer` 调用在带会话场景外的 401 误判。
- 单测中遗留 key 与统一凭证模型的语义不一致。
- 日志审计页「清理过期日志」按钮此前被 `disabled` 卡住、无法进入两步确认。

## v0.1.2 - 2026-11-16
- 容器化与 Woodpecker 部署流水线（compose 本机发布）。
- CI test 步补 curl 依赖。

## v0.1.1
- 多账号密钥、配置热重载、WS 协议等增强。

## v0.1.0
- 初始版本：多厂商 ASR 网关、额度护栏、协议转换。
