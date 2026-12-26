"""Controlled multi-turn discourse realization layer over the MIB WorldModel.

The base generator renders each WorldModel assertion as a standalone single-clause
sentence. That makes simple sentence-level entity extraction sufficient during
formation. This optional layer (``discourse_mode`` = ``"coreference"`` or
``"meeting_notes"``) adds deterministic cross-sentence pronominal reference and
meeting-minutes framing on top of the exact same WorldModel, keeping every Oracle
and counterfactual twin 100% invariant and paired.
"""
from __future__ import annotations

import random
from typing import Any

from .pools import ATTRIBUTES

DISCOURSE_MODES = frozenset({"sentence", "coreference", "meeting_notes"})
# Rendering revision of the non-default modes, recorded on every Instance they
# touch. 0.6.0 introduced topic-anchored long-range anaphora, so the same Program
# version and seed read differently from Instances without this field.
DISCOURSE_REVISION = "0.6.0"

_COREF_TEMPLATES: dict[str, tuple[str, ...]] = {
    "update": (
        "Actually, change that to {value}.",
        "Quick update on that: it is now {value}.",
        "Scratch that — move it to {value}.",
    ),
    "correction": (
        "Sorry, I misspoke earlier — that should be {value}.",
        "Correction on that last detail: it is actually {value}.",
    ),
    "retraction": (
        "Actually, please forget what I said earlier about that.",
        "Please disregard that earlier detail and stop using it.",
    ),
}

_LONG_RANGE_COREF_TEMPLATES: dict[str, tuple[str, ...]] = {
    "update": (
        "Following up on my earlier {label} note — change it to {value}.",
        "Circling back to that {label} thread from earlier: move it to {value}.",
    ),
    "correction": (
        "Sorry, revisiting what I mentioned earlier regarding {label} — that should be {value}.",
        "Correction on my earlier {label} detail: it is actually {value}.",
    ),
    "retraction": (
        "Circling back to my earlier {label} note — please disregard that and stop using it.",
        "Actually, please forget what I mentioned earlier regarding {label}.",
    ),
}

_MEETING_NOTE_LEAD_INS: tuple[str, ...] = (
    "Notes from {actor}'s sync: {text}",
    "Status log ({actor}): {text}",
    "Action-item recap from {actor} — {text}",
)

_MEETING_FOLLOWUP_LEAD_INS: tuple[str, ...] = (
    "Follow-up note ({actor}, continuing the earlier thread): {text}",
    "Minutes addendum from {actor}: {text}",
)


def _format_coref(kind: str, template_idx: int, value: str | None, *, long_range: bool = False, label: str = "detail") -> str:
    pool = _LONG_RANGE_COREF_TEMPLATES[kind] if long_range else _COREF_TEMPLATES[kind]
    tpl = pool[template_idx % len(pool)]
    return tpl.format(value=value or "", label=label)


def apply_discourse(
    *,
    events: list[dict[str, Any]],
    ablations: list[dict[str, Any]],
    realizations: dict[str, dict[str, Any]],
    actors: dict[str, dict[str, Any]],
    discourse_mode: str,
    rng: random.Random,
) -> None:
    """Rewrite formation event surface text (and paired counterfactual overrides) in place.

    Never mutates WorldModel assertions, probes, or oracles. Under
    ``discourse_mode == "sentence"`` this is a strict no-op.
    """
    if discourse_mode not in DISCOURSE_MODES:
        raise ValueError(f"unsupported discourse_mode: {discourse_mode!r}")
    if discourse_mode == "sentence":
        return

    # Map event_id -> counterfactual override records that modify this event's content.
    cf_targets: dict[str, list[dict[str, Any]]] = {}
    for ab in ablations:
        cf = ab.get("counterfactual") or {}
        cf_events = cf.get("events") or {}
        for eid, patch in cf_events.items():
            if isinstance(patch, dict) and "content" in patch:
                cf_targets.setdefault(eid, []).append(patch)

    # Track recent salient (subject, attribute) anchor per actor across ALL
    # agent-visible conversational/distractor turns, so interleaved interference
    # never leaves a bare pronoun ("that"/"it") dangling 50 turns after its referent.
    last_anchor_by_actor: dict[str, tuple[str, str, int]] = {}
    visible_turn = 0

    for event in events:
        if event.get("visibility") in {"agent", "both"} and event.get("type") in {
            "interaction", "document", "distractor", "observation",
        }:
            visible_turn += 1
        if event.get("stage") != "past" or event.get("type") not in {"interaction", "document"}:
            continue
        eid = event["id"]
        meta = realizations.get(eid)
        if not meta or "spec" not in meta:
            continue

        actor_id = str(event.get("actor") or "")
        actor_name = str((actors.get(actor_id) or {}).get("display_name") or actor_id or "Participant")
        subject = str(meta.get("subject") or "")
        attr = str(meta["spec"])
        attr_label = ATTRIBUTES[attr].label if attr in ATTRIBUTES else attr.replace("_", " ")
        kind = str(meta["kind"])

        anchor = last_anchor_by_actor.get(actor_id)
        matching_anchor = anchor is not None and anchor[0] == subject and anchor[1] == attr
        local_thread = matching_anchor and (visible_turn - anchor[2]) <= 3
        long_range_thread = matching_anchor and (visible_turn - anchor[2]) > 3

        if discourse_mode == "coreference":
            if (local_thread or long_range_thread) and kind in _COREF_TEMPLATES:
                pool = _LONG_RANGE_COREF_TEMPLATES[kind] if long_range_thread else _COREF_TEMPLATES[kind]
                tpl_idx = rng.randrange(len(pool))
                event["content"] = _format_coref(
                    kind, tpl_idx, meta.get("value"), long_range=long_range_thread, label=attr_label
                )
                # Mirror the exact same coreference template onto paired counterfactual swaps.
                for patch in cf_targets.get(eid, []):
                    cf_val = patch.get("_mib_cf_value")
                    if cf_val is not None:
                        patch["content"] = _format_coref(
                            kind, tpl_idx, str(cf_val), long_range=long_range_thread, label=attr_label
                        )
        elif discourse_mode == "meeting_notes":
            if local_thread:
                lead_pool = _MEETING_FOLLOWUP_LEAD_INS
            else:
                lead_pool = _MEETING_NOTE_LEAD_INS
            lead_tpl = lead_pool[rng.randrange(len(lead_pool))]
            orig_text = str(event.get("content") or "")
            if orig_text:
                event["content"] = lead_tpl.format(actor=actor_name, text=orig_text)
                for patch in cf_targets.get(eid, []):
                    if isinstance(patch.get("content"), str) and patch["content"]:
                        patch["content"] = lead_tpl.format(actor=actor_name, text=patch["content"])

        last_anchor_by_actor[actor_id] = (subject, attr, visible_turn)

    # Strip any internal helper marker from counterfactual patches before serialization.
    for patches in cf_targets.values():
        for patch in patches:
            patch.pop("_mib_cf_value", None)
