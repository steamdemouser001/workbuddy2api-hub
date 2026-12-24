# -*- coding: utf-8 -*-
"""wb_protocol_fix.py — 出站协议清洗加固纯函数（stdlib only，兼容 Python 3.9）。

从上游 v2.0.2 / v2.1.2 / v2.1.3 / v2.2.3 / v2.8.2 / v2.8.4 移植纯函数逻辑，
避免上游模块对 ``app.*`` 全局网关对象的耦合，方便本地经典内核直接调用：

- ``harden_schema_keywords(schema)``：
  * 数字/布尔/字符串约束字段类型纠偏（拒绝 NaN/Infinity）；
  * ``pattern`` 转为 Go RE2 兼容写法（Unicode 转义 / 代理对转 ``\\x{...}``，
    剔除前后瞻、反向引用、原子组等 RE2 不支持的语法）；
  * ``enum`` / ``examples`` 非列表剔除、``additionalProperties`` 布尔或子 schema、
    移除值为 ``None`` 的约束关键字（上游 Go 校验器拒收，错误码 11129 / 11133）。
- ``fill_empty_text_parts(content)`` / ``fill_empty_text_in_messages(messages)``：
  * 把 content parts 列表里 ``type == "text"`` 且文本为空的段补成单空格 ``" "``，
    避免上游 400 / code 11151（使会话退役）。纯字符串与非 text 类型不动。
- ``dedupe_and_order_tool_results(messages)``：
  * 重排 assistant ``tool_calls`` 批次内的 ``role="tool"`` 结果，使同批次结果紧随调用；
  * 同一 ``call_id`` 出现重复 ``tool`` 结果时只保留第一条，避免上游 400 / 11148。
- ``strip_client_only_chat_fields(body)``：
  * 移除客户端本地提示字段 ``store``、``prompt_cache_retention``（不入云端持久化，上游拒收）。

所有函数均不修改传入对象（返回新对象或原地修改显式传入的 schema dict 后返回它，
在 docstring 中标明）。
"""

import re

CLIENT_ONLY_CHAT_FIELDS = ("store", "prompt_cache_retention")

_INFINITY = float("inf")


def _is_finite(number):
    """等价于 math.isfinite：避免导入 math（Linux 上不在可移植运行时清单里）。"""
    return number == number and number != _INFINITY and number != -_INFINITY

_SCHEMA_NUMERIC_KEYS = (
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
    "multipleOf", "minLength", "maxLength", "minItems", "maxItems",
    "minProperties", "maxProperties",
)
_SCHEMA_BOOLEAN_KEYS = ("uniqueItems", "deprecated", "readOnly", "writeOnly")
_SCHEMA_STRING_KEYS = ("description", "title", "format", "pattern")
_SCHEMA_PATTERN_ESCAPE = re.compile(
    r"\\\\|\\Q.*?(?:\\E|\Z)"
    r"|\\u(?:(?P<high>[dD][89a-bA-B][0-9a-fA-F]{2})\\u(?P<low>[dD][c-fC-F][0-9a-fA-F]{2})"
    r"|(?P<hex>[0-9a-fA-F]{4}))|(?P<surrogate>[\uD800-\uDFFF])",
    re.DOTALL,
)


