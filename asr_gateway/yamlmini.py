"""内置最小 YAML 子集解析器（零第三方依赖）。

为什么需要它：
    本项目的部署依赖被刻意压到最少（fastapi/uvicorn/httpx/websockets/tencentcloud-sdk/mcp/pytest），
    而配置文件 providers.yaml 是 YAML。为避免把 PyYAML 变成硬依赖，
    config.py 会优先 ``import yaml``，若环境里没有 PyYAML 则退回到本模块。

支持的语法子集（足够覆盖 providers.yaml）：
    * 缩进嵌套的 mapping / sequence
    * ``key: value``、``key:``（后接更深缩进的子块）
    * ``- value``、``- key: value``（后接同层 key）
    * 标量：字符串（可单/双引号）、整数、浮点、true/false/yes/no、null/~/不存在
    * 行内 flow 序列 ``[a, b]``、行内 flow mapping ``{k: v, k2: v2}``
    * ``#`` 行注释（行首或空白之后）
不支持（会显式报错，绝不静默猜错）：
    块标量 ``|`` / ``>``、锚点 ``&``/``*``、多文档 ``---``、复杂 key。

设计取舍：宁可解析失败并给出「第 N 行」的明确报错，也不猜。配置错误必须在启动时炸出来，
而不是让网关带着半截配置继续运行。
"""

from __future__ import annotations

import re
from typing import Any


class YamlMiniError(ValueError):
    """YAML 子集解析失败（消息中包含行号，便于排障）。"""


def loads(text: str) -> Any:
    """把 YAML 文本解析成 Python 对象。空文本返回 None。"""
    lines = _tokenize(text)
    if not lines:
        return None
    value, idx = _parse_block(lines, 0, lines[0][0])
    if idx != len(lines):
        raise YamlMiniError(f"第 {lines[idx][2]} 行：缩进不匹配或存在无法解析的残留内容")
    return value


# --------------------------------------------------------------------------- #
# 词法
# --------------------------------------------------------------------------- #
def _strip_comment(raw: str) -> str:
    quote: str | None = None
    for i, ch in enumerate(raw):
        if quote is not None:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "#" and (i == 0 or raw[i - 1] in " \t"):
            return raw[:i]
    return raw


def _tokenize(text: str) -> list[tuple[int, str, int]]:
    """返回 [(indent, content, lineno)]，跳过空行与纯注释行。"""
    out: list[tuple[int, str, int]] = []
    for lineno, raw in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"), 1):
        line = _strip_comment(raw).rstrip()
        if not line.strip():
            continue
        if line.startswith("---") or line.startswith("..."):
            raise YamlMiniError(f"第 {lineno} 行：不支持多文档标记")
        expanded = line.replace("\t", "  ")
        stripped = expanded.lstrip(" ")
        out.append((len(expanded) - len(stripped), stripped, lineno))
    return out


# --------------------------------------------------------------------------- #
# 语法
# --------------------------------------------------------------------------- #
_KEY_RE = re.compile(r'^(?P<key>"[^"]*"|\'[^\']*\'|[^:#]+?)\s*:(?:\s+(?P<value>.*))?$')


def _split_key(content: str) -> tuple[str, str | None] | None:
    m = _KEY_RE.match(content)
    if not m:
        return None
    key = m.group("key").strip()
    if len(key) >= 2 and key[0] == key[-1] and key[0] in ("'", '"'):
        key = key[1:-1]
    value = m.group("value")
    if value is not None:
        value = value.strip()
        if not value:
            value = None
    return key, value


def _parse_block(lines: list[tuple[int, str, int]], i: int, indent: int) -> tuple[Any, int]:
    if i >= len(lines):
        return None, i
    ind, content, _ = lines[i]
    if ind < indent:
        return None, i
    if content == "-" or content.startswith("- "):
        return _parse_seq(lines, i, ind)
    return _parse_map(lines, i, ind)


