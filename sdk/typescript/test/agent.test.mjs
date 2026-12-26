import assert from "node:assert/strict";
import test from "node:test";
import { AgentHost, MemoryBackendHost, clipItemsToBudget, countTokens } from "../dist/index.js";

test("retries apply each observation once and close releases the session", async () => {
  let count = 0;
  const host = new AgentHost(() => ({
    reset() { count = 0; return { accepted: true }; },
    async observe() { await Promise.resolve(); return { accepted: true, count: ++count }; },
  }));
  const send = (operation, request_id) => host.dispatch({
    mib: "0.2", protocol: "mib-agent/0.2", run_id: "run", operation, request_id, body: {},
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

test("MemoryBackendHost enforces idempotency, token budget clipping, and artifact introspection", async () => {
  let obsCount = 0;
  const host = new MemoryBackendHost(() => ({
    describe: () => ({
      protocol: "mib-memory-backend/0.2",
      implementation: { name: "ts-test-backend", version: "0.2.0" },
      capabilities: {
        observe: true,
        retrieve: true,
        maintenance: true,
        session_boundary: true,
        virtual_time: true,
        run_isolation: true,
        token_budget: true,
        artifact_introspection: true,
      },
      identity: { engine: "ts-test" },
    }),
    costSummary: () => ({ receipts: [], unreported_stages: [], accounting_complete: false }),
    onReset() { obsCount = 0; },
    async onObserve() {
      await Promise.resolve();
      obsCount += 1;
    },
    onRetrieve() {
      return {
        items: [
          { id: "n1", content: "Short memory fact: UTC+1." },
          { id: "n2", content: "Oversize memory fact ".repeat(30) },
        ],
        truncated: false,
      };
    },
    onExportArtifacts() {
      return [{ artifact_id: "a1", artifact_type: "skill", content: "Activate matching context before commit." }];
    },
  }));

  const call = (operation, request_id, body = {}) => host.dispatch({
    mib: "0.2",
    protocol: "mib-memory-backend/0.2",
    run_id: "mem-1",
    request_id,
    operation,
    body,
  });

  await call("reset", "r0");
  const [o1, o2] = await Promise.all([call("observe", "obs-a"), call("observe", "obs-a")]);
  assert.equal(o1.status, 200);
  assert.deepEqual(o1, o2);
  assert.equal(obsCount, 1);

  const ret = await call("retrieve", "ret-1", { query: "timezone", limit_chars: 2000, limit_tokens: 15, tokenizer: "o200k_base" });
  assert.equal(ret.status, 200);
  assert.equal(ret.envelope.body.items.length, 1);
  assert.equal(ret.envelope.body.truncated, true);
  assert.ok(countTokens(ret.envelope.body.items[0].content) <= 15);

  const arts = await call("export_artifacts", "art-1");
  assert.equal(arts.status, 200);
  assert.equal(arts.envelope.body.artifacts.length, 1);
  const scoped = await call("export_artifacts", "art-2", { scope: "session" });
  assert.notEqual(scoped.status, 200);
  assert.match(JSON.stringify(scoped.envelope), /unsupported export_artifacts scope/);

  const clipped = clipItemsToBudget(
    [{ id: "1", content: " 项目极光部署时区东一区 " }, { id: "2", content: "Extra ".repeat(20) }],
    { limitChars: 500, limitTokens: 14 }
  );
  assert.equal(clipped.items.length, 1);
  assert.equal(clipped.truncated, true);
});

test("token counts match the Python reference estimator on whitespace the two regex dialects disagree about", () => {
  // Expected values: mib_runner.tokenizer._reference_o200k_count
  for (const [text, expected] of [["\x1f\u3000", 1], ["\ufeff\u3000", 2], ["\x1f'", 2], ["\ufeffé", 3], ["a\x85\x1cb", 4]]) {
    assert.equal(countTokens(text), expected, JSON.stringify(text));
  }
});

test("an unsupported protocol is refused instead of being served under the default one", async () => {
  const host = new AgentHost(() => ({ reset: () => ({ accepted: true }), observe: () => ({ accepted: true }) }));
  const reply = await host.dispatch({ mib: "0.2", protocol: "mib-agent/9.9", run_id: "r", request_id: "q", operation: "reset", body: {} });
  assert.equal(reply.error.code, "unsupported_protocol");
});
