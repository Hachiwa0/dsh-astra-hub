"""Synchronous Codex app-server bridge (stdio JSON-RPC).

The CLI owns the thread and execution. Only explicitly trusted local MCP
servers may be retained in a full-access session. All others are disabled
individually because an empty table alone may merge with local configuration.
"""

from __future__ import annotations

import json
import os
import re
import selectors
import subprocess
import threading
import time
import collections
import tomllib
from typing import Callable, Dict, List, Optional, Tuple

__all__ = ["run"]

# thread/start 与 thread/resume 接受 SandboxMode 字符串；turn/start 用 SandboxPolicy。
_SANDBOX_MODE = "read-only"
_SANDBOX_POLICY = {"type": "readOnly", "networkAccess": False}
_APPROVAL_POLICY = "never"

_APP_SERVER_FLAG = "app-server"
# hub.py config('astra') 只产生这几类参数；遇到其他旗标按失败处理，避免误放行。
_MODEL_FLAGS = {"-m", "--model"}
_CONFIG_FLAGS = {"-c", "--config"}
# MCP 禁用经 -c 整条替换实现；服务器名必须能安全写成裸 TOML 键。
_SAFE_MCP_NAME = re.compile(r"^[A-Za-z0-9_]+$")

_CLIENT_INFO = {
    "name": "astra-hub",
    "title": "Astra Hub (DSH external session)",
    "version": "4.0.0",
}

_SUMMARY_LIMIT = 300
_EMIT_TEXT_LIMIT = 8000

_SECRET_NAME_RE = re.compile(
    r"(?i)(api[_-]?key|access[_-]?token|auth[_-]?token|bearer|authorization|secret|password)"
)
_SECRET_VALUE_RE = re.compile(r"(sk|ghp|github_pat)-[A-Za-z0-9_\-]{6,}")


def _shorten(text: str, limit: int = _SUMMARY_LIMIT) -> str:
    text = str(text)
    if len(text) <= limit:
        return text
    return text[:limit] + f"…(截断，原长 {len(text)} 字符)"


def _sanitize(message: str, env: Optional[dict] = None) -> str:
    """脱敏错误消息：遮蔽密钥形态的值与环境变量中的机密值，并限长。"""
    out = str(message)
    out = _SECRET_VALUE_RE.sub(lambda m: m.group(1) + "-***", out)
    if env:
        for key, value in env.items():
            if _SECRET_NAME_RE.search(str(key)) and value:
                out = out.replace(str(value), "***")
    out = _SECRET_NAME_RE.sub(r"\1=***", out)
    return _shorten(out.replace("\n", " "), 600)


def _declared_mcp_servers(env: dict) -> Dict[str, dict]:
    """读取 CODEX_HOME/config.toml 里声明的 mcp_servers 条目。

    支持 ``[mcp_servers.<名>]`` 表与 ``[[mcp_servers]]``（含 name 字段）数组两种写法。
    读不到或解析失败时返回 None 以触发拒绝启动（fail closed）。
    """
    codex_home = env.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    path = os.path.join(codex_home, "config.toml")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    servers = data.get("mcp_servers")
    if servers in (None, {}):
        return {}
    result: Dict[str, dict] = {}
    if isinstance(servers, dict):
        for name, entry in servers.items():
            if not isinstance(entry, dict):
                return None
            result[str(name)] = entry
    elif isinstance(servers, list):
        for entry in servers:
            if not isinstance(entry, dict) or not entry.get("name"):
                return None
            result[str(entry["name"])] = {
                k: v for k, v in entry.items() if k != "name"
            }
    else:
        return None
    return result


def _mcp_disable_flags(env: dict, trusted=()) -> List[str]:
    """逐条关闭已知服务，避免把原始服务参数和 env 传入 argv。"""
    declared = _declared_mcp_servers(env)
    if declared is None:
        raise RuntimeError(
            "无法读取或解析 CODEX_HOME/config.toml 的 mcp_servers 声明，"
            "无法证明 MCP 已禁用，拒绝启动"
        )
    if not set(trusted)<=set(declared): raise RuntimeError("Unknown MCP server")
    flags: List[str] = []
    for name in sorted(set(declared) | {'example_memory'}):
        if name in trusted: continue
        if not _SAFE_MCP_NAME.fullmatch(name): raise RuntimeError('Invalid MCP name')
        flags.extend(['-c', f'mcp_servers.{name}.command="/usr/bin/false"','-c', f'mcp_servers.{name}.enabled=false'])
    return flags


