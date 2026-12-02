"""v0.1 static Scenario Template loader and materialization helper."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..materialize import materialize
from ..validation import validate_scenario


def load_templates(root: str | Path) -> list[dict[str, Any]]:
    """Load legacy v0.1 static Scenario Templates (``MIB-*.json``) from disk."""
    root_path = Path(root)
    files = [root_path] if root_path.is_file() else sorted(root_path.rglob("MIB-*.json"))
    out = []
    for p in files:
        if ".example-" in p.name:
            continue
        out.append(json.loads(p.read_text(encoding="utf-8")))
    return out


def materialize_static_templates(
    *,
    templates: list[dict[str, Any]],
    schema: dict[str, Any],
    instance_seeds: list[int | str],
    unsupported: set[str],
) -> list[dict[str, Any]]:
    """Validate and materialize v0.1 static Templates across declared seeds."""
    instances: list[dict[str, Any]] = []
    for template in templates:
        if "template" not in template and len(instance_seeds) > 1:
            raise ValueError("duplicate static Instance; use repetitions for an already materialized scenario")
        vr = validate_scenario(template, schema)
        if not vr.valid:
            raise ValueError(f"Template {template['id']} invalid: {vr.errors}")
        if template["id"] in unsupported:
            continue
        for seed in instance_seeds:
            instance = materialize(template, seed)
            vr2 = validate_scenario(instance, schema)
            if not vr2.valid:
                raise ValueError(f"Instance {template['id']} seed={seed} invalid: {vr2.errors}")
            instances.append(instance)
    return instances
