"""Isolated v0.1 static-template compatibility helpers.

Kept separate from v0.2 program-generated execution while preserving public
imports for historical packs and verification tooling.
"""
from .static_v01 import load_templates, materialize_static_templates

__all__ = ["load_templates", "materialize_static_templates"]