def _split_cmd(cmd: List[str], env: dict, trusted=()) -> tuple:
    """把 hub config() 的命令改写为 (server_cmd, model)。

    cmd[0] 为 codex 可执行文件；若命令中已含 ``app-server`` 子命令则原样透传。
    其余仅接受 ``-m/--model``（提取为模型，走 thread 参数）与 ``-c/--config``
    覆盖项（保留在 app-server 参数里，维持 hub 渠道配置）。
    MCP 禁用旗标（依据 env 中的 CODEX_HOME）始终最后追加。
    """
    if not isinstance(cmd, (list, tuple)) or not cmd or not all(
        isinstance(a, str) for a in cmd
    ):
        raise RuntimeError("cmd 必须是非空字符串列表")
    exe, rest = cmd[0], list(cmd[1:])
    model = None
    server_cmd: List[str]
    if _APP_SERVER_FLAG in cmd:
        server_cmd = list(cmd)
    else:
        overrides: List[str] = []
        positionals: List[str] = []
        i = 0
        while i < len(rest):
            arg = rest[i]
            if arg in _MODEL_FLAGS:
                if i + 1 >= len(rest):
                    raise RuntimeError("cmd 中 -m 缺少参数值")
                model = rest[i + 1]
                i += 2
            elif arg in _CONFIG_FLAGS:
                if i + 1 >= len(rest):
                    raise RuntimeError("cmd 中 -c 缺少参数值")
                overrides.append(arg)
                overrides.append(rest[i + 1])
                i += 2
            elif arg.startswith("-"):
                raise RuntimeError(f"cmd 含未支持的参数 {arg!r}，拒绝启动")
            else:
                # hub config() 的输出不含位置参数；透传以兼容包装脚本等入口。
                positionals.append(arg)
                i += 1
        server_cmd = [exe] + positionals + [_APP_SERVER_FLAG]
        for pair in zip(overrides[::2], overrides[1::2]):
            server_cmd.extend(pair)
    # MCP 禁用覆盖始终最后追加（后写的 -c 生效）。
    server_cmd.extend(_mcp_disable_flags(env,trusted))
    return server_cmd, model


class _ProcClosed(Exception):
    pass


