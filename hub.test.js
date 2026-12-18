import { apply } from "./index.js";
import test from "node:test";
import assert from "node:assert/strict";
test("authentication, origin and metadata boundary", async (t) => {
  let route,
    observer,
    rejection = 401;
  const disposers = [];
  apply({
    on: (k, fn) => (observer = fn),
    effect: (fn) => disposers.push(fn()),
    connection: { requestRejection: () => rejection },
    webServer: {
      protocol: "http:",
      register: (r) => {
        route = r;
        return () => {};
      },
    },
  });
  t.after(() => disposers.forEach((d) => d()));
  const headers = {
    "x-astra-hub": "1",
    host: "127.0.0.1:3080",
    origin: "http://127.0.0.1:3080",
  };
  const req = {
    headers,
    method: "POST",
    setEncoding() {},
    async *[Symbol.asyncIterator]() {
      yield JSON.stringify({ op: "info", sessionId: "demo" });
    },
  };
  const res = {
    setHeader() {},
    end(s) {
      this.out = s;
    },
  };
  await route.handler(req, res);
  assert.equal(res.statusCode, 401);
  rejection = undefined;
  req.headers = { ...headers, origin: "https://example.org" };
  await route.handler(req, res);
  assert.equal(res.statusCode, 403);
  req.headers = headers;
  observer(
    {
      sessionId: "demo",
      messages: [{ role: "user", content: "DONT_INCLUDE_SAMPLE" }],
      tools: [{ name: "a" }],
    },
    () => true,
  );
  await route.handler(req, res);
  assert.equal(JSON.parse(res.out).value.native.messages.user.count, 1);
  assert(!res.out.includes("DONT_INCLUDE_SAMPLE"));
});
