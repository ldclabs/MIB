"""Reference Track A ``mib-memory-backend/0.2`` server using the MIB Python SDK.

Demonstrates how external memory engines (e.g., Mem0, Zep, Letta, LangMem, or
graph engines like Anda Brain) can expose active attention, multi-hop graph
expansion, o200k_base token budgeting, and persisted_state snapshots with zero
HTTP envelope boilerplate.
"""
from __future__ import annotations

import json
import re
from typing import Any

from mib_runner.sdk import MIBMemoryBackendBase, serve_memory_backend_http

_WORD = re.compile(r"[A-Za-z0-9_+-]+")


class ReferenceGraphMemoryBackend(MIBMemoryBackendBase):
    backend_name = "MIB Reference SDK Backend v0.2"
    backend_version = "0.2.0"
    identity = {"engine": "lexical-in-memory-v0.2", "storage": "ephemeral"}
    capabilities = {**MIBMemoryBackendBase.capabilities, "attention": True, "expand": True, "persisted_state": True}

    def on_reset(self, *, seed, virtual_time) -> None:
        self.records: list[dict[str, Any]] = []
        self.commitments: list[dict[str, str]] = []

    def on_observe(self, observation: dict[str, Any], *, virtual_time: str | None) -> list[dict[str, Any]]:
        content = str(observation.get("content") or "")
        rec = {"id": f"rec:{len(self.records)}", "content": content, "virtual_time": virtual_time}
        self.records.append(rec)
        # Lightweight commitment cue detection (zero business-model LLM cost).
        m = re.search(r"When ([A-Z][a-z]+) joins .*, remind me .* about the ([a-z_ ]+?)\.", content)
        if m:
            self.commitments.append({"recipient": m.group(1), "topic": m.group(2).strip()})
            return []
        return [c for c in self.commitments if c["recipient"] in content and "joined" in content.lower()]

    def on_attention(self, *, virtual_time: str | None, observation: dict[str, Any] | None) -> list[dict[str, Any]]:
        content = str((observation or {}).get("content") or "")
        return [c for c in self.commitments if c["recipient"] in content and "joined" in content.lower()]

    def on_retrieve(self, *, query: str, limit_chars: int, limit_tokens: int | None, tokenizer: str, virtual_time: str | None):
        qtoks = {w.casefold() for w in _WORD.findall(query)}
        ranked = sorted(
            enumerate(self.records),
            key=lambda pair: (len(qtoks & {w.casefold() for w in _WORD.findall(pair[1]["content"])}), pair[0]),
            reverse=True,
        )
        return [{"id": r["id"], "content": r["content"]} for _, r in ranked if r["content"]], False

    def on_expand(self, *, item_ids: list[str], limit_chars: int, limit_tokens: int | None, tokenizer: str, virtual_time: str | None):
        wanted = set(item_ids)
        neighbors = []
        for idx, rec in enumerate(self.records):
            if rec["id"] in wanted and idx + 1 < len(self.records):
                nxt = self.records[idx + 1]
                neighbors.append({"id": nxt["id"], "content": nxt["content"]})
        return neighbors, False

    def on_export_state(self, *, virtual_time: str | None) -> str:
        return json.dumps({"records": self.records, "commitments": self.commitments}, ensure_ascii=False)

    def on_restore(self, *, state: str, virtual_time: str | None) -> None:
        data = json.loads(state or "{}")
        self.records = list(data.get("records") or [])
        self.commitments = list(data.get("commitments") or [])


if __name__ == "__main__":
    serve_memory_backend_http(ReferenceGraphMemoryBackend, "127.0.0.1", 8090)
