"""Deterministic o200k_base token accounting for MIB memory budgets.

Uses ``tiktoken``'s ``o200k_base`` encoding when available in the environment
and cached locally; otherwise falls back to a deterministic, zero-dependency
reference estimator aligned with ``o200k_base`` pre-tokenization boundaries so
JSON graphs, CJK text, and English prose are budgeted on a shared token scale
rather than raw Unicode character counts.

The exact tokenizer implementation is always reported via
``tokenizer_identity()`` so paired runs never mix different token counters.
"""
from __future__ import annotations

import math
import re
from functools import lru_cache
from typing import Any

DEFAULT_TOKENIZER = "o200k_base"
REFERENCE_IMPLEMENTATION = "o200k_base@mib-ref-v1"

# Pre-tokenization pattern aligned with o200k_base structural classes:
# contractions, optional-space ASCII words, 1-3 digit numbers, CJK ideographs,
# non-ASCII letter/symbol runs, punctuation, and whitespace runs.
_O200K_REF_PATTERN = re.compile(
    r"""(?:'(?:[sSdDmMtT]|ll|ve|re))"""
    r"""| ?[A-Za-z]+"""
    r"""|[0-9]{1,3}"""
    r"""|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]"""
    r"""| ?[^\sA-Za-z0-9\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]+"""
    r"""|\s+(?!\S)|\s+"""
)


@lru_cache(maxsize=4)
def _load_tiktoken_encoding(name: str):
    """Attempt to load a locally available tiktoken encoding without crashing offline."""
    try:
        import tiktoken  # type: ignore[import-not-found]

        enc = tiktoken.get_encoding(name)
        ver = getattr(tiktoken, "__version__", "unknown")
        return enc, f"{name}@tiktoken-{ver}"
    except Exception:
        return None, None


def tokenizer_identity(tokenizer: str = DEFAULT_TOKENIZER, *, force_reference: bool = False) -> dict[str, Any]:
    """Return an honest, reproducible identifier for the active token counter."""
    name = str(tokenizer or DEFAULT_TOKENIZER)
    if name != DEFAULT_TOKENIZER:
        raise ValueError(f"unsupported budget tokenizer: {name}")
    if not force_reference:
        enc, impl = _load_tiktoken_encoding(name)
        if enc is not None and impl is not None:
            return {
                "encoding": name,
                "implementation": impl,
                "exact_o200k_base": True,
            }
    return {
        "encoding": name,
        "implementation": REFERENCE_IMPLEMENTATION,
        "exact_o200k_base": False,
    }


def _reference_o200k_count(text: str) -> int:
    if not text:
        return 0
    total = 0
    for match in _O200K_REF_PATTERN.finditer(text):
        piece = match.group(0)
        if not piece:
            continue
        first = piece[0]
        # Single CJK / Hangul / Kana character: ~1 token in o200k_base (rare extended ~2).
        if len(piece) == 1 and ord(piece) >= 0x3000:
            total += 1
            continue
        # Pure ASCII word (with optional leading space).
        stripped = piece.lstrip(" ")
        if stripped.isascii() and stripped.isalpha():
            n = len(stripped)
            total += 1 if n <= 6 else 1 + math.ceil((n - 6) / 4)
            continue
        # 1-3 ASCII digits.
        if piece.isascii() and piece.isdigit():
            total += 1
            continue
        # Whitespace runs.
        if piece.isspace():
            total += max(1, math.ceil(len(piece) / 4))
            continue
        # Punctuation / symbols / other UTF-8 runs.
        if piece.isascii():
            total += max(1, math.ceil(len(piece) / 2))
        else:
            byte_len = len(piece.encode("utf-8"))
            total += max(1, math.ceil(byte_len / 2))
    return total


