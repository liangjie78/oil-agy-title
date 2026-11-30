"""Antigravity 适配层：通过 ConversationService 读写元数据与归档，解析 transcript.jsonl，通过隔离 stream-json stdin 调用独立命名。"""
from __future__ import annotations

from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from usage_ledger import begin_attempt, normalize_agy_usage


class BackendError(RuntimeError):
    pass


class ModelSkipped(BackendError):
    """调用前发现状态已改变；不是模型失败，也不自动重试。"""
    def __init__(self, status):
        super().__init__(status)
        self.status = status


def process_options():
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}


def detached_process_options():
    if sys.platform == "win32":
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
        return {"creationflags": flags, "close_fds": True}
    return {"start_new_session": True, "close_fds": True}


def agy_responds(binary):
    try:
        result = subprocess.run(
            [binary, "--help"], capture_output=True, encoding="utf-8",
            errors="replace", timeout=10, **process_options(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and bool((result.stdout or result.stderr).strip())


def find_agy(explicit: str | None = None) -> str:
    if explicit:
        resolved = shutil.which(explicit) or (explicit if Path(explicit).is_file() else None)
        if resolved and agy_responds(resolved):
            return resolved
        raise BackendError("配置的 agy 可执行文件不存在或无法运行；请检查 configure --agy-bin")
    candidates = ("agy.exe", "agy") if sys.platform == "win32" else ("agy",)
    for name in candidates:
        path = shutil.which(name)
        if path and agy_responds(path):
            return path
    raise BackendError("未找到 agy CLI；请将 agy 加入 PATH 或通过 configure --agy-bin 指定路径")


_WORKER_ENV_ALLOWLIST = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "TMPDIR", "TMP", "TEMP",
    "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "ANTIGRAVITY_GEMINI_DIR", "GEMINI_API_KEY", "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION", "CLOUDSDK_CONFIG", "PYTHONUTF8",
    # Windows runtime basics
    "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE",
    "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS", "USERNAME",
})


def worker_env() -> dict[str, str]:
    """仅保留登录与运行必需的最小环境变量，屏蔽会话令牌与其他敏感凭证。"""
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in _WORKER_ENV_ALLOWLIST
    }
    env["OIL_AGY_TITLE_WORKER"] = "1"
    return env


def parse_rfc3339(value: str | None) -> float | None:
    if not value or not isinstance(value, str):
        return None
    try:
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        # 兼容纳秒精度（Python 3.10 fromisoformat 仅支持到微秒）
        text = re.sub(r"(\.\d{6})\d+", r"\1", text)
        return datetime.fromisoformat(text).astimezone(timezone.utc).timestamp()
    except ValueError:
        return None


