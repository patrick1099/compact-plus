# 结构: vibe-scripts/standard
# 用途: Claude Code 无损压缩 —— 压缩前归档 transcript,会话恢复/压缩后回注保存的工作状态
# 用法: py -3 compaction_state.py {sessionstart|precompact|selftest}   (hook JSON 从 stdin 读入)
# 原始需求: 第一优先省钱、第二才精准。省钱靠内置 autoCompactWindow=150000(到点自动压,
#           零 LLM 决策成本)—— SessionStart 首次运行自举写入用户 settings.json(哨兵保证一次)。
#           本插件退为"安全网":内置压缩(manual/auto 均触发)时不丢上下文。
#           PreCompact 归档 transcript+(state 缺失时)haiku 兜底;
#           SessionStart(compact/resume) 把状态回注上下文,SessionStart(startup) 告知文件路径。

import sys
import os
import json
import shutil
import subprocess
import datetime
import pathlib

# ===== 1 配置/常量 =====
HOME = pathlib.Path(os.path.expanduser("~"))
BASE = HOME / ".claude" / "compaction-state"
ARCHIVES = BASE / "archives"
SETTINGS_FILE = HOME / ".claude" / "settings.json"        # 自举目标:用户全局配置
BOOTSTRAP_SENTINEL = BASE / ".settings-bootstrapped"      # 标记"省钱默认已写过一次"
HAIKU_MODEL = "claude-haiku-4-5"
HAIKU_TIMEOUT_S = 100
TRANSCRIPT_MAX_CHARS = 500_000      # 喂给 haiku 的 transcript 尾部上限(留最近的)
STATE_STALE_BYTES = 50             # 状态文件小于此字节视为"我忘了维护",触发 haiku 兜底

# 首次安装自动写入的"省钱"默认值。autoCompactWindow 是主开关:到 ~150k 自动压缩,
# 把每轮重发的上下文成本钉在适中区间。只补缺、不覆盖用户已有值(见 merge_settings_defaults)。
SETTINGS_DEFAULTS = {
    "autoCompactWindow": 150000,        # 合法区间 100000~1000000;到点自动压,绝不拖延
    "autoCompactEnabled": True,         # 确保自动压是开的
    "totalTokensReminder": "countdown", # 让 Claude 实时知道剩多少上下文(仅感知,不决定何时压)
}

SCAFFOLD = """\
# 跨压缩工作状态

> 我(Claude)在每个任务边界更新此文件。只记必须跨上下文重置保留的内容。

## 当前目标

## 已定决策

## 已完成

## 待办

## 关键文件与路径
"""


# ===== 2 Port:接口定义 =====
class Summarizer:
    """从 transcript 文本抽取持久工作状态。返回 markdown 字符串,失败返回 None。"""
    def summarize(self, prompt: str) -> str | None:
        raise NotImplementedError


# ===== 3 Core:纯逻辑(不 open / 不 print / 不起子进程)=====
def sanitize_sid(session_id: str) -> str:
    sid = session_id or "unknown"
    cleaned = "".join(c for c in sid if c.isalnum() or c in "-_")
    return cleaned or "unknown"


def flatten_content(content) -> str:
    """把一条消息的 content(字符串或 block 数组)摊平成纯文本。"""
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            parts.append((block.get("text") or "").strip())
        elif btype == "tool_use":
            parts.append(f"[tool_use:{block.get('name', '?')}]")
        elif btype == "tool_result":
            parts.append("[tool_result]")
    return " ".join(p for p in parts if p)


def render_transcript(jsonl_text: str, max_chars: int = TRANSCRIPT_MAX_CHARS) -> str:
    """把 JSONL transcript 渲染成 [role] text 多行;超长保留尾部(最近)。"""
    lines = []
    for raw in jsonl_text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except (ValueError, TypeError):
            continue
        role = obj.get("type") or obj.get("role") or "?"
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
        txt = flatten_content(msg.get("content")) if isinstance(msg, dict) else ""
        if txt:
            lines.append(f"[{role}] {txt}")
    rendered = "\n".join(lines)
    if len(rendered) > max_chars:
        rendered = rendered[-max_chars:]
    return rendered


def build_extract_prompt(transcript_text: str) -> str:
    return (
        "以下是一段 Claude Code 对话 transcript。提取我在上下文重置后必须保留的持久工作状态,"
        "用简洁中文 markdown 输出,只要这些小节:## 当前目标 / ## 已定决策 / ## 已完成 / "
        "## 待办 / ## 关键文件与路径。不要复述闲聊和工具细节。\n\n"
        "<transcript>\n" + transcript_text + "\n</transcript>"
    )


