"""对抗性场景 5：短音频超过 60 秒 → AUDIO_TOO_LONG，绝不把超长音频丢给厂商。

为什么这条护栏要在「调用厂商之前」生效：
    一旦超长音频发出去，腾讯会直接报错，但额度记录/计费风险已经产生，
    额度护栏就形同虚设。所以验收要求是「厂商一次都没被调用 + 额度一次都没被扣」。
"""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from asr_gateway.audio import probe
from asr_gateway.errors import AudioTooLong, ErrorCode
from support import FAKE_ENV, FAKES, TEST_API_KEY, build_engine, make_wav, run, tenant_provider, write_config

SHORT_ONLY = ("short", "file")
QUOTA = {
    "short": {"monthly": 100, "unit": "count"},
    "file": {"monthly": 5, "unit": "hour"},
}


@pytest.fixture()
def app_client(tmp_path, monkeypatch):
    from asr_gateway.app import create_app

    monkeypatch.setenv("ASR_GATEWAY_API_KEY", TEST_API_KEY)
    for key, value in FAKE_ENV.items():
        monkeypatch.setenv(key, value)
    cfg = write_config(
        tmp_path / "providers.yaml",
        providers=[
            tenant_provider("tencent-acc1", priority=10, capabilities=SHORT_ONLY, quota=QUOTA),
            tenant_provider(
                "tencent-acc2", priority=20, capabilities=SHORT_ONLY, quota=QUOTA, secrets="env:TENCENT_2"
            ),
        ],
        settings={"reconcile": {"enabled": False}},
    )
    app = create_app(config_path=cfg, db_path=tmp_path / "audio-usage.db", start_reconciler=False)
    with TestClient(app) as client:
        yield client


def test_61_seconds_rejected_without_calling_provider(app_client):
    audio = make_wav(61.0)
    resp = app_client.post(
        "/v1/asr/transcribe",
        files={"file": ("long.wav", audio, "audio/wav")},
        headers={"X-API-Key": TEST_API_KEY},
    )
    assert resp.status_code == 400
    body = resp.json()["error"]
    assert body["code"] == str(ErrorCode.AUDIO_TOO_LONG)
    assert "60" in body["message"]
    assert body["details"]["limit_seconds"] == 60.0
    assert body["details"]["duration_seconds"] > 60.0
    assert body["details"]["suggest"] == "POST /v1/asr/file"
    # 关键断言：厂商一次都没被调用（没有白花额度）
    assert FAKES["tencent-acc1"].calls == 0
    assert FAKES["tencent-acc2"].calls == 0
    # 额度也没被扣
    usage = app_client.get("/usage", headers={"X-API-Key": TEST_API_KEY}).json()
    assert usage["providers"][0]["quotas"]["short"]["used"] == 0


def test_59_9_seconds_accepted(app_client):
    audio = make_wav(59.9)
    resp = app_client.post(
        "/v1/asr/transcribe",
        files={"file": ("ok.wav", audio, "audio/wav")},
        headers={"X-API-Key": TEST_API_KEY},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["text"].startswith("transcript-from-tencent-acc")
    assert body["audio"]["exact"] is True
    assert 59.8 < body["audio"]["seconds"] <= 60.0
    assert body["attempts"][-1]["succeeded"] is True


def test_boundary_exactly_60_seconds_allowed(tmp_path):
    """边界值：60.0 秒不算「超过」60 秒，必须放行（否则误伤合法请求）。"""
    engine = build_engine(
        tmp_path,
        providers=[tenant_provider("tencent-acc1", capabilities=("short",), quota={"short": {"monthly": 11, "unit": "count"}})],
    )
    result = run(engine.service.transcribe_short(data=make_wav(60.0), filename="edge.wav"))
    assert result["text"].startswith("transcript-from-tencent-acc1")
    assert FAKES["tencent-acc1"].calls == 1


def test_declared_raw_pcm_over_limit_rejected(tmp_path):
    """裸 PCM（调用方声明采样率）走精确换算路径，同样必须拦住。"""
    engine = build_engine(
        tmp_path,
        providers=[tenant_provider("tencent-acc1", capabilities=("short",), quota={"short": {"monthly": 11, "unit": "count"}})],
    )
    pcm = b"\x00\x00" * (16000 * 75)  # 16k/16bit/mono 75 秒

    async def scenario():
        with pytest.raises(AudioTooLong) as excinfo:
            await engine.service.transcribe_short(data=pcm, filename="raw.pcm", declared_format="pcm", sample_rate=16000)
        return excinfo.value

    error = run(scenario())
    assert error.code == ErrorCode.AUDIO_TOO_LONG
    assert error.details["exact"] is True
    assert FAKES["tencent-acc1"].calls == 0


def test_long_audio_goes_through_file_channel(app_client):
    """超 60 秒不是「无路可走」：/v1/asr/file 长音频通道正常受理。"""
    audio = make_wav(90.0)
    resp = app_client.post(
        "/v1/asr/file",
        files={"file": ("long.wav", audio, "audio/wav")},
        headers={"X-API-Key": TEST_API_KEY},
    )
    assert resp.status_code == 200, resp.text
    provider_name = resp.json()["provider"]
    assert FAKES[provider_name].file_calls == 1


def test_probe_reports_exactness(tmp_path):
    """时长探测的「精确/估计」标记：护栏宁可误拒，不可漏放。"""
    exact = probe(make_wav(3.0))
    assert exact.exact is True
    assert exact.format == "wav"
    assert 2.9 < exact.seconds < 3.1

    # 未声明采样率且非可解析容器（ogg）→ 保守估算（non-exact），16k/16bit/mono 口径反推
    guess = probe(b"OggS" + b"\x00" * 3_199_996, filename="x.ogg")
    assert guess.exact is False
    assert guess.format == "ogg"
    assert guess.seconds == pytest.approx(100.0)


def test_empty_upload_rejected(app_client):
    resp = app_client.post(
        "/v1/asr/transcribe",
        files={"file": ("empty.wav", b"", "audio/wav")},
        headers={"X-API-Key": TEST_API_KEY},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == str(ErrorCode.BAD_REQUEST)
    assert FAKES["tencent-acc1"].calls == 0
