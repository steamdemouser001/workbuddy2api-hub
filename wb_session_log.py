"""会话消息记录（Session message log）。

每轮对话成功后追加一行 JSONL 到 ``usage/session-log.jsonl``：时间、会话键、
模型、积分消耗、输入 / 输出 token 与正文。默认关闭（见 wb_settings），开启后
按「保留天数」自动清理；留空表示不自动清理。

设计取舍：

* 只记「本轮新增的输入」与「本轮模型输出」，不重复落整段 messages。会话键用
  客户端显式提供的会话标识，缺失时按对话稳定前缀（system + 首条 user）哈希，
  与 wb_proxy 的会话粘滞键同一口径，同一段对话的每一轮都能对上。
* 写盘是请求结束后的旁路动作：任何异常只记日志、绝不改变响应。正文按
  ``MAX_TEXT_CHARS`` 截断，避免一条超长上下文把文件撑爆。
* 自动清理按天：读到超过保留期的行就丢掉，其余按原顺序原子重写。写盘与清理
  共用一把进程内锁，避免在 Windows 上一边追加一边替换。
"""

import csv
import hashlib
import io
import json
import os
import threading
import time

SESSION_LOG_FILE = "session-log.jsonl"
# 单条正文的上限：正常一小时的对话远小于这个量；超长上下文只保留开头并标记
# 截断，避免一条行把 JSONL / CSV 撑到无法打开。
MAX_TEXT_CHARS = 200_000
# 自动清理的节流：每轮请求都检查一次文件会白白多做许多 stat / 读盘，按小时
# 检查一次足够（保留期以天计，多留一小时不会造成实际影响）。
CLEANUP_INTERVAL_SECONDS = 3600

_LOCK = threading.RLock()
_CLEANUP_AT = {}

CSV_HEADER = [
    "时间", "会话", "模型", "积分消耗", "输入 tokens", "输出 tokens",
    "总 tokens", "消息数", "流式", "账号", "区域", "API Key",
    "输入正文", "输出正文",
]


def session_log_path(usage_dir):
    """Absolute path of the session-message JSONL file."""
    return os.path.join(usage_dir, SESSION_LOG_FILE)


