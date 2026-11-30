"""Antigravity 闲置话题归档策略：筛选、缓存、复核与归档。"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
import sys
import time

from agy_adapter import AgyBackend, BackendError, ModelSkipped, find_agy, generate_json
from oil_agy_title import (
    ROOT,
    atomic_json,
    data_dir,
    item_text,
    load_config,
    project_hint,
    read_json,
    state_path,
    thread_lock,
    valid_id,
    worker_slot,
)
from usage_ledger import current_scope, usage_scope

DAY = 86400
CONTEXT_VERSION = 2
MAX_CONTEXT_CHARS = 12000
DEFAULT_BUDGET_SECONDS = 150
MIN_MODEL_WINDOW_SECONDS = 20
POLICY = {"enabled": False, "completed_days": 14, "inactive_days": 30, "protected_ids": []}
CLASSIFICATION_REASONS = {
    "completed": "目标已交付",
    "no_pending": "未发现明确待办",
    "open": "存在明确待办",
    "uncertain": "无法确认已完成",
}
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "classification": {"type": "string", "enum": ["completed", "no_pending", "open", "uncertain"]},
        "reason": {"type": "string"},
    },
    "required": ["classification", "reason"],
}


def policy(root):
    value = POLICY | read_json(root / "archive/config.json")
    if type(value["enabled"]) is not bool:
        raise ValueError("归档开关必须是布尔值")
    if not all(type(value[k]) is int for k in ("completed_days", "inactive_days")) or not (
        1 <= value["completed_days"] <= value["inactive_days"] <= 365
    ):
        raise ValueError("归档天数必须满足 1 ≤ 已完成 ≤ 无待办 ≤ 365")
    value["protected_ids"] = [valid_id(i) for i in value["protected_ids"]]
    return value


def record_path(root, tid):
    return root / "archive/threads" / (valid_id(tid) + ".json")


def archive_context(thread):
    effective, original = [], ""
    turns = thread.get("turns", [])
    for index, turn in enumerate(turns):
        messages = []
        for item in turn.get("items", []):
            kind = item.get("type")
            if kind != "userMessage" and not (
                kind == "agentMessage" and item.get("phase") in (None, "final_answer")
            ):
                continue
            text = item_text(item)
            if text:
                role = "user" if kind == "userMessage" else "assistant"
                messages.append({"role": role, "text": text})
                if role == "user" and not original:
                    original = text
        if messages and index >= len(turns) - 5:
            effective.append({"id": turn["id"], "messages": messages})
    if not original or not effective:
        return None
    context = {
        "current_title": thread.get("name") or "",
        "project_hint": project_hint(thread),
        "original_goal": original,
        "recent_turns": effective[-5:],
    }
    if len(json.dumps(context, ensure_ascii=False)) > MAX_CONTEXT_CHARS:
        return None
    return context


def activity(thread):
    turns = thread.get("turns", [])
    if not turns or turns[-1].get("status") != "completed":
        return None
    if any(t.get("itemsView", "full") != "full" for t in turns[-5:]):
        return None
    latest = turns[-1]
    stamp = latest.get("completedAt") or latest.get("startedAt")
    if type(stamp) not in (float, int) or stamp <= 0:
        return None
    context = archive_context(thread)
    if context is None:
        return None
    encoded = json.dumps({"turns": turns[-5:]}, sort_keys=True, ensure_ascii=False)
    return stamp, hashlib.sha256(encoded.encode()).hexdigest(), context


def protected(thread, tid, cfg, root, current_id=None):
    if tid in cfg["protected_ids"] or (current_id and tid == current_id):
        return True
    if thread.get("ephemeral") or thread.get("parentThreadId") or thread.get("is_subagent"):
        return True
    if thread.get("pinned") or thread.get("starred") or thread.get("conversationGroupId"):
        return True
    if thread.get("status", {}).get("type") not in ("idle", "notLoaded"):
        return True
    return bool(read_json(state_path(root, tid)).get("locked"))


def eligible(classification, age, cfg):
    return (
        (classification == "completed" and age >= cfg["completed_days"] * DAY)
        or (classification == "no_pending" and age >= cfg["inactive_days"] * DAY)
    )


def classify(binary, root, config, context, *, before_model=None, timeout_seconds=None):
    scope = current_scope()
    if scope is not None:
        scope.deferred_start = True
    timeout = config["model_timeout_seconds"]
    if timeout_seconds is not None:
        timeout = min(timeout, timeout_seconds)
    min_window = MIN_MODEL_WINDOW_SECONDS if config["model_timeout_seconds"] >= MIN_MODEL_WINDOW_SECONDS else 0
    config = {**config, "model_timeout_seconds": timeout}
    deadline = time.monotonic() + config["model_timeout_seconds"]
    with worker_slot(root, config["max_parallel_workers"], config["model_timeout_seconds"]) as acquired:
        remaining = deadline - time.monotonic()
        if not acquired or remaining <= 0:
            raise BackendError("模型并发已满，保留话题")
        return generate_json(
            binary,
            {**config, "model_timeout_seconds": remaining},
            context,
            ROOT / "prompts/archiving.md",
            SCHEMA,
            before_model=before_model,
            min_remaining_seconds=min_window,
        )


def scan(
    backend,
    root,
    classifier=None,
    max_evaluations=10,
    *,
    scheduled=False,
    current_id=None,
    budget_seconds=DEFAULT_BUDGET_SECONDS,
    min_model_window_seconds=MIN_MODEL_WINDOW_SECONDS,
):
    deadline = time.monotonic() + budget_seconds
    now = time.time()
    cfg = policy(root)
    if scheduled and not cfg["enabled"]:
        return {"status": "disabled", "enabled": False, "counts": {}, "candidates": []}

    def ensure_scan_active():
        fresh = policy(root)
        if (scheduled or cfg["enabled"]) and not fresh["enabled"] or fresh.get("pause_revision") != cfg.get("pause_revision"):
            raise ModelSkipped("disabled")

    stopped = False
    counts, candidates = Counter(), []
    with thread_lock(root / "archive", "scan") as acquired:
        if not acquired:
            return {"status": "busy"}
        for meta in backend.list_threads(archived=False):
            if time.monotonic() >= deadline:
                counts["budget_exhausted"] += 1
                break
            try:
                ensure_scan_active()
            except ModelSkipped:
                stopped = True
                break
            tid = valid_id(meta["id"])
            counts["listed"] += 1
            state = read_json(record_path(root, tid))
            if state.get("archived_at") or state.get("protected"):
                counts["terminal_or_protected"] += 1
                continue
            if protected(meta, tid, cfg, root, current_id=current_id):
                counts["protected"] += 1
                continue
            try:
                thread = backend.read(tid)
                if protected(thread, tid, cfg, root, current_id=current_id):
                    counts["protected"] += 1
                    continue
                info = activity(thread)
                if info is None:
                    counts["unknown_activity"] += 1
                    continue
                stamp, fingerprint, context = info
                age = now - stamp
                if age < cfg["completed_days"] * DAY:
                    counts["recent"] += 1
                    continue
                if state.get("fingerprint") == fingerprint:
                    counts["cached"] += 1
                    if state.get("context_version") != CONTEXT_VERSION:
                        counts["legacy_kept"] += 1
                        continue
                else:
                    if classifier is None or counts["model_attempts"] >= max_evaluations:
                        counts["awaiting_evaluation"] += 1
                        continue
                    if deadline - time.monotonic() < min_model_window_seconds:
                        counts["budget_exhausted"] += 1
                        break
                    ensure_scan_active()

                    def before_model():
                        ensure_scan_active()
                        if deadline - time.monotonic() < min_model_window_seconds:
                            raise ModelSkipped("budget_exhausted")
                        if backend.is_archived(tid):
                            raise ModelSkipped("archived")
                        fresh = backend.read(tid)
                        fresh_info = activity(fresh)
                        fresh_cfg = policy(root)
                        if (
                            protected(fresh, tid, fresh_cfg, root, current_id=current_id)
                            or not fresh_info
                            or fresh_info[1] != fingerprint
                        ):
                            raise ModelSkipped("stale")
                        ensure_scan_active()

                    state = {
                        "fingerprint": fingerprint,
                        "context_version": CONTEXT_VERSION,
                        "classification": "uncertain",
                        "reason": "评估未完成，自动保留；需要时可显式重新评估",
                        "evaluated_at": now,
                    }
                    started = False

                    def mark_started():
                        nonlocal started
                        if started:
                            return
                        started = True
                        atomic_json(record_path(root, tid), state)
                        counts["model_attempts"] += 1

                    with usage_scope(root, "archiving", tid, on_begin=mark_started) as accounting:
                        try:
                            result, usage = classifier(
                                context,
                                before_model=before_model,
                                timeout_seconds=max(0, deadline - time.monotonic()),
                            )
                        except ModelSkipped:
                            raise
                        except BaseException:
                            if not accounting.deferred_start:
                                mark_started()
                            raise
                        if not accounting.deferred_start:
                            mark_started()
                        ensure_scan_active()
                        if (
                            not isinstance(result, dict)
                            or set(result) != {"classification", "reason"}
                            or result["classification"] not in SCHEMA["properties"]["classification"]["enum"]
                            or not isinstance(result["reason"], str)
                        ):
                            raise ValueError("归档评估输出无效")
                        fresh = backend.read(tid)
                        fresh_info = activity(fresh)
                        fresh_cfg = policy(root)
                        latest_record = read_json(record_path(root, tid))
                        if (
                            latest_record.get("protected")
                            or latest_record.get("archived_at")
                            or protected(fresh, tid, fresh_cfg, root, current_id=current_id)
                            or not fresh_info
                            or fresh_info[1] != fingerprint
                            or backend.is_archived(tid)
                        ):
                            accounting.outcome = "stale"
                            counts["stale"] += 1
                            continue
                        classification = result["classification"]
                        state.update(classification=classification, reason=CLASSIFICATION_REASONS[classification], usage=usage)
                        atomic_json(record_path(root, tid), state)
                        accounting.outcome = "evaluated"
                if eligible(state.get("classification"), age, cfg):
                    candidates.append({
                        "id": tid,
                        "title": thread.get("name") or "",
                        "fingerprint": fingerprint,
                        "idle_days": int(age / DAY),
                        "reason": CLASSIFICATION_REASONS[state["classification"]],
                    })
                else:
                    counts["kept"] += 1
            except ModelSkipped as exc:
                if exc.status == "disabled":
                    stopped = True
                    break
                counts[exc.status] += 1
                if exc.status == "budget_exhausted":
                    break
            except (BackendError, ValueError, OSError):
                counts["errors"] += 1
        report = {
            "status": "disabled" if stopped else "preview",
            "created_at": now,
            "enabled": policy(root)["enabled"],
            "counts": dict(counts),
            "candidates": [] if stopped else candidates,
        }
        atomic_json(root / "archive/preview.json", report)
        return report


def check(backend, root, tid, current_id=None):
    tid = valid_id(tid)
    now, cfg = time.time(), policy(root)
    if not cfg["enabled"]:
        return {"status": "disabled"}
    state = read_json(record_path(root, tid))
    if state.get("archived_at") or state.get("protected") or backend.is_archived(tid):
        return {"status": "protected_or_archived"}
    thread = backend.read(tid)
    info = activity(thread)
    if protected(thread, tid, cfg, root, current_id=current_id) or info is None:
        return {"status": "protected"}
    stamp, fingerprint, _ = info
    if (
        state.get("context_version") != CONTEXT_VERSION
        or fingerprint != state.get("fingerprint")
        or not eligible(state.get("classification"), now - stamp, cfg)
    ):
        return {"status": "not_eligible"}
    return {"status": "ready_to_archive", "id": tid, "title": thread.get("name") or ""}


def apply_archive(backend, root, tid, current_id=None):
    tid = valid_id(tid)
    with thread_lock(root / "archive", "scan") as acquired:
        if not acquired:
            raise ValueError("归档扫描正在运行，稍后再归档")
        with thread_lock(root, tid) as thread_acquired:
            if not thread_acquired:
                raise ValueError("该话题正在命名或加锁，稍后再归档")
            verdict = check(backend, root, tid, current_id=current_id)
            if verdict["status"] != "ready_to_archive":
                return verdict
            backend.set_archived(tid, True)
            if not backend.is_archived(tid):
                raise ValueError("归档写入后核验未生效")
            path = record_path(root, tid)
            state = read_json(path)
            state.setdefault("archived_at", time.time())
            atomic_json(path, state)
    return {"status": "archived", "id": tid, "title": verdict.get("title", "")}


def main():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Antigravity 闲置话题归档预览、复核与执行")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("scan")
    p.add_argument("--live", action="store_true", help="允许独立模型评估新候选，消耗额度")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--budget-seconds", type=int, default=DEFAULT_BUDGET_SECONDS)
    p.add_argument("--scheduled", action="store_true")
    p.add_argument("--current-id", default=os.environ.get("ANTIGRAVITY_CONVERSATION_ID"))
    for name in ("check", "archive", "protect", "release"):
        p = sub.add_parser(name)
        p.add_argument("thread_id")
    for name in ("enable", "pause", "status"):
        sub.add_parser(name)
    args = parser.parse_args()
    root = data_dir()
    current_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    try:
        if args.command in ("enable", "pause", "status"):
            cfg = policy(root)
            if args.command != "status":
                cfg["enabled"] = args.command == "enable"
                if args.command == "pause":
                    cfg["pause_revision"] = time.time_ns()
                atomic_json(root / "archive/config.json", cfg)
            result = {"config": cfg, "data_dir": str(root / "archive")}
        elif args.command in ("protect", "release"):
            path = record_path(root, args.thread_id)
            with thread_lock(root / "archive", "scan") as acquired:
                if not acquired:
                    raise ValueError("归档扫描正在运行，稍后再试")
                state = read_json(path)
                if args.command == "protect":
                    state["protected"] = True
                else:
                    state = {}
                atomic_json(path, state)
            result = {"status": args.command}
        elif args.command == "scan" and args.scheduled and not policy(root)["enabled"]:
            result = {"status": "disabled", "enabled": False, "counts": {}, "candidates": []}
        else:
            if args.command == "scan":
                if not 0 <= args.limit <= 20:
                    raise ValueError("单次模型评估数量必须在 0～20 之间")
                if not 1 <= args.budget_seconds <= 600:
                    raise ValueError("扫描时间预算必须在 1～600 秒之间")
            config = load_config(root)
            binary = find_agy(config["agy_bin"])
            with AgyBackend(allow_pbtxt_fallback=False) as backend:
                if args.command == "scan":
                    fn = (lambda context, **kw: classify(binary, root, config, context, **kw)) if args.live else None
                    result = scan(
                        backend, root, fn, args.limit,
                        scheduled=args.scheduled,
                        current_id=args.current_id,
                        budget_seconds=args.budget_seconds,
                    )
                elif args.command == "check":
                    result = check(backend, root, args.thread_id, current_id=current_id)
                else:
                    result = apply_archive(backend, root, args.thread_id, current_id=current_id)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (BackendError, ValueError, OSError) as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