def _parse_seq(lines: list[tuple[int, str, int]], i: int, indent: int) -> tuple[list[Any], int]:
    items: list[Any] = []
    while i < len(lines):
        ind, content, lineno = lines[i]
        if ind != indent or not (content == "-" or content.startswith("- ")):
            break
        rest = content[1:].strip()
        if not rest:
            i += 1
            if i < len(lines) and lines[i][0] > indent:
                value, i = _parse_block(lines, i, lines[i][0])
            else:
                value = None
            items.append(value)
            continue
        pair = _split_key(rest)
        if pair is None:
            items.append(_parse_scalar(rest, lineno))
            i += 1
            continue
        # 序列项内联了一个 mapping 起始键，例如 "- name: tencent-acc1"
        if i + 1 < len(lines) and lines[i + 1][0] > indent:
            base = lines[i + 1][0]
        else:
            base = indent + 2
        value, i = _parse_map(
            lines,
            i + 1,
            base,
            first_pair=(pair[0], pair[1], lineno),
            dash_indent=indent,
        )
        items.append(value)
    return items, i


def _parse_map(
    lines: list[tuple[int, str, int]],
    i: int,
    base: int,
    first_pair: tuple[str, str | None, int] | None = None,
    dash_indent: int | None = None,
) -> tuple[dict[str, Any], int]:
    out: dict[str, Any] = {}
    pending = first_pair
    while True:
        if pending is not None:
            key, vtext, lineno = pending
            pending = None
            # 序列项内联键的子块缩进必须大于 "-" 的缩进
            nested_floor = dash_indent if dash_indent is not None else base
        else:
            if i >= len(lines):
                break
            ind, content, lineno = lines[i]
            if ind < base:
                break
            if ind > base:
                raise YamlMiniError(f"第 {lineno} 行：缩进异常（期望 {base} 空格，实际 {ind} 空格）")
            if content == "-" or content.startswith("- "):
                break
            pair = _split_key(content)
            if pair is None:
                raise YamlMiniError(f"第 {lineno} 行：不是 `key: value` 形式：{content!r}")
            key, vtext = pair
            i += 1
            nested_floor = base
        if key in out:
            raise YamlMiniError(f"第 {lineno} 行：重复的 key {key!r}")
        if vtext is None:
            if i < len(lines) and lines[i][0] > nested_floor:
                value, i = _parse_block(lines, i, lines[i][0])
                out[key] = value
            else:
                out[key] = None
        else:
            out[key] = _parse_scalar(vtext, lineno)
    return out, i


def _split_flow(body: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    quote: str | None = None
    current: list[str] = []
    for ch in body:
        if quote is not None:
            current.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            current.append(ch)
        elif ch in "[{":
            depth += 1
            current.append(ch)
        elif ch in "]}":
            depth -= 1
            current.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    tail = "".join(current).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_scalar(text: str, lineno: int) -> Any:
    t = text.strip()
    if t.startswith("[") and t.endswith("]"):
        return [_parse_scalar(part, lineno) for part in _split_flow(t[1:-1])]
    if t.startswith("{") and t.endswith("}"):
        out: dict[str, Any] = {}
        for part in _split_flow(t[1:-1]):
            pair = _split_key(part)
            if pair is None:
                raise YamlMiniError(f"第 {lineno} 行：行内 mapping 项无法解析：{part!r}")
            out[pair[0]] = None if pair[1] is None else _parse_scalar(pair[1], lineno)
        return out
    if len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"'):
        if t[0] == '"':
            return t[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        return t[1:-1].replace("''", "'")
    low = t.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if low in ("null", "~", "none"):
        return None
    if re.fullmatch(r"[+-]?\d+", t):
        return int(t)
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?", t):
        return float(t)
    if t.startswith(("|", ">", "&", "*")):
        raise YamlMiniError(f"第 {lineno} 行：不支持块标量/锚点/别名语法：{t!r}")
    return t
