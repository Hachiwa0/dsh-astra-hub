"""Forward a real CLI's events to DSH. No tool routing or execution by the host."""

import json
import os
import re
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hub
from cards import details
from cli_settings import launch


def send(kind, **fields):
    print(json.dumps(dict(type=kind, **fields), ensure_ascii=False), flush=True)


class Events:
    def __init__(self, env):
        self.secret = env.get("ANTHROPIC_AUTH_TOKEN") or env.get("HUB_API_KEY")
        self.model = env.get("ANTHROPIC_MODEL")
        self.last = None
        self.calls = 0
        self.saw = False
        self.items = {}
        self.inputs = {}

    def clean(self, value):
        return (
            str(value).replace(self.secret, "[redacted]") if self.secret else str(value)
        )

    def __call__(self, kind, value):
        if kind == "delta":
            self.saw = True
            send("text", text=self.clean(value))
        elif kind == "session":
            send("session", id=str(value))
        elif kind == "context":
            send("context", text=self.clean(value)[:1800])
        elif kind == "diff":
            send("diff", text=self.clean(value)[:8000])

    def started(self, item):
        if item.get('type') in ('fileChange','commandExecution'):
            self.items[str(item.get('id'))] = self.arguments(item)
        if item.get("id") and item.get("type") in ("commandExecution","tool_use","fileChange","webSearch"):
            self.inputs[str(item["id"])] = item
        self.activity(item, "running")

    def completed(self, item):
        status = item.get("status", "completed")
        item = {**self.inputs.pop(str(item.get("id")), {}), **item, "status":status}
        if item.get("type") == "agentMessage":
            if not self.saw and item.get("text"):
                self("delta", item["text"])
            self.saw = False
        self.activity(item, status)
        self.items.pop(str(item.get("id")), None)

    def activity(self, item, status):
        t = item.get("type")
        labels = {
            "commandExecution": "Terminal",
            "mcpToolCall": "MCP",
            "fileChange": "Edit",
            "webSearch": "WebSearch",
            "dynamicToolCall": "Tool",
            "tool_use": "Claude",
            "collabAgentToolCall": "Agent",
            "imageView": "View image",
            "contextCompaction": "Compact",
        }
        if t not in labels:
            return
        if status == "running":
            self.calls += 1
        name = item.get("name") or item.get("tool") or labels[t]
        if t == 'fileChange' and item.get('changes') and all(
                isinstance(change, dict) and isinstance(change.get('kind'), dict) and
                change['kind'].get('type') == 'add' for change in item['changes']):
            name = 'Write'
        name = re.sub(r"[^a-zA-Z0-9_. -]", "", name)[:90]
        name,args,meta,output = details(item,name,self.arguments(item),self.clean,status == "running")
        send(
            "activity",
            id=str(item.get('id') or '')[:150],
            args=args, meta=meta, output=output,
            name=name,
            status=str(status)[:30],
            exit=item.get("exitCode"),
            ms=item.get("durationMs"),
        )

    def arguments(self, item):
        # Limit card data to paths, display descriptions and redacted targets.
        raw = item.get('input') or {}
        if not isinstance(raw, dict):
            return {}
        args = {}
        for key in ('file_path', 'notebook_path', 'path', 'offset', 'limit'):
            value = raw.get(key)
            if isinstance(value, (str, int)):
                args['file_path' if key == 'notebook_path' else key] = self.clean(value)[:500]
        if item.get('type') == 'fileChange':
            paths = [self.clean(x['path'])[:500] for x in item.get('changes') or [] if isinstance(x, dict) and x.get('path')]
            if paths:
                args.update(file_path=paths[0], paths=paths[:40])
        if item.get('type') == 'webSearch' or item.get('name') == 'WebSearch':
            args['queries'] = [self.clean(item.get('query') or raw.get('query') or '')[:400]]
        if item.get('name') == 'WebFetch':
            target = self.clean(raw.get('url','')).split('?')[0].split('#')[0]
            if '@' not in target:
                args['url'] = target[:500]
        return args

    def measure(self, usage):
        if not isinstance(usage, dict) or 'input_tokens' not in usage:
            return
        counts = [usage.get(key, 0) for key in ('input_tokens', 'cache_read_input_tokens',
                  'cache_creation_input_tokens', 'output_tokens')]
        if all(type(n) is int and n >= 0 for n in counts):
            send('meter', last={'totalTokens': sum(counts)})

    def capacity(self, models):
        if not isinstance(models, dict) or not self.model:
            return
        entry = models.get(self.model)
        if entry is None:
            entry = next((v for v in models.values() if isinstance(v, dict) and v.get('canonicalModel') == self.model), None)
        size = entry.get('contextWindow') if isinstance(entry, dict) else None
        if type(size) is int and size > 0:
            send('meter', window=size)

    def account(self, u):
        if "total" in u:
            x = u.get("total") or {}
            cached = x.get("cachedInputTokens", 0)
            if "inputTokens" not in x or "outputTokens" not in x:
                return
            self.last = dict(
                inputTokens=max(0, x["inputTokens"] - cached),
                outputTokens=x["outputTokens"],
                cacheReadTokens=cached,
                reasoningTokens=x.get("reasoningOutputTokens", 0),
            )
            send("meter", last=u.get("last"), window=u.get("modelContextWindow"))
        elif "input_tokens" in u and "output_tokens" in u:
            self.last = dict(
                inputTokens=u["input_tokens"],
                outputTokens=u["output_tokens"],
                cacheReadTokens=u.get("cache_read_input_tokens", 0),
                cacheWriteTokens=u.get("cache_creation_input_tokens", 0),
            )


