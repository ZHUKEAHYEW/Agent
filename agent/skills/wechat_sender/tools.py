import json
import os
import platform
import subprocess
import time
from typing import Any, Dict


def _json_response(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _run_osascript(script: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["osascript", "-e", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )


def _copy_to_clipboard(text: str) -> Dict[str, Any]:
    try:
        proc = subprocess.run(
            ["pbcopy"],
            input=text,
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )
        if proc.returncode != 0:
            return {"ok": False, "message": f"pbcopy 返回码 {proc.returncode}"}
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "message": str(e)}


def open_wechat_app(bring_to_front: bool = True) -> str:
    """
    打开微信客户端（macOS）。
    """
    if platform.system() != "Darwin":
        return _json_response({
            "status": "error",
            "message": "当前系统不是 macOS，暂不支持自动打开微信。",
            "platform": platform.system(),
        })

    app_names = ["WeChat", "微信", "Weixin"]
    app_paths = [
        "/Applications/WeChat.app",
        "/Applications/微信.app",
        os.path.expanduser("~/Applications/WeChat.app"),
        os.path.expanduser("~/Applications/微信.app"),
    ]

    last_error = ""

    # 先按应用名尝试，兼容大多数安装
    for name in app_names:
        try:
            subprocess.run(["open", "-a", name], check=True, capture_output=True, text=True)
            if bring_to_front:
                script = f'tell application "{name}" to activate'
                subprocess.run(["osascript", "-e", script], check=False, capture_output=True, text=True)
            return _json_response({
                "status": "ok",
                "message": "微信已打开。",
                "launcher": f"open -a {name}",
                "bring_to_front": bool(bring_to_front),
            })
        except Exception as e:
            last_error = str(e)

    # 再按常见路径尝试，避免本地化命名差异导致失败
    for path in app_paths:
        if not os.path.exists(path):
            continue
        try:
            subprocess.run(["open", path], check=True, capture_output=True, text=True)
            if bring_to_front:
                # 路径方式启动后，统一尝试按中文名激活，再尝试英文名。
                for app_name in ["微信", "WeChat"]:
                    script = f'tell application "{app_name}" to activate'
                    subprocess.run(["osascript", "-e", script], check=False, capture_output=True, text=True)
            return _json_response({
                "status": "ok",
                "message": "微信已打开。",
                "launcher": f"open {path}",
                "bring_to_front": bool(bring_to_front),
            })
        except Exception as e:
            last_error = str(e)

    return _json_response({
        "status": "error",
        "message": "打开微信失败：未找到可用的微信应用入口。",
        "detail": last_error,
        "bring_to_front": bool(bring_to_front),
        "tried_app_names": app_names,
        "tried_paths": app_paths,
    })


def send_wechat_message(
    recipient: str,
    message: str,
    send_enter: bool = True,
    settle_seconds: float = 0.35,
) -> str:
    """
    发送微信消息（macOS）：
    1) 打开并前置微信
    2) Cmd+F 搜索联系人
    3) 粘贴消息
    4) 可选 Enter 发送
    """
    target = (recipient or "").strip()
    text = (message or "").strip()
    if not target:
        return _json_response({"status": "error", "message": "缺少 recipient。"})
    if not text:
        return _json_response({"status": "error", "message": "缺少 message。"})
    if platform.system() != "Darwin":
        return _json_response({
            "status": "error",
            "message": "当前系统不是 macOS，暂不支持自动发送微信。",
            "platform": platform.system(),
        })

    open_result_raw = open_wechat_app(bring_to_front=True)
    try:
        open_result = json.loads(open_result_raw)
    except Exception:
        open_result = {"status": "error", "message": open_result_raw}
    if str(open_result.get("status", "")).lower() != "ok":
        return _json_response({
            "status": "error",
            "message": f"发送微信失败：{open_result.get('message', '无法打开微信')}",
            "recipient": target,
            "hint": "请先确认微信已安装且可手动打开。",
        })

    # 先把联系人放进剪贴板，搜索时走粘贴，避免中文输入法导致“aa”之类的误输入。
    copy_contact = _copy_to_clipboard(target)
    if not copy_contact.get("ok"):
        return _json_response({
            "status": "error",
            "message": f"发送微信失败：复制联系人失败（{copy_contact.get('message', '')}）。",
            "recipient": target,
        })

    # 用 AppleScript + System Events 执行 UI 自动化
    safe_delay = max(0.1, min(float(settle_seconds), 2.0))
    send_line = "key code 36" if bool(send_enter) else ""
    script = f'''
tell application "WeChat" to activate
delay {safe_delay}
tell application "System Events"
    keystroke "f" using command down
    delay {safe_delay}
    keystroke "a" using command down
    delay {safe_delay}
    key code 51
    delay {safe_delay}
    keystroke "v" using command down
    delay {safe_delay}
    key code 36
end tell
'''
    try:
        result = _run_osascript(script)
        if result.returncode != 0:
            stderr = (result.stderr or "").strip()
            return _json_response({
                "status": "error",
                "message": f"发送微信失败: {stderr or 'osascript 执行失败'}",
                "recipient": target,
                "hint": "请在 系统设置 -> 隐私与安全性 -> 辅助功能/自动化 中允许当前终端控制微信。",
            })
    except Exception as e:
        return _json_response({
            "status": "error",
            "message": f"发送微信失败: {str(e)}",
            "recipient": target,
            "hint": "请确认微信窗口可交互，并已授予辅助功能权限。",
        })

    # 联系人进入会话后，把消息放进剪贴板再粘贴发送。
    copy_message = _copy_to_clipboard(text)
    if not copy_message.get("ok"):
        return _json_response({
            "status": "error",
            "message": f"发送微信失败：复制消息失败（{copy_message.get('message', '')}）。",
            "recipient": target,
        })

    script_message = f'''
tell application "WeChat" to activate
delay {safe_delay}
tell application "System Events"
    keystroke "v" using command down
    delay {safe_delay}
    {send_line}
end tell
'''
    try:
        result2 = _run_osascript(script_message)
        if result2.returncode != 0:
            stderr = (result2.stderr or "").strip()
            return _json_response({
                "status": "error",
                "message": f"发送微信失败: {stderr or '消息粘贴/发送失败'}",
                "recipient": target,
                "hint": "请确认聊天窗口已打开，且当前终端已授予辅助功能权限。",
            })
    except Exception as e:
        return _json_response({
            "status": "error",
            "message": f"发送微信失败: {str(e)}",
            "recipient": target,
            "hint": "请确认聊天窗口可交互，并已授予辅助功能权限。",
        })

    # 给 UI 一点时间稳定，避免上层立刻继续操作导致焦点混乱。
    time.sleep(min(0.2, safe_delay))
    return _json_response({
        "status": "ok",
        "recipient": target,
        "sent": bool(send_enter),
        "message_preview": text[:80] + ("..." if len(text) > 80 else ""),
        "message": "微信消息已完成自动化操作。",
    })


SKILL_MANIFEST = {
    "name": "wechat_sender",
    "tools": [
        {
            "name": "open_wechat_app",
            "func": open_wechat_app,
            "spec": {
                "type": "function",
                "function": {
                    "name": "open_wechat_app",
                    "description": "打开微信客户端（macOS）。可选将微信切到前台。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "bring_to_front": {
                                "type": "boolean",
                                "description": "是否尝试把微信切到前台，默认 true。",
                            }
                        },
                    },
                },
            },
        },
        {
            "name": "send_wechat_message",
            "func": send_wechat_message,
            "spec": {
                "type": "function",
                "function": {
                    "name": "send_wechat_message",
                    "description": "在 macOS 中自动搜索微信联系人并发送消息（打开微信->搜索联系人->粘贴->发送）。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "recipient": {
                                "type": "string",
                                "description": "联系人名或备注名。",
                            },
                            "message": {
                                "type": "string",
                                "description": "要发送的消息内容。",
                            },
                            "send_enter": {
                                "type": "boolean",
                                "description": "是否按回车发送，默认 true。",
                            },
                            "settle_seconds": {
                                "type": "number",
                                "description": "UI 每步等待时间（秒），默认 0.35。",
                            },
                        },
                        "required": ["recipient", "message"],
                    },
                },
            },
        },
    ],
}