def has_re2_unsupported_pattern(pattern):
    r"""Detect ECMA-262 / PCRE constructs rejected by Go RE2.

    Covers lookarounds (``(?=`` / ``(?!`` / ``(?<=`` / ``(?<!``), atomic groups
    (``(?>``), conditionals (``(?(...``), named backrefs (``(?P=`` / ``\k<``),
    numeric backrefs (``\1``..``\9``), and unsupported escapes (``\G``, ``\Z``,
    ``\R``, ``\h``, ``\K``). Properly skips character classes ``[...]``, escaped
    literals and ``\Q...\E`` quoted blocks.
    """
    i = 0
    n = len(pattern)
    in_class = False
    class_start = False
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 >= n:
                return False
            nxt = pattern[i + 1]
            if nxt == "Q":
                end = pattern.find(r"\E", i + 2)
                if end < 0:
                    return False
                i = end + 2
                continue
            if not in_class and (nxt in "123456789"
                                 or nxt in ("G", "Z", "R", "h", "K")):
                return True
            if not in_class and nxt == "k" and i + 2 < n and pattern[i + 2] == "<":
                return True
            if not in_class and nxt == "p" and i + 2 < n and pattern[i + 2] == "{":
                # RE2 supports \p{...}; skip to closing brace so braces inside
                # do not confuse character-class tracking.
                close = pattern.find("}", i + 3)
                i = close + 1 if close >= 0 else n
                continue
            if in_class:
                class_start = False
            i += 2
            continue
        if in_class:
            if ch == "]" and not class_start:
                in_class = False
            class_start = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            class_start = True
            i += 1
            if i < n and pattern[i] == "^":
                i += 1
            continue
        if ch == "(" and i + 2 < n and pattern[i + 1] == "?":
            nxt = pattern[i + 2]
            if nxt in ("=", "!", ">", "(", "#", "x"):
                return True
            if nxt == "P" and i + 3 < n and pattern[i + 3] == "=":
                return True
            if nxt == "<" and i + 3 < n and pattern[i + 3] in ("=", "!"):
                return True
        i += 1
    return False


def normalize_schema_pattern(pattern):
    """Translate Unicode escapes to ``\\x{...}`` and reject non-RE2 syntax.

    Returns ``None`` when the pattern contains constructs RE2 cannot compile.
    """
    def replace(match):
        if match.group("high"):
            high = int(match.group("high"), 16)
            low = int(match.group("low"), 16)
            codepoint = 0x10000 + ((high - 0xD800) << 10) + (low - 0xDC00)
            return r"\x{%X}" % codepoint
        if match.group("hex"):
            return r"\x{%X}" % int(match.group("hex"), 16)
        if match.group("surrogate"):
            return r"\x{%04X}" % ord(match.group("surrogate"))
        return match.group(0)

    normalized = _SCHEMA_PATTERN_ESCAPE.sub(replace, pattern)
    if has_re2_unsupported_pattern(normalized):
        return None
    return normalized


