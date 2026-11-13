"""Day-end memory compaction and the working-memory window. Mock LLM, no network.

The properties that matter are boundaries, not prose:
  * one call sees one player's words, and a summary keeps that player as source;
  * ``player_statement`` is built from the originals, never from model output;
  * a summary that copies the NPC's other private text is refused;
  * every failure leaves the store exactly as it was;
  * the window is per player and off by default, leaving prompts unchanged.
"""

from __future__ import annotations

import pytest

from ai_native_rpg.agent import Harness, MemoryStore, PlanningOutput
from ai_native_rpg.agent.harness import PromptLibrary
from ai_native_rpg.agent.memory_compaction import compact_before
from ai_native_rpg.config import Settings
from ai_native_rpg.llm import MockLLMClient
from ai_native_rpg.scenario import load_personas, load_scenario, load_seed_memories
from ai_native_rpg.schemas.memory import EpisodicMemory
from ai_native_rpg.world import WorldStateManager

SCENARIO = "village_disappearance"
NPC = "npc_a"
PROMPT = PromptLibrary().load("memory_compaction.txt")


def _reflection(memory_id, said, *, player="player_1", day=1):
    return EpisodicMemory(
        memory_id=memory_id,
        npc_id=NPC,
        event_description=f"玩家说：{said}；我回应：嗯。",
        importance=0.4,
        occurred_at_day=day,
        source_player_id=player,
        player_statement=said,
    )


@pytest.fixture
def store():
    memory = MemoryStore(NPC)
    load_seed_memories(SCENARIO)[NPC].load_into(memory)
    memory.add_episodic(_reflection("a1", "我的笔记叫松烟手札"))
    memory.add_episodic(_reflection("a2", "今天井边人很多"))
    memory.add_episodic(_reflection("b1", "我妹妹叫阿芷", player="player_2"))
    memory.add_episodic(_reflection("b2", "明天要下雨", player="player_2"))
    return memory


def _summary(ids, text="玩家告诉我他的笔记叫松烟手札，还聊了井边的人。", importance=0.7):
    return {"description": text, "importance": importance, "source_ids": ids}


def _ok(*groups):
    return [{"summaries": [_summary(ids, **kw)], "belief_updates": []} for ids, kw in groups]


