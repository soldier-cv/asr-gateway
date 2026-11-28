"""对抗性场景 4：无效/缺失 API Key → 401；缺厂商密钥 → 启动 fail-fast。

两个「默认拒绝」的护栏：
* 网关自身鉴权：库里没有任何 key 时**一律 401**（不存在「没配 key 就匿名放行」）；
  key 比对走 sha256 + hmac.compare_digest，库里绝不存明文。
* 厂商密钥：providers.yaml 里启用的账号缺 SECRET_ID/SECRET_KEY 时，
  Engine 构造阶段就抛 ConfigError —— 进程起不来，绝不用空密钥对外服务。
"""

from __future__ import annotations

import hashlib

import pytest
from starlette.testclient import TestClient

from asr_gateway.apikeys import hash_api_key
from asr_gateway.config import ConfigError
from asr_gateway.engine import Engine
from asr_gateway.errors import ErrorCode, Unauthorized
from support import FAKE_ENV, TEST_API_KEY, build_engine, write_config
from support import tenant_provider

SHORT_ONLY = ("short",)
QUOTA = {"short": {"monthly": 10, "unit": "count"}}


# --------------------------------------------------------------------------- #
# 401：缺失 / 无效 key / 库里没 key
# --------------------------------------------------------------------------- #
def test_usage_requires_api_key(tmp_path):
    engine = build_engine(
        tmp_path, providers=[tenant_provider("tencent-acc1", capabilities=SHORT_ONLY, quota=QUOTA)]
    )
    engine.tokens.sync_bootstrap(TEST_API_KEY)
    assert engine.tokens.has_tokens() is True
    assert engine.tokens.match(TEST_API_KEY) is not None
    assert engine.tokens.match(None) is None
    assert engine.tokens.match("") is None
    assert engine.tokens.match("wrong_key") is None
    # 前缀相似 / 长度不同的 key 都不许通过
    assert engine.tokens.match(TEST_API_KEY[:-1]) is None
    assert engine.tokens.match(TEST_API_KEY + "x") is None


def test_no_keys_configured_denies_by_default(tmp_path, monkeypatch):
    """库里一个 key 都没有 → 默认拒绝（不是默认放行）。"""
    monkeypatch.setenv("ASR_GATEWAY_API_KEY", "")  # 置空：阻止 .env 里的引导 key 生效
    engine = build_engine(
        tmp_path, providers=[tenant_provider("tencent-acc1", capabilities=SHORT_ONLY, quota=QUOTA)]
    )
    # build_engine 传了 env=FAKE_ENV，因此没有从 os.environ 引导 key
    assert engine.tokens.has_tokens() is False
    assert engine.tokens.match(TEST_API_KEY) is None


@pytest.fixture()
def app_client(tmp_path, monkeypatch):
    """真实 FastAPI 应用（假适配器）+ 库内已有一个 API Key。"""
    from asr_gateway.app import create_app

    monkeypatch.setenv("ASR_GATEWAY_API_KEY", TEST_API_KEY)
    for key, value in FAKE_ENV.items():
        monkeypatch.setenv(key, value)
    cfg = write_config(
        tmp_path / "providers.yaml",
        providers=[tenant_provider("tencent-acc1", capabilities=SHORT_ONLY, quota=QUOTA)],
        settings={"reconcile": {"enabled": False}},
    )
    app = create_app(config_path=cfg, db_path=tmp_path / "app-usage.db", start_reconciler=False)
    with TestClient(app) as client:
        yield client


def test_http_401_shapes(app_client):
    # 1) 完全不带 X-API-Key
    resp = app_client.get("/usage")
    assert resp.status_code == 401
    body = resp.json()
    assert body["error"]["code"] == str(ErrorCode.UNAUTHORIZED)
    assert "X-API-Key" in body["error"]["message"]

    # 2) 带了但无效
    resp = app_client.get("/usage", headers={"X-API-Key": "asrk_not_a_real_key"})
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "UNAUTHORIZED"

    # 3) 业务接口同样受保护（不能靠「只保护 /usage」绕过）
    resp = app_client.post(
        "/v1/asr/transcribe",
        files={"file": ("a.wav", b"RIFF0000WAVE", "audio/wav")},
    )
    assert resp.status_code == 401

    # 4) 正确 key → 200，且各业务用量的确从 0 开始
    resp = app_client.get("/usage", headers={"X-API-Key": TEST_API_KEY})
    assert resp.status_code == 200
    report = resp.json()
    quotas = report["providers"][0]["quotas"]
    assert quotas["short"]["used"] == 0
    assert quotas["short"]["remaining"] == 10
    assert report["providers"][0]["name"] == "tencent-acc1"

    # 5) /health 不需要 key（给探活用），且不泄露密钥
    health = app_client.get("/health").json()
    assert health["status"] == "ok"
    assert health["tokens_configured"] is True
    assert "SECRET" not in str(health)


