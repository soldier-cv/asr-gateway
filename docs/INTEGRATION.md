# ASR 网关对接说明

本文给已经拿到令牌明文的程序和 Agent。只讲怎么调用。部署、厂商密钥、账号池配置不在这里。

下文用三个环境变量：

| 变量 | 含义 |
| --- | --- |
| `ASR_BASE` | 网关根地址，形如 `http://<host>:8720` |
| `ASR_TOKEN` | 调用方令牌明文 |
| 管理面会话 Cookie | 只在最后一节的管理操作中使用：先 `POST /admin/api/login` 登录换 Cookie，调用方程序不要保存它 |

成功和失败的正文都是 JSON，`Content-Type` 为 `application/json`，中文是 UTF-8 原文。

## 0. 配额红线（先读这里）

1. 网关后端接的是**真实腾讯云密钥的账号池**，厂商免费额度按月计费次数。**严禁超量测试**：不循环压测、不批量请求、不写脚本反复调用。
2. 额度烧完会导致当月用量清零、无法使用。测试以各接口打通一次为限。
3. 大动作前先 `GET /usage` 看剩余量，剩余不足不发起调用。
4. WS 实时会话从 `ready` 帧起就计一次月度次数，不要反复开关连接。
5. 收到 `QUOTA_EXCEEDED` 立即停止并上报，不许换令牌绕过。

## 1. 接入总览

入口是 `http://<host>:8720`。把主机和端口写成 `ASR_BASE` 即可，路径都相对这个根。

HTTP 鉴权放在请求头：

```http
X-API-Key: <令牌明文>
```

WebSocket 鉴权放在查询参数 `api_key`。请求头 `X-API-Key` 同样可以通过。浏览器的 `WebSocket` 构造函数设不了自定义握手头，所以浏览器示例用查询参数。两种方式都已连上，并收到了相同顺序的结果帧。页面所在源站会带 `Origin`。用 `Origin: http://localhost:3000` 发起握手，服务端接受连接并返回了 `ready`。

令牌明文只在管理者发放时的响应字段 `token` 里出现一次。之后的列表、用量、报错都只有 `key_prefix`，即明文的前 8 个字符。实测测试环境的前缀是 `asr_test`（明文以 `asr_test_` 开头）。生产环境默认以 `asr_live_` 开头，前缀是 `asr_live`。明文丢了只能让管理者重新发放，不能从 `key_prefix` 还原。

调用方按令牌原样使用，不要自己拼接。能调用的能力由发放时的 `scopes` 决定：

| 能力 | 入口 |
| --- | --- |
| `short` | `POST /v1/asr/transcribe` |
| `file` | `POST /v1/asr/file` |
| `stream` | `WS /v1/asr/stream` |

`GET /usage` 只要求令牌有效，不占用上面三种能力的 scope，也不扣减月度点数。

错误正文的形状是：

```json
{"error": {"code": "UNAUTHORIZED", "message": "API Key 缺失或无效（请求头 X-API-Key）"}}
```

有附加信息时才出现 `error.details`。程序按 `error.code` 分支。`QUOTA_EXCEEDED` 有两种正文，要用 `message` 里的固定说法区分，见错误码一节。

识别结果里的 `text` 由音频内容决定。本文 JSON 示例中的「短音频识别结果」「长音频识别结果」「实时识别结果」是验证环境假厂商的固定回传，用来把字段钉死。接入生产后这些字符串会换成真实识别文本，字段集合不变。

## 2. 准备一段 1 秒 wav

短音频和长音频的文件示例都读当前目录的 `sample.wav`。下面这段写出 1 秒、16000 Hz、单声道、16 bit 的 wav。

```python
import math
import struct
import wave

sample_rate = 16000
frames = sample_rate
with wave.open("sample.wav", "wb") as wf:
    wf.setnchannels(1)
    wf.setsampwidth(2)
    wf.setframerate(sample_rate)
    payload = bytearray()
    for i in range(frames):
        value = int(2000 * math.sin(2 * math.pi * 440 * i / sample_rate))
        payload += struct.pack("<h", value)
    wf.writeframes(payload)
```

## 3. 短音频 `POST /v1/asr/transcribe`

上传不超过 60 秒的音频。表单字段：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `file` | 是 | 音频文件。空文件返回 400，`code` 为 `BAD_REQUEST`，`message` 为「上传的音频为空」 |
| `language` | 否 | 本次示例传 `zh`。响应里不回显这个字段 |
| `format` | 否 | 不传时按文件内容判断。wav 会得到 `audio.format` 为 `wav` |
| `sample_rate` | 裸 PCM 时需要 | wav 可以不传 |

恰好 60.0 秒的 wav 返回 HTTP 200。61.0 秒返回 HTTP 400，`code` 为 `AUDIO_TOO_LONG`，音频不会发给厂商。判定是大于 60 秒，不是大于等于。

```bash
curl -sS \
  -H "X-API-Key: $ASR_TOKEN" \
  -F "file=@sample.wav" \
  -F "language=zh" \
  "$ASR_BASE/v1/asr/transcribe"
```

```python
import os
import requests

base = os.environ["ASR_BASE"]
token = os.environ["ASR_TOKEN"]
with open("sample.wav", "rb") as fh:
    resp = requests.post(
        base + "/v1/asr/transcribe",
        headers={"X-API-Key": token},
        files={"file": ("sample.wav", fh, "audio/wav")},
        data={"language": "zh"},
        timeout=60,
    )
print(resp.status_code)
print(resp.text)
if resp.status_code != 200:
    raise SystemExit(1)
```

