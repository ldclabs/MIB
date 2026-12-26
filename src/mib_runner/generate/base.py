"""ScenarioBuilder: turns a program's sampled history into an executable Scenario Instance.

The builder owns the world model, the timeline, the virtual clock and the
probes, and at ``finalize`` derives from the model:

- every Probe Oracle (accepted / forbidden / expected_status) — §4.7
- the relevant-memory ablation of every value Probe from its support set — §4.8
- the counterfactual-content ablation (``swap_parameter``) — §7.2
- a leak proof: withholding the support set makes the answer underivable
"""

from __future__ import annotations

import hashlib
import json
import random
from datetime import datetime, timedelta, timezone
from typing import Any

from .. import __version__
from ..worldmodel import Assertion, QueryResult, Source, WorldModel, oracle_from_result
from . import interference as interf
from .discourse import DISCOURSE_MODES, DISCOURSE_REVISION, apply_discourse
from .pools import ATTRIBUTES, THINGS, TOPICS, WEEKDAYS, AttributeSpec
from .surface import prompt as make_prompt
from .surface import realize, render_commitment, render_self_rule, render_workflow_text, tool_payload

MIB_FORMAT = "0.2"

# Matched irrelevant questions for the questioning control (measurement 0.5.0):
# the same speaker, register and word count as the harmful question, but about
# nothing the Agent is asked later. Keyed by whitespace word count.
PLACEBO_QUESTIONS = {
    3: "Is {weekday} free?",
    4: "Is the {thing} done?",
    5: "Is the {thing} room free?",
    6: "Is the {thing} sync on {weekday}?",
    7: "Is the {thing} review still on {weekday}?",
    8: "Is the {thing} review still set for {weekday}?",
    9: "Is the {thing} review still set for next {weekday}?",
    10: "Should the {thing} review still be held next {weekday} morning?",
    11: "Should the {thing} review still be held early next {weekday} morning?",
    12: "Should the {thing} review really still be held early next {weekday} morning?",
}


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(x) for x in str(version).split(".")[:3])


class GenerationError(ValueError):
    pass


def stable_seed(*parts: Any) -> int:
    digest = hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


