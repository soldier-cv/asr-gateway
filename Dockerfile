# ASR 网关运行镜像
# 依赖安装走阿里云 PyPI 镜像（本机直连 PyPI 不稳，见 CI 排障记录）
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install -i https://mirrors.aliyun.com/pypi/simple/ -r requirements.txt

# providers.yaml 仅作为首次初始化的可选种子；配置入库后以数据库为准，页面可改。
COPY providers.yaml ./
COPY asr_gateway ./asr_gateway

EXPOSE 8720

# 数据目录（SQLite 记账库 + 配置 + admin_token）由 compose 挂载持久化。
# 切 PostgreSQL 时用 DATABASE_URL，无需挂载 data 目录。
CMD ["uvicorn", "asr_gateway.app:app", "--host", "0.0.0.0", "--port", "8720"]
