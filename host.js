import { NativeCLI } from './native.js';
import { bindPermissions } from './permissions.js';
import { execFile } from "node:child_process";
import { fileURLToPath } from "node:url";
import { homedir } from "node:os";
import { join } from "node:path";
// Use the running installation's Session class, not a second bundled copy.
const root = process.env.DSH_INSTALL_DIR || process.env.ASTRA_DSH_INSTALL_DIR;
const { appendPluginRecord } = await import(join(root, 'node_modules/@deepseek-ai/dsh-session/lib/index.js'));
const {isAgentLoopRequest} = await import(join(root,'node_modules/@deepseek-ai/dsh-llm/lib/index.js'));
export const inject = ['workingDirectory','attachments','agents','approval','permissionPresets','sandboxPolicy', "llm", "sessions", "webServer", "connection"];
function demand(ok) {
  if (!ok) throw Error("invalid");
}
function settings() {
  const children = new Set();
  return {
    dispose() {
      for (const p of children) p.kill();
    },
    dispatch(data) {
      const {op}=data;
      demand(['info','apiSave','skillRead','skillSave','skillToggle','discover'].includes(op));
      demand(children.size < 3);
      return new Promise((resolve, reject) => {
        const proc = execFile(
          "/usr/bin/python3",
          ["-I", "-B", fileURLToPath(new URL("worker.py", import.meta.url))],
          {
            env: {
              HOME: homedir(),
              LANG: "C.UTF-8",
              PATH: process.env.PATH || "/usr/local/bin:/usr/bin:/bin",
            },
            timeout: 70000,
            maxBuffer: 1000000,
          },
          (error, out) => {
            children.delete(proc);
            if (error) return reject(Error("failed"));
            try {
              resolve(JSON.parse(out));
            } catch {
              reject(Error("failed"));
            }
          },
        );
        children.add(proc);
        proc.stdin.on("error", () => {});
        proc.stdin.end(JSON.stringify(data) + "\n");
      });
    },
  };
}
export function apply(ctx) {
  const service = settings();
  let editing = false;
  const stats = new Map();
  const directory=id=>{
    const session=id && ctx.sessions?.get(id);
    return session ? ctx.workingDirectory?.get(session) ?? session.header?.cwd : undefined;
  };
  const activeSteps=new WeakMap();
  ctx.on('session/event',(session,event)=>{
    if(event.type==='step/start')activeSteps.set(session,{turn:event.data.turn,step:event.data.step});
    if(event.type==='step/end'||event.type==='turn/end')activeSteps.delete(session);
  });
  const adapter = new NativeCLI(
    undefined,
    (id, data) => {
      if (data.card) {
        const session = ctx.sessions.get(id);
        if (session) {
          try {
            appendPluginRecord(session, 'plugin:astra-hub/tool', {...activeSteps.get(session),...data.card});
          } catch {
            const current = stats.get(id);
            if (current) current.cardError = true;
          }
        }
        return;
      }
      const old = data.reset ? { events: [] } : stats.get(id) || { events: [] };
      if (data.event) old.events = [...old.events.slice(-79), data.event];
      stats.set(id, { ...old, ...data });
      if (stats.size > 64) {
        const oldest = stats.keys().next().value;
        stats.delete(oldest);
        adapter.rebuild.delete(oldest);
      }
    },
    directory,
  );
  const live = new WeakMap();
  bindPermissions(ctx, adapter, o => isAgentLoopRequest(o) || (!!o.signal && live.get(o.signal) === o.sessionId));
  adapter.attachments=ctx.attachments;
  if (ctx.llm) ctx.llm.registerAdapter(["hub-codex", "hub-claude"], adapter);
  ctx.effect(() => () => adapter.dispose(), "astra native engines");
  // Aggregate in memory only. Never copy raw message content into plugin records.
  const native = new Map();
  ctx.on("llm/stream", (o, next) => {
    try {
      if (o.signal && isAgentLoopRequest(o) && o.sessionId && !o.purpose) live.set(o.signal,o.sessionId);
      if (!o.purpose && o.sessionId && Array.isArray(o.messages)) {
        const groups = {};
        for (const m of o.messages) {
          const role = [
            "system",
            "developer",
            "user",
            "assistant",
            "tool",
            "toolResult",
          ].includes(m.role)
            ? m.role
            : "other";
          const bucket = (groups[role] ??= { count: 0, bytes: 0 });
          bucket.count++;
          bucket.bytes += Buffer.byteLength(JSON.stringify(m));
        }
        const names = (Array.isArray(o.tools) ? o.tools : [])
          .map((t) => t.name)
          .filter(
            (n) => typeof n === "string" && /^[a-z0-9_.-]{1,120}$/i.test(n),
          );
        native.set(o.sessionId, {
          at: new Date().toISOString(),
          provider: o.provider,
          model: typeof o.model === "string" ? o.model : undefined,
          messages: groups,
          toolCount: names.length,
          tools: names,
        });
        if (native.size > 64) native.delete(native.keys().next().value);
      }
    } catch {}
    return next();
  });
  ctx.effect(() => () => service.dispose(), "astra-hub: workers");
  ctx.effect(
    () =>
      ctx.webServer.register({
        kind: "exact",
        path: "/api/astra-hub",
        handler: async (req, res) => {
          res.setHeader("Cache-Control", "no-store");
          res.setHeader("Content-Type", "application/json");
          const reject = ctx.connection.requestRejection(req);
          if (reject !== undefined) {
            res.statusCode = reject;
            return res.end("{}");
          }
          if (
            req.method !== "POST" ||
            req.headers["x-astra-hub"] !== "1" ||
            !["127.0.0.1", "localhost", "[::1]"].includes(
              req.headers.host?.replace(/:\d+$/, ""),
            ) ||
            req.headers.origin !==
              ctx.webServer.protocol + "//" + req.headers.host
          ) {
            res.statusCode = 403;
            return res.end("{}");
          }
          try {
            let raw = "";
            req.setEncoding("utf8");
            for await (const chunk of req) {
              raw += chunk;
              demand(raw.length <= 100000);
            }
            const data = JSON.parse(raw);
            if (data.op === 'rebuild') {
              const id = data.sessionId;
              demand(stats.has(id) && typeof data.on === 'boolean' && !adapter.open.size);
              if (data.on) adapter.rebuild.add(id);
              else adapter.rebuild.delete(id);
              return res.end(JSON.stringify({value:{rebuild:data.on}}));
            }
            if (data.op === "telemetry")
              return res.end(
                JSON.stringify({ value: {activity:stats.get(data.sessionId)||null,native:native.get(data.sessionId)||null,busy:!!adapter.open.size} }),
              );
            if (!["info", "apiSave", "skillSave", "skillToggle", "skillRead", "discover"].includes(data.op))
              throw Error("invalid");
            if (["apiSave", "skillSave", "skillToggle"].includes(data.op) && (adapter.open.size || editing))
              throw Error("busy");
            const write = !['info','context','skillRead','discover'].includes(data.op);
            if(write)editing=true;
            let value;
            try { value = await service.dispatch({...data,cwd:directory(data.sessionId)}); }
            finally {if(write)editing=false;}
            if (data.op === "info") {
              value.busy=!!adapter.open.size;
              value.rebuild = adapter.rebuild.has(data.sessionId);
              value.native = native.get(data.sessionId);
              value.recent = [...native.entries()].sort((a,b) => b[1].at.localeCompare(a[1].at))
                .map(([id, entry]) => ({id, at: entry.at, model: entry.model}));
              value.activity = stats.get(data.sessionId);
            }
            res.end(JSON.stringify({ value }));
          } catch (e) {
            res.statusCode = 400;
            res.end(
              JSON.stringify({
                error: [
                  "source",
                  "sensitive",
                  "path",
                  "busy",
                  "proposal",
                  "stale",
                  "resume",
                  "limit",
                  "unchanged",
                ].includes(e.message)
                  ? e.message
                  : "failed",
              }),
            );
          }
        },
      }),
    "astra-hub: local authenticated route",
  );
}
