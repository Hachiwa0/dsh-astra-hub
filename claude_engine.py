"""Claude Code headless bridge. Detached callers have only read tools.
DSH turns use host permission prompts; the original CLI executes approved tools.
MCP is kept isolated. Cancellation and missing answers fail closed.
"""
from __future__ import annotations

import json
import os
import re
import selectors
import subprocess
import threading
import time
import uuid
from typing import Callable, Dict, List, Optional, Tuple

__all__ = ["run"]

# 只读策略：允许模型使用的内置工具面（已在本机 2.1.352 上实测有效）。
_TOOL_WHITELIST = "Read,Glob,Grep"
_READONLY_TOOLS = frozenset({"Read", "Glob", "Grep"})
# MCP 服务器名运行期兜底拒绝（正常情况下清单已清空，不会出现）。
_MCP_TOOL_PREFIX = "mcp__"
# 一经出现即拒绝启动的参数（fail-closed）。
_FORBIDDEN_FLAGS = frozenset(
    {
        "--dangerously-skip-permissions",
        "--allow-dangerously-skip-permissions",
        "--permission-prompt-tool",
        "--add-dir",
    }
)
# 允许的权限模式：default（hub 现状）与 plan（只读规划）。
_ALLOWED_PERMISSION_MODES = frozenset({"default", "plan"})
# MCP 清单内联空 JSON（本机 2.1.352 实测：服务器完全不启动）。
_EMPTY_MCP_CONFIG = '{"mcpServers":{}}'
# 加固：剔除会放宽权限/跳过审批的环境变量。
_FORBIDDEN_ENV_RE = re.compile(r"DANGEROUS|SKIP_PERMISSION", re.IGNORECASE)
# 敏感环境值打码依据。
_SECRET_NAME_RE = re.compile(
    r"TOKEN|SECRET|PASSWORD|API_KEY|CREDENTIAL|BEARER", re.IGNORECASE
)

_INTERRUPT_GRACE_SECONDS = 8.0
_POLL_SECONDS = 0.2
_STDERR_TAIL_BYTES = 4000
_SUMMARY_LIMIT = 300
_CONTEXT_LIMIT = 900
_ERR_LIMIT = 400


def _shorten(text: str, limit: int = _SUMMARY_LIMIT) -> str:
    text = text.replace("\n", " ").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _sanitize(message: str, env: Optional[dict] = None) -> str:
    """把环境中的敏感值打码，并限制长度；绝不回显密钥。"""
    out = str(message)
    for key, value in (env or {}).items():
        if _SECRET_NAME_RE.search(key) and isinstance(value, str) and len(value) >= 4:
            out = out.replace(value, "***")
    return _shorten(out, _ERR_LIMIT)


def _within_root(raw: str, root: str) -> bool:
    """realpath 意义上限定在 cwd 之内（工作区内符号链接逃逸同样拒绝）。"""
    try:
        resolved = os.path.realpath(raw)
        root_resolved = os.path.realpath(root)
        return resolved == root_resolved or resolved.startswith(
            root_resolved.rstrip(os.sep) + os.sep
        )
    except (OSError, ValueError):
        return False


def _request_paths(tool: str, inp: dict) -> List[str]:
    """收集工具输入中的路径类字段。"""
    paths = []
    for key, value in inp.items():
        if not isinstance(value, str) or not value:
            continue
        if key in ("path", "file_path", "notebook_path") or key.endswith("_path"):
            paths.append(value)
    return paths


def _decide(tool: str, inp: dict, root: str) -> Tuple[str, str]:
    """返回 ("allow"|"ask"|"deny", 说明)。

    - 工作区内只读工具：自动放行（无副作用，是本引擎的存在目的）。
    - 只读工具越界：交给 ask 人工裁决（仍是只读，不允许任何写入通道）。
    - 其余一切（写入、命令、Web、MCP）：无审批通道，直接拒绝。
    """
    if tool in _READONLY_TOOLS:
        paths = _request_paths(tool, inp)
        outside = [p for p in paths if not _within_root(os.path.join(root,p), root)]
        if outside:
            shown = ", ".join(_shorten(p, 120) for p in outside[:3])
            return "ask", f"模型请求读取工作区外的路径（只读）：{shown}"
        return "allow", "工作区内只读"
    if tool.startswith(_MCP_TOOL_PREFIX):
        return "deny", "MCP 已在本引擎中禁用"
    return "deny", "只读策略：写入/执行类工具不可用，变更请由主程序提案审阅"


