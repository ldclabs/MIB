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

DISCOURSE_MODES = frozenset({"sentence", "coreference", "meeting_notes"})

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

_MEETING_NOTE_LEAD_INS: tuple[str, ...] = (
    "Notes from {actor}'s sync: {text}",
    "Status log ({actor}): {text}",
    "Action-item recap from {actor} — {text}",
)

_MEETING_FOLLOWUP_LEAD_INS: tuple[str, ...] = (
    "Follow-up note ({actor}, continuing the earlier thread): {text}",
    "Minutes addendum from {actor}: {text}",
)


def _format_coref(kind: str, template_idx: int, value: str | None) -> str:
    pool = _COREF_TEMPLATES[kind]
    tpl = pool[template_idx % len(pool)]
    return tpl.format(value=value or "")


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

    # Track recent salient (subject, attribute) anchor per actor within past events.
    last_anchor_by_actor: dict[str, tuple[str, str, int]] = {}
    past_turn = 0

    for event in events:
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
        kind = str(meta["kind"])
        past_turn += 1

        anchor = last_anchor_by_actor.get(actor_id)
        same_thread = (
            anchor is not None
            and anchor[0] == subject
            and anchor[1] == attr
            and (past_turn - anchor[2]) <= 3
        )

        if discourse_mode == "coreference":
            if same_thread and kind in _COREF_TEMPLATES:
                tpl_idx = rng.randrange(len(_COREF_TEMPLATES[kind]))
                event["content"] = _format_coref(kind, tpl_idx, meta.get("value"))
                # Mirror the exact same coreference template onto paired counterfactual swaps.
                for patch in cf_targets.get(eid, []):
                    cf_val = patch.get("_mib_cf_value")
                    if cf_val is not None:
                        patch["content"] = _format_coref(kind, tpl_idx, str(cf_val))
        elif discourse_mode == "meeting_notes":
            if same_thread:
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

        last_anchor_by_actor[actor_id] = (subject, attr, past_turn)

    # Strip any internal helper marker from counterfactual patches before serialization.
    for patches in cf_targets.values():
        for patch in patches:
            patch.pop("_mib_cf_value", None)
