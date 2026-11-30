"""oil-agy-title 单元测试：覆盖 transcript 解析、命名保护、Hook 防重入、归档策略与用量映射。"""
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import agy_adapter as adapter
import archive_policy as arch
import oil_agy_title as title
import usage_ledger as ledger

ID = "12345678-1234-1234-1234-123456789012"
ID2 = "12345678-1234-1234-1234-123456789099"


def sample_thread():
    return {
        "id": ID,
        "name": "讨论事情",
        "cwd": "d:/workspace/demo",
        "projectId": "proj-1",
        "parentThreadId": "",
        "archived": False,
        "pinned": False,
        "starred": False,
        "conversationGroupId": "",
        "status": {"type": "idle"},
        "source": "antigravity",
        "ephemeral": False,
        "turns": [
            {
                "id": "step-0",
                "status": "completed",
                "startedAt": time.time() - 20 * 86400,
                "completedAt": time.time() - 20 * 86400,
                "itemsView": "full",
                "items": [
                    {"type": "userMessage", "content": [{"type": "text", "text": "请为产品设计视频讲解大纲"}]},
                    {"type": "agentMessage", "phase": "final_answer", "text": "视频大纲已整理完成"},
                ],
            }
        ],
    }


class FakeBackend:
    def __init__(self, thread=None):
        self.threads = {ID: copy.deepcopy(thread or sample_thread())}
        self.writes = []
        self.archived_calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def is_archived(self, thread_id, cwd=None):
        return bool(self.threads[thread_id].get("archived"))

    def read(self, thread_id):
        return copy.deepcopy(self.threads[thread_id])

    def rename(self, thread_id, text):
        self.writes.append((thread_id, text))
        self.threads[thread_id]["name"] = text

    def set_archived(self, thread_id, archived=True):
        self.archived_calls.append((thread_id, archived))
        self.threads[thread_id]["archived"] = archived

    def list_threads(self, *, archived=False, cwd=None):
        for t in self.threads.values():
            if bool(t.get("archived")) == archived:
                yield copy.deepcopy(t)


def proposal(_):
    return {"action": "rename", "title": "🎬 产品视频｜讲解大纲", "reason": "主要目标已明确"}, {"input_tokens": 120, "output_tokens": 20}


class OilAgyTitleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.backend = FakeBackend()
        self.config = title.DEFAULTS.copy()

    def tearDown(self):
        self.tmp.cleanup()

    def test_parse_transcript_jsonl(self):
        t_file = self.root / "transcript.jsonl"
        rows = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-11-30T09:37:08Z",
                "content": "<USER_REQUEST>\n帮我修复邮箱验证码过期问题\n</USER_REQUEST>\n<ADDITIONAL_METADATA>ignored</ADDITIONAL_METADATA>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-11-30T09:37:15Z",
                "tool_calls": [{"name": "read_file"}],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-11-30T09:37:20Z",
                "content": "已修复邮箱验证码过期校验。",
            },
        ]
        t_file.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
        turns = adapter.parse_transcript_turns(t_file, run_state="RUN_STATE_IDLE")
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["id"], "step-0")
        self.assertEqual(turns[0]["status"], "completed")
        self.assertEqual(len(turns[0]["items"]), 2)
        self.assertEqual(turns[0]["items"][0]["content"][0]["text"], "帮我修复邮箱验证码过期问题")
        self.assertEqual(turns[0]["items"][1]["text"], "已修复邮箱验证码过期校验。")

        t_file.write_text(json.dumps(rows[0]), encoding="utf-8")
        pending = adapter.parse_transcript_turns(t_file, run_state="RUN_STATE_IDLE")
        self.assertEqual(pending[0]["status"], "in_progress")
        self.assertIsNone(pending[0]["completedAt"])

    def test_stop_rename_rechecks_status_after_model_without_transcript_change(self):
        def reply(context):
            self.backend.threads[ID]["status"]["type"] = "running"
            return proposal(context)

        result = title.process_thread(self.backend, reply, ID, self.root, self.config, apply=True, wait_settled=True)
        self.assertEqual(result["status"], "stale_result")
        self.assertEqual(self.backend.writes, [])

    def test_transcript_hint_must_match_desktop_session(self):
        expected = self.root / "brain" / ID / ".system_generated" / "logs" / "transcript.jsonl"
        expected.parent.mkdir(parents=True)
        expected.touch()
        self.assertEqual(adapter.locate_transcript(ID, str(expected), self.root), expected.resolve())
        with self.assertRaises(adapter.BackendError):
            adapter.locate_transcript(ID2, str(expected), self.root)

    def test_apply_uses_live_service_and_verifies_new_title(self):
        transcript = self.root / "brain" / ID / ".system_generated" / "logs" / "transcript.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("\n".join(json.dumps(step) for step in (
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "step_index": 1, "content": "整理产品视频大纲"},
            {"type": "PLANNER_RESPONSE", "status": "DONE", "step_index": 2, "content": "已整理大纲"},
        )), encoding="utf-8")
        conv = {
            "id": ID, "state": {"runState": "RUN_STATE_IDLE"},
            "annotations": {"title": "原标题", "pinned": True},
        }
        with adapter.AgyBackend(address="127.0.0.1:9999", csrf_token="test", data_root=self.root) as backend:
            def simulate_call(method, request):
                self.assertEqual(request["conversationId"], ID)
                if method == "UpdateConversation":
                    self.assertEqual(set(request["annotations"]), {"title"})
                    conv["annotations"].update(request["annotations"])
                else:
                    self.assertEqual(method, "GetConversation")
                return copy.deepcopy(conv)

            with mock.patch.object(backend, "call", side_effect=simulate_call):
                result = title.process_thread(
                    backend, proposal, ID, self.root / "plugin_data", self.config, apply=True, wait_settled=True,
                )
        self.assertEqual(result["status"], "renamed")
        self.assertEqual(result["verification"], "metadata_verified")
        self.assertEqual(result["write_backend"], "conversation_service")
        self.assertEqual(conv["annotations"], {"title": result["title"], "pinned": True})
        self.assertFalse((self.root / "annotations").exists())

    def test_naming_omits_assistant_text_and_free_form_audit_fields(self):
        context = title.snapshot(sample_thread(), self.config)["context"]
        self.assertEqual({m["role"] for t in context["recent_turns"] for m in t["messages"]}, {"user"})
        sensitive = "仅测试使用的私人备注"
        result = title.process_thread(
            self.backend, lambda ctx: ({**proposal(ctx)[0], "reason": sensitive}, {}),
            ID, self.root, self.config, apply=True,
        )
        self.assertEqual(result["status"], "renamed")
        log = (self.root / "logs" / f"{ID}.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(sensitive, log)
        self.assertNotIn(result["title"], log)

    def test_preview_and_apply_multilingual(self):
        res = title.process_thread(self.backend, proposal, ID, self.root, self.config, apply=False)
        self.assertEqual(res["status"], "preview")
        self.assertEqual(self.backend.writes, [])

        for new_title in (
            "🧩 Email verification｜Fix expiry",
            "🎨 ログイン画面｜余白調整",
            "🧩 邮箱验证码｜过期修复",
        ):
            self.backend.threads[ID]["name"] = "待整理"
            title.state_path(self.root, ID).unlink(missing_ok=True)
            out = title.process_thread(
                self.backend,
                lambda _: ({"action": "rename", "title": new_title, "reason": "语言迁移"}, {}),
                ID,
                self.root,
                self.config,
                apply=True,
            )
            self.assertEqual(out["status"], "renamed")
            self.assertEqual(self.backend.read(ID)["name"], new_title)

    def test_manual_title_locks_thread(self):
        out = title.process_thread(self.backend, proposal, ID, self.root, self.config, apply=True)
        self.assertEqual(out["status"], "renamed")
        self.backend.threads[ID]["name"] = "我手动改的标题"
        out2 = title.process_thread(
            self.backend,
            lambda _: self.fail("手动改名后不应再调用模型"),
            ID,
            self.root,
            self.config,
            apply=True,
        )
        self.assertEqual(out2["status"], "manual_title")
        self.assertTrue(title.read_json(title.state_path(self.root, ID))["locked"])

    def test_confirmation_only_skips_model(self):
        out = title.process_thread(self.backend, proposal, ID, self.root, self.config, apply=True)
        self.assertEqual(out["status"], "renamed")
        self.backend.threads[ID]["turns"].append({
            "id": "step-5",
            "status": "completed",
            "itemsView": "full",
            "items": [{"type": "userMessage", "content": [{"type": "text", "text": "好的！"}]}],
        })
        out2 = title.process_thread(
            self.backend,
            lambda _: self.fail("纯确认不应调用模型"),
            ID,
            self.root,
            self.config,
            apply=True,
        )
        self.assertEqual(out2["status"], "kept")
        self.assertEqual(out2.get("skip_reason"), "confirmation_only")

    def test_hook_contract_and_recursion_guard(self):
        script = str(ROOT / "scripts/oil_agy_title.py")
        env = os.environ.copy()
        env["OIL_AGY_TITLE_DATA"] = str(self.root)
        env["OIL_AGY_TITLE_WORKER"] = "1"
        stop_event = {"hookEventName": "Stop", "conversationId": ID, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}
        payload = json.dumps(stop_event)
        proc = subprocess.run([sys.executable, "-X", "utf8", script, "hook"], input=payload, capture_output=True, text=True, encoding="utf-8", env=env)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "{}")
        self.assertFalse((self.root / "hook-queue").exists())

        # continuationActive=True 也不应派生 worker
        env.pop("OIL_AGY_TITLE_WORKER", None)
        payload2 = json.dumps({**stop_event, "continuationActive": True})
        proc2 = subprocess.run([sys.executable, "-X", "utf8", script, "hook"], input=payload2, capture_output=True, text=True, encoding="utf-8", env=env)
        self.assertEqual(proc2.returncode, 0)
        self.assertEqual(proc2.stdout.strip(), "{}")
        self.assertFalse((self.root / "hook-queue").exists())

    def test_usage_normalization(self):
        norm = ledger.normalize_agy_usage({
            "input_tokens": 1000,
            "cache_read_tokens": 600,
            "output_tokens": 50,
            "thinking_tokens": 12,
        })
        self.assertEqual(norm, {
            "input_tokens": 1000,
            "cached_input_tokens": 600,
            "output_tokens": 50,
            "reasoning_output_tokens": 12,
        })

    def test_archive_protection_and_apply(self):
        # 置顶会话应被保护
        self.backend.threads[ID]["pinned"] = True
        rep = arch.scan(self.backend, self.root, classifier=lambda ctx, **kw: ({"classification": "completed", "reason": "已完成"}, {}))
        self.assertEqual(rep["candidates"], [])
        self.assertEqual(rep["counts"].get("protected"), 1)

        # 取消置顶后可评估出候选并归档
        self.backend.threads[ID]["pinned"] = False
        rep2 = arch.scan(self.backend, self.root, classifier=lambda ctx, **kw: ({"classification": "completed", "reason": "已完成"}, {}))
        self.assertEqual(len(rep2["candidates"]), 1)
        # 未启用归档开关时拒绝执行
        self.assertEqual(arch.apply_archive(self.backend, self.root, ID)["status"], "disabled")
        # 启用开关后执行归档并核验
        title.atomic_json(self.root / "archive/config.json", {**arch.POLICY, "enabled": True})
        res = arch.apply_archive(self.backend, self.root, ID)
        self.assertEqual(res["status"], "archived")
        self.assertTrue(self.backend.is_archived(ID))

    def test_worker_env_allowlist_strips_tokens_and_secrets(self):
        fake_env = {
            "PATH": "C:\\Windows\\System32",
            "SYSTEMROOT": "C:\\Windows",
            "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:4242",
            "ANTIGRAVITY_CSRF_TOKEN": "secret-csrf-token",
            "ANTIGRAVITY_CONVERSATION_ID": ID,
            "ANTIGRAVITY_PROJECT_ID": "proj-1",
            "AWS_SECRET_ACCESS_KEY": "aws-secret",
            "GITHUB_TOKEN": "ghp_1234567890abcdefghij123456",
        }
        with mock.patch.dict(os.environ, fake_env, clear=True):
            env = adapter.worker_env()
        self.assertEqual(env.get("OIL_AGY_TITLE_WORKER"), "1")
        self.assertEqual(env.get("PATH"), "C:\\Windows\\System32")
        for forbidden in (
            "ANTIGRAVITY_LS_ADDRESS",
            "ANTIGRAVITY_CSRF_TOKEN",
            "ANTIGRAVITY_CONVERSATION_ID",
            "ANTIGRAVITY_PROJECT_ID",
            "AWS_SECRET_ACCESS_KEY",
            "GITHUB_TOKEN",
        ):
            self.assertNotIn(forbidden, env)

    def test_generate_json_requires_scoped_session_and_hook_receipt(self):
        policy_path = self.root / "policy.md"
        policy_path.write_text("只返回 JSON。", encoding="utf-8")
        secret_ctx = {
            "current_title": "待整理",
            "original_goal": (
                "排查 sk-testsecret1234567890abcdef 和 Bearer mysecrettokenvalue123 "
                "用户 alice@example.com 路径 C:\\Users\\Alice\\secret\\app.py"
            ),
            "recent_turns": [],
        }
        captured = {}
        real_run = subprocess.run

        def fake_run(args, **kwargs):
            captured["args"] = list(args)
            captured["input"] = kwargs.get("input", "")
            captured["env"] = dict(kwargs.get("env") or {})
            cwd = Path(kwargs["cwd"])
            captured["has_git"] = (cwd / ".git").is_dir()
            captured["hooks"] = json.loads((cwd / ".agents" / "hooks.json").read_text(encoding="utf-8"))
            captured["settings"] = json.loads((cwd / "settings.json").read_text(encoding="utf-8"))
            captured["agent"] = (cwd / ".agents" / "agents" / f"{adapter.TEXT_AGENT}.md").read_text(
                encoding="utf-8"
            )

            def run_hook(action, event):
                guard = ROOT / "scripts/model_guard.py"
                proc = real_run(
                    [sys.executable, "-I", "-X", "utf8", str(guard), action, str(cwd)],
                    input=json.dumps({"conversationId": ID2, **event}),
                    capture_output=True, text=True, encoding="utf-8", check=True,
                )
                return json.loads(proc.stdout)

            captured["denied_before_context"] = run_hook("tool", {"toolCall": {"name": "finish"}})
            captured["injection"] = run_hook("context", {})
            self.assertFalse((cwd / "request.json").exists())
            captured["deny_out"] = run_hook("tool", {"toolCall": {"name": "view_file"}})
            captured["allow_finish_out"] = run_hook("tool", {"toolCall": {"name": "finish"}})
            stdout = "\n".join([
                json.dumps({
                    "event": "init", "conversation_id": ID2,
                    "init": {"agent": adapter.TEXT_AGENT, "permission_mode": "strict"},
                }),
                json.dumps({
                    "event": "result",
                    "result": {
                        "conversation_id": ID2,
                        "status": "SUCCESS",
                        "structured_output": {"action": "rename", "title": "🧩 密钥校验｜脱敏排查", "reason": "明确排查目标"},
                        "usage": {"input_tokens": 50, "output_tokens": 10},
                    },
                }),
            ]) + "\n"
            return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")

        with mock.patch.dict(
            os.environ,
            {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:9999", "ANTIGRAVITY_CSRF_TOKEN": "tok-xyz"},
            clear=False,
        ), mock.patch.object(adapter.subprocess, "run", side_effect=fake_run), mock.patch.object(
            adapter.AgyBackend, "call"
        ) as host_call:
            result, usage = adapter.generate_json(
                "agy", self.config, secret_ctx, policy_path, adapter.SCHEMA
            )

        host_call.assert_not_called()

        self.assertEqual(result["title"], "🧩 密钥校验｜脱敏排查")
        self.assertEqual(usage["input_tokens"], 50)
        self.assertNotIn("-p", captured["args"])
        self.assertNotIn("--print", captured["args"])
        self.assertIn("--input-format", captured["args"])
        self.assertIn("stream-json", captured["args"])
        self.assertIn("--output-format", captured["args"])
        cmd_str = " ".join(captured["args"])
        self.assertNotIn("sk-testsecret1234567890abcdef", cmd_str)
        self.assertNotIn("alice@example.com", cmd_str)
        self.assertNotIn("排查", captured["input"])
        injected_text = captured["injection"]["injectSteps"][1]["userMessage"]
        self.assertNotIn("mysecrettokenvalue123", injected_text)
        self.assertNotIn("sk-testsecret1234567890abcdef", injected_text)
        self.assertNotIn("alice@example.com", injected_text)
        self.assertIn("<HOME>", injected_text)
        self.assertTrue(captured["has_git"])
        configured = captured["hooks"]["oil-agy-title-model-guard"]
        self.assertIn("PreInvocation", configured)
        self.assertEqual(configured["PreToolUse"][0]["matcher"], "")
        self.assertIn(str(ROOT / "scripts/model_guard.py"), configured["PreToolUse"][0]["hooks"][0]["command"])
        self.assertIn("tools: [finish]", captured["agent"])
        self.assertIn("mcp(*)", captured["settings"]["permissions"]["deny"])
        self.assertEqual(captured["settings"]["toolPermission"], "strict")
        self.assertEqual(captured["denied_before_context"]["decision"], "deny")
        self.assertEqual(captured["deny_out"]["decision"], "deny")
        self.assertEqual(captured["allow_finish_out"]["decision"], "allow")
        self.assertNotIn("ANTIGRAVITY_CSRF_TOKEN", captured["env"])

    def test_generate_json_discards_unattested_result(self):
        policy = self.root / "policy.md"
        policy.write_text("测试", encoding="utf-8")
        stdout = "\n".join(json.dumps(event) for event in (
            {"event": "init", "init": {"agent": adapter.TEXT_AGENT, "permission_mode": "strict"}},
            {"event": "result", "result": {"status": "SUCCESS", "conversation_id": ID2,
                                         "structured_output": proposal(None)[0]}},
        ))
        with mock.patch.object(adapter.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout, "")):
            with self.assertRaisesRegex(adapter.BackendError, "无法核验后台模型"):
                adapter.generate_json("agy", self.config, {"original_goal": "测试"}, policy, adapter.SCHEMA)

    def test_generate_json_rejects_tool_calls(self):
        policy_path = self.root / "policy.md"
        policy_path.write_text("只返回 JSON。", encoding="utf-8")

        def fake_run(args, **kwargs):
            stdout = "\n".join([
                json.dumps({
                    "event": "step_update",
                    "step_update": {"step_type": "tool", "tool_name": "run_command"},
                }),
                json.dumps({
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "structured_output": {"action": "keep", "title": "", "reason": "尝试调用工具"},
                        "usage": {"input_tokens": 30, "output_tokens": 5},
                    },
                }),
            ]) + "\n"
            return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")

        with ledger.usage_scope(self.root, "naming", ID):
            with mock.patch.object(adapter.subprocess, "run", side_effect=fake_run):
                with self.assertRaises(adapter.BackendError):
                    adapter.generate_json(
                        "agy", self.config, {"original_goal": "测试"}, policy_path, adapter.SCHEMA
                    )
        records = list((self.root / "usage").glob("*/*.json"))
        self.assertEqual(len(records), 1)
        row = json.loads(records[0].read_text(encoding="utf-8"))
        self.assertEqual(row["status"], "rejected_tool")

    def test_conversation_service_loopback_validation_no_proxy_no_redirect(self):
        self.assertEqual(adapter.validate_loopback_address("127.0.0.1:8080"), "127.0.0.1:8080")
        self.assertEqual(adapter.validate_loopback_address("localhost:8080"), "localhost:8080")
        self.assertEqual(adapter.validate_loopback_address("[::1]:8080"), "[::1]:8080")
        for bad in (
            "",
            "example.com:8080",
            "192.168.1.5:8080",
            "127.0.0.1@evil.com:8080",
            "127.0.0.1:8080/path",
            "127.0.0.1",
        ):
            with self.assertRaises(adapter.BackendError):
                adapter.validate_loopback_address(bad)

        mode = {"redirect": False}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                if mode["redirect"]:
                    self.send_response(302)
                    self.send_header("Location", "http://example.com/steal")
                    self.end_headers()
                    return
                body = json.dumps({"ok": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}):
                with adapter.AgyBackend(address=f"127.0.0.1:{port}", csrf_token="tok-local") as backend:
                    self.assertEqual(backend.call("GetConversation", {"conversationId": ID}), {"ok": True})
                    mode["redirect"] = True
                    with self.assertRaises(adapter.BackendError):
                        backend.call("GetConversation", {"conversationId": ID})
        finally:
            server.shutdown()
            server.server_close()

    def test_hook_official_stop_payload_without_hook_event_name_and_minimal_queue(self):
        transcript_path = self.root / "brain" / ID / ".system_generated" / "logs" / "transcript.jsonl"
        official_payload = {
            "executionNum": 1,
            "terminationReason": "model_stop",
            "error": "",
            "fullyIdle": True,
            "conversationId": ID,
            "workspacePaths": ["d:/workspace/demo"],
            "transcriptPath": str(transcript_path),
            "artifactDirectoryPath": "d:/tmp/artifacts",
            "modelName": "gemini-4-hydrogen-low",
            "lastUserInput": "这是用户的敏感输入原文 sk-secret",
        }
        self.assertTrue(title.should_handle_stop_event(official_payload))
        self.assertFalse(title.should_handle_stop_event({**official_payload, "terminationReason": "error"}))
        self.assertFalse(title.should_handle_stop_event({**official_payload, "error": "boom"}))
        self.assertFalse(title.should_handle_stop_event({**official_payload, "hookEventName": "PreToolUse"}))
        self.assertFalse(title.should_handle_stop_event({**official_payload, "fullyIdle": False}))
        self.assertFalse(title.should_handle_stop_event({**official_payload, "terminationReason": "max_steps_exceeded"}))

        with mock.patch.object(title.subprocess, "Popen"), mock.patch.object(title, "app_data_dir", return_value=self.root):
            title.spawn_hook_worker(self.root, official_payload)
        queued = list((self.root / "hook-queue").glob("*.json"))
        self.assertEqual(len(queued), 1)
        stored = json.loads(queued[0].read_text(encoding="utf-8"))
        self.assertEqual(
            stored,
            {"conversationId": ID, "transcriptPath": str(transcript_path), "cwd": "d:/workspace/demo"},
        )
        self.assertNotIn("lastUserInput", stored)
        queued[0].unlink()

        with mock.patch.object(
            title.subprocess, "Popen", side_effect=OSError("spawn failed")
        ), mock.patch.object(title, "app_data_dir", return_value=self.root):
            with self.assertRaises(OSError):
                title.spawn_hook_worker(self.root, official_payload)
        self.assertEqual(list((self.root / "hook-queue").glob("*.json")), [])

        script = str(ROOT / "scripts/oil_agy_title.py")
        env = os.environ.copy()
        env["OIL_AGY_TITLE_DATA"] = str(self.root)
        env["OIL_AGY_TITLE_WORKER"] = "1"
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", script, "hook"],
            input=json.dumps(official_payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "{}")

    def test_apply_archive_rechecks_after_acquiring_lock(self):
        title.atomic_json(self.root / "archive/config.json", {**arch.POLICY, "enabled": True})
        title.atomic_json(
            arch.record_path(self.root, ID),
            {
                "fingerprint": arch.activity(self.backend.read(ID))[1],
                "context_version": arch.CONTEXT_VERSION,
                "classification": "completed",
                "reason": "已完成",
            },
        )
        with title.thread_lock(self.root / "archive", "scan") as held:
            self.assertTrue(held)
            with self.assertRaises(ValueError):
                arch.apply_archive(self.backend, self.root, ID)
        self.assertEqual(self.backend.archived_calls, [])

        orig_read = self.backend.read
        lock_status_during_check = []

        def checked_read(tid):
            with title.thread_lock(self.root / "archive", "scan") as inner:
                lock_status_during_check.append(inner)
            return orig_read(tid)

        self.backend.read = checked_read
        res = arch.apply_archive(self.backend, self.root, ID)
        self.assertEqual(res["status"], "archived")
        self.assertTrue(lock_status_during_check)
        self.assertFalse(any(lock_status_during_check))

        # 保护标记先于锁内 check 生效时，不会执行 set_archived
        self.backend.threads[ID]["archived"] = False
        self.backend.archived_calls.clear()
        title.atomic_json(arch.record_path(self.root, ID), {"protected": True})
        res_prot = arch.apply_archive(self.backend, self.root, ID)
        self.assertEqual(res_prot["status"], "protected_or_archived")
        self.assertEqual(self.backend.archived_calls, [])

    def test_pbtxt_parse_for_read_only_preview(self):
        raw = 'title: "Old \\"Title\\""  pinned:true  last_user_view_time:{seconds:1796051312  nanos:332000000}'
        parsed = adapter.parse_pbtxt_annotation(raw)
        self.assertEqual(parsed["title"], 'Old "Title"')
        self.assertTrue(parsed["pinned"])
        self.assertFalse(parsed["archived"])

    def test_pbtxt_and_sqlite_are_read_only_without_rpc_or_after_rpc_failure(self):
        import sqlite3

        app_dir = self.root / "antigravity"
        ann_dir = app_dir / "annotations"
        ann_dir.mkdir(parents=True, exist_ok=True)
        pbtxt_file = ann_dir / f"{ID}.pbtxt"
        pbtxt_file.write_text(
            'title:"Initial Title"  last_user_view_time:{seconds:123  nanos:456}',
            encoding="utf-8",
        )
        t_dir = app_dir / "brain" / ID / ".system_generated" / "logs"
        t_dir.mkdir(parents=True, exist_ok=True)
        (t_dir / "transcript.jsonl").write_text(
            json.dumps({
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-11-30T15:00:00Z",
                "content": "<USER_REQUEST>\n帮我给油猴插件实现双通道写回\n</USER_REQUEST>",
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        db_path = app_dir / "conversation_summaries.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE conversation_summaries ("
            "conversation_id TEXT PRIMARY KEY, title TEXT, workspace_uris TEXT, "
            "project_id TEXT, parent_conversation_id TEXT, nesting_depth INTEGER)"
        )
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
            (ID, "Initial Title", json.dumps(["file:///D:/work/demo-app"]), "proj-demo", "", 0),
        )
        conn.commit()
        conn.close()

        clean_env = {
            k: v for k, v in os.environ.items()
            if k not in ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN")
        }
        with mock.patch.dict(os.environ, clean_env, clear=True):
            with adapter.AgyBackend(data_root=app_dir, allow_pbtxt_fallback=True) as backend:
                self.assertFalse(backend.has_rpc)
                conv = backend.read(ID)
                self.assertEqual(conv["read_backend"], "pbtxt_fallback")
                self.assertEqual(conv["name"], "Initial Title")
                self.assertEqual(conv["projectId"], "proj-demo")
                self.assertEqual(conv["cwd"], "D:/work/demo-app")
                self.assertFalse(conv["is_subagent"])

                generator = mock.Mock(return_value=proposal(None))
                out = title.process_thread(
                    backend,
                    generator,
                    ID,
                    self.root / "data",
                    self.config,
                    apply=True,
                )
                self.assertEqual(out["status"], "write_requires_live_service")
                generator.assert_not_called()
                self.assertEqual(title.process_thread(
                    backend, generator, ID, self.root / "data", self.config
                )["status"], "preview")

            with adapter.AgyBackend(address="127.0.0.1:9999", csrf_token="test", data_root=app_dir) as backend:
                with mock.patch.object(backend, "call", side_effect=adapter.BackendError("service error")):
                    with self.assertRaises(adapter.BackendError):
                        backend.read(ID)
                    with self.assertRaises(adapter.BackendError):
                        backend.rename(ID, proposal(None)[0]["title"])
                self.assertEqual(adapter.parse_pbtxt_annotation(pbtxt_file.read_text(encoding="utf-8"))["title"], "Initial Title")

            # 禁用回退时应明确报错
            with self.assertRaises(adapter.BackendError):
                with adapter.AgyBackend(data_root=app_dir, allow_pbtxt_fallback=False):
                    pass

    def test_data_dir_unifies_with_plugin_data_and_filters_cli_stop_event(self):
        clean_env = {
            k: v for k, v in os.environ.items()
            if k not in ("OIL_AGY_TITLE_DATA", "PLUGIN_DATA", "OIL_AGY_APP_DATA_DIR", "ANTIGRAVITY_APP_DATA_DIR", "ANTIGRAVITY_GEMINI_DIR")
        }
        with mock.patch.dict(os.environ, clean_env, clear=True):
            expected = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "oil-agy-title"
            self.assertEqual(title.data_dir(), expected)

        cli_event = {
            "conversationId": ID,
            "transcriptPath": "C:/Users/Administrator/.gemini/antigravity-cli/brain/x/transcript.jsonl",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
        }
        desktop_event = {
            "conversationId": ID,
            "transcriptPath": "C:/Users/Administrator/.gemini/antigravity/brain/x/transcript.jsonl",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
        }
        self.assertFalse(title.should_handle_stop_event(cli_event))
        self.assertTrue(title.should_handle_stop_event(desktop_event))


if __name__ == "__main__":
    unittest.main()
