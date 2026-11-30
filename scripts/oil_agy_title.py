#!/usr/bin/env python3
"""Antigravity 话题自动命名入口；Hook 立即派生后台进程并向宿主返回空 JSON。"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid

from agy_adapter import (
    AgyBackend,
    BackendError,
    ModelSkipped,
    app_data_dir,
    detached_process_options,
    find_agy,
    generate_title,
    locate_transcript,
    process_options,
    redact_sensitive_text,
)
import file_lock
from usage_ledger import usage_report, usage_scope

ROOT = Path(__file__).resolve().parents[1]
DEFAULTS = {
    "enabled": True,
    "model": "gemini-4-hydrogen-low",
    "effort": "low",
    "agy_bin": None,
    "recent_turns": 5,
    "max_context_chars": 14000,
    "model_timeout_seconds": 100,
    "max_parallel_workers": 2,
    "allow_pbtxt_fallback": True,
}
EMOJI = ("🎬", "🧩", "🔎", "📝", "📅", "🎨", "⚙️", "💬")
POLICY_VERSION = 9


def data_dir():
    override = os.environ.get("OIL_AGY_TITLE_DATA") or os.environ.get("PLUGIN_DATA")
    if override:
        return Path(override).expanduser()
    return app_data_dir() / "plugin_data" / "oil-agy-title"


def read_json(path, default=None):
    if not path.exists():
        return {} if default is None else default
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("JSON 文件必须是对象")
    return value


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(filename, path)
    finally:
        if os.path.exists(filename):
            os.unlink(filename)


def load_config(root):
    config = DEFAULTS | read_json(root / "config.json")
    if not isinstance(config["enabled"], bool):
        raise ValueError("enabled 必须是布尔值")
    if not isinstance(config["allow_pbtxt_fallback"], bool):
        raise ValueError("allow_pbtxt_fallback 必须是布尔值")
    for key, lower, upper in (
        ("recent_turns", 3, 5),
        ("max_context_chars", 3000, 20000),
        ("model_timeout_seconds", 10, 110),
        ("max_parallel_workers", 1, 8),
    ):
        if type(config[key]) is not int or not lower <= config[key] <= upper:
            raise ValueError(f"{key} 必须在 {lower}～{upper} 之间")
    if not isinstance(config["model"], str) or not config["model"].strip():
        raise ValueError("model 不能为空")
    if config.get("effort") not in (None, "low", "medium", "high", "xhigh", "max"):
        raise ValueError("effort 必须是 null 或 low/medium/high/xhigh/max")
    return config


def valid_id(value):
    return str(uuid.UUID(value))


@contextmanager
def thread_lock(root, thread_id, wait_seconds=0):
    path = root / "locks" / (thread_id + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                file_lock.acquire(stream)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(min(0.2, max(0, deadline - time.monotonic())))
        try:
            yield True
        finally:
            file_lock.release(stream)


@contextmanager
def worker_slot(root, limit, wait_seconds):
    deadline = time.monotonic() + wait_seconds
    while True:
        for index in range(limit):
            with thread_lock(root / "worker-pool", str(index)) as acquired:
                if acquired:
                    yield True
                    return
        if time.monotonic() >= deadline:
            yield False
            return
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))


def limited_title(binary, root, config, context, *, before_model=None):
    deadline = time.monotonic() + config["model_timeout_seconds"]
    with worker_slot(root, config["max_parallel_workers"], config["model_timeout_seconds"]) as acquired:
        remaining = deadline - time.monotonic()
        if not acquired or remaining <= 0:
            raise BackendError("后台命名并发已满；本次保留原标题")
        return generate_title(
            binary,
            {**config, "model_timeout_seconds": remaining},
            context,
            ROOT,
            before_model=before_model,
        )


def ensure_title_active(backend, thread_id, root):
    if backend.is_archived(thread_id):
        raise ModelSkipped("archived")
    if not load_config(root)["enabled"]:
        raise ModelSkipped("disabled")
    if read_json(state_path(root, thread_id)).get("locked"):
        raise ModelSkipped("locked")


def read_settled_thread(backend, thread_id, event_turn=None, timeout=5):
    """确认 Stop 对应轮次已完成；异步保存尚未完成时短暂轮询。"""
    deadline = time.monotonic() + timeout
    while True:
        thread = backend.read(thread_id)
        if thread.get("read_backend") == "pbtxt_fallback":
            return thread, "write_requires_live_service"
        if thread.get("status", {}).get("type") != "idle":
            return thread, "turn_not_settled"
        turns = thread.get("turns", [])
        if not turns:
            if time.monotonic() >= deadline:
                return thread, "empty"
            time.sleep(0.2)
            continue
        if event_turn and turns[-1]["id"] != event_turn:
            return thread, "outdated_event"
        status = turns[-1].get("status")
        if status == "completed":
            return thread, None
        if status in ("failed", "interrupted"):
            return thread, "unfinished_turn"
        if time.monotonic() >= deadline:
            return thread, "turn_not_settled"
        time.sleep(min(0.2, max(0, deadline - time.monotonic())))


def state_path(root, thread_id):
    return root / "threads" / (thread_id + ".json")


def audit(root, thread_id, result):
    path = root / "logs" / (thread_id + ".jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > 256 * 1024:
        os.replace(path, path.with_suffix(".previous.jsonl"))
    fields = ("status", "action", "skip_reason", "usage", "verification", "write_backend", "error_type")
    entry = {"time": int(time.time()), **{key: result[key] for key in fields if key in result}}
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")


def clean_text(text):
    text = re.sub(r"<in-app-browser-context\b[^>]*>[\s\S]*?</in-app-browser-context>", "", text)
    text = re.sub(r"<environment_context>[\s\S]*?</environment_context>", "", text)
    for tag in ("recommended_plugins", "skills_instructions", "app-context", "skill", "ADDITIONAL_METADATA", "USER_SETTINGS_CHANGE"):
        text = re.sub(r"<" + tag + r"\b[^>]*>[\s\S]*?</" + tag + r">", "", text)
    request = re.search(r"(?m)^#{1,3} My request:\s*\n", text)
    if request:
        text = text[request.end():]
    return text.strip()


def project_hint(thread):
    cwd = thread.get("cwd")
    if not cwd:
        return ""
    path = Path(cwd)
    if path == Path.home() or path.parent.name.lower() in ("users", "home"):
        return ""
    name = path.name
    if name.lower() in ("desktop", "documents", "downloads", "tmp", "project", "projects"):
        return ""
    return name[:64] if re.fullmatch(r"[\w .-]{1,64}", name) else ""


def conflicting_titles(root, thread_id, candidate, scope_key=""):
    conflicts = set()
    for path in (root / "threads").glob("*.json"):
        if path.stem == thread_id:
            continue
        try:
            state = read_json(path)
        except (ValueError, OSError):
            continue
        if state.get("scope_key", "") != scope_key:
            continue
        other = state.get("last_seen_title")
        if other == candidate:
            conflicts.add(other)
    return sorted(conflicts)


def item_text(item):
    if item.get("type") == "userMessage":
        return clean_text("\n".join(
            part.get("text", "") for part in item.get("content", []) if part.get("type") == "text"
        ))
    return clean_text(item.get("text", ""))


def _shrink_for_naming(text: str, limit: int) -> str:
    """缩减超长代码块与多余空行后再送入命名上下文，减少敏感片段或大段输出暴露。"""
    def _replace_fence(match):
        block = match.group(0)
        return "[code omitted]" if len(block) > 240 else block

    shrunk = re.sub(r"```[\s\S]*?```", _replace_fence, text)
    shrunk = re.sub(r"\n{3,}", "\n\n", shrunk).strip()
    return redact_sensitive_text(shrunk)[:limit]


def snapshot(thread, config):
    turns = thread.get("turns", [])
    effective = []
    for turn in turns:
        messages = []
        for item in turn.get("items", []):
            kind = item.get("type")
            if kind != "userMessage" and not (
                kind == "agentMessage" and item.get("phase") in (None, "final_answer")
            ):
                continue
            text = item_text(item)
            if text:
                messages.append({"role": "user" if kind == "userMessage" else "assistant", "text": text})
        if any(m["role"] == "user" for m in messages):
            effective.append({"id": turn["id"], "messages": messages})
    title = thread.get("name") or ""
    selected = effective[-config["recent_turns"]:]
    budget = config["max_context_chars"]
    per_message = min(450, (budget - 1000) // max(1, len(selected)))
    recent = [{
        "messages": [
            {
                "role": m["role"],
                "text": _shrink_for_naming(m["text"], per_message),
            }
            for m in t["messages"]
            if m["role"] == "user"
        ],
    } for t in selected]
    original = ""
    if effective:
        original = _shrink_for_naming(
            next(m["text"] for m in effective[0]["messages"] if m["role"] == "user"),
            240,
        )
    latest_id = turns[-1]["id"] if turns else None
    context = {
        "current_title": _shrink_for_naming(title, 48),
        "project_hint": redact_sensitive_text(project_hint(thread)),
        "original_goal": original,
        "recent_turns": recent,
    }
    signature = json.dumps(
        {
            "policy_version": POLICY_VERSION,
            "project_hint": context["project_hint"],
            "latest_id": latest_id,
            "effective": effective[-config["recent_turns"]:],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    fingerprint = hashlib.sha256(signature.encode()).hexdigest()
    scope_basis = thread.get("projectId") or thread.get("cwd") or ""
    scope_key = hashlib.sha256(str(scope_basis).encode()).hexdigest() if scope_basis else ""
    return {
        "title": title,
        "latest_id": latest_id,
        "fingerprint": fingerprint,
        "context": context,
        "has_messages": bool(effective),
        "scope_key": scope_key,
    }


def validate_candidate(candidate, current_title):
    if not isinstance(candidate, dict) or set(candidate) != {"action", "title", "reason"}:
        raise ValueError("模型输出字段无效")
    if candidate["action"] not in ("rename", "keep") or not all(
        isinstance(candidate[k], str) for k in ("title", "reason")
    ):
        raise ValueError("模型输出类型无效")
    if candidate["action"] == "keep":
        candidate = {**candidate, "title": current_title}
    else:
        title = candidate["title"]
        if title != title.strip() or not 4 <= len(title) <= 48:
            raise ValueError("标题长度或空白无效")
        if not any(title.startswith(e + " ") for e in EMOJI):
            raise ValueError("标题缺少允许的类别 emoji")
        body = title.split(" ", 1)[1]
        if body.count("｜") != 1 or "|" in body:
            raise ValueError("标题必须采用对象｜目标结构")
        if any(not part or part != part.strip() for part in body.split("｜")):
            raise ValueError("标题对象与目标不能为空或带边缘空格")
        if (
            not body.strip()
            or any(e in body for e in EMOJI)
            or any(0x1F000 <= ord(c) <= 0x1FAFF or 0x2600 <= ord(c) <= 0x27BF for c in body)
        ):
            raise ValueError("标题正文无效或包含多个类别 emoji")
        if any(unicodedata.category(c).startswith("C") for c in title):
            raise ValueError("标题含控制字符")
        if re.search(r"[A-Za-z]:[\\/]|\\\\", title):
            raise ValueError("标题含 Windows 绝对路径")
        if redact_sensitive_text(title) != title or any(
            x in title for x in ("\n", "\r", "`", "https://", "http://", "@", "/Users/", "sk-")
        ):
            raise ValueError("标题含不允许的格式或私人信息")
    reason = "标题符合结构要求" if candidate["action"] == "rename" else "保留原标题"
    return {**candidate, "reason": reason}


def confirmation_only(thread, state, config):
    if state.get("policy_version") != POLICY_VERSION or not state.get("last_fingerprint"):
        return 0
    current = thread.get("name") or ""
    try:
        validate_candidate({"action": "rename", "title": current, "reason": ""}, current)
    except ValueError:
        return 0
    turns = thread.get("turns", [])
    index = next((i for i, t in enumerate(turns) if t["id"] == state.get("last_turn_id")), None)
    if index is None:
        return 0
    pending = turns[index + 1:]
    if not pending or len(pending) + state.get("confirmation_skips", 0) > 2:
        return 0
    if snapshot({**thread, "turns": turns[:index + 1]}, config)["fingerprint"] != state["last_fingerprint"]:
        return 0
    allowed = {"好", "好的", "可以", "收到", "谢谢", "继续", "ok", "okay", "thanks", "thank you", "continue"}
    for turn in pending:
        if turn.get("status") != "completed" or turn.get("itemsView", "full") != "full":
            return 0
        users = [m for m in turn.get("items", []) if m.get("type") == "userMessage"]
        if not users:
            return 0
        for message in users:
            parts = message.get("content", [])
            if not parts or any(p.get("type") != "text" for p in parts):
                return 0
            raw = "\n".join(p.get("text", "") for p in parts)
            if raw.strip(" \t\r\n.!。！").casefold() not in allowed:
                return 0
    return len(pending)


def process_thread(backend, generator, thread_id, root, config, *, apply=False, event_turn=None, wait_settled=False):
    with usage_scope(root, "naming", thread_id) as accounting:
        result = _process_thread(
            backend, generator, thread_id, root, config,
            apply=apply, event_turn=event_turn, wait_settled=wait_settled,
        )
        accounting.outcome = result["status"]
        return result


def _process_thread(backend, generator, thread_id, root, config, *, apply=False, event_turn=None, wait_settled=False):
    thread_id = valid_id(thread_id)
    if not config["enabled"]:
        return {"status": "disabled"}
    wait_lock = config["model_timeout_seconds"] * 2 + 20 if (event_turn or wait_settled) else 0
    with thread_lock(root, thread_id, wait_lock) as acquired:
        if not acquired:
            return {"status": "busy"}
        path = state_path(root, thread_id)
        state = read_json(path)
        if backend.is_archived(thread_id):
            return {"status": "archived"}
        if event_turn or wait_settled:
            thread, pending = read_settled_thread(backend, thread_id, event_turn=event_turn)
            if pending:
                return {"status": pending}
        else:
            thread = backend.read(thread_id)
        if apply and thread.get("read_backend") == "pbtxt_fallback":
            return {"status": "write_requires_live_service"}
        if thread.get("parentThreadId") or thread.get("is_subagent"):
            return {"status": "subagent"}
        before = snapshot(thread, config)
        if not before["has_messages"]:
            return {"status": "empty"}
        if state.get("pending_title") == before["title"]:
            state.update(last_seen_title=before["title"], last_generated_title=before["title"])
            state.pop("pending_title", None)
            if apply:
                atomic_json(path, state)
        established = bool(state.get("last_fingerprint") or state.get("last_generated_title"))
        if (
            state.get("locked")
            and state.get("lock_reason") == "检测到外部改名"
            and not established
        ):
            state.update(locked=False, lock_reason="首次标题尚未建立稳定基线")
            if apply:
                atomic_json(path, state)
                audit(root, thread_id, {"status": "initial_baseline_recovered"})
        if state.get("locked"):
            return {"status": "locked", "title": before["title"]}
        if established and "last_seen_title" in state and state["last_seen_title"] != before["title"]:
            if apply:
                state.update(locked=True, lock_reason="检测到外部改名", last_seen_title=before["title"])
                atomic_json(path, state)
            return {"status": "manual_title", "title": before["title"]}
        if state.get("last_fingerprint") == before["fingerprint"]:
            return {"status": "unchanged", "title": before["title"]}
        skipped = confirmation_only(thread, state, config)
        try:
            ensure_title_active(backend, thread_id, root)
            if skipped:
                candidate, usage = {
                    "action": "keep",
                    "title": before["title"],
                    "reason": "新增内容仅为确认，保留稳定标题",
                }, {}
            else:
                candidate, usage = generator(before["context"])
        except ModelSkipped as exc:
            return {"status": exc.status}
        candidate = validate_candidate(candidate, before["title"])
        conflicts = conflicting_titles(root, thread_id, candidate["title"], before["scope_key"])
        if candidate["action"] == "rename" and conflicts:
            try:
                ensure_title_active(backend, thread_id, root)
                candidate, retry_usage = generator({
                    **before["context"],
                    "conflicting_titles": conflicts,
                    "naming_feedback": "候选与已记录任务重名。用对话里真实的项目、模块或内容主题区分；无法区分就保留原名，不编造编号。",
                })
            except ModelSkipped as exc:
                return {"status": exc.status, "usage": usage}
            candidate = validate_candidate(candidate, before["title"])
            usage = {
                key: usage.get(key, 0) + retry_usage.get(key, 0)
                for key in usage.keys() | retry_usage.keys()
            }
            if candidate["action"] == "rename" and conflicting_titles(root, thread_id, candidate["title"], before["scope_key"]):
                return {"status": "ambiguous_title", "title": before["title"], "usage": usage}
        result = {"status": "preview", **candidate, "usage": usage}
        if skipped:
            result["skip_reason"] = "confirmation_only"
        if not apply:
            return result
        fresh_config = load_config(root)
        if not fresh_config["enabled"]:
            return {"status": "disabled"}
        latest_state = read_json(path)
        if latest_state.get("locked"):
            return {"status": "locked"}
        if backend.is_archived(thread_id):
            return {"status": "archived"}
        fresh_thread = backend.read(thread_id)
        if fresh_thread.get("archived") or fresh_thread.get("is_subagent") or fresh_thread.get("parentThreadId"):
            return {"status": "stale_result"}
        if wait_settled and (
            fresh_thread.get("status", {}).get("type") != "idle"
            or not fresh_thread.get("turns")
            or fresh_thread["turns"][-1].get("status") != "completed"
        ):
            return {"status": "stale_result"}
        after = snapshot(fresh_thread, config)
        if after["title"] != before["title"] or after["fingerprint"] != before["fingerprint"]:
            return {"status": "stale_result"}
        state.update(
            last_seen_title=before["title"],
            last_turn_id=before["latest_id"],
            scope_key=before["scope_key"],
            updated_at=int(time.time()),
            policy_version=POLICY_VERSION,
            confirmation_skips=state.get("confirmation_skips", 0) + skipped if skipped else 0,
        )
        if candidate["action"] == "rename" and candidate["title"] != before["title"]:
            state["pending_title"] = candidate["title"]
            atomic_json(path, state)
            try:
                backend.rename(thread_id, candidate["title"])
            except BackendError:
                if snapshot(backend.read(thread_id), config)["title"] != candidate["title"]:
                    raise
            verified = snapshot(backend.read(thread_id), config)
            if verified["title"] != candidate["title"]:
                raise BackendError("标题写入后核验不一致")
            state.update(last_seen_title=candidate["title"], last_generated_title=candidate["title"])
            state.pop("pending_title", None)
            result["status"] = "renamed"
            result["verification"] = "metadata_verified"
            write_backend = getattr(backend, "last_write_backend", None)
            if write_backend and write_backend != "none":
                result["write_backend"] = write_backend
        else:
            result["status"] = "kept"
        state["last_fingerprint"] = before["fingerprint"]
        atomic_json(path, state)
        audit(root, thread_id, result)
        return result


def doctor(binary, root, config, thread_id=None):
    models_proc = subprocess.run(
        [binary, "models"], capture_output=True, encoding="utf-8",
        errors="replace", timeout=15, **process_options(),
    )
    available_models = []
    if models_proc.returncode == 0:
        for line in models_proc.stdout.splitlines():
            parts = line.strip().split("\t")
            if len(parts) >= 2:
                available_models.append(parts[0])
    output = {
        "agy_bin": binary,
        "model_available": (config["model"] in available_models) if available_models else "unknown",
        "config": config,
        "data_dir": str(root),
        "app_data_dir": str(app_data_dir()),
        "conversation_service": "not_checked",
        "pbtxt_fallback": "enabled" if config["allow_pbtxt_fallback"] else "disabled",
        "hooks_file": str(ROOT / "hooks.json"),
        "hooks_exists": (ROOT / "hooks.json").is_file(),
    }
    try:
        with AgyBackend(allow_pbtxt_fallback=config["allow_pbtxt_fallback"]) as backend:
            cid = thread_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
            if cid:
                thread = backend.read(valid_id(cid))
                snap = snapshot(thread, config)
                output["thread"] = {
                    **{k: snap[k] for k in ("title", "latest_id", "has_messages")},
                    "read_backend": thread.get("read_backend", "unknown"),
                }
            elif backend.has_rpc:
                next(backend.list_threads(archived=False), None)
            output["conversation_service"] = "ok" if backend.has_rpc else "unavailable (pbtxt fallback)"
    except BackendError as exc:
        output["conversation_service"] = f"error: {exc}"
    return output


def minimal_hook_payload(event: dict) -> dict:
    """队列文件保存宿主会话和规范日志位置，省略用户输入。"""
    payload = {"conversationId": valid_id(event["conversationId"])}
    transcript_path = event.get("transcriptPath")
    if isinstance(transcript_path, str) and transcript_path.strip():
        payload["transcriptPath"] = transcript_path.strip()
    cwd = event.get("cwd")
    if not isinstance(cwd, str) or not cwd.strip():
        workspace_paths = event.get("workspacePaths")
        if isinstance(workspace_paths, list):
            cwd = next((p for p in workspace_paths if isinstance(p, str) and p.strip()), "")
        else:
            cwd = ""
    if isinstance(cwd, str) and cwd.strip():
        payload["cwd"] = cwd.strip()
    return payload


def is_desktop_stop_event(event: dict) -> bool:
    """过滤显式来自 antigravity-cli 等非桌面端临时会话的 Stop 事件。"""
    for key in ("transcriptPath", "artifactDirectoryPath"):
        val = event.get(key)
        if isinstance(val, str) and val.strip():
            norm = val.replace("\\", "/").lower()
            if "/antigravity-cli/" in norm:
                return False
    return True


def should_handle_stop_event(event) -> bool:
    """兼容官方 Stop Hook 载荷（不强制 hookEventName），过滤非 Stop、非桌面端、续跑或异常终止事件。"""
    if not isinstance(event, dict):
        return False
    if event.get("hookEventName") not in (None, "", "Stop"):
        return False
    if event.get("continuationActive") or event.get("fullyIdle") is not True:
        return False
    reason = str(event.get("terminationReason") or "").strip().lower()
    if reason not in ("model_stop", "no_tool_call"):
        return False
    if isinstance(event.get("error"), str) and event["error"].strip():
        return False
    if not is_desktop_stop_event(event):
        return False
    if not event.get("conversationId"):
        return False
    valid_id(event["conversationId"])
    return True


def spawn_hook_worker(root, event: dict):
    """将 Stop Hook 任务剥离为独立后台进程，避免阻塞 Antigravity 同步 Hook。"""
    payload = minimal_hook_payload(event)
    locate_transcript(payload["conversationId"], payload.get("transcriptPath"), data_root=app_data_dir())
    queue_dir = root / "hook-queue"
    queue_dir.mkdir(parents=True, exist_ok=True)
    payload_file = queue_dir / f"{uuid.uuid4().hex}.json"
    atomic_json(payload_file, payload)
    env = os.environ.copy()
    env["OIL_AGY_TITLE_DATA"] = str(root)
    cmd = [sys.executable, "-X", "utf8", str(Path(__file__).resolve()), "hook-worker", str(payload_file)]
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            **detached_process_options(),
        )
    except Exception:
        payload_file.unlink(missing_ok=True)
        raise


def queue_payload_path(root: Path, payload_file: Path) -> Path:
    queue_dir = (root / "hook-queue").resolve()
    path = payload_file.absolute()
    if (
        path.parent.resolve() != queue_dir
        or path.resolve() != queue_dir / path.name
        or not re.fullmatch(r"[0-9a-f]{32}\.json", path.name)
    ):
        raise BackendError("后台任务文件不在插件队列中")
    return path


def run_hook_worker(payload_file: Path, root: Path, config: dict):
    thread_id = None
    try:
        event = read_json(payload_file)
    finally:
        try:
            payload_file.unlink(missing_ok=True)
        except OSError:
            pass
    try:
        thread_id = valid_id(event["conversationId"])
        transcript_hints = {thread_id: event["transcriptPath"]} if event.get("transcriptPath") else {}
        cwd_hint = event.get("cwd") or (event.get("workspacePaths") or [""])[0]
        cwd_hints = {thread_id: cwd_hint} if cwd_hint else {}
        binary = find_agy(config["agy_bin"])
        with AgyBackend(
            transcript_hints=transcript_hints,
            cwd_hints=cwd_hints,
            allow_pbtxt_fallback=config["allow_pbtxt_fallback"],
        ) as backend:
            result = process_thread(
                backend,
                lambda context: limited_title(
                    binary, root, config, context,
                    before_model=lambda: ensure_title_active(backend, thread_id, root),
                ),
                thread_id,
                root,
                config,
                apply=True,
                wait_settled=True,
            )
            if result["status"] not in ("renamed", "kept"):
                audit(root, thread_id, result)
    except Exception as exc:
        try:
            audit(root, thread_id or "hook-worker", {"status": "error", "error_type": type(exc).__name__})
        except Exception:
            pass


def main():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="独立模型驱动的 Antigravity 话题命名")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("hook", help="读取 Stop Hook stdin；派生后台进程后立即返回空 JSON")
    p = sub.add_parser("hook-worker", help="后台执行 Stop Hook 命名任务（内部调用）")
    p.add_argument("payload_file")
    p = sub.add_parser("doctor", help="只读检查运行环境")
    p.add_argument("--thread")
    sub.add_parser("status", help="显示配置和本地记录数量")
    sub.add_parser("usage", help="汇总独立模型用量")
    sub.add_parser("pause", help="暂停自动命名")
    sub.add_parser("resume", help="恢复自动命名")
    p = sub.add_parser("configure", help="配置独立命名模型或 agy 路径")
    p.add_argument("--model")
    p.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"))
    p.add_argument("--agy-bin")
    p.add_argument("--allow-pbtxt-fallback", action=argparse.BooleanOptionalAction, default=None)
    for name in ("rename", "lock", "unlock"):
        p = sub.add_parser(name)
        p.add_argument("thread_id", nargs="?", default=os.environ.get("ANTIGRAVITY_CONVERSATION_ID"))
        if name == "rename":
            p.add_argument("--apply", action="store_true", help="写入；省略时只预览")
    args = parser.parse_args()
    root = data_dir()
    is_hook = args.command == "hook"
    thread_id = None
    try:
        if sys.version_info < (3, 10):
            raise BackendError("需要 Python 3.10 或更新版本")
        config = load_config(root)
        if is_hook:
            if os.environ.get("OIL_AGY_TITLE_WORKER") == "1" or not config["enabled"]:
                return 0
            raw = sys.stdin.read(1024 * 1024)
            if not raw.strip():
                return 0
            event = json.loads(raw)
            if not should_handle_stop_event(event):
                return 0
            spawn_hook_worker(root, event)
            return 0
        if args.command == "hook-worker":
            payload_file = queue_payload_path(root, Path(args.payload_file))
            if os.environ.get("OIL_AGY_TITLE_WORKER") == "1" or not config["enabled"]:
                payload_file.unlink(missing_ok=True)
                return 0
            run_hook_worker(payload_file, root, config)
            return 0
        if args.command in ("pause", "resume", "configure"):
            config_path = root / "config.json"
            changes = read_json(config_path)
            if args.command in ("pause", "resume"):
                changes["enabled"] = args.command == "resume"
            else:
                if args.model:
                    changes["model"] = args.model
                if args.effort:
                    changes["effort"] = args.effort
                if args.agy_bin:
                    changes["agy_bin"] = find_agy(args.agy_bin)
                if args.allow_pbtxt_fallback is not None:
                    changes["allow_pbtxt_fallback"] = args.allow_pbtxt_fallback
            atomic_json(config_path, changes)
            print(json.dumps(load_config(root), ensure_ascii=False))
            return 0
        if args.command == "status":
            recent_logs = []
            log_dir = root / "logs"
            if log_dir.is_dir():
                log_files = sorted(log_dir.glob("*.jsonl"), key=lambda x: x.stat().st_mtime, reverse=True)
                for lp in log_files[:5]:
                    try:
                        lines = [ln for ln in lp.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
                        if lines:
                            recent_logs.append({"conversation_id": lp.stem, **json.loads(lines[-1])})
                    except (OSError, ValueError):
                        continue
            print(json.dumps({
                "config": config,
                "data_dir": str(root),
                "tracked_threads": len(list((root / "threads").glob("*.json"))),
                "recent_logs": recent_logs,
            }, ensure_ascii=False))
            return 0
        if args.command == "usage":
            print(json.dumps(usage_report(root), ensure_ascii=False))
            return 0
        binary = find_agy(config["agy_bin"])
        if args.command == "doctor":
            result = doctor(binary, root, config, args.thread)
        else:
            if not args.thread_id:
                raise ValueError("缺少会话 ID；请传入 thread_id 或在 Antigravity 会话内运行")
            thread_id = valid_id(args.thread_id)
            with AgyBackend(allow_pbtxt_fallback=config["allow_pbtxt_fallback"]) as backend:
                if args.command in ("lock", "unlock"):
                    with thread_lock(root, thread_id) as acquired:
                        if not acquired:
                            raise BackendError("该话题正在命名，稍后再试")
                        path = state_path(root, thread_id)
                        state = read_json(path)
                        state.update(
                            locked=args.command == "lock",
                            lock_reason="用户设置",
                            last_seen_title=backend.read(thread_id).get("name") or "",
                        )
                        state.pop("last_fingerprint", None)
                        state.pop("pending_title", None)
                        atomic_json(path, state)
                        result = {"status": args.command, "title": state["last_seen_title"]}
                else:
                    result = process_thread(
                        backend,
                        lambda context: limited_title(
                            binary, root, config, context,
                            before_model=lambda: ensure_title_active(backend, thread_id, root),
                        ),
                        thread_id,
                        root,
                        config,
                        apply=args.apply,
                    )
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        error = {"status": "error", "error_type": type(exc).__name__}
        if is_hook:
            try:
                audit(root, thread_id or "hook", error)
            except Exception:
                pass
            return 0
        message = str(exc) if isinstance(exc, (BackendError, ValueError)) else "操作失败；检查输入及本地配置"
        print(json.dumps({**error, "message": message}, ensure_ascii=False))
        return 1
    finally:
        if is_hook:
            print("{}")


if __name__ == "__main__":
    raise SystemExit(main())