def test_http_401_when_store_has_no_key(tmp_path, monkeypatch):
    """即使调用方随便猜一个 key，库里没 key 也一律 401（默认拒绝）。"""
    from asr_gateway.app import create_app

    for key, value in FAKE_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("ASR_GATEWAY_API_KEY", "")  # 置空：阻止 .env 里的引导 key 生效
    cfg = write_config(
        tmp_path / "providers.yaml",
        providers=[tenant_provider("tencent-acc1", capabilities=SHORT_ONLY, quota=QUOTA)],
        settings={"reconcile": {"enabled": False}},
    )
    app = create_app(config_path=cfg, db_path=tmp_path / "nokey.db", start_reconciler=False)
    with TestClient(app) as client:
        resp = client.get("/usage", headers={"X-API-Key": "anything"})
        assert resp.status_code == 401
        assert "未配置任何 API Key" in resp.json()["error"]["message"]


# --------------------------------------------------------------------------- #
# fail-fast：缺厂商密钥，进程必须起不来
# --------------------------------------------------------------------------- #
def test_missing_secret_fails_fast_at_engine_build(tmp_path):
    cfg = write_config(
        tmp_path / "providers.yaml",
        providers=[
            tenant_provider(
                "tencent-acc1", capabilities=SHORT_ONLY, quota=QUOTA,
                secrets={"SECRET_ID": "AKIDonlyid"},  # 故意缺 SECRET_KEY
            )
        ],
        settings={"reconcile": {"enabled": False}},
    )
    with pytest.raises(ConfigError) as excinfo:
        Engine(config_path=cfg, db_path=tmp_path / "x.db", env={})
    message = excinfo.value.message
    assert "SECRET_KEY" in message
    assert "fail-fast" in message
    assert excinfo.value.code == ErrorCode.CONFIG_ERROR


def test_disabled_provider_may_omit_secrets(tmp_path):
    """enabled: false 的账号可以不带密钥（临时下线某个账号是允许的）。"""
    engine = build_engine(
        tmp_path,
        providers=[
            tenant_provider("tencent-acc1", capabilities=SHORT_ONLY, quota=QUOTA),
            tenant_provider("tencent-acc2", capabilities=SHORT_ONLY, quota=QUOTA, secrets="", enabled=False),
        ],
        env={"TENCENT_SECRET_ID": "AKIDx", "TENCENT_SECRET_KEY": "y"},
    )
    assert [p.name for p in engine.snapshot().enabled_providers()] == ["tencent-acc1"]


def test_app_startup_fails_without_vendor_secret(tmp_path, monkeypatch):
    """/health 都别想拿到：缺密钥时 uvicorn 启动阶段就炸（fail-fast）。"""
    from asr_gateway.app import create_app

    # 置空（而不是 delenv）：load_dotenv 默认不覆盖已存在的变量，这样仓库里那份
    # 本地 .env 就不会把假密钥补回来，才能验证「缺密钥 = 启动失败」。
    for var in ("TENCENT_SECRET_ID", "TENCENT_SECRET_KEY", "TENCENT_APP_ID"):
        monkeypatch.setenv(var, "")
    cfg = write_config(
        tmp_path / "providers.yaml",
        # 页面直填缺 SECRET_KEY：配置阶段必须 fail-fast
        providers=[tenant_provider(
            "tencent-acc1", capabilities=SHORT_ONLY, quota=QUOTA,
            secrets={"SECRET_ID": "AKIDonlyid"},
        )],
        settings={"reconcile": {"enabled": False}},
    )
    app = create_app(config_path=cfg, db_path=tmp_path / "boom.db", start_reconciler=False)
    with pytest.raises(Exception) as excinfo:
        with TestClient(app):
            pass
    assert "SECRET" in str(excinfo.value) or "fail-fast" in str(excinfo.value)


# --------------------------------------------------------------------------- #
# API Key 存储纪律
# --------------------------------------------------------------------------- #
def test_api_key_generation_and_storage_discipline(tmp_path):
    from asr_gateway.tokens import generate_token

    raw = generate_token("live")
    assert raw.startswith("asr_live_")
    assert len(raw) > 40, "token_urlsafe(32) 约 43 字符，约 256 bit 熵"

    digest = hash_api_key(raw)
    assert digest != raw, "库里绝不能存明文"
    assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
    assert digest == hashlib.sha256(raw.encode()).hexdigest()

    engine = build_engine(
        tmp_path, providers=[tenant_provider("tencent-acc1", capabilities=SHORT_ONLY, quota=QUOTA)]
    )
    engine.tokens.sync_bootstrap(raw)
    row = engine.tokens.match(raw)
    assert row is not None
    assert row["key_hash"] == digest
    assert engine.tokens.match(raw.upper()) is None
    assert engine.tokens.match(raw + "\n") is None

    # 禁用后立即失效
    engine.store.update_token(row["id"], {"enabled": 0})
    assert engine.tokens.match(raw)["enabled"] == 0


def test_unauthorized_error_shape():
    err = Unauthorized()
    assert err.status_code == 401
    body = err.to_dict()
    assert body == {"error": {"code": "UNAUTHORIZED", "message": "缺少或无效的 API Key"}}
