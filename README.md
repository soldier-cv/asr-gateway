# asr-gateway

多厂商 ASR 语音识别网关：对外统一一个地址和 `X-API-Key`，把腾讯云、百度智能云与本地自建识别服务收成同一套 HTTP / WebSocket / MCP 契约，自带免费额度护栏、点数计费与 Web 管理控制台。

![License](https://img.shields.io/github/license/soldier-cv/asr-gateway)
![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-Vue%203-009688)

![ASR 网关控制台仪表盘：运行状态、账号池本月额度健康与近 7 天点数趋势](docs/screenshots/console-dashboard.png)

<table>
  <tr>
    <td width="50%"><img src="docs/screenshots/console-providers.png" alt="提供商账号页：腾讯云、百度智能云与本地自建 ASR 账号池" /><br /><sub>提供商账号：多厂商账号池、优先级与密钥配置状态</sub></td>
    <td width="50%"><img src="docs/screenshots/console-usage.png" alt="用量报表页：近 30 天点数消耗趋势与按令牌明细" /><br /><sub>用量报表：近 30 天点数趋势与按调用令牌明细</sub></td>
  </tr>
</table>

**获取与入口**：[克隆源码](#快速开始) · [调用方对接指南](docs/INTEGRATION.md) · [架构与运维文档](docs/architecture-and-ops.md) · [更新日志](CHANGELOG.md)

---

## 核心特性

- **统一多厂商接入**：调用方只需对接一套接口（`short` 短音频 / `file` 长音频 / `stream` 实时流），后台可自由增删腾讯云、百度智能云或本地自建 ASR 账号，同一厂商支持配置多账号。
- **免费额度硬护栏**：先预占、再调用、失败释放；某账号月度免费额度用尽即自动 failover 到下一账号或明确拒绝，不会静默转为付费调用。
- **可视化管理控制台**：内置 Vue 3 管理后台，支持账号池热生效、一键测活、内置中文样音实测、调用方令牌发放、点数配额与审计日志。
- **密钥加密落库**：云厂商密钥在页面填写，使用必填主密钥 `ASR_SECRETS_KEY`（AES-256-GCM）加密存入数据库，环境变量里无需明文保存厂商密钥。
- **开箱支持 MCP**：除 HTTP 与 WebSocket 外，自带 stdio MCP 入口，AI Agent 可与业务系统共用同一套令牌、点数与路由账本。

---

## 是什么

`asr-gateway` 适合已经或准备接入多家语音识别服务（个人项目、内网工具、AI Agent、智能音箱/硬件端），但不想在每个业务里重复写各家 SDK 签名、轮询逻辑、额度监控与故障切换的团队或个人。

**明确不做什么**：

- **不内置语音合成（TTS）实现**：代码中仅预留 `TTSProvider` 接口定义，当前版本未接入任何 TTS 厂商。
- **不做云账号代购或绕过计费**：额度护栏依赖网关本地记账（腾讯云辅以每日一次远端用量对账），请勿绕过网关直连同一密钥。
- **不预置任何厂商账号**：全新安装的账号池为空，需在启动后于控制台自行添加账号。

---

## 快速开始

### 前置条件

- Docker + Docker Compose（推荐），或 Python 3.12+（本地源码运行）
- 至少一个可用的识别后端（腾讯云 ASR、百度智能云 ASR 或本地自建 ASR 服务）

### 1. 克隆并准备环境变量

```bash
git clone https://github.com/soldier-cv/asr-gateway.git
cd asr-gateway
cp .env.example .env
```

生成必填的数据库加密主密钥 `ASR_SECRETS_KEY`（请妥善备份，丢失后已保存的云厂商密钥需重新填写）：

```bash
python3 -c "import os,base64;print('v1:'+base64.b64encode(os.urandom(32)).decode())"
```

编辑 `.env`，至少填入以下两项：

```dotenv
ASR_SECRETS_KEY=v1:<粘贴上面生成的 32 字节 Base64 密钥>
ASR_GATEWAY_API_KEY=<自定义引导令牌，例如 asr_live_change_me>
```

### 2. 启动服务

**方式 A：Docker Compose 本地构建（推荐）**

```bash
docker compose -f docker-compose.local.yml up -d --build
```

**方式 B：Python 虚拟环境直接运行**

> 注意：若需访问内置 Web 控制台，需先在 `web/` 目录执行 `npm ci && npm run build` 生成前端静态资源。

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
set -a && source .env && set +a
.venv/bin/uvicorn asr_gateway.app:app --host 0.0.0.0 --port 8720
```

### 3. 完成初始化并验证

1. 打开浏览器访问 `http://localhost:8720/`，进入首次启动向导创建管理员账号。
   - 若未在 `.env` 中指定 `ASR_SETUP_TOKEN`，请先查看自动生成的 `secrets/setup_token` 文件内容并填入向导。
2. 登录后在 **「提供商账号」** 页面添加腾讯云、百度或本地 ASR 账号，点击测活 / 样音测试确认可用。
3. 在 **「调用方令牌」** 页面发放业务 Key（或直接使用 `.env` 中的引导 Key），用 `curl` 验证服务正常：

```bash
# 1. 健康检查（无需鉴权）
curl -s http://127.0.0.1:8720/health

# 2. 查询厂商额度快照
curl -s -H "X-API-Key: <你的令牌>" http://127.0.0.1:8720/usage

# 3. 提交一段 60 秒以内的短音频
curl -s -H "X-API-Key: <你的令牌>" \
  -F "file=@asr_gateway/assets/test_zh_16k.wav" \
  -F "language=zh" \
  http://127.0.0.1:8720/v1/asr/transcribe
```

看到健康检查返回 `200` 且识别接口返回 `{"text": "...", "provider": "..."}` 即表示跑通。更多 HTTP、WebSocket 与 MCP 接入示例见 [docs/INTEGRATION.md](docs/INTEGRATION.md)。

---

## 部署

推荐使用 `docker-compose.local.yml` 构建并运行单容器服务，持久化挂载如下两个目录：

- `./data:/app/data`：SQLite 数据库（账号配置、加密密钥、调用方令牌、用量流水与审计日志）。切换 PostgreSQL / MySQL 时在 `.env` 中设置 `DATABASE_URL` 即可。
- `./secrets:/app/secrets`：存放自动生成的一次性 `setup_token`。

常用维护命令：

```bash
# 查看日志
docker compose -f docker-compose.local.yml logs -f

# 停止服务
docker compose -f docker-compose.local.yml down
```

**安全与反向代理提示**：

- 生产环境通过 Nginx / Caddy / OpenResty 反代且启用 HTTPS 时，请在 `.env` 中设置 `ASR_COOKIE_SECURE=1`，并按代理层数设置 `ASR_TRUSTED_PROXY_COUNT=1`，避免登录防爆破将所有用户误判为同一来源 IP。
- 涉及存量数据库版本升级、Alembic 迁移与多副本切换注意事项，请参阅 [docs/architecture-and-ops.md](docs/architecture-and-ops.md#存储schema-与升级迁移)。

---

## 配置

云厂商账号、密钥、月度额度、点数计价规则和超时均在 **Web 控制台** 内配置并热生效。环境变量仅保留启动与安全相关项（完整模板见 [.env.example](.env.example)）：

| 变量 | 默认值 | 必要性 | 说明 |
| --- | --- | --- | --- |
| `ASR_SECRETS_KEY` | 无 | **必填** | 提供商密钥落库加密主密钥（AES-256-GCM），格式 `v1:<32字节Base64>`，缺省拒绝启动 |
| `ASR_GATEWAY_API_KEY` | 无 | 建议填写 | 首启引导全能力令牌（库内仅存 SHA-256）；运行后推荐在控制台独立发 Key |
| `ASR_SETUP_TOKEN` | 自动生成 | 按需 | 首启向导一次性令牌；留空则自动生成 `secrets/setup_token`（权限 600） |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | 无 | 按需 | 同时设置时启动即创建管理员并跳过 `/setup` 向导 |
| `ASR_GATEWAY_MCP_API_KEY` | 回退引导 Key | 按需 | MCP stdio 入口使用的调用令牌，校验 scope 与点数 |
| `DATABASE_URL` | `sqlite:///data/asr_gateway.db` | 按需 | 切换 PostgreSQL / MySQL 时配置（需安装对应驱动） |
| `ASR_TRUSTED_PROXY_COUNT` | `0` | 按需 | 可信反向代理层数，用于按 `X-Forwarded-For` 提取真实客户端 IP |
| `ASR_COOKIE_SECURE` | 未开启 | 按需 | HTTPS 部署设为 `1` 为会话 Cookie 加 `Secure`；纯 HTTP 内网请勿开启 |
| `PORT` | `8720` | 按需 | Compose 宿主机监听端口 |

---

## 已知限制

- **TTS 尚未实现**：仅定义 `TTSProvider` 接口，调用会抛出 `NotImplementedError`。
- **百度适配器能力边界**：百度暂不支持长音频 `file` 通道（其异步任务耗时与网关 300 秒同步轮询契约冲突）；实时识别不支持断网补发；且未接入百度远端用量对账，百度账号 `monthly` 仅作本地预算闸门。
- **自然月按进程本地时区计算**：当前没有独立的计费时区配置项。
- **配置文件热重载机制**：依赖 `(mtime, size)` 变化检测；若仅改内容而二者未变，需发送 `SIGHUP` 强制重读。
- **自动化测试边界**：测试套件全部基于假适配器，不触发真实腾讯云/百度计费请求，也不依赖现网本地 ASR 服务。

---

## 文档与开发

- [docs/INTEGRATION.md](docs/INTEGRATION.md)：调用方接入指南（HTTP / WebSocket / MCP）
- [docs/architecture-and-ops.md](docs/architecture-and-ops.md)：设计理念、架构说明、令牌与管理面（含令牌计价）、WS 协议、MCP 配置与 Alembic 升级运维
- [CHANGELOG.md](CHANGELOG.md)：版本变更记录
- [.env.example](.env.example)：环境变量完整模板

本地运行测试套件（不消耗任何真实厂商额度）：

```bash
.venv/bin/python -m pytest
```

---

## 许可与致谢

本项目基于 [MIT License](LICENSE) 开源。
