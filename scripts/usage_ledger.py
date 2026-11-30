"""逐次模型用量账本；不保存提示词、回答、标题或错误原文。"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import time
import uuid

_scope = ContextVar("oil_usage_scope", default=None)
TOKEN_KEYS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
              "output_tokens", "reasoning_output_tokens")


def _save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".usage-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


class Scope:
    def __init__(self, root, purpose, thread_id, *, on_begin=None):
        self.root, self.purpose, self.thread_id = Path(root), purpose, thread_id
        self.attempts = []
        self.outcome = "not_completed"
        self.on_begin = on_begin
        self.deferred_start = False

    def begin(self, config):
        if self.on_begin:
            self.on_begin()
        attempt = Attempt(self, config)
        self.attempts.append(attempt)
        return attempt


class Attempt:
    def __init__(self, scope, config):
        now = datetime.now(timezone.utc)
        self.path = scope.root / "usage" / now.strftime("%Y-%m-%d") / (uuid.uuid4().hex + ".json")
        self.start = time.perf_counter()
        self.data = {"version": 1, "started_at": now.isoformat(), "purpose": scope.purpose,
                     "thread_id": scope.thread_id, "model": config["model"],
                     "effort": config.get("effort"), "status": "started",
                     "outcome": "not_completed", "usage": None}
        # 先成功落盘才启动进程；中断记录保留为用量未知，不伪装成零。
        _save(self.path, self.data)

    def finish(self, status, usage):
        values = {k: v for k, v in (usage or {}).items()
                  if k in TOKEN_KEYS and type(v) is int and v >= 0}
        self.data.update(status=status, usage=values or None,
                         elapsed_seconds=round(time.perf_counter() - self.start, 3))
        _save(self.path, self.data)


@contextmanager
def usage_scope(root, purpose, thread_id=None, *, on_begin=None):
    scope = Scope(root, purpose, thread_id, on_begin=on_begin)
    token = _scope.set(scope)
    try:
        yield scope
    except BaseException as exc:
        scope.outcome = getattr(exc, "status", "error")
        raise
    finally:
        _scope.reset(token)
        for attempt in scope.attempts:
            attempt.data["outcome"] = scope.outcome
            _save(attempt.path, attempt.data)


def current_scope():
    return _scope.get()


def begin_attempt(config):
    scope = _scope.get()
    return scope.begin(config) if scope else None


def normalize_agy_usage(raw_usage):
    """将 agy --output-format json 的 usage 映射为统一账本字段。"""
    if not isinstance(raw_usage, dict):
        return {}
    mapping = {
        "input_tokens": "input_tokens",
        "cache_read_tokens": "cached_input_tokens",
        "cached_input_tokens": "cached_input_tokens",
        "cache_write_input_tokens": "cache_write_input_tokens",
        "output_tokens": "output_tokens",
        "thinking_tokens": "reasoning_output_tokens",
        "reasoning_output_tokens": "reasoning_output_tokens",
    }
    usage = {}
    for src, dst in mapping.items():
        val = raw_usage.get(src)
        if type(val) is int and val >= 0:
            usage[dst] = usage.get(dst, 0) + val
    return usage


def usage_report(root):
    groups, unreadable = {}, 0
    for path in sorted((Path(root) / "usage").glob("*/*.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            key = (row["purpose"], row["model"])
            usage = row.get("usage") or {}
            if not isinstance(usage, dict):
                raise ValueError("用量记录无效")
        except (OSError, ValueError, KeyError, TypeError):
            unreadable += 1
            continue
        group = groups.setdefault(key, {"purpose": key[0], "model": key[1], "attempts": 0,
            "unknown_usage": 0, "tokens": {k: 0 for k in TOKEN_KEYS}, "outcomes": {}})
        group["attempts"] += 1
        group["unknown_usage"] += not all(k in usage for k in ("input_tokens", "output_tokens"))
        for k in TOKEN_KEYS:
            if type(usage.get(k)) is int and usage[k] >= 0:
                group["tokens"][k] += usage[k]
        outcome = row.get("outcome", "not_completed")
        group["outcomes"][outcome] = group["outcomes"].get(outcome, 0) + 1
    skipped = 0
    for path in (Path(root) / "logs").glob("*.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
                skipped += isinstance(row, dict) and row.get("skip_reason") == "confirmation_only"
            except ValueError:
                continue
    return {"groups": list(groups.values()), "unreadable_records": unreadable,
            "confirmation_skips_in_retained_logs": skipped,
            "notice": "仅统计启用账本后的独立模型调用；不含宿主管理模型、历史日志或未记账的独立评测。缓存输入包含在输入中，推理输出包含在输出中；未知用量不按零计算。"}