同一段 `sample.wav`、同一令牌，curl 与 requests 解析后的字段一致。`attempts[].elapsed_ms` 是这一次的耗时毫秒，两次调用可以不同。其余字段这次都相同。HTTP 200。

实测正文：

```json
{
  "text": "短音频识别结果",
  "provider": "pool-a",
  "provider_type": "tencent",
  "duration_seconds": 1.0,
  "request_id": "req-short",
  "segments": [],
  "attempts": [
    {
      "provider": "pool-a",
      "type": "tencent",
      "succeeded": true,
      "elapsed_ms": 4
    }
  ],
  "audio": {
    "seconds": 1.0,
    "exact": true,
    "format": "wav",
    "sample_rate": 16000,
    "channels": 1
  }
}
```

| 字段 | 含义 |
| --- | --- |
| `text` | 识别文本 |
| `provider` | 这次选中的账号名。示例 `pool-a` 是验证环境的账号，生产环境不要写死 |
| `provider_type` | 账号类型。示例为 `tencent` |
| `duration_seconds` | 时长秒数，保留 3 位小数。这次 1 秒 wav 是 `1.0` |
| `request_id` | 厂商请求号。有值时是字符串。厂商不给时该键仍在，值为 `null`。验证时把假厂商设为不返回请求号，正文是 `"request_id": null` |
| `segments` | 分句数组。这次短音频是空数组。元素形状见长音频 |
| `attempts` | 账号尝试记录。成功项有 `provider`、`type`、`succeeded`、`elapsed_ms`。失败项再加 `reason`、`error_code` |
| `audio` | 网关自己探测的时长。只有上传了文件字节才有这个对象 |

`attempts[].type` 是厂商类型，不要写成 `provider_type`。顶层的厂商类型键名才是 `provider_type`。

## 4. 长音频 `POST /v1/asr/file`

两种提交方式，二选一。

文件上传用 multipart，字段名仍是 `file`。`language` 可选。服务端会等到识别结束再返回，仓库默认最长约 300 秒。客户端超时不要短于这个等待。

```bash
curl -sS \
  -H "X-API-Key: $ASR_TOKEN" \
  -F "file=@sample.wav" \
  -F "language=zh" \
  "$ASR_BASE/v1/asr/file"
```

```python
import os
import requests

base = os.environ["ASR_BASE"]
token = os.environ["ASR_TOKEN"]
with open("sample.wav", "rb") as fh:
    resp = requests.post(
        base + "/v1/asr/file",
        headers={"X-API-Key": token},
        files={"file": ("sample.wav", fh, "audio/wav")},
        data={"language": "zh"},
        timeout=300,
    )
print(resp.status_code)
print(resp.text)
if resp.status_code != 200:
    raise SystemExit(1)
```

只交 URL 时用 JSON。网关把 `url` 交给当前账号的厂商，由厂商去拉音频。`language` 可选。multipart 里直接传表单字段 `url`（不传 `file`）同样返回 200，字段与 JSON 方式一致。

```bash
curl -sS \
  -H "X-API-Key: $ASR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"url":"https://example.com/a.wav","language":"zh"}' \
  "$ASR_BASE/v1/asr/file"
```

```python
import os
import requests

base = os.environ["ASR_BASE"]
token = os.environ["ASR_TOKEN"]
resp = requests.post(
    base + "/v1/asr/file",
    headers={"X-API-Key": token},
    json={"url": "https://example.com/a.wav", "language": "zh"},
    timeout=300,
)
print(resp.status_code)
print(resp.text)
if resp.status_code != 200:
    raise SystemExit(1)
```

文件上传的实测正文。curl 与 requests 除 `elapsed_ms` 外一致。

```json
{
  "text": "长音频识别结果",
  "provider": "pool-a",
  "provider_type": "tencent",
  "duration_seconds": 1.0,
  "request_id": "req-file",
  "segments": [
    {
      "index": 0,
      "text": "长音频识别结果",
      "start_ms": 0,
      "end_ms": 1000
    }
  ],
  "attempts": [
    {
      "provider": "pool-a",
      "type": "tencent",
      "succeeded": true,
      "elapsed_ms": 8
    }
  ],
  "audio": {
    "seconds": 1.0,
    "exact": true,
    "format": "wav",
    "sample_rate": 16000,
    "channels": 1
  }
}
```

`segments` 的每个元素都有 `index`、`text`、`start_ms`、`end_ms`。这次长音频有一句。厂商不分句时数组为空，短音频那次就是空数组。

URL 提交的实测正文。没有 `audio` 对象，因为网关手里没有文件字节，不能本地探测。`duration_seconds` 来自厂商。验证环境的假厂商不算 URL 时长，所以是 `0.0`。生产环境这里是厂商返回的秒数。curl 与 requests 除 `elapsed_ms` 外一致。

```json
{
  "text": "长音频识别结果",
  "provider": "pool-a",
  "provider_type": "tencent",
  "duration_seconds": 0.0,
  "request_id": "req-file",
  "segments": [
    {
      "index": 0,
      "text": "长音频识别结果",
      "start_ms": 0,
      "end_ms": 1000
    }
  ],
  "attempts": [
    {
      "provider": "pool-a",
      "type": "tencent",
      "succeeded": true,
      "elapsed_ms": 0
    }
  ]
}
```

