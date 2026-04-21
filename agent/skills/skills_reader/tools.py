def get_skill_details(skill_name: str = None):
    """
    获取当前系统已加载技能的详细定义、参数要求和功能说明。
    :param skill_name: 可选，指定要查询的技能名称。如果不传，则列出所有技能。
    """
    pass

SKILL_MANIFEST = {
    "tools": [
        {
            "name": "get_skill_details",
            "func": get_skill_details, 
            "spec": {
                "type": "function",
                "function": {
                    "name": "get_skill_details",
                    "description": "查看已拥有的技能详情，包括参数名称、类型、是否必填以及功能描述等。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "skill_name": {
                                "type": "string",
                                "description": "想要查询的具体技能名（如 '电脑诊断'、'切换角色'），不传则返回所有。"
                            }
                        }
                    }
                }
            }
        }
    ]
}