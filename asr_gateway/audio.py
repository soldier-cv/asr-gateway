"""音频时长探测：不依赖 ffmpeg、不引入第三方库。

为什么需要自己算时长：
    「短音频 ≤60s」这条护栏必须在**发起厂商调用之前**生效，否则一旦超长，
    腾讯会直接报错（甚至产生一次计费/额度消耗），额度护栏就形同虚设。

精度分级（``AudioInfo.exact``）：
    * WAV(PCM) / FLAC / MP3(CBR) / 裸 PCM（调用方声明采样率）：可确定 → exact=True
    * 其它格式：按 16kHz/16bit/mono PCM 的字节数反推，exact=False（偏保守：宁可误拒，不可漏放）

不支持的（如 ogg/opus/aac 且未声明采样率）会走保守估算并在结果里标 non-exact，
调用方应改用 /v1/asr/file（长音频通道本来就要走异步任务）。
"""

from __future__ import annotations

import io
import wave
from dataclasses import dataclass
from typing import Final

# 保守估算用的参数：16kHz / 16bit / 单声道 → 每秒 32000 字节
_FALLBACK_BYTES_PER_SECOND: Final[int] = 32000

_AUDIO_EXT_FORMATS: Final[dict[str, str]] = {
    ".wav": "wav",
    ".wave": "wav",
    ".mp3": "mp3",
    ".flac": "flac",
    ".ogg": "ogg",
    ".opus": "opus",
    ".m4a": "m4a",
    ".aac": "aac",
    ".pcm": "pcm",
    ".raw": "pcm",
    ".amr": "amr",
    ".silk": "silk",
    ".spx": "speex",
    ".speex": "speex",
}

_CONTENT_TYPE_FORMATS: Final[dict[str, str]] = {
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/vnd.wave": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/flac": "flac",
    "audio/x-flac": "flac",
    "audio/ogg": "ogg",
    "audio/opus": "opus",
    "audio/mp4": "m4a",
    "audio/aac": "aac",
    "audio/pcm": "pcm",
    "audio/l16": "pcm",
}


@dataclass(frozen=True)
class AudioInfo:
    seconds: float
    exact: bool
    format: str
    sample_rate: int | None = None
    channels: int | None = None
    size_bytes: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "seconds": round(self.seconds, 3),
            "exact": self.exact,
            "format": self.format,
            "sample_rate": self.sample_rate,
            "channels": self.channels,
        }


def detect_format(
    data: bytes,
    *,
    filename: str | None = None,
    content_type: str | None = None,
    declared: str | None = None,
) -> str:
    """按 声明 > 魔数 > 文件名后缀 > Content-Type 的顺序判断音频格式。"""
    if declared:
        return declared.strip().lower().lstrip(".")
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav"
    if data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
        return "mp3"
    if data[:4] == b"fLaC":
        return "flac"
    if data[:4] == b"OggS":
        return "ogg"
    if len(data) > 12 and data[4:8] == b"ftyp":
        return "m4a"
    if filename:
        _, _, ext = filename.rpartition(".")
        fmt = _AUDIO_EXT_FORMATS.get("." + ext.lower())
        if fmt:
            return fmt
    if content_type:
        ct = content_type.split(";")[0].strip().lower()
        fmt = _CONTENT_TYPE_FORMATS.get(ct)
        if fmt:
            return fmt
    return "pcm"