## 5. 用量 `GET /usage`

```bash
curl -sS -H "X-API-Key: $ASR_TOKEN" "$ASR_BASE/usage"
```

```python
import os
import requests

base = os.environ["ASR_BASE"]
token = os.environ["ASR_TOKEN"]
resp = requests.get(base + "/usage", headers={"X-API-Key": token}, timeout=30)
print(resp.status_code)
print(resp.text)
if resp.status_code != 200:
    raise SystemExit(1)
```

HTTP 200。缺令牌或令牌无效时 HTTP 401，`code` 为 `UNAUTHORIZED`。这次查询不增加 `used`。curl 与 requests 的顶层字段相同。

下面这份快照发生在同一枚令牌（`monthly_limit` 1000，三种能力都有）成功调用 1 次短音频、1 次长音频文件、1 次长音频 URL 之后。`used`、`remaining` 会随后来的成功调用变化。`generated_at`、`reconciled_at`、`config.loaded_at`、`config.source`、令牌的 `id`、`created_at`、`last_used_at` 随环境和时刻变化。其余字段在同样的三次调用之后是稳定的。

```json
{
  "billing_month": "2026-11",
  "reset_date": "2026-12-01",
  "generated_at": 1794805780,
  "usage_policy": "failover",
  "usage_policy_by_biz": {
    "short": "failover"
  },
  "providers": [
    {
      "name": "pool-a",
      "type": "tencent",
      "enabled": true,
      "priority": 10,
      "weight": 1.0,
      "capabilities": ["file", "short", "stream"],
      "quotas": {
        "file": {
          "unit": "hour",
          "unlimited": false,
          "limit": 5.0,
          "used": 0.0003,
          "remaining": 4.9997,
          "inflight": 0.0,
          "reset_date": "2026-12-01"
        },
        "short": {
          "unit": "count",
          "unlimited": false,
          "limit": 5000.0,
          "used": 1.0,
          "remaining": 4999.0,
          "inflight": 0.0,
          "reset_date": "2026-12-01"
        },
        "stream": {
          "unit": "hour",
          "unlimited": false,
          "limit": 5.0,
          "used": 0.0,
          "remaining": 5.0,
          "inflight": 0.0,
          "reset_date": "2026-12-01"
        }
      }
    }
  ],
  "config": {
    "source": "providers.yaml",
    "revision": 1,
    "loaded_at": 1794805779,
    "provider_count": 1
  },
  "reconciled_at": 1794805780,
  "tokens": [
    {
      "id": 1,
      "name": "caller-demo",
      "key_prefix": "asr_test",
      "scopes": ["short", "file", "stream"],
      "business": "demo",
      "monthly_limit": 1000,
      "max_concurrent_stream": 2,
      "enabled": true,
      "used": 3,
      "inflight": 0,
      "remaining": 997,
      "unlimited": false,
      "reset_date": "2026-12-01",
      "active_streams": 0,
      "created_at": 1794805779,
      "last_used_at": 1794805779
    }
  ],
  "businesses": [
    {
      "business": "demo",
      "used": 3,
      "limit": 1000,
      "remaining": 997,
      "unlimited": false,
      "reset_date": "2026-12-01",
      "token_count": 1
    }
  ]
}
```

调用方要读的是 `tokens` 里自己那一枚，以及 `reset_date`。`providers` 是账号池的免费额度，和令牌的 `monthly_limit` 是两本账。`config.source` 是服务端配置文件路径，示例里的 `/tmp/...` 只是验证机器上的路径。

`reconciled_at` 与 `generated_at` 在这次快照里是同一个 unix 秒。它是生成这份报表的时间，不是「上一次对账成功的时间」。缓存报表时用 `generated_at`。

`capabilities` 按字母序排列，这次是 `file`、`short`、`stream`。小时数保留 4 位小数。上面 `file.used` 的 `0.0003` 就是那 1 秒文件（`1 / 3600` 四舍五入到 4 位）。URL 那次厂商时长为 0，没有再增加小时数，但短音频按次计费，令牌点数仍加了 1，所以 `tokens[].used` 是 3。

`usage_policy_by_biz` 只包含服务端按业务单独配置过的策略。这次只有 `short`。没出现的业务沿用 `usage_policy`。

## 6. 实时识别 `WS /v1/asr/stream`

地址：`ws://<host>:8720/v1/asr/stream?api_key=<令牌>`。`ASR_BASE` 若是 `https://`，这里换成 `wss://`。

客户端发给网关的帧，按顺序：

1. 第一帧必须是文本 JSON。完整形式：

```json
{"type":"start","format":"pcm","sample_rate":16000,"channels":1,"bits":16,"language":"zh"}
```

只发 `{"type":"start"}` 也可以。用 3200 字节 PCM 测过，汇总结束帧的 `duration_seconds` 为 `0.1`。这对应 16000 Hz、单声道、16 bit（3200 / (16000 × 1 × 2) = 0.1）。再把 `sample_rate` 设为 8000 并发送 16000 字节，时长为 `1.0`。时长公式是：字节数 / (sample_rate × channels × bits / 8)。

2. 之后是二进制帧，内容为 16 bit 小端 PCM。帧长没有固定要求，网关按累计字节算时长。
3. 结束发文本帧 `{"type":"end"}`。

