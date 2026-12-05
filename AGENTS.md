# asr-gateway — Agent 工作规约

技能入口：先读 `skill-ops`，再读 `dev-commons`，再读 `app-backend`（技能包 github.com/soldier-cv/skills）。
提交钩子：clone 后执行 `git config core.hooksPath .githooks`（中文提交说明由 commit-msg 钩子检查）。

## 0. 项目定位
多厂商 ASR 网关：调用方只认统一 API 与一个 Key，用哪家厂商由服务端配置决定。内网服务，Woodpecker 构建镜像推内网 registry，compose 部署。分支 `main`。

## 1. 运行环境事实
- 服务端口 `8720`：`curl -s http://127.0.0.1:8720/health` 应 200。
- 配置真相源是数据库（`gateway_settings` / `providers_config` 表），`providers.yaml` 仅首次种子；页面「配置面板」改配置即时生效。
- 数据库默认 `sqlite:///data/asr_gateway.db`；`DATABASE_URL` 可切 PostgreSQL。schema 由 Alembic 管理（`alembic upgrade head`）。
- 两平面凭证：数据面 `X-API-Key` 或 `Authorization: Bearer <api-key>`（只查 tokens 表）；管理面用户名+口令登录会话 Cookie。
- 静态管理令牌 `ADMIN_TOKEN` / `secrets/admin_token` 已彻底移除；管理面唯一凭证是登录会话 Cookie。脚本化部署用 `ADMIN_USERNAME` / `ADMIN_PASSWORD` 建管理员，首次口令在 `secrets/admin_initial_password`。
- 云厂商密钥由用户在控制台「提供商账号」页直接填写并落库；env / 文件引用模式已彻底删除，配置里出现字符串引用会直接报错。腾讯 AppId 仅 stream 能力需要，Region 固定用 SDK 默认值。
- 生产入口：`docker compose -f /opt/deploy/asr-gateway/docker-compose.yml up -d`（宿主目录挂载配置与数据）。

## 2. 硬规则
- 不许修改 `tokens` 表以外的凭证真相源；旧 `api_keys` 已废弃，禁止再引入双表双写。
- 不许在页面 UI 堆需求/实现说明文字；说明写注释与 README。
- 不许手写散落 DDL 或在启动热路径自愈 schema；schema 变更走 Alembic 迁移（见 `migrations/`）。
- 任何对 `/admin/api/*` 的改动必须保持：数据面凭证 403、未认证 401。

## 3. 开发与验证流程
- 开工先 `git fetch && git pull --ff-only` 拉齐远端。
- 数据库变更后：`alembic revision --autogenerate -m "..."` 并随代码同提交。
- 改完必跑（Linux/Docker，和 CI 一致）：构建测试镜像 `docker build -f Dockerfile.test -t asr-gateway-test .` 然后 `docker run --rm asr-gateway-test`，要求全绿。
- Windows 本机直接 `pytest` 会有环境性失败（缺 mcp / grep / curl / chmod 600 / no_proxy 夹具），不是代码问题，以 Docker 结果为准。

## 4. 已知坑
- Woodpecker step 间不共享 shell，`$VAR` 要写 `$$VAR`；secret 用 `from_secret`。
- 切 PostgreSQL 需装 `psycopg[binary]`，仅改 `DATABASE_URL` 不改代码。
- `/usage` 数据面只回自己的令牌/业务明细，管理面才看全局。

## 5. 需求台账 / 决策日志
- 2026-11-16：配置从 env/providers.yaml 迁到数据库 + 页面；两平面权限拆分；全量遗留问题清理（详见 CHANGELOG Unreleased）。
