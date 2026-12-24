# -*- coding: utf-8 -*-
"""wb_rescue.py — 11-128 分级内容抢救与成功步骤记忆缓存（stdlib only，Python 3.9+）。

上游 `400/403`（`code 11-128` / `Illegal API invocation from an unapproved channel`）
是请求内容 / system 提示词渠道校验未通过，**不是账号问题**。换账号只会把同一份
被拒绝的 body 打到更多号上。本模块在**同一账号**上按 3 个递进阶段清洗/折叠：

  1. split_system   ：客户端 system/developer 折叠进首条 user 的 [Context] 前缀，
                      system 角色替换为极简中性提示词；
  2. strip_system   ：剥离客户端 system/developer，仅保留极简中性 system；
  3. neutral_minimal：在阶段 2 基础上精简工具描述，并剥离首条 user 的 [Context] 块。

安全约束：
  - 仅在确认上游响应不是即时 11-128 错误后才写入成功记忆缓存
    （30 分钟 TTL / 1024 条 LRU）；
  - 缓存为空时不计算哈希（热路径零额外开销）；
  - 命中缓存却再次失败时立即失效该条并从原始 body 重新开始（不叠加污染）；
  - prompt 模式为 ``custom`` 时不启用抢救；
  - 跨模型降级时不得把降级模型的成功写回原模型缓存键。
"""

from collections import OrderedDict
import hashlib
import json
import re
import threading
import time

import wb_prompt

MAX_RESCUE_STAGE = 3
RESCUE_STAGE_LABELS = {
    1: "split_system",
    2: "strip_system",
    3: "neutral_minimal",
}
DEFAULT_TTL = 1800.0
DEFAULT_MAX_ENTRIES = 1024
_TOOL_DESC_MAX_CHARS = 120
_CONTEXT_PREFIX = "[Context]\n"

#: 单次请求内最多尝试的抢救次数上限（含缓存失效后的回退尝试）。
MAX_RESCUE_ATTEMPTS_PER_REQUEST = 5

_CHANNEL_CODE_RE = re.compile(r'"code"\s*:\s*"?\s*11-128\s*"?')


def is_channel_rejection(status_code, detail_text):
    """Return True when an HTTP error detail indicates upstream 11-128 channel check.

    Only matches explicit channel-error codes/phrases, never a bare mention of
    ``11-128`` inside normal prose or tool schemas.
    """
    if status_code not in (400, 403):
        return False
    text = str(detail_text or "")
    if not text:
        return False
    # Prefer structured JSON code check first.
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            code = obj.get("code")
            if code is not None and str(code).strip() in ("11-128", "11128"):
                return True
            msg = str(obj.get("msg") or obj.get("message") or "")
            low_msg = msg.lower()
            return any(m in low_msg for m in ("unapproved channel", "illegal api invocation"))
    except (ValueError, TypeError):
        pass
    if _CHANNEL_CODE_RE.search(text):
        return True
    low = text.lower()
    return any(m in low for m in ("unapproved channel", "illegal api invocation"))


def body_has_channel_error(raw):
    """Check a (possibly partial) response body chunk for embedded 11-128 errors."""
    if not raw:
        return False
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", "ignore")
    else:
        text = str(raw)
    # Streamed chunks may wrap error JSON on any data: line.
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            line = line[5:].strip()
        if not line or line == "[DONE]" or not line.startswith("{"):
            continue
        if is_channel_rejection(400, line):
            return True
    return False