第一帧不是 `start` 时，返回一帧错误后关闭，关闭码 1000：

```json
{"type":"error","error":{"code":"BAD_REQUEST","message":"第一帧必须是 {\"type\":\"start\"}"}}
```

网关发给客户端的帧，这次带 1 秒 PCM 的实测顺序是：

```json
[
  {"type": "ready", "provider": "pool-a", "provider_type": "tencent"},
  {"type": "partial", "text": "实时", "index": 0},
  {"type": "segment", "text": "实时识别结果", "index": 0, "start_ms": 0, "end_ms": 1000},
  {"type": "final", "text": "实时识别结果", "index": 0, "finished": true},
  {"type": "final", "text": "实时识别结果", "provider": "pool-a", "duration_seconds": 1.0}
]
```

| type | 何时出现 | 字段 |
| --- | --- | --- |
| `ready` | 账号已选定 | `provider`、`provider_type` |
| `partial` | 发出音频之后，非稳态文本 | `text`、`index` |
| `segment` | 发出音频之后，稳态一句 | `text`、`index`，厂商给了时间戳时还有 `start_ms`、`end_ms` |
| `final` 且带 `finished: true` | 厂商结束事件，原样转发 | `text`、`index`、`finished` |
| `final` 且带 `duration_seconds` | 网关汇总，会话收尾看这一帧 | `text`、`provider`、`duration_seconds` |
| `error` | 失败 | `error.code`、`error.message`，有时有 `error.details` |

有 `segment` 时，汇总 `final` 的 `text` 是各段稳态文本按到达顺序连起来。上面只有一段，所以汇总文本就是「实时识别结果」，不是前面那条 partial「实时」。不发音频、直接 `end` 时，汇总帧的 `text` 是空字符串，`duration_seconds` 是 `0.0`。

正常结束后服务端关闭连接，关闭码 1000。

`{"type":"cancel"}` 这次实测不再出现带 `finished: true` 的那一帧，但仍然会收到带 `duration_seconds` 的汇总 `final`。结束会话请发 `end`。

下面的客户端发送 1 秒静音 PCM，并打印每一帧。收到带 `duration_seconds` 的 `final` 就停止。

```python
import asyncio
import json
import os
from urllib.parse import urlencode

import websockets


async def main():
    base = os.environ["ASR_BASE"]
    token = os.environ["ASR_TOKEN"]
    ws_base = "wss://" + base[len("https://"):] if base.startswith("https://") else "ws://" + base[len("http://"):]
    uri = ws_base + "/v1/asr/stream?" + urlencode({"api_key": token})
    pcm = b"\x00\x00" * 16000
    async with websockets.connect(uri) as ws:
        await ws.send(json.dumps({
            "type": "start",
            "format": "pcm",
            "sample_rate": 16000,
            "channels": 1,
            "bits": 16,
            "language": "zh",
        }))
        await ws.send(pcm)
        await ws.send(json.dumps({"type": "end"}))
        while True:
            raw = await ws.recv()
            if isinstance(raw, bytes):
                continue
            message = json.loads(raw)
            print(json.dumps(message, ensure_ascii=False))
            if message.get("type") == "final" and "duration_seconds" in message:
                return


asyncio.run(main())
```

### 浏览器麦克风

页面需要你自己提供的令牌。`getUserMedia` 拿到的采样率通常不是 16000，AudioWorklet 把浮点采样线性重采样到 16000 Hz，再转成 16 bit 小端 PCM 发出去。重采样函数按 48000 Hz 输入、每块 128 帧验过：1 秒输入得到 16000 个输出采样。