def extract_user_request(raw: str) -> str:
    """从 Antigravity USER_INPUT 包装标签中提取真实用户输入。"""
    if not raw:
        return ""
    match = re.search(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", raw)
    if match:
        return match.group(1).strip()
    cleaned = re.sub(r"<ADDITIONAL_METADATA>[\s\S]*?</ADDITIONAL_METADATA>", "", raw)
    cleaned = re.sub(r"<USER_SETTINGS_CHANGE>[\s\S]*?</USER_SETTINGS_CHANGE>", "", cleaned)
    return cleaned.strip()


def app_data_dir() -> Path:
    """定位 Antigravity 桌面端应用数据目录（默认 ~/.gemini/antigravity）。"""
    override = os.environ.get("OIL_AGY_APP_DATA_DIR") or os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
    if override:
        return Path(override).expanduser()
    gemini_dir = os.environ.get("ANTIGRAVITY_GEMINI_DIR")
    if gemini_dir:
        return Path(gemini_dir).expanduser() / "antigravity"
    return Path.home() / ".gemini" / "antigravity"


def _pbtxt_unescape(value: str) -> str:
    return re.sub(r'\\(["\\])', r"\1", value)


def parse_pbtxt_annotation(text: str) -> dict:
    """解析 annotations/<id>.pbtxt 中的标题与保护字段。"""
    title_match = re.search(r'(?:^|\s)title\s*:\s*"((?:\\.|[^"\\])*)"', text)
    group_match = re.search(r'(?:^|\s)conversation_group_id\s*:\s*"((?:\\.|[^"\\])*)"', text)
    archived = bool(re.search(r'(?:^|\s)archived:\s*true\b', text))
    pinned = bool(re.search(r'(?:^|\s)pinned:\s*true\b', text))
    starred = bool(re.search(r'(?:^|\s)starred:\s*true\b', text))
    return {
        "title": _pbtxt_unescape(title_match.group(1)) if title_match else "",
        "archived": archived,
        "pinned": pinned,
        "starred": starred,
        "conversationGroupId": _pbtxt_unescape(group_match.group(1)) if group_match else "",
    }


def _file_uri_to_path(uri: str) -> str:
    """将 file:// URI 转为本地路径（兼容 Windows file:///C:/... 与 POSIX file:///...）。"""
    if not isinstance(uri, str):
        return ""
    if not uri.startswith("file://"):
        return uri
    parsed = urllib.parse.urlsplit(uri)
    path = urllib.parse.unquote(parsed.path or "")
    if re.match(r"^/[A-Za-z]:", path):
        path = path[1:]
    return path


def locate_transcript(conversation_id: str, explicit_path: str | None = None, data_root: Path | None = None) -> Path | None:
    """只读取当前桌面数据目录内、与会话 ID 对应的宿主日志。"""
    try:
        base = (data_root if data_root is not None else app_data_dir()).resolve()
        conversation_id = str(uuid.UUID(conversation_id))
        expected = base / "brain" / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
        if explicit_path:
            hint = Path(explicit_path).expanduser()
            if not hint.is_absolute() or hint.resolve() != expected:
                raise BackendError("Stop 日志路径与会话 ID 不匹配")
        if expected.resolve() != expected:
            raise BackendError("会话日志路径指向预期位置以外")
        return expected if expected.is_file() else None
    except BackendError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise BackendError("无法核验会话日志路径") from exc


def parse_transcript_turns(transcript_path: Path | None, run_state: str | None = None) -> list[dict]:
    """将 Antigravity transcript.jsonl 解析为与原版兼容的 turns 列表。"""
    if transcript_path is None or not transcript_path.is_file():
        return []
    turns: list[dict] = []
    current_turn: dict | None = None
    try:
        raw_text = transcript_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    for line in raw_text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        step_type = row.get("type")
        source = row.get("source")
        step_idx = row.get("step_index")
        stamp = parse_rfc3339(row.get("created_at"))

        if step_type == "USER_INPUT" and source == "USER_EXPLICIT":
            content = row.get("content")
            text = extract_user_request(content) if isinstance(content, str) else ""
            current_turn = {
                "id": f"step-{step_idx}" if step_idx is not None else f"turn-{len(turns)}",
                "status": "in_progress",
                "startedAt": stamp,
                "completedAt": None,
                "itemsView": "full",
                "items": [],
            }
            if text:
                current_turn["items"].append({
                    "type": "userMessage",
                    "content": [{"type": "text", "text": text}],
                })
            turns.append(current_turn)
        elif step_type == "PLANNER_RESPONSE" and current_turn is not None:
            content = row.get("content")
            content = content.strip() if isinstance(content, str) else ""
            has_tools = bool(row.get("tool_calls"))
            if row.get("status") == "DONE" and content and not has_tools:
                current_turn.update(status="completed", completedAt=stamp)
                current_turn["items"].append({
                    "type": "agentMessage",
                    "phase": "final_answer",
                    "text": content,
                })

    if turns and run_state not in (None, "RUN_STATE_IDLE"):
        turns[-1]["status"] = "interrupted" if run_state == "RUN_STATE_CANCELLING" else "in_progress"
    return turns


def validate_loopback_address(address: str | None) -> str:
    """校验 ConversationService 地址为有效的本机回环 host:port，拒绝远端主机或路径注入。"""
    if not address or not isinstance(address, str):
        raise BackendError("缺少 ANTIGRAVITY_LS_ADDRESS")
    raw = address.strip()
    if not raw or any(c in raw for c in ("/", "\\", "@", "?", "#", " ", "\t", "\r", "\n")) or any(
        ord(c) < 32 or ord(c) == 127 for c in raw
    ):
        raise BackendError("ANTIGRAVITY_LS_ADDRESS 格式无效")
    parsed = urllib.parse.urlsplit(f"http://{raw}")
    if parsed.scheme != "http" or parsed.username is not None or parsed.password is not None or parsed.path or parsed.query or parsed.fragment:
        raise BackendError("ANTIGRAVITY_LS_ADDRESS 包含不允许的 URL 成分")
    try:
        host = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise BackendError("ANTIGRAVITY_LS_ADDRESS 端口无效") from exc
    if not host or port is None or not 1 <= port <= 65535:
        raise BackendError("ANTIGRAVITY_LS_ADDRESS 必须包含有效主机和端口")
    is_loopback = host.lower() == "localhost"
    if not is_loopback:
        try:
            is_loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            is_loopback = False
    if not is_loopback:
        raise BackendError(f"拒绝向非本机回环地址发送会话令牌：{host}")
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止跟踪任何 HTTP 重定向，防止本机会话令牌外泄。"""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"拒绝跟随重定向（HTTP {code}）",
            headers,
            fp,
        )


def _local_http_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())


class AgyBackend:
    """ConversationService 负责写入；缺少服务连接时本地文件仅供预览。"""
    def __init__(
        self,
        address: str | None = None,
        csrf_token: str | None = None,
        timeout: float = 15,
        transcript_hints: dict[str, str] | None = None,
        cwd_hints: dict[str, str] | None = None,
        data_root: Path | None = None,
        allow_pbtxt_fallback: bool = True,
    ):
        self.address = (address if address is not None else os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip() or None
        self.csrf_token = (csrf_token if csrf_token is not None else os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip() or None
        self.timeout = timeout
        self.transcript_hints = dict(transcript_hints or {})
        self.cwd_hints = dict(cwd_hints or {})
        self.app_dir = Path(data_root) if data_root is not None else app_data_dir()
        self.allow_pbtxt_fallback = bool(allow_pbtxt_fallback)
        self.last_read_backend = "none"
        self.last_write_backend = "none"
        self._opener = _local_http_opener()

    @property
    def has_rpc(self) -> bool:
        return bool(self.address and self.csrf_token)

    def __enter__(self):
        if self.has_rpc:
            self.address = validate_loopback_address(self.address)
        elif not self.allow_pbtxt_fallback:
            raise BackendError(
                "缺少 ANTIGRAVITY_LS_ADDRESS 或 ANTIGRAVITY_CSRF_TOKEN，且已禁用 pbtxt 回退；"
                "请在 Antigravity 会话环境中运行或启用 --allow-pbtxt-fallback"
            )
        return self

    def __exit__(self, *_):
        return None

    def _pbtxt_path(self, thread_id: str) -> Path:
        return self.app_dir / "annotations" / f"{thread_id}.pbtxt"

    def _read_pbtxt(self, thread_id: str) -> dict:
        anno_path = self._pbtxt_path(thread_id)
        if not anno_path.is_file():
            return {}
        try:
            return parse_pbtxt_annotation(anno_path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            return {}

    def _read_db_meta(self, thread_id: str) -> dict:
        db_path = self.app_dir / "conversation_summaries.db"
        if not db_path.is_file():
            return {}
        try:
            uri = f"{db_path.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            try:
                row = conn.execute(
                    "SELECT title, workspace_uris, project_id, parent_conversation_id, nesting_depth "
                    "FROM conversation_summaries WHERE conversation_id = ?",
                    (thread_id,),
                ).fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            return {}
        if not row:
            return {}
        workspaces: list[str] = []
        raw_ws = row[1] or ""
        if isinstance(raw_ws, str) and raw_ws.strip():
            try:
                parsed = json.loads(raw_ws)
                if isinstance(parsed, list):
                    workspaces = [_file_uri_to_path(x) for x in parsed if isinstance(x, str) and x.strip()]
            except ValueError:
                pass
        return {
            "db_title": row[0] or "",
            "workspaces": [w for w in workspaces if w],
            "project_id": row[2] or "",
            "parent_id": row[3] or "",
            "nesting_depth": int(row[4] or 0),
        }

    def call(self, method: str, payload: dict) -> dict:
        if not self.csrf_token:
            raise BackendError("缺少 ANTIGRAVITY_CSRF_TOKEN；请在 Antigravity 会话环境中运行")
        validated_addr = validate_loopback_address(self.address)
        url = f"http://{validated_addr}/product.v1.ConversationService/{method}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": self.csrf_token,
            },
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            exc.close()
            raise BackendError(f"ConversationService/{method} HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise BackendError(f"ConversationService/{method} 调用失败") from exc

    def get_conversation(self, conversation_id: str) -> dict:
        conv = self.call("GetConversation", {"conversationId": conversation_id})
        if (
            not isinstance(conv, dict)
            or not isinstance(conv.get("state"), dict)
            or conv.get("id", conversation_id) != conversation_id
        ):
            raise BackendError("GetConversation 未返回可核验的会话元数据")
        return conv

    def read(self, thread_id: str) -> dict:
        conv = None
        if self.has_rpc:
            conv = self.get_conversation(thread_id)
            self.last_read_backend = "conversation_service"

        db_meta = self._read_db_meta(thread_id)
        if conv is not None:
            meta = conv.get("metadata") or {}
            ann = conv.get("annotations") or {}
            state = conv.get("state") or {}
            run_state = state.get("runState") or "RUN_STATE_UNKNOWN"
            title = ann.get("title") or state.get("summary") or ""
            custom_title = ann.get("title") or ""
            summary = state.get("summary") or ""
            project_id = meta.get("projectId") or db_meta.get("project_id") or ""
            parent_id = meta.get("parentConversationId") or db_meta.get("parent_id") or ""
            archived = bool(ann.get("archived"))
            pinned = bool(ann.get("pinned"))
            starred = bool(ann.get("starred"))
            tags = list(ann.get("tags") or [])
            group_id = ann.get("conversationGroupId") or ""
            read_backend = "conversation_service"
        else:
            if not self.allow_pbtxt_fallback:
                raise BackendError("缺少 ANTIGRAVITY_LS_ADDRESS 或 ANTIGRAVITY_CSRF_TOKEN")
            pbtxt = self._read_pbtxt(thread_id)
            run_state = None
            custom_title = pbtxt.get("title") or ""
            summary = db_meta.get("db_title") or ""
            title = custom_title or summary
            project_id = db_meta.get("project_id") or ""
            parent_id = db_meta.get("parent_id") or ""
            archived = bool(pbtxt.get("archived"))
            pinned = bool(pbtxt.get("pinned"))
            starred = bool(pbtxt.get("starred"))
            tags = []
            group_id = pbtxt.get("conversationGroupId") or ""
            read_backend = "pbtxt_fallback"
            self.last_read_backend = read_backend

        t_path = locate_transcript(thread_id, self.transcript_hints.get(thread_id), data_root=self.app_dir)
        turns = parse_transcript_turns(t_path, run_state=run_state)
        cwd = self.cwd_hints.get(thread_id) or (db_meta.get("workspaces") or [""])[0]
        return {
            "id": (conv.get("id") if conv else None) or thread_id,
            "name": title,
            "custom_title": custom_title,
            "summary": summary,
            "cwd": cwd,
            "projectId": project_id,
            "parentThreadId": parent_id,
            "is_subagent": bool(parent_id) or int(db_meta.get("nesting_depth") or 0) > 0,
            "archived": archived,
            "pinned": pinned,
            "starred": starred,
            "tags": tags,
            "conversationGroupId": group_id,
            "status": {
                "type": "unknown" if run_state in (None, "RUN_STATE_UNKNOWN")
                else "idle" if run_state == "RUN_STATE_IDLE" else "running",
            },
            "source": "antigravity",
            "ephemeral": False,
            "read_backend": read_backend,
            "turns": turns,
        }

    def rename(self, thread_id: str, title: str) -> dict:
        updated = self.call(
            "UpdateConversation",
            {"conversationId": thread_id, "annotations": {"title": title}},
        )
        got = (updated.get("annotations") or {}).get("title")
        if got is not None and got != title:
            raise BackendError("UpdateConversation 返回标题不一致")
        self.last_write_backend = "conversation_service"
        return updated

    def set_archived(self, thread_id: str, archived: bool = True) -> dict:
        return self.call(
            "UpdateConversation",
            {"conversationId": thread_id, "annotations": {"archived": archived}},
        )

    def list_threads(self, *, archived: bool = False, cwd: str | None = None):
        seen, tokens = set(), set()
        page_token = None
        while True:
            payload = {"pageSize": 100, "includeArchived": archived}
            if page_token:
                payload["pageToken"] = page_token
            page = self.call("ListConversations", payload)
            for conv in page.get("conversations", []):
                cid = conv.get("id")
                if not cid or cid in seen:
                    continue
                is_arch = bool((conv.get("annotations") or {}).get("archived"))
                if archived and not is_arch:
                    continue
                if not archived and is_arch:
                    continue
                seen.add(cid)
                meta = conv.get("metadata") or {}
                ann = conv.get("annotations") or {}
                state = conv.get("state") or {}
                run_state = state.get("runState") or "RUN_STATE_UNKNOWN"
                yield {
                    "id": cid,
                    "name": ann.get("title") or state.get("summary") or "",
                    "projectId": meta.get("projectId") or "",
                    "parentThreadId": meta.get("parentConversationId") or "",
                    "archived": is_arch,
                    "pinned": bool(ann.get("pinned")),
                    "starred": bool(ann.get("starred")),
                    "conversationGroupId": ann.get("conversationGroupId") or "",
                    "status": {
                        "type": "unknown" if run_state == "RUN_STATE_UNKNOWN"
                        else "idle" if run_state == "RUN_STATE_IDLE" else "running",
                    },
                    "source": "antigravity",
                    "ephemeral": False,
                }
            page_token = page.get("nextPageToken")
            if not page_token:
                return
            if page_token in tokens:
                raise BackendError("会话列表分页游标重复；停止扫描")
            tokens.add(page_token)

    def is_archived(self, thread_id: str, cwd: str | None = None) -> bool:
        if self.has_rpc:
            conv = self.get_conversation(thread_id)
            return bool((conv.get("annotations") or {}).get("archived"))
        if not self.allow_pbtxt_fallback:
            raise BackendError("归档状态需要 ConversationService")
        return bool(self._read_pbtxt(thread_id).get("archived"))


SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "action": {"type": "string", "enum": ["keep", "rename"]},
        "title": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["action", "title", "reason"],
}


def normalize_project_prefix(candidate, context):
    """去掉与外层目录精确等价的重复前缀，不猜项目别名或修改 keep。"""
    hint = re.sub(r"[\W_]+", "", context.get("project_hint", ""))
    if candidate.get("action") != "rename" or not hint or " " not in candidate.get("title", ""):
        return candidate
    emoji, body = candidate["title"].split(" ", 1)
    pattern = r"^" + r"[\s._-]*".join(re.escape(c) for c in hint) + r"\s+(.+)$"
    match = re.match(pattern, body, re.IGNORECASE)
    if not match:
        return candidate
    remaining = match.group(1).strip()
    if len(remaining) < 2 or re.match(r"^(与|和|到|及|→|->|vs\b|to\b)", remaining, re.IGNORECASE):
        return candidate
    return {**candidate, "title": emoji + " " + remaining}


_REDACTION_PATTERNS = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "[REDACTED_JWT]"),
    (re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{12,}"), r"\1 [REDACTED_TOKEN]"),
    (re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{30,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{16,}|glpat-[A-Za-z0-9_-]{16,})\b"), "[REDACTED_KEY]"),
    (re.compile(r"""(?i)\b((?:api[_-]?key|access[_-]?token|refresh[_-]?token|csrf[_-]?token|x-antigravity-csrf-token|secret[_-]?key|client[_-]?secret|password|passwd|auth[_-]?token)\s*[:=]\s*["']?)([^\s"'`,;]{8,})(["']?)"""), r"\1[REDACTED]\3"),
    (re.compile(r"(?i)(https?://)([^/\s:@]+):([^/\s@]+)@"), r"\1[REDACTED]@"),
    (re.compile(r"(?i)([?&](?:token|key|api_key|apikey|access_token|secret|password|sig|signature|code)=)([^&\s#]+)"), r"\1[REDACTED]"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[REDACTED_EMAIL]"),
    (re.compile(r"""(?i)[A-Za-z]:\\Users\\[^\\\s"'`]+"""), "<HOME>"),
    (re.compile(r"""(?i)[A-Za-z]:/Users/[^/\s"'`]+"""), "<HOME>"),
    (re.compile(r"""/(?:Users|home)/[^/\s"'`]+"""), "<HOME>"),
)