def count_tokens(
    text: str,
    tokenizer: str = DEFAULT_TOKENIZER,
    *,
    force_reference: bool = False,
) -> int:
    """Count tokens using ``o200k_base`` (tiktoken when available, else deterministic reference)."""
    if not text:
        return 0
    name = str(tokenizer or DEFAULT_TOKENIZER)
    if name != DEFAULT_TOKENIZER:
        raise ValueError(f"unsupported budget tokenizer: {name}")
    if not force_reference:
        enc, _ = _load_tiktoken_encoding(name)
        if enc is not None:
            return len(enc.encode(text, disallowed_special=()))
    return _reference_o200k_count(text)


def truncate_to_tokens(
    text: str,
    max_tokens: int,
    tokenizer: str = DEFAULT_TOKENIZER,
    *,
    force_reference: bool = False,
) -> tuple[str, bool]:
    """Truncate ``text`` so ``count_tokens(out) <= max_tokens``.

    Returns ``(truncated_text, was_truncated)``.
    """
    budget = max(0, int(max_tokens))
    if not text:
        return "", False
    if budget == 0:
        return "", True
    if count_tokens(text, tokenizer, force_reference=force_reference) <= budget:
        return text, False
    name = str(tokenizer or DEFAULT_TOKENIZER)
    if not force_reference and name == "o200k_base":
        enc, _ = _load_tiktoken_encoding(name)
        if enc is not None:
            toks = enc.encode(text, disallowed_special=())
            return enc.decode(toks[:budget]), True
    # Binary search on character prefix length for the deterministic reference estimator.
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _reference_o200k_count(text[:mid]) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo], True


def bounded_memory_lines(
    contents: list[str],
    *,
    limit_tokens: int | None = None,
    limit_chars: int | None = None,
    tokenizer: str = DEFAULT_TOKENIZER,
    separator: str = "\n",
    order: str = "newest",
    force_reference: bool = False,
) -> tuple[str, bool, list[int]]:
    """Render memory items under exact token and/or char budgets (including separators).

    Preserves the same ``(rendered_text, truncated, selected_indices)`` return
    contract as ``bounded_memory_lines`` in ``same_model_agent.py``.
    """
    if not contents:
        empty = "<empty>"
        if limit_chars is not None and limit_chars < len(empty):
            empty = ""
        elif limit_tokens is not None and count_tokens(empty, tokenizer, force_reference=force_reference) > limit_tokens:
            empty = ""
        return empty, False, []

    if order == "newest":
        seq = list(reversed(list(enumerate(contents))))
    else:
        seq = list(enumerate(contents))

    chosen_pairs: list[tuple[int, str]] = []
    truncated = False

    def _fits(candidate_text: str) -> bool:
        if limit_chars is not None and len(candidate_text) > limit_chars:
            return False
        if limit_tokens is not None and count_tokens(candidate_text, tokenizer, force_reference=force_reference) > limit_tokens:
            return False
        return True

    for idx, raw in seq:
        line = f"- {raw}"
        trial_pairs = [(idx, line), *chosen_pairs] if order == "newest" else [*chosen_pairs, (idx, line)]
        trial_text = separator.join(text for _, text in trial_pairs)
        if _fits(trial_text):
            chosen_pairs = trial_pairs
            continue
        truncated = True
        if not chosen_pairs:
            # First item alone exceeds the budget; clip it to fit cleanly.
            clipped = line
            if limit_chars is not None and len(clipped) > limit_chars:
                clipped = clipped[: max(0, limit_chars)]
            if limit_tokens is not None:
                clipped, _ = truncate_to_tokens(clipped, limit_tokens, tokenizer, force_reference=force_reference)
            if clipped:
                chosen_pairs = [(idx, clipped)]
            break

    rendered = separator.join(text for _, text in chosen_pairs)
    if not rendered:
        empty = "<empty>"
        rendered = empty if _fits(empty) else ""
    return rendered, truncated or (len(chosen_pairs) != len(contents)), [idx for idx, _ in chosen_pairs]