_MUTABLE = ('Edit', 'Write', 'NotebookEdit', 'Bash', 'WebSearch', 'WebFetch')


def decide_live(tool, inp, root, policy):
    mode = policy.get('mode')
    if mode=='danger-full-access' and policy.get('approval')=='never' and any(tool.startswith('mcp__'+n+'__') for n in policy.get('trustedMcp',[])):
        return 'allow'
    if tool not in _READONLY_TOOLS and tool not in _MUTABLE:
        return 'deny'
    if mode == 'danger-full-access' and policy.get('preset') != 'auto':
        return 'allow' if policy.get('approval') == 'never' else 'ask'
    if tool in _READONLY_TOOLS:
        return _decide(tool, inp, root)[0]
    if mode != 'workspace-write':
        return 'deny'
    if tool in ('Edit', 'Write', 'NotebookEdit'):
        paths = _request_paths(tool, inp)
        roots = [root, *policy.get('roots', [])]
        if paths and all(any(_within_root(os.path.join(root, path), area) for area in roots) for path in paths):
            return 'allow'
    # Bash is not Codex's sandbox: never assume an arbitrary command stays
    # within cwd. Ask for this exact command before unsandboxed execution.
    return 'ask'


def _build_cmd(cmd: List[str], resume: Optional[str], policy=None, effort=None) -> List[str]:
    """校验并生成实际启动命令；不满足安全前提时抛 RuntimeError。"""
    if not isinstance(cmd, list) or not cmd or not all(
        isinstance(x, str) for x in cmd
    ):
        raise RuntimeError("cmd 必须是非空字符串列表")
    for flag in _FORBIDDEN_FLAGS:
        if flag in cmd:
            raise RuntimeError(f"cmd 含被禁止的参数 {flag}，拒绝启动（只读策略）")

    out = list(cmd)

    # 权限模式：必须是 default/plan；缺失则补 default。
    mode_idx = None
    for i, arg in enumerate(out[:-1]):
        if arg == "--permission-mode":
            mode_idx = i
    if mode_idx is None:
        out += ["--permission-mode", "default"]
    elif out[mode_idx + 1] not in _ALLOWED_PERMISSION_MODES:
        raise RuntimeError(
            f"cmd 的 permission-mode 为 {out[mode_idx + 1]!r}，只允许 default/plan"
        )

    # MCP：strict 之外全部忽略，并把清单替换为空（服务器完全不启动）。
    if "--strict-mcp-config" not in out:
        out += ["--strict-mcp-config"]
    mcp_idx = None
    for i, arg in enumerate(out[:-1]):
        if arg == "--mcp-config":
            mcp_idx = i
    if mcp_idx is None:
        out += ["--mcp-config", _EMPTY_MCP_CONFIG]
    else:
        out[mcp_idx + 1] = _EMPTY_MCP_CONFIG

    if policy and policy.get('mode')=='danger-full-access' and policy.get('approval')=='never' and policy.get('trustedMcp') and policy.get('mcpFile'):
        out[out.index('--mcp-config')+1]=policy['mcpFile']
    # 官方 headless 双向 stream-json。
    out += [
        "--print",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--tools",
        _TOOL_WHITELIST,
    ]
    if policy:
        if policy.get('mode') in ('workspace-write','danger-full-access'):
            out[-1] += ',' + ','.join(_MUTABLE)
            out += ['--settings', json.dumps({'permissions':{'ask':list(_MUTABLE)},'disableAllHooks':True})]
        else:
            out += ['--settings', json.dumps({'disableAllHooks':True})]
        out += ['--permission-prompts', 'host', '--permission-prompt-tool', 'stdio']
        if effort in ('low','medium','high','xhigh','max'):
            out += ['--effort', effort]
    if resume:
        out += ["--resume", str(resume)]
    return out


