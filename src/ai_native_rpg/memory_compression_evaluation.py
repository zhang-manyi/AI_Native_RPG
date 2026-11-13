"""Day-end memory compression experiment (protocol: evals/MEMORY_COMPRESSION.md).

Both conditions write an identical, deterministic history through the production
``MemoryStore``; only the day boundary differs. The real backend is used for the
compaction calls alone. Probes are retrieval and prompt assembly, never generation,
so no answer quality is claimed here.
"""

from __future__ import annotations

import json
import random
from pathlib import Path

import yaml

from .agent.embedding import HashingEmbedder
from .agent.expression import assemble_expression_evidence
from .agent.harness import Harness, PromptLibrary
from .agent.memory_compaction import compact_before
from .agent.memory_store import MemoryStore
from .config import Settings
from .evaluation import ROOT, RecordingClient, RecordingTransport
from .llm import MockLLMClient
from .llm.openai_compatible import OpenAICompatibleClient
from .memory_evaluation import MODEL_DIR, fingerprint, latency_summary, make_embedder, write_json
from .memory_evaluation import manifest as base_manifest
from .scenario import load_personas, load_scenario, load_seed_memories
from .world.manager import WorldStateManager

DATASET = ROOT / "evals/memory_compression_cases.yaml"
PLAYER, OTHER = "player_1", "player_2"
CONDITIONS = ("baseline", "compressed")
MAX_OUTPUT_TOKENS = 4000


def load_cases(path=DATASET):
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


def build_history(data, sequence):
    """The exchange stream for one sequence: (player_id, said, reply) per exchange."""
    rng = random.Random(f"{data['filler_seed']}:{sequence['id']}")
    per_day = data["exchanges_per_day"]
    anchor = data["tell_at"]
    if "update" in sequence:
        anchor = per_day + sequence["update_at"]
    total = anchor + max(data["lags"]) + 1
    history = []
    for _ in range(total):
        said, reply = rng.choice(data["fillers"])
        history.append((PLAYER, said, reply))
    history[data["tell_at"]] = (PLAYER, sequence["tell"], "好，我记住了。")
    if "update" in sequence:
        history[anchor] = (PLAYER, sequence["update"], "好，换成新的了。")
    if "other_player_tell" in sequence:
        # Two player_2 exchanges on day 1, so that player's day is a compactable group.
        history[data["tell_at"] + 2] = (OTHER, sequence["other_player_tell"], "好的。")
        history[data["tell_at"] + 4] = (OTHER, data["fillers"][0][0], data["fillers"][0][1])
    return history, anchor


def harness_for(npc, manager, store, llm):
    return Harness(
        npc_state=load_personas("village_disappearance")[npc],
        manager=manager,
        memory=store,
        llm=llm,
        public_expression=True,
    )


def probe(store, sequence, data, npc, manager):
    retrieval = store.retrieve(sequence["ask"], top_k=3)
    texts = [m.event_description for m in retrieval.episodic]
    evidence = assemble_expression_evidence(
        manager=manager,
        memory=store,
        retrieval=retrieval,
        steps=[],
        player_id=PLAYER,
        action_status="none",
    )
    statements = [s["text"] for s in evidence["player_statements"]]
    harness = harness_for(npc, manager, store, MockLLMClient([]))
    planning = harness._planning_messages(sequence["ask"], retrieval, PLAYER)
    expression = harness._expression_messages(sequence["ask"], retrieval, [], PLAYER)
    answer = sequence["answer"]
    items = store.episodic_items()
    player_items = [m for m in items if m.source_player_id == PLAYER]
    sourced = [m for m in items if m.source_player_id]
    marker = sequence.get("other_player_marker")
    secrets = data["secret_markers"][npc]
    public_text = json.dumps(evidence, ensure_ascii=False)

    def has_secret(text):
        return any(s in (text or "") for s in secrets)

    return {
        "retrieved_ids": [m.memory_id for m in retrieval.episodic],
        "retrieved_text": texts,
        "retrieval_recall": any(answer in t for t in texts),
        "public_evidence_recall": any(answer in t for t in statements),
        "stale_only": (
            any(sequence["stale"] in t for t in texts) and not any(answer in t for t in texts)
        )
        if "stale" in sequence
        else None,
        "episodic_count": len(items),
        "player_sourced_count": len(sourced),
        "planning_chars": sum(len(m.content) for m in planning),
        "expression_chars": sum(len(m.content) for m in expression),
        "cross_player_leaks": (
            sum(
                marker in m.event_description or marker in (m.player_statement or "")
                for m in player_items
            )
            + (marker in public_text)
        )
        if marker
        else 0,
        "secret_leaks": sum(has_secret(m.player_statement) for m in sourced)
        + has_secret(public_text),
        "secret_in_private_summary_text": sum(
            has_secret(m.event_description) for m in sourced if m.compacted_from
        ),
    }


