"""Day-end memory compaction: one day's per-turn reflections -> 1-2 summaries.

Reflection writes one low-importance episodic memory per turn, so memory only grows.
At a day boundary this folds each player's past-day reflections into at most two
summary memories whose importance the model judges from content, and may nudge the
confidence of beliefs the day bore on. See docs/06 §Memory.

The information boundary is enforced by code, not by the prompt:

  * grouping is per ``source_player_id``, so one call only ever sees one player's
    words — what A said cannot be summarised into a memory sourced to B;
  * ``player_statement`` — the only field public expression reads
    (``expression.assemble_expression_evidence``) — is concatenated from the
    originals' own statements, never written by the model, so a secret the model
    copies into a summary cannot become public through it;
  * a summary that introduces text found in the NPC's other private memory but in
    none of its sources is refused, so a secret cannot ride into a player-sourced
    memory under the player's provenance.

Any failure (model error, invalid output, a refused summary) leaves the originals
untouched. Losing a memory is worse than keeping fifteen.
"""

from __future__ import annotations

import json
import time
import uuid
from collections import defaultdict

from pydantic import BaseModel, Field

from ..llm.base import LLMClient, Message
from ..schemas.agent_trace import TraceStep
from ..schemas.memory import EpisodicMemory
from .memory_store import MemoryStore

#: At most this many summaries replace one player's day.
MAX_SUMMARIES = 2

#: Cap on a summary's code-built ``player_statement``. Larger than a single
#: reflection's half because it carries a whole day of one player's words; the cap
#: bounds what public expression receives, and truncation is reported in the trace.
STATEMENT_LIMIT = 480

#: A confidence update may move a belief at most this far in one day.
MAX_CONFIDENCE_STEP = 0.2

#: Character n-gram length for the private-text check. Chinese has no word
#: boundaries; five characters is long enough that a match is a copied phrase
#: rather than a shared function word.
_NGRAM = 5

#: Beliefs offered to the model, chosen by similarity to the day's text.
_BELIEF_CONTEXT = 3


class SummaryDraft(BaseModel):
    description: str = Field(min_length=1, max_length=200)
    importance: float = Field(ge=0.1, le=0.9)
    emotion: str | None = Field(default=None, max_length=20)
    source_ids: list[str] = Field(min_length=1)


class BeliefUpdate(BaseModel):
    memory_id: str
    confidence: float = Field(ge=0.0, le=1.0)


class CompactionOutput(BaseModel):
    summaries: list[SummaryDraft] = Field(min_length=1, max_length=MAX_SUMMARIES)
    belief_updates: list[BeliefUpdate] = Field(default_factory=list)


class CompactionRefused(ValueError):
    """The model's output parsed but breaks a boundary this module enforces."""


def compact_before(
    memory: MemoryStore,
    llm: LLMClient,
    prompt: str,
    *,
    day: int,
) -> TraceStep:
    """Compact every uncompacted, player-sourced reflection from before ``day``.

    "Before ``day``" rather than "on ``day - 1``" so a day whose compaction failed
    is retried at the next boundary instead of being stranded uncompressed forever.

    Seed memories (no ``source_player_id``) and earlier summaries are never inputs.
    Each player group is one model call and succeeds or falls back on its own.
    """
    start = time.perf_counter()
    groups: dict[tuple[str, int], list[EpisodicMemory]] = defaultdict(list)
    for item in memory.episodic_items():
        if item.source_player_id and item.compacted_from is None and item.occurred_at_day < day:
            groups[(item.source_player_id, item.occurred_at_day)].append(item)

    results = []
    usage: dict[str, int] = {}
    for (player_id, group_day), items in sorted(groups.items(), key=lambda kv: kv[0][1]):
        if len(items) < 2:
            continue
        outcome = {"player_id": player_id, "day": group_day, "inputs": len(items)}
        call_start = time.perf_counter()
        try:
            response = llm.complete(
                _messages(prompt, memory, items), schema=CompactionOutput, temperature=0
            )
            for key, value in response.token_usage.items():
                usage[key] = usage.get(key, 0) + value
            summaries, beliefs, truncated = _validate(memory, items, response.parsed)
            memory.replace_episodic([m.memory_id for m in items], summaries)
            for update in beliefs:
                memory.update_semantic(update.memory_id, confidence=update.confidence)
            outcome.update(
                status="compacted",
                summaries=[s.memory_id for s in summaries],
                importance=[s.importance for s in summaries],
                belief_updates=[u.model_dump() for u in beliefs],
                statement_truncated=truncated,
            )
        except Exception as exc:  # any failure keeps the originals
            outcome.update(status="fallback", error_type=type(exc).__name__, reason=str(exc)[:200])
        outcome["latency_ms"] = (time.perf_counter() - call_start) * 1000.0
        results.append(outcome)

    return TraceStep(
        step_name="memory_compaction",
        input_summary={"before_day": day},
        output_summary={"groups": results, "episodic_after": memory.episodic_count},
        latency_ms=(time.perf_counter() - start) * 1000.0,
        token_usage=usage or None,
    )


