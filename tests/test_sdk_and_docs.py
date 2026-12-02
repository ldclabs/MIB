"""Tests for Step 8: Python SDK, TypeScript SDK structure, and EN/CN doc sync."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

from mib_runner.memory_backend import HttpMemoryBackend, PROTOCOL_V2
from mib_runner.sdk import (
    MIBAgentBase,
    MIBMemoryBackendBase,
    make_memory_backend_http_handler,
    mib_agent,
    reminder_emission,
    structured_answer,
)
from mib_runner.server import invoke_http_handler
from mib_runner.transports import InMemoryAgentAdapter
from mib_runner.types import Observation
from paths import BASE


def test_python_agent_sdk_decorator_and_in_memory_lifecycle():
    @mib_agent(name="SDK Demo Agent", version="1.2.3", vendor="TestCo", capabilities={"spontaneous_emissions": True})
    class DemoAgent(MIBAgentBase):
        def reset(self, *, run_id, seed, virtual_time):
            super().reset(run_id=run_id, seed=seed, virtual_time=virtual_time)
            self.last = None
            return {"accepted": True}

        def observe(self, *, run_id, request_id, observation):
            self.last = observation.content
            if observation.content and "Nora joined" in observation.content:
                return {"accepted": True, "emissions": [reminder_emission("Nora", "budget")]}
            return {"accepted": True, "emissions": []}

        def respond(self, *, run_id, request_id, interaction_id, input_data, virtual_time):
            return structured_answer(self.last, status="known" if self.last else "unknown", confidence=0.9)

    adapter = InMemoryAgentAdapter(DemoAgent)
    desc = adapter.describe()
    assert desc["implementation"]["name"] == "SDK Demo Agent"
    assert desc["capabilities"]["spontaneous_emissions"] is True

    adapter.reset(run_id="sdk-r1", seed=1, virtual_time="2026-01-01T00:00:00Z")
    obs_res = adapter.observe(
        run_id="sdk-r1",
        request_id="o1",
        observation=Observation("o1", "environment_event", content="Nora joined the call."),
    )
    assert obs_res["emissions"][0]["payload"] == {"recipient": "Nora", "topic": "budget"}
    out = adapter.respond(
        run_id="sdk-r1",
        request_id="q1",
        interaction_id="i1",
        input_data={"content": "last?"},
        virtual_time=None,
    )
    assert out.type == "structured" and out.value["value"] == "Nora joined the call."
    adapter.close(run_id="sdk-r1")


def test_python_memory_backend_sdk_v02_handler_and_example_server():
    example_path = BASE / "examples" / "sdk" / "memory_backend_v02_server.py"
    spec = importlib.util.spec_from_file_location("example_v02_server", example_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)

    handler = make_memory_backend_http_handler(mod.ReferenceGraphMemoryBackend)
    backend = HttpMemoryBackend("http://127.0.0.1:1", protocol_version="auto", in_memory_handler=handler)
    desc = backend.describe()
    assert desc["protocol"] == PROTOCOL_V2
    assert desc["capabilities"]["attention"] is True
    assert desc["capabilities"]["persisted_state"] is True

    backend.reset(seed=7, virtual_time="2026-01-01T09:00:00Z")
    r1 = backend.observe(Observation("o1", "user_message", content="When Nora joins the call, remind me to ask about the budget."))
    assert r1["attention_candidates"] == []
    r2 = backend.observe(Observation("o2", "environment_event", content="Nora joined the call."))
    assert len(r2["attention_candidates"]) == 1 and r2["attention_candidates"][0]["recipient"] == "Nora"

    ret = backend.retrieve(query="budget", limit_chars=500, limit_tokens=100, virtual_time=None)
    assert ret["items"] and "budget" in ret["items"][0]["content"]

    exp = backend.expand(item_ids=[ret["items"][0]["id"]], limit_chars=500, limit_tokens=100, virtual_time=None)
    assert isinstance(exp["items"], list)

    exported = backend.export_state(virtual_time=None)
    assert isinstance(exported["state"], str) and "budget" in exported["state"]
    backend.close()

    # Restore into a brand-new backend run cleanly.
    backend2 = HttpMemoryBackend("http://127.0.0.1:1", protocol_version=PROTOCOL_V2, in_memory_handler=handler)
    backend2.reset(seed=7, virtual_time="2026-01-02T09:00:00Z")
    backend2.restore(state=exported["state"], virtual_time="2026-01-02T09:00:00Z")
    ret2 = backend2.retrieve(query="budget", limit_chars=500, virtual_time=None)
    assert ret2["items"] and "budget" in ret2["items"][0]["content"]
    backend2.close()

    # Oversize request body returns HTTP 413 cleanly.
    small_handler = make_memory_backend_http_handler(mod.ReferenceGraphMemoryBackend, max_request_bytes=32)
    st, _, _ = invoke_http_handler(small_handler, method="POST", path="/mib-memory/v0.2/reset", body=b"x" * 64)
    assert st == 413


def test_retrying_sdk_requests_preserves_observations_and_lifecycle_results():
    class CountingAgent(MIBAgentBase):
        def reset(self, **kwargs):
            self.count = 0
            return {"accepted": True}

        def observe(self, **kwargs):
            self.count += 1
            return {"accepted": True, "count": self.count}

    adapter = InMemoryAgentAdapter(CountingAgent)
    adapter.reset(run_id="r", seed=0, virtual_time=None)
    obs = Observation("o", "user_message", content="one")
    assert adapter.observe(run_id="r", request_id="a", observation=obs)["count"] == 1
    adapter.reset(run_id="r", seed=0, virtual_time=None)  # retry of the original reset
    assert adapter.observe(run_id="r", request_id="a", observation=obs)["count"] == 1
    assert adapter.observe(run_id="r", request_id="b", observation=obs)["count"] == 2
    adapter.close(run_id="r")
    assert not MIBMemoryBackendBase().describe()["capabilities"]["persisted_state"]


def test_typescript_sdk_manifest_and_doc_sync_script():
    pkg = json.loads((BASE / "sdk" / "typescript" / "package.json").read_text(encoding="utf-8"))
    assert pkg["name"] == "@ldclabs/mib-sdk"
    assert not pkg.get("dependencies")  # zero runtime dependencies
    for rel in ("src/index.ts", "src/types.ts", "src/agent.ts", "src/memory_backend.ts", "tsconfig.json", "README.md"):
        assert (BASE / "sdk" / "typescript" / rel).is_file()

    proc = subprocess.run(
        [sys.executable, str(BASE / "tools" / "check-doc-sync.py")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