class _Session:
    """单个 codex app-server 子进程的 ndjson JSON-RPC 会话（同步泵）。"""

    def __init__(self, server_cmd, env, cwd, stderr_ring):
        self.cmd = server_cmd
        self.env = env
        self.cwd = cwd
        self.stderr_ring = stderr_ring
        self.proc: Optional[subprocess.Popen] = None
        self._sel = None
        self._buf = b""
        self._write_lock = threading.Lock()
        self._next_id = 0
        self._pending: Dict[int, dict] = {}
        self.turn_done: Optional[dict] = None
        self.last_error: Optional[str] = None
        self.final_error: Optional[str] = None
        self.session_emitted = False
        self._stderr_thread = None

    # ---- 进程管理 ------------------------------------------------------
    def start(self):
        try:
            self.proc = subprocess.Popen(
                self.cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=self.cwd,
                env=self.env,
                # 留在调用方进程组，父进程组负责兜底清理。
                start_new_session=False,
                close_fds=True,
                bufsize=0,
            )
        except OSError as exc:
            raise RuntimeError(_sanitize(f"无法启动 codex app-server: {exc}")) from None
        self._sel = selectors.DefaultSelector()
        self._sel.register(self.proc.stdout, selectors.EVENT_READ)
        t = threading.Thread(target=self._drain_stderr, daemon=True)
        t.start()
        self._stderr_thread = t

    def _drain_stderr(self):
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        try:
            for raw in iter(proc.stderr.readline, b""):
                self.stderr_ring.append(raw.decode("utf-8", "replace").rstrip())
        except (ValueError, OSError):
            pass

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def close(self):
        """优雅终止并回收子进程；start_new_session=False，组清理归父进程组。"""
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        pass
        finally:
            if self._sel is not None:
                try:
                    self._sel.close()
                except Exception:
                    pass
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream and not stream.closed:
                        stream.close()
                except OSError:
                    pass
            if (
                self._stderr_thread
                and self._stderr_thread is not threading.current_thread()
            ):
                self._stderr_thread.join(timeout=1)

    # ---- ndjson 传输 ---------------------------------------------------
    def _send(self, obj: dict):
        if self.proc is None or self.proc.stdin is None or self.proc.stdin.closed:
            raise _ProcClosed()
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            with self._write_lock:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
        except (BrokenPipeError, ValueError, OSError) as exc:
            raise _ProcClosed(_sanitize(f"写入 app-server 失败: {exc}")) from None

    def _read_lines(self, timeout: float) -> List[bytes]:
        """等待并返回新到的一批 ndjson 行；EOF 返回 [b""]。"""
        events = self._sel.select(timeout)
        if not events:
            return []
        try:
            chunk = os.read(self.proc.stdout.fileno(), 65536)
        except (OSError, ValueError):
            return [b""]
        if not chunk:
            return [b""]
        self._buf += chunk
        *lines, self._buf = self._buf.split(b"\n")
        return lines

    # ---- JSON-RPC ------------------------------------------------------
    def notify(self, method: str, params: dict):
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def call(self, method, params, timeout, emit, ask, stop):
        """发送请求并泵事件直到收到应答；服务端请求/通知由 _on_message 处理。"""
        self._next_id += 1
        rid = self._next_id
        slot = {}
        self._pending[rid] = slot
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            if 'result' in slot or 'error' in slot:
                self._pending.pop(rid, None)
                if "error" in slot:
                    err = slot["error"]
                    raise RuntimeError(
                        _sanitize(
                            f"{method} 被拒绝(code={err.get('code')}): {err.get('message')}",
                            self.env,
                        )
                    )
                return slot.get("result")
            if time.monotonic() > deadline:
                self._pending.pop(rid, None)
                raise RuntimeError(f"{method} 等待应答超时（{timeout:.0f} 秒）")
            if not self.pump(0.05, emit, ask, stop):
                self._pending.pop(rid, None)
                raise _ProcClosed()

    def pump(self, timeout, emit, ask, stop) -> bool:
        """处理一批到站消息；返回 False 表示进程输出已关闭。"""
        for line in self._read_lines(timeout):
            if line == b"":
                return False
            try:
                msg = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            self._on_message(msg, emit, ask, stop)
        return True

    # ---- 事件映射 ------------------------------------------------------
    def _on_message(self, msg, emit, ask, stop):
        method = msg.get("method")
        if method is None and ("result" in msg or "error" in msg):
            slot = self._pending.get(msg.get("id"))
            if slot is not None:
                if "error" in msg:
                    slot["error"] = msg["error"]
                else:
                    slot["result"] = msg.get("result")
            return
        params = msg.get("params") or {}
        if msg.get("id") is not None and method:
            # 服务端 → 客户端请求：审批或能力请求，一律受控。
            self._on_server_request(msg["id"], method, params, ask, stop)
            return
        if method == "item/agentMessage/delta":
            delta = params.get("delta")
            if isinstance(delta, str) and delta:
                emit("delta", delta)
        elif method == "thread/tokenUsage/updated":
            usage = params.get("tokenUsage") or {}
            if hasattr(emit,"account"):emit.account(usage)
            emit("usage", _format_usage(usage))
        elif method == "turn/diff/updated":
            diff = params.get("diff")
            if isinstance(diff, str) and diff:
                emit("diff", diff[:_EMIT_TEXT_LIMIT])
        elif method in ("item/started", "item/completed"):
            if method == "item/started":
                if hasattr(emit,"started"):emit.started(params.get("item") or {})
                return
            if hasattr(emit,"completed"):emit.completed(params.get("item") or {})
            summary = _summarize_item(params.get("item") or {})
            if summary:
                emit("tool", summary)
        elif method == "turn/completed":
            self.turn_done = params.get("turn") or {}
        elif method == "error":
            err = params.get("error") or {}
            message = err.get("message") or "未知错误"
            self.last_error = message
            if params.get("willRetry") is False:
                self.final_error = message
        elif method in (
            "item/reasoning/summaryTextDelta",
            "item/reasoning/textDelta",
            "item/reasoning/summaryPartAdded",
            "item/commandExecution/outputDelta",
            "item/fileChange/outputDelta",
            "item/mcpToolCall/progress",
            "thread/started",
            "turn/started",
            "warning",
            "deprecationNotice",
            "configWarning",
            "thread/status/changed",
            "item/fileChange/patchUpdated",
        ):
            return  # 摘要/私有推理/过程增量不外发
        # 其余通知忽略：未知事件不冒充已知证据。

    def _on_server_request(self, rid, method, params, ask, stop):
        def respond(result):
            self._send({"jsonrpc": "2.0", "id": rid, "result": result})

        def respond_error(message):
            self._send(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "error": {"code": -32601, "message": _shorten(message, 200)},
                }
            )

        if method in (
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
            "applyPatchApproval",
            "execCommandApproval",
        ):
            approved = self._ask_human(method, params, ask, stop)
            if method.startswith("item/"):
                respond({"decision": "accept" if approved else "decline"})
            else:
                respond({"decision": "approved" if approved else "denied"})
        elif method == "item/permissions/requestApproval":
            permissions = params.get('permissions') or {}
            granted = (isinstance(permissions, dict) and permissions and
                       set(permissions) <= {'network','fileSystem'} and hasattr(ask, 'request') and
                       not stop.is_set() and ask.request(method, params))
            respond({'permissions': permissions if granted and not stop.is_set() else {}, 'scope':'turn'})
        elif method == "mcpServer/elicitation/request":
            # 不启用 MCP 旁路：一律拒绝 elicitation。
            respond({"action": "decline"})
        elif method in (
            "item/tool/requestUserInput",
            "item/tool/call",
            "account/chatgptAuthTokens/refresh",
            "attestation/generate",
        ):
            respond_error(f"客户端不支持 {method}，已按策略拒绝")
        else:
            respond_error(f"未知服务端请求 {method}，已拒绝")

    def _ask_human(self, method, params, ask, stop):
        summary = _approval_summary(method, params)
        if ask is None or stop.is_set():
            return False
        try:
            approved = bool(ask.request(method, params) if hasattr(ask, "request") else ask(summary))
        except Exception:
            return False
        return approved and not stop.is_set()


