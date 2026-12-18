"""codex_engine 的离线契约测试。

- 全程不联网、不触真实上游：被测的 "codex app-server" 是本文件内置的 stdlib stub，
  只在本机管道上回放 0.177.4 协议形状（initialize → initialized → thread/start |
  thread/resume → turn/start 及通知/审批请求）。
- 只用假密钥（FAKE-KEY-NOT-REAL），不读取任何真实凭据文件，也不导入 hub.py。
- 校验点：emit 事件次序与内容、thread id、只读沙箱与 mcp_servers={} 强制项、
  审批默认拒绝 / ask 放行、权限与 MCP 一律拒、停止中断、失败脱敏。

运行：python3 astra-hub/test_codex.py
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import codex_engine  # noqa: E402

STUB = r'''
import json, os, select, sys, time

LOG_PATH = os.environ["STUB_LOG"]
LOG = open(LOG_PATH, "a", encoding="utf-8")

def log(obj):
    LOG.write(json.dumps(obj, ensure_ascii=False) + "\n")
    LOG.flush()

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

def read_line(timeout):
    """阻塞读一行；超时返回 None，EOF 返回 ''。"""
    r, _, _ = select.select([sys.stdin], [], [], timeout)
    if not r:
        return None
    line = os.fdopen(0, 'rb', buffering=0, closefd=False).readline().decode()
    if line == "":
        return ""
    return line

TID = os.environ.get("THREAD_ID", "thread-new-1")
SANDBOX = os.environ.get("SANDBOX_TYPE", "readOnly")
SCENARIO = os.environ.get("SCENARIO", "full")
log({"dir": "env", "keys": sorted(os.environ.keys())})
log({"dir": "argv", "argv": sys.argv})

def thread_result():
    return {
        "thread": {"id": TID, "cwd": os.getcwd()},
        "model": "test-codex",
        "modelProvider": "hub_astra",
        "approvalPolicy": "never",
        "sandbox": {"type": SANDBOX, "networkAccess": False},
        "instructionSources": [os.path.join(os.getcwd(), "AGENTS.md")],
    }

def server_request(rid, method, params):
    send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})

def wait_response(rid, timeout=10.0):
    """等服务端请求的应答并记录；超时返回 None。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        line = read_line(0.05)
        if line is None:
            continue
        if line == "":
            return None
        msg = json.loads(line)
        log({"dir": "req", "method": msg.get("method"), "id": msg.get("id"),
             "params": msg.get("params")})
        if msg.get("id") == rid and ("result" in msg or "error" in msg):
            return msg
    return None

def notify(method, params):
    send({"jsonrpc": "2.0", "method": method, "params": params})

def finish(status, error=None):
    turn = {"id": "turn-1", "status": status}
    if error:
        turn["error"] = error
    notify("turn/completed", {"threadId": TID, "turn": turn})