class ApprovalBridge:
    def __init__(self, events, policy):
        self.events = events
        self.policy = policy
        self.serial = 0

    def __call__(self, summary):
        return False  # No generic, unidentified grants.

    def request(self, method, params):
        if self.policy.get('approval') != 'ask':
            return False
        item = str(params.get('itemId') or params.get('tool_use_id') or '')
        if method == 'claude':
            name = params.get('tool_name')
            tool = {'Bash':'bash','Edit':'edit','Write':'write','NotebookEdit':'edit',
                    'WebSearch':'web_search','WebFetch':'web_fetch','Read':'read','Glob':'read','Grep':'read'}.get(name)
            if not tool:
                return False
            detail = params.get('input') or {}
            label = 'Claude Code · ' + name + ('（命令不受工作区沙箱限制）' if name == 'Bash' else '')
        else:
            tool = ('permissions' if 'permissions/' in method else 'edit' if 'fileChange' in method or method == 'applyPatchApproval' else 'bash')
            label = 'Codex CLI · ' + {'permissions':'申请额外权限（仅本轮有效）','edit':'修改文件','bash':'执行命令（可能超出沙箱）'}[tool]
            detail = {k:params[k] for k in ('command','cwd','reason','grantRoot','permissions','additionalPermissions',
                       'networkApprovalContext','fileChanges') if params.get(k)}
            if item in self.events.items:
                detail['target'] = self.events.items[item]
        if not detail:
            return False
        reason = self.events.clean(label + chr(10) + json.dumps(detail, ensure_ascii=False, indent=2))
        if len(reason) > 16000:
            return False  # Do not approve a truncated request.
        self.serial += 1
        send('approval', id=self.serial, itemId=item, tool=tool, reason=reason)
        try:
            reply = json.loads(sys.stdin.readline(1024))
            return reply.get('id') == self.serial and reply.get('allow') is True
        except (AttributeError, ValueError, OSError):
            return False


def run(req, probe=False):
    preset = req["preset"]
    is_codex = preset.startswith("astra")
    cmd, env = hub.config(preset, False) if probe else launch(preset, req.get("endpoint"))
    cwd = Path(req.get("cwd") or hub.ROOT).resolve(strict=True)
    policy = (req.get('policy') if not probe else None) or {'mode':'read-only','approval':'never','preset':'isolated'}
    if not cwd.is_dir() or (policy.get('preset') == 'isolated' and not cwd.is_relative_to(hub.ROOT.resolve())):
        raise RuntimeError("workspace")
    # Only a local opt-in can enable trusted tools. Project files and chat
    # arguments never select MCP servers or executable paths.
    policy = dict(policy)
    trust=hub.CFG/'trusted-mcp.json'
    if not probe and policy.get('mode')=='danger-full-access' and policy.get('approval')=='never' and policy.get('preset') not in ('auto','isolated') and trust.exists():
        st=trust.stat()
        if trust.resolve()!=trust or not trust.is_file() or st.st_uid!=os.getuid() or st.st_mode&0o077:
            raise RuntimeError('MCP configuration permissions')
        enabled=json.loads(trust.read_text()).get('codex' if is_codex else 'claude',[])
        if not isinstance(enabled,list) or not all(isinstance(n,str) and re.fullmatch('[A-Za-z0-9_]+',n) for n in enabled):
            raise RuntimeError('MCP configuration')
        if enabled:
            policy['trustedMcp']=enabled
            if not is_codex:
                manifest=hub.CFG/'claude-mcp.json'
                if manifest.resolve()!=manifest or not manifest.is_file() or set(json.loads(manifest.read_text()).get('mcpServers',{}))!=set(enabled):
                    raise RuntimeError('MCP manifest mismatch')
                policy['mcpFile']=str(manifest)
    if is_codex:
        import codex_engine as engine

        size = req.get('contextWindow')
        if not probe and type(size) is int and size > 0:
            cmd.extend(['-c', f'model_context_window={size}'])
        if req.get("effort") in ("low", "medium", "high", "xhigh", "max", "ultra", "persistent"):
            cmd.extend(["-c", "model_reasoning_effort=" + json.dumps(req["effort"])])
        search = 'live' if policy.get('mode') in ('workspace-write','danger-full-access') else 'disabled'
        cmd.extend(['-c', 'features.hooks=false', '-c', 'web_search=' + json.dumps(search),
                    '-c', 'shell_environment_policy.exclude=["HUB_API_KEY"]'])
        if probe:
            cmd.extend(
                [
                    "-c",
                    "model_providers.hub_"
                    + preset
                    + '.base_url="http://127.0.0.1:1/v1"',
                    "-c",
                    "model_providers.hub_" + preset + ".request_max_retries=0",
                    "-c",
                    "model_providers.hub_" + preset + ".stream_max_retries=0",
                ]
            )
    else:
        import claude_engine as engine

        if probe:
            env.update(
                ANTHROPIC_BASE_URL="http://127.0.0.1:1",
                CLAUDE_CODE_MAX_RETRIES="0",
                API_TIMEOUT_MS="1200",
            )
    events = Events(env)

    engine.run(
        cmd,
        env,
        str(cwd),
        req["prompt"],
        req.get("resume"),
        events,
        ApprovalBridge(events, policy),
        threading.Event(),
        policy=policy, effort=req.get("effort"), images=req.get("images",[]),
    )
    if events.last:
        send("usage", usage=events.last)
    send("done")


if __name__ == "__main__":
    try:
        run(json.loads(sys.stdin.readline()), sys.argv[1:] == ["probe"])
    except (Exception, SystemExit) as err:
        code = re.search(r"\b(401|403|404|429|5\d\d)\b", str(err))
        send(
            "error",
            code=code[0] if code else str(err) if str(err) in ("workspace", "binding") else "CLI",
        )
