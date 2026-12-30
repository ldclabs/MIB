"""Optional Anda Brain P5/P6 runtime binding helpers.

Kept strictly inside ``mib_runner.learning.bindings.brain`` so core MIB
measurement modules never depend on Brain's internal KIP concept/proposition
record model. Host audit snapshots validate structural consistency only;
they never substitute for observable behavioral memory gains.
"""
from __future__ import annotations

import re
from typing import Any

from ...adapter_contract import AdapterLifecycleError
from ...memory_backend import PROTOCOL_V2

BRAIN_PINNED_TOKENIZER = "o200k_base@tiktoken-rs-0.12"
BRAIN_LEGACY_PINNED_TOKENIZER = "o200k_base@tiktoken-rs-0.12.0"
BRAIN_PINNED_TOKENIZERS = frozenset({
    BRAIN_PINNED_TOKENIZER,
    BRAIN_LEGACY_PINNED_TOKENIZER,
})


def validate_budget(recall: dict[str, Any]) -> None:
    if recall.get("tokenizer") not in BRAIN_PINNED_TOKENIZERS:
        raise AdapterLifecycleError("missing pinned P5 Recall tokenizer")


def valid_reference(kind: str, value: Any) -> bool:
    prefix = "C" if kind in {"skill", "revision"} else "X"
    return re.fullmatch(prefix + r"-[1-9][0-9]*", str(value)) is not None


def validate_brain_audit_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Validate an optional Anda Brain P5/P6 learning_audit payload.

    Returns a normalized summary without making native-learning claims from
    host-reported counters alone.
    """
    if not isinstance(snapshot, dict):
        raise AdapterLifecycleError("Brain audit snapshot must be a JSON object")
    recall = snapshot.get("recall_budget")
    if isinstance(recall, dict):
        validate_budget(recall)
    refs = snapshot.get("native_references") or []
    if not isinstance(refs, list):
        raise AdapterLifecycleError("Brain native_references must be a list")
    valid_refs = 0
    for row in refs:
        if not isinstance(row, dict) or not valid_reference(str(row.get("kind", "")), row.get("id")):
            raise AdapterLifecycleError(f"invalid Brain native reference: {row!r}")
        valid_refs += 1
    return {
        "tokenizer": (recall or {}).get("tokenizer"),
        "native_reference_count": valid_refs,
        "maintenance_cycles": int(snapshot.get("maintenance_cycles", 0)),
        "host_audit_only": True,
    }


def build_brain_backend_spec(
    base_url: str,
    *,
    api_key_env: str | None = None,
    timeout_seconds: float = 120.0,
    allow_remote_http: bool = False,
) -> dict[str, Any]:
    """Construct a paired Track A ``mib-memory-backend/0.2`` transport config for Anda Brain."""
    spec: dict[str, Any] = {
        "base_url": str(base_url).rstrip("/"),
        "protocol_version": PROTOCOL_V2,
        "timeout_seconds": float(timeout_seconds),
        "allow_remote_http": bool(allow_remote_http),
    }
    if api_key_env:
        spec["api_key_env"] = str(api_key_env)
    return spec
