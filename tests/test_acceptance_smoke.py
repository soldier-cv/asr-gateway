"""TASK.md 里能在本机用假密钥完成的验收：/usage 形状、uvicorn 启动、MCP 进程。

约束：不连真实腾讯云，不碰 127.0.0.1:8710，不占用 8720。
子进程只用临时目录里的假 providers.yaml / 假密钥，并且关掉对账。
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from asr_gateway.quota import current_billing_month, next_reset_date
from support import FAKE_ENV, TEST_API_KEY, make_wav, tenant_provider, write_config

ROOT = Path(__file__).resolve().parents[1]
SMOKE_KEY = "asrk_smoke_only_not_a_real_key"
FAKE_SECRETS = {
    "TENCENT_SECRET_ID": "AKIDfakeSmokeOnly000000000000000",
    "TENCENT_SECRET_KEY": "fake-smoke-secret-not-real",
    "TENCENT_APP_ID": "1300000000",
}


def _app(tmp_path, monkeypatch):
    from asr_gateway.app import create_app

    monkeypatch.setattr("asr_gateway.engine.load_dotenv", lambda *args, **kwargs: {})
    monkeypatch.setenv("ASR_GATEWAY_API_KEY", TEST_API_KEY)
    for key, value in FAKE_ENV.items():
        monkeypatch.setenv(key, value)
    cfg = write_config(
        tmp_path / "providers.yaml",
        providers=[
            tenant_provider(
                "tencent-acc1",
                capabilities=("short", "stream", "file"),
                quota={
                    "short": {"monthly": 5000, "unit": "count"},
                    "stream": {"monthly": 5, "unit": "hour"},
                    "file": {"monthly": 5, "unit": "hour"},
                },
            )
        ],
        settings={"reconcile": {"enabled": False}, "on_quota_exhausted": "failover"},
    )
    return create_app(config_path=cfg, db_path=tmp_path / "usage.db", start_reconciler=False)


def test_usage_http_shape_starts_at_zero_then_counts_one_call(tmp_path, monkeypatch):
    """GET /usage 的字段契约：各账号各业务都有已用/额度/剩余/重置日，初始为 0。"""
    app = _app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        denied = client.get("/usage")
        assert denied.status_code == 401
        assert denied.json()["error"]["code"] == "UNAUTHORIZED"

        resp = client.get("/usage", headers={"X-API-Key": TEST_API_KEY})
        assert resp.status_code == 200
        body = resp.json()
        for key in (
            "billing_month",
            "reset_date",
            "generated_at",
            "usage_policy",
            "usage_policy_by_biz",
            "providers",
            "config",
            "reconciled_at",
        ):
            assert key in body, key
        assert body["billing_month"] == current_billing_month()
        assert body["reset_date"] == next_reset_date()
        assert body["reset_date"].endswith("-01")
        assert body["usage_policy"] == "failover"
        assert body["config"]["provider_count"] == 1
        assert set(body["config"]) >= {"source", "revision", "loaded_at", "provider_count"}

        assert len(body["providers"]) == 1
        provider = body["providers"][0]
        for key in ("name", "type", "enabled", "priority", "weight", "capabilities", "quotas"):
            assert key in provider
        assert provider["name"] == "tencent-acc1"
        assert set(provider["quotas"]) == {"file", "short", "stream"}
        for biz, quota in provider["quotas"].items():
            for key in ("unit", "unlimited", "limit", "used", "remaining", "inflight", "reset_date"):
                assert key in quota, f"{biz}.{key}"
            assert quota["used"] == 0
            assert quota["inflight"] == 0
            assert quota["unlimited"] is False
            assert quota["remaining"] == quota["limit"]
            assert quota["reset_date"] == body["reset_date"]
        assert provider["quotas"]["short"]["unit"] == "count"
        assert provider["quotas"]["short"]["limit"] == 5000
        assert provider["quotas"]["stream"]["unit"] == "hour"
        assert provider["quotas"]["stream"]["limit"] == 5
        assert provider["quotas"]["file"]["unit"] == "hour"

        audio = make_wav(1.0)
        created = client.post(
            "/v1/asr/transcribe",
            files={"file": ("a.wav", audio, "audio/wav")},
            headers={"X-API-Key": TEST_API_KEY},
        )
        assert created.status_code == 200, created.text
        after = client.get("/usage", headers={"X-API-Key": TEST_API_KEY}).json()
        quotas = {p["name"]: p["quotas"] for p in after["providers"]}
        assert quotas["tencent-acc1"]["short"]["used"] == 1
        assert quotas["tencent-acc1"]["short"]["remaining"] == 4999
        assert quotas["tencent-acc1"]["stream"]["used"] == 0
        assert quotas["tencent-acc1"]["file"]["used"] == 0


def _free_port() -> int:
    for _ in range(20):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if port not in (8710, 8720):
            return port
    raise RuntimeError("没有可用的本地端口")


def _child_env(tmp_path: Path) -> dict[str, str]:
    """子进程环境只留启动所需的键，并强制覆盖成假密钥。不继承调用方的腾讯密钥。"""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "PYTHONPATH": str(ROOT),
        "PYTHONNOUSERSITE": "1",
        "ASR_GATEWAY_API_KEY": SMOKE_KEY,
        "ASR_GATEWAY_CONFIG": str(tmp_path / "providers.yaml"),
    }
    env.update(FAKE_SECRETS)
    return env


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)


def _write_smoke_tree(tmp_path: Path) -> None:
    write_config(
        tmp_path / "providers.yaml",
        providers=[
            tenant_provider(
                "tencent-acc1",
                capabilities=("short", "stream", "file"),
                quota={
                    "short": {"monthly": 5000, "unit": "count"},
                    "stream": {"monthly": 5, "unit": "hour"},
                    "file": {"monthly": 5, "unit": "hour"},
                },
            )
        ],
        settings={"reconcile": {"enabled": False}},
    )
    lines = [f"ASR_GATEWAY_API_KEY={SMOKE_KEY}", "ASR_SECRETS_KEY=v1:" + "A" * 43 + "="]
    lines.extend(f"{key}={value}" for key, value in FAKE_SECRETS.items())
    (tmp_path / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_uvicorn_fake_keys_health_and_zero_usage(tmp_path):
    """uvicorn 用假密钥能起来：/health 200，/usage 各业务用量为 0。不监听 8720。"""
    _write_smoke_tree(tmp_path)
    port = _free_port()
    err_path = tmp_path / "uvicorn.err"
    with err_path.open("w", encoding="utf-8") as err:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "asr_gateway.app:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            cwd=tmp_path,
            env=_child_env(tmp_path),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=err,
            start_new_session=True,
        )
    try:
        health = None
        deadline = time.time() + 20
        with httpx.Client(trust_env=False, timeout=1.0) as http:
            while time.time() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    response = http.get(f"http://127.0.0.1:{port}/health")
                except httpx.HTTPError:
                    time.sleep(0.15)
                    continue
                if response.status_code == 200:
                    health = response.json()
                    break
                time.sleep(0.15)
            assert health is not None, err_path.read_text(encoding="utf-8")[-2000:]
            assert health["status"] == "ok"
            assert health["network"]["httpx_trust_env"] is False
            assert health["network"]["sdk_direct_connect"] is True
            names = [item["name"] for item in health["providers"]]
            assert names == ["tencent-acc1"]

            usage = http.get(
                f"http://127.0.0.1:{port}/usage",
                headers={"X-API-Key": SMOKE_KEY},
            )
        assert usage.status_code == 200, usage.text
        body = usage.json()
        assert body["billing_month"] == current_billing_month()
        assert body["reset_date"] == next_reset_date()
        quotas = body["providers"][0]["quotas"]
        assert set(quotas) == {"file", "short", "stream"}
        for biz, quota in quotas.items():
            assert quota["used"] == 0, biz
            assert quota["remaining"] == quota["limit"]
            assert "reset_date" in quota
    finally:
        _stop(proc)


def test_mcp_module_starts(tmp_path):
    """python -m asr_gateway.mcp 能进入 stdio 服务（不发工具调用，因此不出网）。"""
    _write_smoke_tree(tmp_path)
    err_path = tmp_path / "mcp.err"
    with err_path.open("w", encoding="utf-8") as err:
        proc = subprocess.Popen(
            [sys.executable, "-m", "asr_gateway.mcp"],
            cwd=tmp_path,
            env=_child_env(tmp_path),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=err,
            start_new_session=True,
        )
    try:
        time.sleep(0.8)
        assert proc.poll() is None, err_path.read_text(encoding="utf-8")[-2000:]
    finally:
        _stop(proc)