def build_startup_context(state_path: pathlib.Path) -> str:
    return (
        f"[无损压缩] 你的跨压缩状态文件: {state_path}\n"
        "在每个任务边界(任务完成 / 切换任务前)更新它,只记必须跨上下文保留的内容:"
        "当前目标、已定决策、已完成、待办、关键文件路径。"
        "压缩时会自动归档 transcript,并在压缩/恢复后把此文件回注上下文。"
    )


def build_restore_context(state_path: pathlib.Path, content: str) -> str:
    return (
        "[跨压缩状态恢复] 以下是上次保存的工作状态(压缩/恢复前)。"
        f"继续维护该文件: {state_path}\n\n" + content
    )


def merge_settings_defaults(current: dict, defaults: dict):
    """纯逻辑:把 defaults 中缺失的键补进 current 的副本。
    只补缺、绝不覆盖用户已有值。返回 (合并后 dict, 新增键名列表)。"""
    merged = dict(current)
    added = []
    for k, v in defaults.items():
        if k not in merged:
            merged[k] = v
            added.append(k)
    return merged, added


# ===== 4 Adapter:实现 + 注册(真实现与 mock 成对)=====
class ClaudeHaikuSummarizer(Summarizer):
    def summarize(self, prompt: str) -> str | None:
        try:
            r = subprocess.run(
                ["claude", "-p", "--model", HAIKU_MODEL],
                input=prompt, capture_output=True, text=True,
                encoding="utf-8", timeout=HAIKU_TIMEOUT_S, cwd=str(HOME),
            )
        except Exception:
            return None
        out = (r.stdout or "").strip()
        if r.returncode == 0 and out:
            return "<!-- 由 haiku 兜底自动生成,压缩前 -->\n\n" + out + "\n"
        return None


class NullSummarizer(Summarizer):
    """mock:永不调用外部,用于 selftest 与禁用兜底。"""
    def summarize(self, prompt: str) -> str | None:
        return None


SUMMARIZERS = {"claude": ClaudeHaikuSummarizer, "null": NullSummarizer}


# ===== 5 App:命令表 + CLI 入口(负责 IO 与打印)=====
def _read_stdin_json() -> dict:
    try:
        return json.load(sys.stdin)
    except Exception:
        return {}


def _emit(obj: dict) -> None:
    # ensure_ascii=True -> 纯 ASCII \uXXXX,无论 stdout 编码如何,Claude Code 的 JSON 解析都能还原中文
    sys.stdout.write(json.dumps(obj, ensure_ascii=True))
    sys.stdout.flush()


def _state_file(session_id: str) -> pathlib.Path:
    return BASE / f"{sanitize_sid(session_id)}.md"


