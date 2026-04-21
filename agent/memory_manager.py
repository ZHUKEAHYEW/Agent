import json
import os
import re
import time


class MemoryManager:
    def __init__(self, base_dir: str):
        self.base_dir = os.path.abspath(base_dir)
        self.memory_dir = os.path.join(self.base_dir, ".agent_memory")
        self.user_memory_path = os.path.join(self.memory_dir, "user_memory.json")
        self.exp_memory_path = os.path.join(self.memory_dir, "exp_memory.jsonl")
        self._ensure_storage()

    def _ensure_storage(self):
        os.makedirs(self.memory_dir, exist_ok=True)
        if not os.path.exists(self.user_memory_path):
            self.save_user_memory({"profile": {}, "preference": {}, "updated_at": 0})
        if not os.path.exists(self.exp_memory_path):
            with open(self.exp_memory_path, "a", encoding="utf-8"):
                pass

    def load_user_memory(self) -> dict:
        try:
            with open(self.user_memory_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                data.setdefault("profile", {})
                data.setdefault("preference", {})
                return data
        except Exception:
            pass
        return {"profile": {}, "preference": {}, "updated_at": 0}

    def save_user_memory(self, data: dict):
        payload = data if isinstance(data, dict) else {"profile": {}, "preference": {}, "updated_at": 0}
        with open(self.user_memory_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

    def merge_user_memory(self, updates: dict, source: str = "conversation") -> bool:
        if not isinstance(updates, dict):
            return False
        current = self.load_user_memory()
        changed = False
        now_ts = int(time.time())
        for group_name in ("profile", "preference"):
            patch_group = updates.get(group_name, {})
            if not isinstance(patch_group, dict):
                continue
            target_group = current.setdefault(group_name, {})
            for key, value in patch_group.items():
                field = str(key or "").strip()
                if not field:
                    continue
                if isinstance(value, dict):
                    field_value = str(value.get("value", "")).strip()
                else:
                    field_value = str(value).strip()
                if not field_value:
                    continue
                previous = target_group.get(field, {})
                previous_value = str(previous.get("value", "")).strip() if isinstance(previous, dict) else str(previous).strip()
                if previous_value == field_value:
                    continue
                target_group[field] = {
                    "value": field_value,
                    "updated_at": now_ts,
                    "source": source,
                }
                changed = True
        if changed:
            current["updated_at"] = now_ts
            self.save_user_memory(current)
        return changed

    def _build_user_field_index(self, data: dict) -> dict:
        profile = data.get("profile", {}) if isinstance(data, dict) else {}
        preference = data.get("preference", {}) if isinstance(data, dict) else {}
        return {
            "identity": [k for k in ("name", "nickname", "identity", "school", "major", "organization") if k in profile],
            "path_preference": [k for k in ("default_save_dir", "default_open_dir", "default_workspace") if k in preference],
            "output_preference": [k for k in ("reply_style", "default_doc_format", "default_output_mode") if k in preference],
            "tone_preference": [k for k in ("preferred_tone", "preferred_role_style") if k in preference],
            "general_preference": list(preference.keys()),
        }

    def _normalize_user_slots(self, slots: list[str] | tuple[str, ...] | None) -> list[str]:
        allowed = {
            "identity",
            "path_preference",
            "output_preference",
            "tone_preference",
            "general_preference",
        }
        normalized = []
        if isinstance(slots, (list, tuple)):
            for slot in slots:
                key = str(slot or "").strip()
                if key and key in allowed and key not in normalized:
                    normalized.append(key)
        if not normalized:
            normalized = ["identity", "general_preference"]
        return normalized

    def build_user_context_block(self, user_input: str, slots: list[str] | tuple[str, ...] | None = None) -> str:
        data = self.load_user_memory()
        profile = data.get("profile", {})
        preference = data.get("preference", {})
        index = self._build_user_field_index(data)
        selected_slots = self._normalize_user_slots(slots)
        lines = []
        seen = set()
        label_map = {
            "name": "用户名字",
            "nickname": "用户昵称",
            "identity": "用户身份",
            "school": "用户学校",
            "major": "用户专业",
            "organization": "用户单位",
            "default_save_dir": "默认保存位置",
            "default_open_dir": "默认打开位置",
            "default_workspace": "默认工作目录",
            "reply_style": "回复风格",
            "default_doc_format": "默认文档格式",
            "default_output_mode": "默认输出模式",
            "preferred_tone": "偏好语气",
            "preferred_role_style": "偏好角色风格",
        }
        for slot in selected_slots:
            for key in index.get(slot, []):
                if key in seen:
                    continue
                seen.add(key)
                source_group = profile if key in profile else preference
                entry = source_group.get(key, {})
                value = str(entry.get("value", "")).strip() if isinstance(entry, dict) else str(entry).strip()
                if not value:
                    continue
                lines.append(f"- {label_map.get(key, key)}: {value}")
        if not lines:
            return ""
        return "【User Memory】\n" + "\n".join(lines[:10])

    def _normalize_text(self, text: str) -> str:
        value = str(text or "").lower().strip()
        value = re.sub(r"\s+", "", value)
        value = re.sub(r"[^\w\u4e00-\u9fff]", "", value)
        return value

    def _tokenize(self, text: str) -> list[str]:
        value = str(text or "").lower()
        words = re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]", value)
        tokens = []
        ascii_tokens = []
        cjk_chars = []
        for item in words:
            if re.fullmatch(r"[a-z0-9_]+", item):
                ascii_tokens.append(item)
            else:
                cjk_chars.append(item)
        tokens.extend(ascii_tokens)
        tokens.extend(cjk_chars)
        for i in range(len(cjk_chars) - 1):
            tokens.append(cjk_chars[i] + cjk_chars[i + 1])
        return tokens[:256]

    def _collect_exp_text(self, record: dict) -> str:
        parts = [
            str(record.get("input", "")).strip(),
            str(record.get("task_summary", "")).strip(),
            str(record.get("completion_check", "")).strip(),
        ]
        for step in record.get("plan_steps", []) or []:
            if not isinstance(step, dict):
                continue
            parts.append(str(step.get("step", "")).strip())
            parts.append(str(step.get("task_input", "")).strip())
            parts.append(str(step.get("tool", "")).strip())
        return " ".join(x for x in parts if x).strip()

    def _keyword_overlap_score(self, query_text: str, record: dict) -> float:
        query_tokens = set(self._tokenize(query_text))
        if not query_tokens:
            return 0.0

        record_text = self._collect_exp_text(record)
        record_tokens = set(self._tokenize(record_text))
        if not record_tokens:
            return 0.0

        overlap = query_tokens & record_tokens
        if not overlap:
            return 0.0

        precision = len(overlap) / max(1, len(query_tokens))
        recall = len(overlap) / max(1, min(len(query_tokens), len(record_tokens)))
        score = precision * 0.7 + recall * 0.3

        normalized_query = self._normalize_text(query_text)
        normalized_record_input = self._normalize_text(record.get("input", ""))
        if normalized_query and normalized_record_input:
            if normalized_query in normalized_record_input or normalized_record_input in normalized_query:
                score += 0.15

        workflow = record.get("workflow", [])
        if isinstance(workflow, list):
            workflow_tokens = {str(x).strip().lower() for x in workflow if str(x).strip()}
            tool_hits = query_tokens & workflow_tokens
            if tool_hits:
                score += min(0.08, 0.03 * len(tool_hits))

        return round(score, 4)

    def load_exp_records(self) -> list[dict]:
        records = []
        try:
            with open(self.exp_memory_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(data, dict):
                        records.append(data)
        except Exception:
            return []
        return records

    def append_exp_record(self, record: dict):
        if not isinstance(record, dict):
            return
        with open(self.exp_memory_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def remove_exp_record(self, record_id: str) -> bool:
        target_id = str(record_id or "").strip()
        if not target_id:
            return False
        records = self.load_exp_records()
        if not records:
            return False
        kept = []
        removed = False
        for item in records:
            if not isinstance(item, dict):
                continue
            current_id = str(item.get("record_id", "")).strip()
            if current_id and current_id == target_id:
                removed = True
                continue
            kept.append(item)
        if not removed:
            return False
        with open(self.exp_memory_path, "w", encoding="utf-8") as f:
            for item in kept:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
        return True

    def retrieve_exp(self, user_input: str, top_k: int = 3) -> dict:
        text = str(user_input or "").strip()
        normalized = self._normalize_text(text)
        records = self.load_exp_records()
        if not text or not records:
            return {"mode": "none", "items": []}

        exact_hits = []
        similar_hits = []
        for record in records:
            record_input = str(record.get("input", "")).strip()
            if not record_input:
                continue
            if self._normalize_text(record_input) == normalized:
                exact_hits.append(record)
                continue
            score = self._keyword_overlap_score(text, record)
            if score >= 0.28:
                cloned = dict(record)
                cloned["_score"] = round(score, 4)
                similar_hits.append(cloned)

        if exact_hits:
            return {"mode": "exact", "items": exact_hits[:top_k]}
        similar_hits.sort(key=lambda x: float(x.get("_score", 0.0)), reverse=True)
        if similar_hits:
            return {"mode": "similar", "items": similar_hits[:top_k]}
        return {"mode": "none", "items": []}

    def build_exp_context_block(self, user_input: str, top_k: int = 3) -> tuple[str, dict]:
        retrieval = self.retrieve_exp(user_input, top_k=top_k)
        mode = retrieval.get("mode", "none")
        items = retrieval.get("items", [])
        if not items:
            return "", retrieval
        lines = [f"【Relevant Experience: {mode}】"]
        for idx, item in enumerate(items[:top_k], start=1):
            workflow = item.get("workflow", [])
            if not isinstance(workflow, list):
                workflow = []
            plan_steps = item.get("plan_steps", [])
            step_parts = []
            for step in plan_steps[:4]:
                if not isinstance(step, dict):
                    continue
                step_parts.append(
                    f"{step.get('step', '')} -> {step.get('tool', '')} -> {step.get('task_input', '')}"
                )
            lines.append(f"- 经验{idx}: input={item.get('input', '')}")
            if workflow:
                lines.append(f"  workflow={workflow}")
            if step_parts:
                lines.append(f"  plan={step_parts}")
            if item.get("repair_strategy"):
                lines.append(f"  repair={item.get('repair_strategy')}")
        return "\n".join(lines[:1 + top_k * 4]), retrieval
