# Changelog

所有值得注意的变更都记录在此。格式遵循 Keep a Changelog，版本遵循 SemVer。

## Unreleased

### Added
- Web 控制台重写为 Vue 3 + Vite SPA（`web/`）：真实 history 路由（`/dashboard` 等）、组件化页面、统一 API 客户端拦截 401；多阶段 Dockerfile 构建产物由 FastAPI 同进程托管，CI 无需改动。
- 首启向导 `/setup`：首次安装由用户自设管理员用户名/口令，提交即登录进仪表盘；`/health.needs_setup` 提供首启判定。
- 本地开发/验收用 `docker-compose.local.yml`：从本地 Dockerfile 构建、读项目根 `.env`，与生产 compose 隔离。
- 管理面：用户名 + 口令登录，服务端会话 Cookie（`admin_users` / `admin_sessions` 表），首次初始化管理员，改密入口。
- 审计日志：访问日志（stdout）+ 安全事件落库（`audit_log` 表），控制台「日志审计」页可查与按保留天数清理。
- 控制台新增模块：仪表、配置面板、提供商管理（含一键测活）、日志审计；登录框居中。
- Alembic 版本化迁移（`migrations/`），CI 与启动均执行 `alembic upgrade head`。
- favicon，安全响应头（CSP / X-Frame-Options / X-Content-Type-Options / Referrer-Policy）。

### Changed
- **BREAKING** Web 控制台不再是单文件 HTML；旧的 localStorage 令牌机制移除，改服务端会话 Cookie。
- **BREAKING** 配置从 `providers.yaml` / env 迁到数据库 + 页面配置面板，热生效；`providers.yaml` 退化为可选首次种子。
- **BREAKING** 存储层改为 SQLAlchemy ORM，默认 sqlite，`DATABASE_URL` 可切 PostgreSQL/MySQL（需装驱动）。
- **BREAKING** 权限拆两平面：数据面 `X-API-Key` 或 `Bearer <key>`（只认 tokens 表），管理面登录会话；静态 `ADMIN_TOKEN` 降级为兼容凭证。
- 移除 `api_keys` 双表双写，凭证唯一真相源为 `tokens` 表。
- 移除手写 `yamlmini`，PyYAML 设为硬依赖。
- `token_usage` / `admin_sessions` 加外键级联；`/health` 不暴露绝对路径；令牌列表分页。

### Fixed
- 控制台 CSP 放行内联样式/脚本：此前 `default-src 'self'` 拦截单文件页面的内联 `<style>`/`style=...`/`<script>`，导致页面无样式、图标异常放大、脚本不执行。
- `/usage` 数据面 `Bearer` 调用在带会话场景外的 401 误判。
- 单测中遗留 key 与统一凭证模型的语义不一致。

## v0.1.2 - 2026-11-16
- 容器化与 Woodpecker 部署流水线（compose 本机发布）。
- CI test 步补 curl 依赖。

## v0.1.1
- 多账号密钥、配置热重载、WS 协议等增强。

## v0.1.0
- 初始版本：多厂商 ASR 网关、额度护栏、协议转换。