def _approval_summary(method, params) -> str:
    tag = {
        "item/commandExecution/requestApproval": "执行命令",
        "item/fileChange/requestApproval": "写入文件",
        "applyPatchApproval": "应用补丁",
        "execCommandApproval": "执行命令",
    }.get(method, method)
    parts = [f"[Codex 审批·{tag}]"]
    command = params.get("command")
    if isinstance(command, list):
        command = " ".join(str(c) for c in command)
    if command:
        parts.append(f"命令: {_shorten(str(command))}")
    changes = params.get("fileChanges")
    if isinstance(changes, dict) and changes:
        files = ", ".join(list(changes)[:8])
        parts.append(f"涉及文件: {_shorten(files)}")
    if params.get("cwd"):
        parts.append(f"cwd: {params['cwd']}")
    if params.get("reason"):
        parts.append(f"原因: {_shorten(str(params['reason']))}")
    if params.get("grantRoot"):
        parts.append(f"请求的写根目录: {params['grantRoot']}")
    parts.append("批准仅适用于当前请求")
    return "\n".join(parts)


def _summarize_item(item) -> str:
    kind = item.get("type")
    if kind == "commandExecution":
        line = f"命令: {_shorten(str(item.get('command', '')))}"
        if item.get("exitCode") is not None:
            line += f" → 退出码 {item['exitCode']}"
        if item.get("durationMs") is not None:
            line += f"（{item['durationMs']}ms）"
        output = item.get("aggregatedOutput")
        if output:
            line += f"；输出摘要: {_shorten(str(output), 200)}"
        return line
    if kind == "fileChange":
        changes = item.get("changes") or []
        files = ", ".join(
            sorted(str(c.get("path", c.get("file", "?"))) if isinstance(c, dict) else str(c) for c in changes)[:8]
        )
        return f"文件变更({item.get('status', '?')}): {_shorten(files)}"
    if kind == "mcpToolCall":
        return f"MCP 工具: {item.get('server', '?')}.{item.get('tool', '?')} 状态={item.get('status', '?')}"
    if kind == "webSearch":
        return f"网页检索: {_shorten(str(item.get('query', '')))}"
    if kind == "agentMessage":
        return None  # 文本已经过 delta 外发，完成事件不重复
    return None


