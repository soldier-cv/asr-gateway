"""内置测试样音：让控制台的「识别测试」能直接跑一次真实厂商调用。

样音由 Microsoft Huihui（zh-CN）合成，16kHz / 16bit / 单声道 WAV，文本固定为
「你好，今天天气怎么样」。期望文本只用于页面对照，不做逐字硬断言（ASR 天然
不是 100% 精确）；测试成功与否以厂商调用是否正常返回为准。

注意：识别测试是**真实计费调用**，会在厂商侧产生用量。网关把它按 short 能力
计入本地额度账，避免与厂商账单漂移 —— 尤其是 short，腾讯根本没有远端统计项
可供对账（见 README「本地计量为主、远端对账为辅」）。

样音文件随 Python 包一起进 Docker 镜像（Dockerfile 的 `COPY asr_gateway`），
不需要额外的挂载或部署步骤。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from .audio import probe

_SAMPLE_PATH = Path(__file__).resolve().parent / "assets" / "test_zh_16k.wav"

# 合成样音时的原文。只做对照展示，不作通过条件。
EXPECTED_TEXT = "你好，今天天气怎么样"
HINT = "内置中文样音 · 16kHz 单声道 · 约 3.3 秒"


@dataclass(frozen=True)
class TestSample:
    """一次识别测试用的音频及其元信息。"""

    data: bytes
    filename: str
    format: str
    sample_rate: int
    duration_seconds: float
    expected_text: str


@lru_cache(maxsize=1)
def short_sample() -> TestSample:
    """读取并缓存内置短音频。文件缺失是部署错误，直接暴露而不是静默降级。"""
    if not _SAMPLE_PATH.is_file():
        raise FileNotFoundError(f"内置测试样音缺失：{_SAMPLE_PATH}（请检查镜像是否打包 asr_gateway/assets）")
    data = _SAMPLE_PATH.read_bytes()
    info = probe(data, filename=_SAMPLE_PATH.name, declared_format="wav")
    return TestSample(
        data=data,
        filename=_SAMPLE_PATH.name,
        format=info.format or "wav",
        sample_rate=int(info.sample_rate or 16000),
        duration_seconds=float(info.seconds or 0.0),
        expected_text=EXPECTED_TEXT,
    )


def sample_meta() -> dict[str, Any]:
    """给页面展示的样音说明（不加载音频字节）。"""
    return {
        "filename": _SAMPLE_PATH.name,
        "expected_text": EXPECTED_TEXT,
        "hint": HINT,
    }
