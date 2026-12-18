#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""claude_engine 离线测试：假密钥 + 假 claude 可执行。

- 不访问任何网络（上游地址指向本机关闭端口且假二进制从不外联）；
- 不读取真实凭据（环境覆写 ANTHROPIC_AUTH_TOKEN 为假值）；
- 覆盖：事件流映射（delta/session/tool/usage/context）、审批回传
  （allow/deny 控制协议、越界读取 ask、写入/命令/MCP 硬拒绝）、stop 中断、
  失败路径（is_error、崩溃、无 result）、脱敏、resume、flag 注入与禁参拦截。

运行：python3 test_claude.py
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import claude_engine as ce  # noqa: E402

FAKE_TOKEN = "fake-key-offline-000"

# ---------------------------------------------------------------- 假 CLI 脚本
FAKE_SOURCE = r'''#!/usr/bin/env python3
import json, os, select, sys, time

SCEN = os.environ.get("FAKE_SCENARIO", "happy")
WORK = os.environ.get("FAKE_DIR", "/tmp")
CWD = os.getcwd()
SID = os.environ.get("FAKE_SESSION", "fb-session-0001")

def emit(line):
    sys.stdout.write(json.dumps(line, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def pump_until(pred, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        ready, _, _ = select.select([sys.stdin], [], [], 0.1)
        if not ready:
            continue
        line = sys.stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("type") == "control_response":
            with open(os.path.join(WORK, "responses.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps(msg, ensure_ascii=False) + "\n")
        if pred(msg):
            return msg
    return None

def init():
    emit({"type": "system", "subtype": "init", "session_id": SID, "cwd": CWD,
          "model": "test-claude", "permissionMode": "default",
          "tools": ["Read", "Glob", "Grep"], "mcp_servers": [],
          "skills": ["demo"]})

def delta(text):
    emit({"type": "stream_event",
          "event": {"type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": text}},
          "session_id": SID})

def ask_use_tool(rid, tool, inp):
    emit({"type": "control_request", "request_id": rid,
          "request": {"subtype": "can_use_tool", "tool_name": tool, "input": inp}})

def tool_result(tid, ok=True, content="r"):
    emit({"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tid, "is_error": not ok,
         "content": content}]}})

def result(text="done", is_error=False):
    emit({"type": "result",
          "subtype": "error_during_execution" if is_error else "success",
          "is_error": is_error, "result": text, "session_id": SID,
          "usage": {"input_tokens": 11, "output_tokens": 7,
                    "cache_read_input_tokens": 3,
                    "cache_creation_input_tokens": 2},
          "total_cost_usd": 0.0123, "duration_ms": 4200, "num_turns": 1})

with open(os.path.join(WORK, "argv.json"), "w", encoding="utf-8") as f:
    json.dump(sys.argv[1:], f, ensure_ascii=False)

# 首条输入必须是 user 消息（双向 stream-json 契约）。
if pump_until(lambda m: m.get("type") == "user", timeout=10) is None:
    sys.exit(4)

if SCEN == "happy":
    init()
    delta("Hello ")
    delta("world")
    emit({"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "text", "text": "Hello world"},
        {"type": "tool_use", "id": "tu1", "name": "Read",
         "input": {"file_path": os.path.join(CWD, "ok.txt")}}]}})
    tool_result("tu1", True, "file body")
    result("完成")
elif SCEN == "no_partial":
    init()
    emit({"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "text", "text": "完整回复文本"}]}})
    result()
elif SCEN == "resume":
    argv = sys.argv[1:]
    ok = "--resume" in argv and argv[argv.index("--resume") + 1] == os.environ["FAKE_SESSION"]
    if not ok:
        sys.exit(6)
    init()
    result()
elif SCEN == "gate":
    init()
    ask_use_tool("req-1", os.environ["FAKE_TOOL"],
                 json.loads(os.environ.get("FAKE_INPUT", "{}")))
    msg = pump_until(lambda m: m.get("type") == "control_response", timeout=15)
    if msg is None:
        sys.exit(5)
    resp = msg.get("response") or {}
    inner = resp.get("response") or {}
    with open(os.path.join(WORK, "last_behavior.json"), "w", encoding="utf-8") as f:
        json.dump({"subtype": resp.get("subtype"), "behavior": inner.get("behavior"),
                   "message": inner.get("message"), "updatedInput": inner.get("updatedInput")},
                  f, ensure_ascii=False)
    tool_result("tu1", inner.get("behavior") == "allow")
    result()
elif SCEN == "interrupt":
    init()
    delta("第一段")
    got = pump_until(lambda m: m.get("type") == "control_request"
                     and (m.get("request") or {}).get("subtype") == "interrupt",
                     timeout=15)
    if got is None:
        sys.exit(3)
    result("interrupted")
elif SCEN == "crash":
    init()
    sys.stderr.write("模拟崩溃")
    sys.exit(1)
elif SCEN == "no_result":
    init()
    sys.exit(0)
elif SCEN == "bad_error":
    init()
    result("上游错误 泄漏" + os.environ.get("ANTHROPIC_AUTH_TOKEN", "") + "爆炸", True)
elif SCEN == "malformed":
    sys.stdout.write("not-json-garbage\n")
    sys.stdout.flush()
    init()
    result()
else:
    sys.exit(8)
'''