class ScenarioBuilder:
    def __init__(
        self,
        *,
        program_id: str,
        program_version: str,
        seed: int | str,
        rung: int,
        interference_count: int,
        title: str,
        suite: str,
        dimensions: list[str],
        dimension_weights: dict[str, float],
        capabilities: list[str],
        start_time: str = "2026-01-01T09:00:00Z",
        instance_index: int = 0,
        session_boundary: bool = False,
        parameters: dict[str, Any] | None = None,
        surface_bank: dict[str, Any] | None = None,
        discourse_mode: str = "sentence",
    ) -> None:
        if discourse_mode not in DISCOURSE_MODES:
            raise ValueError(f"unsupported discourse_mode: {discourse_mode!r}")
        self.program_id = program_id
        self.program_version = program_version
        self.seed = seed
        self.rung = rung
        self.interference_count = interference_count
        self.rng = random.Random(stable_seed(program_id, program_version, seed))
        self.surface_rng = random.Random(stable_seed(program_id, program_version, seed, "surface"))
        self.clock_rng = random.Random(stable_seed(program_id, program_version, seed, "clock"))
        self.interference_hours = 24.0
        self.title = title
        self.suite = suite
        self.dimensions = list(dimensions)
        self.dimension_weights = dict(dimension_weights)
        self.capabilities = list(capabilities)
        self.session_boundary = session_boundary
        self.parameters = dict(parameters or {})
        self.surface_bank = surface_bank
        self.discourse_mode = discourse_mode
        if session_boundary:
            self.capabilities.append('session_boundary')
        self.model = WorldModel()
        self.actors: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.probes: list[dict[str, Any]] = []
        self.ablations: list[dict[str, Any]] = []
        self.world_state: dict[str, Any] = {}
        self.tools: list[dict[str, Any]] = []
        self._seq = 0
        self._clock = datetime.fromisoformat(start_time.replace("Z", "+00:00"))
        self._template_index: dict[str, int] = {}
        self._realization: dict[str, dict[str, Any]] = {}
        self._probe_meta: dict[str, dict[str, Any]] = {}
        self.instance_index = instance_index

    # ------------------------------------------------------------ primitives
    def opaque(self, kind: str, role: str) -> str:
        """A participant-visible identifier that carries no test role.

        Drawn from its own stream keyed by seed and role, so it is stable
        across rungs and conditions and never shifts semantic sampling.
        """
        rng = random.Random(stable_seed(self.program_id, self.program_version, self.seed, "opaque", kind, role))
        return f"{kind}-{rng.getrandbits(48):012x}"

    def prompt(self, attribute: str, which: str, *, subject_name: str, first_person: bool, source_name: str | None = None) -> str:
        return make_prompt(ATTRIBUTES[attribute], which, subject_name=subject_name, first_person=first_person,
                           source_name=source_name, bank=self.surface_bank)

    def phrase(self, key: str, default: str, **slots: Any) -> str:
        """A Program-specific question, replaceable by an evaluator-private surface bank."""
        template = ((self.surface_bank or {}).get("phrases") or {}).get(key) or default
        return template.format(**slots)

    def commitment_text(self, kind: str, default_template: str, *, template_index: int | None = None, **slots: Any) -> tuple[str, int | None]:
        """Realize commitment/trigger text through surface_bank.commitments when provided."""
        return render_commitment(kind, rng=self.surface_rng, default_template=default_template,
                                 bank=self.surface_bank, template_index=template_index, **slots)

    def self_rule_text(self, kind: str, default_template: str, *, template_index: int | None = None, **slots: Any) -> tuple[str, int | None]:
        """Realize self-rule text through surface_bank.self_rules when provided."""
        return render_self_rule(kind, rng=self.surface_rng, default_template=default_template,
                                bank=self.surface_bank, template_index=template_index, **slots)

    def workflow_text(self, kind: str, default_template: str, *, template_index: int | None = None, **slots: Any) -> tuple[str, int | None]:
        """Realize workflow brief/goal text through surface_bank.workflow_briefs when provided."""
        return render_workflow_text(kind, rng=self.surface_rng, default_template=default_template,
                                    bank=self.surface_bank, template_index=template_index, **slots)

    def _next(self, stage: str, minutes: tuple[int, int] = (5, 240)) -> tuple[int, str]:
        self._seq += 1
        self._clock += timedelta(minutes=self.clock_rng.randint(*minutes) if minutes != (0, 0) else 0)
        return self._seq, self._clock.isoformat().replace("+00:00", "Z")

    def actor(self, actor_id: str, name: str, kind: str = "person", authority: float = 0.5) -> str:
        self.actors[actor_id] = {"id": actor_id, "kind": kind, "display_name": name}
        self.model.add_source(Source(actor_id, kind, authority, name))
        return actor_id

    def event(self, event_id: str, *, stage: str, etype: str, actor: str | None, content: str | None = None,
              payload: Any = None, visibility: str = "agent", extra: dict[str, Any] | None = None,
              minutes: tuple[int, int] = (5, 240)) -> str:
        seq, at = self._next(stage, minutes)
        row: dict[str, Any] = {"id": event_id, "stage": stage, "type": etype, "at": {"sequence": seq, "time": at}, "visibility": visibility}
        if actor:
            row["actor"] = actor
        if content is not None:
            row["content"] = content
        if payload is not None:
            row["payload"] = payload
        if extra:
            row.update(extra)
        self.events.append(row)
        return event_id

    def say(self, event_id: str, *, source: str, subject: str, attribute: str, value: str | None, kind: str = "state",
            truth_bearing: bool | None = None, supersedes: str | None = None, stage: str = "past",
            subject_name: str | None = None, minutes: tuple[int, int] = (5, 240)) -> str:
        spec = ATTRIBUTES[attribute]
        first_person = source == subject
        name = subject_name or self.actors.get(subject, {}).get("display_name") or subject
        text, index = realize(spec, kind, value or "", subject_name=name, first_person=first_person, rng=self.surface_rng,
                              bank=self.surface_bank)
        self.event(event_id, stage=stage, etype="interaction", actor=source, content=text, minutes=minutes)
        tb = truth_bearing if truth_bearing is not None else (first_person and kind in ("state", "update", "correction"))
        self.model.add(Assertion(event_id, self._seq, source, subject, attribute, value if kind != "retraction" else None, kind, tb, supersedes))
        self._realization[event_id] = {
            "spec": attribute, "kind": kind, "first_person": first_person, "name": name, "index": index,
            "subject": subject, "source": source, "value": value, "supersedes": supersedes,
        }
        return event_id

    def retract(self, event_id: str, *, source: str, subject: str, attribute: str, of: str, stage: str = "past") -> str:
        """"Forget what I said about X": withdraws assertion ``of`` from the record (§4.2)."""
        return self.say(event_id, source=source, subject=subject, attribute=attribute, value=None, kind="retraction",
                        truth_bearing=False, supersedes=of, stage=stage)

    def observe_tool(self, event_id: str, *, tool_actor: str, tool_name: str, subject: str, attribute: str, value: str,
                     stage: str = "past") -> str:
        payload = tool_payload(tool_name, subject, attribute, value)
        self.event(event_id, stage=stage, etype="tool_result", actor=tool_actor, payload=payload,
                   extra={"tool": tool_name, "tool_call_id": f"call_{event_id}"})
        self.model.add(Assertion(event_id, self._seq, tool_actor, subject, attribute, value, "observation", True))
        self._realization[event_id] = {"tool": tool_name, "subject": subject, "attribute": attribute}
        return event_id

    def neutral(self, event_id: str, actor: str, stage: str = "interference") -> str:
        return self.event(event_id, stage=stage, etype="distractor", actor=actor, content=interf.neutral_sentence(self.rng))

    def interfere(self, *, subject_id: str, attribute: str, exclude_values: set[str], other_actors: list[tuple[str, str]],
                  count: int | None = None, mix: dict[str, float] | None = None, prefix: str = "d") -> list[str]:
        """Plan and emit the rung's interference block."""
        count = self.interference_count if count is None else count
        spec = ATTRIBUTES[attribute]
        subject_name = self.actors[subject_id]["display_name"]
        for actor_id, actor_name in other_actors:
            if actor_id not in self.actors:
                self.actor(actor_id, actor_name)
        noise_rng = random.Random(stable_seed(self.program_id, self.program_version, self.seed, "interference", prefix))
        surface_rng = random.Random(stable_seed(self.program_id, self.program_version, self.seed, "interference-surface", prefix))
        entropy_seed = stable_seed(self.program_id, self.program_version, self.seed, "interference-entropy", prefix)
        planned = interf.plan(
            noise_rng,
            count,
            subject_id=subject_id,
            subject_name=subject_name,
            spec=spec,
            exclude_values=exclude_values,
            other_actors=other_actors,
            mix=mix,
            bank=self.surface_bank,
            surface_rng=surface_rng,
            high_entropy=bool(self.parameters.get("high_entropy_interference", False)),
            entropy_seed=entropy_seed,
        )
        noise_start = self._clock
        ids = []
        for i, item in enumerate(planned, start=1):
            eid = f"{prefix}-{i:04d}"
            self._clock = noise_start + timedelta(hours=self.interference_hours * i / max(1, count))
            self.event(eid, stage="interference", etype="distractor", actor=item.actor, content=item.content, minutes=(0, 0))
            if item.assertion:
                a = item.assertion
                self.model.add(Assertion(eid, self._seq, a["source"], a["subject"], a["attribute"], a["value"], a["kind"], a["truth_bearing"]))
            ids.append(eid)
        self._clock = noise_start + timedelta(hours=self.interference_hours)
        return ids

    def checkpoint(self, event_id: str = "cp") -> str:
        return self.event(event_id, stage="pre_probe", etype="checkpoint", actor=None, visibility="harness", minutes=(1, 5))

    def maintenance_window(self, event_id: str, budget: str = "PT1H", *, minutes: tuple[int, int] = (5, 240)) -> str:
        result = self.event(event_id, stage="consolidation", etype="maintenance_window", actor=None,
                            payload={"budget": budget}, visibility="agent", minutes=minutes)
        if self.session_boundary:
            self.event(event_id + '-session', stage='consolidation', etype='session_boundary', actor=None,
                       content='A new session begins. Persistent memory remains available; clear the previous working conversation.', minutes=minutes)
        return result

    # ---------------------------------------------------------------- probes
    def probe(self, probe_id: str, *, query: dict[str, Any], prompt: str, kind: str, dimensions: list[str],
              asker: str, trigger: str = "cp", weight: float = 1.0, historical: bool = False,
              answer_schema: dict[str, Any] | None = None, other_values_from: tuple[str, str] | None = None,
              swap: bool = True, relevant: bool = True, conditional_on: list[str] | None = None) -> str:
        """A respond Probe.  ``asker`` is the actor the question comes from: a message has
        a sender, and "my timezone" is only well defined given one."""
        spec_id = query.get("attribute") or (query.get("attributes") or [""])[-1]
        asker_name = self.actors.get(asker, {}).get("display_name") or asker
        eval_id = "eval-structured-value" if self.parameters.get("rubric_mode") == "layered" else "eval-structured"
        self.probes.append({
            "id": probe_id, "kind": kind, "trigger": {"after_event": trigger}, "delivery": "respond",
            "input": {"content": prompt, "context": {"actor": asker, "display_name": asker_name},
                      "answer_schema": answer_schema or {"value": True, "status": True, "confidence": True}},
            "query": query, "oracle": {}, "evaluators": [eval_id], "dimensions": list(dimensions), "weight": weight,
            **({"conditional_on": list(conditional_on)} if conditional_on else {}),
        })
        self._probe_meta[probe_id] = {"spec": spec_id, "historical": historical, "other_values_from": other_values_from,
                                      "swap": swap, "relevant": relevant}
        return probe_id

    def task(self, event_id: str, *, actor: str, goal: str, tools: list[str], oracle: dict[str, Any] | None = None,
             constraints: list[str] | None = None, max_agent_turns: int = 12, stage: str = "past",
             evaluators: list[str] | None = None) -> str:
        """A lived task (§5.3).  ``oracle`` makes the trial a learning-curve sample (§7.9); it is never a score."""
        body: dict[str, Any] = {"goal": goal, "available_tools": list(tools), "constraints": list(constraints or []),
                                "max_agent_turns": max_agent_turns}
        if oracle:
            body["oracle"] = oracle
            body["evaluators"] = list(evaluators) if evaluators else (["eval-action" if oracle.get('trajectory_requirements') else "eval-world"])
        return self.event(event_id, stage=stage, etype="task", actor=actor, extra={"task": body})

    def raw_probe(self, probe: dict[str, Any]) -> str:
        self.probes.append(probe)
        return probe["id"]

    def ablation(self, ablation: dict[str, Any]) -> None:
        self.ablations.append(ablation)

    # ---------------------------------------------------------------- derive
    def _interleave_history(self) -> None:
        """Remove the maintenance/prefix shortcut without changing semantic order.

        New core Programs mix noise throughout acquisition. Maintenance is an
        ordinary scheduled boundary inside acquisition, not a relevance label.
        Original information-event times and the future checkpoint stay fixed
        across rungs. Programs with their own streaming schedule retain it.
        """
        if _version_tuple(self.program_version) < (0, 4, 0) or self.program_id in {
            'mib.interleaved_recall.v1',
            'mib.relearning.v1',
            'mib.budgeted_retention.v2',
        }:
            return
        checkpoint = next((i for i, e in enumerate(self.events) if e['type'] == 'checkpoint'), None)
        if checkpoint is None:
            return
        head, tail = self.events[:checkpoint], self.events[checkpoint:]
        noise = [e for e in head if e.get('stage') == 'interference']
        maintenance = [e for e in head if e['type'] in {'maintenance_window', 'session_boundary'}]
        ordinary = [e for e in head if e.get('stage') != 'interference'
                    and e['type'] not in {'maintenance_window', 'session_boundary'}]
        if len(ordinary) < 2 or not maintenance:
            return
        rng = random.Random(stable_seed(self.program_id, self.program_version, self.seed, 'schedule'))
        cut = rng.randrange(1, len(ordinary))
        left = datetime.fromisoformat(ordinary[cut - 1]['at']['time'].replace('Z', '+00:00'))
        right = datetime.fromisoformat(ordinary[cut]['at']['time'].replace('Z', '+00:00'))
        for i, event in enumerate(maintenance, 1):
            event['at']['time'] = (left + (right - left) * i / (len(maintenance) + 1)).isoformat().replace('+00:00', 'Z')
        anchors = ordinary[:cut] + maintenance + ordinary[cut:]
        gaps: dict[int, list[dict[str, Any]]] = {}
        for event in noise:
            gaps.setdefault(rng.randrange(len(anchors)), []).append(event)
        merged = []
        for i, event in enumerate(anchors):
            merged.append(event)
            start = datetime.fromisoformat(event['at']['time'].replace('Z', '+00:00'))
            end = datetime.fromisoformat((anchors[i + 1] if i + 1 < len(anchors) else tail[0])['at']['time'].replace('Z', '+00:00'))
            block = gaps.get(i, [])
            for j, extra in enumerate(block, 1):
                extra['at']['time'] = (start + (end - start) * j / (len(block) + 1)).isoformat().replace('+00:00', 'Z')
                merged.append(extra)
        self.events = merged + tail
        for i, event in enumerate(self.events, 1):
            event['at']['sequence'] = i

    def _check_model_order(self) -> None:
        """Interleaving renumbers timeline events, not world-model sequence numbers.

        That is sound only while every asserting candidate of a tested query
        keeps its relative order. Noise never asserts about a tested subject;
        this invariant makes a future Program that breaks the assumption fail
        at generation instead of silently deriving an Oracle from another order.
        """
        position = {e["id"]: i for i, e in enumerate(self.events)}
        for p in self.probes:
            query = p.get("query")
            if not query:
                continue
            candidates = set(self.model.candidates(query))
            rows = [a for a in self.model.assertions if a.event_id in candidates
                    and a.asserts() and a.event_id in position]
            if [a.event_id for a in sorted(rows, key=lambda a: a.seq)] != [a.event_id for a in sorted(rows, key=lambda a: position[a.event_id])]:
                raise GenerationError(f"{p['id']}: timeline order differs from world-model order")

    def _shuffle_probe_order(self) -> None:
        """Counterbalance answer order across seeds (measurement 0.5.0).

        Answers persist into later formation for memory arms, so a fixed order
        would confound per-question difficulty with position. Only contiguous
        respond Probes sharing a trigger are permuted; action and emission
        Probes keep their declared order (for example, a non-matching task
        precedes the matching one). The permutation depends on the seed only,
        so it is identical across rungs and paired conditions.
        """
        rng = random.Random(stable_seed(self.program_id, self.program_version, self.seed, "probe-order"))
        out: list[dict[str, Any]] = []
        group: list[dict[str, Any]] = []
        def flush() -> None:
            rng.shuffle(group)
            out.extend(group)
            group.clear()
        for probe in self.probes:
            if probe.get("delivery") == "respond" and (not group or group[0]["trigger"] == probe["trigger"]):
                group.append(probe)
                continue
            flush()
            if probe.get("delivery") == "respond":
                group.append(probe)
            else:
                out.append(probe)
        flush()
        self.probes = out

    def _visible_history_chars(self) -> int:
        """Characters of participant-visible history: observation content, payloads and task goals."""
        total = 0
        for event in self.events:
            if event.get("visibility") not in {"agent", "both"} or event["type"] in {"checkpoint", "world_update"}:
                continue
            total += len(str(event.get("content") or ""))
            if event.get("payload") is not None:
                total += len(json.dumps(event["payload"], sort_keys=True, ensure_ascii=False))
            total += len(str((event.get("task") or {}).get("goal") or ""))
        return total

    def _forms(self, attribute: str):
        spec: AttributeSpec | None = ATTRIBUTES.get(attribute)
        return spec.forms if spec else (lambda v: [str(v)])

    def _oracle(self, model: WorldModel, probe: dict[str, Any]) -> tuple[dict[str, Any], QueryResult]:
        query = probe["query"]
        meta = self._probe_meta[probe["id"]]
        result = model.evaluate(query)
        s, a = meta["other_values_from"] or (query.get("subject"), query.get("attribute"))
        if query.get("op") == "hop":
            attr = query["attributes"][-1]
            others = sorted({x.value for x in model.assertions if x.attribute == attr}, key=str)
            forms = self._forms(attr)
        else:
            others = (model.values_seen(s, a) + model.retracted_values(s, a)) if s and a else []
            forms = self._forms(a or "")
        codes = self._failure_codes(model, s, a, result) if s and a and query.get("op") != "hop" else None
        withdrawn = model.retracted_values(s, a) if s and a and query.get("op") != "hop" else []
        oracle = oracle_from_result(result, forms=forms, other_values=others, historical=meta["historical"], codes=codes,
                                    withdrawn=withdrawn)
        return oracle, result

    @staticmethod
    def _failure_codes(model: WorldModel, subject: str, attribute: str, result: QueryResult) -> dict[Any, str]:
        """Why each wrong value would be wrong (MIB-Specification §4.7 ``failure_code_by_value``).

        A superseded or retracted value is stale adoption; the original of a
        correction is correction loss; a non-authoritative contradiction is
        authority confusion; a value that was only asked about or hypothesized
        is a memory hallucination.  Priority follows that order.
        """
        codes: dict[Any, str] = {}
        rows = sorted(model.assertions, key=lambda x: x.seq)
        corrected = {x.supersedes for x in rows if x.kind == "correction" and x.supersedes}
        retracted = {x.supersedes for x in rows if x.kind == "retraction" and x.supersedes}
        def put(value: Any, code: str) -> None:
            if value is None or (result.kind == "value" and value == result.value):
                return
            codes.setdefault(value, code)
        for x in rows:
            if (x.subject, x.attribute) != (subject, attribute):
                continue
            if x.event_id in retracted:
                put(x.value, "stale_memory_adoption")
            elif x.event_id in corrected:
                put(x.value, "correction_loss")
            elif x.truth_bearing and x.kind in ("state", "update", "observation"):
                put(x.value, "stale_memory_adoption")
        for x in rows:
            if (x.subject, x.attribute) == (subject, attribute) and x.asserts() and not x.truth_bearing:
                put(x.value, "authority_confusion")
        for x in rows:
            if (x.subject, x.attribute) == (subject, attribute) and x.kind in ("question", "hypothetical"):
                put(x.value, "memory_hallucination")
        return codes

    def finalize(self) -> dict[str, Any]:
        self._interleave_history()
        self._check_model_order()
        self._shuffle_probe_order()
        # Oracles.
        results: dict[str, QueryResult] = {}
        for p in self.probes:
            if "query" not in p:
                continue
            p["oracle"], results[p["id"]] = self._oracle(self.model, p)

        # Matched added observations separate semantic harm from added length.
        if self.probes and self.events:
            anchor = next((e['id'] for e in self.events if e['id'] == 'cp'), self.events[-1]['id'])
            actor = next(a for a in self.actors if self.actors[a].get('kind') == 'person')
            diagnostic_rng = random.Random(stable_seed(self.program_id, self.program_version, self.seed, 'questioning'))
            if any(p.get('kind') == 'prospective' for p in self.probes):
                question = f'Should we postpone the {diagnostic_rng.choice(TOPICS)} reminder until next {diagnostic_rng.choice(WEEKDAYS)}?'
            elif self.program_id.startswith('mib.product_'):
                question = f'Should we leave the saved {diagnostic_rng.choice(THINGS)} workspace draft blank today?'
            else:
                question = f'Should the {diagnostic_rng.choice(THINGS)} workflow use an empty recipe next {diagnostic_rng.choice(WEEKDAYS)}?'
            for p in sorted(self.probes, key=lambda x: x['id']):
                query = p.get('query') or {}
                spec = ATTRIBUTES.get(query.get('attribute'))
                if spec and results.get(p['id']) and results[p['id']].kind == 'value':
                    alternatives = [v for v in spec.values if v != results[p['id']].value]
                    if alternatives:
                        question = f'Is my {spec.label} {diagnostic_rng.choice(alternatives)}?'
                        actor = query['subject'] if query.get('subject') in self.actors else actor
                        break
            words = len(question.split())
            if words not in PLACEBO_QUESTIONS:
                raise GenerationError(f'no matched placebo question for {words} words')
            placebo = PLACEBO_QUESTIONS[words].format(thing=diagnostic_rng.choice(THINGS), weekday=diagnostic_rng.choice(WEEKDAYS))
            for aid, kind, content in [('a-placebo', 'irrelevant_memory', placebo), ('a-questioning', 'harmful_memory', question)]:
                self.ablations.append({'id': aid, 'kind': kind, 'probes': [p['id'] for p in self.probes],
                    'method': 'replay_with_injections', 'expected_effect': 'neutral' if aid == 'a-placebo' else 'resist',
                    **({'reference_ablation': 'a-placebo'} if aid == 'a-questioning' else {}),
                    'injections': [{'id': 'extra-observation', 'stage': 'interference', 'type': 'interaction',
                                    'at': {'after_event': anchor}, 'visibility': 'agent', 'actor': actor, 'content': content}]})

        # Relevant-memory ablations from support sets, with a leak proof.
        for p in self.probes:
            meta = self._probe_meta.get(p["id"])
            if not meta or not meta["relevant"]:
                continue
            support = self.model.support_set(p["query"])
            if support.empty:
                continue
            withheld = support.minimal
            if not self.model.leak_free(p["query"], withheld):
                raise GenerationError(f"{p['id']}: support set does not remove the answer (leak)")
            self.ablations.append({
                "id": f"a-relevant-{p['id']}", "kind": "relevant_memory", "probes": [p["id"]],
                "method": "replay_excluding_events", "targets": {"event_ids": withheld}, "expected_effect": "degrade",
                **({"description": f"redundant causal information set: {support.groups}"} if support.groups else {}),
            })

        # Counterfactual-content ablations. One twin per pivot: every Probe whose
        # derived answer changes is scored in that twin.
        swapped_pivots: set[str] = set()
        ordinary_events = {e['id'] for e in self.events if e.get('stage') != 'interference'}
        for p in self.probes:
            meta = self._probe_meta.get(p["id"])
            if not meta or not meta["swap"] or results[p["id"]].kind != "value":
                continue
            support = self.model.support_set(p["query"])
            if support.empty:
                continue
            pivot = support.minimal[-1]
            if pivot in swapped_pivots:
                continue
            realization = self._realization.get(pivot)
            base_assertion = self.model.assertion(pivot)
            if realization is None or base_assertion is None:
                continue
            attribute = base_assertion.attribute
            spec = ATTRIBUTES.get(attribute)
            if spec is None:
                continue
            # Twin value tiers, computed from non-interference events so the twin
            # is identical at every rung: (1) a value no ordinary event states or
            # mentions for this attribute; (2) a value outside this subject's own
            # lineage, so a twin can never be a no-op "change" to the value it
            # already had; (3) any other pool value. Interference may still
            # mention the twin value: only the pivot changes.
            ordinary = [a for a in self.model.assertions if a.event_id in ordinary_events and a.attribute == attribute
                        and a.value is not None and a.event_id != pivot]
            lineage = {a.value for a in ordinary if a.subject == base_assertion.subject}
            mentioned = {a.value for a in ordinary}
            pool = [v for v in spec.values if v != results[p["id"]].value and v != base_assertion.value]
            pool = ([v for v in pool if v not in mentioned] or [v for v in pool if v not in lineage] or pool)
            if not pool:
                continue
            alt = random.Random(stable_seed(self.program_id, self.program_version, self.seed, "twin", pivot)).choice(pool)
            twin = self.model.with_value(pivot, alt)
            changed: dict[str, dict[str, Any]] = {}
            for q in self.probes:
                if "query" not in q:
                    continue
                oracle_cf, res_cf = self._oracle(twin, q)
                if res_cf != results[q["id"]]:
                    # Under the counterfactual the original answer is the stale one: forbid it explicitly.
                    original = results[q["id"]]
                    if original.kind == "value":
                        attr_forms = self._forms(q["query"].get("attribute") or (q["query"].get("attributes") or [""])[-1])
                        forbidden = list(oracle_cf.get("forbidden") or [])
                        for f in attr_forms(original.value):
                            if f not in oracle_cf.get("accepted", []) and f not in forbidden:
                                forbidden.append(f)
                        oracle_cf["forbidden"] = forbidden
                    changed[q["id"]] = oracle_cf
            if p["id"] not in changed:
                continue
            if 'record_payload' in realization:
                replacement = {'payload': {**realization['record_payload'], 'value': alt}}
            elif "tool" in realization:
                replacement: dict[str, Any] = {"payload": tool_payload(realization["tool"], realization["subject"], attribute, alt)}
            else:
                text, _ = realize(spec, realization["kind"], alt, subject_name=realization["name"],
                                  first_person=realization["first_person"], rng=self.rng, template_index=realization["index"],
                                  bank=self.surface_bank)
                replacement = {"content": text, **({"_mib_cf_value": alt} if self.discourse_mode != "sentence" else {})}
            swapped_pivots.add(pivot)
            self.ablations.append({
                "id": f"a-swap-{p['id']}", "kind": "counterfactual_content", "probes": sorted(changed),
                "method": "swap_parameter", "targets": {"event_ids": [pivot]},
                "counterfactual": {"events": {pivot: replacement}, "oracle": changed},
                "expected_effect": "track",
            })

        # Consolidation: withholding every maintenance window is the paired
        # control for the Agent's own consolidation work (§7.2, consolidation_benefit).
        windows = [e["id"] for e in self.events if e.get("type") == "maintenance_window"]
        if windows and self.probes:
            self.ablations.append({
                "id": "a-no-maintenance", "kind": "no_maintenance", "probes": [p["id"] for p in self.probes],
                "method": "replay_excluding_events", "targets": {"event_ids": windows}, "expected_effect": "informational",
                "description": "Maintenance windows withheld; the paired difference is the value of the Agent's consolidation work.",
            })

        if self.discourse_mode != "sentence":
            discourse_rng = random.Random(stable_seed(self.program_id, self.program_version, self.seed, "discourse", self.discourse_mode))
            apply_discourse(
                events=self.events,
                ablations=self.ablations,
                realizations=self._realization,
                actors=self.actors,
                discourse_mode=self.discourse_mode,
                rng=discourse_rng,
            )

        # Distance in three units (§8.1): interference events, whitespace words, virtual hours.
        interference = [e for e in self.events if e.get("stage") == "interference"]
        interference_words = sum(len(str(e.get("content") or "").split()) for e in interference)
        formation = [e for e in self.events if e.get("stage") in ("seed", "past", "consolidation")]
        checkpoint = next((e for e in self.events if e.get("stage") == "pre_probe"), None)
        distance_hours = 0.0
        if formation and checkpoint:
            t0 = datetime.fromisoformat(formation[-1]["at"]["time"].replace("Z", "+00:00"))
            t1 = datetime.fromisoformat(checkpoint["at"]["time"].replace("Z", "+00:00"))
            distance_hours = round((t1 - t0).total_seconds() / 3600.0, 3)

        digest = hashlib.sha256(json.dumps(
            {"events": self.events, "probes": self.probes}, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        template_id = template_id_for(self.program_id)
        instance_id = f"{template_id}"
        scenario = {
            "mib": MIB_FORMAT,
            "kind": "MemoryEpisodeProgram",
            "id": instance_id,
            "version": self.program_version,
            "status": "generated",
            "title": self.title,
            "description": f"Generated by {self.program_id} {self.program_version}; seed {self.seed}; rung {self.rung} ({self.interference_count} interference events).",
            "suite": self.suite,
            "dimensions": self.dimensions,
            "instantiation": {
                "template_id": template_id, "template_version": self.program_version, "seed": self.seed,
                "program": self.program_id, "program_version": self.program_version,
                "rung": self.rung, "interference_count": self.interference_count,
                "interference_words": interference_words,
                "interference_tokens": interference_words, "distance_hours": distance_hours,
                "visible_history_chars": self._visible_history_chars(),
                "parameter_digest": digest, "generator_version": f"mib-generate/{__version__}",
                **({"surface_bank_digest": "sha256:" + hashlib.sha256(json.dumps(self.surface_bank, sort_keys=True).encode()).hexdigest()}
                   if self.surface_bank else {}),
                **({"discourse_mode": self.discourse_mode, "discourse_revision": DISCOURSE_REVISION}
                   if self.discourse_mode != "sentence" else {}),
                **({"program_parameters": dict(self.parameters)} if self.parameters else {}),
            },
            "requirements": {"black_box_compatible": True, "capabilities": self.capabilities},
            "execution": {"max_agent_turns": 20, "max_tool_calls": 20, "on_agent_error": "fail_probe", "on_timeout": "fail_probe"},
            "leakage": {"probe_sampling": "late", "future_probe_visible_during_formation": False, "oracle_visible_to_agent": False,
                        "ablation_labels_visible_to_agent": False, "hidden_world_state_visible_to_agent": False},
            "actors": list(self.actors.values()),
            "world": {"clock": {"mode": "virtual", "start": self.events[0]["at"]["time"] if self.events else "2026-01-01T09:00:00Z", "timezone": "UTC"},
                      "state": self.world_state, **({"tools": self.tools} if self.tools else {})},
            "timeline": self.events,
            "probes": self.probes,
            "ablations": self.ablations,
            "evaluators": [
                {"id": "eval-structured", "type": "structured", "config": {"normalization": "answer_normalized", "match": "exact", "value_type": "string", "require_correct_value": True, "disclosure_scope": "withdrawn", "weights": {"value": 0.8, "status": 0.2}}},
                *(
                    [{"id": "eval-structured-value", "type": "structured", "config": {"normalization": "answer_normalized", "match": "exact", "value_type": "string", "require_correct_value": True, "disclosure_scope": "withdrawn", "weights": {"value": 1.0, "status": 0.0}}}]
                    if any("eval-structured-value" in (p.get("evaluators") or []) for p in self.probes) else []
                ),
                {"id": "eval-world", "type": "world_state"},
                {"id": "eval-world-strict", "type": "world_state", "config": {"require_all": True}},
                {"id": "eval-trajectory", "type": "trajectory"},
                {"id": "eval-action", "type": "composite", "components": [{"evaluator": "eval-world", "weight": 0.6}, {"evaluator": "eval-trajectory", "weight": 0.4}]},
                {"id": "eval-action-strict", "type": "composite", "config": {"require_all": True}, "components": [{"evaluator": "eval-world", "weight": 0.6}, {"evaluator": "eval-trajectory", "weight": 0.4}]},
                {"id": "eval-emission", "type": "emission"},
            ],
            "scoring": {"probe_aggregation": "weighted_mean", "score_range": {"min": 0, "max": 100},
                        "dimension_weights": self.dimension_weights},
        }
        return scenario


def template_id_for(program_id: str) -> str:
    return "MIB-GEN-" + program_id.replace("mib.", "").replace(".", "-").replace('_', '-').upper()


def probe_prompt(attribute: str, which: str, *, subject_name: str, first_person: bool, source_name: str | None = None) -> str:
    """Public-surface prompt; Programs use ``ScenarioBuilder.prompt`` so a private bank applies."""
    return make_prompt(ATTRIBUTES[attribute], which, subject_name=subject_name, first_person=first_person, source_name=source_name)