def _coerce_schema_number(value):
    """Return a finite int/float or None (rejects bool, NaN, Infinity)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not _is_finite(value):
            return None
        return value
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            num = float(s)
        except (TypeError, ValueError):
            return None
        if not _is_finite(num):
            return None
        return int(num) if num.is_integer() else num
    return None


def _coerce_schema_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    return None


def harden_schema_keywords(schema):
    """In-place harden constraint keyword value types on a schema dict.

    Call this from ``_deep_normalize_schema`` after type/required/items cleanup
    (and it also recurses into ``additionalProperties`` schemas via the caller).
    """
    if not isinstance(schema, dict):
        return schema
    for key in _SCHEMA_NUMERIC_KEYS:
        if key not in schema:
            continue
        num = _coerce_schema_number(schema[key])
        if num is None:
            schema.pop(key, None)
        else:
            schema[key] = num
    for key in _SCHEMA_BOOLEAN_KEYS:
        if key not in schema:
            continue
        flag = _coerce_schema_bool(schema[key])
        if flag is None:
            schema.pop(key, None)
        else:
            schema[key] = flag
    for key in _SCHEMA_STRING_KEYS:
        if key not in schema:
            continue
        value = schema[key]
        if value is None:
            schema.pop(key, None)
        elif not isinstance(value, str):
            schema[key] = str(value)
        elif key == "pattern":
            normalized = normalize_schema_pattern(value)
            if normalized is None:
                schema.pop(key, None)
            else:
                schema[key] = normalized
    if "additionalProperties" in schema:
        extra = schema["additionalProperties"]
        if isinstance(extra, dict):
            harden_schema_keywords(extra)
        elif isinstance(extra, bool):
            pass
        else:
            flag = _coerce_schema_bool(extra)
            if flag is None:
                schema.pop("additionalProperties", None)
            else:
                schema["additionalProperties"] = flag
    for list_key in ("enum", "examples"):
        if list_key in schema and not isinstance(schema[list_key], list):
            schema.pop(list_key, None)
    # Any remaining null constraint value is rejected by the upstream validator.
    for key in [k for k, v in list(schema.items()) if v is None]:
        schema.pop(key, None)
    return schema


def fill_empty_text_part(part):
    """Return a new content-part dict with empty ``text`` filled to ``" "``."""
    if not isinstance(part, dict):
        return part
    if part.get("type") == "text":
        text = part.get("text")
        if text is None or (isinstance(text, str) and text == ""):
            copied = dict(part)
            copied["text"] = " "
            return copied
    return part


def fill_empty_text_in_messages(messages):
    """Fill empty text parts in message content lists; returns (list, changed)."""
    if not isinstance(messages, list):
        return messages, False
    out = []
    changed = False
    for msg in messages:
        if not isinstance(msg, dict):
            out.append(msg)
            continue
        content = msg.get("content")
        if isinstance(content, list):
            new_parts = []
            local_changed = False
            for p in content:
                np = fill_empty_text_part(p)
                if np is not p:
                    local_changed = True
                new_parts.append(np)
            if local_changed:
                copied = dict(msg)
                copied["content"] = new_parts
                out.append(copied)
                changed = True
                continue
        out.append(msg)
    return (out, changed) if changed else (messages, False)


def dedupe_and_order_tool_results(messages):
    """Ensure tool results follow their tool_calls and dedupe duplicate tool_call_ids.

    Returns ``(messages, changed)``. Does not delete unrelated user/system
    messages; duplicate ``role='tool'`` messages with a non-empty ``tool_call_id``
    that has already appeared after its owning assistant call are dropped.
    """
    if not isinstance(messages, list) or not messages:
        return messages, False
    out = []
    changed = False
    seen_ids = set()
    i = 0
    n = len(messages)
    while i < n:
        msg = messages[i]
        if not isinstance(msg, dict):
            out.append(msg)
            i += 1
            continue
        role = msg.get("role")
        if role == "assistant" and isinstance(msg.get("tool_calls"), list) and msg["tool_calls"]:
            out.append(msg)
            i += 1
            want = []
            for tc in msg.get("tool_calls") or ():
                if isinstance(tc, dict) and isinstance(tc.get("id"), str) and tc["id"]:
                    if tc["id"] not in want:
                        want.append(tc["id"])
            want_set = set(want)
            found = {}
            between = []
            j = i
            while j < n:
                mm = messages[j]
                if not isinstance(mm, dict):
                    between.append(mm)
                    j += 1
                    continue
                mrole = mm.get("role")
                if mrole == "assistant":
                    break
                if mrole == "tool":
                    tid = mm.get("tool_call_id")
                    if isinstance(tid, str) and tid in want_set and tid not in found:
                        found[tid] = mm
                    elif isinstance(tid, str) and (tid in found or tid in seen_ids):
                        changed = True  # duplicate result for the same call_id
                    else:
                        # Unrelated or orphan tool message from an earlier
                        # turn: move behind batch rather than interleaving.
                        between.append(mm)
                        changed = True
                    j += 1
                    continue
                # Non-tool message (developer notice, user interjection): move after batch.
                between.append(mm)
                j += 1
            for tid in want:
                if tid in found:
                    out.append(found[tid])
                    seen_ids.add(tid)
                # Missing result is handled by existing cleanup_orphan_tool_calls().
            out.extend(between)
            if between:
                changed = True
            i = j
            continue
        if role == "tool":
            tid = msg.get("tool_call_id")
            if isinstance(tid, str) and tid and tid in seen_ids:
                changed = True
                i += 1
                continue
            if isinstance(tid, str) and tid:
                seen_ids.add(tid)
        out.append(msg)
        i += 1
    return (out, True) if changed else (messages, False)


def strip_client_only_chat_fields(body):
    """Remove client-local persistence/cache hints before sending upstream."""
    if not isinstance(body, dict):
        return body
    out = dict(body)
    for key in CLIENT_ONLY_CHAT_FIELDS:
        out.pop(key, None)
    return out