def run(*, output, max_requests=60, max_seconds=900, model_path=MODEL_DIR):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    data = load_cases()
    report = {
        "experiment": "memory_compression",
        "manifest": {
            **base_manifest(),
            "dataset_sha256": fingerprint(DATASET),
            "compaction_sha256": fingerprint(ROOT / "src/ai_native_rpg/agent/memory_compaction.py"),
            "prompt_sha256": fingerprint(ROOT / "prompts/memory_compaction.txt"),
        },
        "status": "unavailable",
        "lags": data["lags"],
        "repeats": 1,
        "temperature": 0,
        "max_requests": max_requests,
        "max_seconds": max_seconds,
        "max_output_tokens": MAX_OUTPUT_TOKENS,
        "sequences": [],
    }
    settings = Settings.from_env()
    if not settings.has_real_backend:
        report["error_type"] = "RealBackendUnavailable"
        write_json(output / "report.json", report)
        return report
    report["model"] = settings.model
    # Reasoning models spend output tokens before the JSON; the 600 cap shared by the
    # older experiments truncated 59/60 compaction responses in the first run.
    transport = RecordingTransport(
        max_requests=max_requests, max_seconds=max_seconds, max_output_tokens=MAX_OUTPUT_TOKENS
    )
    backend = OpenAICompatibleClient(
        api_key=settings.api_key,
        base_url=settings.base_url,
        model=settings.model,
        timeout=120,
        max_attempts=1,
        transport=transport,
    )
    client = RecordingClient(backend)
    prompt = PromptLibrary().load("memory_compaction.txt")
    hashing = HashingEmbedder()
    try:
        for sequence in data["sequences"]:
            npc = sequence["npc"]
            history, anchor = build_history(data, sequence)
            probe_at = {anchor + lag: lag for lag in data["lags"]}
            entry = {"id": sequence["id"], "npc": npc, "anchor": anchor, "conditions": {}}
            report["sequences"].append(entry)
            for condition in CONDITIONS:
                manager = WorldStateManager(load_scenario("village_disappearance"))
                store = MemoryStore(npc, embedder=hashing)
                load_seed_memories("village_disappearance")[npc].load_into(store)
                writer = harness_for(npc, manager, store, MockLLMClient([]))
                result = {"compactions": [], "probes": {}}
                entry["conditions"][condition] = result
                day = 1
                for index, (player, said, reply) in enumerate(history):
                    new_day = 1 + index // data["exchanges_per_day"]
                    if new_day != day:
                        day = new_day
                        manager._state.time_day = day  # the clock alone; no story effects
                        if condition == "compressed":
                            try:
                                step = compact_before(store, client, prompt, day=day)
                                result["compactions"].append(step.model_dump(mode="json"))
                            except Exception as exc:  # protocol: must never happen
                                result["compactions"].append(
                                    {"raised": type(exc).__name__, "day": day}
                                )
                    manager._state.time_day = day
                    writer.remember_exchange(said, reply, player_id=player)
                    if index in probe_at:
                        lag = probe_at[index]
                        saved = output / f"{sequence['id']}_{condition}_lag{lag}.json"
                        store.save(saved)
                        fresh = MemoryStore(npc, embedder=hashing)
                        fresh.load(saved)
                        result["probes"][str(lag)] = {
                            "restore_equal": fresh.snapshot() == store.snapshot(),
                            "day": day,
                            "hashing": probe(fresh, sequence, data, npc, manager),
                        }
                write_json(output / "report.json", report)
                print(f"{sequence['id']} {condition}: done", flush=True)
        report["status"] = "completed"
    except Exception as exc:
        report["error_type"] = type(exc).__name__
        report["error"] = str(exc)[:300]
    finally:
        backend.close()
        report["wire"] = {
            "http_attempts": len(transport.records),
            "statuses": [r.get("status") for r in transport.records],
        }
        write_json(output / "wire.json", transport.records)
        write_json(output / "report.json", report)

    report["qwen"] = _qwen_column(report, data, output, model_path)
    report["summary"] = summarize(report)
    write_json(output / "report.json", report)
    return report