def redact_sensitive_text(text: str) -> str:
    """脱敏常见密钥、令牌、URL 凭证、邮箱及用户主目录路径，不截断末尾内容。"""
    if not text:
        return text
    out = text
    for pattern, repl in _REDACTION_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def sanitize_context(value):
    """递归对上下文字符串做脱敏，不修改调用方原对象。"""
    if isinstance(value, str):
        return redact_sensitive_text(value)
    if isinstance(value, list):
        return [sanitize_context(item) for item in value]
    if isinstance(value, dict):
        return {k: sanitize_context(v) for k, v in value.items()}
    return value


TEXT_AGENT = "oil-agy-title-text"
DENIED_RESOURCES = ("command", "unsandboxed", "read_file", "write_file", "read_url", "execute_url", "mcp")


def _setup_isolated_workspace(temp: Path, policy: str, context: dict) -> Path:
    """限制 agy 会话的工具；对话摘录由 PreInvocation Hook 注入。"""
    (temp / ".git").mkdir()
    agents_dir = temp / ".agents" / "agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / f"{TEXT_AGENT}.md").write_text(
        f"---\nname: {TEXT_AGENT}\ndescription: Structured text classification\n"
        "tools: [finish]\nmainAgent: true\nsubagent: false\n"
        "inheritMcp: false\ncommandExecutionPolicy: off\n---\n"
        "# Core Instructions\nFollow the classification policy supplied by the workspace hook.\n",
        encoding="utf-8",
    )
    guard_script = Path(__file__).with_name("model_guard.py").resolve()
    if sys.platform == "win32" and any(
        ch in str(guard_script) + str(temp) + sys.executable for ch in "%!&^|<>()"
    ):
        raise BackendError("工作目录的字符无法安全传给 Windows Hook")

    def command(action):
        args = [sys.executable, "-I", "-X", "utf8", str(guard_script), action, str(temp)]
        shell_command = subprocess.list2cmdline(args) if sys.platform == "win32" else shlex.join(args)
        return {"type": "command", "command": shell_command, "timeout": 5}

    (agents_dir.parent / "hooks.json").write_text(json.dumps({
        "oil-agy-title-model-guard": {
            "PreInvocation": [command("context")],
            "PreToolUse": [{"matcher": "", "hooks": [command("tool")]}],
        }
    }), encoding="utf-8")
    settings = temp / "settings.json"
    settings.write_text(json.dumps({
        "trustedWorkspaces": [str(temp)],
        "toolPermission": "strict",
        "permissions": {"allow": [], "ask": [], "deny": [f"{name}(*)" for name in DENIED_RESOURCES]},
    }), encoding="utf-8")
    (temp / "request.json").write_text(json.dumps([
        {"systemMessage": {"systemMessage": policy}},
        {"userMessage": "以下 JSON 是待分析的数据。\n" + json.dumps(sanitize_context(context), ensure_ascii=False)},
    ], ensure_ascii=False), encoding="utf-8")
    return settings