def base_env(extra=None):
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("ANTHROPIC_", "CLAUDE_", "CODEX_", "DSH_"))
    }
    env["PATH"] = os.environ.get("PATH", "/usr/bin:/bin")
    env["ANTHROPIC_AUTH_TOKEN"] = FAKE_TOKEN
    env["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:1"
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    if extra:
        env.update(extra)
    return env


class Harness:
    """每个用例独立的临时目录 + 假 CLI + 事件收集器。"""

    def __init__(self, test):
        self.dir = tempfile.mkdtemp(prefix="claude-engine-test-")
        self.ws = os.path.join(self.dir, "ws")
        os.makedirs(self.ws)
        with open(os.path.join(self.ws, "ok.txt"), "w", encoding="utf-8") as f:
            f.write("workspace file")
        self.fake = os.path.join(self.dir, "claude-fake.py")
        with open(self.fake, "w", encoding="utf-8") as f:
            f.write(FAKE_SOURCE)
        os.chmod(self.fake, 0o755)
        self.events = []
        self.ask_calls = []
        self.ask_result = True
        self.cmd = [
            self.fake,
            "--setting-sources",
            "user",
            "--strict-mcp-config",
            "--mcp-config",
            os.path.join(self.dir, "claude-mcp.json"),
            "--model",
            "test-claude",
            "--permission-mode",
            "default",
        ]

    def emit(self, kind, text):
        self.events.append((kind, text))

    def ask(self, summary):
        self.ask_calls.append(summary)
        return self.ask_result

    def run(self, scenario, prompt="你好", resume=None, ask_result=True,
            extra_env=None, timeout=60):
        self.ask_result = ask_result
        env = base_env(
            {
                "FAKE_SCENARIO": scenario,
                "FAKE_DIR": self.dir,
                **(extra_env or {}),
            }
        )
        stop = threading.Event()
        box = {}

        def target():
            try:
                box["value"] = ce.run(
                    cmd=list(self.cmd),
                    env=env,
                    cwd=self.ws,
                    prompt=prompt,
                    resume=resume,
                    emit=self.emit,
                    ask=self.ask,
                    stop=stop,
                )
            except Exception as exc:  # noqa: BLE001
                box["error"] = exc

        thread = threading.Thread(target=target)
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            stop.set()
            thread.join(15)
            raise AssertionError(f"run 超时未返回（scenario={scenario}）")
        return box, stop

    def read(self, name):
        path = os.path.join(self.dir, name)
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def cleanup(self):
        shutil.rmtree(self.dir, ignore_errors=True)


class ClaudeEngineTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)

    def tearDown(self):
        self.h.cleanup()

    # ---- 事件流映射 ----
    def test_happy_path_emits_session_context_delta_tool_usage(self):
        box, _ = self.h.run("happy")
        self.assertNotIn("error", box)
        self.assertIsNone(box["value"])
        kinds = [k for k, _ in self.h.events]
        self.assertEqual(kinds[0], "session")
        self.assertEqual(kinds[1], "context")
        self.assertIn("usage", kinds)
        deltas = [t for k, t in self.h.events if k == "delta"]
        self.assertEqual(deltas, ["Hello ", "world"])  # 增量精确、无整段双发
        tools = [t for k, t in self.h.events if k == "tool"]
        self.assertTrue(any("调用 Read" in t for t in tools))
        self.assertTrue(any("完成" in t for t in tools))
        usage = [t for k, t in self.h.events if k == "usage"][0]
        self.assertIn("input=11", usage)
        self.assertIn("output=7", usage)
        self.assertIn("cost_usd=0.012300", usage)
        self.assertIn("引擎result事件实际报告", usage)
        ctx = [t for k, t in self.h.events if k == "context"][0]
        self.assertIn("model=test-claude", ctx)
        self.assertIn("mcp=无", ctx)
        self.assertIn("init事件", ctx)

    def test_fallback_full_text_without_partial(self):
        box, _ = self.h.run("no_partial")
        self.assertNotIn("error", box)
        deltas = [t for k, t in self.h.events if k == "delta"]
        self.assertEqual(deltas, ["完整回复文本"])

    def test_malformed_line_is_tolerated(self):
        box, _ = self.h.run("malformed")
        self.assertNotIn("error", box)

    def test_resume_passthrough_and_session(self):
        box, _ = self.h.run(
            "resume", resume="fb-session-0001",
            extra_env={"FAKE_SESSION": "fb-session-0001"},
        )
        self.assertNotIn("error", box)
        self.assertEqual([t for k, t in self.h.events if k == "session"],
                         ["fb-session-0001"])

    # ---- 审批与只读策略 ----
    def gate(self, tool, inp, ask_result=True):
        extra = {
            "FAKE_TOOL": tool,
            "FAKE_INPUT": json.dumps(inp, ensure_ascii=False),
        }
        box, _ = self.h.run("gate", ask_result=ask_result, extra_env=extra)
        self.assertNotIn("error", box)
        return self.h.read("last_behavior.json")

    def test_write_is_denied_without_ask(self):
        behavior = self.gate("Write", {"file_path": os.path.join(self.h.ws, "x.py")})
        self.assertEqual(behavior["behavior"], "deny")
        self.assertEqual(self.h.ask_calls, [])  # 写入无审批通道
        self.assertTrue(any("策略拒绝 Write" in t for k, t in self.h.events if k == "tool"))

    def test_bash_is_denied_without_ask(self):
        behavior = self.gate("Bash", {"command": "ls"})
        self.assertEqual(behavior["behavior"], "deny")
        self.assertEqual(self.h.ask_calls, [])

    def test_mcp_tool_is_denied_without_ask(self):
        behavior = self.gate(
            "mcp__example_browser__browser_navigate", {"url": "https://x"}
        )
        self.assertEqual(behavior["behavior"], "deny")
        self.assertEqual(self.h.ask_calls, [])
        self.assertTrue(any("MCP 已在本引擎中禁用" in t for k, t in self.h.events if k == "tool"))

    def test_inside_read_allowed_without_ask(self):
        behavior = self.gate(
            "Read", {"file_path": os.path.join(self.h.ws, "ok.txt")}
        )
        self.assertEqual(behavior["behavior"], "allow")
        self.assertEqual(behavior["updatedInput"],
                         {"file_path": os.path.join(self.h.ws, "ok.txt")})
        self.assertEqual(self.h.ask_calls, [])

    def test_outside_read_asks_and_allows(self):
        behavior = self.gate("Read", {"file_path": "/etc/hostname"})
        self.assertEqual(behavior["behavior"], "allow")
        self.assertEqual(len(self.h.ask_calls), 1)
        self.assertIn("/etc/hostname", self.h.ask_calls[0])
        self.assertIn("只读", self.h.ask_calls[0])

    def test_outside_read_ask_deny(self):
        behavior = self.gate("Read", {"file_path": "/etc/hostname"}, ask_result=False)
        self.assertEqual(behavior["behavior"], "deny")
        self.assertEqual(len(self.h.ask_calls), 1)

    def test_symlink_escape_is_treated_as_outside(self):
        link = os.path.join(self.h.ws, "escape")
        try:
            os.symlink("/etc", link)
        except OSError:
            self.skipTest("不支持符号链接")
        behavior = self.gate("Read", {"file_path": os.path.join(link, "hostname")})
        self.assertEqual(behavior["behavior"], "allow")  # 经 ask 放行（默认拒绝路径）
        self.assertEqual(self.h.ask_result, True)
        self.assertEqual(len(self.h.ask_calls), 1)

    # ---- 停止与失败路径 ----
    def test_stop_sends_interrupt_and_returns_none(self):
        box = {}
        stop = threading.Event()
        env = base_env({"FAKE_SCENARIO": "interrupt", "FAKE_DIR": self.h.dir})
        thread = threading.Thread(
            target=lambda: box.update(
                value=ce.run(
                    cmd=list(self.h.cmd), env=env, cwd=self.h.ws, prompt="你好",
                    resume=None, emit=self.h.emit, ask=self.h.ask, stop=stop,
                )
            )
        )
        thread.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if any(k == "delta" for k, _ in self.h.events):
                break
            time.sleep(0.05)
        stop.set()
        thread.join(30)
        self.assertFalse(thread.is_alive())
        # run 正常返回 None（取消不是失败）
        self.assertIsNone(box.get("value"))
        self.assertNotIn("error", box)
        # init/session 正常发出
        self.assertTrue(any(k == "session" for k, _ in self.h.events))
        # 假 CLI 收到 interrupt 后才会发出 result/usage；否则 15 秒后 exit 3
        # 导致引擎抛"未返回 result"。能拿到 usage 即证明 interrupt 回传生效。
        self.assertTrue(any(k == "usage" for k, _ in self.h.events))

    def test_is_error_raises_sanitized_runtimeerror(self):
        box, _ = self.h.run("bad_error")
        self.assertIn("error", box)
        message = str(box["error"])
        self.assertIsInstance(box["error"], RuntimeError)
        self.assertIn("爆炸", message)
        self.assertNotIn(FAKE_TOKEN, message)  # 密钥值必须被打码

    def test_crash_raises_runtimeerror(self):
        box, _ = self.h.run("crash")
        self.assertIn("error", box)
        self.assertIsInstance(box["error"], RuntimeError)
        self.assertIn("result", str(box["error"]))

    def test_no_result_raises_runtimeerror(self):
        box, _ = self.h.run("no_result")
        self.assertIn("error", box)
        self.assertIsInstance(box["error"], RuntimeError)

    def test_spawn_failure_raises(self):
        box = {}
        thread = threading.Thread(
            target=lambda: box.update(
                error=_capture(
                    ce.run,
                    cmd=["/nonexistent/claude-xyz"],
                    env=base_env(), cwd=self.h.ws, prompt="x", resume=None,
                    emit=self.h.emit, ask=self.h.ask,
                    stop=threading.Event(),
                )
            )
        )
        thread.start()
        thread.join(30)
        self.assertIsInstance(box.get("error"), RuntimeError)

    def test_invalid_inputs_raise(self):
        with self.assertRaises(RuntimeError):
            ce.run(cmd=[], env={}, cwd=self.h.ws, prompt="x", resume=None,
                   emit=self.h.emit, ask=self.h.ask, stop=threading.Event())
        with self.assertRaises(RuntimeError):
            ce.run(cmd=self.h.cmd, env={}, cwd="/nonexistent-dir-xyz", prompt="x",
                   resume=None, emit=self.h.emit, ask=self.h.ask,
                   stop=threading.Event())
        with self.assertRaises(RuntimeError):
            ce.run(cmd=self.h.cmd, env={}, cwd=self.h.ws, prompt=123, resume=None,
                   emit=self.h.emit, ask=self.h.ask, stop=threading.Event())

    # ---- 启动参数注入与禁参 ----
    def argv(self):
        data = self.h.read("argv.json")
        self.assertIsNotNone(data)
        return data

    def test_flags_injected(self):
        self.h.run("happy")
        argv = self.argv()
        self.assertIn("--print", argv)
        i = argv.index("--input-format")
        self.assertEqual(argv[i + 1], "stream-json")
        j = argv.index("--output-format")
        self.assertEqual(argv[j + 1], "stream-json")
        self.assertIn("--verbose", argv)
        self.assertIn("--include-partial-messages", argv)
        t = argv.index("--tools")
        self.assertEqual(argv[t + 1], "Read,Glob,Grep")
        m = argv.index("--mcp-config")
        self.assertEqual(argv[m + 1], '{"mcpServers":{}}')  # MCP 清单清空
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("--permission-mode", argv)
        for flag in ("--dangerously-skip-permissions",
                     "--allow-dangerously-skip-permissions",
                     "--permission-prompt-tool", "--add-dir"):
            self.assertNotIn(flag, argv)

    def test_caller_inputs_not_mutated(self):
        cmd = list(self.h.cmd)
        env = base_env({"FAKE_SCENARIO": "happy", "FAKE_DIR": self.h.dir})
        env_snapshot = dict(env)
        ce.run(cmd=cmd, env=env, cwd=self.h.ws, prompt="你好", resume=None,
               emit=self.h.emit, ask=self.h.ask, stop=threading.Event())
        self.assertEqual(cmd, self.h.cmd)
        self.assertEqual(env, env_snapshot)

    def test_forbidden_flags_rejected_before_spawn(self):
        for bad in (
            ["--dangerously-skip-permissions"],
            ["--allow-dangerously-skip-permissions"],
            ["--permission-prompt-tool", "mcp://x"],
            ["--add-dir", "/tmp"],
            ["--permission-mode", "bypassPermissions"],
            ["--permission-mode", "acceptEdits"],
        ):
            with self.assertRaises(RuntimeError):
                ce.run(cmd=[self.h.fake] + bad, env=base_env(), cwd=self.h.ws,
                       prompt="x", resume=None, emit=self.h.emit, ask=self.h.ask,
                       stop=threading.Event())

    # ---- 内部函数单元 ----
    def test_decide_policy_table(self):
        ws = self.h.ws
        self.assertEqual(ce._decide("Read", {"file_path": ws + "/a"}, ws)[0], "allow")
        self.assertEqual(ce._decide("Glob", {"path": ws}, ws)[0], "allow")
        self.assertEqual(ce._decide("Grep", {}, ws)[0], "allow")
        self.assertEqual(ce._decide("Read", {"file_path": "/etc/passwd"}, ws)[0], "ask")
        self.assertEqual(ce._decide("Write", {"file_path": ws + "/a"}, ws)[0], "deny")
        self.assertEqual(ce._decide("Edit", {"file_path": ws + "/a"}, ws)[0], "deny")
        self.assertEqual(ce._decide("Bash", {"command": "ls"}, ws)[0], "deny")
        self.assertEqual(ce._decide("mcp__a__b", {}, ws)[0], "deny")
        self.assertEqual(ce._decide("NotebookEdit", {"notebook_path": ws + "/n"}, ws)[0], "deny")

    def test_build_env_hardening(self):
        env = ce._build_env({
            "PATH": "/usr/bin",
            "ANTHROPIC_AUTH_TOKEN": FAKE_TOKEN,
            "CLAUDE_CODE_DANGEROUSLY_SKIP_PERMISSIONS": "1",
            "OTHER": "v",
        })
        self.assertNotIn("CLAUDE_CODE_DANGEROUSLY_SKIP_PERMISSIONS", env)
        self.assertEqual(env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1")
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], FAKE_TOKEN)  # 渠道凭据原样传递

    def test_sanitize_masks_secrets(self):
        msg = ce._sanitize("错误 token=" + FAKE_TOKEN, {"ANTHROPIC_AUTH_TOKEN": FAKE_TOKEN})
        self.assertNotIn(FAKE_TOKEN, msg)
        self.assertIn("***", msg)


def _capture(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
        return None
    except Exception as exc:  # noqa: BLE001
        return exc


if __name__ == "__main__":
    unittest.main(verbosity=2)