class PrefetchedResponse(object):
    """Wrap an upstream response so already-read prefix bytes are replayed first.

    Supports context-manager protocol, ``read``/``readline``/``read1``/iteration
    and delegates all other attributes to the underlying response. Compatible
    with callers using ``with upstream:`` or ``iter_sse_lines(upstream)``.
    """

    def __init__(self, resp, prefix=b""):
        self._resp = resp
        self._prefix = bytearray(prefix or b"")
        self._closed = False

    def _pop(self, n):
        if n < 0:
            data = bytes(self._prefix)
            self._prefix.clear()
            return data
        data = bytes(self._prefix[:n])
        del self._prefix[:len(data)]
        return data

    def read(self, n=-1):
        if n is None or n < 0:
            return self._pop(-1) + self._resp.read()
        buf = self._pop(n)
        if len(buf) >= n:
            return buf
        rest = self._resp.read(n - len(buf)) or b""
        return buf + rest

    def read1(self, n=-1):
        if self._prefix:
            if n is None or n < 0 or n > len(self._prefix):
                n = len(self._prefix)
            return self._pop(n)
        fn = getattr(self._resp, "read1", None)
        if fn is not None:
            return fn(n) if n is not None and n >= 0 else fn()
        return self.read(n)

    def readline(self, limit=-1):
        idx = -1
        if limit is None or limit < 0:
            idx = self._prefix.find(b"\n")
        else:
            end = min(len(self._prefix), limit)
            idx = self._prefix.find(b"\n", 0, end)
        if idx != -1:
            return self._pop(idx + 1)
        if limit is not None and 0 <= limit <= len(self._prefix):
            return self._pop(limit)
        # No newline in prefix: read line from underlying and concatenate.
        first = self._pop(-1)
        rest = self._resp.readline(limit - len(first) if limit and limit > 0 else -1)
        return first + (rest or b"")

    def __iter__(self):
        while True:
            line = self.readline()
            if not line:
                break
            yield line

    def close(self):
        if self._closed:
            return
        self._closed = True
        return self._resp.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def __getattr__(self, name):
        return getattr(self._resp, name)


def peek_non_channel_response(resp, is_stream, max_bytes=8192):
    """Read a small prefix of a streaming response to verify it is not an error.

    Returns ``(wrapped_resp, ok)``. ``ok`` is False if an immediate channel error
    frame was found in the peeked bytes. Only invoked on requests that actually
    used rescue stages (never on normal requests).
    """
    prefix = bytearray()
    try:
        limit = max_bytes if is_stream else 65536
        while len(prefix) < limit:
            chunk = resp.readline()
            if not chunk:
                break
            prefix.extend(chunk)
            if not is_stream and b"}" in prefix and len(prefix) > 256:
                # Non-stream JSON usually completes in one or a few lines.
                continue
            # For SSE, 3 non-empty data lines (or first choice delta) is enough.
            if is_stream:
                data_lines = sum(
                    1 for l in bytes(prefix).splitlines()
                    if l.strip().startswith(b"data:") and l.strip()[5:].strip() != b"[DONE]"
                )
                if data_lines >= 2 or bytes(prefix).strip().endswith(b"[DONE]"):
                    break
    except Exception:
        # Read hiccup during peek: return what we have as wrapped response.
        return PrefetchedResponse(resp, bytes(prefix)), False
    ok = not body_has_channel_error(bytes(prefix))
    return PrefetchedResponse(resp, bytes(prefix)), ok


