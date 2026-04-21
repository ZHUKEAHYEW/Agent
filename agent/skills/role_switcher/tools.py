# skills/role_switcher/tools.py

def change_active_role(role_name: str):
    """
    切换 AI 当前的身份、性格和称呼。
    例如：从'小霖子'切换到'姐姐'。
    """
    # 这里的逻辑由内部接管，此处仅定义规范
    return f"正在尝试切换至角色: {role_name}"

SKILL_MANIFEST = {
    "tools": [
        {
            "name": "change_active_role",
            "func": change_active_role,
            "spec": {
                "type": "function",
                "function": {
                    "name": "change_active_role",
                    "description": "切换 AI 的当前人设、性格、名字和谈话风格。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "role_name": {
                                "type": "string",
                                "description": "目标角色的文件夹名称，例如 'xiao_lin_zi' 或 'sister'"
                            }
                        },
                        "required": ["role_name"]
                    }
                }
            }
        }
    ]
}