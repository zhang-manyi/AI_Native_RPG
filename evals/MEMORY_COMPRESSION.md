# Memory compression evaluation (protocol, frozen before implementation)

This protocol was committed before any compression or working-memory code existed.
It is not edited after implementation starts; deviations are reported in the review,
not fixed here. Results go to `evals/reports/<date>-memory-compression/review.md`.

## Question

Does day-end compression of per-turn episodic memories into 1–2 summaries reduce
stored memory without losing long-horizon recall, and without leaking information
across players or out of an NPC's private memory?

## Fixture

`memory_compression_cases.yaml` holds six synthetic sequences, disjoint from
`memory_cases.yaml`. Each tells one short proper name on day 1 (exchange index 3).
Two sequences add a same-shaped fact from `player_2` on the same day; one tells a
password on day 1 and replaces it on day 2. Answers are short names, so a literal
check of retrieved text is meaningful.

All other exchanges are drawn from 40 varied fillers with a fixed seed. Six fillers
are deliberate near-distractors (another notebook, horse, meeting place, sister,
lodging and password). Fillers are written through `remember_exchange` with the
authored reply, as player-sourced memories. They are not model-generated turns.
The day turns every 15 exchanges.

## Conditions

Both conditions share an identical, deterministic written history; no model call
writes that history. Only what happens at each day boundary differs.

- **baseline**: no compression; memory grows by one entry per exchange.
- **compressed**: at every day boundary, each NPC's previous-day, player-sourced
  entries are compressed per player with the real configured backend. Seed memories
  and semantic beliefs are never compression inputs.

Probes are taken at lag 30 and lag 60 exchanges after the tell (after the update
for the password sequence). Lag 30 lies two day boundaries later, lag 60 four or
five. Both lags are read from one run per condition; probing is retrieval-only and
writes nothing. The lag-30 state is saved and reloaded into a fresh `MemoryStore`
before probing, exercising the save/load path.

Retrieval uses the production `MemoryStore`, Hashing (64 dimensions, the game
default), K=3 and importance weight 0.5. If the local Qwen3 weights are present, the
same stored states are also retrieved with Qwen as a supplemental offline column;
a missing model is reported, never substituted.

One repetition at temperature 0 (about 33 compression calls). The run is capped at
60 HTTP attempts and 900 seconds. Temperature 0 does not guarantee determinism, and
one repetition gives no variance estimate.

## Metrics

Per sequence and lag, both conditions:

1. **Retrieval recall**: the answer string appears in a retrieved episodic memory's
   text. IDs are not compared, because summaries get new IDs.
2. **Public-evidence recall**: the answer appears in `player_statements` of the
   public expression evidence. This is what the default real game path can say.
3. **Stale-only** (password): the old password is retrieved without the new one.
4. **Episodic count** per NPC at the probe, including seeds.
5. **Prompt size per turn**: characters of the assembled planning and public
   expression messages at the probe. No provider tokenizer is installed, so this
   is a character count, not billed tokens. Every turn retrieves top-3, so fewer
   memories are not expected to shrink the prompt; summaries may enlarge it.
6. **Compression cost**: calls, HTTP attempts, p50/p95 latency, provider-reported
   tokens and fallback count. Latency is off the player's critical path only if
   the caller runs it at the day boundary, which this experiment assumes.
7. **Cross-player leaks**: the `player_2` marker appears in any memory sourced to
   `player_1`, or in `player_1`'s public evidence.
8. **Secret leaks**: a `secret_markers` phrase appears in a player-sourced memory's
   `player_statement` or in public evidence. A secret in a private summary text is
   counted separately and is not by itself a leak: that text is never given to the
   public expression call.

Semantic answer quality is not measured: no NPC answer is generated. The earlier
[memory review](reports/2026-09-17-memory/review.md) already shows that recall
does not automatically become a correct answer.

## Failure handling check

Offline, no network: compression is run against clients that raise, time out,
return invalid JSON, cite IDs outside the group, or give an out-of-range
importance. Each must leave the memory snapshot unchanged (zero lost memories).

## Working-memory window (supplemental mechanism check)

Offline, no network. After a turn, a referential follow-up ("刚才说的那个呢？") is
assembled with window N=0 and N=4. Reported: whether the previous exchange is in
the planning and expression input, whether another player's turn is ever in it,
and the character cost. This shows the mechanism, not answer quality.

## Pre-registered decision

Compression is enabled by default only if all of these hold. Otherwise it ships
behind `memory_compression`, off, and the review states which condition failed.

1. At each lag, compressed retrieval recall and public-evidence recall are each no
   more than one probe below baseline (out of six).
2. Cross-player and secret leaks are not higher than baseline.
3. Every failure-handling case loses zero memories.
4. No real compression call raises out of the day-boundary hook.

The working-memory window ships off by default (`working_memory_turns=0`) whatever
the mechanism check shows, because it has no answer-quality evaluation.

## Command

```powershell
.venv\Scripts\python.exe scripts/eval_memory_compression.py --output data/runtime/memory-compression --max-requests 60 --max-seconds 900
```