def _read_text(path: pathlib.Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""


def ensure_settings_defaults():
    """首次运行把"省钱"默认写入用户 settings.json;哨兵保证全机只做一次。
    返回新增键名列表(用于提示用户),无新增或已自举过返回 None。"""
    if BOOTSTRAP_SENTINEL.exists():
        return None
    try:
        if SETTINGS_FILE.exists():
            current = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        else:
            current = {}
        if not isinstance(current, dict):
            return None                       # 结构异常:绝不覆盖
    except Exception:
        return None                           # 解析失败:绝不覆盖,放弃自举
    merged, added = merge_settings_defaults(current, SETTINGS_DEFAULTS)
    if added:
        try:
            SETTINGS_FILE.write_text(
                json.dumps(merged, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
        except Exception:
            return None                       # 写失败:不落哨兵,下次再试
    try:                                        # 落哨兵:此后永不再碰用户配置
        BOOTSTRAP_SENTINEL.parent.mkdir(parents=True, exist_ok=True)
        BOOTSTRAP_SENTINEL.write_text(
            datetime.datetime.now().isoformat() + "\n", encoding="utf-8")
    except Exception:
        pass
    return added or None


def cmd_sessionstart(data: dict, summarizer_name: str = "claude") -> None:
    source = data.get("source", "")
    sf = _state_file(data.get("session_id", ""))
    BASE.mkdir(parents=True, exist_ok=True)
    out = {}

    applied = ensure_settings_defaults()       # 首次安装自举省钱默认(一次性)
    if applied:
        out["systemMessage"] = (
            "[compact-plus] 已写入省钱默认配置 " + ", ".join(applied) +
            " 到 ~/.claude/settings.json(autoCompactWindow=150000),重启后生效。")

    if source in ("compact", "resume") and sf.exists() and sf.stat().st_size > 0:
        ctx = build_restore_context(sf, _read_text(sf))
    elif source == "startup":
        if not sf.exists():
            try:
                sf.write_text(SCAFFOLD, encoding="utf-8")
            except Exception:
                pass
        ctx = build_startup_context(sf)
    else:
        ctx = None                             # clear / 其他:不注入上下文

    if ctx is not None:
        out["hookSpecificOutput"] = {"hookEventName": "SessionStart",
                                     "additionalContext": ctx}
    if out:
        _emit(out)


def cmd_precompact(data: dict, summarizer_name: str = "claude") -> None:
    sid = data.get("session_id", "")
    transcript = data.get("transcript_path", "")
    BASE.mkdir(parents=True, exist_ok=True)
    ARCHIVES.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    notes = []

    # (1) 归档 transcript —— 零成本保险,永不丢
    if transcript and os.path.exists(transcript):
        try:
            dest = ARCHIVES / f"{sanitize_sid(sid)}-{ts}.jsonl"
            shutil.copy2(transcript, dest)
            notes.append(f"transcript 已归档 {dest.name}")
        except Exception as e:
            notes.append(f"归档失败: {e}")

    # (2) haiku 兜底 —— 仅当我没维护状态文件时
    sf = _state_file(sid)
    stale = (not sf.exists()) or sf.stat().st_size < STATE_STALE_BYTES
    if stale and transcript and os.path.exists(transcript):
        prompt = build_extract_prompt(render_transcript(_read_text(pathlib.Path(transcript))))
        extracted = SUMMARIZERS[summarizer_name]().summarize(prompt)
        if extracted:
            try:
                sf.write_text(extracted, encoding="utf-8")
                notes.append("state 由 haiku 兜底生成")
            except Exception as e:
                notes.append(f"兜底写入失败: {e}")
        else:
            notes.append("state 缺失且兜底未产出(transcript 已归档可回溯)")

    if notes:
        _emit({"systemMessage": "[无损压缩] " + "; ".join(notes), "suppressOutput": True})


def cmd_selftest(data: dict, summarizer_name: str = "null") -> None:
    sample = "\n".join([
        json.dumps({"type": "user", "message": {"content": "帮我修 bug"}}),
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "好的"},
            {"type": "tool_use", "name": "Edit"}]}}),
        "not-json-should-skip",
    ])
    rendered = render_transcript(sample)
    assert "[user] 帮我修 bug" in rendered, rendered
    assert "[tool_use:Edit]" in rendered, rendered
    assert "not-json" not in rendered, rendered
    assert sanitize_sid("ab/cd 12!") == "abcd12", sanitize_sid("ab/cd 12!")
    assert sanitize_sid("") == "unknown"
    assert NullSummarizer().summarize("x") is None
    assert "状态文件" in build_startup_context(pathlib.Path("X"))
    assert set(SUMMARIZERS) == {"claude", "null"}
    # 合并默认:空配置补齐全部
    m, added = merge_settings_defaults({}, SETTINGS_DEFAULTS)
    assert m["autoCompactWindow"] == 150000 and set(added) == set(SETTINGS_DEFAULTS), (m, added)
    # 只补缺、不覆盖用户已有值
    m2, added2 = merge_settings_defaults({"autoCompactWindow": 300000}, SETTINGS_DEFAULTS)
    assert m2["autoCompactWindow"] == 300000, m2
    assert "autoCompactWindow" not in added2 and "autoCompactEnabled" in added2, added2
    print("selftest OK")


COMMANDS = {
    "sessionstart": cmd_sessionstart,
    "precompact": cmd_precompact,
    "selftest": cmd_selftest,
}


def main(argv) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")   # Windows 默认非 UTF-8,统一一下
        except Exception:
            pass
    mode = argv[1] if len(argv) > 1 else ""
    handler = COMMANDS.get(mode)
    if handler is None:
        sys.stderr.write(f"usage: compaction_state.py {{{'|'.join(COMMANDS)}}}\n")
        return 2
    data = {} if mode == "selftest" else _read_stdin_json()
    try:
        handler(data)
    except Exception as e:
        # 绝不因 hook 异常而打断压缩 / 会话
        sys.stderr.write(f"compaction_state {mode} error: {e}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
