import json
import os
import re
import sys
import time
import traceback
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import httpx
from openai import OpenAI
from skill_manager import SkillManager
from memory_manager import MemoryManager
from path_utils import (
    normalize_tool_args as normalize_tool_args_shared,
    normalize_user_abs_path as normalize_user_abs_path_shared,
    project_user_home as project_user_home_shared,
)

class Agent:
    def __init__(self, api_key, model="qwen3coder", persona_name="xiao_lin_zi"):
        # 1. 初始化客户端 (SJTU 内部接口)
        # 默认禁用系统代理，避免被本地错误代理配置劫持导致 TLS EOF。
        # 如需继承系统代理，可设置 AGENT_TRUST_ENV_PROXY=1。
        trust_env_proxy = os.getenv("AGENT_TRUST_ENV_PROXY", "0").strip() == "1"
        timeout_seconds = float(os.getenv("AGENT_HTTP_TIMEOUT", "60"))
        http_client = httpx.Client(timeout=timeout_seconds, trust_env=trust_env_proxy)
        self.client = OpenAI(
            api_key=api_key,
            base_url="https://models.sjtu.edu.cn/api/v1",
            http_client=http_client,
        )
        self.model = model
        self.max_history_messages = max(6, int(os.getenv("AGENT_MAX_HISTORY_MESSAGES", "24")))
        self.max_history_chars = max(4000, int(os.getenv("AGENT_MAX_HISTORY_CHARS", "32000")))
        self.max_history_entry_chars = max(800, int(os.getenv("AGENT_MAX_HISTORY_ENTRY_CHARS", "6000")))
        
        # 2. 挂载技能管家
        self.manager = SkillManager()
        
        # 3. 设定当前角色名称
        self.default_persona_name = persona_name
        self.persona_name = persona_name
        
        # 4. 初始化上下文（对话历史）
        self.history = []
        self.memory = MemoryManager(os.path.dirname(os.path.abspath(__file__)))
        self._pending_experience_record = None
        self._background_executor = ThreadPoolExecutor(
            max_workers=max(2, int(os.getenv("AGENT_BACKGROUND_WORKERS", "2")))
        )
        
        # 5. 首次加载（读取角色与技能）
        self.refresh_skills()

    def _compact_history_content(self, text: str) -> str:
        value = str(text or "")
        if len(value) <= self.max_history_entry_chars:
            return value
        
        return value

    def _trim_history_inplace(self, reserve_chars: int = 0):
        if not self.history:
            return
        char_budget = max(1200, self.max_history_chars - max(0, int(reserve_chars)))
        kept = []
        used = 0

        for msg in reversed(self.history):
            role = str(msg.get("role", "assistant")).strip() or "assistant"
            content = str(msg.get("content", ""))
            cost = len(content) + 24
            if len(kept) >= self.max_history_messages:
                break
            if used + cost > char_budget:
                if not kept:
                    clipped = self._compact_history_content(content)
                    kept.append({"role": role, "content": clipped})
                break
            kept.append({"role": role, "content": content})
            used += cost

        kept.reverse()
        dropped = len(self.history) - len(kept)
        if dropped > 0:
            print(
                f"🧹 [DEBUG] 已裁剪历史上下文: dropped={dropped}, "
                f"kept={len(kept)}, used_chars={used}, budget={char_budget}"
            )
        self.history = kept

    def _load_persona_config(self):
        """读取角色配置：/roles/{persona_name}/persona.md"""
        base_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "roles")
        target_path = os.path.join(base_path, self.persona_name, "persona.md")
        
        if os.path.exists(target_path):
            with open(target_path, "r", encoding="utf-8") as f:
                content = f.read()
                print(f"✅ [INIT] 成功加载角色设定: {self.persona_name}")
                return content

    def switch_persona(self, new_persona_name: str) -> str:
        """切换当前角色"""
        base_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "roles")
        target_name = new_persona_name
        target_path = os.path.join(base_path, target_name)
        
        print(f"🔎 [SWITCH] 正在尝试定位寝宫: {target_path}")
        
        if os.path.exists(target_path) and os.path.isdir(target_path):
            self.persona_name = target_name
            self.refresh_skills()
            self.history = [] 
            print(f"✅ [SWITCH] 切换成功！当前身份: {self.persona_name}")
            return f"系统提示：成功宣召【{target_name}】。请立即以此身份向皇上请安。"
        else:
            actual_roles = [d for d in os.listdir(base_path) if os.path.isdir(os.path.join(base_path, d))]
            return f"找不到【{new_persona_name}】，目前宫中只有：{', '.join(actual_roles)}"

    def reset_session(self, reset_persona: bool = False):
        """重置会话；可选恢复到默认角色。"""
        self.history = []
        if reset_persona and self.persona_name != self.default_persona_name:
            self.switch_persona(self.default_persona_name)
        return self.get_current_persona_display_name()
    
    def get_current_persona_display_name(self):
        """从 persona.md 提取中文名"""
        base_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "roles")
        target_path = os.path.join(base_path, self.persona_name, "persona.md")
        try:
            with open(target_path, "r", encoding="utf-8") as f:
                first_line = f.readline().strip()
        except OSError:
            return self.persona_name

        display_name = first_line.lstrip('#').strip()[6:]
        return display_name or self.persona_name

    def load_session_state(self, history=None, persona_name: str | None = None):
        """为外部持久化层恢复会话状态。"""
        target_persona = str(persona_name or self.default_persona_name).strip() or self.default_persona_name
        if target_persona != self.persona_name:
            self.persona_name = target_persona
            self.refresh_skills()
        self.history = []
        for item in history or []:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role", "")).strip()
            content = str(item.get("content", ""))
            if role not in {"user", "assistant", "system", "tool"}:
                continue
            self.history.append({"role": role, "content": content})
        self._trim_history_inplace()

    def export_session_state(self) -> dict:
        return {
            "persona_name": self.persona_name,
            "persona_display_name": self.get_current_persona_display_name(),
            "history": list(self.history),
        }

    def summarize_conversation_topic(self, messages: list[dict], fallback: str = "新对话") -> str:
        """用模型为会话生成简短主题标题。"""
        cleaned = []
        for item in messages or []:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role", "")).strip()
            content = str(item.get("content", "")).strip()
            if role not in {"user", "assistant"} or not content:
                continue
            cleaned.append(f"{role}: {content[:240]}")
            if len(cleaned) >= 6:
                break

        if not cleaned:
            return fallback

        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "你是对话标题生成器。"
                            "请基于对话内容生成一个简短中文主题标题。"
                            "要求：8-18 个字；不要使用标点；不要带引号；不要出现“对话”二字；只输出标题本身。"
                        ),
                    },
                    {
                        "role": "user",
                        "content": "\n".join(cleaned),
                    },
                ],
            )
            title = str(response.choices[0].message.content or "").strip()
        except Exception:
            title = ""

        title = " ".join(title.split()).strip("[](){}<>「」『』\"'`，。！？：；,.!?;: ")
        if title:
            return title[:24]

        first_user = next((x for x in messages or [] if isinstance(x, dict) and x.get("role") == "user"), None)
        if first_user:
            raw = str(first_user.get("content", "")).strip()
            if raw:
                raw = " ".join(raw.split())
                return raw[:24]
        return fallback

    def refresh_skills(self):
        """全面刷新"""
        msg = self.manager.load_skills()
        
        # --- 调试：查看最终汇总到 Agent 手里的工具名字 ---
        loaded_tools = [t['function']['name'] for t in self.manager.tool_specs] if self.manager.tool_specs else []
        print(f"🔍 [DEBUG] 系统刷新完成。当前 Agent 掌握技能: {loaded_tools}")
        
        persona_content = self._load_persona_config()
        planning_instruction = (
            "## 复杂任务原则\n"
            "当任务较复杂时，先拆分问题，再逐步解决。\n"
            "优先识别：目标、约束、现有信息、缺口、下一步。\n"
            "不要把复杂任务当成一个动作一次性糊过去。\n"
            "\n## 优先级规则\n"
            "当工具提示词与角色提示词冲突时，以工具提示词为准；角色风格仅在不冲突时生效。\n"
        )
        # 主链路系统提示词只包含“角色 + 通用规划规则”，不混入任何 skill prompt。
        # skill prompt 只在工具需求识别阶段作为路由参考输入。
        self.main_system_instruction = f"{persona_content}\n\n{planning_instruction}"
        self.system_instruction = self.main_system_instruction
        return f"角色【{self.persona_name}】加载成功！{msg}"

    def _emit_status(self, status_callback, stage: str, message: str):
        if not status_callback:
            return
        try:
            status_callback({"stage": stage, "message": message})
        except Exception as e:
            print(f"⚠️ [DEBUG] 状态回调失败: {e}")

    def _parse_json_text(self, raw: str, fallback):
        text = (raw or "").strip()
        if not text:
            return fallback

        candidates = [text]
        if "```" in text:
            for part in text.split("```"):
                candidate = part.strip()
                if not candidate:
                    continue
                if candidate.lower().startswith("json"):
                    candidate = candidate[4:].strip()
                candidates.append(candidate)

        first_brace = text.find("{")
        last_brace = text.rfind("}")
        if first_brace != -1 and last_brace != -1 and last_brace > first_brace:
            candidates.append(text[first_brace:last_brace + 1])

        for candidate in candidates:
            try:
                return json.loads(candidate)
            except Exception:
                continue
        return fallback

    def _build_user_memory_routing_messages(self, user_input: str) -> list[dict]:
        return [
            {
                "role": "system",
                "content": (
                    "你是用户记忆路由器。"
                    "判断当前输入是否包含“明确表达的长期信息/偏好”，并决定注入哪些 user memory 槽位。"
                    "只返回 JSON，不要输出额外说明。"
                    'JSON 格式：{"should_extract": true/false, "slots": ["identity","path_preference","output_preference","tone_preference","general_preference"], "reason": "简短原因"}。'
                    "规则：\n"
                    "1) should_extract=true 仅在用户明确表达长期信息/长期偏好时。\n"
                    "2) 临时任务请求、一次性操作、泛问候应为 should_extract=false。\n"
                    "3) slots 只给最相关项；若不确定至少包含 identity。\n"
                ),
            },
            {
                "role": "user",
                "content": f"用户输入：{user_input}",
            },
        ]

    def _decide_user_memory_routing(self, user_input: str) -> dict:
        text = str(user_input or "").strip()
        fallback = {
            "should_extract": False,
            "slots": ["identity", "general_preference"],
            "reason": "fallback",
        }
        if not text:
            return fallback
        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=self._build_user_memory_routing_messages(text),
            )
            raw = response.choices[0].message.content or ""
            data = self._parse_json_text(raw, fallback)
            if not isinstance(data, dict):
                return fallback
            allowed_slots = {
                "identity",
                "path_preference",
                "output_preference",
                "tone_preference",
                "general_preference",
            }
            slots = []
            for slot in data.get("slots", []) if isinstance(data.get("slots"), list) else []:
                key = str(slot or "").strip()
                if key and key in allowed_slots and key not in slots:
                    slots.append(key)
            if not slots:
                slots = ["identity", "general_preference"]
            return {
                "should_extract": bool(data.get("should_extract")),
                "slots": slots,
                "reason": str(data.get("reason", "")).strip()[:200] or fallback["reason"],
            }
        except Exception:
            return fallback

    def _build_user_memory_extraction_messages(self, user_input: str) -> list[dict]:
        return [
            {
                "role": "system",
                "content": (
                    "你是用户记忆抽取器。"
                    "只提取用户明确表达的长期信息或偏好。"
                    "只返回 JSON，不要输出额外说明。"
                    'JSON 格式：{"profile":{"name":"","nickname":"","identity":"","school":"","major":"","organization":""},"preference":{"default_save_dir":"","reply_style":"","default_doc_format":"","preferred_tone":"","preferred_role_style":""}}。'
                    "没有明确提到的字段留空字符串。"
                    "不要根据上下文猜测，不要提取临时任务内容。"
                ),
            },
            {
                "role": "user",
                "content": f"用户输入：{user_input}",
            },
        ]

    def _update_user_memory_from_input(self, user_input: str, memory_route: dict | None = None):
        route = memory_route if isinstance(memory_route, dict) else self._decide_user_memory_routing(user_input)
        if not bool(route.get("should_extract")):
            return
        fallback = {
            "profile": {},
            "preference": {},
        }
        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=self._build_user_memory_extraction_messages(user_input),
            )
            raw = response.choices[0].message.content or ""
            data = self._parse_json_text(raw, fallback)
            if isinstance(data, dict):
                changed = self.memory.merge_user_memory(data, source="user_input")
                if changed:
                    print("🧠 [DEBUG] user 记忆已更新。")
        except Exception as e:
            print(f"⚠️ [DEBUG] user 记忆更新失败: {e}")

    def _build_successful_experience_record(self, user_input: str, execution_plan: dict, step_reports: list, overall_check: dict):
        if not isinstance(execution_plan, dict) or not isinstance(step_reports, list):
            return None
        if not bool((overall_check or {}).get("completed")):
            return None
        plan_steps = execution_plan.get("plan_steps", [])
        if not isinstance(plan_steps, list) or len(plan_steps) < 2:
            return None
        workflow = []
        for step in plan_steps:
            if not isinstance(step, dict):
                continue
            tool_name = str(step.get("tool", "")).strip()
            if tool_name and tool_name not in workflow:
                workflow.append(tool_name)
        if len(workflow) < 2:
            return None
        had_failed_step = any(not bool(item.get("completed")) for item in step_reports if isinstance(item, dict))
        return {
            "record_id": uuid.uuid4().hex[:16],
            "ts": int(time.time()),
            "input": str(user_input or "").strip(),
            "task_summary": str(execution_plan.get("task_summary", "")).strip(),
            "completion_check": str(execution_plan.get("completion_check", "")).strip(),
            "workflow": workflow,
            "plan_steps": [
                {
                    "step": str(item.get("step", "")).strip(),
                    "task_input": str(item.get("task_input", "")).strip(),
                    "tool": str(item.get("tool", "")).strip(),
                }
                for item in plan_steps if isinstance(item, dict)
            ],
            "failure_point": "存在中途失败后修复" if had_failed_step else "",
            "repair_strategy": "补做阶段绑定 plan_step + task_input + tool",
        }

    def get_pending_experience_record(self) -> dict | None:
        if isinstance(self._pending_experience_record, dict):
            return dict(self._pending_experience_record)
        return None

    def clear_pending_experience_record(self):
        self._pending_experience_record = None

    def save_experience_record(self, record: dict) -> bool:
        if not isinstance(record, dict):
            return False
        try:
            self.memory.append_exp_record(record)
            print("📚 [DEBUG] 成功经验已写入 exp 记忆。")
            pending = self.get_pending_experience_record()
            if pending and pending == record:
                self.clear_pending_experience_record()
            return True
        except Exception as e:
            print(f"⚠️ [DEBUG] exp 记忆写入失败: {e}")
            return False

    def remove_experience_record(self, record: dict) -> bool:
        if not isinstance(record, dict):
            return False
        record_id = str(record.get("record_id", "")).strip()
        if not record_id:
            return False
        try:
            ok = self.memory.remove_exp_record(record_id)
            if ok:
                print("📚 [DEBUG] 成功经验已从 exp 记忆移除。")
            return ok
        except Exception as e:
            print(f"⚠️ [DEBUG] exp 记忆移除失败: {e}")
            return False

    def _parse_function_args(self, raw: str):
        text = (raw or "").strip()
        if not text:
            return {}, False

        candidates = [text]
        if "```" in text:
            for part in text.split("```"):
                candidate = part.strip()
                if not candidate:
                    continue
                if candidate.lower().startswith("json"):
                    candidate = candidate[4:].strip()
                candidates.append(candidate)

        first_brace = text.find("{")
        last_brace = text.rfind("}")
        if first_brace != -1 and last_brace != -1 and last_brace > first_brace:
            candidates.append(text[first_brace:last_brace + 1])

        for candidate in candidates:
            try:
                data = json.loads(candidate)
                if isinstance(data, dict):
                    return data, False
            except Exception:
                continue
        return {}, True

    def _project_user_home(self) -> str:
        """
        基于当前项目文件路径推导 /Users/<username> 前缀。
        """
        return project_user_home_shared(anchor_file=__file__)

    def _normalize_user_abs_path(self, value: str) -> str:
        return normalize_user_abs_path_shared(value, anchor_file=__file__)

    def _normalize_tool_args(self, args: dict) -> tuple[dict, dict]:
        """
        在工具执行前统一修正路径参数，避免错误用户名路径进入工具层。
        返回 (normalized_args, changed_map)。
        """
        return normalize_tool_args_shared(args, anchor_file=__file__)

    def _value_matches_context(self, value, text: str) -> bool:
        text_norm = str(text or "").strip().lower()
        if not text_norm:
            return False
        if value is None:
            return False
        value_text = str(value).strip().lower()
        if not value_text:
            return False
        if len(value_text) >= 2 and value_text in text_norm:
            return True
        return False

    def _build_tool_arg_debug_rows(
        self,
        function_name: str,
        raw_args: dict,
        final_args: dict,
        path_changes: dict | None = None,
        debug_context: dict | None = None,
        runtime_overrides: dict | None = None,
    ) -> list[dict]:
        path_changes = path_changes or {}
        runtime_overrides = runtime_overrides or {}
        debug_context = debug_context or {}
        step_task_input = str(debug_context.get("step_task_input", "")).strip()
        user_input = str(debug_context.get("user_input", "")).strip()
        save_payload = str(debug_context.get("save_payload", "")).strip()

        rows = []
        for key in sorted(set(list(raw_args.keys()) + list(final_args.keys()))):
            raw_value = raw_args.get(key)
            final_value = final_args.get(key)
            origin_tags = []
            notes = []

            if key in raw_args:
                origin_tags.append("model_json")
            else:
                origin_tags.append("system_added")

            probe_value = raw_value if key in raw_args else final_value
            if self._value_matches_context(probe_value, step_task_input):
                origin_tags.append("matched_task_input")
            elif self._value_matches_context(probe_value, user_input):
                origin_tags.append("matched_user_input")

            if key in path_changes:
                origin_tags.append("path_normalized")
                notes.append(f"path: {path_changes[key].get('from')} -> {path_changes[key].get('to')}")

            if key in runtime_overrides:
                origin_tags.append("runtime_override")
                notes.append(str(runtime_overrides[key]))

            if key == "content" and save_payload and final_value == save_payload:
                origin_tags.append("artifact_selected")
                notes.append("content 来自当前步骤命中的中间产物索引")

            rows.append({
                "tool": function_name,
                "key": key,
                "raw": raw_value,
                "final": final_value,
                "origin": origin_tags,
                "notes": notes,
            })
        return rows

    def _get_tool_catalog_summary(self) -> str:
        if not self.manager.tool_specs:
            return "当前没有可用工具。"

        lines = []
        for tool in self.manager.tool_specs:
            function = tool.get("function", {})
            name = function.get("name", "")
            description = function.get("description", "")
            if name:
                lines.append(f"- {name}: {description}")
        return "\n".join(lines[:40]) if lines else "当前没有可用工具。"

    def _get_skill_prompt_full(self, max_items: int = 20, max_chars: int = 60000) -> str:
        """
        返回 skill prompt 原文（非摘要），用于工具需求识别阶段。
        """
        prompts = self.manager.system_prompts or []
        blocks = []
        for idx, prompt in enumerate(prompts[:max_items], start=1):
            p = str(prompt or "").strip()
            if not p:
                continue
            blocks.append(f"[SkillPrompt {idx}]\n{p}")
        text = "\n\n".join(blocks)
        return text[:max_chars]

    def _build_tool_decision_messages(self, text: str, user_context: str = "", exp_context: str = ""):
        """
        工具需求识别专用消息：
        - 传入用户请求
        - 传入工具目录摘要
        - 传入 skill prompt 原文
        注意：skill prompt 原文只在这一阶段使用，不进入主回答链路。
        """
        skill_prompt_full = self._get_skill_prompt_full()
        return [
            {
                "role": "system",
                "content": (
                    "你是工具调用与任务映射判定器。"
                    "只返回 JSON，不要输出额外说明。"
                    'JSON 格式：{"need_tools": true/false, "reason": "简短原因", "suggested_tools": ["tool_name"], "task_summary":"...", "completion_check":"...", "plan_steps":[{"step":"步骤标题","task_input":"该步骤对应的用户子任务原文","tool":"工具名"}], "is_document_task": true/false, "output_mode": "summary/full/full_then_summary", "doc_mode_reason": "简短原因"}。'
                    "若纯聊天、解释、建议类请求可直接回答，则 need_tools=false。"
                    "若涉及外部检索、本地文件、系统操作、应用控制等，则 need_tools=true。"
                    "当 need_tools=true 时，尽量给出 1-4 个最匹配的 suggested_tools。"
                    "如果是复杂任务，必须同时完成任务拆解与工具映射，不能漏掉任何动作目标。"
                    "每个 plan_step 只做一件事，tool 只能填一个工具名或空字符串。"
                    "task_input 要贴近该步骤对应的用户原意，不要整句复读所有任务。"
                    "step 是展示标题，必须准确概括该步骤的真实含义。"
                    "如果用户原句或 task_input 里有代词、省略或模糊对象，step 必须把指代对象补全说清楚。"
                    "例如不要写“保存搜到的内容”，而要写成“保存上海交通大学排名搜索结果”。"
                    "如果用户要求保存/写入/导出，必须单独拆出保存步骤。"
                    "同时你还要判断是否属于文档读取任务："
                    "非文档任务 is_document_task=false, output_mode=summary；"
                    "文档任务默认 output_mode=summary；"
                    "只有用户明确要求全文时 output_mode=full；"
                    "只有用户明确要求先全文再总结时 output_mode=full_then_summary。"
                ),
            },
            {
                "role": "user",
                "content": (
                    f"用户请求：{text}\n\n"
                    + (f"{user_context}\n\n" if user_context else "")
                    + (f"{exp_context}\n\n" if exp_context else "")
                    + 
                    f"可用工具：\n{self._get_tool_catalog_summary()}\n\n"
                    + (f"技能提示词原文（仅用于工具判定参考）：\n{skill_prompt_full}" if skill_prompt_full else "")
                ),
            },
        ]

    def _build_step_title_refine_messages(self, user_input: str, plan_steps: list):
        lines = []
        for idx, item in enumerate(plan_steps or [], start=1):
            if not isinstance(item, dict):
                continue
            lines.append(
                f"{idx}. step={str(item.get('step', '')).strip()} | "
                f"task_input={str(item.get('task_input', '')).strip()} | "
                f"tool={str(item.get('tool', '')).strip()}"
            )
        return [
            {
                "role": "system",
                "content": (
                    "你是步骤标题澄清器。"
                    "你只负责改写每个步骤的 step 标题，不要改 task_input，不要改 tool。"
                    "必须结合用户原始请求和对应的 task_input，消解代词、补全被省略的对象。"
                    "step 是给人看的展示标题，要求短、清楚、自然，通常 8-24 个字。"
                    "如果原标题已经明确，也可以保持原意后轻微润色。"
                    "不要新增、删除、合并步骤。"
                    "只返回 JSON。"
                    '格式：{"steps":[{"index":1,"step":"改写后的标题"}]}。'
                ),
            },
            {
                "role": "user",
                "content": (
                    f"用户原始请求：{user_input}\n\n"
                    "当前步骤列表：\n"
                    + "\n".join(lines)
                ),
            },
        ]

    def _fallback_step_title(self, task_input: str, step_text: str = "") -> str:
        task = " ".join(str(task_input or "").split()).strip()
        step = " ".join(str(step_text or "").split()).strip()
        if task:
            if len(task) <= 28:
                return task
            return task[:28].rstrip("，。；;,. ") + "..."
        return step or "处理当前步骤"

    def _refine_plan_step_titles(self, user_input: str, plan_steps: list) -> list:
        normalized = []
        for item in (plan_steps or []):
            if isinstance(item, dict):
                normalized.append(dict(item))
        if not normalized:
            return normalized

        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=self._build_step_title_refine_messages(user_input, normalized),
            )
            raw = response.choices[0].message.content or ""
            data = self._parse_json_text(raw, {})
            refined_map = {}
            if isinstance(data, dict) and isinstance(data.get("steps"), list):
                for item in data.get("steps", []):
                    if not isinstance(item, dict):
                        continue
                    try:
                        idx = int(item.get("index"))
                    except Exception:
                        continue
                    title = str(item.get("step", "")).strip()
                    if idx >= 1 and title:
                        refined_map[idx] = title[:40]
            for idx, item in enumerate(normalized, start=1):
                item["step"] = refined_map.get(
                    idx,
                    self._fallback_step_title(item.get("task_input", ""), item.get("step", "")),
                )
            return normalized
        except Exception:
            for item in normalized:
                item["step"] = self._fallback_step_title(item.get("task_input", ""), item.get("step", ""))
            return normalized

    def _format_search_artifact_content(self, parsed_observation: dict) -> str:
        query = str(parsed_observation.get("query", "")).strip()
        answer = str(parsed_observation.get("answer", "")).strip()
        results = parsed_observation.get("results", []) or []
        lines = []
        if query:
            lines.append(f"# 搜索主题\n{query}")
        if answer:
            lines.append(f"\n# 综合结论\n{answer}")
        if results:
            lines.append("\n# 参考结果")
            for idx, item in enumerate(results[:5], start=1):
                if not isinstance(item, dict):
                    continue
                title = str(item.get("title", "")).strip()
                url = str(item.get("url", "")).strip()
                snippet = str(item.get("snippet", "")).strip()
                block = [f"{idx}. {title or '未命名结果'}"]
                if url:
                    block.append(f"链接: {url}")
                if snippet:
                    block.append(f"摘要: {snippet}")
                lines.append("\n".join(block))
        return "\n\n".join(x for x in lines if x).strip()

    def _extract_artifacts_from_execution_result(self, step_index: int, step_text: str, step_task_input: str, execution_result: dict) -> list:
        artifacts = []
        for item in (execution_result or {}).get("executed_tools", []):
            if not isinstance(item, dict):
                continue
            tool_name = str(item.get("name", "")).strip()
            observation = str(item.get("observation", ""))
            artifact = None

            if tool_name == "Diagnoser" and observation and not observation.startswith("错误"):
                artifact = {
                    "id": f"artifact_{step_index}_diagnosis",
                    "category": "diagnosis",
                    "source_tool": tool_name,
                    "step_index": step_index,
                    "step_text": step_text,
                    "task_input": step_task_input,
                    "title": "电脑诊断结果",
                    "content": observation.strip(),
                    "summary": observation.strip()[:240],
                }
            else:
                try:
                    parsed = json.loads(observation)
                except Exception:
                    parsed = None
                if isinstance(parsed, dict) and str(parsed.get("status", "")).lower() == "ok":
                    if tool_name == "web_search":
                        query = str(parsed.get("query", "")).strip()
                        content = self._format_search_artifact_content(parsed)
                        artifact = {
                            "id": f"artifact_{step_index}_search",
                            "category": "web_search",
                            "source_tool": tool_name,
                            "step_index": step_index,
                            "step_text": step_text,
                            "task_input": step_task_input,
                            "title": f"{query}搜索结果" if query else "搜索结果",
                            "query": query,
                            "content": content,
                            "summary": str(parsed.get("answer", "")).strip()[:240],
                        }
                    elif tool_name == "summarize_local_document":
                        content = str(parsed.get("summary", "") or parsed.get("content", "")).strip()
                        if content:
                            artifact = {
                                "id": f"artifact_{step_index}_doc_summary",
                                "category": "document_summary",
                                "source_tool": tool_name,
                                "step_index": step_index,
                                "step_text": step_text,
                                "task_input": step_task_input,
                                "title": "文档总结",
                                "content": content,
                                "summary": content[:240],
                            }
            if artifact and str(artifact.get("content", "")).strip():
                artifacts.append(artifact)
        return artifacts

    def _score_artifact_for_task(self, artifact: dict, step_task_input: str, step_text: str = "") -> int:
        """通用兜底打分：不依赖硬编码业务关键词，仅做文本重叠与字段命中。"""
        task_text = f"{step_task_input} {step_text}".lower()
        score = 0
        category = str(artifact.get("category", "")).strip().lower()
        title = str(artifact.get("title", "")).strip().lower()
        query = str(artifact.get("query", "")).strip().lower()
        content = str(artifact.get("content", "")).strip().lower()

        if category and category in task_text:
            score += 4
        if query and query in task_text:
            score += 14
        if title and title in task_text:
            score += 10

        for token in re.findall(r"[\u4e00-\u9fffA-Za-z0-9_]+", task_text):
            if len(token) < 2:
                continue
            if query and token in query:
                score += 3
            elif title and token in title:
                score += 2
            elif content and token in content:
                score += 1

        if str(artifact.get("task_input", "")).strip().lower() in task_text:
            score += 6
        return score

    def _build_artifact_relevance_messages(self, step_task_input: str, step_text: str, artifacts: list) -> list[dict]:
        artifact_lines = []
        for artifact in (artifacts or []):
            if not isinstance(artifact, dict):
                continue
            aid = str(artifact.get("id", "")).strip()
            if not aid:
                continue
            artifact_lines.append(
                {
                    "id": aid,
                    "category": str(artifact.get("category", "")).strip(),
                    "title": str(artifact.get("title", "")).strip(),
                    "query": str(artifact.get("query", "")).strip(),
                    "task_input": str(artifact.get("task_input", "")).strip(),
                    "content_preview": str(artifact.get("content", "")).strip()[:1000],
                }
            )
        return [
            {
                "role": "system",
                "content": (
                    "你是中间产物相关性评估器。"
                    "请根据当前子任务判断每个 artifact 的相关性分数。"
                    "只返回 JSON，不要输出额外说明。"
                    '格式：{"scores":[{"id":"artifact_xxx","score":0-100}]}。'
                    "score 越高表示越应被当前步骤使用。"
                    "如果不相关可给 0。"
                ),
            },
            {
                "role": "user",
                "content": (
                    f"当前步骤展示文案：{step_text}\n"
                    f"当前步骤真实子任务：{step_task_input}\n\n"
                    f"候选 artifacts：\n{json.dumps(artifact_lines, ensure_ascii=False)}"
                ),
            },
        ]

    def _score_artifacts_for_step_by_ai(self, artifacts: list, step_task_input: str, step_text: str = "") -> dict[str, int]:
        if not isinstance(artifacts, list) or not artifacts:
            return {}
        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=self._build_artifact_relevance_messages(step_task_input, step_text, artifacts),
            )
            raw = response.choices[0].message.content or ""
            data = self._parse_json_text(raw, {"scores": []})
            if not isinstance(data, dict):
                return {}
            output = {}
            for item in data.get("scores", []) if isinstance(data.get("scores"), list) else []:
                if not isinstance(item, dict):
                    continue
                aid = str(item.get("id", "")).strip()
                if not aid:
                    continue
                try:
                    score = int(item.get("score", 0))
                except Exception:
                    score = 0
                output[aid] = max(0, min(100, score))
            return output
        except Exception:
            return {}

    def _select_artifacts_for_step(self, artifact_store: dict, step_task_input: str, step_text: str = "", max_items: int = 2) -> list:
        all_items = list((artifact_store or {}).get("all", []) or [])
        if not all_items:
            return []

        ai_scores = self._score_artifacts_for_step_by_ai(all_items, step_task_input, step_text)
        use_ai_scores = bool(ai_scores)
        ranked = []
        for artifact in all_items:
            if not isinstance(artifact, dict):
                continue
            if use_ai_scores:
                score = int(ai_scores.get(str(artifact.get("id", "")).strip(), 0))
            else:
                score = self._score_artifact_for_task(artifact, step_task_input, step_text)
            ranked.append((score, artifact))

        ranked.sort(key=lambda x: (x[0], int(x[1].get("step_index", 0))), reverse=True)
        selected = [artifact for score, artifact in ranked if score > 0][:max_items]
        if not selected:
            return [all_items[-1]]
        return selected

    def _compose_artifact_save_payload(self, selected_artifacts: list) -> str:
        blocks = []
        for artifact in (selected_artifacts or []):
            if not isinstance(artifact, dict):
                continue
            title = str(artifact.get("title", "")).strip() or "未命名内容"
            content = str(artifact.get("content", "")).strip()
            if not content:
                continue
            if blocks:
                blocks.append("")
            blocks.append(f"# {title}")
            blocks.append(content)
        return "\n".join(blocks).strip()

    def _build_artifact_context_block(self, step_task_input: str, selected_artifacts: list) -> str:
        if not selected_artifacts:
            return ""
        lines = [
            "【当前步骤可用的中间产物索引】",
            f"当前真实子任务：{step_task_input}",
            "以下产物已经按类别分离。当前步骤只能使用这些命中的产物，不要混入其他历史工具结果。",
        ]
        for artifact in selected_artifacts:
            if not isinstance(artifact, dict):
                continue
            lines.append(
                f"- id={artifact.get('id')} | category={artifact.get('category')} | "
                f"title={artifact.get('title')} | from_step={artifact.get('step_index')}"
            )
        lines.append("\n【允许写入/引用的产物内容】")
        for artifact in selected_artifacts:
            content = str(artifact.get("content", "")).strip()
            if not content:
                continue
            lines.append(f"[{artifact.get('id')}]\n{content[:4000]}")
        lines.append("若当前步骤是保存文件，content 必须只来自上述产物，不要合并未列出的其他内容。")
        return "\n".join(lines)

    def _build_diagnosis_data_prompt_block(self, artifact_store: dict, max_items: int = 1) -> str:
        diagnosis_items = [x for x in (artifact_store or {}).get("diagnosis", []) if isinstance(x, dict)]
        if not diagnosis_items:
            return ""
        selected = diagnosis_items[-max_items:]
        lines = [
            "【诊断原始数据】",
            "若本轮包含电脑诊断，你必须覆盖以下每一项诊断数据，不得遗漏任何数值或列表项：",
            "- timestamp",
            "- hardware(cpu_name/cpu_cores_physical/gpu_name)",
            "- realtime_load(cpu_usage_percent/memory_total_gb/memory_usage_percent)",
            "- disk(mount/free_gb/used_percent)",
            "- top_memory_apps(每一项 name + memory_mb)",
            "- advice(全部建议项)",
        ]
        for idx, item in enumerate(selected, start=1):
            content = str(item.get("content", "")).strip()
            if not content:
                continue
            lines.append(f"\n[diagnosis_data_{idx}]")
            lines.append(content[:12000])
        return "\n".join(lines)

    def _apply_document_tool_policy(self, suggested_tools: list, mode_decision: dict) -> list:
        tools = []
        seen = set()
        for tool_name in (suggested_tools or []):
            t = str(tool_name).strip()
            if t and t not in seen:
                seen.add(t)
                tools.append(t)

        is_document_task = bool(mode_decision.get("is_document_task"))
        mode = str(mode_decision.get("mode", "summary")).strip().lower()
        if mode not in {"summary", "full", "full_then_summary"}:
            mode = "summary"

        if not is_document_task:
            return tools[:4]

        non_doc_tools = [t for t in tools if t not in {"summarize_local_document", "read_local_file_full"}]

        if mode == "full":
            return non_doc_tools + ["read_local_file_full"]
        if mode == "full_then_summary":
            return non_doc_tools + ["read_local_file_full", "summarize_local_document"]
        # summary 默认
        return non_doc_tools + ["summarize_local_document"]

    def _apply_document_plan_policy(self, plan_steps: list, mode_decision: dict) -> list:
        is_document_task = bool(mode_decision.get("is_document_task"))
        mode = str(mode_decision.get("mode", "summary")).strip().lower()
        if mode not in {"summary", "full", "full_then_summary"}:
            mode = "summary"
        if not is_document_task:
            return plan_steps or []

        normalized = []
        for item in (plan_steps or []):
            if not isinstance(item, dict):
                continue
            cloned = dict(item)
            tool_name = str(cloned.get("tool", "")).strip()
            if mode == "summary" and tool_name == "read_local_file_full":
                cloned["tool"] = "summarize_local_document"
            elif mode == "full" and tool_name == "summarize_local_document":
                cloned["tool"] = "read_local_file_full"
            normalized.append(cloned)

        if not normalized:
            return normalized

        if mode == "full_then_summary":
            tool_names = [str(x.get("tool", "")).strip() for x in normalized]
            if "read_local_file_full" not in tool_names:
                normalized.append({
                    "step": "读取文档完整原文",
                    "task_input": "输出该文档的完整原文",
                    "tool": "read_local_file_full",
                })
            if "summarize_local_document" not in tool_names:
                normalized.append({
                    "step": "总结文档重点",
                    "task_input": "总结该文档的重点内容",
                    "tool": "summarize_local_document",
                })
        return normalized

    def _decide_need_tools_once(self, text: str, fallback: dict, user_context: str = "", exp_context: str = "") -> dict:
        decision_messages = self._build_tool_decision_messages(text, user_context=user_context, exp_context=exp_context)
        response = self.client.chat.completions.create(
            model=self.model,
            messages=decision_messages,
        )
        raw = response.choices[0].message.content or ""
        data = self._parse_json_text(raw, fallback)
        if not isinstance(data, dict):
            return fallback
        suggested_tools = data.get("suggested_tools", [])
        if not isinstance(suggested_tools, list):
            suggested_tools = []
        available_tools = set(self.manager.tool_map.keys()) | {"change_active_role", "get_skill_details"}
        normalized_tools = []
        for tool_name in suggested_tools:
            t = str(tool_name).strip()
            if t in available_tools and t not in normalized_tools:
                normalized_tools.append(t)
        raw_steps = data.get("plan_steps", [])
        normalized_steps = []
        if isinstance(raw_steps, list):
            for idx, item in enumerate(raw_steps[:8], start=1):
                if not isinstance(item, dict):
                    continue
                step_text = str(item.get("step", "")).strip() or f"步骤 {idx}"
                task_input = str(item.get("task_input", "")).strip() or step_text
                tool_name = str(item.get("tool", "")).strip()
                if tool_name and tool_name not in available_tools:
                    tool_name = ""
                normalized_steps.append({
                    "step": step_text,
                    "task_input": task_input,
                    "tool": tool_name,
                })
        if not normalized_steps and normalized_tools:
            for idx, tool_name in enumerate(normalized_tools[:4], start=1):
                prefix = "先" if idx == 1 else "再"
                normalized_steps.append({
                    "step": f"{prefix}使用 {tool_name} 处理请求",
                    "task_input": text,
                    "tool": tool_name,
                })
        output_mode = str(data.get("output_mode", data.get("mode", "summary"))).strip().lower()
        if output_mode not in {"summary", "full", "full_then_summary"}:
            output_mode = "summary"
        return {
            "need_tools": bool(data.get("need_tools")) and bool(self.manager.tool_specs),
            "reason": str(data.get("reason", "")).strip()[:200] or fallback["reason"],
            "suggested_tools": normalized_tools[:4],
            "task_summary": str(data.get("task_summary", "")).strip()[:200] or text[:120],
            "completion_check": str(data.get("completion_check", "")).strip()[:240] or "检查是否已经完整满足用户原始要求。",
            "plan_steps": normalized_steps,
            "is_document_task": bool(data.get("is_document_task")),
            "output_mode": output_mode,
            "doc_mode_reason": str(data.get("doc_mode_reason", "")).strip()[:200],
        }

    def _decide_need_tools(self, user_input: str, user_context: str = "") -> dict:
        """
        第一步：先判断当前请求是否需要调用工具（5 路并行投票）。
        """
        text = (user_input or "").strip()
        fallback = {
            "need_tools": False,
            "reason": "fallback",
            "suggested_tools": [],
            "task_summary": text[:120],
            "completion_check": "检查是否已经完整满足用户原始要求。",
            "plan_steps": [],
            "is_document_task": False,
            "output_mode": "summary",
            "doc_mode_reason": "fallback",
        }
        if not text:
            return fallback

        exp_context, exp_retrieval = self.memory.build_exp_context_block(text, top_k=3)
        if exp_retrieval.get("mode") == "exact":
            exact_record = (exp_retrieval.get("items") or [{}])[0]
            exact_steps = exact_record.get("plan_steps", [])
            if isinstance(exact_steps, list) and exact_steps:
                exact_steps = self._refine_plan_step_titles(text, exact_steps)
                print(f"📚 [DEBUG] exp 精确命中，直接复用历史工具流程。input={exact_record.get('input', '')}")
                return {
                    "need_tools": True,
                    "reason": "exp_exact_match",
                    "suggested_tools": list(exact_record.get("workflow", []) or [])[:4],
                    "task_summary": str(exact_record.get("task_summary", "")).strip()[:200] or text[:120],
                    "completion_check": str(exact_record.get("completion_check", "")).strip()[:240] or "检查是否已经完整满足用户原始要求。",
                    "plan_steps": exact_steps,
                    "is_document_task": False,
                    "output_mode": "summary",
                    "doc_mode_reason": "exp_exact_default",
                }

        voter_count = max(1, int(os.getenv("AGENT_TOOL_DECIDER_VOTERS", "5")))
        ballots = []

        with ThreadPoolExecutor(max_workers=voter_count) as executor:
            futures = [
                executor.submit(self._decide_need_tools_once, text, fallback, user_context, exp_context)
                for _ in range(voter_count)
            ]
            for future in as_completed(futures):
                try:
                    result = future.result()
                    if isinstance(result, dict):
                        ballots.append(result)
                    else:
                        ballots.append(dict(fallback))
                except Exception:
                    ballots.append(dict(fallback))

        if not ballots:
            return fallback

        # 投票键：need_tools + mapped plan tool sequence。
        # 若同票，按最先出现的结果优先，保证行为稳定可预测。
        ordered_keys = []
        for item in ballots:
            plan_signature = tuple(
                f"{str(step.get('tool', '')).strip()}::{str(step.get('task_input', '')).strip()}"
                for step in (item.get("plan_steps", []) or [])
                if isinstance(step, dict)
            )
            key = (
                bool(item.get("need_tools")),
                plan_signature or tuple(item.get("suggested_tools") or []),
            )
            ordered_keys.append(key)
        key_counter = Counter(ordered_keys)
        winner_key = None
        winner_votes = -1
        for key in ordered_keys:
            votes = key_counter.get(key, 0)
            if votes > winner_votes:
                winner_key = key
                winner_votes = votes

        winner = fallback
        for item in ballots:
            plan_signature = tuple(
                f"{str(step.get('tool', '')).strip()}::{str(step.get('task_input', '')).strip()}"
                for step in (item.get("plan_steps", []) or [])
                if isinstance(step, dict)
            )
            key = (
                bool(item.get("need_tools")),
                plan_signature or tuple(item.get("suggested_tools") or []),
            )
            if key == winner_key:
                winner = item
                break

        vote_brief = []
        for idx, item in enumerate(ballots, start=1):
            vote_brief.append(
                f"v{idx}:{bool(item.get('need_tools'))}:{','.join(item.get('suggested_tools') or []) or '-'}"
            )
        print(
            "🗳️ [DEBUG] 工具需求投票: "
            f"voters={voter_count}, winner_votes={winner_votes}, "
            f"winner_need_tools={winner.get('need_tools')}, "
            f"winner_tools={winner.get('suggested_tools', [])}, "
            f"ballots={vote_brief}"
        )
        if exp_retrieval.get("mode") == "similar":
            print(f"📚 [DEBUG] exp 相似命中 {len(exp_retrieval.get('items', []))} 条，已注入任务映射判定器。")

        winner_plan_steps = (
            winner.get("plan_steps", [])
            if isinstance(winner.get("plan_steps", []), list)
            else []
        )
        winner_plan_steps = self._refine_plan_step_titles(text, winner_plan_steps)

        return {
            "need_tools": bool(winner.get("need_tools")) and bool(self.manager.tool_specs),
            "reason": f"voted({winner_votes}/{len(ballots)}): " + str(winner.get("reason", "")).strip()[:200],
            "suggested_tools": list(winner.get("suggested_tools") or [])[:4],
            "task_summary": str(winner.get("task_summary", "")).strip()[:200] or text[:120],
            "completion_check": str(winner.get("completion_check", "")).strip()[:240] or "检查是否已经完整满足用户原始要求。",
            "plan_steps": winner_plan_steps,
            "is_document_task": bool(winner.get("is_document_task")),
            "output_mode": (
                str(winner.get("output_mode", "summary")).strip().lower()
                if str(winner.get("output_mode", "summary")).strip().lower() in {"summary", "full", "full_then_summary"}
                else "summary"
            ),
            "doc_mode_reason": str(winner.get("doc_mode_reason", "")).strip()[:200],
        }

    def _build_chat_only_tool_gate_messages(self, text: str) -> list[dict]:
        return [
            {
                "role": "system",
                "content": (
                    "你是聊天模式工具需求判定器。"
                    "请判断用户请求是否需要依赖工具（联网搜索、本地文件读写、系统诊断、应用控制、外部操作）才能可靠完成。"
                    "只返回 JSON，不要输出额外说明。"
                    '格式：{"needs_tools": true/false, "reason": "简短原因", "confidence": 0-100}。'
                    "如果仅靠对话就能完成，needs_tools=false。"
                    "如果用户意图包含执行动作、查询实时/本地数据、保存/读取/修改文件、打开应用或设备操作，needs_tools=true。"
                ),
            },
            {
                "role": "user",
                "content": f"用户请求：{text}",
            },
        ]

    def _detect_tool_need_for_chat_only(self, user_input: str) -> dict:
        text = str(user_input or "").strip()
        fallback = {
            "needs_tools": False,
            "reason": "fallback",
            "confidence": 0,
        }
        if not text:
            return fallback
        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=self._build_chat_only_tool_gate_messages(text),
            )
            raw = response.choices[0].message.content or ""
            data = self._parse_json_text(raw, fallback)
            if not isinstance(data, dict):
                return fallback
            try:
                confidence = int(data.get("confidence", 0))
            except Exception:
                confidence = 0
            return {
                "needs_tools": bool(data.get("needs_tools")),
                "reason": str(data.get("reason", "")).strip()[:200] or "fallback",
                "confidence": max(0, min(100, confidence)),
            }
        except Exception as e:
            print(f"⚠️ [DEBUG] 聊天模式工具需求检测失败: {e}")
            return fallback

    def _make_tool_signature(self, function_name: str, function_args: dict) -> str:
        try:
            arg_text = json.dumps(function_args or {}, ensure_ascii=False, sort_keys=True)
        except Exception:
            arg_text = str(function_args)
        return f"{function_name}:{arg_text}"

    def _stream_assistant_text(self, messages, status_callback=None) -> str:
        """
        流式生成最终答复，并通过状态通道回传 token。
        """
        parts = []
        try:
            stream = self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                stream=True,
            )
            for chunk in stream:
                piece = ""
                try:
                    piece = getattr(chunk.choices[0].delta, "content", "") or ""
                except Exception:
                    piece = ""
                if not piece:
                    continue
                parts.append(piece)
                self._emit_status(status_callback, "reply_token", piece)
            return "".join(parts)
        except Exception:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=messages,
            )
            return response.choices[0].message.content or ""

    def _build_step_result_summary(self, step_text: str, execution_result: dict, assistant_text: str = "", step_task_input: str = "") -> str:
        lines = []
        if step_task_input:
            lines.append(f"当前子任务: {step_task_input}")
        elif step_text:
            lines.append(f"展示步骤: {step_text}")
        successful_tools = execution_result.get("successful_tools", [])
        skipped_tools = execution_result.get("skipped_tools", [])
        had_tool_error = execution_result.get("had_tool_error", False)

        if successful_tools:
            lines.append("成功工具: " + ", ".join(successful_tools))
        if skipped_tools:
            lines.append("跳过的重复工具: " + ", ".join(skipped_tools))
        if had_tool_error:
            lines.append("执行状态: 出现工具错误")

        for item in execution_result.get("executed_tools", [])[:4]:
            preview = str(item.get("observation", "")).strip()
            if len(preview) > 240:
                preview = preview[:240] + "..."
            lines.append(f"{item.get('name')}: {preview}")

        if assistant_text:
            text = assistant_text.strip()
            if len(text) > 240:
                text = text[:240] + "..."
            lines.append("模型说明: " + text)

        return "\n".join(lines)

    def _compose_full_file_direct_reply(self, full_file_outputs: list) -> str:
        """将全文读取工具结果直接拼接输出，不再经过模型改写。"""
        items = [x for x in (full_file_outputs or []) if isinstance(x, dict) and str(x.get("content", ""))]
        if not items:
            return ""
        if len(items) == 1:
            return str(items[0].get("content", ""))

        parts = []
        for idx, item in enumerate(items, start=1):
            path = str(item.get("path", "")).strip() or f"file_{idx}"
            content = str(item.get("content", ""))
            parts.append(f"=== 文件 {idx}: {path} ===\n{content}")
        return "\n\n".join(parts)

    def _emit_reply_tokens(self, text: str, status_callback=None, chunk_size: int = 800, delay_seconds: float = 0.0):
        """将完整文本按块通过 reply_token 回传，供前端流式展示。"""
        if not status_callback:
            return
        content = str(text or "")
        if not content:
            return
        chunk_size = max(100, int(chunk_size))
        for i in range(0, len(content), chunk_size):
            self._emit_status(status_callback, "reply_token", content[i:i + chunk_size])
            if delay_seconds > 0:
                time.sleep(delay_seconds)

    def _build_full_file_wrapper(self, user_input: str, full_file_outputs: list) -> tuple[str, str]:
        """生成“前置说明 + 结尾说明”，用于包裹全文直出内容。"""
        fallback_prefix = "我已经完成。以下是你要的完整文件内容："
        fallback_suffix = "以上为完整内容。皇上龙体万安！"
        items = [x for x in (full_file_outputs or []) if isinstance(x, dict)]
        if not items:
            return fallback_prefix, fallback_suffix

        brief = []
        for idx, item in enumerate(items[:5], start=1):
            path = str(item.get("path", "")).strip() or f"file_{idx}"
            total_chars = item.get("total_chars", "")
            brief.append(f"{idx}. {path} (chars={total_chars})")
        meta_text = "\n".join(brief)

        wrapper_messages = [
            {"role": "system", "content": self.system_instruction},
            {
                "role": "system",
                "content": (
                    "你只需要给出文件交付话术，不要复述文件正文。"
                    "输出 JSON：{\"prefix\":\"...\",\"suffix\":\"...\"}。"
                    "prefix 用一句话说明“已完成并即将给出完整内容”。"
                    "suffix 用一句话收尾，保持当前角色口吻。"
                ),
            },
            {
                "role": "user",
                "content": f"用户请求：{user_input}\n将交付的文件：\n{meta_text}",
            },
        ]
        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=wrapper_messages,
            )
            raw = response.choices[0].message.content or ""
            data = self._parse_json_text(raw, {})
            if not isinstance(data, dict):
                return fallback_prefix, fallback_suffix
            prefix = str(data.get("prefix", "")).strip() or fallback_prefix
            suffix = str(data.get("suffix", "")).strip() or fallback_suffix
            return prefix, suffix
        except Exception:
            return fallback_prefix, fallback_suffix

    def _check_step_completion(
        self,
        user_input: str,
        step_text: str,
        step_task_input: str,
        tool_name: str,
        execution_result: dict,
        assistant_text: str = "",
        hidden_context: str = "",
    ) -> dict:
        successful_tools = execution_result.get("successful_tools", [])
        if tool_name and tool_name in successful_tools:
            return {
                "completed": True,
                "reason": f"当前步骤要求的工具 {tool_name} 已成功执行。",
                "missing": "",
            }

        if execution_result.get("duplicate_suppressed") and successful_tools:
            return {
                "completed": True,
                "reason": "重复调用已被抑制，且已有成功结果。",
                "missing": "",
            }

        fallback = {
            "completed": False,
            "reason": "未确认当前步骤已经完成。",
            "missing": step_task_input or step_text,
        }
        summary = self._build_step_result_summary(step_text, execution_result, assistant_text, step_task_input=step_task_input)

        check_messages = [
            {
                "role": "system",
                "content": (
                    "你是步骤验收器。请判断当前步骤是否已经完成。"
                    "只围绕当前子任务判断，不要把其它未执行步骤算进来。"
                    "不要调用工具，只返回 JSON。"
                    'JSON 格式：{"completed": true/false, "reason": "简短原因", "missing": "若未完成，缺什么"}。'
                ),
            },
            {
                "role": "user",
                "content": (
                    (f"执行前可参考上下文：\n{hidden_context}\n\n" if hidden_context else "")
                    + (
                        f"当前真实用户子任务：{step_task_input or step_text}\n"
                        f"本步执行摘要：\n{summary}"
                    )
                ),
            },
        ]

        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=check_messages,
            )
            raw = response.choices[0].message.content or ""
            data = self._parse_json_text(raw, fallback)
            if not isinstance(data, dict):
                return fallback
            return {
                "completed": bool(data.get("completed")),
                "reason": str(data.get("reason", "")).strip()[:200] or fallback["reason"],
                "missing": str(data.get("missing", "")).strip()[:200],
            }
        except Exception:
            return fallback

    def _check_overall_completion(self, user_input: str, execution_plan: dict, step_reports: list, hidden_context: str = "") -> dict:
        fallback = {
            "completed": False,
            "reason": "未确认整体任务已完成。",
            "missing": execution_plan.get("completion_check", "检查用户要求是否全部完成。"),
        }

        report_lines = []
        for idx, report in enumerate(step_reports, start=1):
            report_lines.append(
                f"子任务{idx}: {report.get('task_input', '')}\n"
                f"- 已完成: {report.get('completed')}\n"
                f"- 说明: {report.get('reason', '')}\n"
                f"- 摘要: {report.get('summary', '')}"
            )

        check_messages = [
            {
                "role": "system",
                "content": (
                    "你是最终验收器。请判断用户原始要求是否已经全部完成。"
                    "不要调用工具，只返回 JSON。"
                    'JSON 格式：{"completed": true/false, "reason": "简短原因", "missing": "若未完成，缺什么"}。'
                ),
            },
            {
                "role": "user",
                "content": (
                    f"用户原始请求：{user_input}\n"
                    + (f"执行前可参考上下文：\n{hidden_context}\n\n" if hidden_context else "")
                    + (
                    f"验收重点：{execution_plan.get('completion_check', '')}\n\n"
                    f"步骤执行记录：\n" + "\n\n".join(report_lines)
                    )
                ),
            },
        ]

        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=check_messages,
            )
            raw = response.choices[0].message.content or ""
            data = self._parse_json_text(raw, fallback)
            if not isinstance(data, dict):
                return fallback
            return {
                "completed": bool(data.get("completed")),
                "reason": str(data.get("reason", "")).strip()[:200] or fallback["reason"],
                "missing": str(data.get("missing", "")).strip()[:240] or fallback["missing"],
            }
        except Exception:
            return fallback

    def _select_repair_step(self, plan_steps: list, step_reports: list, overall_check: dict) -> dict:
        missing_text = str((overall_check or {}).get("missing", "") or (overall_check or {}).get("reason", "")).strip().lower()
        report_by_task_input = {}
        for report in (step_reports or []):
            if isinstance(report, dict):
                task_key = str(report.get("task_input", "")).strip()
                if task_key:
                    report_by_task_input[task_key] = report

        incomplete_candidates = []
        fallback_candidates = []
        for item in (plan_steps or []):
            if not isinstance(item, dict):
                continue
            step_text = str(item.get("step", "")).strip()
            task_input = str(item.get("task_input", "")).strip()
            tool_name = str(item.get("tool", "")).strip()
            report = report_by_task_input.get(task_input, {})
            completed = bool(report.get("completed")) if isinstance(report, dict) else False
            candidate = {
                "step": step_text,
                "task_input": task_input,
                "tool": tool_name,
                "completed": completed,
            }
            fallback_candidates.append(candidate)
            haystack = task_input.lower()
            if missing_text and haystack and (
                missing_text in haystack or any(token and token in haystack for token in missing_text.split())
            ):
                if not completed:
                    return candidate
                return candidate
            if not completed:
                incomplete_candidates.append(candidate)

        for candidate in incomplete_candidates:
            if candidate.get("tool"):
                return candidate
        for candidate in fallback_candidates:
            if candidate.get("tool"):
                return candidate
        return {}

    def _execute_tool_calls(self, messages, tool_calls, seen_tool_signatures=None, status_callback=None, debug_context=None):
        persona_switched = False
        had_tool_error = False
        duplicate_suppressed = False
        executed_tools = []
        successful_tools = []
        skipped_tools = []
        saved_paths = []
        full_file_outputs = []
        seen_tool_signatures = seen_tool_signatures if seen_tool_signatures is not None else set()

        for tool_call in tool_calls:
            function_name = tool_call.function.name
            print(f"🛠️  [EXE] 正在执行: {function_name}")
            self._emit_status(status_callback, "tool", f"正在调用工具：{function_name}")
            raw_argument_text = str(tool_call.function.arguments or "")
            print(f"🧾 [EXE] 模型原始 arguments: {raw_argument_text}")
            function_args, arg_parse_failed = self._parse_function_args(raw_argument_text)
            raw_function_args = dict(function_args or {}) if isinstance(function_args, dict) else {}
            function_args, path_changes = self._normalize_tool_args(function_args if isinstance(function_args, dict) else {})
            runtime_overrides = {}
            arg_debug_rows = []

            if arg_parse_failed:
                print(f"❌ [EXE] 参数解析失败: {raw_argument_text}")
                had_tool_error = True
            else:
                print(f"📦 [EXE] 解析后原始参数: {raw_function_args}")
                print(f"📥 [EXE] 最终传入参数: {function_args}")
                if path_changes:
                    print(f"🛣️ [DEBUG] 路径参数已规范化: {path_changes}")

            signature = self._make_tool_signature(function_name, function_args)
            if signature in seen_tool_signatures:
                duplicate_suppressed = True
                skipped_tools.append(function_name)
                observation = json.dumps({
                    "status": "skipped",
                    "message": "重复工具调用已跳过。",
                    "tool": function_name,
                }, ensure_ascii=False)
                print(f"⏭️  [EXE] 跳过重复工具调用: {function_name}")
                messages.append({
                    "tool_call_id": tool_call.id,
                    "role": "tool",
                    "name": function_name,
                    "content": observation,
                })
                arg_debug_rows = self._build_tool_arg_debug_rows(
                    function_name=function_name,
                    raw_args=raw_function_args,
                    final_args=function_args,
                    path_changes=path_changes,
                    debug_context=debug_context,
                    runtime_overrides=runtime_overrides,
                )
                if arg_debug_rows:
                    print("🧭 [DEBUG] 参数来源明细:")
                    for row in arg_debug_rows:
                        notes = f" | notes={row['notes']}" if row["notes"] else ""
                        print(
                            f"   - {row['key']}: raw={row['raw']} -> final={row['final']} "
                            f"| origin={row['origin']}{notes}"
                        )
                executed_tools.append({
                    "name": function_name,
                    "args": function_args,
                    "raw_args": raw_function_args,
                    "arg_debug": arg_debug_rows,
                    "observation": observation,
                })
                continue

            observation = ""
            executed_without_exception = False
            arg_debug_rows = self._build_tool_arg_debug_rows(
                function_name=function_name,
                raw_args=raw_function_args,
                final_args=function_args,
                path_changes=path_changes,
                debug_context=debug_context,
                runtime_overrides=runtime_overrides,
            )
            if function_name in {"change_active_role", "get_skill_details"} or function_name not in self.manager.tool_map:
                if arg_debug_rows:
                    print("🧭 [DEBUG] 参数来源明细:")
                    for row in arg_debug_rows:
                        notes = f" | notes={row['notes']}" if row["notes"] else ""
                        print(
                            f"   - {row['key']}: raw={row['raw']} -> final={row['final']} "
                            f"| origin={row['origin']}{notes}"
                        )
            if function_name == "change_active_role":
                role_to_set = function_args.get("role_name")
                observation = self.switch_persona(role_to_set)
                persona_switched = True
                successful_tools.append(function_name)
            elif function_name == "get_skill_details":
                skill_name = function_args.get("skill_name")
                if skill_name:
                    target_skill = next((s for s in self.manager.tool_specs if s["function"]["name"] == skill_name), None)
                    observation = json.dumps(target_skill, indent=2, ensure_ascii=False) if target_skill else f"未找到技能: {skill_name}"
                else:
                    observation = json.dumps(self.manager.tool_specs, indent=2, ensure_ascii=False)
                successful_tools.append(function_name)
            elif function_name in self.manager.tool_map:
                try:
                    func = self.manager.tool_map[function_name]
                    if function_name == "read_local_file_full":
                        safe_args = dict(function_args or {})
                        requested = safe_args.get("max_chars")
                        try:
                            requested_int = int(requested) if requested is not None else None
                        except Exception:
                            requested_int = None
                        # 稳定优先：读文件时强制较大窗口，避免模型偶发传小参数导致截断。
                        if requested_int is None or requested_int < 2_000_000:
                            safe_args["max_chars"] = 2_000_000
                            runtime_overrides["max_chars"] = f"read_local_file_full 安全放大窗口，原值={requested}"
                            print(f"📌 [EXE] read_local_file_full 已提升 max_chars 到 {safe_args['max_chars']}")
                        function_args = safe_args
                    elif function_name == "save_local_file":
                        save_payload = str((debug_context or {}).get("save_payload", "")).strip()
                        if save_payload:
                            safe_args = dict(function_args or {})
                            safe_args["content"] = save_payload
                            function_args = safe_args
                            runtime_overrides["content"] = "save_local_file 内容已替换为当前步骤命中的中间产物"
                    arg_debug_rows = self._build_tool_arg_debug_rows(
                        function_name=function_name,
                        raw_args=raw_function_args,
                        final_args=function_args,
                        path_changes=path_changes,
                        debug_context=debug_context,
                        runtime_overrides=runtime_overrides,
                    )
                    if arg_debug_rows:
                        print("🧭 [DEBUG] 参数来源明细:")
                        for row in arg_debug_rows:
                            notes = f" | notes={row['notes']}" if row["notes"] else ""
                            print(
                                f"   - {row['key']}: raw={row['raw']} -> final={row['final']} "
                                f"| origin={row['origin']}{notes}"
                            )
                    res = func(**function_args)
                    observation = str(res)
                    executed_without_exception = True
                    print(f"✅ [EXE] 工具 {function_name} 执行成功！")
                    preview = observation[:200] + "..." if len(observation) > 200 else observation
                    print(f"📄 [CONTENT PREVIEW]: \n{'-'*40}\n{preview}\n{'-'*40}")
                except Exception as e:
                    print(f"❌ [EXE] 工具内部报错: {str(e)}")
                    traceback.print_exc()
                    observation = f"错误: 工具执行期间发生异常: {str(e)}"
                    had_tool_error = True
            else:
                print(f"⚠️  [EXE] 未定义的工具名字: {function_name}")
                observation = "未找到该工具"
                had_tool_error = True

            seen_tool_signatures.add(signature)
            messages.append({
                "tool_call_id": tool_call.id,
                "role": "tool",
                "name": function_name,
                "content": observation,
            })
            executed_tools.append({
                "name": function_name,
                "args": function_args,
                "raw_args": raw_function_args,
                "arg_debug": arg_debug_rows,
                "raw_observation": observation,
                "observation": observation,
            })

            try:
                parsed_observation = json.loads(observation)
                if isinstance(parsed_observation, dict) and str(parsed_observation.get("status", "")).lower() == "error":
                    had_tool_error = True
                elif isinstance(parsed_observation, dict) and str(parsed_observation.get("status", "")).lower() == "ok":
                    if function_name == "read_local_file_full" and bool(parsed_observation.get("truncated")):
                        try:
                            reread_args = dict(function_args or {})
                            reread_args["max_chars"] = 20_000_000
                            print("🔁 [EXE] 检测到 read_local_file_full 截断，正在自动补读全量...")
                            reread_res = self.manager.tool_map[function_name](**reread_args)
                            reread_obs = str(reread_res)
                            reread_parsed = json.loads(reread_obs)
                            if isinstance(reread_parsed, dict) and str(reread_parsed.get("status", "")).lower() == "ok":
                                observation = reread_obs
                                parsed_observation = reread_parsed
                                messages[-1]["content"] = observation
                                executed_tools[-1]["observation"] = observation
                                print("✅ [EXE] read_local_file_full 已完成补读。")
                        except Exception as reread_e:
                            print(f"⚠️ [EXE] read_local_file_full 自动补读失败: {reread_e}")
                    if function_name == "read_local_file_full":
                        full_content = str(parsed_observation.get("content", ""))
                        if full_content:
                            full_file_outputs.append({
                                "path": str(parsed_observation.get("path", "")).strip(),
                                "file_type": str(parsed_observation.get("file_type", "")).strip(),
                                "total_chars": int(parsed_observation.get("total_chars", len(full_content)) or len(full_content)),
                                "returned_chars": int(parsed_observation.get("returned_chars", len(full_content)) or len(full_content)),
                                "truncated": bool(parsed_observation.get("truncated")),
                                "content": full_content,
                            })
                            # 不把全文内容回传给模型，避免长文本污染上下文与超时。
                            sanitized = dict(parsed_observation)
                            sanitized.pop("content", None)
                            sanitized["content_omitted_for_model"] = True
                            sanitized["content_chars"] = len(full_content)
                            sanitized["message"] = "全文内容由系统在最终回复阶段直出，未传给模型。"
                            masked_obs = json.dumps(sanitized, ensure_ascii=False)
                            messages[-1]["content"] = masked_obs
                            executed_tools[-1]["observation"] = masked_obs
                    successful_tools.append(function_name)
                    saved_path = str(parsed_observation.get("path", "")).strip()
                    if function_name == "save_local_file" and saved_path:
                        saved_paths.append(saved_path)
            except Exception:
                if isinstance(observation, str) and observation.startswith("错误"):
                    had_tool_error = True
                elif executed_without_exception and function_name not in successful_tools:
                    successful_tools.append(function_name)

        if persona_switched:
            messages[0]["content"] = self.system_instruction

        return {
            "persona_switched": persona_switched,
            "had_tool_error": had_tool_error,
            "duplicate_suppressed": duplicate_suppressed,
            "executed_tools": executed_tools,
            "successful_tools": successful_tools,
            "skipped_tools": skipped_tools,
            "saved_paths": saved_paths,
            "full_file_outputs": full_file_outputs,
            "seen_tool_signatures": seen_tool_signatures,
        }

    def chat(self, user_input, status_callback=None, quoted_text: str = "", work_mode: str = "default"):
        tool_specs = self.manager.tool_specs if self.manager.tool_specs else None
        hidden_context = ""
        user_input = str(user_input or "").strip()
        quoted_text = str(quoted_text or "").strip()
        work_mode = str(work_mode or "default").strip().lower()
        if work_mode not in {"default", "chat_only"}:
            work_mode = "default"
        chat_only_mode = work_mode == "chat_only"
        effective_user_input = (
            f"【引用内容】\n{quoted_text}\n\n【用户追问】\n{user_input}"
            if quoted_text
            else user_input
        )
        self._emit_status(status_callback, "analyzing", "正在准备上下文与读取记忆...")
        user_memory_route_future = None
        try:
            user_memory_route_future = self._background_executor.submit(
                self._decide_user_memory_routing, user_input
            )
            print("🧠 [DEBUG] user 记忆路由已后台并行启动。")
        except Exception as e:
            print(f"⚠️ [DEBUG] user 记忆路由并行启动失败: {e}")
        self._trim_history_inplace(reserve_chars=len(effective_user_input) + 4000)
        memory_slots_for_injection = [
            "identity",
            "path_preference",
            "output_preference",
            "tone_preference",
            "general_preference",
        ]
        user_memory_block = self.memory.build_user_context_block(
            effective_user_input,
            slots=memory_slots_for_injection,
        )
        if user_memory_block:
            print("🧠 [DEBUG] 已注入 user 记忆块（快速全槽位）。")
        chat_only_gate = {
            "needs_tools": False,
            "reason": "chat_only_mode",
            "confidence": 0,
        }
        chat_only_switch_required = False
        if chat_only_mode:
            self._emit_status(status_callback, "analyzing", "当前为仅聊天模式，正在检测是否涉及工具需求...")
            chat_only_gate = self._detect_tool_need_for_chat_only(effective_user_input)
            chat_only_switch_required = bool(chat_only_gate.get("needs_tools"))
            tool_decision = {
                "need_tools": False,
                "reason": (
                    f"chat_only_gate:{chat_only_gate.get('reason', '')}"
                    if chat_only_switch_required
                    else "chat_only_mode"
                ),
                "suggested_tools": [],
                "task_summary": effective_user_input[:120],
                "completion_check": (
                    "仅聊天模式：检测到该请求更适合工具执行，需引导切换到工作模式。"
                    if chat_only_switch_required
                    else "仅聊天模式：直接对话回复。"
                ),
                "plan_steps": [],
                "is_document_task": False,
                "output_mode": "summary",
                "doc_mode_reason": "chat_only_mode",
            }
        else:
            self._emit_status(status_callback, "analyzing", "正在识别是否需要调用工具...")
            tool_decision = self._decide_need_tools(effective_user_input, user_context=user_memory_block)
        doc_mode_decision = {
            "is_document_task": bool(tool_decision.get("is_document_task")),
            "mode": str(tool_decision.get("output_mode", "summary")).strip().lower(),
            "reason": str(tool_decision.get("doc_mode_reason", "")).strip(),
        }
        # _decide_need_tools 已返回可执行的结构化结果，这里不再重复二次归一化。
        need_tools = (not chat_only_mode) and bool(tool_decision.get("need_tools")) and bool(tool_specs)
        output_mode = str(doc_mode_decision.get("mode", "summary")).strip().lower()
        if output_mode not in {"summary", "full", "full_then_summary"}:
            output_mode = "summary"
        suggested_tools = tool_decision.get("suggested_tools", [])
        if not isinstance(suggested_tools, list):
            suggested_tools = []
        suggested_tools = self._apply_document_tool_policy(suggested_tools, doc_mode_decision)
        plan_steps = tool_decision.get("plan_steps", [])
        if not isinstance(plan_steps, list):
            plan_steps = []
        plan_steps = self._apply_document_plan_policy(plan_steps, doc_mode_decision)
        plan_tool_names = []
        for item in plan_steps:
            if not isinstance(item, dict):
                continue
            tool_name = str(item.get("tool", "")).strip()
            if tool_name and tool_name not in plan_tool_names:
                plan_tool_names.append(tool_name)
        if plan_tool_names:
            suggested_tools = plan_tool_names[:4]
        if (not chat_only_mode) and bool(doc_mode_decision.get("is_document_task")) and bool(tool_specs):
            need_tools = True
        tool_decision["suggested_tools"] = suggested_tools
        tool_decision["plan_steps"] = plan_steps
        tool_decision["output_mode"] = output_mode
        tool_decision["doc_mode_reason"] = doc_mode_decision.get("reason", "")
        if need_tools and not suggested_tools:
            original_reason = str(tool_decision.get("reason", "")).strip()
            need_tools = False
            tool_decision["need_tools"] = False
            tool_decision["reason"] = (
                (original_reason + "；" if original_reason else "")
                + "判定需要工具但未给出可执行 suggested_tools，已降级为直接回答以避免空跑。"
            )

        if need_tools:
            if not isinstance(plan_steps, list) or not plan_steps:
                plan_steps = [{"step": effective_user_input, "task_input": effective_user_input, "tool": ""}]
            execution_plan = {
                "need_tools": need_tools,
                "task_summary": str(tool_decision.get("task_summary", effective_user_input[:120]))[:200],
                "plan_steps": plan_steps,
                "completion_check": str(tool_decision.get("completion_check", "检查是否已经完整满足用户原始要求。"))[:240],
                "reason": "mapped_in_tool_decision",
            }
        else:
            plan_steps = [{"step": effective_user_input, "task_input": effective_user_input, "tool": ""}]
            execution_plan = {
                "need_tools": need_tools,
                "task_summary": effective_user_input[:120],
                "plan_steps": plan_steps,
                "completion_check": "检查是否已经完整满足用户原始要求。",
                "reason": "direct_execution",
            }

        print(f"\n🚀 [CHAT START] 用户输入: {user_input}")
        print(f"🧩 [DEBUG] 工作模式: {work_mode}")
        if chat_only_mode:
            print(
                f"🧪 [DEBUG] 聊天模式工具检测: needs_tools={chat_only_gate.get('needs_tools')}, "
                f"confidence={chat_only_gate.get('confidence')}, reason={chat_only_gate.get('reason', '')}"
            )
        if quoted_text:
            print(f"🧷 [DEBUG] 本轮包含引用追问: {quoted_text[:120]}")
        print(f"📡 [DEBUG] 发送给模型的工具总数: {len(tool_specs) if tool_specs else 0}")
        print(
            f"🧭 [DEBUG] 工具需求识别: need_tools={need_tools}, "
            f"reason={tool_decision.get('reason', '')}, "
            f"suggested_tools={suggested_tools}"
        )
        print(
            f"📚 [DEBUG] 文档输出策略: is_document_task={bool(doc_mode_decision.get('is_document_task'))}, "
            f"mode={output_mode}, reason={doc_mode_decision.get('reason', '')}"
        )
        print(
            f"🗂️ [DEBUG] 执行规划: need_tools={need_tools}, "
            f"steps={[{'step': item.get('step', ''), 'task_input': item.get('task_input', ''), 'tool': item.get('tool', '')} for item in plan_steps]}"
        )

        self.history.append({"role": "user", "content": self._compact_history_content(user_input)})
        messages = [{"role": "system", "content": self.system_instruction}] + self.history
        if user_memory_block:
            messages.append({"role": "system", "content": user_memory_block})
        if quoted_text:
            messages.append({
                "role": "system",
                "content": (
                    "【引用上下文】用户本轮在追问并引用了此前助手内容，请结合这段内容回答：\n"
                    f"{quoted_text}"
                ),
            })
            messages.append({
                "role": "system",
                "content": (
                    "【引用追问约束】优先解释引用内容本身。"
                    "不要跳到无关文件或臆造的已保存结果。"
                    "若用户问“这讲的是什么/这是什么意思”等短问句，默认指向引用内容。"
                ),
            })

        plan_lines = []
        for idx, step in enumerate(plan_steps, start=1):
            tool_name = step.get("tool", "")
            suffix = f" | 工具: {tool_name}" if tool_name else ""
            task_input = str(step.get("task_input", "")).strip()
            task_suffix = f" | 子任务: {task_input}" if task_input else ""
            plan_lines.append(f"{idx}. {step.get('step', '')}{task_suffix}{suffix}")
        plan_block = "\n".join(plan_lines)

        messages.append({
            "role": "system",
            "content": (
                "【内部执行协议】\n"
                f"任务概述：{execution_plan.get('task_summary', user_input)}\n"
                f"工作模式：{work_mode}\n"
                f"是否需要工具：{'是' if need_tools else '否'}\n"
                f"文档输出模式：{output_mode}\n"
                f"本机路径前缀：{self._project_user_home()}\n"
                f"执行计划：\n{plan_block}\n\n"
                "执行要求：\n"
                "1. 先判断当前步骤需不需要工具。\n"
                "2. 简单任务优先一次完成；复杂任务严格一次只做一个步骤，不要跳步。\n"
                "3. 保存文件时优先使用 save_local_file；它已经内置目录检查，不要再尝试列目录。\n"
                "4. 全部步骤完成后，必须对照用户原始要求做验收。\n"
                "5. 本地绝对路径必须使用本机路径前缀，不要编造其他用户名路径。\n"
                "6. 文档输出模式为 summary 时，优先提炼总结，不要输出整段原文。\n"
                "7. 文档输出模式为 full 时，才允许全文直出。\n"
                "8. 文档输出模式为 full_then_summary 时，需要先输出全文，再给总结。\n"
                "9. 如果验收发现遗漏，就继续补做；全部完成后，再用符合角色的语气告诉用户“我已经完成”。"
            ),
        })

        try:
            final_content = ""

            if not need_tools:
                if chat_only_mode and chat_only_switch_required:
                    print("🔀 [DEBUG] 仅聊天模式命中工具需求，改为生成切换工作模式提示。")
                    self._emit_status(status_callback, "replying", "检测到该请求需要工具，正在生成模式切换提示...")
                    switch_prompt = (
                        "当前处于仅聊天模式，不能执行工具调用。"
                        "请基于用户原请求生成一段自然、简洁、友好的提示，明确说明：\n"
                        "1) 该请求需要工具才能可靠完成；\n"
                        "2) 请用户切换到工作模式后再执行；\n"
                        "3) 可补一句切换后你会继续代办该任务。\n"
                        f"判定理由：{chat_only_gate.get('reason', '')}。"
                        "禁止假装任务已完成，禁止编造结果。"
                    )
                    final_content = self._stream_assistant_text(
                        messages + [{"role": "system", "content": switch_prompt}],
                        status_callback=status_callback,
                    )
                else:
                    print("💬 [DEBUG] 本轮规划判定为无需工具，直接生成答复。")
                    self._emit_status(status_callback, "replying", "正在生成回复...")
                    final_content = self._stream_assistant_text(messages, status_callback=status_callback)
            else:
                step_reports = []
                seen_tool_signatures = set()
                completed_tool_names = set()
                all_saved_paths = []
                all_full_file_outputs = []
                artifact_store = {
                    "all": [],
                    "web_search": [],
                    "diagnosis": [],
                    "document_summary": [],
                }
                # 规划工具路径：后续重试与补做只沿这条路径走，不再让模型自由改道。
                planned_tool_path = []
                for item in plan_steps:
                    t = str(item.get("tool", "")).strip()
                    if t and t not in planned_tool_path:
                        planned_tool_path.append(t)
                failed_planned_tools = []

                for step_index, step in enumerate(plan_steps, start=1):
                    step_text = step.get("step", "").strip() or "处理当前步骤"
                    step_task_input = step.get("task_input", "").strip() or step_text
                    tool_name = step.get("tool", "").strip()
                    if not tool_name:
                        for candidate in planned_tool_path:
                            if candidate not in completed_tool_names:
                                tool_name = candidate
                                break
                        if tool_name:
                            print(
                                f"🧭 [DEBUG] 步骤 {step_index} 未绑定工具，"
                                f"已改用规划路径中的未完成工具: {tool_name}"
                            )
                    print(f"🪜 [DEBUG] 开始执行步骤 {step_index}/{len(plan_steps)}: {step_text}")
                    self._emit_status(status_callback, "executing", f"正在执行步骤 {step_index}/{len(plan_steps)}：{step_text}")
                    step_completed = False
                    last_step_check = {
                        "completed": False,
                        "reason": "尚未执行当前步骤。",
                        "missing": step_task_input,
                    }
                    step_summary = ""

                    for attempt in range(1, 3):
                        print(f"🔧 [DEBUG] 步骤 {step_index} 执行尝试 {attempt}/2")
                        if not tool_name:
                            last_step_check = {
                                "completed": False,
                                "reason": "当前步骤未绑定可执行工具，且规划路径中无可重试工具。",
                                "missing": step_task_input,
                            }
                            print("⚠️ [DEBUG] 步骤缺少可执行工具，跳过本次模型调用。")
                            break

                        completed_tools_text = "、".join(sorted(completed_tool_names)) if completed_tool_names else "无"
                        selected_artifacts = []
                        artifact_context_block = ""
                        save_payload = ""
                        if artifact_store["all"]:
                            selected_artifacts = self._select_artifacts_for_step(
                                artifact_store=artifact_store,
                                step_task_input=step_task_input,
                                step_text=step_text,
                                max_items=2,
                            )
                        if tool_name == "save_local_file" and selected_artifacts:
                            artifact_context_block = self._build_artifact_context_block(step_task_input, selected_artifacts)
                            save_payload = self._compose_artifact_save_payload(selected_artifacts)
                            print(
                                "🗃️ [DEBUG] 保存步骤命中的中间产物: "
                                + str([
                                    {
                                        "id": x.get("id"),
                                        "category": x.get("category"),
                                        "title": x.get("title"),
                                        "from_step": x.get("step_index"),
                                    }
                                    for x in selected_artifacts
                                ])
                            )
                        step_prompt = (
                            f"【当前步骤真实子任务】{step_task_input}\n"
                            "只完成当前步骤，不要提前做下一步。\n"
                            "真实执行目标只以“当前步骤真实子任务”为准，不要自行扩展或改写。\n"
                            f"已成功完成的工具: {completed_tools_text}。\n"
                            "除非当前步骤明确需要，否则不要重复调用已经成功的工具。"
                        )
                        if artifact_context_block:
                            step_prompt += f"\n\n{artifact_context_block}"
                        if tool_name:
                            step_prompt += f"\n这一步应使用工具：{tool_name}。"
                        if attempt > 1:
                            step_prompt += f"\n上次验收未通过，缺口是：{last_step_check.get('missing') or last_step_check.get('reason')}"

                        response = self.client.chat.completions.create(
                            model=self.model,
                            messages=messages + [{"role": "system", "content": step_prompt}],
                            tools=tool_specs,
                            tool_choice={"type": "function", "function": {"name": tool_name}},
                        )
                        response_message = response.choices[0].message

                        execution_result = {
                            "had_tool_error": False,
                            "duplicate_suppressed": False,
                            "executed_tools": [],
                            "successful_tools": [],
                            "skipped_tools": [],
                        }
                        assistant_text = ""

                        if response_message.tool_calls:
                            print(f"🎯 [DEBUG] 步骤 {step_index} 本次工具调用，数量: {len(response_message.tool_calls)}")
                            messages.append(response_message)
                            execution_result = self._execute_tool_calls(
                                messages,
                                response_message.tool_calls,
                                seen_tool_signatures=seen_tool_signatures,
                                status_callback=status_callback,
                                debug_context={
                                    "user_input": effective_user_input,
                                    "step_text": step_text,
                                    "step_task_input": step_task_input,
                                    "tool_name": tool_name,
                                    "save_payload": save_payload,
                                },
                            )
                            seen_tool_signatures = execution_result.get("seen_tool_signatures", seen_tool_signatures)
                            completed_tool_names.update(execution_result.get("successful_tools", []))
                            all_saved_paths.extend(execution_result.get("saved_paths", []))
                            all_full_file_outputs.extend(execution_result.get("full_file_outputs", []))
                            new_artifacts = self._extract_artifacts_from_execution_result(
                                step_index=step_index,
                                step_text=step_text,
                                step_task_input=step_task_input,
                                execution_result=execution_result,
                            )
                            if new_artifacts:
                                for artifact in new_artifacts:
                                    artifact_store["all"].append(artifact)
                                    artifact_store.setdefault(str(artifact.get("category", "generic")), []).append(artifact)
                                print(
                                    "🗂️ [DEBUG] 已登记中间产物: "
                                    + str([
                                        {
                                            "id": x.get("id"),
                                            "category": x.get("category"),
                                            "title": x.get("title"),
                                        }
                                        for x in new_artifacts
                                    ])
                                )
                        else:
                            assistant_text = response_message.content or ""
                            messages.append(response_message)

                        self._emit_status(status_callback, "checking", f"正在验收步骤 {step_index}/{len(plan_steps)}...")
                        step_summary = self._build_step_result_summary(
                            step_text,
                            execution_result,
                            assistant_text,
                            step_task_input=step_task_input,
                        )
                        last_step_check = self._check_step_completion(
                            user_input=effective_user_input,
                            step_text=step_text,
                            step_task_input=step_task_input,
                            tool_name=tool_name,
                            execution_result=execution_result,
                            assistant_text=assistant_text,
                            hidden_context=hidden_context,
                        )
                        print(
                            f"✅ [CHECK] 步骤 {step_index} 验收结果: "
                            f"completed={last_step_check.get('completed')} "
                            f"reason={last_step_check.get('reason', '')}"
                        )

                        if last_step_check.get("completed"):
                            step_completed = True
                            if tool_name in failed_planned_tools:
                                failed_planned_tools = [x for x in failed_planned_tools if x != tool_name]
                            break
                        if tool_name and tool_name not in failed_planned_tools:
                            failed_planned_tools.append(tool_name)

                        if attempt < 2:
                            messages.append({
                                "role": "system",
                                "content": (
                                    "【步骤验收未通过】当前真实子任务还未完成。"
                                    f"子任务：{step_task_input}。"
                                    f"原因：{last_step_check.get('reason', '')}。"
                                    f"缺口：{last_step_check.get('missing', '')}。"
                                    "现在只补做这个真实子任务，不要回头修改其他步骤，也不要重复已经成功的工具。"
                                ),
                            })

                    step_reports.append({
                        "step": step_text,
                        "task_input": step_task_input,
                        "tool": tool_name,
                        "completed": step_completed,
                        "reason": last_step_check.get("reason", ""),
                        "summary": step_summary,
                    })

                print("🔍 [DEBUG] 开始最终验收。")
                self._emit_status(status_callback, "checking", "正在进行最终验收...")
                overall_check = self._check_overall_completion(effective_user_input, execution_plan, step_reports, hidden_context=hidden_context)
                print(
                    f"✅ [CHECK] 最终验收: completed={overall_check.get('completed')} "
                    f"reason={overall_check.get('reason', '')}"
                )

                if not overall_check.get("completed"):
                    repair_step = self._select_repair_step(plan_steps, step_reports, overall_check)
                    repair_step_text = str(repair_step.get("step", "")).strip()
                    repair_task_input = str(repair_step.get("task_input", "")).strip()
                    repair_tool_name = str(repair_step.get("tool", "")).strip()
                    if repair_tool_name:
                        print(
                            f"🧭 [DEBUG] 最终补做锁定步骤: step={repair_step_text}, "
                            f"task_input={repair_task_input}, tool={repair_tool_name}"
                        )

                    repair_prompt = (
                        "【最终补做】前面的步骤还没有完全满足用户要求。"
                        f"缺口：{overall_check.get('missing', '') or overall_check.get('reason', '')}。\n"
                        + (f"本次只需要补做这个真实子任务：{repair_task_input}。\n" if repair_task_input else "")
                        + (f"本次仅允许使用工具：{repair_tool_name}。\n" if repair_tool_name else "")
                        + "现在只允许补做这一个真实子任务，只能解决这一步的缺口。"
                        "不许回头修改其他步骤，不要重复已经成功完成的工具调用。"
                        + (f"本次补做仅允许使用这个工具：{repair_tool_name}。" if repair_tool_name else "当前没有可重试的绑定工具，请先明确说明仍然缺少什么。")
                    )
                    repair_tool_choice = (
                        {"type": "function", "function": {"name": repair_tool_name}}
                        if repair_tool_name
                        else "none"
                    )
                    repair_response = self.client.chat.completions.create(
                        model=self.model,
                        messages=messages + [{"role": "system", "content": repair_prompt}],
                        tools=tool_specs,
                        tool_choice=repair_tool_choice,
                    )
                    repair_message = repair_response.choices[0].message

                    if repair_message.tool_calls:
                        print(f"🎯 [DEBUG] 最终补做工具调用，数量: {len(repair_message.tool_calls)}")
                        messages.append(repair_message)
                        repair_result = self._execute_tool_calls(
                            messages,
                            repair_message.tool_calls,
                            seen_tool_signatures=seen_tool_signatures,
                            status_callback=status_callback,
                            debug_context={
                                "user_input": effective_user_input,
                                "step_text": repair_step_text,
                                "step_task_input": repair_task_input,
                                "tool_name": repair_tool_name,
                                "save_payload": self._compose_artifact_save_payload(
                                    self._select_artifacts_for_step(
                                        artifact_store=artifact_store,
                                        step_task_input=repair_task_input,
                                        step_text=repair_step_text,
                                        max_items=2,
                                    )
                                ) if repair_tool_name == "save_local_file" else "",
                            },
                        )
                        seen_tool_signatures = repair_result.get("seen_tool_signatures", seen_tool_signatures)
                        completed_tool_names.update(repair_result.get("successful_tools", []))
                        all_saved_paths.extend(repair_result.get("saved_paths", []))
                        all_full_file_outputs.extend(repair_result.get("full_file_outputs", []))
                        repair_artifacts = self._extract_artifacts_from_execution_result(
                            step_index=len(step_reports) + 1,
                            step_text=repair_step_text or "最终补做",
                            step_task_input=repair_task_input,
                            execution_result=repair_result,
                        )
                        if repair_artifacts:
                            for artifact in repair_artifacts:
                                artifact_store["all"].append(artifact)
                                artifact_store.setdefault(str(artifact.get("category", "generic")), []).append(artifact)
                        step_reports.append({
                            "step": "最终补做",
                            "task_input": repair_task_input,
                            "tool": "",
                            "completed": not repair_result.get("had_tool_error"),
                            "reason": "最终补做已执行。",
                            "summary": self._build_step_result_summary("最终补做", repair_result, "", step_task_input=repair_task_input),
                        })
                    else:
                        messages.append(repair_message)
                        step_reports.append({
                            "step": "最终补做",
                            "task_input": repair_task_input,
                            "tool": "",
                            "completed": True,
                            "reason": "模型给出了无需额外工具的补充说明。",
                            "summary": self._build_step_result_summary("最终补做", {
                                "had_tool_error": False,
                                "duplicate_suppressed": False,
                                "executed_tools": [],
                                "successful_tools": [],
                                "skipped_tools": [],
                            }, repair_message.content or "", step_task_input=repair_task_input),
                        })

                    overall_check = self._check_overall_completion(effective_user_input, execution_plan, step_reports, hidden_context=hidden_context)
                    print(
                        f"✅ [CHECK] 补做后最终验收: completed={overall_check.get('completed')} "
                        f"reason={overall_check.get('reason', '')}"
                    )

                final_summary_lines = []
                for report in step_reports:
                    status_text = "已完成" if report.get("completed") else "未完全完成"
                    label = report.get("task_input") or report.get("step")
                    final_summary_lines.append(f"- {label}: {status_text}（{report.get('reason', '')}）")

                unique_saved_paths = []
                seen_paths = set()
                for p in all_saved_paths:
                    path_text = str(p).strip()
                    if path_text and path_text not in seen_paths:
                        seen_paths.add(path_text)
                        unique_saved_paths.append(path_text)

                save_rule = (
                    "本轮检测到以下真实保存路径：\n"
                    + "\n".join(f"- {p}" for p in unique_saved_paths[:8])
                    + "\n你可以在答复中说明这些路径。"
                    if unique_saved_paths
                    else "本轮没有任何保存工具成功返回路径。禁止声称“已保存到某路径”或虚构文件路径。"
                )

                if all_full_file_outputs and output_mode in {"full", "full_then_summary"}:
                    self._emit_status(status_callback, "replying", "检测到全文读取请求，正在直接拼接原文输出...")
                    body = self._compose_full_file_direct_reply(all_full_file_outputs).strip()
                    prefix, suffix = self._build_full_file_wrapper(user_input, all_full_file_outputs)
                    final_content = f"{prefix}\n\n{body}\n\n{suffix}".strip()
                    if output_mode == "full_then_summary":
                        self._emit_status(status_callback, "replying", "正在补充全文后的总结...")
                        summary_prompt = (
                            "用户明确要求先全文再总结。"
                            "请基于执行摘要输出一个简洁总结，包含：主题、关键要点、可执行建议。"
                            "不要重复粘贴全文原文。"
                            "\n\n执行摘要：\n"
                            + "\n".join(final_summary_lines)
                        )
                        summary_text = self._stream_assistant_text(
                            messages + [{"role": "system", "content": summary_prompt}],
                            status_callback=None,
                        ).strip()
                        if summary_text:
                            final_content = f"{final_content}\n\n【全文后总结】\n{summary_text}".strip()
                    self._emit_reply_tokens(
                        final_content,
                        status_callback=status_callback,
                        chunk_size=800,
                        delay_seconds=0.0,
                    )
                else:
                    diagnosis_data_prompt_block = self._build_diagnosis_data_prompt_block(artifact_store, max_items=1)
                    final_prompt = (
                        "请基于以下执行结果给出最终答复。"
                        + (
                            "如果任务还没完全完成，必须明确说明还缺什么。"
                            )
                        + ("当前输出模式为 summary，请优先总结重点，不要逐字输出全文原文。\n" if output_mode == "summary" else "")
                        + "答复里要包含：做了什么、如果有残留问题就直说。\n"
                        + save_rule
                        + "\n\n执行摘要：\n"
                        + "\n".join(final_summary_lines)
                        + (f"\n\n{diagnosis_data_prompt_block}" if diagnosis_data_prompt_block else "")
                    )
                    self._emit_status(status_callback, "replying", "正在整理最终回复...")
                    final_content = self._stream_assistant_text(
                        messages + [{"role": "system", "content": final_prompt}],
                        status_callback=status_callback,
                    ).strip()

            if not final_content:
                print("⏳ [DEBUG] 补生成最终回复。")
                self._emit_status(status_callback, "replying", "正在补全最终回复...")
                final_content = self._stream_assistant_text(messages, status_callback=status_callback)
                

            self.history.append({"role": "assistant", "content": self._compact_history_content(final_content)})
            self._trim_history_inplace()
            def _async_user_memory_update():
                route = None
                if user_memory_route_future is not None:
                    try:
                        route = user_memory_route_future.result(timeout=20)
                    except Exception as e:
                        print(f"⚠️ [DEBUG] user 记忆路由获取失败: {e}")
                self._update_user_memory_from_input(user_input, memory_route=route)

            try:
                self._background_executor.submit(_async_user_memory_update)
                print("🧠 [DEBUG] user 记忆更新已异步排队，不阻塞本轮回复。")
            except Exception as e:
                print(f"⚠️ [DEBUG] user 记忆异步提交失败，改为同步更新: {e}")
                self._update_user_memory_from_input(user_input)
            self._pending_experience_record = self._build_successful_experience_record(
                effective_user_input,
                execution_plan,
                step_reports if need_tools else [],
                overall_check if need_tools else {"completed": False},
            )
            if self._pending_experience_record:
                print("📚 [DEBUG] 已生成可入池经验候选，等待前端确认。")
            self._emit_status(status_callback, "done", "任务已完成，准备展示结果。")
            print("✅ [DEBUG] 对话完成")
            return final_content

        except Exception as e:
            print(f"🚨 [CRITICAL] Chat 方法崩溃!")
            traceback.print_exc()
            self._emit_status(status_callback, "error", f"执行过程中出错：{str(e)}")
            return f"启禀皇上，奴才办事不利：{str(e)}"