def probe(
    data: bytes,
    *,
    filename: str | None = None,
    content_type: str | None = None,
    declared_format: str | None = None,
    sample_rate: int | None = None,
    channels: int | None = None,
    bits: int = 16,
) -> AudioInfo:
    """探测音频时长。任何情况下都返回一个估计值，``exact`` 说明是否精确。"""
    fmt = detect_format(data, filename=filename, content_type=content_type, declared=declared_format)
    size = len(data)
    if fmt == "wav":
        info = _probe_wav(data, size)
        if info:
            return info
    if fmt == "flac":
        info = _probe_flac(data, size)
        if info:
            return info
    if fmt == "mp3":
        info = _probe_mp3(data, size)
        if info:
            return info
    sr = sample_rate or (16000 if fmt in ("pcm", "silk", "amr") else None)
    if fmt == "pcm" and sr:
        # 裸 PCM：只要调用方声明了采样率就能精确换算
        ch = channels or 1
        seconds = size / float(sr * ch * max(1, bits // 8))
        return AudioInfo(seconds=seconds, exact=True, format=fmt, sample_rate=sr, channels=ch, size_bytes=size)
    return AudioInfo(
        seconds=size / float(_FALLBACK_BYTES_PER_SECOND),
        exact=False,
        format=fmt,
        sample_rate=sr,
        channels=channels,
        size_bytes=size,
    )


def pcm_duration_seconds(byte_count: int, *, sample_rate: int = 16000, channels: int = 1, bits: int = 16) -> float:
    """实时流场景：按累计发送的 PCM 字节数算已识别时长（用于计费计量）。"""
    if byte_count <= 0:
        return 0.0
    return byte_count / float(sample_rate * channels * max(1, bits // 8))


# --------------------------------------------------------------------------- #
# 各容器格式
# --------------------------------------------------------------------------- #
def _probe_wav(data: bytes, size: int) -> AudioInfo | None:
    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            ch = wf.getnchannels()
            if rate <= 0:
                return None
            return AudioInfo(
                seconds=frames / float(rate),
                exact=True,
                format="wav",
                sample_rate=rate,
                channels=ch,
                size_bytes=size,
            )
    except Exception:
        return None


def _probe_flac(data: bytes, size: int) -> AudioInfo | None:
    try:
        # fLaC + METADATA_BLOCK_HEADER(4) + STREAMINFO(34)
        if len(data) < 8 + 18:
            return None
        body = data[8:]
        packed = int.from_bytes(body[10:18], "big")
        sample_rate = packed >> 44
        total_samples = packed & ((1 << 36) - 1)
        ch = ((packed >> 41) & 0x7) + 1
        if sample_rate <= 0 or total_samples <= 0:
            return None
        return AudioInfo(
            seconds=total_samples / float(sample_rate),
            exact=True,
            format="flac",
            sample_rate=sample_rate,
            channels=ch,
            size_bytes=size,
        )
    except Exception:
        return None


_MP3_BITRATE_TABLE: Final[dict[tuple[int, int], list[int]]] = {
    # (version_group, layer) -> kbps 索引表，index 1..14
    (1, 1): [0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448],
    (1, 2): [0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384],
    (1, 3): [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320],
    (2, 1): [0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256],
    (2, 2): [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160],
    (2, 3): [0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256],
}
_MP3_SAMPLE_RATES: Final[dict[int, list[int]]] = {
    1: [44100, 48000, 32000],
    2: [22050, 24000, 16000],
    3: [11025, 12000, 8000],
}


def _probe_mp3(data: bytes, size: int) -> AudioInfo | None:
    """MP3：跳过 ID3v2，找到第一个合法帧头，按 CBR 估算时长（标 non-exact）。"""
    offset = 0
    if data[:3] == b"ID3" and len(data) >= 10:
        tag_size = (data[6] << 21) | (data[7] << 14) | (data[8] << 7) | data[9]
        offset = 10 + tag_size
    n = len(data)
    i = offset
    while i + 4 <= n:
        if data[i] != 0xFF or (data[i + 1] & 0xE0) != 0xE0:
            i += 1
            continue
        hdr = int.from_bytes(data[i : i + 4], "big")
        version_bits = (hdr >> 19) & 0x3  # 0=2.5, 1=reserved, 2=MPEG2, 3=MPEG1
        layer_bits = (hdr >> 17) & 0x3  # 1=L3, 2=L2, 3=L1
        bitrate_idx = (hdr >> 12) & 0xF
        sr_idx = (hdr >> 10) & 0x3
        if version_bits == 1 or layer_bits == 0 or sr_idx == 3 or bitrate_idx in (0, 15):
            i += 1
            continue
        version_group = 1 if version_bits == 3 else 2
        layer = 4 - layer_bits  # 1/2/3
        table = _MP3_BITRATE_TABLE.get((version_group, layer)) or _MP3_BITRATE_TABLE[(2, 2)]
        bitrate_kbps = table[bitrate_idx]
        # 0=MPEG2.5 / 2=MPEG2 / 3=MPEG1（version_bits==1 是保留值，前面已跳过）
        rates = _MP3_SAMPLE_RATES[3 if version_bits == 3 else (2 if version_bits == 2 else 3)]
        sample_rate = rates[sr_idx]
        if bitrate_kbps <= 0:
            return None
        seconds = max(0, n - i) * 8 / (bitrate_kbps * 1000.0)
        return AudioInfo(
            seconds=seconds,
            exact=False,  # CBR 假设 + 无逐帧校验，保守标记
            format="mp3",
            sample_rate=sample_rate,
            channels=2,
            size_bytes=size,
        )
    return None