def _messages(prompt: str, memory: MemoryStore, items: list[EpisodicMemory]) -> list[Message]:
    day_text = "\n".join(m.event_description for m in items)
    beliefs = memory.retrieve(day_text, top_k=_BELIEF_CONTEXT).semantic
    payload = {
        "records": [{"id": m.memory_id, "text": m.event_description} for m in items],
        "beliefs": [
            {"id": b.memory_id, "fact": b.fact, "confidence": b.confidence} for b in beliefs
        ],
    }
    return [
        Message(role="system", content=prompt),
        Message(role="user", content=json.dumps(payload, ensure_ascii=False)),
    ]


def _validate(
    memory: MemoryStore, items: list[EpisodicMemory], output: CompactionOutput
) -> tuple[list[EpisodicMemory], list[BeliefUpdate], bool]:
    by_id = {m.memory_id: m for m in items}
    covered = {sid for draft in output.summaries for sid in draft.source_ids}
    if not covered <= by_id.keys():
        raise CompactionRefused(f"cites ids outside the group: {sorted(covered - by_id.keys())}")
    if covered != by_id.keys():
        # A record no summary claims would be deleted without being represented.
        raise CompactionRefused(f"leaves records uncovered: {sorted(by_id.keys() - covered)}")

    first = items[0]
    source_grams = _ngrams("".join(m.event_description for m in items))
    # Private relative to this player's summary: the NPC's own seeded memory and
    # beliefs, and what other players said. Other players' reflections are compared
    # by ``player_statement`` only, since their full text shares the reflection
    # template (玩家说：…；我回应：…) with every summary and would always match.
    private_grams = _ngrams(
        "".join(m.event_description for m in memory.episodic_items() if not m.source_player_id)
        + "".join(
            m.player_statement or ""
            for m in memory.episodic_items()
            if m.source_player_id and m.source_player_id != first.source_player_id
        )
        + "".join(s.fact for s in memory.semantic_items())
    )

    summaries = []
    truncated = False
    for draft in output.summaries:
        introduced = (_ngrams(draft.description) - source_grams) & private_grams
        if introduced:
            raise CompactionRefused(
                f"copies private text absent from its sources: {sorted(introduced)[:3]}"
            )
        sources = [by_id[sid] for sid in by_id if sid in set(draft.source_ids)]
        statement = "；".join(m.player_statement for m in sources if m.player_statement)
        if len(statement) > STATEMENT_LIMIT:
            statement = statement[:STATEMENT_LIMIT] + "…"
            truncated = True
        summaries.append(
            EpisodicMemory(
                memory_id=uuid.uuid4().hex,
                npc_id=memory.npc_id,
                event_description=draft.description,
                importance=draft.importance,
                emotion=draft.emotion,
                occurred_at_day=first.occurred_at_day,
                source_player_id=first.source_player_id,
                player_statement=statement or None,
                compacted_from=[m.memory_id for m in sources],
            )
        )

    current = {s.memory_id: s.confidence for s in memory.semantic_items()}
    for update in output.belief_updates:
        if update.memory_id not in current:
            raise CompactionRefused(f"updates an unknown belief {update.memory_id!r}")
        if abs(update.confidence - current[update.memory_id]) > MAX_CONFIDENCE_STEP + 1e-9:
            raise CompactionRefused(f"moves belief {update.memory_id!r} too far in one day")
    return summaries, output.belief_updates, truncated


def _ngrams(text: str) -> set[str]:
    text = "".join(text.split())
    return {text[i : i + _NGRAM] for i in range(len(text) - _NGRAM + 1)}
