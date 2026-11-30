"""oil-agy-title 单元测试：覆盖 transcript 解析、命名保护、Hook 防重入、归档策略与用量映射。"""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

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
        payload = json.dumps({"hookEventName": "Stop", "conversationId": ID, "terminationReason": "NO_TOOL_CALL"})
        proc = subprocess.run([sys.executable, "-X", "utf8", script, "hook"], input=payload, capture_output=True, text=True, encoding="utf-8", env=env)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "{}")
        self.assertFalse((self.root / "hook-queue").exists())

        # continuationActive=True 也不应派生 worker
        env.pop("OIL_AGY_TITLE_WORKER", None)
        payload2 = json.dumps({"hookEventName": "Stop", "conversationId": ID, "continuationActive": True})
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


if __name__ == "__main__":
    unittest.main()
