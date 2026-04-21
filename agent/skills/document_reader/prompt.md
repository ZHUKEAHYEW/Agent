# Skill: Document Reader（文档读取与总结）

## 核心职责
统一处理本地文档（pdf/docx/md/txt）的“总结”与“全文读取”。

## 触发规则
- 默认模式：总结（summary）
- 仅当用户明确要求原文全文时：全文（full）
- 仅当用户明确要求先全文再总结时：全文后总结（full_then_summary）

## 工具使用策略
1. `summary`：调用 `summarize_local_document`，不要输出整段原文。
2. `full`：调用 `read_local_file_full`，按需补读直至完整。
3. `full_then_summary`：先 `read_local_file_full`，再 `summarize_local_document`。
4. 除非用户明确要求“先全文再总结”，否则不要同时调用两者。