```html
<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <title>ASR 实时识别</title>
</head>
<body>
  <button id="start" type="button">开始</button>
  <button id="stop" type="button">结束</button>
  <pre id="log"></pre>
  <script>
    const ASR_BASE = "http://<host>:8720";
    // 仅用于本机调试：不要把长期数据面令牌明文写进静态页面，
    // 生产环境应由后端会话换取短期凭证或由用户输入。
    const ASR_TOKEN = "在这里填入令牌明文";
    const logNode = document.getElementById("log");
    let socket = null;
    let audioContext = null;
    let media = null;
    let started = false;

    function log(line) {
      logNode.textContent += line + "\n";
    }

    const workletSource = `
      class Pcm16kProcessor extends AudioWorkletProcessor {
        constructor() {
          super();
          this.ratio = sampleRate / 16000;
          this.cursor = 0;
        }
        process(inputs) {
          const channels = inputs[0];
          if (!channels || channels.length === 0 || !channels[0] || channels[0].length === 0) {
            return true;
          }
          const frames = channels[0].length;
          const mono = new Float32Array(frames);
          let used = 0;
          for (let c = 0; c < channels.length; c++) {
            const channel = channels[c];
            if (!channel) continue;
            used += 1;
            for (let i = 0; i < frames; i++) mono[i] += channel[i];
          }
          const scale = used || 1;
          for (let i = 0; i < frames; i++) mono[i] /= scale;
          const out = [];
          let cursor = this.cursor;
          while (cursor < frames) {
            const index = Math.floor(cursor);
            const frac = cursor - index;
            const s0 = mono[index];
            const s1 = mono[Math.min(index + 1, frames - 1)];
            let sample = s0 + (s1 - s0) * frac;
            if (sample > 1) sample = 1;
            if (sample < -1) sample = -1;
            let pcm = Math.round(sample < 0 ? sample * 32768 : sample * 32767);
            if (pcm > 32767) pcm = 32767;
            if (pcm < -32768) pcm = -32768;
            out.push(pcm);
            cursor += this.ratio;
          }
          this.cursor = cursor - frames;
          if (out.length > 0) {
            const buffer = new Int16Array(out);
            this.port.postMessage(buffer.buffer, [buffer.buffer]);
          }
          return true;
        }
      }
      registerProcessor("pcm-16k", Pcm16kProcessor);
    `;

    document.getElementById("start").onclick = async () => {
      const wsBase = ASR_BASE.startsWith("https://")
        ? "wss://" + ASR_BASE.slice("https://".length)
        : "ws://" + ASR_BASE.slice("http://".length);
      socket = new WebSocket(wsBase + "/v1/asr/stream?api_key=" + encodeURIComponent(ASR_TOKEN));
      socket.binaryType = "arraybuffer";
      socket.onmessage = (event) => {
        if (typeof event.data !== "string") return;
        const message = JSON.parse(event.data);
        log(JSON.stringify(message));
        if (message.type === "error") {
          log(message.error.code);
        }
      };
      socket.onclose = () => {
        started = false;
        log("closed");
      };
      await new Promise((resolve, reject) => {
        socket.onopen = resolve;
        socket.onerror = reject;
      });
      socket.send(JSON.stringify({
        type: "start",
        format: "pcm",
        sample_rate: 16000,
        channels: 1,
        bits: 16,
        language: "zh"
      }));
      started = true;
      media = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
        video: false
      });
      audioContext = new AudioContext();
      const blob = new Blob([workletSource], { type: "application/javascript" });
      const url = URL.createObjectURL(blob);
      await audioContext.audioWorklet.addModule(url);
      URL.revokeObjectURL(url);
      const source = audioContext.createMediaStreamSource(media);
      const node = new AudioWorkletNode(audioContext, "pcm-16k");
      node.port.onmessage = (event) => {
        if (started && socket && socket.readyState === WebSocket.OPEN) {
          socket.send(event.data);
        }
      };
      source.connect(node);
    };

    document.getElementById("stop").onclick = () => {
      started = false;
      if (socket && socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: "end" }));
      }
      if (media) {
        media.getTracks().forEach((track) => track.stop());
      }
      if (audioContext) {
        audioContext.close();
      }
    };
  </script>
</body>
</html>
```

汇总 `final` 到达后可以关掉麦克风。页面要把 `ASR_BASE` 和 `ASR_TOKEN` 换成真实值。

## 7. 错误码

调用方只看 `error.code`。下表的「动作」是接到这个码之后该做的事。

| code | 实测位置 | 动作 |
| --- | --- | --- |
| `UNAUTHORIZED` | HTTP 401。WS 在任何音频之前就返回错误帧，关闭码 1008 | 停止。核对明文是否原样放在 `X-API-Key` 或 `api_key` 里。不要重试。吊销之后也是这个码 |
| `SCOPE_DENIED` | HTTP 403。WS 要先发出 `start`，随后收到错误帧，关闭码 1000 | 停止。请管理者把缺少的能力加进 `scopes`。不要换一个路径硬调 |
| `TOKEN_DISABLED` | HTTP 403。WS 同样在 `start` 之后 | 停止。等管理者把令牌重新启用。不要重试 |
| `QUOTA_EXCEEDED` | HTTP 429 | 停止。不要立刻重试，也不要自己换厂商。令牌额度用尽时网关不会做账号切换。见下面两种正文 |
| `CONCURRENT_LIMIT` | 只出现在实时连接上，`start` 之后的错误帧，关闭码 1000。短音频和长音频不占这个槽 | 结束已经打开的那路会话后再连。可以重试这一次新连接。不要并行加开，服务端不排队 |
| `PROVIDER_UNAVAILABLE` | HTTP 503。实时连接在账号都连不上时也是错误帧，关闭码 1000 | 网关已经把当前能试的账号试完。可以隔开几秒把整单再试有限次。连续失败就上报，不要紧循环 |
| `PROVIDER_TIMEOUT` | 实时连接上空等 `start` 时，错误帧的 `code` 就是它，关闭码 1000。HTTP 同步接口的顶层码不是它 | 自己没及时发 `start`：马上重连并把 `start` 作为第一帧。厂商超时把整单打失败时，顶层是 `PROVIDER_UNAVAILABLE`，`attempts[].error_code` 里保留 `PROVIDER_TIMEOUT`。整单可以有限次重试 |
| `AUDIO_TOO_LONG` | HTTP 400，只有短音频 | 停止对这条音频调用 `/v1/asr/transcribe`。改 `POST /v1/asr/file`。不要原样重试短音频 |

### `UNAUTHORIZED`

缺头、错明文、令牌已吊销，HTTP 正文相同：

```json
{
  "error": {
    "code": "UNAUTHORIZED",
    "message": "API Key 缺失或无效（请求头 X-API-Key）"
  }
}
```

```bash
curl -sS \
  -H "X-API-Key: not-a-token" \
  -F "file=@sample.wav" \
  "$ASR_BASE/v1/asr/transcribe"
```