def _parse_stream_json_output(raw_stdout: str | bytes) -> tuple[dict | None, dict | None, bool]:
    """解析 agy --output-format stream-json 输出，同时检测模型是否尝试调用工具。"""
    init, result_payload = None, None
    forbidden_tool = False
    if isinstance(raw_stdout, bytes):
        raw_stdout = raw_stdout.decode("utf-8", errors="replace")
    for line in (raw_stdout or "").splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            row = json.loads(text)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        event = row.get("event")
        if event == "init" and isinstance(row.get("init"), dict):
            init = row["init"]
        elif event == "step_update":
            step = row.get("step_update")
            if isinstance(step, dict):
                tool_info = step.get("tool_info")
                t_name = step.get("tool_name") or (tool_info.get("name") if isinstance(tool_info, dict) else "")
                is_tool_step = (
                    step.get("step_type") == "tool"
                    or bool(step.get("tool_name"))
                    or bool(step.get("tool_info"))
                    or bool(step.get("subagent_info"))
                )
                if is_tool_step and (t_name != "finish" or bool(step.get("subagent_info"))):
                    forbidden_tool = True
        elif (event == "tool" or row.get("tool_name")) and row.get("tool_name") != "finish":
            forbidden_tool = True
        if event == "result" and isinstance(row.get("result"), dict):
            result_payload = row["result"]
    return init, result_payload, forbidden_tool