def content_text(content):
    """Flatten an OpenAI-style message content into plain text.

    Content may be a string or a list of parts (``{"type": "text", "text": ...}``,
    the Responses API's ``input_text`` / ``output_text``, or a bare string). The
    log only needs human-readable text, so unknown shapes are skipped instead of
    being stringified into Python repr noise.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif isinstance(text, dict) and isinstance(text.get("value"), str):
                    parts.append(text["value"])
        return "".join(parts)
    return ""


def last_user_message(messages):
    """Text of the newest user turn, i.e. the input this request added.

    Walking from the end keeps the common case (the new turn is the last item)
    at one comparison; a request without any user message logs an empty input
    instead of falling back to the whole history.
    """
    if not isinstance(messages, list):
        return ""
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            return content_text(message.get("content"))
    return ""


def session_id(provided, messages):
    """Stable conversation key.

    A client-provided session / conversation id wins. Otherwise hash the first
    two messages (system + first user), the same head the gateway's affinity
    key uses: it stays identical for every turn of one conversation and differs
    between conversations, without storing any text. An empty list yields an
    empty key, which the panel export simply shows as a blank cell.
    """
    if provided:
        return str(provided).strip()
    if not isinstance(messages, list) or not messages:
        return ""
    try:
        head = messages[:2]
        blob = json.dumps(head, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return "conv-" + hashlib.sha256(blob).hexdigest()[:16]
    except Exception:
        return ""


def _clip(text):
    text = "" if text is None else str(text)
    if len(text) <= MAX_TEXT_CHARS:
        return text
    return text[:MAX_TEXT_CHARS] + "\n…[已截断 %d 字]" % (
        len(text) - MAX_TEXT_CHARS)


def record(usage_dir, session, model, input_text, output_text, usage=None,
           stream=None, account=None, key=None, realm=None, msgs=None,
           retention_days=None):
    """Append one finished turn as a JSONL row.

    Returns the row that was written, or None when the write failed. ``usage``
    is the upstream usage block; the token / credit fields are read in the same
    way ``wb_proxy._extract_usage`` reads them so the two logs agree.
    """
    usage = usage if isinstance(usage, dict) else {}
    try:
        row = {
            "at": time.time(),
            "iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "session": str(session or ""),
            "model": model or "",
            "credit": usage.get("credit") or 0,
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "total_tokens": int(usage.get("total_tokens") or 0),
            "input": _clip(input_text),
            "output": _clip(output_text),
            "stream": bool(stream) if stream is not None else None,
        }
        if msgs is not None:
            row["msgs"] = int(msgs)
        if account:
            row["account"] = str(account)
        if key:
            row["key"] = str(key)
        if realm:
            row["realm"] = str(realm)
        path = session_log_path(usage_dir)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with _LOCK:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        maybe_cleanup(usage_dir, retention_days)
        return row
    except Exception:
        # Logging is a side channel: a disk problem must not fail the request.
        return None


def maybe_cleanup(usage_dir, retention_days):
    """Run the age cleanup at most once per CLEANUP_INTERVAL_SECONDS."""
    if retention_days is None or retention_days <= 0:
        return None
    key = os.path.abspath(usage_dir)
    now = time.time()
    with _LOCK:
        last = _CLEANUP_AT.get(key, 0.0)
        if now - last < CLEANUP_INTERVAL_SECONDS:
            return None
        _CLEANUP_AT[key] = now
    return cleanup(usage_dir, retention_days)


def cleanup(usage_dir, retention_days):
    """Drop rows older than ``retention_days`` and rewrite atomically.

    Returns ``{"removed": n, "kept": m}``; a missing file is a no-op. Rows that
    cannot be parsed are dropped: they can no longer be dated or exported, and
    keeping them would make every later cleanup read them again.
    """
    days = max(1, int(retention_days))
    path = session_log_path(usage_dir)
    cutoff = time.time() - days * 86400
    removed = kept = 0
    try:
        with _LOCK:
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    lines = fh.readlines()
            except FileNotFoundError:
                return {"removed": 0, "kept": 0}
            keep = []
            for line in lines:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    row = json.loads(stripped)
                    at = float(row.get("at") or 0)
                except Exception:
                    removed += 1
                    continue
                if at and at < cutoff:
                    removed += 1
                    continue
                keep.append(stripped)
            kept = len(keep)
            if removed:
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    for line in keep:
                        fh.write(line + "\n")
                os.replace(tmp, path)
            _CLEANUP_AT[os.path.abspath(usage_dir)] = time.time()
        return {"removed": removed, "kept": kept}
    except Exception as exc:
        return {"removed": removed, "kept": kept, "error": str(exc)[:200]}


def boot(usage_dir, retention_days, log=None):
    """Run one cleanup in the background at startup.

    The listener is already up when this is called, so a big file must not hold
    the boot path. Errors are logged once and never retried here; the hourly
    check on the request path will pick the next one up.
    """
    if retention_days is None or retention_days <= 0:
        return None

    def run():
        try:
            result = cleanup(usage_dir, retention_days)
            if log and result.get("removed"):
                log("session log cleanup: removed %d rows (%d kept)"
                    % (result["removed"], result["kept"]), level="INFO")
        except Exception as exc:
            if log:
                log("session log cleanup failed: %s" % exc, level="WARNING")

    try:
        thread = threading.Thread(target=run, name="session-log-cleanup", daemon=True)
        thread.start()
        return thread
    except Exception:
        return None


def read_rows(usage_dir, days=None):
    """Rows currently stored, newest first; optionally limited to the last N days."""
    path = session_log_path(usage_dir)
    cutoff = time.time() - int(days) * 86400 if days else None
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if not isinstance(row, dict):
                    continue
                if cutoff is not None and float(row.get("at") or 0) < cutoff:
                    continue
                rows.append(row)
    except FileNotFoundError:
        return []
    except Exception:
        return []
    rows.reverse()
    return rows


def csv_bytes(rows):
    """CSV document (UTF-8 with BOM) for spreadsheet apps.

    The BOM is what makes Excel on Windows open Chinese headers and message
    text correctly instead of mojibake; csv.writer handles quoted newlines and
    commas inside the message bodies.
    """
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow(CSV_HEADER)
    for row in rows or []:
        stamp = row.get("iso") or ""
        if not stamp and row.get("at"):
            try:
                stamp = time.strftime("%Y-%m-%dT%H:%M:%S",
                                      time.localtime(float(row["at"])))
            except Exception:
                stamp = ""
        writer.writerow([
            stamp,
            row.get("session") or "",
            row.get("model") or "",
            row.get("credit") or 0,
            row.get("prompt_tokens") or 0,
            row.get("completion_tokens") or 0,
            row.get("total_tokens") or 0,
            row.get("msgs") if row.get("msgs") is not None else "",
            "是" if row.get("stream") else ("否" if row.get("stream") is False else ""),
            row.get("account") or "",
            row.get("realm") or "",
            row.get("key") or "",
            row.get("input") or "",
            row.get("output") or "",
        ])
    return buf.getvalue().encode("utf-8-sig")