WebSocket 没带 `api_key`、也没带 `X-API-Key` 时，不需要发 `start` 就会收到：

```json
{
  "type": "error",
  "error": {
    "code": "UNAUTHORIZED",
    "message": "API Key 缺失或无效（请求头 X-API-Key 或查询参数 api_key）"
  }
}
```

关闭码 1008。错误的 `api_key` 同样是这一帧。

### `SCOPE_DENIED`

令牌只有 `short` 时调用长音频，HTTP 403：

```json
{
  "error": {
    "code": "SCOPE_DENIED",
    "message": "令牌无权调用 file 能力。当前范围：short。本月已用 0 点，剩余 10 点，重置日 2026-12-01。"
  }
}
```

同一枚令牌走实时连接，要先发 `start`，随后的错误帧把能力名换成 `stream`，其余句子相同：`令牌无权调用 stream 能力。当前范围：short。本月已用 0 点，剩余 10 点，重置日 2026-12-01。`

`message` 里的已用、剩余、重置日是这枚令牌的账，方便人读。程序以 `code` 为准。

### `TOKEN_DISABLED`

管理者把令牌停用之后，原明文请求得到 HTTP 403。实时连接在 `start` 之后收到同一句 `message`。

```json
{
  "error": {
    "code": "TOKEN_DISABLED",
    "message": "令牌已停用。本月已用 0 点，剩余 10 点，重置日 2026-12-01。"
  }
}
```

### `QUOTA_EXCEEDED`

两种正文，`code` 都是 `QUOTA_EXCEEDED`，HTTP 都是 429。

令牌自己的月度次数用尽。拒绝发生在选择厂商之前，不会触发账号池切换。`message` 带已用、上限、剩余和重置日。没有 `details`。上限为 1 并且已经成功 1 次时：

```json
{
  "error": {
    "code": "QUOTA_EXCEEDED",
    "message": "令牌月度额度已用尽：已用 1 次，上限 1 次，剩余 0 次，重置日 2026-12-01。此限制在令牌上，不会切换厂商账号。"
  }
}
```

看到「不会切换厂商账号」就停。等到 `重置日`，或请管理者提高 `monthly_limit`。不要自己再找一家厂商。

同一 `business` 下的两枚令牌各记各的次数。实测两枚上限都是 1：第一枚用尽返回上面的 429 时，第二枚仍然返回 200。

账号池里这个业务的免费额度都没有了。网关不会再去调用已经用尽的账号。正文带每个账号的已用、总额度、剩余，以及重置日。这次验证把短音频月度上限设成 1 次并成功调用 1 次之后，下一次是：

```json
{
  "error": {
    "code": "QUOTA_EXCEEDED",
    "message": "ASR 免费额度已用尽：业务 [short] 在账号池内没有任何可用额度。\n- 账号 pool-burn（tencent）：已用 1.0次 / 总额度 1.0次，剩余 0次\n下一次自动重置日期：2026-12-01（每月 1 日重置，按自然月计）。\n建议：前往云厂商控制台购买 ASR 资源包（或开通后付费）后重试；也可在 providers.yaml 中增补账号，或临时开启 local 自建 ASR 作为兜底。",
    "details": {
      "biz": "short",
      "policy": "failover",
      "accounts": [
        {
          "provider": "pool-burn",
          "type": "tencent",
          "used": 1.0,
          "limit": 1.0,
          "unit": "count",
          "reset_date": "2026-12-01"
        }
      ]
    }
  }
}
```

这是账号池的账，不是调用方可以自行切换的信号。停到 `details.accounts[].reset_date`，并把 `message` 上报给网关管理者。

### `CONCURRENT_LIMIT`

`max_concurrent_stream` 为 1 时，第一路已经收到 `ready`，第二路再发 `start`，得到：

```json
{
  "type": "error",
  "error": {
    "code": "CONCURRENT_LIMIT",
    "message": "实时并发已达上限：当前 1 路，上限 1 路，剩余并发 0。请结束已有会话后再试。重置日 2026-12-01。本月已用 1 次，剩余 18 次。"
  }
}
```

这次令牌的月度上限是 20。第一路收到 `ready` 时，这一次月度次数已经计入，所以「已用 1 次」。拒绝发生的瞬间，第二路自己的预占也算进了「剩余」，20 - 1 - 1 = 18。第二路返回之后预占会释放，这次拒绝不会再加 `used`。不要用这句话里的剩余去改本地计数。

第一路发送 `end` 并关闭之后，同一枚上限为 1 的令牌再次 `start`，实测又能收到 `ready`。

```python
import asyncio
import json
import os
from urllib.parse import urlencode

import requests
import websockets

base = os.environ["ASR_BASE"]
session = requests.Session()
session.post(
    base + "/admin/api/login",
    json={"username": os.environ["ADMIN_USERNAME"], "password": os.environ["ADMIN_PASSWORD"]},
    timeout=30,
).raise_for_status()
created = session.post(
    base + "/admin/api/tokens",
    json={
        "name": "one-stream",
        "business": "demo",
        "scopes": ["stream"],
        "monthly_limit": 20,
        "max_concurrent_stream": 1,
    },
    timeout=30,
)
created.raise_for_status()
token = created.json()["token"]
ws_base = "wss://" + base[len("https://"):] if base.startswith("https://") else "ws://" + base[len("http://"):]
uri = ws_base + "/v1/asr/stream?" + urlencode({"api_key": token})


async def main():
    async with websockets.connect(uri) as first:
        await first.send(json.dumps({
            "type": "start",
            "format": "pcm",
            "sample_rate": 16000,
            "channels": 1,
            "bits": 16,
        }))
        ready = json.loads(await asyncio.wait_for(first.recv(), timeout=5))
        print(json.dumps(ready, ensure_ascii=False))
        async with websockets.connect(uri) as second:
            await second.send(json.dumps({"type": "start"}))
            denied = json.loads(await asyncio.wait_for(second.recv(), timeout=5))
            print(json.dumps(denied, ensure_ascii=False))
        await first.send(json.dumps({"type": "end"}))
        try:
            while True:
                await asyncio.wait_for(first.recv(), timeout=5)
        except Exception:
            pass


asyncio.run(main())
```