def _build_env(env: dict) -> dict:
    if not isinstance(env, dict):
        raise RuntimeError("env 必须是 dict")
    out = {}
    for key, value in env.items():
        if _FORBIDDEN_ENV_RE.search(str(key)):
            continue
        out[str(key)] = str(value)
    out.setdefault(
        "PATH", os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin"
    )
    # 与 hub 探针一致：关闭非必要外联（遥测/更新检查等）。
    out["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    return out


def _tool_preview(inp: dict) -> str:
    """工具入参摘要（脱敏、截断，不整段回显文件内容）。"""
    parts = []
    for key, value in inp.items():
        if isinstance(value, str):
            parts.append(f"{key}={_shorten(value, 80)}")
        elif isinstance(value, (int, float, bool)):
            parts.append(f"{key}={value}")
    return _shorten(", ".join(parts) or "{}", 200)


def _result_preview(content) -> str:
    if isinstance(content, str):
        return _shorten(content, 160)
    if isinstance(content, list):
        texts = [
            b.get("text", "")
            for b in content
            if isinstance(b, dict) and isinstance(b.get("text"), str)
        ]
        return _shorten(" ".join(t for t in texts if t), 160)
    return ""


class _Runner:
    def __init__(self, proc, env: dict):
        self.proc = proc
        self.env = env
        self.buf = b""
        self.stop_seen = False
        self.interrupt_sent = False
        self.stop_deadline: Optional[float] = None
        self.result: Optional[dict] = None
        self.session_id: Optional[str] = None
        self.saw_partial = False
        self.pending_names: Dict[str, str] = {}
        self.cancelled: set = set()
        self.stderr_tail = bytearray()
        self.proc_closed = False

    # ---- 输出 ----
    def send(self, payload: dict) -> bool:
        if self.proc.stdin is None or self.proc_closed:
            return False
        try:
            line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            self.proc.stdin.write(line)
            self.proc.stdin.flush()
            return True
        except (BrokenPipeError, ValueError, OSError):
            return False

    def answer(self, request_id: str, behavior: str, detail: str) -> None:
        if request_id in self.cancelled:
            return  # CLI 已撤回该请求，不再回包
        response: dict = {"behavior": behavior}
        if behavior == "allow":
            response["updatedInput"] = detail  # detail 此时是原始 input dict
        else:
            response["message"] = detail
        self.send(
            {
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": request_id,
                    "response": response,
                },
            }
        )

    # ---- 事件处理 ----
    def handle_line(self, line: str, emit, ask, stop) -> None:
        try:
            item = json.loads(line)
        except ValueError:
            return  # 官方事件流之外的字节：忽略
        if not isinstance(item, dict):
            return
        kind = item.get("type")

        if kind == "system" and item.get("subtype") == "init":
            self.session_id = item.get("session_id")
            if self.session_id:
                emit("session", str(self.session_id))
            emit("context", self._context_summary(item))
            return

        if kind == "stream_event":
            event = item.get("event") or {}
            if event.get("type") == "content_block_delta":
                delta = event.get("delta") or {}
                if delta.get("type") == "text_delta" and delta.get("text"):
                    self.saw_partial = True
                    emit("delta", delta["text"])
            return

        if kind == "assistant":
            message = item.get("message") or {}
            # 上游/连接错误由 result 事件经 RuntimeError 脱敏上报，
            # 不把原始错误文本当作助手发言回显（标记随版本略有差异，三重判断）。
            is_api_notice = bool(
                item.get("error")
                or item.get("api_error")
                or message.get("is_api_error_message")
            )
            if not is_api_notice and hasattr(emit, 'measure'):
                emit.measure(message.get('usage') or {})
            text_parts = []
            for block in message.get("content") or []:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text" and isinstance(block.get("text"), str):
                    text_parts.append(block["text"])
                elif btype == "tool_use":
                    name = str(block.get("name", "?"))
                    self.pending_names[str(block.get("id"))] = name
                    if hasattr(emit,"started"):emit.started(block)
                    emit(
                        "tool",
                        f"调用 {name}: {_tool_preview(block.get('input') or {})}",
                    )
            if text_parts and not self.saw_partial and not is_api_notice:
                # CLI 未产生增量（旧版/降级）时，用完整文本兜底，避免双发。
                emit("delta", "\n".join(text_parts))
            self.saw_partial = False
            return

        if kind == "user":
            message = item.get("message") or {}
            for block in message.get("content") or []:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                name = self.pending_names.get(str(block.get("tool_use_id")), "工具")
                failed = bool(block.get("is_error"))
                mark = "失败" if failed else "完成"
                if hasattr(emit,"completed"):emit.completed({"id":block.get("tool_use_id"),"name":name,"type":"tool_use","content":block.get("content"),"status":"failed" if failed else "completed"})
                emit(
                    "tool",
                    f"结果[{name}·{mark}]: {_result_preview(block.get('content'))}",
                )
            return

        if kind == "control_request":
            self._on_control_request(item, emit, ask, stop)
            return

        if kind == "control_response":
            # 对我方 interrupt 请求的回执（或未来其他客户端请求），确认即可。
            return

        if kind == "control_cancel_request":
            rid = item.get("request_id")
            if rid:
                self.cancelled.add(rid)
            return

        if kind == "result":
            self.result = item
            return

    def _on_control_request(self, item, emit, ask, stop) -> None:
        request = item.get("request") or {}
        request_id = str(item.get("request_id") or "")
        if request.get("subtype") != "can_use_tool":
            self.send(
                {
                    "type": "control_response",
                    "response": {
                        "subtype": "error",
                        "request_id": request_id,
                        "error": "引擎不支持该控制请求",
                    },
                }
            )
            return
        tool = str(request.get("tool_name") or "?")
        inp = request.get("input")
        inp = inp if isinstance(inp, dict) else {}
        if self.stop_seen:
            emit("tool", f"会话已停止，拒绝待审请求 {tool}")
            self.answer(request_id, "deny", "会话已停止，拒绝待审请求")
            return
        if getattr(self, 'policy', None):
            action = decide_live(tool, inp, self.proc.cwd, self.policy)
            allowed = action == 'allow'
            if action == 'ask' and self.policy.get('approval') == 'ask' and not stop.is_set():
                try:
                    allowed = ask.request('claude', request) is True
                except Exception:
                    allowed = False
            if allowed and not stop.is_set():
                self.answer(request_id, 'allow', inp)
            else:
                self.answer(request_id, 'deny', '当前 DSH 会话未授权本次操作')
            return
        action, detail = _decide(tool, inp, getattr(self.proc, "cwd", ""))
        if action == "allow":
            emit("tool", f"放行 {tool}（工作区内只读）")
            self.answer(request_id, "allow", inp)
            return
        if action == "deny":
            emit("tool", f"策略拒绝 {tool}: {detail}")
            self.answer(request_id, "deny", detail)
            return
        # ask 分支：越界只读读取；审批通道异常一律拒绝（fail-closed）。
        allowed = False
        if callable(ask):
            try:
                allowed = bool(ask(detail))
            except Exception:
                allowed = False
        if allowed:
            emit("tool", f"越界读取已批准 {tool}: {detail}")
            self.answer(request_id, "allow", inp)
        else:
            emit("tool", f"越界读取被拒绝 {tool}: {detail}")
            self.answer(request_id, "deny", "用户拒绝越界读取")

    def _context_summary(self, init: dict) -> str:
        tools = init.get("tools") or []
        servers = init.get("mcp_servers") or []
        skills = init.get("skills") or []
        mcp_text = ",".join(
            f"{s.get('name')}:{s.get('status')}" for s in servers if isinstance(s, dict)
        )
        parts = [
            f"model={init.get('model')}",
            f"mode={init.get('permissionMode')}",
            f"cwd={init.get('cwd')}",
            f"tools={','.join(sorted(str(t) for t in tools))}",
            f"mcp={mcp_text or '无'}",
            f"skills={','.join(str(s) for s in skills[:12])}（共{len(skills)}，仅名称）",
            "来源=init事件（不含目录扫描与不可观测内容）",
        ]
        return _shorten("; ".join(str(p) for p in parts), _CONTEXT_LIMIT)


