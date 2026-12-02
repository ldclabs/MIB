import assert from "node:assert/strict";
import test from "node:test";
import { AgentHost } from "../dist/index.js";

test("retries apply each observation once and close releases the session", async () => {
  let count = 0;
  const host = new AgentHost(() => ({
    reset() { count = 0; return { accepted: true }; },
    async observe() { await Promise.resolve(); return { accepted: true, count: ++count }; },
  }));
  const send = (operation, request_id) => host.dispatch({
    mib: "0.1", protocol: "mib-agent/0.1", run_id: "run", operation, request_id, body: {},
  });
  await send("reset", "start");
  const [first, retry] = await Promise.all([send("observe", "a"), send("observe", "a")]);
  assert.equal(first.body.count, 1);
  assert.deepEqual(retry, first);
  await send("reset", "start");
  assert.equal((await send("observe", "b")).body.count, 2);
  await send("close", "end");
  assert.deepEqual((await send("close", "end")).body, { closed: true });
  await send("reset", "start");
  assert.equal((await send("observe", "a")).body.count, 1);
});
