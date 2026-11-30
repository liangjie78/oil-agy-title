---
name: oil-agy-title
description: >-
  管理 Antigravity 话题自动命名与闲置归档：预览或应用新标题、固定或解锁标题、
  暂停或恢复后台自动命名、切换独立命名模型、查看用量与状态、扫描并归档闲置话题。
---

# oil-agy-title

当用户要求操作话题标题、自动命名开关、命名模型、用量统计或闲置话题归档时使用本 Skill。

## 入口脚本

- 命名与控制：`python -X utf8 "<本技能目录>/scripts/run.py" <子命令>`
- 闲置归档：`python -X utf8 "<本技能目录>/scripts/archive.py" <子命令>`

未显式指定话题 ID 时，脚本自动读取当前会话的 `ANTIGRAVITY_CONVERSATION_ID`。

## 环境检查与配置

- `doctor [--thread <ID>]`：检查 `agy` CLI、模型可用性、`ConversationService` 连接与 `hooks.json`。
- `status`：查看配置、数据目录和已跟踪话题数。
- `usage`：汇总独立命名/归档模型的逐次 token 用量与确认跳过次数。
- `configure --model <模型ID> [--effort low|medium|high] [--agy-bin <路径>]`：切换独立命名模型（默认 `gemini-4-hydrogen-low`，可用 `agy models` 查看可用列表）。

## 改名与预览

1. 预览新标题：`run.py rename [话题ID]`（不写入，只返回候选结果）。
2. 立即改名：`run.py rename [话题ID] --apply`（写入 `ConversationService/UpdateConversation` 并读回核验）。
3. `locked` 或 `manual_title` 表示标题受保护；仅当用户明确要求覆盖时，先执行 `run.py unlock [话题ID]` 再重试。
4. `write_requires_live_service` 表示当前环境只能预览标题。写入需从具备实时服务连接的会话运行。

## 暂停与保护

- `pause` / `resume`：暂停或恢复 `Stop` Hook 自动命名。
- `lock [话题ID]` / `unlock [话题ID]`：固定或解除固定话题标题。

## 可选闲置归档

默认关闭，需在能连接 `ConversationService` 的环境中手动运行：
1. 首次先执行预览：`archive.py scan --live --limit 10`（自动保护当前会话、置顶、星标、自定义分组、运行中、子会话及已锁定话题）。
2. 用户确认规则后启用：`archive.py enable`。
3. 逐条复核并归档：`archive.py archive <话题ID>`（内部自动 `check` 并调用 `UpdateConversation(archived=true)`）。
4. 保护/解除保护：`archive.py protect <话题ID>` / `archive.py release <话题ID>`；暂停：`archive.py pause`。