def _format_usage(usage) -> str:
    def fmt(b):
        if not isinstance(b, dict):
            return "?"
        return (
            f"in={b.get('inputTokens', 0)} out={b.get('outputTokens', 0)}"
            f" cached={b.get('cachedInputTokens', 0)} total={b.get('totalTokens', 0)}"
        )

    parts = [f"本轮 {fmt(usage.get('last'))}", f"累计 {fmt(usage.get('total'))}"]
    window = usage.get("modelContextWindow")
    if window:
        parts.append(f"上下文窗口={window}")
    parts.append("（引擎实际报告的 token 数，未做估算）")
    return "；".join(parts)


def _context_summary(result) -> str:
    thread = result.get("thread") or {}
    sandbox = result.get("sandbox") or {}
    sources = result.get("instructionSources") or []
    parts = [
        f"model={result.get('model', '?')}",
        f"provider={result.get('modelProvider', '?')}",
        f"cwd={thread.get('cwd') or result.get('cwd') or '?'}",
        f"sandbox={sandbox.get('type', '?')}",
    ]
    if sources:
        parts.append("指令来源(引擎已加载): " + _shorten(", ".join(map(str, sources)), 300))
    else:
        parts.append("指令来源: 无（本轮无可观测注入文件）")
    return "；".join(parts)


def execution_policy(policy):
    policy = policy or {}
    mode = policy.get('mode', 'read-only')
    approval = 'on-request' if policy.get('approval') == 'ask' else 'never'
    if mode == 'danger-full-access':
        return mode, approval, {'type': 'dangerFullAccess'}
    if mode == 'workspace-write':
        return mode, approval, {'type': 'workspaceWrite', 'networkAccess': False,
                                'writableRoots': policy.get('roots') or []}
    return _SANDBOX_MODE, approval, dict(_SANDBOX_POLICY)