这段需要先登录管理控制台换取会话 Cookie，只为对照错误正文。调用方程序不要持有管理会话。

### `PROVIDER_UNAVAILABLE`

池里的账号都调用失败时，HTTP 503。这次让验证环境的假厂商直接失败，正文是：

```json
{
  "error": {
    "code": "PROVIDER_UNAVAILABLE",
    "message": "账号池内支持 [short] 的账号全部调用失败：\n- pool-a（tencent）：厂商暂时不可用 [PROVIDER_UNAVAILABLE]",
    "details": {
      "biz": "short",
      "attempts": [
        {
          "provider": "pool-a",
          "type": "tencent",
          "succeeded": false,
          "elapsed_ms": 0,
          "reason": "厂商暂时不可用",
          "error_code": "PROVIDER_UNAVAILABLE"
        }
      ]
    }
  }
}
```

实时连接上，账号一个都连不上时，错误帧的 `code` 也是 `PROVIDER_UNAVAILABLE`。`details.attempts` 在这条路径上是字符串数组，不是上面的对象数组。厂商连接超时的实测是：

```json
{
  "type": "error",
  "error": {
    "code": "PROVIDER_UNAVAILABLE",
    "message": "实时识别：账号池内所有账号连接失败：\n- pool-a: 厂商调用超时",
    "details": {
      "biz": "stream",
      "attempts": ["pool-a: 厂商调用超时"]
    }
  }
}
```

健康的网关上，正常请求不会得到这两段。它们是厂商侧失败时的样子。

### `PROVIDER_TIMEOUT`

连接已经建立，但在时限内不发 `start`。等待时限是服务端的 `stream_idle_timeout_seconds`，并且不会小于 5 秒。仓库默认配置是 20 秒。验证配置是 5 秒，空等 5.008 秒后收到：

```json
{
  "type": "error",
  "error": {
    "code": "PROVIDER_TIMEOUT",
    "message": "实时识别：等待 start 控制帧超时"
  }
}
```

没有 `details`。关闭码 1000。

短音频请求在厂商超时、并且没有下一家成功时，HTTP 顶层是 503 `PROVIDER_UNAVAILABLE`。超时留在 `attempts[].error_code`：

```json
{
  "error": {
    "code": "PROVIDER_UNAVAILABLE",
    "message": "账号池内支持 [short] 的账号全部调用失败：\n- pool-a（tencent）：厂商调用超时 [PROVIDER_TIMEOUT]",
    "details": {
      "biz": "short",
      "attempts": [
        {
          "provider": "pool-a",
          "type": "tencent",
          "succeeded": false,
          "elapsed_ms": 0,
          "reason": "厂商调用超时",
          "error_code": "PROVIDER_TIMEOUT"
        }
      ]
    }
  }
}
```

验证里没有看到 HTTP 响应顶层 `code` 为 `PROVIDER_TIMEOUT`。程序不要等一个 504 才认为发生了超时。

### `AUDIO_TOO_LONG`

61 秒 wav 调用短音频，HTTP 400：

```json
{
  "error": {
    "code": "AUDIO_TOO_LONG",
    "message": "短音频通道仅支持 ≤60 秒音频（本次约 61.0 秒）。请改用 POST /v1/asr/file 走长音频异步识别通道。",
    "details": {
      "duration_seconds": 61.0,
      "limit_seconds": 60.0,
      "exact": true,
      "suggest": "POST /v1/asr/file"
    }
  }
}
```

```python
import math
import os
import struct
import wave

import requests

sample_rate = 16000
frames = 61 * sample_rate
with wave.open("over61.wav", "wb") as wf:
    wf.setnchannels(1)
    wf.setsampwidth(2)
    wf.setframerate(sample_rate)
    payload = bytearray()
    for i in range(frames):
        value = int(2000 * math.sin(2 * math.pi * 440 * i / sample_rate))
        payload += struct.pack("<h", value)
    wf.writeframes(payload)

base = os.environ["ASR_BASE"]
token = os.environ["ASR_TOKEN"]
with open("over61.wav", "rb") as fh:
    resp = requests.post(
        base + "/v1/asr/transcribe",
        headers={"X-API-Key": token},
        files={"file": ("over61.wav", fh, "audio/wav")},
        timeout=60,
    )
print(resp.status_code)
print(resp.text)
if resp.status_code != 400:
    raise SystemExit(1)
```

`details.suggest` 是 `POST /v1/asr/file`。按它改通道，不要把同一文件再打短音频。

## 8. 限速与计量