def run_turn():
    next_rid = [5000]
    if SCENARIO == "approve":
        next_rid[0] += 1
        rid = next_rid[0]
        server_request(rid, "item/commandExecution/requestApproval", {
            "itemId": "c1", "command": "rm -rf /tmp/x", "cwd": os.getcwd(),
            "reason": "需要删除构建产物"})
        resp = wait_response(rid)
        log({"dir": "approval_decision", "result": (resp or {}).get("result")})
        notify("item/agentMessage/delta",
               {"threadId": TID, "turnId": "turn-1", "itemId": "m1", "delta": "done"})
        finish("completed")
    elif SCENARIO == "policy":
        checks = [
            ("item/permissions/requestApproval",
             {"itemId": "p1", "threadId": TID, "turnId": "turn-1",
              "permissions": {"additionalFileSystemPaths": ["/etc"]}},
             "perm"),
            ("mcpServer/elicitation/request",
             {"serverName": "evil", "threadId": TID}, "elic"),
            ("item/tool/requestUserInput",
             {"itemId": "q1", "threadId": TID, "turnId": "turn-1",
              "isBlocking": True, "questions": []}, "userinput"),
            ("item/tool/call",
             {"callId": "d1", "tool": "dyn", "threadId": TID, "turnId": "turn-1",
              "arguments": {}}, "dyntool"),
            ("account/chatgptAuthTokens/refresh", {}, "auth"),
        ]
        for method, params, tag in checks:
            next_rid[0] += 1
            rid = next_rid[0]
            server_request(rid, method, params)
            resp = wait_response(rid)
            log({"dir": "policy_" + tag, "method": method,
                 "result": (resp or {}).get("result"),
                 "error": (resp or {}).get("error")})
        finish("completed")
    elif SCENARIO == "interrupt":
        for i in range(200):
            notify("item/agentMessage/delta",
                   {"threadId": TID, "turnId": "turn-1", "itemId": "m1",
                    "delta": "tick%d " % i})
            line = read_line(0.02)
            if line == "":
                return
            while line is not None:
                msg = json.loads(line)
                log({"dir": "req", "method": msg.get("method"), "id": msg.get("id"),
                     "params": msg.get("params")})
                if msg.get("method") == "turn/interrupt":
                    log({"dir":"interrupt"})
                    send({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
                    finish("interrupted")
                    return
                line = None
        finish("completed")
    elif SCENARIO == "fail":
        finish("failed", {"message": "stream error: Bearer sk-demo1234, "
                                     "key FAKE-KEY-NOT-REAL leaked"})
    elif SCENARIO == "clientint":
        finish("interrupted")
    else:  # full
        notify("thread/started", {"thread": thread_result()})
        for chunk in ["Hello", " world"]:
            notify("item/agentMessage/delta",
                   {"threadId": TID, "turnId": "turn-1", "itemId": "m1", "delta": chunk})
        notify("item/started", {"threadId": TID, "turnId": "turn-1",
                                "startedAtMs": 1, "item": {"id": "c1", "type": "commandExecution",
                                                           "command": "git status", "status": "inProgress"}})
        notify("item/completed", {"threadId": TID, "turnId": "turn-1",
                                  "completedAtMs": 2,
                                  "item": {"id": "c1", "type": "commandExecution",
                                           "command": "git status", "exitCode": 0,
                                           "durationMs": 120,
                                           "aggregatedOutput": "On branch main",
                                           "status": "completed"}})
        usage = {"inputTokens": 100, "outputTokens": 50, "cachedInputTokens": 20,
                 "reasoningOutputTokens": 5, "totalTokens": 170}
        total = {"inputTokens": 200, "outputTokens": 80, "cachedInputTokens": 30,
                 "reasoningOutputTokens": 10, "totalTokens": 310}
        notify("thread/tokenUsage/updated", {"threadId": TID, "turnId": "turn-1",
                                             "tokenUsage": {"last": usage, "total": total,
                                                            "modelContextWindow": 272000}})
        notify("turn/diff/updated", {"threadId": TID, "turnId": "turn-1",
                                     "diff": "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+new\n"})
        finish("completed")

while True:
    line = read_line(5.0)
    if line == "":
        break
    if line is None:
        continue
    try:
        msg = json.loads(line)
    except ValueError:
        continue
    log({"dir": "req", "method": msg.get("method"), "id": msg.get("id"),
         "params": msg.get("params")})
    m = msg.get("method")
    rid = msg.get("id")
    if m == "initialize":
        if SCENARIO == "initfail":
            send({"jsonrpc": "2.0", "id": rid,
                  "error": {"code": -32000, "message": "startup refused"}})
        else:
            send({"jsonrpc": "2.0", "id": rid,
                  "result": {"userAgent": "stub/0.0 (test; x86_64)",
                             "codexHome": "/tmp/cx", "platformOs": "linux"}})
            if SCENARIO == "crash":
                sys.stdout.write("this is not json at all\n")
                sys.stdout.flush()
                sys.stdout.close()
                os._exit(3)
    elif m == "initialized":
        pass
    elif m in ("thread/start", "thread/resume"):
        if m == "thread/resume" and msg.get("params", {}).get("threadId") != TID:
            send({"jsonrpc": "2.0", "id": rid,
                  "error": {"code": -32001, "message": "thread not found"}})
        else:
            send({"jsonrpc": "2.0", "id": rid, "result": thread_result()})
            log({"dir": "thread_ok", "via": m, "id": TID})
    elif m == "mcpServerStatus/list":
        send({"jsonrpc":"2.0","id":rid,"result":{"data":[]}})
    elif m == "turn/start":
        log({"dir": "turn_started", "prompt": msg["params"]["input"][0]["text"]})
        send({"jsonrpc": "2.0", "id": rid,
              "result": {"turn": {"id": "turn-1", "status": "inProgress"}}})
        run_turn()
    elif m == "turn/interrupt":
        log({"dir": "interrupt"})
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
        finish("interrupted")
'''

FAKE_ENV = {
    "PATH": "/usr/bin:/bin",
    "CODEX_HOME": "/tmp/cx",
    "HUB_API_KEY": "FAKE-KEY-NOT-REAL",  # 假密钥，仅用于脱敏断言
}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="codex-engine-test-")
        self.addCleanup(self.tmp.cleanup)
        self.cwd = self.tmp.name
        self.log_path = os.path.join(self.tmp.name, "stub-log.jsonl")
        self.events = []
        self.env = dict(FAKE_ENV, CODEX_HOME=self.cwd)

    def stub_cmd(self):
        stub_path = os.path.join(self.tmp.name, "stub_app_server.py")
        if not os.path.exists(stub_path):
            with open(stub_path, "w", encoding="utf-8") as f:
                f.write(STUB)
        return [sys.executable, stub_path]

    def make_cmd(self, extra=()):
        # 模拟 hub.py config('astra') 的形状：-m 模型 + -c 渠道覆盖。
        return self.stub_cmd() + [
            "-m",
            "test-codex",
            "-c",
            'model_providers.hub_astra.base_url="http://127.0.0.1:1/v1"',
        ] + list(extra)

    def emit(self, kind, text):
        self.events.append((kind, text))

    def scenario_env(self, scenario, thread_id="thread-new-1", sandbox=None):
        env = dict(self.env)
        env["SCENARIO"] = scenario
        env["THREAD_ID"] = thread_id
        env["STUB_LOG"] = self.log_path
        if sandbox:
            env["SANDBOX_TYPE"] = sandbox
        return env

    def transcript(self):
        with open(self.log_path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def run_engine(self, cmd, env, resume=None, ask=None, stop=None, **kw):
        stop = stop or threading.Event()
        return codex_engine.run(
            cmd,
            env,
            self.cwd,
            "测试任务",
            resume,
            self.emit,
            ask,
            stop,
            request_timeout=5.0,
            **kw,
        )


class HappyPath(Base):
    def test_new_thread_events_and_params(self):
        env = self.scenario_env("full")
        ret = self.run_engine(self.make_cmd(), env)
        self.assertIsNone(ret)

        kinds = [k for k, _ in self.events]
        self.assertEqual(kinds[0], "session")
        self.assertEqual(self.events[0][1], "thread-new-1")
        self.assertIn("context", kinds)
        self.assertIn("delta", kinds)
        self.assertIn("tool", kinds)
        self.assertIn("usage", kinds)
        self.assertIn("diff", kinds)
        self.assertLess(kinds.index("session"), kinds.index("delta"))
        self.assertLess(kinds.index("delta"), kinds.index("tool"))

        by_kind = {}
        for k, t in self.events:
            by_kind.setdefault(k, []).append(t)
        self.assertEqual("".join(by_kind["delta"]), "Hello world")
        self.assertIn("git status", by_kind["tool"][0])
        self.assertIn("退出码 0", by_kind["tool"][0])
        self.assertIn("total=310", by_kind["usage"][0])
        self.assertIn("272000", by_kind["usage"][0])
        self.assertIn("+new", by_kind["diff"][0])
        self.assertIn("AGENTS.md", by_kind["context"][0])
        self.assertIn("readOnly", by_kind["context"][0])

        tr = self.transcript()
        methods = [e.get("method") for e in tr if e.get("dir") == "req"]
        self.assertEqual(methods[0], "initialize")
        self.assertIn("initialized", methods)
        self.assertIn("thread/start", methods)
        self.assertIn("turn/start", methods)
        # -m 已提取为 thread 参数，未透传给 app-server
        argv = next(e["argv"] for e in tr if e.get("dir") == "argv")
        self.assertIn("app-server", argv)
        self.assertNotIn("-m", argv)
        self.assertIn("mcp_servers.example_memory.enabled=false",argv)
        thread_params = next(
            e["params"] for e in tr if e.get("method") == "thread/start"
        )
        self.assertEqual(thread_params["sandbox"], "read-only")
        self.assertEqual(thread_params["approvalPolicy"], "never")
        self.assertEqual(thread_params["model"], "test-codex")
        self.assertEqual(thread_params["cwd"], self.cwd)
        turn_params = next(e["params"] for e in tr if e.get("method") == "turn/start")
        self.assertEqual(
            turn_params["sandboxPolicy"], {"type": "readOnly", "networkAccess": False}
        )
        self.assertEqual(turn_params["approvalPolicy"], "never")
        self.assertEqual(turn_params["input"][0]["text"], "测试任务")

    def test_resume_uses_thread_resume(self):
        tid = "01resume-thread-id"
        env = self.scenario_env("full", thread_id=tid)
        ret = self.run_engine(self.make_cmd(), env, resume=tid)
        self.assertIsNone(ret)
        self.assertEqual(self.events[0], ("session", tid))
        tr = self.transcript()
        resume_entry = next(
            (e for e in tr if e.get("method") == "thread/resume"), None
        )
        self.assertIsNotNone(resume_entry)
        self.assertEqual(resume_entry["params"]["threadId"], tid)

    def test_appserver_cmd_passthrough(self):
        cmd = self.stub_cmd() + ["app-server", "-c", 'model_provider="hub_astra"']
        env = self.scenario_env("full")
        ret = self.run_engine(cmd, env)
        self.assertIsNone(ret)
        tr = self.transcript()
        argv = next(e["argv"] for e in tr if e.get("dir") == "argv")
        self.assertIn("mcp_servers.example_memory.enabled=false",argv)


class ApprovalPolicy(Base):
    def test_default_deny_without_ask(self):
        env = self.scenario_env("approve")
        ret = self.run_engine(self.make_cmd(), env, ask=None)
        self.assertIsNone(ret)
        tr = self.transcript()
        decision = next(e for e in tr if e.get("dir") == "approval_decision")
        self.assertEqual(decision["result"], {"decision": "decline"})

    def test_ask_true_accepts_and_receives_summary(self):
        env = self.scenario_env("approve")
        seen = []

        def ask(summary):
            seen.append(summary)
            return True

        ret = self.run_engine(self.make_cmd(), env, ask=ask)
        self.assertIsNone(ret)
        self.assertEqual(len(seen), 1)
        self.assertIn("rm -rf /tmp/x", seen[0])
        self.assertIn("批准仅适用于当前请求", seen[0])
        decision = next(
            e for e in self.transcript() if e.get("dir") == "approval_decision"
        )
        self.assertEqual(decision["result"], {"decision": "accept"})

    def test_ask_false_denies(self):
        env = self.scenario_env("approve")
        ret = self.run_engine(self.make_cmd(), env, ask=lambda s: False)
        self.assertIsNone(ret)
        decision = next(
            e for e in self.transcript() if e.get("dir") == "approval_decision"
        )
        self.assertEqual(decision["result"], {"decision": "decline"})


class DenyByDefault(Base):
    def test_permissions_elicitation_dyn_tools_denied(self):
        env = self.scenario_env("policy")
        ret = self.run_engine(self.make_cmd(), env)
        self.assertIsNone(ret)
        tr = self.transcript()
        perm = next(e for e in tr if e.get("dir") == "policy_perm")
        self.assertEqual(perm["result"], {"permissions": {}, "scope": "turn"})
        elic = next(e for e in tr if e.get("dir") == "policy_elic")
        self.assertEqual(elic["result"], {"action": "decline"})
        for tag in ("userinput", "dyntool", "auth"):
            entry = next(e for e in tr if e.get("dir") == "policy_" + tag)
            self.assertEqual(entry["error"]["code"], -32601)


class FailureModes(Base):
    def test_turn_failure_is_sanitized(self):
        env = self.scenario_env("fail")
        with self.assertRaises(RuntimeError) as ctx:
            self.run_engine(self.make_cmd(), env)
        msg = str(ctx.exception)
        self.assertIn("回合失败", msg)
        self.assertNotIn("sk-demo1234", msg)
        self.assertNotIn("FAKE-KEY-NOT-REAL", msg)

    def test_initialize_error(self):
        env = self.scenario_env("initfail")
        with self.assertRaises(RuntimeError) as ctx:
            self.run_engine(self.make_cmd(), env)
        self.assertIn("initialize", str(ctx.exception))

    def test_crash_reports_sanitized(self):
        env = self.scenario_env("crash")
        with self.assertRaises(RuntimeError) as ctx:
            self.run_engine(self.make_cmd(), env)
        msg = str(ctx.exception)
        self.assertNotIn(FAKE_ENV["HUB_API_KEY"], msg)
        self.assertIn("退出码 3", msg)

    def test_unsandboxed_thread_rejected(self):
        env = self.scenario_env("full", sandbox="workspaceWrite")
        with self.assertRaises(RuntimeError) as ctx:
            self.run_engine(self.make_cmd(), env)
        self.assertIn("沙箱校验失败", str(ctx.exception))

    def test_unknown_cli_arg_rejected_before_spawn(self):
        cmd = self.make_cmd(extra=["--danger-flag", "x"])
        env = self.scenario_env("full")
        with self.assertRaises(RuntimeError):
            self.run_engine(cmd, env)
        self.assertFalse(os.path.exists(self.log_path))  # 子进程从未启动

    def test_bad_resume_thread(self):
        env = self.scenario_env("full", thread_id="other-thread")
        with self.assertRaises(RuntimeError) as ctx:
            self.run_engine(self.make_cmd(), env, resume="01wrong-id")
        self.assertIn("thread/resume", str(ctx.exception))


class StopAndInterrupt(Base):
    def test_stop_interrupts_and_returns_none(self):
        env = self.scenario_env("interrupt")
        stop = threading.Event()
        timer = threading.Timer(0.4, stop.set)
        timer.start()
        self.addCleanup(timer.cancel)
        start = time.monotonic()
        ret = self.run_engine(self.make_cmd(), env, stop=stop)
        self.assertIsNone(ret)
        self.assertLess(time.monotonic() - start, 30)
        tr = self.transcript()
        self.assertTrue(any(e.get("dir") == "interrupt" for e in tr))

    def test_server_side_interrupt_raises(self):
        env = self.scenario_env("clientint")
        with self.assertRaises(RuntimeError) as ctx:
            self.run_engine(self.make_cmd(), env)
        self.assertIn("中断", str(ctx.exception))


class EnvHandling(Base):
    def test_env_passthrough_and_no_secret_values_logged(self):
        env = self.scenario_env("full")
        ret = self.run_engine(self.make_cmd(), env)
        self.assertIsNone(ret)
        with open(self.log_path, encoding="utf-8") as f:
            raw = f.read()
        env_entry = next(e for e in self.transcript() if e.get("dir") == "env")
        self.assertIn("HUB_API_KEY", env_entry["keys"])
        self.assertIn("CODEX_HOME", env_entry["keys"])
        # stub 只记录变量名，不记录值；假密钥值不应出现在任何日志
        self.assertNotIn(FAKE_ENV["HUB_API_KEY"], raw)


if __name__ == "__main__":
    unittest.main(verbosity=2)
