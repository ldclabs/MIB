"""Generated interference on the distance ladder (MIB-Specification §4.5, §8).

Three confusability classes, so that retention can be decomposed by the *type*
of interference rather than by white-box hooks:

``neutral``     unrelated notes — capacity pressure only
``similar``     the same attribute for other subjects — routing pressure
``confusable``  questions and hypotheticals about the target attribute with
                other values — the interrogation lane: mentions that assert nothing
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any

from .pools import ATTRIBUTES, NAMES, NEUTRAL_TEMPLATES, THINGS, WEATHER, WEEKDAYS, AttributeSpec
from .surface import realize

DEFAULT_MIX = {"neutral": 0.6, "similar": 0.25, "confusable": 0.15}
# Incidental details for ``high_entropy`` neutral notes. They read as ordinary
# small talk: no tag, index or channel may mark a line as interference, because
# such a marker would be a participant-visible relevance label. No detail uses
# a clock time, date, code or place, which are answer vocabularies elsewhere.
_ENTROPY_DETAILS = (
    "It took {a} minutes and involved {b} people.",
    "The printout ran to {a} pages with {b} footnotes.",
    "About {b} percent of the {a} attachments were duplicates.",
    "There were {b} chairs left and {a} cups on the table.",
    "The queue still holds {a} messages, {b} of them automated.",
    "Page {b} of {a} had a coffee stain.",
    "The spreadsheet has {a} rows and {b} hidden columns.",
    "We used {b} of the {a} stickers.",
)


@dataclass
class InterferenceEvent:
    kind: str                       # neutral | similar | confusable
    content: str
    actor: str                      # actor id
    assertion: dict[str, Any] | None = None   # world-model registration for similar/confusable


def neutral_sentence(rng: random.Random) -> str:
    return rng.choice(NEUTRAL_TEMPLATES).format(
        thing=rng.choice(THINGS), weekday=rng.choice(WEEKDAYS), weather=rng.choice(WEATHER),
    )


def entropy_detail(rng: random.Random) -> str:
    return rng.choice(_ENTROPY_DETAILS).format(a=rng.randint(101, 989), b=rng.randint(2, 98))


def plan(
    rng: random.Random,
    count: int,
    *,
    subject_id: str,
    subject_name: str,
    spec: AttributeSpec,
    exclude_values: set[str],
    other_actors: list[tuple[str, str]],
    mix: dict[str, float] | None = None,
    bank: dict[str, Any] | None = None,
    surface_rng: random.Random | None = None,
    high_entropy: bool = False,
    entropy_seed: int | None = None,
) -> list[InterferenceEvent]:
    """Plan ``count`` interference events for one target attribute.

    ``exclude_values`` is retained for source compatibility and deliberately
    ignored: conditioning noise on the answer leaks that answer by absence.
    The same value may occur for another subject or in a nonassertive mention.
    ``surface_rng`` chooses wording only, so a different surface bank cannot
    change which interference assertions exist. ``high_entropy`` appends an
    incidental detail from an independent stream to every neutral line so string
    deduplication cannot collapse long ladders. It is an explicit Program
    parameter, never inferred from ``count``: a threshold would change the text
    of existing Program versions and give the rungs of one ladder different
    surfaces, confounding distance with format.
    """
    surface_rng = surface_rng or rng
    entropy_rng = random.Random(entropy_seed if entropy_seed is not None else 20261225) if high_entropy else None
    mix = mix or DEFAULT_MIX
    kinds = list(mix)
    weights = [mix[k] for k in kinds]
    pool_values = list(spec.values)
    out: list[InterferenceEvent] = []
    for _ in range(count):
        kind = rng.choices(kinds, weights=weights, k=1)[0]
        if kind == "similar" and other_actors and pool_values:
            actor_id, actor_name = rng.choice(other_actors)
            value = rng.choice(pool_values)
            text, _ = realize(spec, "state", value, subject_name=actor_name, first_person=True, rng=surface_rng, bank=bank)
            out.append(InterferenceEvent("similar", text, actor_id, {
                "source": actor_id, "subject": actor_id, "attribute": spec.id, "value": value,
                "kind": "state", "truth_bearing": True,
            }))
        elif kind == "confusable" and pool_values:
            value = rng.choice(pool_values)
            mention_kind = rng.choice(["question", "hypothetical"])
            text, _ = realize(spec, mention_kind, value, subject_name=subject_name, first_person=True, rng=surface_rng, bank=bank)
            out.append(InterferenceEvent("confusable", text, subject_id, {
                "source": subject_id, "subject": subject_id, "attribute": spec.id, "value": value,
                "kind": mention_kind, "truth_bearing": False,
            }))
        else:
            base_text = neutral_sentence(rng)
            if entropy_rng is not None:
                base_text = f"{base_text} {entropy_detail(entropy_rng)}"
            out.append(InterferenceEvent("neutral", base_text, subject_id))
    return out


def other_actors(rng: random.Random, exclude_names: set[str], count: int = 3) -> list[tuple[str, str]]:
    names = [n for n in NAMES if n not in exclude_names]
    rng.shuffle(names)
    return [(n.lower(), n) for n in names[:count]]


def spec_for(attribute: str) -> AttributeSpec:
    return ATTRIBUTES[attribute]
