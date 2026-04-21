import os
import importlib.util
import sys

class SkillManager:
    def __init__(self, skills_dir="skills"):
        self.skills_dir = skills_dir
        self.tool_specs = []      # 给 LLM 看的描述
        self.tool_map = {}        # 实际运行的函数
        self.system_prompts = []  # 技能提示词

    def load_skills(self):
        # 1. 彻底清空旧账，防止重复
        self.tool_specs = []
        self.tool_map = {}
        self.system_prompts = []

        if not os.path.exists(self.skills_dir):
            os.makedirs(self.skills_dir)
            return

        for skill_name in os.listdir(self.skills_dir):
            skill_path = os.path.join(self.skills_dir, skill_name)
            if os.path.isdir(skill_path) and not skill_name.startswith(("_", ".")):
                loaded_any = False
                
                # --- A. 加载 prompt.md (这一步您已经有了) ---
                p_path = os.path.join(skill_path, "prompt.md")
                if os.path.exists(p_path):
                    with open(p_path, "r", encoding="utf-8") as f:
                        self.system_prompts.append(f.read())
                    loaded_any = True

                # --- B. 核心修复：加载 tools.py (这是您漏掉的) ---
                t_path = os.path.join(skill_path, "tools.py")
                if os.path.exists(t_path):
                    self._load_tools_from_file(t_path, skill_name)
                    loaded_any = True

                if loaded_any:
                    print(f"✅ 发现并加载技能: {skill_name}")

    def _load_tools_from_file(self, file_path, skill_name):
        """动态加载 python 文件并提取 SKILL_MANIFEST"""
        try:
            # 动态导入模块
            module_name = f"skills.{skill_name}.tools"
            spec = importlib.util.spec_from_file_location(module_name, file_path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            spec.loader.exec_module(module)

            # 从 tools.py 中读取约定的 SKILL_MANIFEST 字典
            if hasattr(module, "SKILL_MANIFEST"):
                manifest = module.SKILL_MANIFEST
                for tool in manifest.get("tools", []):
                    # 将工具描述加入 tool_specs
                    self.tool_specs.append(tool["spec"])
                    # 将函数引用加入 tool_map
                    self.tool_map[tool["name"]] = tool["func"]
        except Exception as e:
            print(f"❌ 加载工具失败 [{skill_name}]: {e}")
