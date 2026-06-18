---
name: compact-plus
description: 跨上下文压缩不丢状态的工作协议。当需要了解/调试无损压缩机制、状态文件如何维护、压缩时机纪律,或排查 hook 未生效时使用。
---

# 无损压缩工作协议

本插件保证上下文压缩(auto-compact / `/compact`)不丢失关键工作状态。机制由
`scripts/compaction_state.py` + 两个 hook 支撑;**我(Claude)的职责是维护状态文件**。

## 状态文件

- 路径:`~/.claude/compaction-state/<session_id>.md`。每个会话启动时,`SessionStart`
  hook 会把该文件的确切路径注入上下文告诉我。
- **何时更新**:在**任务边界**(一个任务完成、或切换到下一个任务之前)更新它。
- **写什么**:只记必须跨上下文重置保留的内容,五个小节:
  `## 当前目标` / `## 已定决策` / `## 已完成` / `## 待办` / `## 关键文件与路径`。
  不记闲聊、不复述工具细节。

## 三层闭环

1. **happy path(零 LLM)**:我在任务边界维护状态文件。
2. **压缩瞬间(PreCompact)**:自动归档原始 transcript 到 `compaction-state/archives/`
   (零成本保险,永不丢);仅当状态文件缺失/过小(<50B)时,用
   `claude -p --model claude-haiku-4-5` 兜底生成。
3. **压缩/恢复后(SessionStart, source=compact|resume)**:把状态文件内容回注上下文。

## 压缩时机纪律(size 决定该不该,边界决定何时)

- 从 `<total_tokens>` 实时看剩余上下文。超过约 150k tokens 后进入"待压缩"态。
- **不在任务中途压缩**;到下一个安全边界(任务刚完成)再:先更新状态文件 → 再 `/compact`。
- 内置 auto-compact 硬窗口是保命兜底,正常应由我在边界主动 `/compact`。

## 依赖与排查

- 需要 `py -3`(Windows)与 `claude` 在 PATH(兜底用)。
- `totalTokensReminder: "countdown"` 是用户级 settings,插件无法设置,需手动开启一次。
- hook 不生效:`/reload-plugins` 或重启;`claude plugin list` 确认已启用。
- 脚本自检:`py -3 scripts/compaction_state.py selftest`。
