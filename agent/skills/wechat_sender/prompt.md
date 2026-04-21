# Skill: WeChat Sender (打开微信与发送消息)

你可以在 macOS 中执行微信自动化：
1. 打开微信：`open_wechat_app`
2. 发送消息：`send_wechat_message`
流程为：打开微信 -> 搜索联系人 -> 粘贴消息 -> 发送

使用规则：
1. 当用户只说“打开微信/启动微信”时，调用 `open_wechat_app`。
2. 当用户明确说“给某人发消息”时，优先调用 `send_wechat_message`。
3. `send_wechat_message` 必须带 `recipient` 和 `message`。
4. 若用户未给联系人或消息正文，先追问后再调用工具。
5. 调用失败时要明确说明权限问题：
   `系统设置 -> 隐私与安全性 -> 辅助功能/自动化`。
