# compact-plus

Claude Code 插件:**省钱优先 + 压缩不丢上下文**。

设计分工:**省钱靠内置自动压缩**(`autoCompactWindow=150000`,到 ~150k 自动压、零 LLM 决策成本);
**不丢上下文靠本插件**(内置压缩 manual/auto 触发时归档 + 回注)。两者配合 = 又省钱又不失忆。

## 做什么

| 时机 | hook | 行为 |
|------|------|------|
| 首次安装 | `SessionStart`(自举) | 把省钱默认写入 `~/.claude/settings.json`:`autoCompactWindow=150000`、`autoCompactEnabled`、`totalTokensReminder=countdown`。**只补缺不覆盖**用户已有值,哨兵 `.settings-bootstrapped` 保证全机只做一次。**重启后生效** |
| 压缩前 | `PreCompact` | 归档原始 transcript(零成本保险);state 文件缺失时用 haiku 兜底落盘。无 matcher → manual/auto 两种压缩都触发 |
| 压缩后 / 恢复 | `SessionStart(compact\|resume)` | 把保存的工作状态回注上下文 |
| 会话启动 | `SessionStart(startup)` | 告知状态文件路径,提示在任务边界维护 |

状态文件:`~/.claude/compaction-state/<session_id>.md`(由 Claude 在任务边界维护)。
归档:`~/.claude/compaction-state/archives/`。
自举哨兵:`~/.claude/compaction-state/.settings-bootstrapped`(删掉它会让下次启动重新自举)。

## 安装(本地市场)

```bash
claude plugin marketplace add ~/.claude/plugins-dev
claude plugin install compact-plus@xu-local
```

安装即启用(`defaultEnabled` 默认 true),hook 随之生效(首次需 `/reload-plugins` 或重启)。
**省钱默认在首次 SessionStart 自动写入** —— 别人装上、第一次开会话即触发,无需手动配置(写入后重启生效)。

## 依赖

- `py -3`(Windows)/ `python3`,以及 PATH 上的 `claude`(haiku 兜底用)。

## 自检

```bash
py -3 scripts/compaction_state.py selftest
```