月度按自然月。`billing_month` 形如 `2026-11`。`reset_date` 是下一次重置日，这次实测为 `2026-12-01`，也就是下月 1 日。令牌次数和账号池额度都看这个重置日。

令牌的 `monthly_limit` 是本月**点数**额度，不是调用次数：短音频每次成功 1 点，实时流与长音频按真实时长每分钟 1 点（不足一分钟按比例）。空值表示不限，这时 `unlimited` 为 true，`remaining` 为 `null`。发放时不传 `monthly_limit` 就是这种。不传 `max_concurrent_stream` 时实测为 1。

计入次数的时机：

| 调用 | 是否增加 `used` |
| --- | --- |
| 短音频、长音频返回 200 | 增加 1 |
| 实时连接已经发出 `ready` | 增加 1，不必等到 `end` |
| `GET /usage` | 不增加 |
| 401、403、429、400 以及厂商失败 | 不增加。进行中的预占会释放 |

预占能在调用还没结束时看到。一次短音频进行中去读用量，令牌 `inflight` 为 1，账号池 `quotas.short.inflight` 为 `1.0`，这时 `used` 还没有加上这一次。调用结束后 `inflight` 回到 0，成功则 `used` 加 1。

实时会话收到 `ready`、尚未 `end` 时，令牌 `active_streams` 为 1，令牌 `inflight` 已经回到 0（次数在 `ready` 时已经提交）。同时账号池 `quotas.stream.inflight` 这次读到 `0.0003` 小时，也就是接通时先占的 1 秒。会话结束后按实际音频秒数结算。

`max_concurrent_stream` 是同时能处于 `ready` 之后的路数。超出直接 `CONCURRENT_LIMIT`，不排队。第一路 `end` 并关闭后，槽会空出来，下一次 `start` 可以再拿到 `ready`。

`last_used_at` 是最近一次鉴权成功的 unix 秒。创建时为 `null`。请求刚返回的那一刻再读，仍可能是 `null`，因为写入在后台批量进行，不在音频转发循环里。实测短音频返回后立刻读是 `null`，0.6 秒后再读变成整数。不要用「刚返回时还是 null」判断这枚令牌从未用过。

## 9. 从发放到吊销

这一节是给管理者看的最小闭环。调用方拿到明文之后不需要调用这些地址。

管理接口只认登录会话 Cookie（`asr_admin_session`）。静态 `ADMIN_TOKEN` / Bearer 已彻底移除，未登录是 HTTP 401：

```json
{
  "error": {
    "code": "UNAUTHORIZED",
    "message": "缺少或无效的管理令牌（请先登录管理控制台）"
  }
}
```

先登录并把 Cookie 存下来：

```bash
curl -sS -c cookies.txt -X POST "$ASR_BASE/admin/api/login" \
  -H "Content-Type: application/json" \
  -d '{"username":"admin","password":"<你的口令>"}'
```

用调用方令牌访问管理接口，无论放在 `X-API-Key` 还是 `Authorization: Bearer`，都是 HTTP 403：

```json
{
  "error": {
    "code": "FORBIDDEN",
    "message": "agent 令牌不能访问管理接口"
  }
}
```

发放 `POST /admin/api/tokens`，HTTP 201。`token` 只在这一次响应里出现。列表 `GET /admin/api/tokens` 的每一项没有 `token` 字段。吊销 `DELETE /admin/api/tokens/<id>` 返回 `{"id": <id>, "revoked": true}`。吊销后原明文再调短音频，就是上一节的 `UNAUTHORIZED`。

```bash
create_body=$(curl -sS -b cookies.txt -X POST "$ASR_BASE/admin/api/tokens" \
  -H "Content-Type: application/json" \
  -d '{"name":"caller-demo","business":"demo","scopes":["short","file","stream"],"monthly_limit":1000,"max_concurrent_stream":2}')
printf '%s\n' "$create_body"
token=$(printf '%s' "$create_body" | python -c 'import json,sys; print(json.load(sys.stdin)["token"])')
token_id=$(printf '%s' "$create_body" | python -c 'import json,sys; print(json.load(sys.stdin)["id"])')
curl -sS -b cookies.txt "$ASR_BASE/admin/api/tokens"
printf '\n'
curl -sS -H "X-API-Key: $token" -F "file=@sample.wav" -F "language=zh" "$ASR_BASE/v1/asr/transcribe"
printf '\n'
curl -sS -X DELETE -b cookies.txt "$ASR_BASE/admin/api/tokens/$token_id"
printf '\n'
curl -sS -H "X-API-Key: $token" -F "file=@sample.wav" "$ASR_BASE/v1/asr/transcribe"
printf '\n'
```

发放响应的字段（明文已换成占位符，其余按一次 HTTP 201 的实测）：

```json
{
  "id": 1,
  "name": "caller-demo",
  "key_prefix": "asr_test",
  "scopes": ["short", "file", "stream"],
  "business": "demo",
  "monthly_limit": 1000,
  "max_concurrent_stream": 2,
  "enabled": true,
  "used": 0,
  "inflight": 0,
  "remaining": 1000,
  "unlimited": false,
  "reset_date": "2026-12-01",
  "active_streams": 0,
  "created_at": 1794805389,
  "last_used_at": null,
  "token": "<仅此一次的明文>"
}
```

`created_at` 是 unix 秒。`last_used_at` 在还没有任何请求时为 `null`。