def _content_to_text(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if isinstance(item.get("text"), str):
                    parts.append(item["text"])
                else:
                    parts.append(json.dumps(item, sort_keys=True,
                                            separators=(",", ":"),
                                            ensure_ascii=False))
            else:
                parts.append(str(item))
        return "\n".join(parts)
    if isinstance(content, dict):
        return json.dumps(content, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False)
    return str(content)


def _extract_system_blob(messages):
    chunks = []
    for msg in messages or ():
        if isinstance(msg, dict) and msg.get("role") in ("system", "developer"):
            chunks.append(_content_to_text(msg.get("content")))
    return "\n\n".join(chunks)


def _extract_tools_blob(tools):
    if not tools:
        return ""
    try:
        return json.dumps(tools, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False)
    except (TypeError, ValueError):
        return str(tools)


def rescue_key(realm, model, prompt_mode, messages, tools=None):
    """SHA-256 fingerprint for (realm, model, prompt_mode, system, tools)."""
    material = json.dumps(
        [str(realm or ""), str(model or ""), str(prompt_mode or "passthrough"),
         _extract_system_blob(messages), _extract_tools_blob(tools)],
        separators=(",", ":"), ensure_ascii=False,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _prepend_context_to_user(msg, context_text):
    prefix = _CONTEXT_PREFIX + context_text + "\n\n"
    copied = dict(msg)
    content = copied.get("content")
    if isinstance(content, list):
        copied["content"] = [{"type": "text", "text": prefix}] + list(content)
    elif content is None:
        copied["content"] = prefix.rstrip("\n")
    else:
        copied["content"] = prefix + str(content)
    return copied


def _strip_context_prefix(msg):
    if not isinstance(msg, dict):
        return msg
    content = msg.get("content")
    if isinstance(content, str) and content.startswith(_CONTEXT_PREFIX):
        sep = content.find("\n\n")
        if sep != -1:
            copied = dict(msg)
            copied["content"] = content[sep + 2:]
            return copied
    if isinstance(content, list) and content:
        first = content[0]
        if (isinstance(first, dict) and first.get("type") == "text"
                and isinstance(first.get("text"), str)
                and first["text"].startswith(_CONTEXT_PREFIX)):
            copied = dict(msg)
            rest = list(content[1:])
            copied["content"] = rest
            return copied
    return msg


def _compact_tool_description(text, limit=_TOOL_DESC_MAX_CHARS):
    s = str(text or "").strip()
    if len(s) <= limit:
        return s
    return s[:limit].rstrip()


def _neutralize_tools(tools):
    if not isinstance(tools, list):
        return tools
    out = []
    for tool in tools:
        if not isinstance(tool, dict):
            out.append(tool)
            continue
        tcopy = dict(tool)
        if isinstance(tcopy.get("description"), str):
            tcopy["description"] = _compact_tool_description(tcopy["description"])
        fn = tcopy.get("function")
        if isinstance(fn, dict):
            fncopy = dict(fn)
            if isinstance(fncopy.get("description"), str):
                fncopy["description"] = _compact_tool_description(fncopy["description"])
            tcopy["function"] = fncopy
        out.append(tcopy)
    return out


def apply_rescue_stage(body, stage):
    """Return a transformed copy of payload ``body`` for rescue ``stage`` (1..3)."""
    if not isinstance(body, dict) or stage <= 0:
        return body
    out = dict(body)
    msgs = list(body.get("messages") or [])

    if stage == 1:
        sys_parts = []
        non_sys = []
        for m in msgs:
            if isinstance(m, dict) and m.get("role") in ("system", "developer"):
                txt = _content_to_text(m.get("content")).strip()
                if txt:
                    sys_parts.append(txt)
            else:
                non_sys.append(m)
        combined = "\n\n".join(sys_parts)
        if combined:
            placed = False
            rebuilt = []
            for m in non_sys:
                if not placed and isinstance(m, dict) and m.get("role") == "user":
                    rebuilt.append(_prepend_context_to_user(m, combined))
                    placed = True
                else:
                    rebuilt.append(m)
            if not placed:
                rebuilt.insert(0, {"role": "user", "content": combined})
            non_sys = rebuilt
        out["messages"] = [{"role": "system", "content": wb_prompt.DEGRADED_PROMPT}] + non_sys
        return out

    if stage == 2:
        out["messages"] = wb_prompt.rewrite(msgs, wb_prompt.DEGRADED_PROMPT)
        return out

    cleaned = []
    stripped_first = False
    for m in wb_prompt.rewrite(msgs, wb_prompt.DEGRADED_PROMPT):
        if not stripped_first and isinstance(m, dict) and m.get("role") == "user":
            cleaned.append(_strip_context_prefix(m))
            stripped_first = True
        else:
            cleaned.append(m)
    out["messages"] = cleaned
    if out.get("tools"):
        out["tools"] = _neutralize_tools(out["tools"])
    return out


class ContentRescueMemory(object):
    """Thread-safe TTL / bounded LRU cache of confirmed rescue stages."""

    def __init__(self, ttl=DEFAULT_TTL, max_entries=DEFAULT_MAX_ENTRIES):
        self.ttl = float(ttl)
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._entries = OrderedDict()

    def is_empty(self):
        with self._lock:
            return not self._entries

    def _prune_expired_locked(self, now):
        expired = [k for k, (_s, exp) in self._entries.items() if now >= exp]
        for k in expired:
            self._entries.pop(k, None)

    def get(self, key, now=None):
        if not key:
            return 0
        now = time.time() if now is None else float(now)
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return 0
            stage, expires_at = item
            if now >= expires_at:
                self._entries.pop(key, None)
                return 0
            self._entries.move_to_end(key)
            return stage

    def remember(self, key, stage, now=None):
        try:
            stage_num = int(stage)
        except (TypeError, ValueError):
            return False
        if not key or not (1 <= stage_num <= MAX_RESCUE_STAGE):
            return False
        now = time.time() if now is None else float(now)
        with self._lock:
            self._prune_expired_locked(now)
            self._entries[key] = (stage_num, now + self.ttl)
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
            return True

    def invalidate(self, key):
        if not key:
            return False
        with self._lock:
            return self._entries.pop(key, None) is not None

    def reset(self):
        with self._lock:
            self._entries.clear()

    def stats(self, now=None):
        now = time.time() if now is None else float(now)
        with self._lock:
            self._prune_expired_locked(now)
            return {
                "entries": len(self._entries),
                "ttl_seconds": self.ttl,
                "max_entries": self.max_entries,
            }