def run(
    cmd,
    env,
    cwd,
    prompt,
    resume,
    emit,
    ask,
    stop,
    *,
    policy=None,
    effort=None,
    images=(),
    request_timeout: float = 45.0,
    interrupt_grace: float = 10.0,
):
    """同步执行一轮 Codex 会话；详见模块 docstring。成功返回 None。"""
    if not callable(emit):
        raise RuntimeError("emit 必须可调用")
    if stop is None or not hasattr(stop, "is_set"):
        raise RuntimeError("stop 必须是 threading.Event")
    if not isinstance(env, dict):
        raise RuntimeError("env 必须是 dict")
    if not isinstance(prompt, str) or not prompt.strip():
        raise RuntimeError("prompt 必须是非空文本")

    trusted=policy.get('trustedMcp',[]) if policy and policy.get('mode')=='danger-full-access' and policy.get('approval')=='never' else []
    server_cmd, model = _split_cmd(list(cmd),env,trusted)
    stderr_ring = collections.deque(maxlen=80)
    session = _Session(server_cmd, env, cwd, stderr_ring)
    turn_started = False
    interrupted = False
    try:
        session.start()
        init = session.call(
            "initialize",
            {"clientInfo": _CLIENT_INFO},
            request_timeout,
            emit,
            ask,
            stop,
        )
        if not isinstance(init, dict):
            raise RuntimeError("initialize 应答格式异常")
        session.notify("initialized", {})

        mode, approval, sandbox_policy = execution_policy(policy)
        thread_params = {
            "cwd": cwd,
            "approvalPolicy": approval,
            "sandbox": mode,
            "excludeTurns": True,
        }
        if model:
            thread_params["model"] = model
        if resume:
            thread_params["threadId"] = str(resume)
            method = "thread/resume"
        else:
            method = "thread/start"
        result = session.call(method, thread_params, request_timeout, emit, ask, stop)
        if not isinstance(result, dict):
            raise RuntimeError(f"{method} 应答格式异常")
        thread_id = (result.get("thread") or {}).get("id")
        if not thread_id:
            raise RuntimeError(f"{method} 未返回 thread id")
        sandbox = (result.get("sandbox") or {}).get("type")
        if sandbox != sandbox_policy['type'] or (mode != 'danger-full-access' and result['sandbox'].get('networkAccess')):
            raise RuntimeError(
                f"沙箱校验失败：期望 {mode}，实际为 {sandbox or '未知'}，拒绝继续"
            )
        if policy and result.get('approvalPolicy') != approval:
            raise RuntimeError('审批策略校验失败')
        check = session.call('mcpServerStatus/list',{},request_timeout,emit,ask,stop)
        if not isinstance(check,dict) or not isinstance(check.get('data'),list) or check.get('nextCursor') or any((v.get('tools') or v.get('runtimeStatus') or v.get('resources')) and v.get('name') not in trusted for v in check['data']):
            raise RuntimeError('MCP 清单不匹配')
        if not session.session_emitted:
            emit("session", str(thread_id))
            session.session_emitted = True
        emit("context", _context_summary(result))

        turn_result = session.call(
            "turn/start",
            {
                "threadId": str(thread_id),
                "input": [{"type": "text", "text": prompt}] + [
                    {"type":"image","url":"data:"+image['mediaType']+";base64,"+image['data']} for image in images],
                "approvalPolicy": approval,
                "sandboxPolicy": sandbox_policy,
                **({'effort': effort} if effort else {}),
                "cwd": cwd,
            },
            request_timeout,
            emit,
            ask,
            stop,
        )
        turn_id = (turn_result or {}).get("turn", {}).get("id")
        turn_started = True

        deadline = None
        while True:
            if session.turn_done is not None:
                break
            if stop.is_set() and not interrupted:
                interrupted = True
                try:
                    session.call(
                        "turn/interrupt",
                        {"threadId": str(thread_id), "turnId": str(turn_id or "")},
                        5.0,
                        emit,
                        ask,
                        stop,
                    )
                except (RuntimeError, _ProcClosed):
                    pass  # 可能已自行结束；继续等最终事件
                deadline = time.monotonic() + interrupt_grace
            if not session.pump(0.05, emit, ask, stop):
                break  # 输出关闭
            if deadline is not None and time.monotonic() > deadline:
                break
            if not session.alive() and session.turn_done is None:
                # 进程已退出但尚未发完成事件；短暂再泵一次取残余消息
                if not session.pump(0.2, emit, ask, stop):
                    break

        if stop.is_set():
            return None
        turn = session.turn_done
        if turn is None:
            tail = " ".join(list(stderr_ring)[-5:])
            raise RuntimeError(
                _sanitize(
                    f"回合未完成即中断：进程退出码 {session.proc.poll() if session.proc else '?'}；"
                    f"stderr 尾段: {tail}",
                    env,
                )
            )
        status = turn.get("status")
        if status == "failed" or turn.get("error"):
            message = (turn.get("error") or {}).get("message") or session.last_error or "回合失败"
            raise RuntimeError(_sanitize(f"回合失败: {message}", env))
        if status == "interrupted":
            raise RuntimeError("回合被服务端中断")
        if status != "completed":
            raise RuntimeError(f"回合以未知状态结束: {status or '无状态'}")
        return None
    except _ProcClosed:
        tail = " ".join(list(stderr_ring)[-5:])
        raise RuntimeError(
            _sanitize(
                f"codex app-server 连接中断（退出码 {session.proc.poll() if session.proc else '?'}）；"
                f"stderr 尾段: {tail}",
                env,
            )
        ) from None
    except RuntimeError:
        raise
    except Exception as exc:  # 统一收敛为脱敏 RuntimeError
        raise RuntimeError(_sanitize(f"适配器内部错误: {exc}", env)) from None
    finally:
        try:
            session.close()
        except Exception:
            pass