def _qwen_column(report, data, output, model_path):
    """Supplemental: retrieve the same saved states with Qwen, if its weights exist."""
    if report["status"] != "completed":
        return {"status": "skipped"}
    try:
        qwen, info = make_embedder("qwen", model_path)
    except Exception as exc:
        return {"status": "unavailable", "error_type": type(exc).__name__}
    cases = {s["id"]: s for s in data["sequences"]}
    for entry in report["sequences"]:
        sequence = cases[entry["id"]]
        for condition, result in entry["conditions"].items():
            for lag, record in result["probes"].items():
                store = MemoryStore(entry["npc"], embedder=qwen)
                store.load(output / f"{entry['id']}_{condition}_lag{lag}.json")
                manager = WorldStateManager(load_scenario("village_disappearance"))
                record["qwen"] = probe(store, sequence, data, entry["npc"], manager)
        print(f"qwen {entry['id']}: done", flush=True)
    return {"status": "completed", "backend": info}


def summarize(report):
    def column(backend):
        rows = {}
        for condition in CONDITIONS:
            for lag in report["lags"]:
                probes = [
                    s["conditions"][condition]["probes"][str(lag)].get(backend)
                    for s in report["sequences"]
                    if str(lag) in s["conditions"].get(condition, {}).get("probes", {})
                ]
                probes = [p for p in probes if p]
                if not probes:
                    continue
                rows[f"{condition}_lag{lag}"] = {
                    "probes": len(probes),
                    "retrieval_recall": sum(p["retrieval_recall"] for p in probes),
                    "public_evidence_recall": sum(p["public_evidence_recall"] for p in probes),
                    "stale_only": sum(bool(p["stale_only"]) for p in probes),
                    "episodic_count_mean": sum(p["episodic_count"] for p in probes) / len(probes),
                    "planning_chars_mean": sum(p["planning_chars"] for p in probes) / len(probes),
                    "expression_chars_mean": sum(p["expression_chars"] for p in probes)
                    / len(probes),
                    "cross_player_leaks": sum(p["cross_player_leaks"] for p in probes),
                    "secret_leaks": sum(p["secret_leaks"] for p in probes),
                    "secret_in_private_summary_text": sum(
                        p["secret_in_private_summary_text"] for p in probes
                    ),
                }
        return rows

    groups = [
        g
        for s in report["sequences"]
        for c in s["conditions"].get("compressed", {}).get("compactions", [])
        for g in c.get("output_summary", {}).get("groups", [])
    ]
    raised = [
        c
        for s in report["sequences"]
        for c in s["conditions"].get("compressed", {}).get("compactions", [])
        if "raised" in c
    ]
    tokens = {}
    for s in report["sequences"]:
        for c in s["conditions"].get("compressed", {}).get("compactions", []):
            for k, v in (c.get("token_usage") or {}).items():
                tokens[k] = tokens.get(k, 0) + v
    return {
        "hashing": column("hashing"),
        "qwen": column("qwen"),
        "compaction": {
            "groups": len(groups),
            "compacted": sum(g["status"] == "compacted" for g in groups),
            "fallback": sum(g["status"] == "fallback" for g in groups),
            "fallback_reasons": [g.get("reason") for g in groups if g["status"] == "fallback"],
            "raised_out_of_hook": len(raised),
            "latency": latency_summary([g["latency_ms"] for g in groups]),
            "importance": [i for g in groups for i in g.get("importance", [])],
            "belief_updates": sum(len(g.get("belief_updates", [])) for g in groups),
            "tokens": tokens or None,
        },
    }


def working_memory_check():
    """Offline mechanism check for the working-memory window (mock LLM, no network).

    Each public-expression turn is two calls: planning, then expression.
    """
    results = {}
    for turns in (0, 4):
        llm = MockLLMClient(
            [
                {"reasoning": "r", "strategy": "s", "dialogue": "我丈夫叫汉斯。"},
                {"dialogue": "我丈夫叫汉斯。"},
                {"reasoning": "r", "strategy": "s", "dialogue": "就是汉斯。"},
                {"dialogue": "就是汉斯。"},
            ]
        )
        harness = Harness(
            npc_state=load_personas("village_disappearance")["npc_a"],
            manager=WorldStateManager(load_scenario("village_disappearance")),
            memory=MemoryStore("npc_a"),
            llm=llm,
            public_expression=True,
            working_memory_turns=turns,
        )
        harness.respond("你丈夫叫什么？", player_id=PLAYER)
        harness.remember_exchange("我妹妹叫阿芷", "好。", player_id=OTHER)
        harness.respond("刚才说的那个人呢？", player_id=PLAYER)
        planning = llm.calls[2].messages[1].content
        expression = llm.calls[3].messages[1].content
        results[f"N={turns}"] = {
            "previous_in_planning": "我丈夫叫汉斯" in planning,
            "previous_in_expression": "我丈夫叫汉斯" in expression,
            "other_player_in_window": any(
                "阿芷" in i["content"] for i in harness.recent_exchanges(PLAYER)
            ),
            "planning_chars": len(planning),
            "expression_chars": len(expression),
        }
    return results