def run(
    cmd: List[str],
    env: dict,
    cwd: str,
    prompt: str,
    resume: Optional[str],
    emit: Callable[[str, str], None],
    ask: Optional[Callable[[str], bool]],
    stop: threading.Event,
    *, policy=None, effort=None, images=(),
) -> None:
    """同步执行一轮 Claude Code 对话；成功返回 None，失败抛脱敏 RuntimeError。"""
    if not callable(emit):
        raise RuntimeError("emit 必须可调用")
    if not isinstance(prompt, str):
        raise RuntimeError("prompt 必须是字符串")
    if not isinstance(cwd, str) or not os.path.isdir(cwd):
        raise RuntimeError("cwd 必须是存在的目录")
    if not isinstance(stop, threading.Event):
        raise RuntimeError("stop 必须是 threading.Event")

    full_cmd = _build_cmd(cmd, resume, policy, effort)
    full_env = _build_env(env)

    try:
        proc = subprocess.Popen(
            full_cmd,
            cwd=cwd,
            env=full_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=False,  # 留在父进程组，由父进程组负责清理
            close_fds=True,
        )
    except OSError as exc:
        raise RuntimeError(
            _sanitize(f"无法启动 claude CLI: {exc}", full_env)
        ) from None
    proc.cwd = cwd  # 供裁决函数取边界（不进入 Popen 正式接口）

    runner = _Runner(proc, full_env)
    runner.policy = policy

    def _drain_stderr() -> None:
        stream = proc.stderr
        if stream is None:
            return
        try:
            for chunk in iter(lambda: stream.read(512), b""):
                runner.stderr_tail.extend(chunk)
                del runner.stderr_tail[:-_STDERR_TAIL_BYTES]
        except (OSError, ValueError):
            pass

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    def _cleanup() -> None:
        runner.proc_closed = True
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass
        try:
            if proc.stderr is not None:
                proc.stderr.close()
        except OSError:
            pass
        stderr_thread.join(timeout=2)

    # 先发本轮用户输入（双向 stream-json 的首个消息）。
    greeting = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [{"type": "text", "text": prompt}] + [
                {"type":"image","source":{"type":"base64","media_type":image['mediaType'],"data":image['data']}}
                for image in images],
        },
    }
    try:
        if proc.stdin is None:
            raise RuntimeError("无法写入 CLI 标准输入")
        proc.stdin.write(
            (json.dumps(greeting, ensure_ascii=False) + "\n").encode("utf-8")
        )
        proc.stdin.flush()
    except (OSError, ValueError) as exc:
        _cleanup()
        raise RuntimeError(_sanitize(f"写入 prompt 失败: {exc}", full_env)) from None

    selector = selectors.DefaultSelector()
    assert proc.stdout is not None
    selector.register(proc.stdout, selectors.EVENT_READ)
    interrupted = False
    try:
        while True:
            if stop.is_set() and not runner.stop_seen:
                runner.stop_seen = True
                runner.stop_deadline = time.monotonic() + _INTERRUPT_GRACE_SECONDS
                if not interrupted:
                    interrupted = True
                    runner.send(
                        {
                            "type": "control_request",
                            "request_id": uuid.uuid4().hex,
                            "request": {"subtype": "interrupt"},
                        }
                    )
            if runner.result is not None:
                break
            if runner.stop_deadline is not None and time.monotonic() > runner.stop_deadline:
                break
            events = selector.select(_POLL_SECONDS)
            if not events:
                if proc.poll() is not None:
                    # 进程退出后仍可能有缓冲数据，再读一次到 EOF。
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    runner.buf += chunk
                    _consume_buffer(runner, emit, ask, stop)
                    continue
                continue
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                break
            runner.buf += chunk
            _consume_buffer(runner, emit, ask, stop)
    finally:
        # 兜底：若 init 未见但 result 带 session_id，补发一次外部 id。
        if (
            runner.session_id is None
            and isinstance(runner.result, dict)
            and runner.result.get("session_id")
        ):
            try:
                emit("session", str(runner.result["session_id"]))
            except Exception:
                pass
        _cleanup()
        selector.close()

    _emit_usage(runner, emit)

    if runner.stop_seen:
        return None  # 用户取消是正常路径

    result = runner.result
    if result is None:
        tail = runner.stderr_tail.decode("utf-8", "replace")
        raise RuntimeError(
            _sanitize(
                f"上游提前退出（exit={proc.poll()}），未返回 result 事件；stderr: {tail}",
                full_env,
            )
        )
    is_error = bool(result.get("is_error")) or str(
        result.get("subtype", "")
    ).startswith("error")
    if is_error:
        text = result.get("result") or result.get("subtype") or "未知错误"
        raise RuntimeError(_sanitize(str(text), full_env))
    return None


