# ASR 网关运行镜像
# 依赖安装走阿里云 PyPI 镜像（本机直连 PyPI 不稳，见 CI 排障记录）
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install -i https://mirrors.aliyun.com/pypi/simple/ -r requirements.txt

# providers.yaml 是无密钥的样例配置（真实密钥全部来自 env），可安全进镜像
COPY providers.yaml ./
COPY asr_gateway ./asr_gateway

EXPOSE 8720

# 数据目录（SQLite 月度记账）由 compose 挂载持久化
CMD ["uvicorn", "asr_gateway.app:app", "--host", "0.0.0.0", "--port", "8720"]