class TestCompaction:
    def test_each_player_becomes_one_summary_sourced_to_them(self, store):
        llm = MockLLMClient(
            _ok((["a1", "a2"], {}), (["b1", "b2"], {"text": "另一位玩家说他妹妹叫阿芷。"}))
        )
        step = compact_before(store, llm, PROMPT, day=2)

        assert [g["status"] for g in step.output_summary["groups"]] == ["compacted"] * 2
        player_items = [m for m in store.episodic_items() if m.source_player_id]
        assert len(player_items) == 2
        by_player = {m.source_player_id: m for m in player_items}
        assert by_player["player_1"].compacted_from == ["a1", "a2"]
        assert by_player["player_1"].importance == 0.7
        assert "阿芷" not in by_player["player_1"].event_description

    def test_one_call_never_sees_another_players_words(self, store):
        llm = MockLLMClient(_ok((["a1", "a2"], {}), (["b1", "b2"], {"text": "另一位玩家闲聊。"})))
        compact_before(store, llm, PROMPT, day=2)

        for call in llm.calls:
            text = call.messages[1].content
            assert not ("松烟手札" in text and "阿芷" in text)

    def test_player_statement_comes_from_the_originals_not_the_model(self, store):
        secret = "玩家说他看见有人从森林入口的方向走回村里，走路的样子很像猎人洛伦"
        llm = MockLLMClient(_ok((["a1", "a2"], {"text": "玩家说笔记叫松烟手札。"})) * 2)
        compact_before(store, llm, PROMPT, day=2)
        summary = next(m for m in store.episodic_items() if m.source_player_id == "player_1")
        assert summary.player_statement == "我的笔记叫松烟手札；今天井边人很多"
        assert secret not in (summary.player_statement or "")

    def test_a_summary_copying_seed_secrets_is_refused(self, store):
        before = store.snapshot()
        leaked = "玩家问起那晚；我看见有人走路的样子很像猎人洛伦。"
        llm = MockLLMClient(_ok((["a1", "a2"], {"text": leaked}), (["b1", "b2"], {})))
        step = compact_before(store, llm, PROMPT, day=2)

        first = step.output_summary["groups"][0]
        assert first["status"] == "fallback"
        assert first["error_type"] == "CompactionRefused"
        assert [m for m in store.snapshot()["episodic"] if m["source_player_id"] == "player_1"] == [
            m for m in before["episodic"] if m["source_player_id"] == "player_1"
        ]

    def test_a_summary_copying_another_players_words_is_refused(self, store):
        llm = MockLLMClient(
            _ok((["a1", "a2"], {"text": "玩家说我妹妹叫阿芷，明天要下雨。"}), (["b1", "b2"], {}))
        )
        step = compact_before(store, llm, PROMPT, day=2)
        assert step.output_summary["groups"][0]["status"] == "fallback"

    def test_the_shared_reflection_template_is_not_a_leak(self, store):
        # Every reflection reads 玩家说：…；我回应：…; a summary that keeps that shape
        # must not be refused just because another player's memories share it.
        text = "玩家说：我的笔记叫松烟手札；我回应：嗯。；玩家说：今天井边人很多"
        llm = MockLLMClient(_ok((["a1", "a2"], {"text": text}), (["b1", "b2"], {"text": "闲聊。"})))
        step = compact_before(store, llm, PROMPT, day=2)
        assert step.output_summary["groups"][0]["status"] == "compacted"

    @pytest.mark.parametrize(
        "response",
        [
            {"summaries": [_summary(["a1", "zz"])]},  # cites an id outside the group
            {"summaries": [_summary(["a1"])]},  # leaves a2 unrepresented
            {"summaries": [{"description": "x", "importance": 1.5, "source_ids": ["a1", "a2"]}]},
            {"summaries": []},
            {"summaries": [_summary(["a1", "a2"])] * 3},
            {"wrong": "shape"},
            {
                "summaries": [_summary(["a1", "a2"])],
                "belief_updates": [{"memory_id": "nope", "confidence": 0.5}],
            },
        ],
    )
    def test_invalid_output_keeps_every_original(self, store, response):
        before = store.snapshot()
        compact_before(store, MockLLMClient([response, response]), PROMPT, day=2)
        assert store.snapshot() == before

    def test_a_model_error_keeps_every_original(self, store):
        class Broken:
            def complete(self, *args, **kwargs):
                raise TimeoutError("relay timed out")

        before = store.snapshot()
        step = compact_before(store, Broken(), PROMPT, day=2)
        assert store.snapshot() == before
        assert {g["error_type"] for g in step.output_summary["groups"]} == {"TimeoutError"}

    def test_belief_confidence_moves_within_bounds(self, store):
        belief = store.semantic_items()[0]
        updated = round(belief.confidence - 0.1, 2)
        response = {
            "summaries": [_summary(["a1", "a2"])],
            "belief_updates": [{"memory_id": belief.memory_id, "confidence": updated}],
        }
        compact_before(store, MockLLMClient([response, *_ok((["b1", "b2"], {}))]), PROMPT, day=2)
        assert store.semantic_items()[0].confidence == updated

    def test_a_belief_jump_is_refused(self, store):
        belief = store.semantic_items()[0]
        response = {
            "summaries": [_summary(["a1", "a2"])],
            "belief_updates": [{"memory_id": belief.memory_id, "confidence": 0.0}],
        }
        before = store.snapshot()
        compact_before(store, MockLLMClient([response, response]), PROMPT, day=2)
        assert store.snapshot()["semantic"] == before["semantic"]

    def test_seeds_summaries_and_today_are_never_inputs(self, store):
        store.add_episodic(_reflection("t1", "今天的事", day=2))
        store.add_episodic(_reflection("t2", "今天的另一件事", day=2))
        llm = MockLLMClient(_ok((["a1", "a2"], {}), (["b1", "b2"], {"text": "闲聊。"})))
        compact_before(store, llm, PROMPT, day=2)
        seeds = len(load_seed_memories(SCENARIO)[NPC].episodic)

        # A second boundary on the same day has nothing left to do.
        again = MockLLMClient([])
        step = compact_before(store, again, PROMPT, day=2)
        assert again.call_count == 0
        assert step.output_summary["groups"] == []
        ids = {m.memory_id for m in store.episodic_items()}
        assert {"t1", "t2"} <= ids
        assert store.episodic_count == seeds + 2 + 2

    def test_a_failed_day_is_retried_at_the_next_boundary(self, store):
        compact_before(store, MockLLMClient([{"bad": 1}, {"bad": 1}]), PROMPT, day=2)
        llm = MockLLMClient(_ok((["a1", "a2"], {}), (["b1", "b2"], {"text": "闲聊。"})))
        compact_before(store, llm, PROMPT, day=3)
        assert llm.call_count == 2

    def test_a_compacted_store_round_trips(self, store, tmp_path):
        llm = MockLLMClient(_ok((["a1", "a2"], {}), (["b1", "b2"], {"text": "闲聊。"})))
        compact_before(store, llm, PROMPT, day=2)
        store.save(tmp_path / "m.json")
        fresh = MemoryStore(NPC)
        fresh.load(tmp_path / "m.json")
        assert fresh.snapshot() == store.snapshot()