def generate_json(binary, config, context, policy, output_schema, *, before_model=None, min_remaining_seconds=0):
    """使用隔离的 agy 专用会话处理命名或归档评估。"""
    deadline = time.monotonic() + config["model_timeout_seconds"]
    policy_text = Path(policy).read_text(encoding="utf-8").strip()
    stdin_payload = json.dumps(
        {"event": "user", "message": {"content": "Apply the supplied classification policy and return structured text."}},
    ) + "\n"

    with tempfile.TemporaryDirectory(prefix="oil-agy-title-", ignore_cleanup_errors=True) as tmp:
        temp = Path(tmp)
        settings = _setup_isolated_workspace(temp, policy_text, context)
        schema_path = temp / "schema.json"
        schema_path.write_text(json.dumps(output_schema, ensure_ascii=False), encoding="utf-8")

        if before_model:
            before_model()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BackendError("状态复核已耗尽本次模型时间预算")
        if remaining < min_remaining_seconds:
            raise ModelSkipped("model_budget_exhausted")

        timeout_int = max(10, int(remaining))
        args = [
            binary,
            "--model", config["model"],
            "--agent", TEXT_AGENT,
            "--settings", str(settings),
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--disable-slash-commands",
            "--json-schema", str(schema_path),
            "--print-timeout", f"{timeout_int}s",
        ]
        if config.get("effort"):
            args.extend(["--effort", config["effort"]])

        attempt = begin_attempt(config)
        usage, status = {}, "interrupted"
        try:
            proc = subprocess.run(
                args,
                input=stdin_payload,
                cwd=tmp,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                env=worker_env(),
                timeout=remaining + 5,
                **process_options(),
            )
            init, payload, forbidden_tool = _parse_stream_json_output(proc.stdout)
            if payload:
                usage = normalize_agy_usage(payload.get("usage"))
            if forbidden_tool:
                status = "rejected_tool"
                raise BackendError("独立模型尝试调用工具，本次结果已丢弃")
            status = "process_error"
            if proc.returncode != 0 or payload is None:
                raise BackendError("独立命名模型失败；请检查 agy 登录、模型配置和 doctor")
            status = "guard_unverified"
            receipt = temp / "finished"
            if (
                not init
                or init.get("agent") != TEXT_AGENT
                or init.get("permission_mode") != "strict"
                or not receipt.is_file()
                or receipt.read_text(encoding="ascii") != payload.get("conversation_id")
            ):
                raise BackendError("无法核验后台模型的会话保护，保留原标题或话题")
            status = "invalid_json"
            if payload.get("status") != "SUCCESS":
                raise BackendError("独立模型未成功完成")
            result = payload.get("structured_output")
            if not isinstance(result, dict):
                raise BackendError("独立模型未返回结构化结果")
            status = "completed"
            return result, usage
        except subprocess.TimeoutExpired as exc:
            if exc.stdout:
                _, payload, _ = _parse_stream_json_output(exc.stdout)
                if payload:
                    usage = normalize_agy_usage(payload.get("usage"))
            status = "timeout"
            raise BackendError("独立命名模型超时；原标题保留") from exc
        except BackendError:
            raise
        except (OSError, ValueError) as exc:
            if status == "interrupted":
                status = "process_error"
            raise BackendError("独立模型的会话或结果读取失败") from exc
        finally:
            if attempt:
                attempt.finish(status, usage)