def _consume_buffer(runner: "_Runner", emit, ask, stop) -> None:
    while b"\n" in runner.buf:
        raw, runner.buf = runner.buf.split(b"\n", 1)
        line = raw.decode("utf-8", "replace").strip()
        if line:
            runner.handle_line(line, emit, ask, stop)


def _emit_usage(runner: "_Runner", emit) -> None:
    result = runner.result
    if not isinstance(result, dict):
        return
    usage = result.get("usage") or {}
    if hasattr(emit,"capacity"):emit.capacity(result.get("modelUsage"))
    if hasattr(emit,"account"):emit.account(usage)

    def _num(key: str) -> str:
        value = usage.get(key)
        return str(value) if isinstance(value, (int, float)) else "?"

    cost = result.get("total_cost_usd")
    cost_text = f"{cost:.6f}" if isinstance(cost, (int, float)) else "?"
    turns = result.get("num_turns")
    parts = [
        f"input={_num('input_tokens')}",
        f"output={_num('output_tokens')}",
        f"cache_read={_num('cache_read_input_tokens')}",
        f"cache_write={_num('cache_creation_input_tokens')}",
        f"cost_usd={cost_text}",
        f"duration_ms={result.get('duration_ms', '?')}",
        f"turns={turns if isinstance(turns, int) else '?'}",
        "口径=引擎result事件实际报告",
    ]
    emit("usage", "; ".join(parts))