class TestReplaceEpisodic:
    def test_missing_id_leaves_the_store_unchanged(self, store):
        before = store.snapshot()
        with pytest.raises(KeyError):
            store.replace_episodic(["a1", "missing"], [_reflection("n", "x")])
        assert store.snapshot() == before

    def test_foreign_replacement_leaves_the_store_unchanged(self, store):
        before = store.snapshot()
        foreign = _reflection("n", "x").model_copy(update={"npc_id": "npc_b"})
        with pytest.raises(ValueError):
            store.replace_episodic(["a1"], [foreign])
        assert store.snapshot() == before


@pytest.fixture
def harness_factory():
    def build(turns, replies):
        manager = WorldStateManager(load_scenario(SCENARIO))
        llm = MockLLMClient(
            [PlanningOutput(reasoning="r", strategy="s", dialogue=d) for d in replies]
        )
        harness = Harness(
            npc_state=load_personas(SCENARIO)[NPC],
            manager=manager,
            llm=llm,
            memory=MemoryStore(NPC),
            working_memory_turns=turns,
        )
        return harness, llm

    return build


class TestWorkingMemory:
    def test_the_previous_exchange_reaches_planning(self, harness_factory):
        harness, llm = harness_factory(4, ["我叫玛尔塔。", "就是刚才说的。"])
        harness.respond("你叫什么？", player_id="player_1")
        harness.respond("刚才说的那个呢？", player_id="player_1")
        prompt = llm.calls[1].messages[1].content
        assert "【最近的对话】" in prompt
        assert "我叫玛尔塔。" in prompt

    def test_another_players_turns_never_appear(self, harness_factory):
        harness, llm = harness_factory(4, ["好。", "嗯。"])
        harness.respond("我妹妹叫阿芷", player_id="player_2")
        harness.respond("刚才说的那个呢？", player_id="player_1")
        # Long-term retrieval may still surface player_2's memory to private planning;
        # that predates this window. The window itself must be empty for player_1.
        assert "【最近的对话】" not in llm.calls[1].messages[1].content
        assert all("阿芷" not in i["content"] for i in harness.recent_exchanges("player_1"))

    def test_window_keeps_only_the_last_n_exchanges(self, harness_factory):
        harness, _ = harness_factory(2, ["一", "二", "三"])
        for text in ["甲", "乙", "丙"]:
            harness.respond(text, player_id="player_1")
        assert [i["content"] for i in harness.recent_exchanges("player_1")] == [
            "乙",
            "二",
            "丙",
            "三",
        ]

    def test_off_by_default_prompt_is_unchanged(self, harness_factory):
        off, off_llm = harness_factory(0, ["好。", "嗯。"])
        for text in ["你好", "再说一次"]:
            off.respond(text, player_id="player_1")
        assert "【最近的对话】" not in off_llm.calls[1].messages[1].content
        assert off.recent_exchanges("player_1") == []

    def test_negative_window_is_rejected(self, harness_factory):
        with pytest.raises(ValueError):
            harness_factory(-1, [])


class TestSettings:
    def test_both_experiments_are_off_by_default(self, monkeypatch):
        monkeypatch.delenv("MEMORY_COMPACTION", raising=False)
        monkeypatch.delenv("WORKING_MEMORY_TURNS", raising=False)
        settings = Settings.from_env(load_dotenv=False)
        assert settings.memory_compaction is False
        assert settings.working_memory_turns == 0

    def test_env_turns_them_on(self, monkeypatch):
        monkeypatch.setenv("MEMORY_COMPACTION", "true")
        monkeypatch.setenv("WORKING_MEMORY_TURNS", "4")
        settings = Settings.from_env(load_dotenv=False)
        assert settings.memory_compaction is True
        assert settings.working_memory_turns == 4

    @pytest.mark.parametrize("raw", ["-3", "four", ""])
    def test_malformed_window_stays_off(self, monkeypatch, raw):
        monkeypatch.setenv("WORKING_MEMORY_TURNS", raw)
        assert Settings.from_env(load_dotenv=False).working_memory_turns == 0