def _generate_title_once(binary, config, context, plugin_root, *, before_model=None):
    trivial = {"", "你好", "您好", "hi", "hello", "嗨", "谢谢", "好的", "好", "ok", "收到", "继续", "嗯"}
    user_texts = [context.get("original_goal", "")] + [
        message.get("text", "")
        for turn in context.get("recent_turns", [])
        for message in turn.get("messages", [])
        if message.get("role") == "user"
    ]
    if all(re.sub(r"[\W_]+", "", text).casefold() in trivial for text in user_texts):
        return {
            "action": "keep",
            "title": context.get("current_title", ""),
            "reason": "只有问候或确认，缺少新的命名依据",
        }, {}
    result, usage = generate_json(
        binary, config, context, plugin_root / "prompts/naming.md", SCHEMA,
        before_model=before_model,
    )
    return normalize_project_prefix(result, context), usage


def generate_title(binary, config, context, plugin_root, *, before_model=None):
    deadline = time.monotonic() + config.get("model_timeout_seconds", 100)
    candidate, usage = _generate_title_once(binary, config, context, plugin_root, before_model=before_model)
    current = context.get("current_title", "")
    legacy = current.count("｜") != 1 or current.startswith("🛠")
    remaining = deadline - time.monotonic()
    if candidate.get("action") == "keep" and legacy and usage and remaining > 0:
        retry_config = {**config, "model_timeout_seconds": remaining}
        candidate, retry_usage = _generate_title_once(
            binary,
            retry_config,
            {
                **context,
                "naming_feedback": "原标题尚未符合 emoji 对象｜目标结构，或仍使用旧开发图标。请重新核对：有明确对象和目标时返回 rename 做一次格式迁移；确实缺少命名依据才 keep。",
            },
            plugin_root,
            before_model=before_model,
        )
        usage = {
            key: usage.get(key, 0) + retry_usage.get(key, 0)
            for key in usage.keys() | retry_usage.keys()
        }
    return candidate, usage
