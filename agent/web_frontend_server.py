import json
import os
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from main import Agent


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(BASE_DIR, "web_ui")
DATA_DIR = os.path.join(BASE_DIR, "data")
CONVERSATIONS_DIR = os.path.join(DATA_DIR, "conversations")

# Prefer env var, fallback to your current local default for compatibility.
API_KEY = os.getenv("OPENAI_API_KEY", "sk-pHe5RMlflQtS6mc69FVIdg")
MODEL = os.getenv("OPENAI_MODEL", "qwen3coder")
HOST = os.getenv("WEB_HOST", "127.0.0.1")
PORT = int(os.getenv("WEB_PORT", "7861"))


def _safe_int_env(name: str, default: int, min_v: int, max_v: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except Exception:
        value = default
    return max(min_v, min(value, max_v))


# ---- Unified timeout protocol (frontend + backend) ----
CHAT_REQUEST_TOTAL_TIMEOUT_MS = _safe_int_env(
    "CHAT_REQUEST_TOTAL_TIMEOUT_MS", 180000, 30000, 3600000
)
CHAT_STREAM_IDLE_TIMEOUT_MS = _safe_int_env(
    "CHAT_STREAM_IDLE_TIMEOUT_MS", 90000, 10000, 1800000
)
CHAT_BACKEND_MODEL_TIMEOUT_MS = _safe_int_env(
    "CHAT_BACKEND_MODEL_TIMEOUT_MS",
    max(10000, CHAT_REQUEST_TOTAL_TIMEOUT_MS - 8000),
    5000,
    max(5000, CHAT_REQUEST_TOTAL_TIMEOUT_MS - 1000),
)
if CHAT_BACKEND_MODEL_TIMEOUT_MS >= CHAT_REQUEST_TOTAL_TIMEOUT_MS:
    CHAT_BACKEND_MODEL_TIMEOUT_MS = max(5000, CHAT_REQUEST_TOTAL_TIMEOUT_MS - 1000)

if "AGENT_HTTP_TIMEOUT" not in os.environ:
    os.environ["AGENT_HTTP_TIMEOUT"] = str(max(5, CHAT_BACKEND_MODEL_TIMEOUT_MS / 1000.0))


ERROR_HINTS = {
    "upstream_connection_error": "上游模型连接失败，请检查网络或代理设置。",
    "backend_timeout": "后端模型响应超时，请稍后重试。",
    "frontend_request_timeout": "前端等待总时长超时，已中断请求。",
    "frontend_stream_idle_timeout": "长时间未收到流式输出，已中断请求。",
    "chat_failed": "服务执行失败，请重试。",
}


def _classify_chat_failure(text: str) -> tuple[str, str]:
    msg = str(text or "").strip()
    lower = msg.lower()
    if "connection error" in lower or "api connection error" in lower:
        return "upstream_connection_error", ERROR_HINTS["upstream_connection_error"]
    if "timeout" in lower or "timed out" in lower:
        return "backend_timeout", ERROR_HINTS["backend_timeout"]
    return "chat_failed", ERROR_HINTS["chat_failed"]


def _reply_indicates_upstream_error(reply: str) -> bool:
    lower = str(reply or "").lower()
    return ("connection error" in lower) or ("api connection error" in lower)


def _now_ts() -> int:
    return int(time.time())


def _clip_text(text: str, max_chars: int = 80) -> str:
    value = " ".join(str(text or "").split()).strip()
    if len(value) <= max_chars:
        return value
    return value[:max_chars].rstrip() + "..."


def _build_assistant_meta_from_agent(agent: Agent) -> dict:
    candidate = agent.get_pending_experience_record()
    if not isinstance(candidate, dict):
        return {}
    return {
        "experience": {
            "eligible": True,
            "saved": False,
            "record": candidate,
        }
    }


def _create_agent() -> Agent:
    return Agent(api_key=API_KEY, model=MODEL)


class ConversationStore:
    def __init__(self, conversations_dir: str):
        self.conversations_dir = conversations_dir
        self._lock = threading.RLock()
        self._agents: dict[str, Agent] = {}
        os.makedirs(self.conversations_dir, exist_ok=True)

    def _path(self, conversation_id: str) -> str:
        safe = "".join(ch for ch in str(conversation_id or "") if ch.isalnum() or ch in {"_", "-"})
        if not safe:
            raise ValueError("invalid conversation id")
        return os.path.join(self.conversations_dir, f"{safe}.json")

    def _load_record_unlocked(self, conversation_id: str) -> dict | None:
        path = self._path(conversation_id)
        if not os.path.exists(path) or not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            return None
        return None

    def _save_record_unlocked(self, record: dict) -> dict:
        path = self._path(record["id"])
        tmp_path = path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
        return record

    def _conversation_to_meta(self, record: dict) -> dict:
        messages = record.get("messages", [])
        preview = ""
        if isinstance(messages, list):
            for item in reversed(messages):
                if not isinstance(item, dict):
                    continue
                content = str(item.get("content", "")).strip()
                if content:
                    preview = _clip_text(content, 96)
                    break
        return {
            "id": record.get("id", ""),
            "title": str(record.get("title", "")).strip() or "新对话",
            "title_generated": bool(record.get("title_generated")),
            "persona_name": str(record.get("persona_name", "")).strip() or "xiao_lin_zi",
            "persona_display_name": str(record.get("persona_display_name", "")).strip() or "加载中...",
            "created_at": int(record.get("created_at", 0) or 0),
            "updated_at": int(record.get("updated_at", 0) or 0),
            "message_count": len(messages) if isinstance(messages, list) else 0,
            "preview": preview,
        }

    def list_conversations(self, search: str = "") -> list[dict]:
        with self._lock:
            items = []
            for name in os.listdir(self.conversations_dir):
                if not name.endswith(".json"):
                    continue
                full = os.path.join(self.conversations_dir, name)
                try:
                    with open(full, "r", encoding="utf-8") as f:
                        record = json.load(f)
                except Exception:
                    continue
                if not isinstance(record, dict):
                    continue
                meta = self._conversation_to_meta(record)
                if search:
                    search_lower = search.lower()
                    title = str(meta.get("title", "")).lower()
                    preview = str(meta.get("preview", "")).lower()
                    if search_lower not in title and search_lower not in preview:
                        continue
                items.append(meta)
            items.sort(key=lambda x: (x.get("updated_at", 0), x.get("created_at", 0)), reverse=True)
            return items

    def delete_conversation(self, conversation_id: str) -> bool:
        with self._lock:
            path = self._path(conversation_id)
            if not os.path.exists(path):
                return False
            try:
                os.remove(path)
            except Exception:
                return False
            self._agents.pop(conversation_id, None)
            return True

    def rename_conversation(self, conversation_id: str, new_title: str) -> dict | None:
        with self._lock:
            record = self._load_record_unlocked(conversation_id)
            if not record:
                return None
            record["title"] = str(new_title or "新对话").strip()[:120]
            record["title_generated"] = True
            record["updated_at"] = _now_ts()
            return self._save_record_unlocked(record)

    def create_conversation(self) -> dict:
        with self._lock:
            conversation_id = uuid.uuid4().hex[:16]
            agent = _create_agent()
            now = _now_ts()
            record = {
                "id": conversation_id,
                "title": "新对话",
                "title_generated": False,
                "persona_name": agent.persona_name,
                "persona_display_name": agent.get_current_persona_display_name(),
                "created_at": now,
                "updated_at": now,
                "messages": [],
            }
            self._save_record_unlocked(record)
            self._agents[conversation_id] = agent
            return record

    def get_conversation(self, conversation_id: str) -> dict | None:
        with self._lock:
            return self._load_record_unlocked(conversation_id)

    def get_or_create_conversation(self, conversation_id: str | None = None) -> dict:
        with self._lock:
            if conversation_id:
                record = self._load_record_unlocked(conversation_id)
                if record:
                    return record
            return self.create_conversation()

    def get_agent(self, conversation_id: str) -> tuple[Agent, dict]:
        with self._lock:
            record = self._load_record_unlocked(conversation_id)
            if not record:
                raise KeyError("conversation_not_found")
            agent = self._agents.get(conversation_id)
            if agent is None:
                agent = _create_agent()
                history = []
                for item in record.get("messages", []):
                    if not isinstance(item, dict):
                        continue
                    role = str(item.get("role", "")).strip()
                    content = str(item.get("content", ""))
                    if role in {"user", "assistant"}:
                        history.append({"role": role, "content": content})
                agent.load_session_state(history=history, persona_name=record.get("persona_name"))
                self._agents[conversation_id] = agent
            return agent, record

    def append_exchange(
        self,
        conversation_id: str,
        user_message: str,
        assistant_message: str,
        quote: str = "",
        persona_name: str = "",
        persona_display_name: str = "",
        assistant_meta: dict | None = None,
    ) -> dict:
        with self._lock:
            record = self._load_record_unlocked(conversation_id)
            if not record:
                raise KeyError("conversation_not_found")

            now = _now_ts()
            messages = record.setdefault("messages", [])
            messages.append({
                "id": uuid.uuid4().hex[:12],
                "role": "user",
                "content": str(user_message or ""),
                "quote": str(quote or ""),
                "created_at": now,
            })
            messages.append({
                "id": uuid.uuid4().hex[:12],
                "role": "assistant",
                "content": str(assistant_message or ""),
                "created_at": now,
                "meta": assistant_meta if isinstance(assistant_meta, dict) else {},
            })
            record["updated_at"] = now
            if persona_name:
                record["persona_name"] = persona_name
            if persona_display_name:
                record["persona_display_name"] = persona_display_name

            if (
                not record.get("title_generated")
                and len(messages) >= 2
                and not str(assistant_message or "").startswith("请求失败：")
            ):
                agent = self._agents.get(conversation_id)
                if agent is None:
                    agent, _ = self.get_agent(conversation_id)
                title = agent.summarize_conversation_topic(messages, fallback="新对话")
                record["title"] = title or "新对话"
                record["title_generated"] = True

            self._save_record_unlocked(record)
            return record

    def get_message_experience_candidate(self, conversation_id: str, message_id: str) -> tuple[dict | None, dict | None]:
        with self._lock:
            record = self._load_record_unlocked(conversation_id)
            if not record:
                return None, None
            for item in record.get("messages", []):
                if not isinstance(item, dict):
                    continue
                if str(item.get("id", "")).strip() != str(message_id or "").strip():
                    continue
                meta = item.get("meta", {})
                if not isinstance(meta, dict):
                    return None, item
                experience = meta.get("experience", {})
                if not isinstance(experience, dict):
                    return None, item
                record_data = experience.get("record")
                if not isinstance(record_data, dict):
                    return None, item
                return record_data, item
            return None, None

    def set_message_experience_saved(self, conversation_id: str, message_id: str, saved: bool) -> dict | None:
        with self._lock:
            record = self._load_record_unlocked(conversation_id)
            if not record:
                return None
            changed = False
            for item in record.get("messages", []):
                if not isinstance(item, dict):
                    continue
                if str(item.get("id", "")).strip() != str(message_id or "").strip():
                    continue
                meta = item.setdefault("meta", {})
                if not isinstance(meta, dict):
                    meta = {}
                    item["meta"] = meta
                experience = meta.setdefault("experience", {})
                if not isinstance(experience, dict):
                    experience = {}
                    meta["experience"] = experience
                experience["saved"] = bool(saved)
                experience["saved_at"] = _now_ts() if saved else 0
                changed = True
                break
            if not changed:
                return None
            record["updated_at"] = _now_ts()
            self._save_record_unlocked(record)
            return record

    def reset_conversation(self, conversation_id: str, reset_persona: bool = False) -> dict:
        with self._lock:
            agent, record = self.get_agent(conversation_id)
            persona_display = agent.reset_session(reset_persona=reset_persona)
            record["messages"] = []
            record["title"] = "新对话"
            record["title_generated"] = False
            record["updated_at"] = _now_ts()
            record["persona_name"] = agent.persona_name
            record["persona_display_name"] = persona_display
            self._save_record_unlocked(record)
            return record


STORE = ConversationStore(CONVERSATIONS_DIR)
REFERENCE_AGENT = _create_agent()
AGENT_LOCK = threading.Lock()
TASK_LOCK = threading.Lock()
CHAT_TASKS: dict[str, dict] = {}


def _guess_content_type(path: str) -> str:
    lower = path.lower()
    if lower.endswith(".html"):
        return "text/html; charset=utf-8"
    if lower.endswith(".css"):
        return "text/css; charset=utf-8"
    if lower.endswith(".js"):
        return "application/javascript; charset=utf-8"
    if lower.endswith(".json"):
        return "application/json; charset=utf-8"
    if lower.endswith(".svg"):
        return "image/svg+xml"
    if lower.endswith(".png"):
        return "image/png"
    if lower.endswith(".jpg") or lower.endswith(".jpeg"):
        return "image/jpeg"
    return "application/octet-stream"


def _safe_join_web(path: str) -> str:
    rel = path.lstrip("/")
    if not rel:
        rel = "index.html"
    full = os.path.normpath(os.path.join(WEB_DIR, rel))
    if not full.startswith(os.path.normpath(WEB_DIR)):
        raise ValueError("invalid path")
    return full


def _conversation_id_from_payload(payload: dict) -> str:
    return str(payload.get("conversation_id", "")).strip()


def _conversation_id_from_query(parsed) -> str:
    qs = parse_qs(parsed.query or "")
    return str((qs.get("conversation_id") or qs.get("session_id") or [""])[0]).strip()


def _work_mode_from_payload(payload: dict) -> str:
    mode = str(payload.get("work_mode", "default")).strip().lower()
    return "chat_only" if mode == "chat_only" else "default"


class AppHandler(BaseHTTPRequestHandler):
    def _send_json(self, payload: dict, status: int = 200) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_file(self, file_path: str) -> None:
        if not os.path.exists(file_path) or not os.path.isfile(file_path):
            self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
            return
        with open(file_path, "rb") as f:
            body = f.read()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", _guess_content_type(file_path))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/health":
            conversation_id = _conversation_id_from_query(parsed)
            try:
                if conversation_id:
                    with AGENT_LOCK:
                        agent, _ = STORE.get_agent(conversation_id)
                    persona = agent.get_current_persona_display_name()
                else:
                    persona = REFERENCE_AGENT.get_current_persona_display_name()
                self._send_json({
                    "status": "ok",
                    "persona": persona,
                    "model": MODEL,
                })
            except Exception:
                self._send_json({
                    "status": "ok",
                    "persona": "未知",
                    "model": MODEL,
                })
            return

        if path == "/api/config":
            self._send_json({
                "status": "ok",
                "timeouts": {
                    "request_total_ms": CHAT_REQUEST_TOTAL_TIMEOUT_MS,
                    "stream_idle_ms": CHAT_STREAM_IDLE_TIMEOUT_MS,
                    "backend_model_ms": CHAT_BACKEND_MODEL_TIMEOUT_MS,
                },
                "error_hints": ERROR_HINTS,
            })
            return

        if path == "/api/skills":
            tools = REFERENCE_AGENT.manager.tool_specs or []
            items = []
            for item in tools:
                fn = (item or {}).get("function", {}) if isinstance(item, dict) else {}
                name = str(fn.get("name", "")).strip()
                desc = str(fn.get("description", "")).strip()
                if name:
                    items.append({"name": name, "description": desc})
            self._send_json({"status": "ok", "count": len(items), "items": items})
            return

        if path == "/api/conversations":
            qs = parse_qs(parsed.query or "")
            search = str((qs.get("search") or [""])[0]).strip()
            items = STORE.list_conversations(search=search)
            self._send_json({"status": "ok", "items": items})
            return

        if path.startswith("/api/conversations/"):
            parts = [part for part in path.split("/") if part]
            if len(parts) == 3:
                conversation_id = parts[2]
                record = STORE.get_conversation(conversation_id)
                if not record:
                    self._send_json({"error": "conversation_not_found"}, status=404)
                    return
                self._send_json({
                    "status": "ok",
                    "conversation": {
                        **STORE._conversation_to_meta(record),
                        "messages": record.get("messages", []),
                    },
                })
                return

        if path == "/api/chat/status":
            qs = parse_qs(parsed.query or "")
            task_id = (qs.get("task_id") or [""])[0].strip()
            if not task_id:
                self._send_json({"error": "missing_task_id"}, status=400)
                return
            with TASK_LOCK:
                task = CHAT_TASKS.get(task_id)
                if not task:
                    self._send_json({"error": "task_not_found"}, status=404)
                    return
                payload = {
                    "status": task.get("status", "unknown"),
                    "task_id": task_id,
                    "events": task.get("events", []),
                    "reply": task.get("reply", ""),
                    "partial_reply": task.get("partial_reply", ""),
                    "persona": task.get("persona", ""),
                    "error": task.get("error", ""),
                    "conversation_id": task.get("conversation_id", ""),
                }
            self._send_json(payload)
            return

        if path == "/":
            self._send_file(os.path.join(WEB_DIR, "index.html"))
            return

        try:
            file_path = _safe_join_web(path)
        except ValueError:
            self.send_error(HTTPStatus.BAD_REQUEST, "Bad Request")
            return
        self._send_file(file_path)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json({"error": "invalid_json"}, status=400)
            return

        if path == "/api/conversations":
            record = STORE.create_conversation()
            self._send_json({
                "status": "ok",
                "conversation": {
                    **STORE._conversation_to_meta(record),
                    "messages": record.get("messages", []),
                },
            })
            return

        if path == "/api/chat/stream":
            user_message = str(payload.get("message", "")).strip()
            quoted_text = str(payload.get("quote", "")).strip()
            work_mode = _work_mode_from_payload(payload)
            conversation_id = _conversation_id_from_payload(payload)
            if not user_message:
                self._send_json({"error": "empty_message"}, status=400)
                return

            if not conversation_id:
                conversation_id = STORE.create_conversation()["id"]

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            def push(obj: dict) -> None:
                line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
                self.wfile.write(line)
                self.wfile.flush()

            try:
                push({
                    "type": "event",
                    "stage": "queued",
                    "message": "任务已开始，等待模型响应...",
                    "conversation_id": conversation_id,
                    "work_mode": work_mode,
                })

                def status_callback(event: dict) -> None:
                    if not isinstance(event, dict):
                        return
                    stage = str(event.get("stage", "")).strip()[:40]
                    message = str(event.get("message", "")).strip()
                    if not stage and not message:
                        return
                    if stage == "reply_token":
                        push({"type": "token", "delta": message, "conversation_id": conversation_id})
                    else:
                        push({
                            "type": "event",
                            "stage": stage,
                            "message": message[:300],
                            "conversation_id": conversation_id,
                        })

                with AGENT_LOCK:
                    agent, _ = STORE.get_agent(conversation_id)
                    reply = agent.chat(
                        user_message,
                        status_callback=status_callback,
                        quoted_text=quoted_text,
                        work_mode=work_mode,
                    )
                    persona = agent.get_current_persona_display_name()

                if _reply_indicates_upstream_error(reply):
                    visible_reply = f"请求失败：{ERROR_HINTS['upstream_connection_error']}"
                    STORE.append_exchange(
                        conversation_id,
                        user_message=user_message,
                        assistant_message=visible_reply,
                        quote=quoted_text,
                        persona_name=agent.persona_name,
                        persona_display_name=persona,
                    )
                    push({
                        "type": "error",
                        "error": "upstream_connection_error",
                        "message": ERROR_HINTS["upstream_connection_error"],
                        "detail": reply,
                        "persona": persona,
                        "conversation_id": conversation_id,
                    })
                else:
                    assistant_meta = _build_assistant_meta_from_agent(agent)
                    record = STORE.append_exchange(
                        conversation_id,
                        user_message=user_message,
                        assistant_message=reply or "",
                        quote=quoted_text,
                        persona_name=agent.persona_name,
                        persona_display_name=persona,
                        assistant_meta=assistant_meta,
                    )
                    push({
                        "type": "done",
                        "reply": reply or "",
                        "persona": persona,
                        "conversation_id": conversation_id,
                        "conversation_title": record.get("title", "新对话"),
                        "work_mode": work_mode,
                    })
            except Exception as e:
                try:
                    err_code, err_hint = _classify_chat_failure(str(e))
                    try:
                        with AGENT_LOCK:
                            agent, _ = STORE.get_agent(conversation_id)
                            persona_name = agent.persona_name
                            persona_display = agent.get_current_persona_display_name()
                    except Exception:
                        persona_name = ""
                        persona_display = ""
                    STORE.append_exchange(
                        conversation_id,
                        user_message=user_message,
                        assistant_message=f"请求失败：{err_hint}",
                        quote=quoted_text,
                        persona_name=persona_name,
                        persona_display_name=persona_display,
                    )
                    push({
                        "type": "error",
                        "error": err_code,
                        "message": err_hint,
                        "detail": str(e),
                        "conversation_id": conversation_id,
                    })
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return
            return

        if path == "/api/chat/start":
            user_message = str(payload.get("message", "")).strip()
            quoted_text = str(payload.get("quote", "")).strip()
            work_mode = _work_mode_from_payload(payload)
            conversation_id = _conversation_id_from_payload(payload)
            if not user_message:
                self._send_json({"error": "empty_message"}, status=400)
                return
            if not conversation_id:
                conversation_id = STORE.create_conversation()["id"]

            task_id = uuid.uuid4().hex[:12]
            with TASK_LOCK:
                CHAT_TASKS[task_id] = {
                    "status": "queued",
                    "events": [],
                    "reply": "",
                    "partial_reply": "",
                    "persona": "",
                    "error": "",
                    "conversation_id": conversation_id,
                    "created_at": _now_ts(),
                }

            def _run_chat_task(tid: str, cid: str, text: str, quote: str, mode: str) -> None:
                with TASK_LOCK:
                    if tid in CHAT_TASKS:
                        CHAT_TASKS[tid]["status"] = "running"

                def status_callback(event: dict) -> None:
                    if not isinstance(event, dict):
                        return
                    stage = str(event.get("stage", "")).strip()[:40]
                    message = str(event.get("message", "")).strip()[:300]
                    if not stage and not message:
                        return
                    with TASK_LOCK:
                        if tid in CHAT_TASKS:
                            if stage == "reply_token":
                                CHAT_TASKS[tid]["partial_reply"] = CHAT_TASKS[tid].get("partial_reply", "") + message
                                return
                            CHAT_TASKS[tid]["events"].append({
                                "stage": stage,
                                "message": message,
                                "ts": _now_ts(),
                            })

                try:
                    with AGENT_LOCK:
                        agent, _ = STORE.get_agent(cid)
                        reply = agent.chat(
                            text,
                            status_callback=status_callback,
                            quoted_text=quote,
                            work_mode=mode,
                        )
                        persona = agent.get_current_persona_display_name()
                    if _reply_indicates_upstream_error(reply):
                        visible_reply = f"请求失败：{ERROR_HINTS['upstream_connection_error']}"
                        STORE.append_exchange(
                            cid,
                            user_message=text,
                            assistant_message=visible_reply,
                            quote=quote,
                            persona_name=agent.persona_name,
                            persona_display_name=persona,
                        )
                        with TASK_LOCK:
                            if tid in CHAT_TASKS:
                                CHAT_TASKS[tid]["reply"] = visible_reply
                                CHAT_TASKS[tid]["partial_reply"] = visible_reply
                                CHAT_TASKS[tid]["persona"] = persona
                                CHAT_TASKS[tid]["status"] = "error"
                                CHAT_TASKS[tid]["error"] = "upstream_connection_error"
                    else:
                        assistant_meta = _build_assistant_meta_from_agent(agent)
                        STORE.append_exchange(
                            cid,
                            user_message=text,
                            assistant_message=reply or "",
                            quote=quote,
                            persona_name=agent.persona_name,
                            persona_display_name=persona,
                            assistant_meta=assistant_meta,
                        )
                        with TASK_LOCK:
                            if tid in CHAT_TASKS:
                                CHAT_TASKS[tid]["reply"] = reply or ""
                                CHAT_TASKS[tid]["partial_reply"] = reply or CHAT_TASKS[tid].get("partial_reply", "")
                                CHAT_TASKS[tid]["persona"] = persona
                                CHAT_TASKS[tid]["status"] = "done"
                except Exception as e:
                    err_code, err_hint = _classify_chat_failure(str(e))
                    try:
                        with AGENT_LOCK:
                            agent, _ = STORE.get_agent(cid)
                            persona_name = agent.persona_name
                            persona_display = agent.get_current_persona_display_name()
                    except Exception:
                        persona_name = ""
                        persona_display = ""
                    try:
                        STORE.append_exchange(
                            cid,
                            user_message=text,
                            assistant_message=f"请求失败：{err_hint}",
                            quote=quote,
                            persona_name=persona_name,
                            persona_display_name=persona_display,
                        )
                    except Exception:
                        pass
                    with TASK_LOCK:
                        if tid in CHAT_TASKS:
                            CHAT_TASKS[tid]["status"] = "error"
                            CHAT_TASKS[tid]["error"] = err_code

            t = threading.Thread(
                target=_run_chat_task,
                args=(task_id, conversation_id, user_message, quoted_text, work_mode),
                daemon=True,
            )
            t.start()
            self._send_json({"status": "ok", "task_id": task_id, "conversation_id": conversation_id})
            return

        if path == "/api/chat":
            user_message = str(payload.get("message", "")).strip()
            quoted_text = str(payload.get("quote", "")).strip()
            work_mode = _work_mode_from_payload(payload)
            conversation_id = _conversation_id_from_payload(payload)
            if not user_message:
                self._send_json({"error": "empty_message"}, status=400)
                return
            if not conversation_id:
                conversation_id = STORE.create_conversation()["id"]
            try:
                events = []

                def status_callback(event: dict) -> None:
                    if not isinstance(event, dict):
                        return
                    stage = str(event.get("stage", "")).strip()[:40]
                    message = str(event.get("message", "")).strip()[:300]
                    if stage or message:
                        events.append({"stage": stage, "message": message})

                with AGENT_LOCK:
                    agent, _ = STORE.get_agent(conversation_id)
                    reply = agent.chat(
                        user_message,
                        status_callback=status_callback,
                        quoted_text=quoted_text,
                        work_mode=work_mode,
                    )
                    persona = agent.get_current_persona_display_name()
                if _reply_indicates_upstream_error(reply):
                    visible_reply = f"请求失败：{ERROR_HINTS['upstream_connection_error']}"
                    STORE.append_exchange(
                        conversation_id,
                        user_message=user_message,
                        assistant_message=visible_reply,
                        quote=quoted_text,
                        persona_name=agent.persona_name,
                        persona_display_name=persona,
                    )
                    self._send_json(
                        {
                            "error": "upstream_connection_error",
                            "message": ERROR_HINTS["upstream_connection_error"],
                            "detail": reply,
                            "persona": persona,
                            "events": events,
                            "conversation_id": conversation_id,
                        },
                        status=502,
                    )
                    return
                assistant_meta = _build_assistant_meta_from_agent(agent)
                record = STORE.append_exchange(
                    conversation_id,
                    user_message=user_message,
                    assistant_message=reply or "",
                    quote=quoted_text,
                    persona_name=agent.persona_name,
                    persona_display_name=persona,
                    assistant_meta=assistant_meta,
                )
                self._send_json({
                    "reply": reply,
                    "persona": persona,
                    "events": events,
                    "conversation_id": conversation_id,
                    "conversation_title": record.get("title", "新对话"),
                })
            except Exception as e:
                err_code, err_hint = _classify_chat_failure(str(e))
                try:
                    with AGENT_LOCK:
                        agent, _ = STORE.get_agent(conversation_id)
                        persona_name = agent.persona_name
                        persona_display = agent.get_current_persona_display_name()
                except Exception:
                    persona_name = ""
                    persona_display = ""
                try:
                    STORE.append_exchange(
                        conversation_id,
                        user_message=user_message,
                        assistant_message=f"请求失败：{err_hint}",
                        quote=quoted_text,
                        persona_name=persona_name,
                        persona_display_name=persona_display,
                    )
                except Exception:
                    pass
                self._send_json(
                    {
                        "error": err_code,
                        "message": err_hint,
                        "detail": str(e),
                        "conversation_id": conversation_id,
                    },
                    status=500,
                )
            return

        if path.startswith("/api/conversations/") and path.endswith("/record-experience"):
            parts = [part for part in path.split("/") if part]
            if len(parts) == 4 and parts[3] == "record-experience":
                conversation_id = parts[2]
                message_id = str(payload.get("message_id", "")).strip()
                if not message_id:
                    self._send_json({"error": "missing_message_id"}, status=400)
                    return
                record_data, message_item = STORE.get_message_experience_candidate(conversation_id, message_id)
                if not isinstance(record_data, dict):
                    self._send_json({"error": "experience_candidate_not_found"}, status=404)
                    return
                current_saved = bool(((message_item or {}).get("meta", {}) or {}).get("experience", {}).get("saved"))
                with AGENT_LOCK:
                    agent, _ = STORE.get_agent(conversation_id)
                    if current_saved:
                        ok = agent.remove_experience_record(record_data)
                    else:
                        ok = agent.save_experience_record(record_data)
                if not ok:
                    self._send_json({"error": "experience_toggle_failed"}, status=500)
                    return
                updated_record = STORE.set_message_experience_saved(conversation_id, message_id, not current_saved)
                if not updated_record:
                    self._send_json({"error": "message_not_found"}, status=404)
                    return
                self._send_json({
                    "status": "ok",
                    "saved": (not current_saved),
                    "saved_message_id": message_id,
                    "conversation": {
                        **STORE._conversation_to_meta(updated_record),
                        "messages": updated_record.get("messages", []),
                    },
                })
                return

        if path == "/api/reset":
            conversation_id = _conversation_id_from_payload(payload)
            reset_persona = bool(payload.get("reset_persona", False))
            if not conversation_id:
                record = STORE.create_conversation()
            else:
                try:
                    record = STORE.reset_conversation(conversation_id, reset_persona=reset_persona)
                except KeyError:
                    record = STORE.create_conversation()
            self._send_json({
                "status": "ok",
                "persona": record.get("persona_display_name", "未知"),
                "conversation_id": record.get("id", ""),
            })
            return

        if path.startswith("/api/conversations/") and path.endswith("/rename"):
            parts = [part for part in path.split("/") if part]
            if len(parts) == 4 and parts[3] == "rename":
                conversation_id = parts[2]
                new_title = str(payload.get("title", "")).strip()
                if not new_title:
                    self._send_json({"error": "empty_title"}, status=400)
                    return
                record = STORE.rename_conversation(conversation_id, new_title)
                if not record:
                    self._send_json({"error": "conversation_not_found"}, status=404)
                    return
                self._send_json({
                    "status": "ok",
                    "conversation": STORE._conversation_to_meta(record),
                })
                return

        self._send_json({"error": "not_found"}, status=404)

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path.startswith("/api/conversations/"):
            parts = [part for part in path.split("/") if part]
            if len(parts) == 3:
                conversation_id = parts[2]
                success = STORE.delete_conversation(conversation_id)
                if not success:
                    self._send_json({"error": "conversation_not_found"}, status=404)
                    return
                self._send_json({"status": "ok", "deleted_id": conversation_id})
                return

        self._send_json({"error": "not_found"}, status=404)

    def log_message(self, fmt: str, *args) -> None:
        print(f"[WEB] {self.address_string()} - {fmt % args}")


def main() -> None:
    os.makedirs(WEB_DIR, exist_ok=True)
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(CONVERSATIONS_DIR, exist_ok=True)
    server = ThreadingHTTPServer((HOST, PORT), AppHandler)
    print(f"✅ Web 前端已启动: http://{HOST}:{PORT}")
    print(f"💾 对话历史目录: {CONVERSATIONS_DIR}")
    print("按 Ctrl+C 停止服务")
    server.serve_forever()


if __name__ == "__main__":
    main()
